from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import copy
import importlib
import json
import sys
import threading
import types
from types import SimpleNamespace
import pytest

if "y_py" not in sys.modules:
    try:
        importlib.import_module("y_py")
    except Exception:
        sys.modules["y_py"] = types.SimpleNamespace(YDoc=object)
if "ypy_websocket" not in sys.modules:
    try:
        importlib.import_module("ypy_websocket.ystore")
    except Exception:
        ystore_mod = types.SimpleNamespace(BaseYStore=object, YDocNotFound=RuntimeError)
        sys.modules["ypy_websocket"] = types.SimpleNamespace(ystore=ystore_mod)
        sys.modules["ypy_websocket.ystore"] = ystore_mod

from adaos.apps.api import node_api as node_api_module
from adaos.apps.cli.commands import node as node_cli_module
from adaos.services.io_web.desktop import WebDesktopInstalled, WebDesktopSnapshot
from adaos.services.scenario import webspace_runtime as webspace_runtime_module


def test_application_switch_observation_keeps_unqualified_guest_out_of_owner_view(monkeypatch):
    from adaos.services import desktop_access
    from adaos.services.scenario import application_switch_observation
    from adaos.services.yjs import projection_convergence

    calls = []
    principal = SimpleNamespace(actor="guest")
    policy = SimpleNamespace(
        access=SimpleNamespace(owner="owner"),
        invocation_subject=lambda caller: (caller.actor, None),
        require=lambda *_: pytest.fail("attachment already checks the current scope"),
        require_attachment_manifest=lambda actor, desktop: (
            calls.append(("manifest", actor.actor, desktop)) or SimpleNamespace(workspace_id=desktop)),
        require_attachment=lambda actor, desktop: calls.append(("attachment", actor.actor, desktop)),
    )
    monkeypatch.setattr(desktop_access, "DesktopAccessService", lambda: policy)
    monkeypatch.setattr(node_api_module, "current_desktop_principal", lambda: principal)
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(projection_convergence, "snapshot", lambda _: {})
    monkeypatch.setattr(webspace_runtime_module._RUNTIME.cache, "resident_payload_identities", lambda *_, **__: ())
    monkeypatch.setattr(application_switch_observation, "observe_application_switches",
                        lambda desktop, **_: calls.append(("observe", desktop)) or {"entries": [{"scenario_id": "warm"}]})
    result = asyncio.run(node_api_module.node_yjs_application_switches("desktop"))
    assert result["state"] == "unavailable"
    assert result["reason"] == "visibility_profile_unqualified" and result["entries"] == []
    assert calls == [("manifest", "guest", "desktop"), ("attachment", "guest", "desktop")]

    calls.clear()
    principal.actor = "owner"
    result = asyncio.run(node_api_module.node_yjs_application_switches("desktop"))
    assert result["entries"] == [{"scenario_id": "warm"}]
    assert calls == [
        ("manifest", "owner", "desktop"), ("observe", "desktop"), ("attachment", "owner", "desktop"),
    ]
    from adaos.services.policy.caller import CallerAccessDenied
    def disappeared(*_):
        raise CallerAccessDenied("desktop_access_denied")
    policy.require_attachment = disappeared
    with pytest.raises(CallerAccessDenied):
        asyncio.run(node_api_module.node_yjs_application_switches("desktop"))


def test_application_switch_http_reuses_attachment_manifest_and_rechecks_access(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_access as http_access
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import desktop_access
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.scenario import application_switch_observation

    actor = SubjectRef("user", "owner")
    principal = desktop_access.DesktopPrincipal(actor)
    manifest = SimpleNamespace(workspace_id="desktop")
    calls = []
    revoked = False
    revoke_during_read = False

    def require_manifest(caller, webspace):
        assert caller == principal and webspace == "desktop"
        calls.append("manifest")
        return manifest

    def require_attachment(caller, webspace):
        assert caller == principal and webspace == "desktop"
        calls.append("attachment")
        if revoked:
            raise CallerAccessDenied("desktop_access_denied")

    def observe(webspace, *, workspace_row, **_):
        nonlocal revoked
        assert webspace == "desktop" and workspace_row is manifest
        calls.append("observe")
        if revoke_during_read:
            revoked = True
        return {"state": "ready", "entries": [{"scenario_id": "warm"}]}

    policy = SimpleNamespace(access=SimpleNamespace(owner=actor),
                             invocation_subject=lambda caller: (caller.actor, None),
                             require_attachment_manifest=require_manifest, require_attachment=require_attachment)
    monkeypatch.setattr(http_access, "connection_principal", lambda _: principal)
    monkeypatch.setattr(http_access, "DesktopAccessService", lambda: policy)
    monkeypatch.setattr(desktop_access, "DesktopAccessService", lambda: policy)
    monkeypatch.setattr(node_api_module, "default_webspace_id", lambda: "desktop")
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(application_switch_observation, "observe_application_switches", observe)
    app = FastAPI()
    app.include_router(node_api_module.router, prefix="/api/node")
    with TestClient(app) as client:
        endpoint = "/api/node/yjs/webspaces/desktop/application-switches"
        response = client.get(endpoint)
        assert response.status_code == 200 and response.json()["entries"] == [{"scenario_id": "warm"}]
        assert calls == ["manifest", "observe", "attachment"]

        calls.clear()
        revoke_during_read = True
        response = client.get(endpoint)
        assert response.status_code == 403 and response.json() == {"detail": "desktop_access_denied"}
        assert calls == ["manifest", "observe", "attachment"]


def test_materialization_snapshot_cache_identity_tracks_fresh_source_fingerprint() -> None:
    base = {
        "scenario_id": "builder",
        "status": "ready",
        "pending": False,
        "resolver": {
            "input_fingerprint": "source-v1",
            "core_fingerprint": "core-v1",
        },
    }
    changed = copy.deepcopy(base)
    changed["resolver"]["input_fingerprint"] = "source-v2"

    assert node_api_module._materialization_http_cache_identity(base) != (
        node_api_module._materialization_http_cache_identity(changed)
    )


async def _awaitable(value):
    return value


def _fake_request(
    *,
    headers: dict[str, str] | None = None,
    host: str = "127.0.0.1",
    port: int = 8777,
) -> SimpleNamespace:
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=host, port=port),
    )


class _FakeMap(dict):
    def set(self, txn, key: str, value: object) -> None:  # noqa: ARG002
        self[key] = value


class _FakeDoc:
    def __init__(self, state: dict[str, _FakeMap]) -> None:
        self._state = state

    def get_map(self, name: str) -> _FakeMap:
        return self._state.setdefault(name, _FakeMap())


class _FakeAsyncDoc:
    def __init__(self, state: dict[str, _FakeMap]) -> None:
        self._state = state

    async def __aenter__(self) -> _FakeDoc:
        return _FakeDoc(self._state)

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeYJson:
    def __init__(self, payload: object) -> None:
        self._payload = payload

    def to_json(self) -> object:
        return self._payload


def test_node_api_coerce_helpers_accept_yjson_values() -> None:
    assert node_api_module._coerce_dict(_FakeYJson({"apps": [{"id": "prompt_ide"}]})) == {
        "apps": [{"id": "prompt_ide"}]
    }
    assert node_api_module._coerce_list(_FakeYJson([{"id": "project-current"}])) == [{"id": "project-current"}]


def test_node_yjs_webspace_endpoint_coerces_legacy_default_to_desktop(monkeypatch) -> None:
    captured: list[str] = []

    async def _fake_desktop_snapshot(webspace_id: str):
        captured.append(webspace_id)
        return SimpleNamespace(to_dict=lambda: {"installed": {"apps": [], "widgets": []}})

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module.WebDesktopService,
        "get_snapshot_async",
        lambda self, webspace_id: _fake_desktop_snapshot(webspace_id),
    )
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(node_api_module.node_yjs_desktop_state("default"))

    assert captured == ["desktop"]
    assert result["webspace_id"] == "desktop"
    assert result["runtime"]["webspace_id"] == "desktop"


def test_node_yjs_materialization_repair_preserves_room_and_broadcasts_full_state(monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    published: list[tuple[str, bool]] = []

    async def _fake_apply(webspace_id: str, materialized_payload: dict, **kwargs) -> dict[str, object]:
        calls.append({"webspace_id": webspace_id, "payload": materialized_payload, **kwargs})
        return {
            "ok": True,
            "materialized_payload_applied": True,
            "force_full_state_update": True,
            "room_dropped": False,
            "closed_connections": 0,
            "materialized_payload": {
                "full_state_update_bytes": 4096,
                "direct_client_broadcast_count": 1,
                "direct_client_broadcast_failed": 0,
            },
        }

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_webspace_rebuild_materialized_payload",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "scenario_id": "media_center",
            "ui": {"current_scenario": "media_center", "application": {}},
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_trace_yjs_control_ingress",
        lambda **_kwargs: {"_meta": {"cmd_id": "repair-test"}},
    )
    monkeypatch.setattr(
        node_api_module,
        "_publish_yjs_control_event",
        lambda action, webspace_id, result, scenario_id=None: published.append((action, bool(result.get("ok")))),
    )
    async def _fake_coalesced(webspace_id: str, materialized_payload: dict):
        return await _fake_apply(
            webspace_id,
            materialized_payload,
            persist_repair=False,
            force_full_state_update=True,
        ), False

    monkeypatch.setattr(node_api_module, "_coalesced_materialization_repair", _fake_coalesced)

    result = asyncio.run(
        node_api_module.node_yjs_webspace_materialization_repair(
            "default",
            node_api_module.WebspaceMaterializationRepairRequest(
                expected_scenario="media_center",
                missing_branches=["ui.application", "data.catalog.widgets", "ui.application"],
            ),
            _fake_request(),
        )
    )

    assert result["ok"] is True
    assert result["room_preserved"] is True
    assert result["transport_connections_closed"] == 0
    assert result["requested_missing_branches"] == ["ui.application", "data.catalog.widgets"]
    assert result["full_state_update_bytes"] == 4096
    assert result["direct_client_broadcast_count"] == 1
    assert result["coalesced"] is False
    assert calls[0]["persist_repair"] is False
    assert calls[0]["force_full_state_update"] is True
    assert published == [("materialization_repair", True)]


def test_node_yjs_materialization_repair_rejects_stale_scenario(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_webspace_rebuild_materialized_payload",
        lambda _webspace_id: {"scenario_id": "media_center", "ui": {"current_scenario": "media_center"}},
    )

    result = asyncio.run(
        node_api_module.node_yjs_webspace_materialization_repair(
            "desktop",
            node_api_module.WebspaceMaterializationRepairRequest(expected_scenario="web_desktop"),
            _fake_request(),
        )
    )

    assert result["ok"] is False
    assert result["accepted"] is False
    assert result["error"] == "authoritative_scenario_mismatch"
    assert result["authoritative_scenario"] == "media_center"


def test_node_yjs_projection_bridge_applies_data_projection(monkeypatch) -> None:
    state: dict[str, _FakeMap] = {"data": _FakeMap()}
    calls: list[dict[str, object]] = []

    async def _fake_submit(webspace_id: str, mutator, **kwargs) -> dict[str, object]:
        changed = bool(mutator(_FakeDoc(state), object()))
        calls.append({"webspace_id": webspace_id, **kwargs, "changed": changed})
        return {
            "accepted": True,
            "applied": True,
            "changed": changed,
            "reason": "applied" if changed else "unchanged",
            "mutator_result": changed,
            "update_bytes": 128 if changed else 0,
        }

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr("adaos.services.yjs.doc.submit_live_room_mutation", _fake_submit)

    result = asyncio.run(
        node_api_module.node_yjs_webspace_projection(
            "desktop-dev",
            node_api_module.WebspaceYjsProjectionRequest(
                path="data/root_mgmnt",
                value={"fleet": {"items": [{"subnet_id": "sn_test"}]}},
                owner="skill:root_mgmnt",
            ),
        )
    )

    assert result["ok"] is True
    assert result["room_applied"] is True
    assert state["data"]["root_mgmnt"]["fleet"]["items"][0]["subnet_id"] == "sn_test"
    assert calls[0]["webspace_id"] == "desktop-dev"
    assert calls[0]["root_names"] == ["data"]
    assert calls[0]["owner"] == "skill:root_mgmnt"


def test_materialization_repair_coalesces_concurrent_room_broadcasts(monkeypatch) -> None:
    node_api_module._YJS_MATERIALIZATION_REPAIR_INFLIGHT.clear()
    node_api_module._YJS_MATERIALIZATION_REPAIR_RECENT.clear()
    started = asyncio.Event()
    release = asyncio.Event()
    calls: list[str] = []

    async def _fake_apply(webspace_id: str, **_kwargs) -> dict[str, object]:
        calls.append(webspace_id)
        started.set()
        await release.wait()
        return {"ok": True, "materialized_payload_applied": True}

    monkeypatch.setattr(
        "adaos.services.yjs.gateway.apply_materialized_payload_to_live_room",
        _fake_apply,
    )

    async def _run() -> tuple[tuple[dict[str, object], bool], tuple[dict[str, object], bool]]:
        first = asyncio.create_task(
            node_api_module._coalesced_materialization_repair("desktop", {"scenario_id": "media_center"})
        )
        await started.wait()
        second = asyncio.create_task(
            node_api_module._coalesced_materialization_repair("desktop", {"scenario_id": "media_center"})
        )
        await asyncio.sleep(0)
        release.set()
        return await first, await second

    first, second = asyncio.run(_run())

    assert calls == ["desktop"]
    assert first[1] is False
    assert second[1] is True
    assert node_api_module._YJS_MATERIALIZATION_REPAIR_INFLIGHT == {}


def test_materialization_repair_reuses_recent_success(monkeypatch) -> None:
    node_api_module._YJS_MATERIALIZATION_REPAIR_INFLIGHT.clear()
    node_api_module._YJS_MATERIALIZATION_REPAIR_RECENT.clear()
    calls: list[str] = []

    async def _fake_apply(webspace_id: str, **_kwargs) -> dict[str, object]:
        calls.append(webspace_id)
        return {"ok": True, "materialized_payload_applied": True}

    monkeypatch.setattr(
        "adaos.services.yjs.gateway.apply_materialized_payload_to_live_room",
        _fake_apply,
    )

    async def _run():
        payload = {
            "scenario_id": "web_desktop",
            "runtime": {
                "environment": {
                    "materialization": {
                        "identity": {"source_fingerprint": "trial:sha256:release-1"}
                    }
                }
            },
        }
        first = await node_api_module._coalesced_materialization_repair(
            "desktop", payload
        )
        second = await node_api_module._coalesced_materialization_repair(
            "desktop", payload
        )
        return first, second

    first, second = asyncio.run(_run())

    assert calls == ["desktop"]
    assert first[1] is False
    assert second[1] is True


def test_exact_navigation_repair_coalesces_only_same_inflight_receipt(monkeypatch) -> None:
    node_api_module._YJS_MATERIALIZATION_REPAIR_INFLIGHT.clear()
    node_api_module._YJS_MATERIALIZATION_REPAIR_RECENT.clear()
    calls = []

    async def apply(_webspace_id, *, materialized_payload, **_kwargs):
        navigation = materialized_payload["navigation_id"]
        calls.append(navigation)
        await asyncio.sleep(0.01)
        return {"ok": True, "materialized_payload_applied": True, "navigation": navigation}

    monkeypatch.setattr("adaos.services.yjs.gateway.apply_materialized_payload_to_live_room", apply)

    async def run():
        def repair(navigation):
            return node_api_module._coalesced_materialization_repair("desktop", {
                "scenario_id": "applications", "navigation_id": navigation,
                "runtime": {"environment": {"materialization": {
                    "identity": {"source_fingerprint": "same-release"}
                }}},
            })
        first, same, newer = await asyncio.gather(repair("nav:one"), repair("nav:one"), repair("nav:two"))
        # A later transport may not have received the prior broadcast.
        later = await repair("nav:two")
        return first, same, newer, later

    first, same, newer, later = asyncio.run(run())
    assert calls == ["nav:one", "nav:two", "nav:two"]
    assert first[0]["navigation"] == same[0]["navigation"] == "nav:one"
    assert newer[0]["navigation"] == later[0]["navigation"] == "nav:two"
    assert [first[1], same[1], newer[1], later[1]] == [False, True, False, False]
    assert node_api_module._YJS_MATERIALIZATION_REPAIR_INFLIGHT == {}


def test_node_yjs_switch_scenario_endpoint_forwards_set_home(monkeypatch) -> None:
    captured: list[tuple[str, str, bool, bool, str | None, str | None, str | None]] = []
    published: list[tuple[str, str, str | None, bool, str | None]] = []

    async def _fake_switch(
        webspace_id: str,
        scenario_id: str,
        *,
        set_home: bool = False,
        wait_for_rebuild: bool = True,
        request_id: str | None = None,
        request_source: str | None = None,
        request_client: str | None = None,
    ) -> dict[str, object]:
        captured.append((webspace_id, scenario_id, set_home, wait_for_rebuild, request_id, request_source, request_client))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": scenario_id, "set_home": set_home}

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "switch_webspace_scenario", _fake_switch)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"role": kwargs.get("role"), "webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "scheduled",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "prompt_engineer_scenario",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_publish_yjs_control_event",
        lambda action, webspace_id, result, scenario_id=None: published.append(
            (action, webspace_id, scenario_id, bool(result.get("switch_skipped")), str(result.get("skip_reason") or "").strip() or None)
        ),
    )

    result = asyncio.run(
        node_api_module.node_yjs_switch_scenario(
            "phase2-node",
            node_api_module.WebspaceYjsActionRequest(
                scenario_id="prompt_engineer_scenario",
                set_home=True,
                request_id="unit-rid",
                request_source="unit.switch",
                include_runtime=True,
                include_rebuild=True,
            ),
            _fake_request(port=8899),
        )
    )

    assert captured == [
        (
            "phase2-node",
            "prompt_engineer_scenario",
            True,
            False,
            "unit-rid",
            "unit.switch",
            "http:node_yjs_switch_scenario:127.0.0.1:8899",
        )
    ]
    assert result["ok"] is True
    assert result["runtime"]["webspace_id"] == "phase2-node"
    assert result["rebuild"]["status"] == "scheduled"
    assert published == [("scenario", "phase2-node", "prompt_engineer_scenario", False, None)]


def test_node_yjs_switch_scenario_endpoint_forwards_exact_release_precondition(monkeypatch) -> None:
    captured = []

    async def switch(webspace_id, scenario_id, **kwargs):
        captured.append((webspace_id, scenario_id, kwargs))
        return {"accepted": False, "ok": False, "error": "application_release_changed"}

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "switch_webspace_scenario", switch)
    monkeypatch.setattr(node_api_module, "_publish_yjs_control_event", lambda **_: None)
    release = "sha256:" + "a" * 64
    runtime_authority = "sha256:" + "b" * 64
    result = asyncio.run(node_api_module.node_yjs_switch_scenario(
        "phase2-node", node_api_module.WebspaceYjsActionRequest(scenario_id="editor",
            expected_application_id="actual_app", expected_release_digest=release,
            expected_runtime_authority_digest=runtime_authority, navigation_id="nav:bound"),
        _fake_request(port=8899),
    ))
    assert not result["accepted"] and result["error"] == "application_release_changed"
    assert captured[0][0:2] == ("phase2-node", "editor")
    assert captured[0][2]["expected_application_id"] == "actual_app"
    assert captured[0][2]["expected_release_digest"] == release
    assert captured[0][2]["expected_runtime_authority_digest"] == runtime_authority
    assert captured[0][2]["request_id"] == "nav:bound"


def test_node_yjs_switch_scenario_endpoint_preserves_implicit_set_home(monkeypatch) -> None:
    captured: list[tuple[str, str, bool | None, bool, str | None, str | None]] = []

    async def _fake_switch(
        webspace_id: str,
        scenario_id: str,
        *,
        set_home: bool | None = None,
        wait_for_rebuild: bool = True,
        request_id: str | None = None,
        request_source: str | None = None,
        request_client: str | None = None,
    ) -> dict[str, object]:
        captured.append((webspace_id, scenario_id, set_home, wait_for_rebuild, request_source, request_client))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": scenario_id, "set_home": set_home}

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "switch_webspace_scenario", _fake_switch)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_switch_scenario(
            "phase2-node",
            node_api_module.WebspaceYjsActionRequest(scenario_id="prompt_engineer_scenario"),
            _fake_request(),
        )
    )

    assert captured == [
        (
            "phase2-node",
            "prompt_engineer_scenario",
            None,
            False,
            "api.node.yjs.switch_scenario",
            "http:node_yjs_switch_scenario:127.0.0.1:8777",
        )
    ]
    assert result["ok"] is True
    assert result["set_home"] is None


@pytest.mark.parametrize("go_home", [False, True])
def test_http_navigation_reports_an_earlier_intent_as_superseded(monkeypatch, go_home) -> None:
    from uuid import uuid4

    from adaos.services.yjs.projection_convergence import claim_navigation

    webspace = "phase2-ordered-navigation"
    stream = f"nav:browser:{uuid4().hex}"
    assert claim_navigation(webspace, f"{stream}:2")
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    request_id = f"{stream}:1"
    payload = node_api_module.WebspaceYjsActionRequest(scenario_id="applications", navigation_id=request_id)
    if go_home:
        result = asyncio.run(node_api_module.node_yjs_go_home(webspace, payload))
    else:
        result = asyncio.run(node_api_module.node_yjs_switch_scenario(webspace, payload, _fake_request()))
    assert result == {"ok": False, "accepted": False, "webspace_id": webspace,
                      "request_id": request_id, "error": "navigation_superseded"}


def test_node_yjs_switch_scenario_endpoint_can_wait_for_rebuild(monkeypatch) -> None:
    captured: list[tuple[str, str, bool | None, bool, str | None]] = []

    async def _fake_switch(
        webspace_id: str,
        scenario_id: str,
        *,
        set_home: bool | None = None,
        wait_for_rebuild: bool = True,
        request_id: str | None = None,
        request_source: str | None = None,
        request_client: str | None = None,
    ) -> dict[str, object]:
        captured.append((webspace_id, scenario_id, set_home, wait_for_rebuild, request_source))
        return {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "background_rebuild": not wait_for_rebuild,
        }

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "switch_webspace_scenario", _fake_switch)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "ready",
            "pending": False,
            "background": False,
            "action": "scenario_switch_rebuild",
            "scenario_id": "prompt_engineer_scenario",
        },
    )

    result = asyncio.run(
        node_api_module.node_yjs_switch_scenario(
            "phase2-node",
            node_api_module.WebspaceYjsActionRequest(
                scenario_id="prompt_engineer_scenario",
                wait_for_rebuild=True,
                include_rebuild=True,
            ),
            _fake_request(),
        )
    )

    assert captured == [("phase2-node", "prompt_engineer_scenario", None, False, "api.node.yjs.switch_scenario")]
    assert result["background_rebuild"] is True
    assert result["rebuild"]["status"] == "ready"


def test_node_yjs_switch_scenario_endpoint_propagates_skip_metadata(monkeypatch) -> None:
    async def _fake_switch(
        webspace_id: str,
        scenario_id: str,
        *,
        set_home: bool | None = None,
        wait_for_rebuild: bool = True,
        request_id: str | None = None,
        request_source: str | None = None,
        request_client: str | None = None,
    ) -> dict[str, object]:
        return {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "set_home": set_home,
            "background_rebuild": True,
            "switch_skipped": True,
            "skip_reason": "already_pending_rebuild",
        }

    published: list[dict[str, object]] = []

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "switch_webspace_scenario", _fake_switch)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "running",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "prompt_engineer_scenario",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_publish_yjs_control_event",
        lambda action, webspace_id, result, scenario_id=None: published.append(
            {
                "action": action,
                "webspace_id": webspace_id,
                "scenario_id": scenario_id,
                "switch_skipped": bool(result.get("switch_skipped")),
                "skip_reason": result.get("skip_reason"),
            }
        ),
    )

    result = asyncio.run(
        node_api_module.node_yjs_switch_scenario(
            "phase2-node",
            node_api_module.WebspaceYjsActionRequest(
                scenario_id="prompt_engineer_scenario",
                include_rebuild=True,
            ),
            _fake_request(),
        )
    )

    assert result["switch_skipped"] is True
    assert result["skip_reason"] == "already_pending_rebuild"
    assert result["rebuild"]["status"] == "running"
    assert published == [
        {
            "action": "scenario",
            "webspace_id": "phase2-node",
            "scenario_id": "prompt_engineer_scenario",
            "switch_skipped": True,
            "skip_reason": "already_pending_rebuild",
        }
    ]


def test_node_yjs_reload_clears_yws_guard_backoff_before_runtime_snapshot(monkeypatch) -> None:
    captured_reload: list[tuple[str, str | None, str]] = []
    guard_resets: list[tuple[str, str]] = []
    published: list[tuple[str, str, bool]] = []

    async def _fake_reload(
        webspace_id: str,
        *,
        scenario_id: str | None = None,
        action: str = "reload",
        event_payload=None,
    ) -> dict[str, object]:
        captured_reload.append((webspace_id, scenario_id, action))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "action": action}

    def _fake_clear(webspace_id: str, *, reason: str) -> dict[str, object]:
        guard_resets.append((webspace_id, reason))
        return {"ok": True, "webspace_id": webspace_id, "reason": reason, "cleared_total": 2}

    request = SimpleNamespace(
        url=SimpleNamespace(path="/api/node/yjs/webspaces/default/reload"),
        headers={},
        client=SimpleNamespace(host="127.0.0.1", port=8778),
    )

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "reload_webspace_from_scenario", _fake_reload)
    monkeypatch.setattr(node_api_module, "_clear_reload_yws_guard_state", _fake_clear)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {"webspace_id": webspace_id, "status": "ready"},
    )
    monkeypatch.setattr(
        node_api_module,
        "_publish_yjs_control_event",
        lambda action, webspace_id, result, scenario_id=None: published.append(
            (action, webspace_id, bool(result.get("yws_guard_reset")))
        ),
    )

    result = asyncio.run(
        node_api_module.node_yjs_reload(
            "default",
            node_api_module.WebspaceYjsActionRequest(scenario_id="web_desktop", recreate_room=True),
            request,
        )
    )

    assert captured_reload == [("desktop", "web_desktop", "reset")]
    assert guard_resets == [("desktop", "node_yjs_reload:reset")]
    assert result["yws_guard_reset"] == {
        "ok": True,
        "webspace_id": "desktop",
        "reason": "node_yjs_reload:reset",
        "cleared_total": 2,
    }
    assert result["runtime"]["webspace_id"] == "desktop"
    assert published == [("reload", "desktop", True)]


def test_node_yjs_builder_materialize_runs_in_owner_runtime(monkeypatch) -> None:
    captured: list[dict[str, object]] = []
    prewarmed: list[str] = []

    async def _fake_materialize(webspace_id: str, **kwargs) -> dict[str, object]:
        captured.append({"webspace_id": webspace_id, **kwargs})
        return {
            "ok": True,
            "webspace_id": webspace_id,
            "materialization_identity": {"revision": kwargs.get("revision")},
        }

    async def _fake_prewarm(webspace_id: str, **_kwargs) -> dict[str, object]:
        prewarmed.append(webspace_id)
        return {
            "ok": True,
            "ready": True,
            "webspace_id": webspace_id,
            "owner_handoff_mode": "direct_owner_loop",
        }

    request = SimpleNamespace(
        url=SimpleNamespace(path="/api/node/yjs/webspaces/desktop-dev/builder-materialize"),
        headers={"x-request-id": "builder.ui.applications.027"},
        client=SimpleNamespace(host="127.0.0.1", port=53301),
    )
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "apply_builder_revision_materialization",
        _fake_materialize,
    )
    monkeypatch.setattr(
        "adaos.services.yjs.gateway_ws.prewarm_live_webspace_room",
        _fake_prewarm,
    )

    result = asyncio.run(
        node_api_module.node_yjs_builder_materialize(
            "desktop-dev",
            node_api_module.BuilderRevisionMaterializationRequest(
                scenario_id="applications",
                revision="027",
                preview_stage="trial",
                preview_label="Exact Trial",
                source_fingerprint="fp-027",
                source_webspace_id="desktop",
                draft_id="draft.applications",
                prewarm_room=True,
            ),
            request,
        )
    )

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["delivery"] == "owner_control_api"
    assert result["materialization_identity"]["revision"] == "027"
    assert result["room_prewarm"]["ready"] is True
    assert prewarmed == ["desktop-dev"]
    assert captured[0]["webspace_id"] == "desktop-dev"
    assert captured[0]["scenario_id"] == "applications"
    assert captured[0]["revision"] == "027"
    assert captured[0]["preview_stage"] == "trial"
    assert captured[0]["preview_label"] == "Exact Trial"
    assert captured[0]["event_payload"]["source_webspace_id"] == "desktop"
    assert captured[0]["event_payload"]["_meta"]["cmd_id"] == "builder.ui.applications.027"


def test_exact_sync_builder_materialization_passes_owner_operation_to_materializer(monkeypatch):
    calls, rendered, prewarmed = [], [], []
    operation = "preview-" + "a"*16
    def admit(**kwargs):
        calls.append(kwargs)
        if kwargs["source_webspace_id"] != "desktop":
            raise ValueError("Exact source differs")
        return {"operation_id": operation}
    async def materialize(webspace_id, **kwargs):
        rendered.append((webspace_id, kwargs))
        return {"ok": True, "materialization_identity": {"revision": kwargs["revision"]}}
    async def prewarm(webspace_id, *, timeout_s):
        assert rendered and rendered[-1][0] == webspace_id
        prewarmed.append(webspace_id)
        return {"ready": True}
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr("adaos.services.builder.workbench.BuilderWorkbenchService.from_context",
                        lambda: SimpleNamespace(begin_exact_preview_materialization=admit))
    monkeypatch.setattr(node_api_module, "apply_builder_revision_materialization", materialize)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.live_webspace_room_ready", lambda *_args, **_kwargs: False)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.prewarm_live_webspace_room", prewarm)
    request = SimpleNamespace(url=SimpleNamespace(path="/api/node/yjs/webspaces/desktop-dev/builder-materialize"),
        headers={}, client=SimpleNamespace(host="127.0.0.1",port=1))
    async def run(source):
        return await node_api_module.node_yjs_builder_materialize("desktop-dev",
            node_api_module.BuilderRevisionMaterializationRequest(
                scenario_id="target", revision="002", preview_stage="prototype",
                source_webspace_id=source, exact_preview_operation=True), request)
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as rejected:
        asyncio.run(run("other"))
    assert rejected.value.status_code == 409 and not rendered and not prewarmed
    result = asyncio.run(run("desktop"))
    assert result["preview_operation_id"] == operation
    assert result["room_prewarm"]["ready"] is True and prewarmed == ["desktop-dev"]
    assert rendered[0][1]["event_payload"]["operation_id"] == operation
    assert calls[-1] == {"source_webspace_id":"desktop", "preview_webspace_id":"desktop-dev",
                         "scenario_id":"target", "stage":"prototype", "revision":"002"}


def test_new_exact_automation_selection_cannot_borrow_unrelated_rebuild(monkeypatch):
    from types import SimpleNamespace
    class Owner:
        reconciler=SimpleNamespace(describe=lambda _: {"preview_webspace_id":"desktop-dev",
            "selected_project":{"kind":"scenario","id":"target"},"desired_scenario":"target",
            "exact_target":{"stage":"automation","revision":"task.other"},"operation_id":"preview-old"})
        def exact_preview_selection(self, **kwargs):
            assert kwargs == {"source_webspace_id":"desktop","preview_webspace_id":"desktop-dev","scenario_id":"target"}
            return {"kind":"scenario","id":"target"}
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr("adaos.services.builder.workbench.BuilderWorkbenchService.from_context", lambda:Owner())
    monkeypatch.setattr(node_api_module,"describe_webspace_rebuild_state",lambda *_:pytest.fail("No current exact operation"))
    result=asyncio.run(node_api_module.node_yjs_builder_materialization_observe("desktop-dev",
        node_api_module.BuilderRevisionMaterializationRequest(scenario_id="target",revision="task.fixed",
            preview_stage="automation",source_webspace_id="desktop",exact_preview_operation=True)))
    assert result["status"]=="not_observed" and result["accepted"] is False


@pytest.mark.parametrize("condition", ["ready", "room_already_live", "transport_pending", "wrong_operation", "stale", "dependency_changed", "pending"])
def test_exact_prototype_owner_observation_restores_lost_notification_without_apply(monkeypatch, tmp_path, condition):
    from adaos.services.builder.preview_reconciler import BuilderPreviewReconciler

    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    operation, _ = reconciler.request(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
        project_kind="project", project_id="adaos_builder", desired_scenario="builder",
        target_stage="prototype", target_revision="013")
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": "desktop-dev",
        "scenario_id": "builder", "revision": "013", "source_fingerprint": "prototype_sha256_" + "a" * 64}
    active = {**identity, "user_id": "guest", "roles": [], "policy_fingerprint": None,
              "dependencies_fingerprint": "sha256_" + "b" * 64}
    rebuild = {"status": "running" if condition == "pending" else "ready", "scenario_id": "builder", "request_id": "owner-013",
        "builder_preview_receipt": {"request_id": "owner-013", "operation_id": "other" if condition == "wrong_operation" else operation["operation_id"], "identity": identity}}
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr("adaos.services.builder.workbench.BuilderWorkbenchService.from_context", lambda: SimpleNamespace(
        reconciler=reconciler, exact_preview_selection=lambda **_: {"kind": "project", "id": "adaos_builder"}))
    monkeypatch.setattr(node_api_module, "describe_webspace_rebuild_state", lambda _: rebuild)
    monkeypatch.setattr("adaos.services.builder.dev_dependencies.observe_dev_prototype_dependencies", lambda *a, **kw: {
        "ok": True, "fingerprint": "sha256:" + ("c" if condition == "dependency_changed" else "b") * 64})

    async def read(*args, **kwargs):
        return {"state": "ready", "stale": condition == "stale", "degraded": False,
            "materialization": {"current_scenario": "builder", "ready": True}, "rebuild": rebuild,
            "snapshot": {"runtime": {"environment": {"materialization": {"identity": active}}}}}

    async def forbidden(*args, **kwargs):
        pytest.fail("Exact observation must not reapply the owner's revision")

    prewarmed = []

    async def prewarm(webspace_id, *, timeout_s):
        prewarmed.append(webspace_id)
        if condition == "transport_pending":
            raise TimeoutError
        return {"ready": True}

    monkeypatch.setattr(node_api_module, "node_yjs_webspace_materialization_snapshot", read)
    monkeypatch.setattr(node_api_module, "apply_builder_revision_materialization", forbidden)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.live_webspace_room_ready",
                        lambda _webspace, *, require_transport=False: not require_transport and condition == "room_already_live")
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.prewarm_live_webspace_room", prewarm)
    result = asyncio.run(node_api_module.node_yjs_builder_materialization_observe("desktop-dev",
        node_api_module.BuilderRevisionMaterializationRequest(scenario_id="builder", revision="013", preview_stage="prototype",
            source_webspace_id="desktop", exact_preview_operation=True)))
    current = reconciler.describe("desktop")
    qualified = condition in {"ready", "room_already_live", "transport_pending"}
    assert result["accepted"] is qualified
    assert prewarmed == (["desktop-dev"] if condition in {"ready", "transport_pending"} else [])
    if qualified:
        assert current["status"] == "ready"
        assert current["review_evidence"]["ui_digest"] == "sha256:" + "a" * 64
        assert result["preview_operation_id"] == operation["operation_id"] and result["retained_owner_materialization"]
        if condition == "transport_pending":
            assert result["room_prewarm"]["reason"] == "prototype_transport_pending"
    else:
        assert current["status"] == "requested" and not current.get("review_evidence")


def test_builder_materialization_unavailable_revision_is_conflict_not_server_error(monkeypatch) -> None:
    from fastapi import HTTPException

    async def unavailable(*_args, **_kwargs):
        raise ValueError("Builder prototype revision is unavailable: 001")

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "apply_builder_revision_materialization", unavailable)
    request = SimpleNamespace(url=SimpleNamespace(path="/api/node/yjs/webspaces/test_owned-dev/builder-materialize"),
        headers={}, client=SimpleNamespace(host="127.0.0.1", port=1))
    with pytest.raises(HTTPException) as error:
        asyncio.run(node_api_module.node_yjs_builder_materialize("test_owned-dev",
            node_api_module.BuilderRevisionMaterializationRequest(scenario_id="test_owned", revision="001"), request))
    assert error.value.status_code == 409
    assert error.value.detail == "Builder prototype revision is unavailable: 001"


@pytest.mark.parametrize("condition", ["live_dev", "committed_dev", "same_identity", "no_live_room", "wrong_room", "pending_rebuild"])
def test_completed_prototype_requires_owner_identity_drift_before_recovery(monkeypatch, tmp_path, condition):
    from adaos.services.builder.preview_reconciler import BuilderPreviewReconciler

    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    target = dict(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
                  project_kind="project", project_id="adaos_builder", desired_scenario="builder",
                  target_stage="prototype", target_revision="014")
    operation, _ = reconciler.request(**target)
    operation_id = operation["operation_id"]
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": "desktop-dev",
                "scenario_id": "builder", "revision": "014", "source_fingerprint": "prototype_sha256_" + "a" * 64}
    reconciler.observe(source_webspace_id="desktop", preview_webspace_id="desktop-dev", observed_scenario="builder",
                       operation_id=operation_id, materialization_identity=identity)
    live = {**identity, "revision": None, "source_fingerprint": "dev_committed"}
    rebuild = {"status": "idle"}
    committed = None
    if condition == "same_identity":
        live = identity
    elif condition == "no_live_room":
        live = None
    elif condition == "wrong_room":
        live["webspace_id"] = "other-dev"
    elif condition == "pending_rebuild":
        rebuild = {"status": "running", "pending": True, "scenario_id": "other"}
    elif condition == "committed_dev":
        rebuild = {"status": "ready", "pending": False, "scenario_id": "builder"}
        committed = {"scenario_id": "builder", "metadata": {"materialization": {"identity": live}}}
        live = None
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr("adaos.services.builder.workbench.BuilderWorkbenchService.from_context", lambda: SimpleNamespace(
        reconciler=reconciler, exact_preview_selection=lambda **_: {"kind": "project", "id": "adaos_builder"}))
    monkeypatch.setattr(node_api_module, "describe_webspace_rebuild_state", lambda _: rebuild)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.live_webspace_materialization_identity", lambda _: live)
    monkeypatch.setattr(node_api_module, "get_webspace_rebuild_materialized_payload", lambda _: committed)

    async def forbidden(*args, **kwargs):
        pytest.fail("Exact observation cannot apply a new revision")

    monkeypatch.setattr(node_api_module, "apply_builder_revision_materialization", forbidden)
    result = asyncio.run(node_api_module.node_yjs_builder_materialization_observe("desktop-dev",
        node_api_module.BuilderRevisionMaterializationRequest(scenario_id="builder", revision="014",
            preview_stage="prototype", source_webspace_id="desktop", exact_preview_operation=True)))
    current = reconciler.describe("desktop")
    assert result["accepted"] is False
    if condition in {"live_dev", "committed_dev"}:
        assert result["status"] == "drifted" and result["preview_operation_id"] == operation_id
        assert current["review_evidence"] is None and current["exact_target"] == operation["exact_target"]
        replacement, coalesced = reconciler.request(**target, recover_operation_id=operation_id)
        assert not coalesced and replacement["operation_id"] != operation_id
    else:
        assert result["status"] == ("pending" if condition == "pending_rebuild" else "not_observed")
        assert current["status"] == "ready" and current["review_evidence"]["operation_id"] == operation_id
    with pytest.raises(ValueError, match="changed before recovery"):
        reconciler.request(**target, recover_operation_id=operation_id)


@pytest.mark.parametrize("condition", ["exact", "wrong_checkpoint", "stale_checkpoint", "different_live_generation"])
def test_ready_prototype_reopens_after_core_restart_using_the_owner_checkpoint(monkeypatch, tmp_path, condition):
    from collections import OrderedDict

    from adaos.services.builder.preview_reconciler import BuilderPreviewReconciler
    from adaos.services.yjs import projection_convergence

    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    target = {"source_webspace_id": "desktop", "preview_webspace_id": "desktop-dev",
              "project_kind": "project", "project_id": "adaos_builder", "desired_scenario": "builder",
              "target_stage": "prototype", "target_revision": "014"}
    operation, _ = reconciler.request(**target)
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": "desktop-dev",
                "scenario_id": "builder", "revision": "014", "source_fingerprint": "prototype_sha256_" + "a" * 64,
                "user_id": "guest", "roles": [], "policy_fingerprint": None, "dependencies_fingerprint": "sha256_" + "b" * 64}
    reconciler.observe(source_webspace_id="desktop", preview_webspace_id="desktop-dev", observed_scenario="builder",
                       operation_id=operation["operation_id"], materialization_identity=identity)
    checkpoint = {"complete": True, "generation": "retained", "payload_hash": "payload", "identity": identity}
    idle = {"status": "idle", "pending": False}
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "describe_webspace_rebuild_state", lambda _: idle)
    monkeypatch.setattr("adaos.services.builder.workbench.BuilderWorkbenchService.from_context", lambda: SimpleNamespace(
        reconciler=reconciler, exact_preview_selection=lambda **_: {"kind": "project", "id": "adaos_builder"}))
    monkeypatch.setattr("adaos.services.builder.dev_dependencies.observe_dev_prototype_dependencies", lambda *a, **kw: {
        "ok": True, "fingerprint": "sha256:" + "b" * 64})

    async def read(*args, **kwargs):
        observed = checkpoint
        if condition == "wrong_checkpoint":
            observed = {**checkpoint, "identity": {**identity, "source_fingerprint": "prototype_sha256_" + "c" * 64}}
        return {"state": "ready", "stale": condition == "stale_checkpoint", "degraded": False, "rebuild": idle,
                "materialization": {"ready": True, "current_scenario": "builder"},
                "snapshot": {"runtime": {"environment": {"materialization": observed}}}}

    prewarmed = []
    live = {**checkpoint, "generation": "different"} if condition == "different_live_generation" else checkpoint
    monkeypatch.setattr(projection_convergence, "_projections", OrderedDict())

    async def prewarm(webspace_id, *, timeout_s):
        prewarmed.append(webspace_id)
        projection_convergence.publish(webspace_id, {**live, "scenario_id": "builder"})
        return {"ready": True}

    monkeypatch.setattr(node_api_module, "node_yjs_webspace_materialization_snapshot", read)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.live_webspace_materialization_identity", lambda _: None)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.live_webspace_room_ready",
                        lambda _webspace, *, require_transport=False: bool(prewarmed) and not require_transport)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.prewarm_live_webspace_room", prewarm)
    result = asyncio.run(node_api_module.node_yjs_builder_materialization_observe("desktop-dev",
        node_api_module.BuilderRevisionMaterializationRequest(scenario_id="builder", revision="014", preview_stage="prototype",
            source_webspace_id="desktop", exact_preview_operation=True)))
    assert result["accepted"] is (condition == "exact")
    assert prewarmed == (["desktop-dev"] if condition in {"exact", "different_live_generation"} else [])
    if condition == "exact":
        assert result["preview_operation_id"] == operation["operation_id"]
        assert result["materialization_identity"] == identity
        assert result["source_of_truth"] == "retained_builder_preview"
        assert projection_convergence.retained_projection_contract("desktop-dev", "builder") is None
    assert reconciler.describe("desktop")["operation_id"] == operation["operation_id"]


@pytest.mark.parametrize("condition", ["ready", "stale", "wrong_revision", "target_changed", "pending", "dependency_changed"])
def test_observe_exact_automation_never_reapplies_and_prewarms_only_verified_owner_receipt(monkeypatch, condition):
    from fastapi import HTTPException
    revision = "task.validated"
    identity = {
        "schema": "adaos.materialization.identity.v1",
        "webspace_id": "desktop-dev",
        "scenario_id": "recipes",
        "revision": "task.other" if condition == "wrong_revision" else revision,
        "source_fingerprint": "automation_sha256_match",
    }
    active = {**identity, "user_id": "guest", "roles": [], "policy_fingerprint": None,
              "dependencies_fingerprint": "sha256_" + "1" * 64}
    rebuild = {
        "status": "running" if condition == "pending" else "ready",
        "scenario_id": "recipes", "request_id": "owner-exact",
        "builder_preview_receipt": {"request_id": "owner-exact", "identity": identity},
    }
    prewarmed = []
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr("adaos.services.builder.dev_dependencies.observe_dev_prototype_dependencies",
                        lambda *_args, **_kwargs: {"ok": True, "fingerprint": "sha256:" +
                            ("2" if condition == "dependency_changed" else "1") * 64})
    monkeypatch.setattr(node_api_module, "describe_webspace_rebuild_state", lambda *_: rebuild)
    monkeypatch.setattr(
        "adaos.services.builder.workbench.BuilderWorkbenchService.from_context",
        lambda: SimpleNamespace(
            existing_preview_target=lambda *_: {
                "stage": "automation", "scenario_id": "recipes",
                "revision": "task.new" if condition == "target_changed" else revision,
            },
            resolve_source_webspace_id=lambda *_: "desktop",
        ),
    )

    async def snapshot(*_args, **_kwargs):
        return {
            "state": "ready", "stale": condition == "stale", "degraded": False,
            "materialization": {"ready": True, "current_scenario": "recipes"},
            "rebuild": rebuild,
            "snapshot": {"runtime": {"environment": {"materialization": {"identity": active}}}},
        }

    async def prewarm(webspace, **kwargs):
        prewarmed.append(webspace)
        return {"ok": True, "ready": True}

    async def forbidden(*args, **kwargs):
        pytest.fail("Observation must not execute materialization")

    monkeypatch.setattr(node_api_module, "node_yjs_webspace_materialization_snapshot", snapshot)
    monkeypatch.setattr(node_api_module, "apply_builder_revision_materialization", forbidden)
    monkeypatch.setattr("adaos.services.yjs.gateway_ws.prewarm_live_webspace_room", prewarm)
    payload = node_api_module.BuilderRevisionMaterializationRequest(
        scenario_id="recipes", revision=revision, preview_stage="automation",
        source_webspace_id="desktop", prewarm_room=True,
    )
    if condition == "target_changed":
        with pytest.raises(HTTPException, match="builder_preview_target_changed"):
            asyncio.run(node_api_module.node_yjs_builder_materialization_observe("desktop-dev", payload))
    else:
        result = asyncio.run(node_api_module.node_yjs_builder_materialization_observe("desktop-dev", payload))
        assert result["accepted"] is (condition == "ready")
        if condition == "ready":
            assert result["retained_owner_materialization"] is True
            assert result["materialization_identity"] == active
            assert result["room_prewarm"]["ready"] is True
        else:
            assert result["status"] == ("pending" if condition == "pending" else "not_observed")
    assert prewarmed == (["desktop-dev"] if condition == "ready" else [])


def test_node_yjs_go_home_endpoint_uses_helper(monkeypatch) -> None:
    captured: list[tuple[str, bool, str | None, str | None]] = []
    published: list[tuple[str, str, str | None]] = []

    async def _fake_go_home(webspace_id: str, *, wait_for_rebuild: bool,
                            request_id: str | None, request_source: str | None) -> dict[str, object]:
        captured.append((webspace_id, wait_for_rebuild, request_id, request_source))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": "prompt_engineer_scenario"}

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "go_home_webspace", _fake_go_home)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "scheduled",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "prompt_engineer_scenario",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_publish_yjs_control_event",
        lambda action, webspace_id, result, scenario_id=None: published.append((action, webspace_id, scenario_id)),
    )

    result = asyncio.run(node_api_module.node_yjs_go_home("phase2-home"))

    assert captured == [("phase2-home", False, None, "api.node.yjs.go_home")]
    assert result["scenario_id"] == "prompt_engineer_scenario"
    assert "runtime" not in result
    assert "rebuild" not in result
    assert published == [("go_home", "phase2-home", "prompt_engineer_scenario")]


def test_node_yjs_go_home_endpoint_can_wait_for_rebuild(monkeypatch) -> None:
    captured: list[tuple[str, bool, str | None, str | None]] = []
    navigation_id = f"nav:browser:{'a' * 32}:3"

    async def _fake_go_home(webspace_id: str, *, wait_for_rebuild: bool,
                            request_id: str | None, request_source: str | None) -> dict[str, object]:
        captured.append((webspace_id, wait_for_rebuild, request_id, request_source))
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": "web_desktop"}

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "go_home_webspace", _fake_go_home)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "ready",
            "pending": False,
            "background": False,
            "action": "scenario_switch_rebuild",
            "scenario_id": "web_desktop",
        },
    )

    result = asyncio.run(
        node_api_module.node_yjs_go_home(
            "phase2-home",
            node_api_module.WebspaceYjsActionRequest(wait_for_rebuild=True, navigation_id=navigation_id),
        )
    )

    assert captured == [("phase2-home", False, navigation_id, "api.node.yjs.go_home")]
    assert result["scenario_id"] == "web_desktop"
    assert result["guards"]["wait_for_rebuild"] == {
        "requested": True,
        "effective": False,
        "reason": "go_home_rebuild_runs_in_background_to_protect_route_budget",
    }


def test_node_yjs_set_home_current_publishes_correct_action(monkeypatch) -> None:
    published: list[tuple[str, str, str | None]] = []
    async def _fake_set_current(webspace_id: str) -> dict[str, object]:
        return {"ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": "web_desktop"}

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "set_current_webspace_home",
        _fake_set_current,
    )
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(
        node_api_module,
        "_publish_yjs_control_event",
        lambda action, webspace_id, result, scenario_id=None: published.append((action, webspace_id, scenario_id)),
    )

    result = asyncio.run(node_api_module.node_yjs_set_home_current("phase2-home"))

    assert result["ok"] is True
    assert published == [("set_home_current", "phase2-home", "web_desktop")]


def test_node_yjs_toggle_install_endpoint_uses_desktop_service(monkeypatch) -> None:
    captured: list[tuple[str, str, bool, str]] = []

    class _Installed:
        def to_dict(self) -> dict[str, list[str]]:
            return {"apps": ["scenario:prompt_engineer_scenario"], "widgets": ["weather"]}

    class _DesktopService:
        async def toggle_install_async(self, item_type: str, item_id: str, webspace_id: str | None = None) -> None:
            captured.append((item_type, item_id, False, str(webspace_id or "")))

        async def set_install_state_async(
            self,
            item_type: str,
            item_id: str,
            *,
            installed: bool,
            webspace_id: str | None = None,
        ) -> None:
            captured.append((item_type, item_id, installed, str(webspace_id or "")))

        async def get_installed_async(self, webspace_id: str | None = None) -> _Installed:
            assert webspace_id == "desktop"
            return _Installed()

        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "desktop"
            return SimpleNamespace(
                to_dict=lambda: {
                    "installed": {"apps": ["scenario:prompt_engineer_scenario"], "widgets": ["weather"]},
                    "pinnedWidgets": [],
                }
            )

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_toggle_install(
            "default",
            node_api_module.WebspaceToggleInstallRequest(
                type="widget", id="weather", installed=True
            ),
        )
    )

    assert captured == [("widget", "weather", True, "desktop")]
    assert result["ok"] is True
    assert result["installed"]["widgets"] == ["weather"]
    assert result["runtime"]["webspace_id"] == "desktop"


def test_node_infrastate_snapshot_endpoint_returns_sectioned_stub(monkeypatch) -> None:
    captured: list[tuple[str, str, dict[str, object]]] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object]) -> dict[str, object]:
            captured.append((skill_name, tool_name, dict(payload)))
            return {"summary": {"label": "Core update", "value": "idle"}}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "get_ctx", lambda: SimpleNamespace(skills_repo=None, sql=None, git=None, paths=None, bus=None, caps=None, settings=None))
    monkeypatch.setattr(node_api_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(node_api_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(node_api_module.anyio.to_thread, "run_sync", _fake_run_sync)

    result = asyncio.run(node_api_module.node_infrastate_snapshot("default"))

    assert captured == []
    assert result["ok"] is True
    assert result["snapshot"]["full_snapshot_removed"] is True
    assert result["snapshot"]["projection"] == "lightweight_control"
    assert result["snapshot"]["summary"]["value"] == "ready"


def test_node_infrastate_snapshot_endpoint_does_not_call_tool_fallback(monkeypatch) -> None:
    captured: list[tuple[str, str, dict[str, object]]] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object]) -> dict[str, object]:
            captured.append((skill_name, tool_name, dict(payload)))
            raise RuntimeError(f"boom:{skill_name}:{tool_name}:{payload.get('webspace_id')}")

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub", node_id="hub-1"))
    monkeypatch.setattr(node_api_module, "runtime_lifecycle_snapshot", lambda: {"node_state": "ready", "reason": "ok"})
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"assessment": {"state": "nominal"}, "webspace_id": kwargs.get("webspace_id")})
    monkeypatch.setattr(node_api_module, "get_ctx", lambda: SimpleNamespace(skills_repo=None, sql=None, git=None, paths=None, bus=None, caps=None, settings=None))
    monkeypatch.setattr(node_api_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(node_api_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(node_api_module.anyio.to_thread, "run_sync", _fake_run_sync)

    result = asyncio.run(node_api_module.node_infrastate_snapshot("default"))

    assert captured == []
    assert result["ok"] is True
    assert result["degraded"] is False
    assert result["error"] is None
    assert result["snapshot"]["full_snapshot_removed"] is True
    assert result["snapshot"]["summary"]["label"] == "System"


def test_node_infrastate_action_endpoint_publishes_event_and_returns_fast_ack(monkeypatch) -> None:
    published: list[object] = []
    wait_calls: list[float] = []
    captured: list[tuple[str, str, dict[str, object]]] = []

    class _FakeBus:
        def publish(self, event) -> None:
            published.append(event)

        async def wait_for_idle(self, timeout: float = 0.0) -> bool:
            wait_calls.append(timeout)
            return True

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object]) -> dict[str, object]:
            captured.append((skill_name, tool_name, dict(payload)))
            return {
                "summary": {"label": "Infra State", "value": "ready"},
                "last_refresh_ts": 123.0,
                "ui_state": {
                    "last_action": "select_node",
                    "last_result": {
                        "ok": True,
                        "operation_id": "op-node-select",
                    },
                },
            }

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(skills_repo=None, sql=None, git=None, paths=None, bus=_FakeBus(), caps=None, settings=None),
    )
    monkeypatch.setattr(node_api_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(node_api_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(node_api_module.anyio.to_thread, "run_sync", _fake_run_sync)

    result = asyncio.run(
        node_api_module.node_infrastate_action(
            node_api_module.InfrastateActionRequest(
                id="select_node",
                webspace_id="default",
                node_id="member-1",
            )
        )
    )

    assert len(published) == 1
    assert getattr(published[0], "type", "") == "infrastate.action"
    assert getattr(published[0], "payload", {})["node_id"] == "member-1"
    assert wait_calls == [2.5]
    assert captured == []
    assert result["ok"] is True
    assert result["action"] == "select_node"
    assert result["operation_id"] is None
    assert result["result"]["deferred_snapshot"] is True
    assert result["result"]["full_snapshot_removed"] is True
    assert result["snapshot"] == {}


def test_node_infrastate_action_scenario_hard_pull_returns_fast_ack(monkeypatch) -> None:
    published: list[object] = []
    wait_calls: list[float] = []

    class _FakeBus:
        def publish(self, event) -> None:
            published.append(event)

        async def wait_for_idle(self, timeout: float = 0.0) -> bool:
            wait_calls.append(timeout)
            return True

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs) -> dict[str, object]:
            raise AssertionError("scenario hard pull fallback must not force a full infrastate snapshot")

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(skills_repo=None, sql=None, git=None, paths=None, bus=_FakeBus(), caps=None, settings=None),
    )
    monkeypatch.setattr(node_api_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(node_api_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)

    result = asyncio.run(
        node_api_module.node_infrastate_action(
            node_api_module.InfrastateActionRequest(
                id="scenario_hard_pull",
                name="new_face_vision",
                request_id="req-123",
                webspace_id="default",
            )
        )
    )

    assert len(published) == 1
    assert getattr(published[0], "type", "") == "infrastate.action"
    event_payload = getattr(published[0], "payload", {})
    assert event_payload["name"] == "new_face_vision"
    assert event_payload["request_id"] == "req-123"
    assert wait_calls == [2.5]
    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["action"] == "scenario_hard_pull"
    assert result["name"] == "new_face_vision"
    assert result["request_id"] == "req-123"
    assert result["result"]["deferred_snapshot"] is True
    assert result["snapshot"] == {}


def test_node_skill_event_publish_endpoint_publishes_generic_event(monkeypatch) -> None:
    published: list[object] = []

    class _FakeBus:
        def publish(self, event) -> None:
            published.append(event)

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(bus=_FakeBus()),
    )

    result = asyncio.run(
        node_api_module.node_skill_event_publish(
            node_api_module.SkillEventPublishRequest(
                event_type="custom.location.requested",
                payload={"city": "Berlin"},
                webspace_id="default",
                node_id="member-1",
                _meta={"trace_id": "trace-1"},
            )
        )
    )

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["event_type"] == "custom.location.requested"
    assert len(published) == 1
    event = published[0]
    assert getattr(event, "type", "") == "custom.location.requested"
    assert getattr(event, "source", "") == "api.node"
    payload = getattr(event, "payload", {})
    assert payload["city"] == "Berlin"
    assert payload["webspace_id"] == "desktop"
    assert payload["node_id"] == "member-1"
    assert payload["target_node_id"] == "member-1"
    assert payload["_meta"]["webspace_id"] == "desktop"
    assert payload["_meta"]["target_node_id"] == "member-1"
    assert payload["_meta"]["trace_id"] == "trace-1"


@pytest.mark.parametrize(
    "metadata",
    [
        {"invocation_ref": {"schema": "adaos.invocation.ref.v1"}},
        {"event": {"invocation_ref": {"schema": "adaos.invocation.ref.v1"}}},
    ],
)
@pytest.mark.parametrize("metadata_source", ["payload", "request"])
def test_node_skill_event_publish_rejects_unverified_invocation_reference(
    monkeypatch, metadata, metadata_source
) -> None:
    published: list[object] = []

    class _FakeBus:
        def publish(self, event) -> None:
            published.append(event)

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(bus=_FakeBus()),
    )
    event_payload = {"city": "Berlin"}
    request = {
        "event_type": "custom.location.requested",
        "payload": event_payload,
        "webspace_id": "default",
    }
    if metadata_source == "payload":
        event_payload["_meta"] = metadata
    else:
        request["_meta"] = metadata

    with pytest.raises(node_api_module.HTTPException) as rejected:
        asyncio.run(
            node_api_module.node_skill_event_publish(
                node_api_module.SkillEventPublishRequest(**request)
            )
        )

    assert rejected.value.status_code == 403
    assert rejected.value.detail == "node_event_invocation_ref_untrusted"
    assert published == []


def test_node_infrastate_action_marketplace_install_returns_fast_operation_ack(monkeypatch) -> None:
    published: list[object] = []
    wait_calls: list[float] = []
    submitted: list[dict[str, object]] = []

    class _FakeBus:
        def publish(self, event) -> None:
            published.append(event)

        async def wait_for_idle(self, timeout: float = 0.0) -> bool:
            wait_calls.append(timeout)
            return True

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(skills_repo=None, sql=None, git=None, paths=None, bus=_FakeBus(), caps=None, settings=None),
    )

    def _submit_marketplace_install_action(payload, **kwargs):
        submitted.append({"payload": payload, **kwargs})
        return {
            "operation_id": "op-scenario-install",
            "target_kind": "scenario",
            "target_id": "prompt_engineer_scenario",
            "status": "accepted",
        }

    monkeypatch.setattr(node_api_module, "submit_marketplace_install_action", _submit_marketplace_install_action)

    result = asyncio.run(
        node_api_module.node_infrastate_action(
            node_api_module.InfrastateActionRequest(
                id="marketplace_install",
                webspace_id="default",
                value={
                    "kind": "scenario",
                    "id": "prompt_engineer_scenario",
                },
            )
        )
    )

    assert published == []
    assert wait_calls == []
    assert len(submitted) == 1
    assert submitted[0]["payload"]["value"]["kind"] == "scenario"
    assert submitted[0]["payload"]["value"]["id"] == "prompt_engineer_scenario"
    assert submitted[0]["webspace_id"] == "desktop"
    assert submitted[0]["initiator_kind"] == "api.node"
    assert submitted[0]["ctx"] is not None
    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["action"] == "marketplace_install"
    assert result["operation_id"] == "op-scenario-install"
    assert result["result"]["operation"]["target_id"] == "prompt_engineer_scenario"
    assert result["snapshot"] == {}


def test_node_infra_access_action_endpoint_runs_skill_tools(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(skills_repo=None, sql=None, git=None, paths=None, bus=None, caps=None, settings=None),
    )

    class _FakeSkillManager:
        def __init__(self, *args, **kwargs) -> None:
            self.calls: list[tuple[str, str, dict]] = []

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object]):
            self.calls.append((skill_name, tool_name, dict(payload)))
            if tool_name == "issue_codex_connection":
                return {
                    "ok": True,
                    "session_id": "sess-1",
                    "access_token": "secret",
                }
            if tool_name in {"get_snapshot", "refresh_snapshot"}:
                return {
                    "ok": True,
                    "summary": {"label": "Active MCP credentials"},
                }
            return {"ok": True}

    manager = _FakeSkillManager()
    monkeypatch.setattr(node_api_module, "SkillManager", lambda *args, **kwargs: manager)
    monkeypatch.setattr(node_api_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)

    async def _fake_run_sync(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(node_api_module.anyio.to_thread, "run_sync", _fake_run_sync)

    result = asyncio.run(
        node_api_module.node_infra_access_action(
            node_api_module.InfraAccessActionRequest(
                id="issue_codex_session",
                webspace_id="default",
                capability_profile="ProfileOpsRead",
                ttl_seconds=600,
            )
        )
    )

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["action"] == "issue_codex_session"
    assert result["result"]["session_id"] == "sess-1"
    assert result["snapshot"]["summary"]["label"] == "Active MCP credentials"
    assert manager.calls == [
        (
            "infra_access_skill",
            "issue_codex_connection",
            {
                "webspace_id": "desktop",
                "target_id": None,
                "capability_profile": "ProfileOpsRead",
                "ttl_seconds": 600,
            },
        ),
        (
            "infra_access_skill",
            "get_snapshot",
            {
                "webspace_id": "desktop",
                "target_id": None,
            },
        ),
    ]


def test_node_yjs_set_home_requires_scenario_id(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))

    result = asyncio.run(node_api_module.node_yjs_set_home("phase2-home", node_api_module.WebspaceYjsActionRequest()))

    assert result["ok"] is False
    assert result["accepted"] is False
    assert result["error"] == "scenario_id_required"


def test_node_yjs_ensure_dev_endpoint_forwards_requested_id_and_title(monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    async def _fake_ensure_dev(scenario_id: str, *, requested_id: str | None = None, title: str | None = None) -> dict[str, object]:
        captured.append(
            {
                "scenario_id": scenario_id,
                "requested_id": requested_id,
                "title": title,
            }
        )
        return {
            "ok": True,
            "accepted": True,
            "created": False,
            "webspace_id": requested_id or "dev_prompt_engineer_scenario",
            "scenario_id": scenario_id,
            "home_scenario": scenario_id,
        }

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "ensure_dev_webspace_for_scenario", _fake_ensure_dev)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_ensure_dev(
            node_api_module.WebspaceYjsActionRequest(
                scenario_id="prompt_engineer_scenario",
                requested_id="dev_prompt",
                title="Prompt IDE",
            )
        )
    )

    assert captured == [
        {
            "scenario_id": "prompt_engineer_scenario",
            "requested_id": "dev_prompt",
            "title": "Prompt IDE",
        }
    ]
    assert result["ok"] is True
    assert result["runtime"]["webspace_id"] == "dev_prompt"


def test_node_yjs_webspaces_endpoint_returns_manifest_listing(monkeypatch) -> None:
    from adaos.services.workspaces import index
    from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW, WebspaceRelationshipRegistry

    index.ensure_workspace("desktop")
    WebspaceRelationshipRegistry().ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW)
    index.set_workspace_manifest("desktop", display_name="Desktop", kind="workspace",
                                 home_scenario="web_desktop", source_mode="workspace")
    index.ensure_workspace("desktop-dev")
    index.set_workspace_manifest("desktop-dev", display_name="Prompt IDE", kind="dev",
                                 home_scenario="prompt_engineer_scenario", source_mode="dev")
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))

    result = asyncio.run(node_api_module.node_yjs_webspaces())

    assert result["ok"] is True
    assert result["accepted"] is True
    items = {item["id"]: item for item in result["items"]}
    assert items["desktop"]["title"] == "Desktop"
    assert items["desktop-dev"]["kind"] == "dev"
    assert items["desktop-dev"]["home_scenario"] == "prompt_engineer_scenario"


def test_node_yjs_create_webspace_endpoint_uses_service(monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    class _Svc:
        async def create(self, requested_id, title, *, scenario_id="web_desktop", scenario_ref=None, dev=False):
            captured.append(
                {
                    "requested_id": requested_id,
                    "title": title,
                    "scenario_id": scenario_id,
                    "scenario_ref": scenario_ref,
                    "dev": dev,
                }
            )
            return SimpleNamespace(
                id="preview-space",
                title=title or "Preview Space",
                created_at=123.0,
                kind="dev" if dev else "workspace",
                home_scenario=scenario_id,
                source_mode="dev" if dev else "workspace",
            )

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "WebspaceService", _Svc)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_create_webspace(
            node_api_module.WebspaceCreateRequest(
                id="preview-space",
                title="Preview Space",
                scenario_id="prompt_engineer_scenario",
                dev=True,
            )
        )
    )

    assert captured == [
        {
            "requested_id": "preview-space",
            "title": "Preview Space",
            "scenario_id": "prompt_engineer_scenario",
            "scenario_ref": None,
            "dev": True,
        }
    ]
    assert result["ok"] is True
    assert result["webspace"]["id"] == "preview-space"
    assert result["runtime"]["webspace_id"] == "preview-space"


def test_node_yjs_update_webspace_endpoint_uses_service(monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    class _Svc:
        async def update_metadata(self, webspace_id, *, title=None, home_scenario=None):
            captured.append(
                {
                    "webspace_id": webspace_id,
                    "title": title,
                    "home_scenario": home_scenario,
                }
            )
            return SimpleNamespace(
                id=webspace_id,
                title=title or "Desktop",
                created_at=123.0,
                kind="workspace",
                home_scenario=home_scenario or "web_desktop",
                source_mode="workspace",
            )

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "WebspaceService", _Svc)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_update_webspace(
            "default",
            node_api_module.WebspaceUpdateRequest(
                title="Desktop",
                home_scenario="prompt_engineer_scenario",
            ),
        )
    )

    assert captured == [
        {
            "webspace_id": "desktop",
            "title": "Desktop",
            "home_scenario": "prompt_engineer_scenario",
        }
    ]
    assert result["ok"] is True
    assert result["webspace"]["home_scenario"] == "prompt_engineer_scenario"
    assert result["runtime"]["webspace_id"] == "desktop"


def test_node_yjs_webspace_state_endpoint_returns_operational_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_operational_state",
        lambda webspace_id: _awaitable(
            SimpleNamespace(
                to_dict=lambda: {
                    "webspace_id": webspace_id,
                    "kind": "dev",
                    "source_mode": "dev",
                    "home_scenario": "prompt_engineer_scenario",
                    "current_scenario": "prompt_engineer_runtime",
                    "current_matches_home": False,
                }
            )
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_validation_state",
        lambda webspace_id: _awaitable(
            {
                "webspace_id": webspace_id,
                "source_mode": "dev",
                "stored_home_scenario": "prompt_engineer_scenario",
                "home_scenario": "prompt_engineer_scenario",
                "current_scenario": "prompt_engineer_runtime",
                "stored_home_scenario_exists": True,
                "home_scenario_exists": True,
                "current_scenario_exists": True,
                "degraded": False,
                "validation_reason": None,
                "recommended_action": None,
            }
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_overlay_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "source": "workspace_manifest_overlay",
            "has_overlay": True,
            "has_installed": True,
            "has_pinned_widgets": True,
            "has_topbar": False,
            "has_page_schema": False,
            "installed": {"apps": ["scenario:prompt_engineer_runtime"], "widgets": []},
            "pinned_widgets": [{"id": "infra-status", "type": "visual.metricTile"}],
            "topbar": [],
            "page_schema": {},
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_projection_state",
        lambda webspace_id: _awaitable(
            {
                "webspace_id": webspace_id,
                "target_scenario": "prompt_engineer_runtime",
                "target_space": "dev",
                "active_scenario": "prompt_engineer_runtime",
                "active_space": "dev",
                "active_matches_target": True,
                "base_rule_count": 2,
                "scenario_rule_count": 1,
            }
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "ready",
            "pending": False,
            "background": False,
            "action": "scenario_switch_rebuild",
            "scenario_id": "prompt_engineer_runtime",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        lambda webspace_id, rebuild_state=None: _awaitable(
            {
                "ready": True,
                "webspace_id": webspace_id,
                "current_scenario": "prompt_engineer_runtime",
                "has_desktop_page_schema": True,
                "has_catalog_apps": True,
                "has_catalog_widgets": True,
                "catalog_counts": {"apps": 3, "widgets": 2},
                "compatibility_caches": {
                    "client_fallback_readable": True,
                    "present_count": 3,
                    "required_count": 3,
                    "complete": True,
                    "switch_writes_enabled": False,
                    "legacy_fallback_active": False,
                    "runtime_removal_ready": True,
                    "runtime_removal_blockers": [],
                },
            }
        ),
    )
    class _DesktopService:
        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "dev_prompt"
            return SimpleNamespace(
                to_dict=lambda: {
                    "installed": {"apps": ["scenario:prompt_engineer_runtime"], "widgets": []},
                    "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile"}],
                    "topbar": [{"id": "home", "label": "Home"}],
                    "pageSchema": {
                        "id": "desktop-custom",
                        "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                        "widgets": [],
                    },
                }
            )

    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(node_api_module.node_yjs_webspace_state("dev_prompt"))

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["webspace"]["webspace_id"] == "dev_prompt"
    assert result["validation"]["current_scenario_exists"] is True
    assert result["overlay"]["has_pinned_widgets"] is True
    assert result["overlay"]["pinned_widgets"][0]["id"] == "infra-status"
    assert result["overlay"]["topbar"] == []
    assert result["desktop"]["pinnedWidgets"][0]["id"] == "infra-status"
    assert result["desktop"]["pageSchema"]["id"] == "desktop-custom"
    assert result["webspace"]["source_mode"] == "dev"
    assert result["projection"]["active_scenario"] == "prompt_engineer_runtime"
    assert result["rebuild"]["status"] == "ready"
    assert result["webspace"]["current_scenario"] == "prompt_engineer_runtime"
    assert result["validation"]["degraded"] is False
    assert result["materialization"]["ready"] is True
    assert result["materialization"]["catalog_counts"]["apps"] == 3
    assert result["runtime"]["webspace_id"] == "dev_prompt"


def test_node_yjs_webspace_rebuild_state_endpoint_returns_lightweight_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "running",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "infrascope",
            "request_id": "req-bench-1",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "yjs_sync_runtime_snapshot",
        lambda **kwargs: {"role": kwargs.get("role"), "webspace_id": kwargs.get("webspace_id")},
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_rebuild_state("default"))

    assert result == {
        "ok": True,
        "accepted": True,
        "webspace_id": "desktop",
        "rebuild": {
            "webspace_id": "desktop",
            "status": "running",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "infrascope",
            "request_id": "req-bench-1",
        },
    }


def test_node_yjs_webspace_materialization_state_endpoint_returns_lightweight_snapshot(monkeypatch) -> None:
    webspace_id = "lightweight-materialization-probe"
    configuration_reads = []

    def load_configuration():
        configuration_reads.append("hub")
        return SimpleNamespace(role="hub")

    monkeypatch.setattr(node_api_module, "load_config", load_configuration)
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "running",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "infrascope",
            "request_id": "req-bench-1",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        lambda webspace_id, rebuild_state=None, verify_live=False, recover_persisted=False: _awaitable(
            {
                "ready": False,
                "webspace_id": webspace_id,
                "current_scenario": "infrascope",
                "readiness_state": "interactive",
                "missing_branches": ["data.desktop"],
            }
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "yjs_sync_runtime_snapshot",
        lambda **kwargs: {"role": kwargs.get("role"), "webspace_id": kwargs.get("webspace_id")},
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_materialization_state(webspace_id))

    assert configuration_reads == []
    assert result.pop("convergence")["state"] == "unpublished"
    assert result == {
        "ok": True,
        "accepted": True,
        "webspace_id": webspace_id,
        "materialization": {
            "ready": False,
            "webspace_id": webspace_id,
            "current_scenario": "infrascope",
            "readiness_state": "interactive",
            "missing_branches": ["data.desktop"],
        },
        "live_verification": False,
        "rebuild": {
            "webspace_id": webspace_id,
            "status": "running",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "infrascope",
            "request_id": "req-bench-1",
        },
    }
    detailed = asyncio.run(node_api_module.node_yjs_webspace_materialization_state(webspace_id, include_runtime=True))
    assert configuration_reads == ["hub"]
    assert detailed["runtime"] == {"role": "hub", "webspace_id": webspace_id}


@pytest.mark.parametrize("cache_state", ["empty", "previous_home", "checkpoint_behind", "previous_home_finalizing"])
def test_materialization_preflight_observes_ready_persisted_snapshot(monkeypatch, cache_state) -> None:
    from adaos.services.yjs import projection_convergence

    workspace = f"materialization-preflight-{cache_state.replace('_', '-')}"
    rebuild = {"webspace_id": workspace, "status": "idle", "pending": False}
    if cache_state != "empty":
        previous = "nav:previous-home"
        rebuild = {"webspace_id": workspace, "status": "ready", "pending": False, "request_id": previous,
                   "materialization": {"ready": True, "current_scenario": "applications"}}
        projection = {"scenario_id": "web_desktop", "complete": True,
                      "generation": "current-home", "payload_hash": "current-home"}
        if cache_state == "previous_home_finalizing":
            rebuild.update(status="running", pending=True, action="scenario_switch_rebuild")
            convergence = projection_convergence
            assert convergence.claim_navigation(workspace, previous, target=convergence.NavigationTarget("applications"))
            selector = convergence.confirm_navigation_selection(workspace, previous, "applications")
            assert convergence.mark_navigation_selector_persistence(selector, "ready")
            convergence.publish(workspace, {"scenario_id": "applications", "complete": True,
                                            "generation": "old-home", "payload_hash": "old-home", "navigation_id": previous})
            projection["identity"] = {"schema": "adaos.materialization.identity.v1", "webspace_id": workspace,
                                      "scenario_id": "web_desktop"}
            convergence.publish_workspace_selection(workspace, projection, launch_surfaces=[],
                                                     previous_basis=convergence.runtime_refresh_basis(workspace),
                                                     settled_request=previous)
        else:
            projection_convergence.publish(workspace, projection)

    async def _persisted_snapshot(*_args, **_kwargs):
        return {
            "ui": {
                "current_scenario": "applications" if cache_state == "checkpoint_behind" else "web_desktop",
                "application": {
                    "desktop": {
                        "pageSchema": {"id": "desktop", "widgets": []},
                        "topbar": [],
                    },
                    "modals": {
                        "apps_catalog": {},
                        "widgets_catalog": {},
                    },
                },
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "desktop": {},
                "installed": {"apps": [], "widgets": []},
            },
            "registry": {},
        }

    monkeypatch.setattr(
        node_api_module,
        "_read_yjs_materialization_snapshot",
        _persisted_snapshot,
    )

    result = asyncio.run(
        node_api_module._describe_yjs_materialization(
            workspace,
            rebuild_state=rebuild,
            recover_persisted=True,
        )
    )

    if cache_state == "checkpoint_behind":
        assert result["ready"] is False
    else:
        assert result["ready"] is True
        assert result["current_scenario"] == "web_desktop"
        assert result["snapshot_source"] == "disk_snapshot_preflight"


@pytest.mark.parametrize("migrate", [False, True])
def test_node_yjs_webspace_materialization_snapshot_returns_live_branches(monkeypatch, migrate) -> None:
    from adaos.services.yjs.scenario_projection import migrate_effective_branches

    fake_state = {
        "ui": _FakeMap(
            {
                "current_scenario": "web_desktop",
                "application": {
                    "desktop": {"pageSchema": {"id": "desktop", "widgets": [{"id": "w1"}]}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                },
            }
        ),
        "data": _FakeMap(
            {
                "catalog": {"apps": [{"id": "app-1"}, {"id": "scenario:beta", "application_id": "beta",
                    "runtime_selection": {"release_digest": "sha256:" + "b" * 64}}], "widgets": [{"id": "w1"}]},
                "desktop": {"installed": {"apps": ["app-1"], "widgets": ["w1"]}},
                "installed": {"apps": ["app-1"], "widgets": ["w1"]},
                "nodes": {"hub-1": {"weather": {"current": {"city": "Moscow"}}}},
            }
        ),
        "registry": _FakeMap({"scenarios": {"hub-1": {"web_desktop": {"title": "Desktop"}}}}),
        "runtime": _FakeMap(
            {
                "environment": {
                    "materialization": {
                        "identity": {
                            "application_id": "web_desktop",
                            "application_release_digest": "sha256:release",
                        }
                    }
                }
            }
        ),
    }

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {"webspace_id": webspace_id, "status": "ready"},
    )
    describe_calls: list[dict[str, object]] = []

    def _fake_describe_materialization(
        webspace_id: str,
        rebuild_state=None,
        verify_live: bool = False,
    ):
        describe_calls.append(
            {
                "webspace_id": webspace_id,
                "rebuild_state": rebuild_state,
                "verify_live": verify_live,
            }
        )
        return _awaitable(
            {
                "ready": True,
                "webspace_id": webspace_id,
                "readiness_state": "ready",
                "missing_branches": [],
            }
        )

    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        _fake_describe_materialization,
    )
    read_calls: list[dict[str, object]] = []

    doc = pytest.importorskip("y_py").YDoc()
    with doc.begin_transaction() as txn:
        for root, entries in fake_state.items():
            target = doc.get_map(root)
            for key, value in entries.items():
                target.set(txn, key, value)
    if migrate:
        assert migrate_effective_branches(doc)

    @asynccontextmanager
    async def _fake_async_read_ydoc(*_args, **kwargs):
        read_calls.append(dict(kwargs))
        yield doc

    monkeypatch.setattr(node_api_module, "async_read_ydoc", _fake_async_read_ydoc)
    monkeypatch.setattr(
        node_api_module,
        "yjs_sync_runtime_snapshot",
        lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")},
    )

    result = asyncio.run(
        node_api_module.node_yjs_webspace_materialization_snapshot("default", include_runtime=True, scope="full")
    )

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["webspace_id"] == "desktop"
    assert result["snapshot_scope"] == "full"
    assert result["materialization"]["ready"] is True
    assert result["snapshot"]["ui"]["application"]["desktop"]["pageSchema"]["id"] == "desktop"
    assert "application_projections" not in result["snapshot"]["ui"]
    assert result["snapshot"]["data"]["catalog"]["widgets"][0]["id"] == "w1"
    assert result["snapshot"]["data"]["catalog"]["apps"] == [{"id": "app-1"}]
    assert result["snapshot"]["data"]["catalog"]["applicationLaunchers"] == "principal"
    assert result["snapshot"]["data"]["installed"]["widgets"] == ["w1"]
    assert result["snapshot"]["registry"]["scenarios"]["hub-1"]["web_desktop"]["title"] == "Desktop"
    assert result["snapshot"]["runtime"]["environment"]["materialization"]["identity"]["application_id"] == "web_desktop"
    assert result["runtime"]["webspace_id"] == "desktop"
    assert describe_calls
    assert all(call["verify_live"] is False for call in describe_calls)

    essential = asyncio.run(node_api_module.node_yjs_webspace_materialization_snapshot("default"))
    assert essential["snapshot_scope"] == "essential"
    assert sorted(essential["snapshot"]["data"].keys()) == ["catalog", "desktop", "installed", "nodes", "webspaces"]
    assert essential["snapshot"]["data"]["nodes"]["hub-1"]["weather"]["current"]["city"] == "Moscow"
    assert essential["snapshot"]["registry"] == {}
    assert essential["snapshot"]["runtime"]["environment"]["materialization"]["identity"]["application_release_digest"] == "sha256:release"
    assert len(describe_calls) == 2
    assert all(call["verify_live"] is False for call in describe_calls)
    assert read_calls
    assert all(call.get("prefer_live_room") is False for call in read_calls)


def test_early_materialization_snapshot_backfills_exact_trial_authority(
    monkeypatch,
    tmp_path,
) -> None:
    from adaos.services.applications import store as store_module
    from adaos.services.workspaces import index as workspace_index

    selection = SimpleNamespace(
        application_id="web_desktop",
        release_digest="sha256:management-beta",
    )
    release = SimpleNamespace(
        project_release=SimpleNamespace(
            components=[SimpleNamespace(kind="scenario", artifact_id="web_desktop")]
        )
    )
    fake_store = SimpleNamespace(
        get_runtime_selection=lambda webspace_id, application_id: (
            selection
            if (webspace_id, application_id) == ("desktop", "web_desktop")
            else (_ for _ in ()).throw(FileNotFoundError())
        ),
        get_release=lambda application_id, release_digest: (
            release
            if (application_id, release_digest)
            == ("web_desktop", "sha256:management-beta")
            else (_ for _ in ()).throw(FileNotFoundError())
        ),
    )
    monkeypatch.setattr(store_module, "ApplicationStore", lambda _root: fake_store)
    monkeypatch.setattr(workspace_index, "get_workspace", lambda _webspace_id: None)
    monkeypatch.setattr(
        node_api_module,
        "get_ctx",
        lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)),
    )

    snapshot = node_api_module._attach_exact_snapshot_application_authority(
        "desktop",
        {
            "ui": {"current_scenario": "web_desktop", "application": {}},
            "runtime": {"environment": {"materialization": {}}},
        },
    )

    identity = snapshot["runtime"]["environment"]["materialization"]["identity"]
    assert identity["application_id"] == "web_desktop"
    assert identity["application_release_digest"] == "sha256:management-beta"


def test_node_yjs_webspace_path_reads_live_nested_projection(monkeypatch) -> None:
    fake_state = {
        "data": _FakeMap(
            {
                "subscription_status": {
                    "current": {"value": "builder"},
                    "resources": {"items": [{"resource": "codex.api.tokens", "used_30d": 5398516}]},
                }
            }
        )
    }
    read_calls: list[dict[str, object]] = []

    def _fake_async_read_ydoc(*_args, **kwargs):
        read_calls.append(dict(kwargs))
        return _FakeAsyncDoc(fake_state)

    monkeypatch.setattr(node_api_module, "async_read_ydoc", _fake_async_read_ydoc)

    result = asyncio.run(
        node_api_module.node_yjs_webspace_path(
            "default",
            path="data/subscription_status/resources",
            max_bytes=4096,
        )
    )

    assert result["available"] is True
    assert result["webspace_id"] == "desktop"
    assert result["value"]["items"][0]["resource"] == "codex.api.tokens"
    assert result["value"]["items"][0]["used_30d"] == 5398516
    assert result["payload_bytes"] > 0
    assert len(result["fingerprint"]) == 64
    assert read_calls == [{"prefer_live_room": True}]


def test_node_yjs_webspace_path_omits_oversized_value(monkeypatch) -> None:
    fake_state = {"data": _FakeMap({"large": {"body": "x" * 2048}})}
    monkeypatch.setattr(
        node_api_module,
        "async_read_ydoc",
        lambda *_args, **_kwargs: _FakeAsyncDoc(fake_state),
    )

    result = asyncio.run(
        node_api_module.node_yjs_webspace_path(
            "desktop",
            path="data/large",
            max_bytes=1024,
        )
    )

    assert result["available"] is False
    assert result["reason"] == "payload_too_large"
    assert result["found"] is True
    assert result["value"] is None
    assert result["payload_bytes"] > result["max_bytes"]


def test_workspace_path_reads_only_the_effective_launcher_catalog(monkeypatch) -> None:
    from fastapi import HTTPException
    from adaos.services.workspaces import index

    exact = {"id": "scenario:beta", "application_id": "beta", "application_release_digest": "sha256:" + "b" * 64}
    ambient = {"id": "scenario:ambient"}
    state = {"ui": _FakeMap({"application_projections": {"retained": exact}}),
             "data": _FakeMap({"catalog": {"apps": [ambient, exact]}})}
    monkeypatch.setattr(node_api_module, "async_read_ydoc", lambda *_args, **_kwargs: _FakeAsyncDoc(state))
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda *_: SimpleNamespace(effective_source_mode="workspace"))
    parent = asyncio.run(node_api_module.node_yjs_webspace_path("desktop", path="data/catalog", max_bytes=4096))
    items = asyncio.run(node_api_module.node_yjs_webspace_path("desktop", path="data/catalog/apps", max_bytes=4096))
    assert parent["value"] == {"apps": [ambient], "applicationLaunchers": "principal"}
    assert items["value"] == [ambient]
    with pytest.raises(HTTPException, match="path must address an effective branch"):
        asyncio.run(node_api_module.node_yjs_webspace_path("desktop", path="ui/application_projections", max_bytes=4096))
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda *_: SimpleNamespace(effective_source_mode="dev"))
    development = asyncio.run(node_api_module.node_yjs_webspace_path("desktop", path="data/catalog/apps", max_bytes=4096))
    assert development["value"] == [ambient, exact]


def test_node_yjs_webspace_materialization_snapshot_returns_degraded_on_timeout(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "idle",
            "materialization": {
                "ready": True,
                "webspace_id": webspace_id,
                "observed_at": 123.0,
                "snapshot_source": "rebuild:ready",
            },
        },
    )
    monkeypatch.setattr(node_api_module, "_YJS_MATERIALIZATION_SNAPSHOT_TIMEOUT_S", 0.001)

    async def _slow_snapshot(*_args, **_kwargs):
        await asyncio.sleep(0.05)
        return {"ui": {"application": {}}, "data": {}, "registry": {}}

    monkeypatch.setattr(node_api_module, "_read_yjs_materialization_snapshot", _slow_snapshot)
    monkeypatch.setattr(
        node_api_module,
        "yjs_sync_runtime_snapshot",
        lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")},
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_materialization_snapshot("default"))

    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["state"] == "degraded"
    assert result["reason"] == "ystore_read_timeout"
    assert result["source"] == "rebuild_cache"
    assert result["stale"] is True
    assert result["seed_health"]["state"] == "degraded"
    assert result["seed_health"]["reason"] == "ystore_read_timeout"
    assert result["materialization"]["ready"] is False


def test_node_yjs_webspace_materialization_snapshot_validates_disk_snapshot(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "ready",
            "pending": False,
            "materialization": {
                "ready": True,
                "webspace_id": webspace_id,
                "readiness_state": "ready",
                "missing_branches": [],
                "observed_at": 123.0,
            },
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        lambda webspace_id, rebuild_state=None, verify_live=False: _awaitable(
            {
                "ready": True,
                "webspace_id": webspace_id,
                "readiness_state": "ready",
                "missing_branches": [],
            }
        ),
    )

    async def _partial_snapshot(*_args, **_kwargs):
        return {
            "ui": {},
            "data": {"desktop": {"installed": {"apps": [], "widgets": []}}},
            "registry": {},
        }

    monkeypatch.setattr(node_api_module, "_read_yjs_materialization_snapshot", _partial_snapshot)
    monkeypatch.setattr(
        node_api_module,
        "yjs_sync_runtime_snapshot",
        lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")},
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_materialization_snapshot("default"))

    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["state"] == "degraded"
    assert result["source"] == "disk_snapshot"
    assert result["reason"] == "degraded"
    assert result["materialization"]["ready"] is False
    assert result["materialization"]["snapshot_source"] == "disk_snapshot"
    assert "ui.application" in result["materialization"]["missing_branches"]
    assert "data.catalog.apps" in result["materialization"]["missing_branches"]
    assert "data.installed.apps" in result["materialization"]["missing_branches"]


def test_node_yjs_webspace_materialization_snapshot_uses_detached_live_room_payload_before_stale_disk(
    monkeypatch,
) -> None:
    from adaos.services.yjs import gateway as gateway_module

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_operational_state",
        lambda webspace_id: _awaitable(
            SimpleNamespace(
                webspace_id=webspace_id,
                current_scenario="web_desktop",
                effective_home_scenario="web_desktop",
            )
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "ready",
            "pending": False,
            "scenario_id": "web_desktop",
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        lambda webspace_id, rebuild_state=None, verify_live=False: _awaitable(
            {
                "ready": True,
                "webspace_id": webspace_id,
                "current_scenario": "web_desktop",
                "readiness_state": "ready",
                "missing_branches": [],
            }
        ),
    )
    monkeypatch.setattr(
        gateway_module,
        "live_webspace_materialized_payload",
        lambda webspace_id: {
            "scenario_id": "web_desktop",
            "application": {
                "desktop": {"pageSchema": {"id": "desktop", "widgets": []}},
                "modals": {"apps_catalog": {}, "widgets_catalog": {}},
            },
            "catalog": {"apps": [], "widgets": []},
            "desktop": {},
            "installed": {"apps": [], "widgets": []},
            "metadata": {"materialization": {}},
        },
    )

    async def _unexpected_snapshot_read(*_args, **_kwargs):
        raise AssertionError("detached live-room payload must avoid native YDoc read")

    monkeypatch.setattr(
        node_api_module,
        "_read_yjs_materialization_snapshot",
        _unexpected_snapshot_read,
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_materialization_snapshot("desktop"))

    assert result["degraded"] is False
    assert result["state"] == "ready"
    assert result["source"] == "live_room_materialized_payload"
    assert result["reason"] == "live_room_materialized_payload"
    assert result["materialization"]["ready"] is True
    assert result["materialization"]["snapshot_validation"]["snapshot_source"] == "live_room_materialized_payload"
    assert result["snapshot"]["ui"]["application"]["desktop"]["pageSchema"]["id"] == "desktop"


def test_node_yjs_webspace_materialization_snapshot_degrades_on_scenario_mismatch(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_operational_state",
        lambda webspace_id: _awaitable(
            SimpleNamespace(
                webspace_id=webspace_id,
                current_scenario=None,
                effective_home_scenario="web_desktop",
            )
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "ready",
            "pending": False,
            "scenario_id": "web_desktop",
            "materialization": {
                "ready": True,
                "webspace_id": webspace_id,
                "current_scenario": "web_desktop",
                "readiness_state": "ready",
                "missing_branches": [],
                "observed_at": 123.0,
            },
        },
    )
    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        lambda webspace_id, rebuild_state=None, verify_live=False: _awaitable(
            {
                "ready": True,
                "webspace_id": webspace_id,
                "current_scenario": "web_desktop",
                "readiness_state": "ready",
                "missing_branches": [],
            }
        ),
    )

    async def _mismatched_snapshot(*_args, **_kwargs):
        return {
            "ui": {
                "current_scenario": "prompt_engineer_scenario",
                "application": {
                    "desktop": {"pageSchema": {"id": "prompt_ide", "widgets": []}},
                    "modals": {"apps_catalog": {}, "widgets_catalog": {}},
                },
            },
            "data": {
                "catalog": {"apps": [], "widgets": []},
                "desktop": {"installed": {"apps": [], "widgets": []}},
                "installed": {"apps": [], "widgets": []},
            },
            "registry": {},
        }

    monkeypatch.setattr(node_api_module, "_read_yjs_materialization_snapshot", _mismatched_snapshot)
    monkeypatch.setattr(
        node_api_module,
        "yjs_sync_runtime_snapshot",
        lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")},
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_materialization_snapshot("default"))

    assert result["degraded"] is True
    assert result["state"] == "degraded"
    assert result["materialization"]["ready"] is False
    assert result["materialization"]["materialization_mismatch"] is True
    assert result["materialization"]["current_scenario"] == "prompt_engineer_scenario"
    assert result["materialization"]["expected_current_scenario"] == "web_desktop"
    assert "ui.current_scenario" in result["materialization"]["missing_branches"]


def test_node_yjs_webspace_rebuild_state_endpoint_includes_cached_materialization(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_rebuild_state",
        lambda webspace_id: {
            "webspace_id": webspace_id,
            "status": "running",
            "pending": True,
            "background": True,
            "action": "scenario_switch_rebuild",
            "scenario_id": "infrascope",
            "request_id": "req-bench-2",
            "materialization": {
                "ready": False,
                "webspace_id": webspace_id,
                "current_scenario": "infrascope",
                "readiness_state": "pending_structure",
                "missing_branches": ["ui.application"],
                "snapshot_source": "rebuild:running",
                "stale": True,
            },
        },
    )

    result = asyncio.run(node_api_module.node_yjs_webspace_rebuild_state("default"))

    assert result["rebuild"]["materialization"]["readiness_state"] == "pending_structure"
    assert result["rebuild"]["materialization"]["snapshot_source"] == "rebuild:running"


def test_describe_yjs_materialization_prefers_cached_rebuild_snapshot_while_pending(monkeypatch) -> None:
    result = asyncio.run(
        node_api_module._describe_yjs_materialization(
            "desktop",
            rebuild_state={
                "webspace_id": "desktop",
                "status": "running",
                "pending": True,
                "materialization": {
                    "ready": False,
                    "webspace_id": "desktop",
                    "current_scenario": "infrascope",
                    "readiness_state": "hydrating",
                    "missing_branches": ["data.catalog.apps"],
                    "snapshot_source": "semantic_rebuild:structure",
                    "observed_at": 123.0,
                    "stale": False,
                },
            },
        )
    )

    assert result["readiness_state"] == "hydrating"
    assert result["snapshot_source"] == "rebuild_cache"
    assert result["stale_reason"] == "rebuild_pending"


def test_describe_yjs_materialization_reports_ready_readiness_and_no_missing_branches(monkeypatch) -> None:
    fake_state = {
        "ui": _FakeMap(
            {
                "current_scenario": "prompt_engineer_scenario",
                "application": {
                    "desktop": {
                        "pageSchema": {"id": "desktop", "widgets": [{"id": "main-widget"}]},
                        "topbar": [{"id": "home"}],
                    },
                    "modals": {
                        "apps_catalog": {"title": "Apps"},
                        "widgets_catalog": {"title": "Widgets"},
                    },
                },
                "scenarios": {
                    "hub-1": {
                        "prompt_engineer_scenario": {
                            "application": {
                                "desktop": {
                                    "pageSchema": {"id": "node-desktop"},
                                },
                            },
                        },
                    }
                },
            }
        ),
        "registry": _FakeMap(
            {
                "scenarios": {
                    "hub-1": {
                        "prompt_engineer_scenario": {
                            "modals": ["node-modal"],
                        }
                    }
                }
            }
        ),
        "data": _FakeMap(
            {
                "catalog": {
                    "apps": [{"id": "prompt_ide"}],
                    "widgets": [{"id": "weather"}],
                },
                "desktop": _FakeYJson(
                    {
                        "pageSchema": {"id": "desktop", "widgets": [{"id": "main-widget"}]},
                    }
                ),
                "installed": {
                    "apps": ["scenario:prompt_engineer_scenario"],
                    "widgets": ["weather"],
                },
                "scenarios": {
                    "hub-1": {
                        "prompt_engineer_scenario": {
                            "catalog": {
                                "apps": [{"id": "node-app"}],
                            }
                        }
                    }
                },
            }
        ),
    }

    monkeypatch.setattr(node_api_module, "async_read_ydoc", lambda *_args, **_kwargs: _FakeAsyncDoc(fake_state))
    monkeypatch.setattr(node_api_module, "_local_node_id", lambda: "hub-1")

    result = asyncio.run(node_api_module._describe_yjs_materialization("default", verify_live=True))

    assert result["ready"] is True
    assert result["readiness_state"] == "ready"
    assert result["missing_branches"] == []
    assert result["compatibility_caches"]["complete"] is True
    assert result["compatibility_caches"]["client_fallback_readable"] is True
    assert result["compatibility_caches"]["runtime_removal_ready"] is True
    assert result["has_data_desktop"] is True
    assert result["has_installed_apps"] is True
    assert result["has_installed_widgets"] is True
    assert result["installed_counts"] == {"apps": 1, "widgets": 1}


def test_describe_yjs_materialization_reports_partial_installed_as_missing(monkeypatch) -> None:
    fake_state = {
        "ui": _FakeMap(
            {
                "current_scenario": "prompt_engineer_scenario",
                "application": {
                    "desktop": {
                        "pageSchema": {"id": "desktop", "widgets": [{"id": "main-widget"}]},
                    },
                    "modals": {
                        "apps_catalog": {"title": "Apps"},
                        "widgets_catalog": {"title": "Widgets"},
                    },
                },
            }
        ),
        "registry": _FakeMap({}),
        "data": _FakeMap(
            {
                "catalog": {
                    "apps": [{"id": "prompt_ide"}],
                    "widgets": [{"id": "weather"}],
                },
                "desktop": {},
                "installed": {},
            }
        ),
    }

    monkeypatch.setattr(node_api_module, "async_read_ydoc", lambda *_args, **_kwargs: _FakeAsyncDoc(fake_state))

    result = asyncio.run(node_api_module._describe_yjs_materialization("default", verify_live=True))

    assert result["ready"] is False
    assert result["readiness_state"] == "hydrating"
    assert result["has_data_desktop"] is True
    assert result["has_installed_apps"] is False
    assert result["has_installed_widgets"] is False
    assert "data.installed.apps" in result["missing_branches"]
    assert "data.installed.widgets" in result["missing_branches"]
    assert "effective_materialization_not_ready" in result["compatibility_caches"]["runtime_removal_blockers"]


def test_describe_yjs_materialization_reports_hydrating_readiness_and_missing_branches(monkeypatch) -> None:
    fake_state = {
        "ui": _FakeMap(
            {
                "current_scenario": "prompt_engineer_scenario",
                "application": {
                    "desktop": {
                        "pageSchema": {"id": "desktop", "widgets": [{"id": "main-widget"}]},
                    },
                },
            }
        ),
        "data": _FakeMap(
            {
                "catalog": {
                    "widgets": [{"id": "weather"}],
                }
            }
        ),
    }

    monkeypatch.setattr(node_api_module, "async_read_ydoc", lambda *_args, **_kwargs: _FakeAsyncDoc(fake_state))

    result = asyncio.run(node_api_module._describe_yjs_materialization("default", verify_live=True))

    assert result["ready"] is False
    assert result["readiness_state"] == "hydrating"
    assert "data.catalog.apps" in result["missing_branches"]
    assert "ui.application.modals.apps_catalog" in result["missing_branches"]
    assert result["compatibility_caches"]["runtime_removal_ready"] is False
    assert "effective_materialization_not_ready" in result["compatibility_caches"]["runtime_removal_blockers"]


def test_describe_compatibility_caches_reports_runtime_removal_ready_when_runtime_is_clean(monkeypatch) -> None:
    result = node_api_module._describe_compatibility_caches(
        current_scenario="prompt_engineer_scenario",
        has_scenario_ui_application=True,
        has_scenario_registry_entry=True,
        has_scenario_catalog=True,
        effective_ready=True,
        rebuild_state={"resolver": {"legacy_fallback": False}},
    )

    assert result["present_count"] == 3
    assert result["required_count"] == 3
    assert result["complete"] is True
    assert result["client_fallback_readable"] is True
    assert result["runtime_removal_ready"] is True
    assert result["runtime_removal_blockers"] == []


def test_describe_compatibility_caches_reports_runtime_removal_blockers(monkeypatch) -> None:
    result = node_api_module._describe_compatibility_caches(
        current_scenario="prompt_engineer_scenario",
        has_scenario_ui_application=False,
        has_scenario_registry_entry=True,
        has_scenario_catalog=False,
        effective_ready=False,
        rebuild_state={"resolver": {"legacy_fallback": True}},
    )

    assert result["client_fallback_readable"] is False
    assert result["switch_writes_enabled"] is False
    assert result["legacy_fallback_active"] is True
    assert result["runtime_removal_ready"] is False
    assert set(result["runtime_removal_blockers"]) == {
        "effective_materialization_not_ready",
        "resolver_legacy_fallback_active",
    }


def test_describe_webspace_operational_state_prefers_manifest_overlay(monkeypatch) -> None:
    row = SimpleNamespace(
        title="Desktop",
        effective_kind="workspace",
        effective_source_mode="workspace",
        is_dev=False,
        home_scenario="web_desktop",
        effective_home_scenario="web_desktop",
        has_current_scenario_overlay=True,
        current_scenario_overlay="infrascope",
    )

    monkeypatch.setattr(webspace_runtime_module.workspace_index, "get_workspace", lambda webspace_id: row)
    monkeypatch.setattr(webspace_runtime_module.workspace_index, "ensure_workspace", lambda webspace_id: row)
    monkeypatch.setattr(
        webspace_runtime_module,
        "try_read_live_map_value",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("live room must not override the workspace manifest")
        ),
    )
    monkeypatch.setattr(
        webspace_runtime_module,
        "async_read_ydoc",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("async_read_ydoc should not run when live room is readable")),
    )

    result = asyncio.run(webspace_runtime_module.describe_webspace_operational_state("default"))

    assert result.webspace_id == "default"
    assert result.current_scenario == "infrascope"
    assert result.effective_home_scenario == "web_desktop"


def test_describe_webspace_operational_state_keeps_sqlite_off_event_loop(monkeypatch) -> None:
    row = SimpleNamespace(
        title="Desktop",
        effective_kind="workspace",
        effective_source_mode="workspace",
        is_dev=False,
        home_scenario="web_desktop",
        effective_home_scenario="web_desktop",
        has_current_scenario_overlay=True,
        current_scenario_overlay="infrascope",
    )
    read_started = threading.Event()
    release_read = threading.Event()
    read_finished = threading.Event()

    def _slow_get_workspace(_webspace_id: str):
        read_started.set()
        release_read.wait(timeout=1.0)
        read_finished.set()
        return row

    monkeypatch.setattr(webspace_runtime_module.workspace_index, "get_workspace", _slow_get_workspace)
    monkeypatch.setattr(
        webspace_runtime_module,
        "_build_webspace_validation",
        lambda **_kwargs: {
            "stored_home_scenario_exists": True,
            "home_scenario_exists": True,
            "current_scenario_exists": True,
            "degraded": False,
            "validation_reason": None,
            "recommended_action": None,
        },
    )

    async def _run() -> bool:
        describe_task = asyncio.create_task(
            webspace_runtime_module.describe_webspace_operational_state("default")
        )
        while not read_started.is_set():
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.01)
        responsive_during_read = not read_finished.is_set()
        release_read.set()
        await describe_task
        return responsive_during_read

    assert asyncio.run(_run()) is True


def test_switch_webspace_scenario_defers_pointer_to_atomic_materialization(monkeypatch) -> None:
    row = SimpleNamespace(
        effective_kind="workspace",
        effective_source_mode="workspace",
        effective_home_scenario="web_desktop",
        is_dev=False,
    )
    scheduled: list[dict[str, object]] = []
    live_mutations: list[str] = []
    describe_calls = {"count": 0}

    async def _fake_operational_state(_webspace_id: str):
        return SimpleNamespace(
            current_scenario="web_desktop",
            effective_home_scenario="web_desktop",
        )

    def _fake_describe_rebuild(_webspace_id: str) -> dict[str, object]:
        describe_calls["count"] += 1
        if describe_calls["count"] == 1:
            return {"status": "idle", "pending": False, "scenario_id": "web_desktop"}
        return {
            "request_id": "req-live-1",
            "status": "scheduled",
            "pending": True,
            "background": True,
            "scenario_id": "infrascope",
        }

    monkeypatch.setattr(webspace_runtime_module, "describe_webspace_operational_state", _fake_operational_state)
    monkeypatch.setattr(webspace_runtime_module.workspace_index, "get_workspace", lambda webspace_id: row)
    monkeypatch.setattr(webspace_runtime_module.workspace_index, "ensure_workspace", lambda webspace_id: row)
    monkeypatch.setattr(
        webspace_runtime_module.workspace_index,
        "set_workspace_current_scenario_overlay",
        lambda webspace_id, scenario_id, **_kwargs: row,
    )
    monkeypatch.setattr(webspace_runtime_module, "_scenario_switch_mode", lambda: "pointer_only")
    monkeypatch.setattr(webspace_runtime_module, "_scenario_exists_for_switch", lambda scenario_id, space="workspace": True)
    monkeypatch.setattr(
        webspace_runtime_module,
        "mutate_live_room",
        lambda webspace_id, mutator, **_kwargs: (live_mutations.append(str(webspace_id)), True)[1],
    )
    monkeypatch.setattr(
        webspace_runtime_module,
        "async_get_ydoc",
        lambda _webspace_id: (_ for _ in ()).throw(AssertionError("async_get_ydoc should not run on live-room pointer fast path")),
    )
    monkeypatch.setattr(webspace_runtime_module, "_schedule_scenario_switch_rebuild", lambda *args, **kwargs: scheduled.append(dict(kwargs)))
    monkeypatch.setattr(webspace_runtime_module, "describe_webspace_rebuild_state", _fake_describe_rebuild)
    monkeypatch.setattr(webspace_runtime_module, "_set_webspace_rebuild_status_if_current", lambda *args, **kwargs: None)

    result = asyncio.run(
        webspace_runtime_module.switch_webspace_scenario(
            "default",
            "infrascope",
            wait_for_rebuild=False,
        )
    )

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["background_rebuild"] is True
    assert result["scenario_switch_mode"] == "pointer_only"
    assert live_mutations == []
    assert len(scheduled) == 1
    assert scheduled[0]["scenario_id"] == "infrascope"
    assert scheduled[0]["scenario_resolution"] == "explicit"
    assert scheduled[0]["switch_mode"] == "pointer_only"
    assert isinstance(scheduled[0]["switch_timings_ms"], dict)
    assert "defer_switch_pointer" in result["timings_ms"]
    assert "write_switch_pointer" not in result["timings_ms"]
    assert "open_doc" not in result["timings_ms"]


def test_node_yjs_desktop_state_endpoint_returns_snapshot(monkeypatch) -> None:
    class _DesktopService:
        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "desktop"
            return SimpleNamespace(
                to_dict=lambda: {
                    "installed": {"apps": ["scenario:web_desktop"], "widgets": ["weather"]},
                    "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile"}],
                    "topbar": [{"id": "home", "label": "Home"}],
                    "pageSchema": {
                        "id": "desktop",
                        "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                        "widgets": [],
                    },
                }
            )

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(node_api_module.node_yjs_desktop_state("default"))

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["desktop"]["installed"]["widgets"] == ["weather"]
    assert result["desktop"]["pinnedWidgets"][0]["id"] == "infra-status"
    assert result["desktop"]["topbar"][0]["id"] == "home"
    assert result["desktop"]["pageSchema"]["id"] == "desktop"
    assert result["runtime"]["webspace_id"] == "desktop"


def test_scoped_launcher_catalog_reads_the_authenticated_desktop_without_materializing(monkeypatch) -> None:
    from adaos.services import desktop_applications

    principal = object()
    seen = []

    def observe(webspace_id, caller):
        seen.append((webspace_id, caller))
        return [{'id': 'scenario:editor'}]

    monkeypatch.setattr(node_api_module, "current_desktop_principal", lambda: principal)
    monkeypatch.setattr(desktop_applications, "desktop_application_launchers", observe)
    monkeypatch.setattr(node_api_module, "load_config", lambda: pytest.fail("unexpected inventory read"))
    response = asyncio.run(node_api_module.node_yjs_catalog_state("default", "apps", "application_launchers"))
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert json.loads(response.body)["items"] == [{'id': 'scenario:editor'}]
    assert seen == [("desktop", principal)]


def test_node_yjs_catalog_state_endpoint_returns_items_and_materialization(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api_module,
        "_describe_yjs_materialization",
        lambda webspace_id, rebuild_state=None: _awaitable(
            {
                "ready": False,
                "webspace_id": webspace_id,
                "current_scenario": "web_desktop",
                "has_desktop_page_schema": False,
                "has_catalog_apps": False,
                "has_catalog_widgets": True,
                "catalog_counts": {"apps": 0, "widgets": 2},
                "compatibility_caches": {
                    "client_fallback_readable": False,
                    "present_count": 1,
                    "required_count": 3,
                    "complete": False,
                    "switch_writes_enabled": False,
                    "legacy_fallback_active": False,
                    "runtime_removal_ready": False,
                    "runtime_removal_blockers": ["effective_materialization_not_ready"],
                },
            }
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "_read_live_catalog_items",
        lambda webspace_id, kind: _awaitable(
            [
                {
                    "id": "weather",
                    "title": "Weather",
                    "node_id": "member-1",
                    "node_label": "Node 1",
                    "node_compact_label": "N1",
                    "node_color": "#F28E2B",
                    "node_index": 1,
                    "node_local_id": "weather",
                }
            ]
            if kind == "widgets"
            else []
        ),
    )
    class _DesktopService:
        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "desktop"
            return SimpleNamespace(
                installed=SimpleNamespace(apps=[], widgets=["weather"]),
                pinned_widgets=[{"id": "weather", "type": "visual.metricTile"}],
            )

    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(node_api_module.node_yjs_catalog_state("default", "widgets"))

    assert result["ok"] is True
    assert result["accepted"] is True
    assert result["kind"] == "widgets"
    assert result["items"][0]["id"] == "weather"
    assert result["items"][0]["installType"] == "widget"
    assert result["items"][0]["installed"] is True
    assert result["items"][0]["pinned"] is True
    assert result["items"][0]["node_id"] == "member-1"
    assert result["items"][0]["node_label"] == "Node 1"
    assert result["items"][0]["node_compact_label"] == "N1"
    assert result["items"][0]["node_index"] == 1
    assert result["items"][0]["node_local_id"] == "weather"
    assert result["materialization"]["ready"] is False
    assert result["rebuild"]["webspace_id"] == "desktop"
    assert result["runtime"]["webspace_id"] == "desktop"


def test_materialize_catalog_items_uses_matching_materialized_payload_when_live_catalog_empty(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "_read_live_catalog_items", lambda webspace_id, kind: _awaitable([]))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_operational_state",
        lambda webspace_id: _awaitable(
            SimpleNamespace(
                webspace_id=webspace_id,
                current_scenario=None,
                effective_home_scenario="web_desktop",
            )
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "get_webspace_rebuild_materialized_payload",
        lambda webspace_id: {
            "schema": "adaos.webspace.materialized_payload.v1",
            "webspace_id": webspace_id,
            "scenario_id": "web_desktop",
            "application": {},
            "catalog": {
                "apps": [
                    {
                        "id": "weather_app",
                        "title": "Weather",
                        "icon": "cloud-outline",
                        "launchModal": "weather_modal",
                        "version": "0.3.0",
                        "release_stage": "beta",
                        "source_authority": "dev",
                        "component_update": {"notice_id": "update.weather", "stage": "beta"},
                        "_adaos": {
                            "component": {"type": "skill", "id": "weather_skill"},
                            "version": "0.3.0",
                        },
                    }
                ],
                "widgets": [],
            },
            "installed": {"apps": ["weather_app"], "widgets": []},
            "desktop": {"installed": {"apps": ["weather_app"], "widgets": []}},
            "registry": {"widgets": [], "modals": []},
            "webio": {},
            "routing": {},
        },
    )

    class _DesktopService:
        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "desktop"
            return SimpleNamespace(
                installed=SimpleNamespace(apps=["weather_app"], widgets=[]),
                pinned_widgets=[],
                pinned_applications=["weather_app"],
            )

    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)

    result = asyncio.run(node_api_module._materialize_catalog_items("desktop", "apps"))

    assert result[0]["id"] == "weather_app"
    assert result[0]["installed"] is True
    assert result[0]["pinnable"] is True
    assert result[0]["pinned"] is True
    assert result[0]["icon"] == "cloud-outline"
    assert result[0]["version"] == "0.3.0"
    assert result[0]["release_stage"] == "beta"
    assert result[0]["source_authority"] == "dev"
    assert result[0]["component_update"]["notice_id"] == "update.weather"
    assert result[0]["_adaos"]["component"] == {"type": "skill", "id": "weather_skill"}


def test_materialize_catalog_items_rejects_mismatched_materialized_payload(monkeypatch) -> None:
    monkeypatch.setattr(node_api_module, "_read_live_catalog_items", lambda webspace_id, kind: _awaitable([]))
    monkeypatch.setattr(
        node_api_module,
        "describe_webspace_operational_state",
        lambda webspace_id: _awaitable(
            SimpleNamespace(
                webspace_id=webspace_id,
                current_scenario=None,
                effective_home_scenario="web_desktop",
            )
        ),
    )
    monkeypatch.setattr(
        node_api_module,
        "get_webspace_rebuild_materialized_payload",
        lambda webspace_id: {
            "schema": "adaos.webspace.materialized_payload.v1",
            "webspace_id": webspace_id,
            "scenario_id": "prompt_engineer_scenario",
            "application": {},
            "catalog": {"apps": [{"id": "prompt_app", "title": "Prompt"}], "widgets": []},
            "installed": {"apps": ["prompt_app"], "widgets": []},
            "desktop": {"installed": {"apps": ["prompt_app"], "widgets": []}},
            "registry": {"widgets": [], "modals": []},
            "webio": {},
            "routing": {},
        },
    )

    class _DesktopService:
        async def get_snapshot_async(self, webspace_id: str | None = None):
            return SimpleNamespace(installed=SimpleNamespace(apps=[], widgets=[]), pinned_widgets=[])

    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)

    result = asyncio.run(node_api_module._materialize_catalog_items("desktop", "apps"))

    assert result == []


def test_read_live_catalog_items_clones_yjs_map_like_catalog(monkeypatch) -> None:
    state = {
        "data": _FakeMap(
            {
                "catalog": _FakeYJson(
                    {
                        "apps": [
                            {
                                "id": "weather_app",
                                "title": "Weather",
                                "launchModal": "weather_modal",
                            }
                        ],
                        "widgets": [
                            {
                                "id": "weather",
                                "title": "Weather",
                                "type": "visual.metricTile",
                            }
                        ],
                    }
                )
            }
        )
    }
    captured: list[tuple[str, dict[str, object]]] = []

    def _fake_read_ydoc(webspace_id: str, **kwargs: object) -> _FakeAsyncDoc:
        captured.append((webspace_id, dict(kwargs)))
        return _FakeAsyncDoc(state)

    monkeypatch.setattr(node_api_module, "async_read_ydoc", _fake_read_ydoc)

    result = asyncio.run(node_api_module._read_live_catalog_items("desktop-dev", "apps"))

    assert captured == [("desktop-dev", {})]
    assert result == [
        {
            "id": "weather_app",
            "title": "Weather",
            "launchModal": "weather_modal",
        }
    ]


def test_node_yjs_set_pinned_widgets_endpoint_uses_desktop_service(monkeypatch) -> None:
    captured: list[tuple[list[dict[str, object]], str]] = []

    class _DesktopService:
        def set_pinned_widgets_with_live_room(self, pinned_widgets: list[dict[str, object]], webspace_id: str | None = None) -> None:
            captured.append((list(pinned_widgets), str(webspace_id or "")))

        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "desktop"
            return SimpleNamespace(
                to_dict=lambda: {
                    "installed": {"apps": [], "widgets": ["weather"]},
                    "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile"}],
                    "topbar": [{"id": "home", "label": "Home"}],
                    "pageSchema": {
                        "id": "desktop",
                        "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                        "widgets": [],
                    },
                }
            )

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_set_pinned_widgets(
            "default",
            node_api_module.WebspacePinnedWidgetsRequest(
                pinnedWidgets=[{"id": "infra-status", "type": "visual.metricTile"}]
            ),
        )
    )

    assert captured == [
        (
            [{"id": "infra-status", "type": "visual.metricTile"}],
            "desktop",
        )
    ]
    assert result["ok"] is True
    assert result["desktop"]["pinnedWidgets"][0]["id"] == "infra-status"
    assert result["runtime"]["webspace_id"] == "desktop"


def test_node_yjs_update_desktop_endpoint_uses_granular_updates(monkeypatch) -> None:
    captured: list[tuple[str, object, str | None]] = []

    class _DesktopService:
        async def get_snapshot_async(self, webspace_id: str | None = None):
            assert webspace_id == "desktop"
            return WebDesktopSnapshot(
                installed=WebDesktopInstalled(apps=["scenario:web_desktop"], widgets=["weather"]),
                pinned_widgets=[{"id": "infra-status", "type": "visual.metricTile"}],
                topbar=[{"id": "home", "label": "Home"}],
                page_schema={"id": "desktop", "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]}, "widgets": []},
                icon_order=["scenario:web_desktop"],
                widget_order=["weather"],
                hidden_sections=["node:member-01"],
            )

        def set_installed_with_live_room(self, installed, webspace_id: str | None = None) -> None:
            captured.append(("installed", installed.to_dict(), webspace_id))

        def set_pinned_widgets_with_live_room(self, pinned_widgets, webspace_id: str | None = None) -> None:
            captured.append(("pinnedWidgets", list(pinned_widgets), webspace_id))

        def set_topbar_with_live_room(self, topbar, webspace_id: str | None = None) -> None:
            captured.append(("topbar", list(topbar), webspace_id))

        def set_page_schema_with_live_room(self, page_schema, webspace_id: str | None = None) -> None:
            captured.append(("pageSchema", dict(page_schema), webspace_id))

        def set_icon_order_with_live_room(self, icon_order, webspace_id: str | None = None) -> None:
            captured.append(("iconOrder", list(icon_order), webspace_id))

        def set_widget_order_with_live_room(self, widget_order, webspace_id: str | None = None) -> None:
            captured.append(("widgetOrder", list(widget_order), webspace_id))

        def set_hidden_sections_with_live_room(self, hidden_sections, webspace_id: str | None = None) -> None:
            captured.append(("hiddenSections", list(hidden_sections), webspace_id))

    monkeypatch.setattr(node_api_module, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api_module, "WebDesktopService", _DesktopService)
    monkeypatch.setattr(node_api_module, "yjs_sync_runtime_snapshot", lambda **kwargs: {"webspace_id": kwargs.get("webspace_id")})

    result = asyncio.run(
        node_api_module.node_yjs_update_desktop(
            "default",
            node_api_module.WebspaceDesktopUpdateRequest(
                topbar=[{"id": "overlay-home", "label": "Overlay Home"}],
                pageSchema={
                    "id": "desktop-custom",
                    "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                    "widgets": [{"id": "desktop-widgets", "type": "desktop.widgets", "area": "main"}],
                },
                iconOrder=["scenario:web_desktop"],
                widgetOrder=["infra-status"],
            ),
        )
    )

    assert captured == [
        ("topbar", [{"id": "overlay-home", "label": "Overlay Home"}], "desktop"),
        (
            "pageSchema",
            {
                "id": "desktop-custom",
                "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                "widgets": [{"id": "desktop-widgets", "type": "desktop.widgets", "area": "main"}],
            },
            "desktop",
        ),
        ("iconOrder", ["scenario:web_desktop"], "desktop"),
        ("widgetOrder", ["infra-status"], "desktop"),
    ]
    assert result["ok"] is True
    assert result["runtime"]["webspace_id"] == "desktop"


def test_node_cli_yjs_control_action_includes_set_home(monkeypatch) -> None:
    captured: list[dict[str, object]] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            captured.append(
                {
                    "path": kwargs.get("path"),
                    "body": dict(kwargs.get("body") or {}),
                }
            )
            or (200, {"ok": True, "accepted": True, "webspace_id": "phase2-home", "scenario_id": "prompt_engineer_scenario"})
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_control_action(
        action="scenario",
        webspace="phase2-home",
        scenario_id="prompt_engineer_scenario",
        set_home=True,
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == [
        {
            "path": "/api/node/yjs/webspaces/phase2-home/scenario",
            "body": {"scenario_id": "prompt_engineer_scenario", "set_home": True},
        }
    ]
    assert rendered[-1][1] is True


def test_node_cli_scenario_command_omits_set_home_when_flag_is_absent(monkeypatch) -> None:
    captured: list[dict[str, object]] = []

    monkeypatch.setattr(
        node_cli_module,
        "_node_yjs_control_action",
        lambda **kwargs: captured.append(dict(kwargs)),
    )

    node_cli_module.node_yjs_scenario(
        webspace="phase2-home",
        scenario_id="prompt_engineer_scenario",
        set_home=False,
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == [
        {
            "action": "scenario",
            "webspace": "phase2-home",
            "scenario_id": "prompt_engineer_scenario",
            "set_home": None,
            "control": "http://127.0.0.1:8080",
            "json_output": True,
        }
    ]


def test_node_cli_control_action_prints_timings(monkeypatch) -> None:
    echoed: list[str] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            200,
            {
                "ok": True,
                "accepted": True,
                "webspace_id": "phase2-home",
                "scenario_id": "prompt_engineer_scenario",
                "scenario_switch_mode": "pointer_first",
                "switch_skipped": True,
                "skip_reason": "already_pending_rebuild",
                "background_rebuild": True,
                "timings_ms": {"load_scenario": 1.25, "total": 4.5},
                "rebuild_timings_ms": {"projection_refresh": 2.0, "total": 6.0},
                "phase_timings_ms": {"time_to_accept": 4.5, "time_to_full_hydration": 10.5},
                "apply_summary": {
                    "branch_count": 6,
                    "changed_branches": 2,
                    "unchanged_branches": 4,
                    "failed_branches": 0,
                    "changed_paths": ["ui.application", "registry.merged"],
                },
                "rebuild": {
                    "status": "running",
                    "pending": True,
                    "background": True,
                    "action": "scenario_switch_rebuild",
                    "scenario_id": "prompt_engineer_scenario",
                    "resolver": {
                        "source": "loader:workspace",
                        "legacy_fallback": False,
                        "cache_hit": True,
                    },
                    "apply_summary": {
                        "branch_count": 6,
                        "changed_branches": 1,
                        "unchanged_branches": 5,
                        "failed_branches": 0,
                        "changed_paths": ["ui.application"],
                    },
                },
            },
        ),
    )
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._node_yjs_control_action(
        action="scenario",
        webspace="phase2-home",
        scenario_id="prompt_engineer_scenario",
        set_home=None,
        control="http://127.0.0.1:8080",
        json_output=False,
    )

    assert any("switch: mode=pointer_first skipped=yes background=yes reason=already_pending_rebuild" in line for line in echoed)
    assert any("rebuild: status=running pending=yes background=yes action=scenario_switch_rebuild scenario=prompt_engineer_scenario" in line for line in echoed)
    assert any("timings_ms: load_scenario=1.250 total=4.500" in line for line in echoed)
    assert any("rebuild_timings_ms: projection_refresh=2.000 total=6.000" in line for line in echoed)
    assert any("phase_timings_ms: time_to_accept=4.500 time_to_full_hydration=10.500" in line for line in echoed)
    assert any("apply: changed=2/6 unchanged=4 failed=0 paths=ui.application,registry.merged" in line for line in echoed)


def test_node_cli_rebuild_summary_prints_resolver_debug(monkeypatch) -> None:
    echoed: list[str] = []
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._print_rebuild_summary(
        {
            "rebuild": {
                "status": "ready",
                "pending": False,
                "background": True,
                "action": "scenario_switch_rebuild",
                "scenario_id": "prompt_engineer_scenario",
                "resolver": {
                    "source": "legacy_yjs",
                    "legacy_fallback": True,
                    "cache_hit": False,
                },
                "apply_summary": {
                    "branch_count": 6,
                    "changed_branches": 0,
                    "unchanged_branches": 6,
                    "failed_branches": 0,
                    "changed_paths": [],
                },
            }
        }
    )

    assert any("resolver: source=legacy_yjs legacy_fallback=yes cache_hit=no" in line for line in echoed)
    assert any("apply: changed=0/6 unchanged=6 failed=0" in line for line in echoed)


def test_node_cli_apply_summary_prints_phase_breakdown(monkeypatch) -> None:
    echoed: list[str] = []
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._print_apply_summary(
        {
            "apply_summary": {
                "branch_count": 6,
                "changed_branches": 2,
                "unchanged_branches": 4,
                "failed_branches": 0,
                "diff_applied_branches": 1,
                "replaced_branches": 1,
                "changed_paths": ["ui.application", "registry.merged"],
                "phases": {
                    "structure": {
                        "branch_count": 2,
                        "changed_branches": 2,
                        "unchanged_branches": 0,
                        "failed_branches": 0,
                        "diff_applied_branches": 1,
                        "replaced_branches": 1,
                        "changed_paths": ["ui.application", "registry.merged"],
                    },
                    "interactive": {
                        "branch_count": 4,
                        "changed_branches": 0,
                        "unchanged_branches": 4,
                        "failed_branches": 0,
                        "changed_paths": [],
                    },
                },
            }
        }
    )

    assert any("apply: changed=2/6 unchanged=4 failed=0 diff=1 replace=1 paths=ui.application,registry.merged" in line for line in echoed)
    assert any("apply.phase.structure: changed=2/2 unchanged=0 failed=0 diff=1 replace=1 paths=ui.application,registry.merged" in line for line in echoed)
    assert any("apply.phase.interactive: changed=0/4 unchanged=4 failed=0" in line for line in echoed)


def test_node_cli_apply_summary_prints_fingerprint_skip_breakdown(monkeypatch) -> None:
    echoed: list[str] = []
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._print_apply_summary(
        {
            "apply_summary": {
                "branch_count": 6,
                "changed_branches": 0,
                "unchanged_branches": 6,
                "failed_branches": 0,
                "fingerprint_unchanged_branches": 6,
                "phases": {
                    "structure": {
                        "branch_count": 2,
                        "changed_branches": 0,
                        "unchanged_branches": 2,
                        "failed_branches": 0,
                        "fingerprint_unchanged_branches": 2,
                    },
                    "interactive": {
                        "branch_count": 4,
                        "changed_branches": 0,
                        "unchanged_branches": 4,
                        "failed_branches": 0,
                        "fingerprint_unchanged_branches": 4,
                    },
                },
            }
        }
    )

    assert any("apply: changed=0/6 unchanged=6 failed=0 fingerprint_skip=6" in line for line in echoed)
    assert any("apply.phase.structure: changed=0/2 unchanged=2 failed=0 fingerprint_skip=2" in line for line in echoed)
    assert any("apply.phase.interactive: changed=0/4 unchanged=4 failed=0 fingerprint_skip=4" in line for line in echoed)


def test_node_cli_benchmark_scenario_restores_baseline_and_prints_summary(monkeypatch) -> None:
    echoed: list[str] = []
    posted: list[str] = []
    polled_paths: list[str] = []
    perf_values = iter(
        [
            0.000,
            0.010,
            0.010,
            0.060,
            1.000,
            1.008,
            1.008,
            1.028,
            2.000,
            2.012,
            2.012,
            2.066,
            3.000,
            3.007,
            3.007,
            3.025,
        ]
    )
    target_posts = [
        {
            "ok": True,
            "accepted": True,
            "webspace_id": "desktop",
            "scenario_id": "infrascope",
            "scenario_switch_mode": "pointer_only",
            "switch_skipped": False,
            "phase_timings_ms": {
                "time_to_accept": 10.0,
                "time_to_pointer_update": 4.0,
            },
            "timings_ms": {"write_switch_pointer": 4.0, "total": 10.0},
            "rebuild": {"request_id": "req-target-1", "status": "scheduled", "pending": True, "scenario_id": "infrascope"},
        },
        {
            "ok": True,
            "accepted": True,
            "webspace_id": "desktop",
            "scenario_id": "infrascope",
            "scenario_switch_mode": "pointer_only",
            "switch_skipped": False,
            "phase_timings_ms": {
                "time_to_accept": 12.0,
                "time_to_pointer_update": 5.0,
            },
            "timings_ms": {"write_switch_pointer": 5.0, "total": 12.0},
            "rebuild": {"request_id": "req-target-2", "status": "scheduled", "pending": True, "scenario_id": "infrascope"},
        },
    ]
    rebuild_payloads = [
        {
            "ok": True,
            "accepted": True,
            "webspace": {
                "webspace_id": "default",
                "home_scenario": "web_desktop",
                "current_scenario": "infrascope",
            },
            "rebuild": {
                "request_id": "req-target-1",
                "status": "ready",
                "pending": False,
                "background": True,
                "scenario_id": "infrascope",
                "resolver": {"source": "loader:workspace", "cache_hit": False},
                "apply_summary": {"changed_branches": 2, "unchanged_branches": 4},
                "switch_timings_ms": {"write_switch_pointer": 4.0, "total": 10.0},
                "timings_ms": {"resolve_rebuild_target": 6.0, "semantic_rebuild": 50.0, "total": 56.0},
                "semantic_rebuild_timings_ms": {
                    "collect_inputs": 5.0,
                    "resolve": 10.0,
                    "apply_structure": 15.0,
                    "apply_interactive": 10.0,
                    "total": 50.0,
                },
                "ydoc_timings_ms": {
                    "ystore_start": 3.0,
                    "ystore_apply_updates": 7.0,
                    "in_doc_rebuild": 50.0,
                    "ystore_stop": 1.0,
                    "total": 61.0,
                },
                "phase_timings_ms": {
                    "time_to_accept": 10.0,
                    "time_to_pointer_update": 4.0,
                    "time_to_first_structure": 30.0,
                    "time_to_interactive_focus": 40.0,
                    "time_to_full_hydration": 60.0,
                },
            },
        },
        {
            "ok": True,
            "accepted": True,
            "webspace": {
                "webspace_id": "default",
                "home_scenario": "web_desktop",
                "current_scenario": "web_desktop",
            },
            "rebuild": {
                "request_id": "req-base-1",
                "status": "ready",
                "pending": False,
                "background": True,
                "scenario_id": "web_desktop",
                "switch_timings_ms": {"write_switch_pointer": 3.0, "total": 8.0},
                "timings_ms": {"resolve_rebuild_target": 4.0, "semantic_rebuild": 16.0, "total": 20.0},
                "semantic_rebuild_timings_ms": {"collect_inputs": 2.0, "resolve": 5.0, "apply_structure": 4.0, "total": 16.0},
                "ydoc_timings_ms": {
                    "ystore_start": 2.0,
                    "ystore_apply_updates": 4.0,
                    "in_doc_rebuild": 16.0,
                    "ystore_stop": 1.0,
                    "total": 23.0,
                },
                "phase_timings_ms": {
                    "time_to_accept": 8.0,
                    "time_to_pointer_update": 3.0,
                    "time_to_first_structure": 12.0,
                    "time_to_interactive_focus": 18.0,
                    "time_to_full_hydration": 28.0,
                },
            },
        },
        {
            "ok": True,
            "accepted": True,
            "webspace": {
                "webspace_id": "default",
                "home_scenario": "web_desktop",
                "current_scenario": "infrascope",
            },
            "rebuild": {
                "request_id": "req-target-2",
                "status": "ready",
                "pending": False,
                "background": True,
                "scenario_id": "infrascope",
                "resolver": {"source": "loader:workspace", "cache_hit": True},
                "apply_summary": {"changed_branches": 1, "unchanged_branches": 5},
                "switch_timings_ms": {"write_switch_pointer": 5.0, "total": 12.0},
                "timings_ms": {"resolve_rebuild_target": 7.0, "semantic_rebuild": 42.0, "total": 49.0},
                "semantic_rebuild_timings_ms": {
                    "collect_inputs": 4.0,
                    "resolve": 8.0,
                    "apply_structure": 12.0,
                    "apply_interactive": 12.0,
                    "total": 42.0,
                },
                "ydoc_timings_ms": {
                    "ystore_start": 4.0,
                    "ystore_apply_updates": 6.0,
                    "in_doc_rebuild": 42.0,
                    "ystore_stop": 1.0,
                    "total": 53.0,
                },
                "phase_timings_ms": {
                    "time_to_accept": 12.0,
                    "time_to_pointer_update": 5.0,
                    "time_to_first_structure": 24.0,
                    "time_to_interactive_focus": 36.0,
                    "time_to_full_hydration": 54.0,
                },
            },
        },
        {
            "ok": True,
            "accepted": True,
            "webspace": {
                "webspace_id": "default",
                "home_scenario": "web_desktop",
                "current_scenario": "web_desktop",
            },
            "rebuild": {
                "request_id": "req-base-2",
                "status": "ready",
                "pending": False,
                "background": True,
                "scenario_id": "web_desktop",
                "switch_timings_ms": {"write_switch_pointer": 2.0, "total": 7.0},
                "timings_ms": {"resolve_rebuild_target": 3.0, "semantic_rebuild": 15.0, "total": 18.0},
                "semantic_rebuild_timings_ms": {"collect_inputs": 2.0, "resolve": 4.0, "apply_structure": 4.0, "total": 15.0},
                "ydoc_timings_ms": {
                    "ystore_start": 1.0,
                    "ystore_apply_updates": 3.0,
                    "in_doc_rebuild": 15.0,
                    "ystore_stop": 1.0,
                    "total": 20.0,
                },
                "phase_timings_ms": {
                    "time_to_accept": 7.0,
                    "time_to_pointer_update": 2.0,
                    "time_to_first_structure": 10.0,
                    "time_to_interactive_focus": 15.0,
                    "time_to_full_hydration": 25.0,
                },
            },
        },
    ]
    materialization_payloads = [
        {
            "ok": True,
            "accepted": True,
            "webspace_id": "desktop",
            "materialization": {
                "ready": False,
                "webspace_id": "default",
                "current_scenario": "infrascope",
                "readiness_state": "interactive",
                "missing_branches": ["data.desktop"],
            },
        },
        {
            "ok": True,
            "accepted": True,
            "webspace_id": "desktop",
            "materialization": {
                "ready": True,
                "webspace_id": "default",
                "current_scenario": "web_desktop",
                "readiness_state": "ready",
                "missing_branches": [],
            },
        },
        {
            "ok": True,
            "accepted": True,
            "webspace_id": "desktop",
            "materialization": {
                "ready": False,
                "webspace_id": "default",
                "current_scenario": "infrascope",
                "readiness_state": "hydrating",
                "missing_branches": ["data.routing"],
            },
        },
        {
            "ok": True,
            "accepted": True,
            "webspace_id": "desktop",
            "materialization": {
                "ready": True,
                "webspace_id": "default",
                "current_scenario": "web_desktop",
                "readiness_state": "ready",
                "missing_branches": [],
            },
        },
    ]
    describe_calls = {"value": 0}

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    def _fake_get_json(**kwargs):
        path = str(kwargs.get("path") or "")
        polled_paths.append(path)
        if path == "/api/node/yjs/webspaces/default":
            describe_calls["value"] += 1
            if describe_calls["value"] == 1:
                return (
                    200,
                    {
                        "ok": True,
                        "accepted": True,
                        "webspace": {
                            "webspace_id": "default",
                            "home_scenario": "web_desktop",
                            "current_scenario": "web_desktop",
                        },
                    },
                )
            raise AssertionError(f"unexpected describe poll: {path}")
        if path == "/api/node/yjs/webspaces/default/rebuild?include_runtime=0":
            return 200, rebuild_payloads.pop(0)
        if path == "/api/node/yjs/webspaces/default/materialization?include_runtime=0":
            return 200, materialization_payloads.pop(0)
        raise AssertionError(f"unexpected poll path: {path}")

    monkeypatch.setattr(node_cli_module, "_control_get_json", _fake_get_json)

    def _fake_post_json(**kwargs):
        body = dict(kwargs.get("body") or {})
        scenario = str(body.get("scenario_id") or "")
        posted.append(scenario)
        if scenario == "infrascope":
            payload = target_posts[len([item for item in posted if item == "infrascope"]) - 1]
            return 200, payload
        return 200, {
            "ok": True,
            "accepted": True,
            "webspace_id": "default",
            "scenario_id": scenario,
            "scenario_switch_mode": "pointer_only",
            "phase_timings_ms": {"time_to_accept": 8.0 if len([item for item in posted if item == "web_desktop"]) == 1 else 7.0},
            "rebuild": {
                "request_id": "req-base-1" if len([item for item in posted if item == "web_desktop"]) == 1 else "req-base-2",
                "status": "scheduled",
                "pending": True,
                "scenario_id": scenario,
            },
        }

    monkeypatch.setattr(node_cli_module, "_control_post_json", _fake_post_json)
    monkeypatch.setattr(
        node_cli_module,
        "time",
        SimpleNamespace(
            time=node_cli_module.time.time,
            perf_counter=lambda: next(perf_values),
            sleep=lambda _seconds: None,
        ),
    )
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._node_yjs_benchmark_scenario_action(
        webspace="default",
        scenario_id="infrascope",
        baseline_scenario=None,
        iterations=2,
        wait_ready=True,
        ready_timeout_sec=30.0,
        poll_interval_sec=0.01,
        detail=True,
        control="http://127.0.0.1:8080",
        json_output=False,
    )

    assert posted == ["infrascope", "web_desktop", "infrascope", "web_desktop"]
    assert polled_paths[0] == "/api/node/yjs/webspaces/default"
    assert polled_paths[1:] == [
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default/materialization?include_runtime=0",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default/materialization?include_runtime=0",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default/materialization?include_runtime=0",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default/materialization?include_runtime=0",
    ]
    assert any("yjs benchmark-scenario: webspace=default scenario=infrascope baseline=web_desktop iterations=2" in line for line in echoed)
    assert any(
        "run=1 mode=pointer_only skipped=no cache_hit=no changed=2 fp_skip=0 accept=10.000 ready=60.000 lag=0.000 first=30.000 interactive=40.000 full=60.000 polls=rebuild:1/materialization:1 status=ready"
        in line
        for line in echoed
    )
    assert any(
        "run=2 mode=pointer_only skipped=no cache_hit=yes changed=1 fp_skip=0 accept=12.000 ready=66.000 lag=12.000 first=24.000 interactive=36.000 full=54.000 polls=rebuild:1/materialization:1 status=ready"
        in line
        for line in echoed
    )
    assert any("summary.time_to_accept: avg=11.000 min=10.000 max=12.000" in line for line in echoed)
    assert any("summary.time_to_pointer_update: avg=4.500 min=4.000 max=5.000" in line for line in echoed)
    assert any("summary.time_to_full_hydration: avg=57.000 min=54.000 max=60.000" in line for line in echoed)
    assert any("summary.observed.time_to_accept: avg=11.000 min=10.000 max=12.000" in line for line in echoed)
    assert any("summary.observed.time_to_first_paint: avg=52.000 min=50.000 max=54.000" in line for line in echoed)
    assert any("summary.observed.time_to_interactive: avg=52.000 min=50.000 max=54.000" in line for line in echoed)
    assert any("summary.observed.time_to_ready: avg=63.000 min=60.000 max=66.000" in line for line in echoed)
    assert any("summary.ready_server: avg=57.000 min=54.000 max=60.000" in line for line in echoed)
    assert any("summary.ready_observation_lag: avg=6.000 min=0.000 max=12.000" in line for line in echoed)
    assert any("summary.rebuild_status: ready=2" in line for line in echoed)
    assert any("summary.polls.rebuild: avg=1.000 min=1.000 max=1.000" in line for line in echoed)
    assert any("summary.polls.materialization: avg=1.000 min=1.000 max=1.000" in line for line in echoed)
    assert any("summary.flags: skipped=0/2 cache_hits=1/2 ready_timeouts=0/2" in line for line in echoed)
    assert any("summary.switch_timings_ms:" in line for line in echoed)
    assert any("summary.rebuild_timings_ms:" in line for line in echoed)
    assert any("summary.semantic_rebuild_timings_ms:" in line for line in echoed)
    assert any("summary.ydoc_timings_ms:" in line for line in echoed)
    assert any("summary.ready_alignment_ms:" in line for line in echoed)
    assert any("  ydoc_timings_ms:" in line for line in echoed)


def test_node_cli_benchmark_scenario_tolerates_transient_rebuild_poll_timeout(monkeypatch) -> None:
    echoed: list[str] = []
    posted: list[str] = []
    polled_paths: list[str] = []
    perf_values = iter([0.000, 0.010, 0.010, 0.030, 0.070])
    describe_calls = {"value": 0}
    rebuild_calls = {"value": 0}

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )

    def _fake_get_json(**kwargs):
        path = str(kwargs.get("path") or "")
        polled_paths.append(path)
        if path == "/api/node/yjs/webspaces/default":
            describe_calls["value"] += 1
            assert describe_calls["value"] == 1
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace": {
                        "webspace_id": "default",
                        "home_scenario": "web_desktop",
                        "current_scenario": "web_desktop",
                    },
                },
            )
        if path == "/api/node/yjs/webspaces/default/rebuild?include_runtime=0":
            rebuild_calls["value"] += 1
            if rebuild_calls["value"] == 1:
                return None, {"error": "timeout", "detail": "read timed out"}
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "rebuild": {
                        "request_id": "req-target-1",
                        "status": "ready",
                        "pending": False,
                        "background": True,
                        "scenario_id": "infrascope",
                        "resolver": {"source": "loader:workspace", "cache_hit": False},
                        "apply_summary": {"changed_branches": 2, "unchanged_branches": 4},
                        "switch_timings_ms": {"write_switch_pointer": 4.0, "total": 10.0},
                        "timings_ms": {"resolve_rebuild_target": 8.0, "semantic_rebuild": 52.0, "total": 60.0},
                        "semantic_rebuild_timings_ms": {
                            "collect_inputs": 5.0,
                            "resolve": 10.0,
                            "apply_structure": 15.0,
                            "apply_interactive": 12.0,
                            "total": 52.0,
                        },
                        "phase_timings_ms": {
                            "time_to_accept": 10.0,
                            "time_to_pointer_update": 4.0,
                            "time_to_first_structure": 33.0,
                            "time_to_interactive_focus": 45.0,
                            "time_to_full_hydration": 70.0,
                        },
                    },
                },
            )
        if path == "/api/node/yjs/webspaces/default/materialization?include_runtime=0":
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "desktop",
                    "materialization": {
                        "ready": True,
                        "webspace_id": "default",
                        "current_scenario": "infrascope",
                        "readiness_state": "ready",
                        "missing_branches": [],
                    },
                },
            )
        raise AssertionError(f"unexpected poll path: {path}")

    monkeypatch.setattr(node_cli_module, "_control_get_json", _fake_get_json)
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            posted.append(str((kwargs.get("body") or {}).get("scenario_id") or ""))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "desktop",
                    "scenario_id": "infrascope",
                    "scenario_switch_mode": "pointer_only",
                    "switch_skipped": False,
                    "phase_timings_ms": {
                        "time_to_accept": 10.0,
                        "time_to_pointer_update": 4.0,
                    },
                    "timings_ms": {"write_switch_pointer": 4.0, "total": 10.0},
                    "rebuild": {
                        "request_id": "req-target-1",
                        "status": "scheduled",
                        "pending": True,
                        "scenario_id": "infrascope",
                    },
                },
            )
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "time",
        SimpleNamespace(
            time=node_cli_module.time.time,
            perf_counter=lambda: next(perf_values),
            sleep=lambda _seconds: None,
        ),
    )
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._node_yjs_benchmark_scenario_action(
        webspace="default",
        scenario_id="infrascope",
        baseline_scenario="infrascope",
        iterations=1,
        wait_ready=True,
        ready_timeout_sec=30.0,
        poll_interval_sec=0.01,
        detail=False,
        control="http://127.0.0.1:8080",
        json_output=False,
    )

    assert posted == ["infrascope"]
    assert polled_paths == [
        "/api/node/yjs/webspaces/default",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default/materialization?include_runtime=0",
    ]
    assert any(
        "run=1 mode=pointer_only skipped=no cache_hit=no changed=2 fp_skip=0 accept=10.000 ready=60.000 lag=0.000 first=33.000 interactive=45.000 full=70.000 polls=rebuild:2/materialization:1 status=ready"
        in line
        for line in echoed
    )
    assert any("summary.polls.rebuild_transient_failures: avg=1.000 min=1.000 max=1.000" in line for line in echoed)
    assert any("summary.flags: skipped=0/1 cache_hits=0/1 ready_timeouts=0/1" in line for line in echoed)


def test_node_cli_benchmark_scenario_falls_back_from_lightweight_poll_endpoints(monkeypatch) -> None:
    echoed: list[str] = []
    posted: list[str] = []
    polled_paths: list[str] = []
    perf_values = iter([0.000, 0.008, 0.008, 0.040])
    describe_calls = {"value": 0}

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )

    def _fallback_describe_payload() -> tuple[int, dict[str, object]]:
        return (
            200,
            {
                "ok": True,
                "accepted": True,
                "webspace": {
                    "webspace_id": "default",
                    "home_scenario": "web_desktop",
                    "current_scenario": "infrascope",
                },
                "rebuild": {
                    "request_id": "req-target-1",
                    "status": "ready",
                    "pending": False,
                    "background": True,
                    "scenario_id": "infrascope",
                    "resolver": {"source": "loader:workspace", "cache_hit": False},
                    "apply_summary": {"changed_branches": 1, "unchanged_branches": 5},
                    "switch_timings_ms": {"write_switch_pointer": 3.0, "total": 8.0},
                    "timings_ms": {"resolve_rebuild_target": 7.0, "semantic_rebuild": 40.0, "total": 47.0},
                    "semantic_rebuild_timings_ms": {
                        "collect_inputs": 4.0,
                        "resolve": 8.0,
                        "apply_structure": 11.0,
                        "apply_interactive": 10.0,
                        "total": 40.0,
                    },
                    "phase_timings_ms": {
                        "time_to_accept": 8.0,
                        "time_to_pointer_update": 3.0,
                        "time_to_first_structure": 26.0,
                        "time_to_interactive_focus": 36.0,
                        "time_to_full_hydration": 55.0,
                    },
                },
                "materialization": {
                    "ready": True,
                    "webspace_id": "default",
                    "current_scenario": "infrascope",
                    "readiness_state": "ready",
                    "missing_branches": [],
                },
            },
        )

    def _fake_get_json(**kwargs):
        path = str(kwargs.get("path") or "")
        polled_paths.append(path)
        if path == "/api/node/yjs/webspaces/default":
            describe_calls["value"] += 1
            if describe_calls["value"] == 1:
                return (
                    200,
                    {
                        "ok": True,
                        "accepted": True,
                        "webspace": {
                            "webspace_id": "default",
                            "home_scenario": "web_desktop",
                            "current_scenario": "web_desktop",
                        },
                    },
                )
            return _fallback_describe_payload()
        if path == "/api/node/yjs/webspaces/default/rebuild?include_runtime=0":
            return 404, {"detail": "not found"}
        if path == "/api/node/yjs/webspaces/default/materialization?include_runtime=0":
            return 404, {"detail": "not found"}
        raise AssertionError(f"unexpected poll path: {path}")

    monkeypatch.setattr(node_cli_module, "_control_get_json", _fake_get_json)
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            posted.append(str((kwargs.get("body") or {}).get("scenario_id") or ""))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "default",
                    "scenario_id": "infrascope",
                    "scenario_switch_mode": "pointer_only",
                    "switch_skipped": False,
                    "phase_timings_ms": {
                        "time_to_accept": 8.0,
                        "time_to_pointer_update": 3.0,
                    },
                    "timings_ms": {"write_switch_pointer": 3.0, "total": 8.0},
                    "rebuild": {
                        "request_id": "req-target-1",
                        "status": "scheduled",
                        "pending": True,
                        "scenario_id": "infrascope",
                    },
                },
            )
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "time",
        SimpleNamespace(
            time=node_cli_module.time.time,
            perf_counter=lambda: next(perf_values),
            sleep=lambda _seconds: None,
        ),
    )
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._node_yjs_benchmark_scenario_action(
        webspace="default",
        scenario_id="infrascope",
        baseline_scenario="infrascope",
        iterations=1,
        wait_ready=True,
        ready_timeout_sec=30.0,
        poll_interval_sec=0.01,
        detail=False,
        control="http://127.0.0.1:8080",
        json_output=False,
    )

    assert posted == ["infrascope"]
    assert polled_paths == [
        "/api/node/yjs/webspaces/default",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
        "/api/node/yjs/webspaces/default",
        "/api/node/yjs/webspaces/default/materialization?include_runtime=0",
        "/api/node/yjs/webspaces/default",
    ]
    assert any(
        "run=1 mode=pointer_only skipped=no cache_hit=no changed=1 fp_skip=0 accept=8.000 ready=32.000 lag=0.000 first=26.000 interactive=36.000 full=55.000 polls=rebuild:1/materialization:1 status=ready"
        in line
        for line in echoed
    )
    assert any("summary.polls.rebuild_describe_fallback: avg=1.000 min=1.000 max=1.000" in line for line in echoed)
    assert any("summary.polls.materialization_describe_fallback: avg=1.000 min=1.000 max=1.000" in line for line in echoed)


def test_node_cli_benchmark_scenario_uses_embedded_rebuild_materialization(monkeypatch) -> None:
    echoed: list[str] = []
    posted: list[str] = []
    polled_paths: list[str] = []
    perf_values = iter([0.000, 0.006, 0.006, 0.020])

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )

    def _fake_get_json(**kwargs):
        path = str(kwargs.get("path") or "")
        polled_paths.append(path)
        if path == "/api/node/yjs/webspaces/default":
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace": {
                        "webspace_id": "default",
                        "home_scenario": "web_desktop",
                        "current_scenario": "web_desktop",
                    },
                },
            )
        if path == "/api/node/yjs/webspaces/default/rebuild?include_runtime=0":
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "rebuild": {
                        "request_id": "req-target-embedded",
                        "status": "ready",
                        "pending": False,
                        "background": True,
                        "scenario_id": "infrascope",
                        "resolver": {"source": "loader:workspace", "cache_hit": False},
                        "apply_summary": {"changed_branches": 1, "unchanged_branches": 5},
                        "switch_timings_ms": {"write_switch_pointer": 2.0, "total": 6.0},
                        "timings_ms": {"resolve_rebuild_target": 4.0, "semantic_rebuild": 20.0, "total": 24.0},
                        "semantic_rebuild_timings_ms": {
                            "collect_inputs": 2.0,
                            "resolve": 4.0,
                            "apply_structure": 5.0,
                            "apply_interactive": 5.0,
                            "total": 20.0,
                        },
                        "phase_timings_ms": {
                            "time_to_accept": 6.0,
                            "time_to_pointer_update": 2.0,
                            "time_to_first_structure": 11.0,
                            "time_to_interactive_focus": 16.0,
                            "time_to_full_hydration": 26.0,
                        },
                        "materialization": {
                            "ready": True,
                            "webspace_id": "default",
                            "current_scenario": "infrascope",
                            "readiness_state": "ready",
                            "missing_branches": [],
                            "snapshot_source": "semantic_rebuild:interactive",
                            "observed_at": 123.0,
                            "stale": False,
                        },
                    },
                },
            )
        if path == "/api/node/yjs/webspaces/default/materialization?include_runtime=0":
            raise AssertionError("embedded rebuild materialization should avoid separate materialization poll")
        raise AssertionError(f"unexpected poll path: {path}")

    monkeypatch.setattr(node_cli_module, "_control_get_json", _fake_get_json)
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            posted.append(str((kwargs.get("body") or {}).get("scenario_id") or ""))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "default",
                    "scenario_id": "infrascope",
                    "scenario_switch_mode": "pointer_only",
                    "switch_skipped": False,
                    "phase_timings_ms": {
                        "time_to_accept": 6.0,
                        "time_to_pointer_update": 2.0,
                    },
                    "timings_ms": {"write_switch_pointer": 2.0, "total": 6.0},
                    "rebuild": {
                        "request_id": "req-target-embedded",
                        "status": "scheduled",
                        "pending": True,
                        "scenario_id": "infrascope",
                    },
                },
            )
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "time",
        SimpleNamespace(
            time=node_cli_module.time.time,
            perf_counter=lambda: next(perf_values),
            sleep=lambda _seconds: None,
        ),
    )
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._node_yjs_benchmark_scenario_action(
        webspace="default",
        scenario_id="infrascope",
        baseline_scenario="infrascope",
        iterations=1,
        wait_ready=True,
        ready_timeout_sec=30.0,
        poll_interval_sec=0.01,
        detail=False,
        control="http://127.0.0.1:8080",
        json_output=False,
    )

    assert posted == ["infrascope"]
    assert polled_paths == [
        "/api/node/yjs/webspaces/default",
        "/api/node/yjs/webspaces/default/rebuild?include_runtime=0",
    ]
    assert any(
        "run=1 mode=pointer_only skipped=no cache_hit=no changed=1 fp_skip=0 accept=6.000 ready=20.000 lag=0.000 first=11.000 interactive=16.000 full=26.000 polls=rebuild:1/materialization:0 status=ready"
        in line
        for line in echoed
    )


def test_benchmark_ready_alignment_falls_back_to_server_timestamps() -> None:
    metrics, source = node_cli_module._benchmark_ready_alignment(
        {
            "rebuild": {
                "status": "ready",
                "finished_at": 100.025,
            },
            "materialization": {
                "ready": True,
                "observed_at": 100.030,
            },
            "observed_timings_ms": {
                "time_to_ready": 40.0,
            },
        },
        request_started_at=100.0,
    )

    assert metrics == {
        "server_ready": 25.0,
        "observation_lag": 15.0,
    }
    assert source == "rebuild_finished_at"


def test_node_cli_benchmark_scenario_falls_back_to_active_runtime_from_supervisor(monkeypatch) -> None:
    echoed: list[str] = []
    posted: list[tuple[str, str]] = []
    perf_values = iter([0.000, 0.006, 0.006, 0.024])

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8777",
            resolve_control_token=lambda explicit=None, base_url=None: explicit or "secret",
        ),
    )

    def _fake_get_json(**kwargs):
        control = str(kwargs.get("control") or "")
        path = str(kwargs.get("path") or "")
        if control == "http://127.0.0.1:8776" and path == "/api/supervisor/public/update-status":
            return (
                200,
                {
                    "ok": True,
                    "runtime": {
                        "runtime_url": "http://127.0.0.1:8778",
                        "candidate_runtime_url": "http://127.0.0.1:8777",
                        "slot_urls": {
                            "A": "http://127.0.0.1:8777",
                            "B": "http://127.0.0.1:8778",
                        },
                    },
                },
            )
        if control == "http://127.0.0.1:8777" and path == "/api/node/yjs/webspaces/default":
            return None, {"error": "timeout", "detail": "read timeout"}
        if control == "http://127.0.0.1:8778" and path == "/api/node/yjs/webspaces/default":
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace": {
                        "webspace_id": "default",
                        "home_scenario": "web_desktop",
                        "current_scenario": "web_desktop",
                    },
                    "runtime": {
                        "transition_role": "active",
                        "admin_mutation_allowed": True,
                    },
                },
            )
        if control == "http://127.0.0.1:8778" and path == "/api/node/yjs/webspaces/default/rebuild?include_runtime=0":
            return (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "rebuild": {
                        "request_id": "req-fallback-1",
                        "status": "ready",
                        "pending": False,
                        "background": True,
                        "scenario_id": "infrascope",
                        "resolver": {"source": "loader:workspace", "cache_hit": False},
                        "apply_summary": {
                            "changed_branches": 1,
                            "unchanged_branches": 5,
                            "fingerprint_unchanged_branches": 2,
                            "diff_applied_branches": 1,
                            "replaced_branches": 0,
                        },
                        "switch_timings_ms": {"write_switch_pointer": 2.0, "total": 6.0},
                        "timings_ms": {"resolve_rebuild_target": 4.0, "semantic_rebuild": 18.0, "total": 22.0},
                        "semantic_rebuild_timings_ms": {
                            "collect_inputs": 2.0,
                            "resolve": 4.0,
                            "apply_structure": 4.0,
                            "apply_interactive": 4.0,
                            "total": 18.0,
                        },
                        "phase_timings_ms": {
                            "time_to_accept": 6.0,
                            "time_to_pointer_update": 2.0,
                            "time_to_first_structure": 10.0,
                            "time_to_interactive_focus": 14.0,
                            "time_to_full_hydration": 24.0,
                        },
                        "materialization": {
                            "ready": True,
                            "webspace_id": "default",
                            "current_scenario": "infrascope",
                            "readiness_state": "ready",
                            "missing_branches": [],
                        },
                    },
                },
            )
        raise AssertionError(f"unexpected request: control={control} path={path}")

    monkeypatch.setattr(node_cli_module, "_control_get_json", _fake_get_json)
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            posted.append((str(kwargs.get("control") or ""), str((kwargs.get("body") or {}).get("scenario_id") or "")))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "default",
                    "scenario_id": "infrascope",
                    "scenario_switch_mode": "pointer_only",
                    "switch_skipped": False,
                    "phase_timings_ms": {
                        "time_to_accept": 6.0,
                        "time_to_pointer_update": 2.0,
                    },
                    "timings_ms": {"write_switch_pointer": 2.0, "total": 6.0},
                    "rebuild": {
                        "request_id": "req-fallback-1",
                        "status": "scheduled",
                        "pending": True,
                        "scenario_id": "infrascope",
                    },
                },
            )
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "time",
        SimpleNamespace(
            time=node_cli_module.time.time,
            perf_counter=lambda: next(perf_values),
            sleep=lambda _seconds: None,
        ),
    )
    monkeypatch.setattr(node_cli_module.typer, "echo", lambda message="": echoed.append(str(message)))

    node_cli_module._node_yjs_benchmark_scenario_action(
        webspace="default",
        scenario_id="infrascope",
        baseline_scenario="infrascope",
        iterations=1,
        wait_ready=True,
        ready_timeout_sec=30.0,
        poll_interval_sec=0.01,
        detail=True,
        control="http://127.0.0.1:8777",
        json_output=False,
    )

    assert posted == [("http://127.0.0.1:8778", "infrascope")]
    assert any(
        "benchmark.control: requested=http://127.0.0.1:8777 selected=http://127.0.0.1:8778 reason=supervisor_runtime_fallback"
        in line
        for line in echoed
    )
    assert any(
        "run=1 mode=pointer_only skipped=no cache_hit=no changed=1 fp_skip=2 diff=1 replace=0 accept=6.000 ready=24.000 lag=0.000 first=10.000 interactive=14.000 full=24.000 polls=rebuild:1/materialization:0 status=ready"
        in line
        for line in echoed
    )
    assert any("summary.fingerprint_unchanged_branches: avg=2.000 min=2.000 max=2.000" in line for line in echoed)
    assert any("summary.diff_applied_branches: avg=1.000 min=1.000 max=1.000" in line for line in echoed)








def test_node_cli_ensure_dev_posts_requested_id_and_title(monkeypatch) -> None:
    captured: list[dict[str, object]] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            captured.append(
                {
                    "path": kwargs.get("path"),
                    "body": dict(kwargs.get("body") or {}),
                }
            )
            or (200, {"ok": True, "accepted": True, "created": False, "webspace_id": "dev_prompt", "scenario_id": "prompt_engineer_scenario"})
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_ensure_dev_action(
        scenario_id="prompt_engineer_scenario",
        requested_id="dev_prompt",
        title="Prompt IDE",
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == [
        {
            "path": "/api/node/yjs/dev-webspaces/ensure",
            "body": {
                "scenario_id": "prompt_engineer_scenario",
                "requested_id": "dev_prompt",
                "title": "Prompt IDE",
            },
        }
    ]
    assert rendered[-1][1] is True


def test_node_cli_create_posts_metadata(monkeypatch) -> None:
    captured: list[dict[str, object]] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_post_json",
        lambda **kwargs: (
            captured.append(
                {
                    "path": kwargs.get("path"),
                    "body": dict(kwargs.get("body") or {}),
                }
            )
            or (200, {"ok": True, "accepted": True, "webspace": {"id": "preview-space", "home_scenario": "prompt_engineer_scenario"}})
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_create_action(
        webspace="preview-space",
        title="Preview Space",
        scenario_id="prompt_engineer_scenario",
        dev=True,
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == [
        {
            "path": "/api/node/yjs/webspaces",
            "body": {
                "id": "preview-space",
                "title": "Preview Space",
                "scenario_id": "prompt_engineer_scenario",
                "dev": True,
            },
        }
    ]
    assert rendered[-1][1] is True


def test_node_cli_update_patches_metadata(monkeypatch) -> None:
    captured: list[dict[str, object]] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_patch_json",
        lambda **kwargs: (
            captured.append(
                {
                    "path": kwargs.get("path"),
                    "body": dict(kwargs.get("body") or {}),
                }
            )
            or (200, {"ok": True, "accepted": True, "webspace": {"id": "default", "home_scenario": "prompt_engineer_scenario"}})
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_update_action(
        webspace="default",
        title="Desktop",
        home_scenario="prompt_engineer_scenario",
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == [
        {
            "path": "/api/node/yjs/webspaces/default",
            "body": {
                "title": "Desktop",
                "home_scenario": "prompt_engineer_scenario",
            },
        }
    ]
    assert rendered[-1][1] is True


def test_node_cli_describe_reads_webspace_state(monkeypatch) -> None:
    captured: list[str] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_get_json",
        lambda **kwargs: (
            captured.append(kwargs.get("path"))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace": {
                        "webspace_id": "default",
                        "kind": "workspace",
                        "source_mode": "workspace",
                        "home_scenario": "web_desktop",
                        "current_scenario": "web_desktop",
                    },
                    "projection": {
                        "target_scenario": "web_desktop",
                        "target_space": "workspace",
                        "active_scenario": "web_desktop",
                        "active_space": "workspace",
                        "active_matches_target": True,
                        "base_rule_count": 2,
                        "scenario_rule_count": 1,
                    },
                    "runtime": {"assessment": {"state": "nominal"}},
                },
            )
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_describe_action(
        webspace="default",
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == ["/api/node/yjs/webspaces/default"]
    assert rendered[-1][1] is True


def test_node_cli_desktop_reads_desktop_state(monkeypatch) -> None:
    captured: list[str] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_get_json",
        lambda **kwargs: (
            captured.append(kwargs.get("path"))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "default",
                    "desktop": {
                        "installed": {"apps": ["scenario:web_desktop"], "widgets": ["weather"]},
                        "pinnedWidgets": [{"id": "infra-status", "type": "visual.metricTile"}],
                    },
                    "runtime": {"assessment": {"state": "nominal"}},
                },
            )
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_desktop_action(
        webspace="default",
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == ["/api/node/yjs/webspaces/default/desktop"]
    assert rendered[-1][1] is True


def test_node_cli_materialization_reads_lightweight_state(monkeypatch) -> None:
    captured: list[str] = []
    rendered: list[tuple[object, bool]] = []

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_get_json",
        lambda **kwargs: (
            captured.append(kwargs.get("path"))
            or (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace_id": "default",
                    "rebuild": {"status": "running", "pending": True},
                    "materialization": {
                        "ready": False,
                        "readiness_state": "interactive",
                        "missing_branches": ["data.desktop"],
                    },
                    "runtime": {"assessment": {"state": "nominal"}},
                },
            )
        ),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_materialization_action(
        webspace="default",
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == ["/api/node/yjs/webspaces/default/materialization?include_runtime=1"]
    assert rendered[-1][1] is True


def test_node_cli_materialization_falls_back_to_full_describe_on_404(monkeypatch) -> None:
    captured: list[str] = []
    rendered: list[tuple[object, bool]] = []
    responses = iter(
        [
            (404, {"detail": "not found"}),
            (
                200,
                {
                    "ok": True,
                    "accepted": True,
                    "webspace": {
                        "webspace_id": "default",
                    },
                    "rebuild": {"status": "ready", "pending": False},
                    "materialization": {
                        "ready": True,
                        "readiness_state": "ready",
                        "missing_branches": [],
                    },
                    "runtime": {"assessment": {"state": "nominal"}},
                },
            ),
        ]
    )

    monkeypatch.setattr(node_cli_module, "load_config", lambda: SimpleNamespace(role="hub", hub_url=None, token="secret"))
    monkeypatch.setitem(
        sys.modules,
        "adaos.apps.cli.active_control",
        types.SimpleNamespace(
            resolve_control_base_url=lambda explicit=None, hub_url=None: explicit or "http://127.0.0.1:8080",
            resolve_control_token=lambda explicit=None: explicit or "secret",
        ),
    )
    monkeypatch.setattr(
        node_cli_module,
        "_control_get_json",
        lambda **kwargs: captured.append(kwargs.get("path")) or next(responses),
    )
    monkeypatch.setattr(node_cli_module, "_print", lambda data, *, json_output: rendered.append((data, json_output)))

    node_cli_module._node_yjs_materialization_action(
        webspace="default",
        control="http://127.0.0.1:8080",
        json_output=True,
    )

    assert captured == [
        "/api/node/yjs/webspaces/default/materialization?include_runtime=1",
        "/api/node/yjs/webspaces/default",
    ]
    assert rendered[-1][1] is True
