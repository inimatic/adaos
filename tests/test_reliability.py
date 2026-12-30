from __future__ import annotations

import asyncio
import importlib
import json
import sys
import threading
import time
from types import SimpleNamespace
import types

if "y_py" not in sys.modules:
    sys.modules["y_py"] = types.SimpleNamespace(YDoc=object)
if "ypy_websocket" not in sys.modules and importlib.util.find_spec("ypy_websocket") is None:
    ystore_mod = types.ModuleType("ypy_websocket.ystore")
    ystore_mod.BaseYStore = object
    ystore_mod.YDocNotFound = RuntimeError
    websocket_mod = types.ModuleType("ypy_websocket.websocket")
    websocket_mod.Websocket = object
    websocket_server_mod = types.ModuleType("ypy_websocket.websocket_server")
    websocket_server_mod.WebsocketServer = object
    yroom_mod = types.ModuleType("ypy_websocket.yroom")
    yroom_mod.YRoom = object
    yutils_mod = types.ModuleType("ypy_websocket.yutils")
    yutils_mod.create_update_message = lambda update: b"update:" + bytes(update or b"")
    ypy_websocket_mod = types.ModuleType("ypy_websocket")
    ypy_websocket_mod.__path__ = []  # type: ignore[attr-defined]
    ypy_websocket_mod.ystore = ystore_mod
    ypy_websocket_mod.yutils = yutils_mod
    sys.modules["ypy_websocket"] = ypy_websocket_mod
    sys.modules["ypy_websocket.ystore"] = ystore_mod
    sys.modules["ypy_websocket.websocket"] = websocket_mod
    sys.modules["ypy_websocket.websocket_server"] = websocket_server_mod
    sys.modules["ypy_websocket.yroom"] = yroom_mod
    sys.modules["ypy_websocket.yutils"] = yutils_mod

from fastapi import FastAPI
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from adaos.services.reliability import (
    ReadinessStatus,
    _event_model_phase0_communication_checkpoint,
    _hub_root_control_authority_snapshot,
    _hub_root_protocol_assessment,
    _hub_member_transport_evidence_snapshot,
    _connectivity_snapshot,
    _enrich_required_upstream_link_with_sidecar,
    _request_yjs_replay_pressure_compaction,
    _yjs_projection_guard_runtime_snapshot,
    _state_sync_snapshot,
    assess_transport_diagnostics,
    effective_channel_view,
    hub_member_connection_state_snapshot,
    hub_member_semantic_channels_snapshot,
    media_plane_runtime_snapshot,
    observe_hub_root_route_runtime,
    observe_route_e2e,
    mark_root_control_down,
    mark_root_control_up,
    mark_route_ready,
    note_root_control_reconnect,
    note_route_incident,
    record_runtime_event_loop_lag_sample,
    reliability_snapshot,
    reset_reliability_runtime_state,
    runtime_event_loop_lag_snapshot,
    set_integration_readiness,
    sidecar_runtime_snapshot,
    supervisor_transition_runtime_snapshot,
    yjs_sync_runtime_snapshot,
)
from adaos.services.runtime_lifecycle import reset_runtime_lifecycle


def _reset_state() -> None:
    reset_runtime_lifecycle()
    reset_reliability_runtime_state()


def test_hub_root_transport_assessment_does_not_double_count_reconnect_intent() -> None:
    reliability = importlib.import_module("adaos.services.reliability")

    assessment = reliability._hub_root_transport_assessment(
        [
            {"ts": 100.0, "event": "reconnect_requested"},
            {"ts": 101.0, "event": "attempt", "transport": "tcp"},
            {"ts": 102.0, "event": "connected", "transport": "tcp"},
        ],
        now_ts=103.0,
    )

    assert assessment["attempts_15m"] == 1
    assert assessment["connects_15m"] == 1
    assert assessment["failures_15m"] == 0
    assert assessment["state"] == "stable"


def test_hub_root_transport_attempt_sequence_counts_network_attempts_only(monkeypatch) -> None:
    reliability = importlib.import_module("adaos.services.reliability")
    _reset_state()
    clock = {"now": 100.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    reliability.record_hub_root_transport_event(event="reconnect_requested")
    clock["now"] = 101.0
    reliability.record_hub_root_transport_event(event="attempt", transport="tcp")
    clock["now"] = 102.0
    reliability.record_hub_root_transport_event(event="connected", transport="tcp")

    snapshot = reliability.hub_root_transport_strategy_snapshot(now_ts=103.0)
    assert snapshot["attempt_seq"] == 1
    assert snapshot["assessment"]["attempts_15m"] == 1
    assert snapshot["assessment"]["connects_15m"] == 1
    assert snapshot["assessment"]["state"] == "stable"


def test_runtime_event_loop_lag_snapshot_records_blocked_samples(monkeypatch) -> None:
    reliability = importlib.import_module("adaos.services.reliability")
    _reset_state()
    clock = {"now": 100.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    record_runtime_event_loop_lag_sample(
        lag_ms=12.25,
        interval_sec=1.0,
        threshold_ms=250.0,
        monitor_started_at=90.0,
    )

    nominal = runtime_event_loop_lag_snapshot()
    assert nominal["status"] == "nominal"
    assert nominal["last_lag_ms"] == 12.25
    assert nominal["breach_total"] == 0

    clock["now"] = 101.5
    record_runtime_event_loop_lag_sample(
        lag_ms=301.2345,
        interval_sec=1.0,
        threshold_ms=250.0,
        monitor_started_at=90.0,
    )

    blocked = runtime_event_loop_lag_snapshot()
    assert blocked["status"] == "blocked"
    assert blocked["last_lag_ms"] == 301.235
    assert blocked["max_lag_ms"] == 301.235
    assert blocked["breach_total"] == 1
    assert blocked["last_breach_ago_s"] == 0.0
    assert blocked["monitor_uptime_s"] == 11.5


def test_hub_reliability_snapshot_exposes_taxonomy_and_disables_root_bound_capabilities_until_ready() -> None:
    _reset_state()

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    assert "command" in snapshot["model"]["message_taxonomy"]
    assert "must_not_lose" in snapshot["model"]["delivery_classes"]
    assert snapshot["model"]["authority_boundaries"]["root"]["owns"]
    assert any(item["flow_id"] == "hub_root.control.lifecycle" for item in snapshot["model"]["flow_inventory"])

    tree = snapshot["runtime"]["readiness_tree"]
    assert tree["hub_local_core"]["status"] == "ready"
    assert tree["root_control"]["status"] == "unknown"

    matrix = snapshot["runtime"]["degraded_matrix"]
    assert matrix["execute_local_scenarios"]["allowed"] is True
    assert matrix["new_root_backed_member_admission"]["allowed"] is False
    assert matrix["root_routed_browser_proxy"]["allowed"] is False


def test_hub_reliability_snapshot_enables_route_and_integration_capabilities_when_signals_are_ready() -> None:
    _reset_state()
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    tree = snapshot["runtime"]["readiness_tree"]
    assert tree["root_control"]["status"] == "ready"
    assert tree["route"]["status"] == "ready"
    assert tree["integration"]["telegram"]["status"] == "degraded"
    assert snapshot["runtime"]["channel_diagnostics"]["root_control"]["stability"]["state"] == "stable"

    matrix = snapshot["runtime"]["degraded_matrix"]
    assert matrix["root_routed_browser_proxy"]["allowed"] is True
    assert matrix["telegram_action_completion"]["allowed"] is False

    set_integration_readiness(
        "telegram",
        status=ReadinessStatus.READY,
        summary="telegram delivery probe ok",
        observed=True,
    )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    assert snapshot["runtime"]["readiness_tree"]["integration"]["telegram"]["status"] == "ready"
    assert snapshot["runtime"]["degraded_matrix"]["telegram_action_completion"]["allowed"] is True


def test_hub_reliability_marks_root_backed_integration_as_stale_when_root_control_is_lost() -> None:
    _reset_state()
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    set_integration_readiness(
        "telegram",
        status=ReadinessStatus.READY,
        summary="telegram delivery probe ok",
        observed=True,
    )

    ready_snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )
    assert ready_snapshot["runtime"]["readiness_tree"]["integration"]["telegram"]["status"] == "ready"

    mark_root_control_down(details={"kind": "disconnected"})
    stale_snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    assert any(item["flow_id"] == "hub_root.integration.llm" for item in stale_snapshot["model"]["flow_inventory"])
    assert stale_snapshot["runtime"]["readiness_tree"]["root_control"]["status"] == "down"
    assert stale_snapshot["runtime"]["readiness_tree"]["integration"]["telegram"]["status"] == "degraded"
    assert stale_snapshot["runtime"]["degraded_matrix"]["telegram_action_completion"]["allowed"] is False
    assert stale_snapshot["runtime"]["channel_diagnostics"]["root_control"]["stability"]["state"] == "down"


def test_hub_reliability_marks_flapping_root_channel_when_it_repeatedly_disconnects() -> None:
    _reset_state()
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    mark_root_control_down(details={"kind": "disconnected"})
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_root_control_down(details={"kind": "disconnected"})
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    assert snapshot["runtime"]["readiness_tree"]["root_control"]["status"] == "degraded"
    assert snapshot["runtime"]["readiness_tree"]["route"]["status"] == "degraded"
    diag = snapshot["runtime"]["channel_diagnostics"]["root_control"]
    assert diag["recent_non_ready_transitions_5m"] == 2
    assert diag["recent_transitions_5m"] >= 5
    assert diag["stability"]["state"] == "flapping"
    assert isinstance(diag["recent_history"], list) and len(diag["recent_history"]) >= 5


def test_hub_reliability_marks_root_channel_unstable_after_reconnect_incident_without_explicit_down() -> None:
    _reset_state()
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats", "ws_tag": "tag-a"})
    note_root_control_reconnect(
        details={"server": "wss://api.inimatic.com/nats", "previous_ws_tag": "tag-a", "ws_tag": "tag-b"}
    )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    diag = snapshot["runtime"]["channel_diagnostics"]["root_control"]
    assert snapshot["runtime"]["readiness_tree"]["root_control"]["status"] == "degraded"
    assert diag["recent_non_ready_transitions_5m"] == 0
    assert diag["recent_impacting_incidents_5m"] == 1
    assert diag["stability"]["state"] in {"unstable", "flapping"}
    assert any(item["status"] == "reconnect" for item in diag["recent_history"])


def test_hub_reliability_restores_readiness_after_short_stable_hold(monkeypatch) -> None:
    _reset_state()
    reliability = importlib.import_module("adaos.services.reliability")
    clock = {"now": 1_774_017_000.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    for _ in range(2):
        clock["now"] += 1.0
        mark_root_control_down(details={"kind": "disconnected"})
        clock["now"] += 1.0
        mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
        mark_route_ready(details={"subject": "route.to_hub.*"})

    clock["now"] += reliability._incident_readiness_recovery_hold_s() + 0.1
    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    runtime = snapshot["runtime"]
    root_diag = runtime["channel_diagnostics"]["root_control"]
    assert root_diag["stability"]["state"] == "flapping"
    assert root_diag["recent_non_ready_transitions_5m"] == 2
    assert runtime["readiness_tree"]["root_control"]["status"] == "ready"
    assert runtime["readiness_tree"]["route"]["status"] == "ready"
    assert runtime["channel_overview"]["hub_root"]["effective_status"] == "ready"
    assert runtime["channel_overview"]["hub_root"]["effective_state"] == "stable"
    warning = runtime["readiness_tree"]["root_control"]["details"]["stability_warning"]
    assert warning["state"] == "flapping"
    assert warning["recent_non_ready_transitions_5m"] == 2


def test_incident_readiness_recovery_hold_is_bounded(monkeypatch) -> None:
    reliability = importlib.import_module("adaos.services.reliability")

    monkeypatch.setenv("ADAOS_RELIABILITY_INCIDENT_RECOVERY_HOLD_S", "0")
    assert reliability._incident_readiness_recovery_hold_s() == 1.0
    monkeypatch.setenv("ADAOS_RELIABILITY_INCIDENT_RECOVERY_HOLD_S", "30")
    assert reliability._incident_readiness_recovery_hold_s() == 30.0
    monkeypatch.setenv("ADAOS_RELIABILITY_INCIDENT_RECOVERY_HOLD_S", "invalid")
    assert reliability._incident_readiness_recovery_hold_s() == 15.0


def test_hub_reliability_recovers_ready_route_after_stable_probe_window(monkeypatch) -> None:
    _reset_state()
    reliability = importlib.import_module("adaos.services.reliability")
    clock = {"now": 1_774_017_000.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    for idx in range(5):
        clock["now"] += 20.0
        reliability.note_route_incident(
            status="no_upstream",
            summary="hub route frame arrived while upstream is not connected",
            details={"key_tag": f"route-{idx}", "t": "frame"},
        )
    clock["now"] += 360.0

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    route_diag = snapshot["runtime"]["channel_diagnostics"]["route"]
    assert route_diag["stability"]["state"] == "unstable"
    assert route_diag["recent_non_ready_transitions_5m"] == 0
    assert route_diag["recent_non_ready_transitions_15m"] == 0
    assert route_diag["recent_impacting_incidents_15m"] == 5
    assert snapshot["runtime"]["readiness_tree"]["route"]["status"] == "ready"
    assert snapshot["runtime"]["connectivity"]["browser_control_route"]["transport_state"] == "ready"


def test_effective_channel_view_ignores_stale_transport_instability_after_ready_window() -> None:
    view = effective_channel_view(
        "route",
        tree_item={
            "status": "ready",
            "summary": "hub route relay subscription installed",
        },
        diag_item={
            "stable_for_s": 464.0,
            "recent_non_ready_transitions_5m": 0,
            "recent_transitions_5m": 0,
            "stability": {
                "state": "unstable",
                "score": 85,
                "reason": "8 non-ready transitions in the last 15 minutes",
            },
        },
        transport_assessment={
            "state": "unstable",
            "reason": "recent reconnect attempts or failures indicate an unstable hub-root transport",
        },
    )

    assert view["status"] == "ready"
    assert view["state"] == "stable"


def test_hub_reliability_recovers_route_after_fresh_lightweight_probe(monkeypatch) -> None:
    _reset_state()
    reliability = importlib.import_module("adaos.services.reliability")
    clock = {"now": 1_774_017_000.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    clock["now"] += 1.0
    reliability.note_route_incident(
        status="no_upstream",
        summary="hub route frame arrived while upstream is not connected",
        details={"key_tag": "route-hot", "t": "frame"},
    )
    clock["now"] += 1.0
    observe_route_e2e(
        details={
            "last_http_probe_rx_at": clock["now"] - 0.2,
            "last_http_probe_reply_at": clock["now"],
            "last_http_rx_path": "/api/node/status",
            "last_http_reply_path": "/api/node/status",
            "last_http_reply_outcome": "http_inline_probe_replied",
        }
    )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    route_diag = snapshot["runtime"]["channel_diagnostics"]["route"]
    route_tree = snapshot["runtime"]["readiness_tree"]["route"]
    assert route_diag["recent_non_ready_transitions_5m"] == 0
    assert route_diag["recent_impacting_incidents_5m"] == 1
    assert route_diag["stability"]["state"] in {"unstable", "flapping"}
    assert route_tree["status"] == "ready"
    assert route_tree["details"]["incident_recovery"] == "fresh_lightweight_route_probe"
    assert snapshot["runtime"]["connectivity"]["browser_control_route"]["transport_state"] == "ready"
    assert snapshot["runtime"]["connectivity"]["browser_control_route"]["transition_state"] == "ready"


def test_session_route_incidents_remain_visible_without_amplifying_channel_transitions(monkeypatch) -> None:
    _reset_state()
    reliability = importlib.import_module("adaos.services.reliability")
    clock = {"now": 1_774_017_000.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    for idx, status in enumerate(("publish_fail", "no_upstream", "forced_close_no_upstream")):
        clock["now"] += 1.0
        note_route_incident(
            status=status,
            summary="session follow-up after a shared transport disconnect",
            details={"key_tag": f"session-{idx}", "impact_scope": "session"},
        )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    route_diag = snapshot["runtime"]["channel_diagnostics"]["route"]
    assert route_diag["recent_transitions_5m"] == 1
    assert route_diag["recent_non_ready_transitions_5m"] == 0
    assert route_diag["recent_incidents_5m"] == 3
    assert route_diag["recent_impacting_incidents_5m"] == 0
    assert route_diag["last_impacting_incident_at"] is None
    assert route_diag["stable_for_s"] == 3.0
    assert route_diag["stability"]["state"] == "stable"
    assert {item["class"] for item in route_diag["recent_incident_samples"]} == {
        "publish_fail",
        "no_upstream",
        "forced_close_no_upstream",
    }
    assert all(item["impacts_readiness"] is False for item in route_diag["recent_incident_samples"])


def test_channel_incident_restarts_recovery_hold_after_long_ready_period(monkeypatch) -> None:
    _reset_state()
    reliability = importlib.import_module("adaos.services.reliability")
    clock = {"now": 1_774_017_000.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    clock["now"] += 3600.0
    note_route_incident(
        status="dispatch_queue_full",
        summary="hub route handler queue is full",
        details={"impact_scope": "channel", "queue_size": 128},
    )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    route_diag = snapshot["runtime"]["channel_diagnostics"]["route"]
    assert route_diag["last_impacting_incident_at"] == clock["now"]
    assert route_diag["stable_for_s"] == 0.0
    assert route_diag["stability"]["state"] == "unstable"
    assert snapshot["runtime"]["readiness_tree"]["route"]["status"] == "degraded"


def test_hub_reliability_recovers_route_after_fresh_app_reply(monkeypatch) -> None:
    _reset_state()
    reliability = importlib.import_module("adaos.services.reliability")
    clock = {"now": 1_774_017_000.0}
    monkeypatch.setattr(reliability.time, "time", lambda: clock["now"])

    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})
    clock["now"] += 1.0
    note_route_incident(
        status="publish_fail",
        summary="hub route publish to_browser failed after NATS disconnect",
        details={"key_tag": "route-hot", "t": "http"},
    )
    clock["now"] += 2.0
    observe_route_e2e(
        details={
            "last_http_app_rx_at": clock["now"] - 0.4,
            "last_http_app_reply_at": clock["now"],
            "last_http_rx_path": "/api/node/reliability/summary",
            "last_http_reply_path": "/api/node/reliability/summary",
            "last_http_reply_outcome": "http_replied:200",
        }
    )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    route_tree = snapshot["runtime"]["readiness_tree"]["route"]
    assert route_tree["status"] == "ready"
    assert route_tree["details"]["incident_recovery"] == "fresh_app_route_reply"
    assert snapshot["runtime"]["connectivity"]["browser_control_route"]["transport_state"] == "ready"


def test_connectivity_snapshot_keeps_unstable_browser_route_distinct_from_reconnect() -> None:
    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root_browser": {
                "effective_status": "degraded",
                "effective_state": "unstable",
            }
        },
        supervisor_runtime={
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "ready",
                "served_by": "supervisor",
            },
            "status": {},
        },
    )

    route = snapshot["browser_control_route"]
    assert route["transport_state"] == "degraded"
    assert route["transition_state"] == "unstable"
    assert route["planned_transition"] == {"active": False, "reason": "unstable"}


def test_connectivity_snapshot_recovers_stale_browser_route_degradation_when_sidecar_ready() -> None:
    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root_browser": {
                "effective_status": "degraded",
                "effective_state": "flapping",
                "diagnostics": {"blockers": ["route.flapping"]},
            }
        },
        supervisor_runtime={
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "degraded",
                "reason": "browser route degraded; preserving active runtime-owned tunnels",
                "handoff_ready": True,
                "blockers": [],
            },
            "runtime": {
                "runtime_api_ready": True,
                "listener_running": True,
                "sidecar": {
                    "enabled": True,
                    "listener_running": True,
                    "transport_ready": True,
                },
            },
            "status": {},
        },
    )

    assert snapshot["required_upstream_link"]["transport_state"] == "ready"
    assert snapshot["required_upstream_link"]["served_by"] == "supervisor_sidecar"
    route = snapshot["browser_control_route"]
    assert route["transport_state"] == "ready"
    assert route["transition_state"] == "ready"
    assert route["reason"] == "sidecar_browser_route_ready"
    assert route["blockers"] == []


def test_connectivity_snapshot_recovers_runtime_managed_sidecar_route_without_supervisor() -> None:
    sidecar_runtime = {
        "enabled": True,
        "status": "ready",
        "remote_session_state": "ready",
        "transport_ready": True,
        "route_tunnel_contract": {
            "ws": {
                "current_owner": "sidecar",
                "handoff_ready": True,
            },
            "yws": {
                "current_owner": "sidecar",
                "handoff_ready": True,
            },
        },
    }

    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root": {
                "effective_status": "degraded",
                "effective_state": "unstable",
            },
            "hub_root_browser": {
                "effective_status": "degraded",
                "effective_state": "flapping",
                "diagnostics": {"blockers": ["route.flapping"]},
            },
        },
        supervisor_runtime={
            "available": False,
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "unknown",
                "blockers": [],
            },
            "status": {},
        },
        sidecar_runtime=sidecar_runtime,
    )

    required = snapshot["required_upstream_link"]
    assert required["transport_state"] == "ready"
    assert required["transition_state"] == "ready"
    assert required["served_by"] == "sidecar_runtime"
    route = snapshot["browser_control_route"]
    assert route["transport_state"] == "ready"
    assert route["transition_state"] == "ready"
    assert route["reason"] == "sidecar_browser_route_ready"
    assert route["blockers"] == []


def test_disabled_dev_supervisor_is_not_a_runtime_readiness_blocker() -> None:
    reliability = importlib.import_module("adaos.services.reliability")
    disabled = {
        "available": False,
        "source": "supervisor.disabled",
        "status": {},
        "runtime": {},
    }

    surface = reliability._supervisor_browser_safe_surface(payload=disabled)
    upstream = reliability._supervisor_required_upstream_link(payload=disabled)
    connectivity = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
            "hub_root_browser": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
        },
        supervisor_runtime={**disabled, "required_upstream_link": upstream},
    )

    assert surface == {
        "state": "not_applicable",
        "ready": True,
        "carried_by_reliability": False,
        "transition_state": None,
        "transition_phase": None,
        "transition_mode_visible": False,
        "candidate_runtime_visible": False,
        "warm_switch_visible": False,
        "served_by": "runtime",
        "blockers": [],
    }
    assert upstream["state"] == "not_applicable"
    assert upstream["ready"] is True
    assert upstream["blockers"] == []
    assert connectivity["required_upstream_link"]["transport_state"] == "ready"
    assert connectivity["required_upstream_link"]["served_by"] == "runtime_channel_overview"

    checkpoint = _event_model_phase0_communication_checkpoint(
        sync_runtime={"channel_contract": {"completed_for_scope": True}},
        sidecar_runtime={
            "enabled": True,
            "continuity_contract": {
                "required": False,
                "current_support": "not_applicable",
            },
            "route_tunnel_contract": {
                "ws": {"current_owner": "sidecar", "handoff_ready": True},
                "yws": {"current_owner": "sidecar", "handoff_ready": True},
            },
        },
        hub_root_protocol={
            "hardening_coverage": {
                "state": "complete",
                "covered_flows": 6,
                "total_flows": 6,
            }
        },
        supervisor_runtime={**disabled, "browser_safe_surface": surface},
    )
    supervisor_evidence = checkpoint["tasks"]["phase0.runtime_comm_ready"][
        "evidence"
    ]["browser_safe_supervisor_continuity"]
    assert checkpoint["ready"] is True
    assert supervisor_evidence["state"] == "not_applicable"
    assert supervisor_evidence["blockers"] == []


def test_connectivity_snapshot_uses_channel_overview_when_supervisor_link_temporarily_missing() -> None:
    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
            "hub_root_browser": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
        },
        supervisor_runtime={
            "available": False,
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "unknown",
                "blockers": [
                    "supervisor.public_update_status.unavailable",
                    "supervisor.hub_root.watchdog.hidden",
                ],
            },
            "status": {},
        },
    )

    required = snapshot["required_upstream_link"]
    assert required["kind"] == "hub_root"
    assert required["transport_state"] == "ready"
    assert required["transition_state"] == "ready"
    assert required["served_by"] == "runtime_channel_overview"
    assert required["blockers"] == []


def test_connectivity_snapshot_overrides_stale_supervisor_browser_route_degradation() -> None:
    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
            "hub_root_browser": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
        },
        supervisor_runtime={
            "available": True,
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "degraded",
                "reason": "browser route degraded; preserving active runtime-owned tunnels",
                "served_by": "supervisor",
                "blockers": [],
            },
            "status": {},
        },
    )

    required = snapshot["required_upstream_link"]
    assert required["kind"] == "hub_root"
    assert required["transport_state"] == "ready"
    assert required["transition_state"] == "ready"
    assert required["served_by"] == "runtime_channel_overview"
    assert required["reason"] == "runtime channel overview recovered after stale supervisor browser-route degradation"
    assert required["blockers"] == []


def test_connectivity_snapshot_clears_stale_waiting_restart_after_terminal_update() -> None:
    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
            "hub_root_browser": {
                "effective_status": "ready",
                "effective_state": "stable",
            },
        },
        supervisor_runtime={
            "available": True,
            "status": {
                "state": "succeeded",
                "phase": "validate",
                "message": "core update target already active; request deduplicated",
            },
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "ready",
                "transition_state": "waiting_restart",
                "ready": True,
                "reason": "root_promotion_pending",
                "served_by": "supervisor_runtime",
                "blockers": [],
            },
        },
    )

    required = snapshot["required_upstream_link"]
    assert required["transport_state"] == "ready"
    assert required["transition_state"] == "ready"
    assert required["planned_transition"] == {
        "active": False,
        "reason": "supervisor_update_terminal",
    }


def test_connectivity_snapshot_keeps_degraded_upstream_link_distinct_from_reconnect() -> None:
    snapshot = _connectivity_snapshot(
        node_id="node-1",
        channel_overview={
            "hub_root_browser": {
                "effective_status": "degraded",
                "effective_state": "unstable",
            }
        },
        supervisor_runtime={
            "required_upstream_link": {
                "kind": "hub_root",
                "state": "degraded",
                "reason": "browser route degraded; preserving active runtime-owned tunnels",
                "served_by": "supervisor",
                "blockers": [],
            },
            "status": {},
        },
    )

    required = snapshot["required_upstream_link"]
    assert required["transport_state"] == "degraded"
    assert required["transition_state"] == "degraded"
    assert required["planned_transition"] == {
        "active": False,
        "reason": "browser route degraded; preserving active runtime-owned tunnels",
    }


def test_hub_reliability_snapshot_exposes_route_reset_runtime_details() -> None:
    _reset_state()
    observe_hub_root_route_runtime(
        last_reset_at=1_774_017_180.0,
        last_reset_reason="nats_reconnected",
        last_reset_closed_tunnels=3,
        last_reset_dropped_pending=11,
        last_reset_notified_browser=2,
        reset_total=4,
    )

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    route_runtime = snapshot["runtime"]["hub_root_protocol"]["route_runtime"]
    assert route_runtime["last_reset_reason"] == "nats_reconnected"
    assert route_runtime["last_reset_closed_tunnels"] == 3
    assert route_runtime["last_reset_dropped_pending"] == 11
    assert route_runtime["last_reset_notified_browser"] == 2
    assert route_runtime["reset_total"] == 4
    assert route_runtime["last_reset_ago_s"] is not None


def test_hub_root_control_authority_uses_latest_lifecycle_stream() -> None:
    protocol = {
        "traffic_classes": {
            "control": {
                "active_subscriptions": 1,
                "policy": {
                    "stale_authority_after_s": 60,
                },
            },
        },
        "streams": {
            "hub-control:lifecycle:sn_1:old": {
                "stream_id": "hub-control:lifecycle:sn_1:old",
                "flow_id": "hub_root.control.lifecycle",
                "ack_total": 10,
                "last_issued_cursor": 10,
                "last_acked_cursor": 10,
                "last_issue_at": 1_000.0,
                "last_ack_at": 1_000.0,
                "updated_at": 1_000.0,
                "last_ack_ago_s": 3600.0,
            },
            "hub-control:lifecycle:sn_1:fresh": {
                "stream_id": "hub-control:lifecycle:sn_1:fresh",
                "flow_id": "hub_root.control.lifecycle",
                "ack_total": 2,
                "last_issued_cursor": 2,
                "last_acked_cursor": 2,
                "last_issue_at": 2_000.0,
                "last_ack_at": 2_001.0,
                "updated_at": 2_001.0,
                "last_ack_ago_s": 2.0,
            },
        },
    }

    authority = _hub_root_control_authority_snapshot(protocol)
    assessment = _hub_root_protocol_assessment(protocol)

    assert authority["state"] == "fresh"
    assert authority["stream_id"] == "hub-control:lifecycle:sn_1:fresh"
    assert authority["ack_age_s"] == 2.0
    assert assessment["state"] == "nominal"


def test_hub_root_protocol_accepts_fresh_acked_authority_without_control_subscription() -> None:
    protocol = {
        "traffic_classes": {
            "control": {
                "active_subscriptions": 0,
                "policy": {"stale_authority_after_s": 60},
            },
            "route": {"active_subscriptions": 1},
        },
        "streams": {
            "hub-control:lifecycle:sn_1:current": {
                "stream_id": "hub-control:lifecycle:sn_1:current",
                "flow_id": "hub_root.control.lifecycle",
                "ack_total": 5,
                "last_issued_cursor": 5,
                "last_acked_cursor": 5,
                "last_issue_at": 2_000.0,
                "last_ack_at": 2_001.0,
                "updated_at": 2_001.0,
                "last_ack_ago_s": 2.0,
            },
        },
    }

    assessment = _hub_root_protocol_assessment(protocol)

    assert assessment == {"state": "nominal", "reason": "no_active_protocol_pressure"}


def test_hub_root_protocol_aging_authority_does_not_claim_subscription_missing() -> None:
    protocol = {
        "traffic_classes": {
            "control": {"active_subscriptions": 0, "policy": {"stale_authority_after_s": 30}},
            "route": {"active_subscriptions": 1},
        },
        "streams": {
            "current": {
                "flow_id": "hub_root.control.lifecycle", "traffic_class": "control", "ack_total": 5,
                "last_issue_at": 2000.0, "last_ack_at": 2001.0,
                "last_issue_ago_s": 15.05, "last_ack_ago_s": 15.01,
            },
        },
    }
    assert _hub_root_control_authority_snapshot(protocol)["state"] == "aging"
    assessment = _hub_root_protocol_assessment(protocol)
    assert assessment == {"state": "pressure", "reason": "aging_authority:hub_root.control.lifecycle"}

    # The boundary remains enforced: losing a current ack must still close
    # admission even when a cached higher-level summary once said "ready".
    protocol["streams"]["current"]["last_ack_ago_s"] = 30.0
    assert _hub_root_control_authority_snapshot(protocol)["state"] == "stale"
    assessment = _hub_root_protocol_assessment(protocol)
    assert assessment["state"] == "degraded"
    assert "control_subscription_missing" in assessment["reason"]
    assert "stale_authority:hub_root.control.lifecycle" in assessment["reason"]


def test_hub_root_protocol_missing_ack_still_rejects_subscriptionless_authority() -> None:
    protocol = {
        "traffic_classes": {"control": {"active_subscriptions": 0, "policy": {"stale_authority_after_s": 30}}},
        "streams": {"current": {"flow_id": "hub_root.control.lifecycle", "ack_total": 0, "last_issue_ago_s": 31.0}},
    }
    assert _hub_root_control_authority_snapshot(protocol)["state"] == "missing"
    assessment = _hub_root_protocol_assessment(protocol)
    assert assessment["state"] == "degraded"
    assert "control_subscription_missing" in assessment["reason"]


def test_hub_member_connection_state_uses_persisted_runtime_projection_for_linkless_members(monkeypatch) -> None:
    class _FakeDirectory:
        def list_known_nodes(self):
            return [
                {
                    "node_id": "member-2",
                    "subnet_id": "sn_1",
                    "roles": ["member"],
                    "hostname": "kitchen-member",
                    "node_state": "ready",
                    "last_seen": 1_700_000_050.0,
                    "online": True,
                    "capacity": {"io": [], "skills": [], "scenarios": []},
                    "runtime_projection": {
                        "captured_at": 1_700_000_040.0,
                        "node_names": ["Kitchen East"],
                        "primary_node_name": "Kitchen East",
                        "ready": True,
                        "node_state": "ready",
                        "snapshot": {
                            "captured_at": 1_700_000_040.0,
                            "node_state": "ready",
                            "build": {"runtime_version": "0.2.0", "runtime_git_short_commit": "abc1234"},
                            "update_status": {"state": "succeeded", "phase": "validate"},
                        },
                    },
                }
            ]

    monkeypatch.setattr(
        "adaos.services.subnet.link_manager.hub_link_manager_snapshot",
        lambda: {"members": [], "member_total": 0, "connected_total": 0, "updated_at": 1_700_000_060.0},
    )
    monkeypatch.setattr(
        "adaos.services.registry.subnet_directory.get_directory",
        lambda: _FakeDirectory(),
    )
    monkeypatch.setattr(
        "adaos.services.device_inventory.list_devices",
        lambda kind=None, include_detached=False: [
            {
                "ref": "member:member-2",
                "kind": "member",
                "identity": {"node_id": "member-2"},
                "policy": {
                    "present": True,
                    "managed_state": "managed",
                    "display_name": "Kitchen tablet",
                    "effective_name": "Kitchen tablet",
                    "access_class": "device",
                    "lifetime_mode": "permanent",
                },
                "runtime": {"connected_to_subnet": True},
            }
        ],
    )
    monkeypatch.setattr(
        "adaos.services.reliability.time.time",
        lambda: 1_700_000_060.0,
    )

    snapshot = hub_member_connection_state_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
        node_id="hub-1",
        node_names=["Main Hub"],
    )

    assert snapshot["assessment"]["reason"] == "known_members_without_links"
    assert snapshot["known_total"] == 1
    member = snapshot["known_members"][0]
    assert member["device_ref"] == "member:member-2"
    assert member["managed_state"] == "managed"
    assert member["display_name"] == "Kitchen tablet"
    assert member["effective_name"] == "Kitchen tablet"
    assert member["connected_to_subnet"] is True
    assert member["observed_via"] == "subnet_directory"
    assert member["availability_scope"] == "active"
    assert member["availability_reason"] == "directory_online"
    assert member["label"] == "Kitchen tablet"
    assert member["node_names"] == ["Kitchen East"]
    assert member["snapshot_ready"] is True
    assert member["snapshot_state"] == "fresh"
    assert member["runtime_projection_freshness"]["state"] == "fresh"
    assert member["snapshot_update_state"] == "succeeded"
    assert member["snapshot_runtime_version"] == "0.2.0"


def test_hub_member_connection_state_keeps_old_linkless_member_as_dormant_inventory(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_MEMBER_AVAILABILITY_DORMANT_AFTER_S", raising=False)

    class _FakeDirectory:
        def list_known_nodes(self):
            return [
                {
                    "node_id": "codespaces-old",
                    "roles": ["member"],
                    "hostname": "codespaces-old",
                    "last_seen": 1_699_000_000.0,
                    "online": False,
                    "runtime_projection": {
                        "captured_at": 1_699_000_000.0,
                        "node_names": ["Old codespace"],
                    },
                }
            ]

    monkeypatch.setattr(
        "adaos.services.subnet.link_manager.hub_link_manager_snapshot",
        lambda: {"members": [], "member_total": 0, "connected_total": 0, "updated_at": 1_700_000_000.0},
    )
    monkeypatch.setattr(
        "adaos.services.registry.subnet_directory.get_directory",
        lambda: _FakeDirectory(),
    )
    monkeypatch.setattr(
        "adaos.services.device_inventory.list_devices",
        lambda kind=None, include_detached=False: [],
    )
    monkeypatch.setattr("adaos.services.reliability.time.time", lambda: 1_700_000_000.0)

    snapshot = hub_member_connection_state_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
        node_id="hub-1",
        node_names=["Main Hub"],
    )

    assert snapshot["known_total"] == 1
    assert snapshot["linkless_total"] == 1
    assert snapshot["assessment"] == {"state": "idle", "reason": "no_members_connected"}
    member = snapshot["known_members"][0]
    assert member["availability_scope"] == "dormant"
    assert member["availability_reason"] == "offline_retention"
    assert member["last_seen_ago_s"] == 1_000_000.0
    assert snapshot["availability_policy"]["dormant_after_s"] == 604_800.0


def test_hub_member_connection_state_uses_controller_power_for_exact_member(monkeypatch) -> None:
    from types import SimpleNamespace

    from adaos.services.registry import dedicated_member_power

    node = {"subnet_id": "sn_exact", "roles": ["member"], "node_label": "Cloud GPU Small", "online": False,
            "last_seen": 1_699_990_000.0}
    directory = SimpleNamespace(list_known_nodes=lambda: [
        {**node, "node_id": "cloud-current"}, {**node, "node_id": "cloud-other"},
    ])
    monkeypatch.setattr("adaos.services.registry.subnet_directory.get_directory", lambda: directory)
    monkeypatch.setattr("adaos.services.subnet.link_manager.hub_link_manager_snapshot", lambda: {"members": []})
    monkeypatch.setattr("adaos.services.device_inventory.list_devices", lambda **kwargs: [])
    monkeypatch.setattr("adaos.services.reliability.time.time", lambda: 1_700_000_000.0)
    observation = dedicated_member_power._project_status("sn_exact", {"node": {
        "member_id": "cloud-current", "phase": "stopped", "profile_saved": True,
        "stop_releases_vm": True, "billing_state": "released",
    }})
    monkeypatch.setattr(dedicated_member_power, "_observation", observation)

    snapshot = hub_member_connection_state_snapshot(
        role="hub", route_mode="hub", connected_to_hub=None, node_id="hub-1",
    )

    sleeping, other = snapshot["known_members"]
    assert sleeping["state"] == sleeping["availability_scope"] == "sleeping"
    assert sleeping["availability_reason"] == "dedicated_cloud_stopped"
    assert other["state"] == "offline"
    assert other["availability_scope"] == "active"
    assert other["availability_reason"] == "recently_offline"


def test_hub_member_connection_state_ignores_detached_linkless_members(monkeypatch) -> None:
    class _FakeDirectory:
        def list_known_nodes(self):
            return [
                {
                    "node_id": "member-2",
                    "subnet_id": "sn_1",
                    "roles": ["member"],
                    "hostname": "old-member",
                    "last_seen": 1_700_000_050.0,
                    "online": False,
                    "runtime_projection": {
                        "captured_at": 1_700_000_040.0,
                        "node_names": ["Old member"],
                        "ready": False,
                    },
                }
            ]

    monkeypatch.setattr(
        "adaos.services.subnet.link_manager.hub_link_manager_snapshot",
        lambda: {"members": [], "member_total": 0, "connected_total": 0, "updated_at": 1_700_000_060.0},
    )
    monkeypatch.setattr(
        "adaos.services.registry.subnet_directory.get_directory",
        lambda: _FakeDirectory(),
    )
    monkeypatch.setattr(
        "adaos.services.device_inventory.list_devices",
        lambda kind=None, include_detached=False: [
            {
                "ref": "member:member-2",
                "kind": "member",
                "identity": {"node_id": "member-2"},
                "policy": {
                    "present": True,
                    "managed_state": "detached",
                    "admission_policy": "detached",
                    "effective_name": "Old member",
                },
                "runtime": {"connected_to_subnet": False},
            }
        ]
        if include_detached
        else [],
    )
    monkeypatch.setattr(
        "adaos.services.reliability.time.time",
        lambda: 1_700_000_060.0,
    )

    snapshot = hub_member_connection_state_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
        node_id="hub-1",
        node_names=["Main Hub"],
    )

    assert snapshot["assessment"] == {"state": "idle", "reason": "no_members_connected"}
    assert snapshot["known_total"] == 0
    assert snapshot["linkless_total"] == 0
    assert snapshot["known_members"] == []


def test_assess_transport_diagnostics_marks_unstable_on_reader_termination_and_tag_change() -> None:
    now_ts = 1_774_017_180.0
    assessment = assess_transport_diagnostics(
        [
            {
                "ts": now_ts - 12.0,
                "source": "periodic",
                "ws_tag": "tag-a",
                "nc_connected": True,
                "reading_task": {"done": False},
                "err": None,
            },
            {
                "ts": now_ts - 3.0,
                "source": "periodic",
                "ws_tag": "tag-a",
                "nc_connected": True,
                "reading_task": {"done": True},
                "err": None,
            },
            {
                "ts": now_ts - 1.0,
                "source": "periodic",
                "ws_tag": "tag-b",
                "nc_connected": True,
                "reading_task": {"done": False},
                "err": None,
            },
        ],
        now_ts=now_ts,
    )

    assert assessment["state"] in {"unstable", "flapping", "down"}
    assert assessment["recent_tag_changes_5m"] == 1
    assert assessment["recent_incidents_5m"] >= 1
    assert "reading_task_terminated" in assessment["last_incident_reasons"]


def test_assess_transport_diagnostics_marks_flapping_on_repeated_error_callbacks() -> None:
    now_ts = 1_774_017_300.0
    assessment = assess_transport_diagnostics(
        [
            {
                "ts": now_ts - 240.0,
                "source": "error_cb",
                "ws_tag": "tag-a",
                "nc_connected": True,
                "reading_task": {"done": False},
                "err": "UnexpectedEOF: nats: unexpected EOF",
            },
            {
                "ts": now_ts - 120.0,
                "source": "error_cb",
                "ws_tag": "tag-b",
                "nc_connected": True,
                "reading_task": {"done": False},
                "err": "UnexpectedEOF: nats: unexpected EOF",
            },
            {
                "ts": now_ts - 5.0,
                "source": "periodic",
                "ws_tag": "tag-c",
                "nc_connected": True,
                "reading_task": {"done": True},
                "err": None,
            },
        ],
        now_ts=now_ts,
    )

    assert assessment["state"] in {"flapping", "down"}
    assert assessment["recent_error_records_5m"] >= 1
    assert assessment["recent_tag_changes_15m"] >= 2
    assert assessment["recent_hard_incidents_5m"] >= 1


def test_hub_member_semantic_channels_snapshot_exposes_media_route_contract() -> None:
    snapshot = hub_member_semantic_channels_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
        hub_root_protocol={},
        transport_evidence={
            "webrtc_data:events": {"available": False},
            "webrtc_data:yjs": {"available": False},
            "ws": {"available": False},
            "yws": {"available": False},
            "root_route_proxy": {"available": False},
            "member_link_ws": {"available": False},
            "webrtc_media": {"available": True},
            "member_browser_webrtc_media": {
                "available": False,
                "possible": True,
                "admitted": False,
                "reason": "member_browser_direct_not_admitted",
                "candidate_member_total": 1,
                "candidate_members": ["member-1"],
                "preferred_member_id": "member-1",
                "browser_session_total": 1,
            },
            "root_media_relay": {"available": True},
        },
    )

    media = snapshot["channels"]["hub_member.media"]
    assert media["route_intent"] == "live_stream"
    assert media["delivery_topology"] == "hub_webrtc_loopback"
    assert media["producer_authority"] == "hub"
    assert media["preferred_member_id"] == "member-1"
    assert media["member_browser_direct"]["possible"] is True
    assert media["member_browser_direct"]["admitted"] is False
    assert media["member_browser_direct"]["candidate_members"] == ["member-1"]
    assert media["attempt"]["active_route"] == "hub_webrtc_loopback"
    assert media["attempt"]["sequence"] == 1
    assert media["fallback_chain"] == [
        "member_browser_direct",
        "hub_webrtc_loopback",
        "root_media_relay",
    ]


def test_hub_member_semantic_channels_treats_runtime_bound_member_sync_as_nominal() -> None:
    _reset_state()
    snapshot = hub_member_semantic_channels_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
        hub_root_protocol={},
        transport_evidence={
            "webrtc_data:events": {"available": True},
            "webrtc_data:yjs": {
                "available": True,
                "browser_hub_only": True,
                "runtime_bound": False,
            },
            "ws": {"available": True},
            "yws": {"available": True},
            "root_route_proxy": {"available": True},
            "member_link_ws": {"available": True},
            "webrtc_media": {"available": False},
            "member_browser_webrtc_media": {"available": False},
            "root_media_relay": {"available": True},
        },
    )

    assert snapshot["channels"]["hub_member.command"]["active_path"] == "webrtc_data:events"
    assert snapshot["channels"]["hub_member.sync"]["active_path"] == "member_link_ws"
    assert snapshot["assessment"] == {
        "state": "nominal",
        "reason": "single_active_authority_paths",
    }


def test_hub_member_transport_evidence_counts_only_media_capable_members(monkeypatch) -> None:
    import adaos.services.media_capability as media_capability

    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway_ws",
        SimpleNamespace(
            gateway_transport_snapshot=lambda **_kwargs: {
                "transports": {},
                "ownership": {
                    "ws": {
                        "current_owner": "runtime",
                        "lifecycle_manager": "supervisor",
                        "planned_owner": "sidecar",
                        "migration_phase": "phase_2_route_tunnel_ownership",
                        "handoff_ready": False,
                        "handoff_blockers": ["browser route websocket still terminates in the runtime FastAPI app"],
                    },
                    "yws": {
                        "current_owner": "runtime",
                        "lifecycle_manager": "supervisor",
                        "planned_owner": "sidecar",
                        "migration_phase": "phase_2_route_tunnel_ownership",
                        "handoff_ready": False,
                        "handoff_blockers": ["Yjs websocket/session ownership still lives in the runtime gateway"],
                    },
                },
            },
            active_browser_session_snapshot=lambda: {
                "peers": [
                    {"device_id": "browser-1", "connection_state": "connected"},
                ]
            },
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.webrtc.peer",
        SimpleNamespace(
            webrtc_peer_snapshot=lambda: {
                "peer_total": 0,
                "connected_peers": 0,
                "incoming_audio_tracks": 0,
                "incoming_video_tracks": 0,
                "loopback_audio_tracks": 0,
                "loopback_video_tracks": 0,
                "open_events_channels": 0,
                "open_yjs_channels": 0,
            }
        ),
    )
    monkeypatch.setattr(
        media_capability,
        "_directory_nodes",
        lambda: [
            {
                "node_id": "member-capable",
                "roles": ["member"],
                "online": True,
                "node_state": "ready",
                "capacity": {
                    "io": [
                        {
                            "io_type": "webrtc_media",
                            "capabilities": [
                                "webrtc:av",
                                "producer:member",
                                "topology:member_browser_direct",
                                "media:live_stream",
                                "state:available",
                            ],
                            "priority": 60,
                        }
                    ]
                },
            },
            {
                "node_id": "member-incapable",
                "roles": ["member"],
                "online": True,
                "node_state": "ready",
                "capacity": {
                    "io": [
                        {
                            "io_type": "say",
                            "capabilities": ["text", "state:available"],
                            "priority": 40,
                        }
                    ]
                },
            },
        ],
    )
    monkeypatch.setattr(media_capability, "_live_member_links", lambda: [])

    evidence = _hub_member_transport_evidence_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
        hub_root_protocol={},
    )

    member_browser = evidence["member_browser_webrtc_media"]
    assert member_browser["possible"] is True
    assert member_browser["candidate_member_total"] == 1
    assert member_browser["candidate_members"] == ["member-capable"]
    assert member_browser["preferred_member_id"] == "member-capable"
    assert evidence["ws"]["owner"] == "runtime"
    assert evidence["ws"]["planned_owner"] == "sidecar"
    assert evidence["yws"]["lifecycle_manager"] == "supervisor"


def test_sidecar_runtime_snapshot_exposes_scope_and_lifecycle_manager(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: tmp_path / "realtime_sidecar.jsonl",
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None: {"listener_running": True, "listener_pid": 42},
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda: {
                "current_support": "planned",
                "lifecycle_manager": "supervisor",
                "ownership_boundary": "transport_only",
                "ws": {
                    "current_owner": "runtime",
                    "planned_owner": "sidecar",
                    "delegation_mode": "not_implemented",
                    "handoff_ready": False,
                    "blockers": ["browser route websocket still terminates in the runtime FastAPI app"],
                },
                "yws": {
                    "current_owner": "runtime",
                    "planned_owner": "sidecar",
                    "delegation_mode": "not_implemented",
                    "handoff_ready": False,
                    "blockers": ["Yjs websocket/session ownership still lives in the runtime gateway"],
                },
            },
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={
            "update_guard": {
                "hub_sidecar_continuity_required": True,
                "member_runtime_update": "defer",
                "hub_runtime_update": "preserve_sidecar",
                "observed_live_topology": "member_browser_direct",
                "reason": "member owns the active browser media path",
            }
        },
    )

    assert snapshot["enabled"] is True
    assert snapshot["enablement"]["enabled"] is True
    assert snapshot["enablement"]["source"] == "legacy_runtime"
    assert snapshot["transport_owner"] == "sidecar"
    assert snapshot["lifecycle_manager"] == "supervisor"
    assert snapshot["scope"]["current_boundaries"] == ["hub_root_transport"]
    assert snapshot["scope"]["runtime_fallback_boundaries"] == ["browser_events_ws", "browser_yjs_ws"]
    assert snapshot["scope"]["planned_next_boundaries"] == ["browser_events_ws", "browser_yjs_ws"]
    assert snapshot["continuity_contract"]["required"] is True
    assert snapshot["continuity_contract"]["member_runtime_update"] == "defer"
    assert snapshot["continuity_contract"]["hub_runtime_update"] == "preserve_sidecar"
    assert snapshot["continuity_contract"]["current_support"] == "planned"
    assert snapshot["continuity_contract"]["pending_boundaries"] == ["browser_events_ws", "browser_yjs_ws"]
    assert snapshot["progress"]["target"] == "first_browser_realtime_tunnel"
    assert snapshot["progress"]["completed_milestones"] == 2
    assert snapshot["progress"]["milestone_total"] == 4
    assert snapshot["progress"]["current_milestone"] == "browser_events_ws_handoff"
    assert snapshot["route_ready"] == "planned"
    assert snapshot["sync_ready"] == "planned"
    assert snapshot["delegations"]["route_tunnel_transport"] is False
    assert snapshot["delegations"]["sync_transport"] is False
    assert snapshot["route_tunnel_contract"]["ownership_boundary"] == "transport_only"
    assert snapshot["route_tunnel_contract"]["ws"]["planned_owner"] == "sidecar"
    assert snapshot["route_tunnel_contract"]["yws"]["delegation_mode"] == "not_implemented"


def test_sidecar_runtime_snapshot_promotes_route_tunnel_readiness_into_scope_and_continuity(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: tmp_path / "realtime_sidecar.jsonl",
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None: {"listener_running": True, "listener_pid": 77},
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda: {
                "current_support": "planned",
                "lifecycle_manager": "supervisor",
                "ownership_boundary": "transport_only",
                "ws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "delegation_mode": "local_ipc_proxy",
                    "listener_ready": True,
                    "handoff_ready": True,
                    "blockers": [],
                },
                "yws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "delegation_mode": "local_ipc_proxy",
                    "listener_ready": True,
                    "handoff_ready": True,
                    "blockers": [],
                },
            },
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={
            "update_guard": {
                "hub_sidecar_continuity_required": True,
                "member_runtime_update": "defer",
                "hub_runtime_update": "preserve_sidecar",
                "observed_live_topology": "member_browser_direct",
                "reason": "member owns the active browser media path",
            }
        },
    )

    assert snapshot["route_ready"] == "ready"
    assert snapshot["sync_ready"] == "ready"
    assert snapshot["enablement"]["enabled"] is True
    assert snapshot["delegations"]["route_tunnel_transport"] is True
    assert snapshot["delegations"]["sync_transport"] is True
    assert snapshot["scope"]["current_boundaries"] == [
        "hub_root_transport",
        "browser_events_ws",
        "browser_yjs_ws",
    ]
    assert snapshot["scope"]["planned_next_boundaries"] == []
    assert snapshot["continuity_contract"]["current_support"] == "ready"
    assert snapshot["continuity_contract"]["ready_boundaries"] == [
        "browser_events_ws",
        "browser_yjs_ws",
    ]


def test_sidecar_runtime_snapshot_reports_starting_when_enabled_without_diag(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: tmp_path / "realtime_sidecar.jsonl",
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None: {
                "listener_running": True,
                "listener_pid": 42,
                "managed_alive": True,
            },
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda: {},
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={},
    )

    assert snapshot["status"] == "unknown"
    assert snapshot["session_state"] == "starting"
    assert snapshot["status_reason"] == "sidecar process is running but has not emitted diagnostics yet"
    assert snapshot["diag_fresh"] is False


def test_sidecar_runtime_snapshot_reports_local_only_and_connect_error_details(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    diag_path = tmp_path / "realtime_sidecar.jsonl"
    diag_path.write_text(
        (
            '{"ts": 100.0, "local_connected_ago_s": 0.2, "remote_connect_fail_total": 2, '
            '"last_remote_connect_error": "ConnectError: dial tcp timeout"}\n'
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("adaos.services.reliability.time.time", lambda: 105.0)
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: diag_path,
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None: {"listener_running": True, "listener_pid": 77},
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda: {},
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={},
    )

    assert snapshot["status"] == "degraded"
    assert snapshot["session_state"] == "local_only"
    assert snapshot["status_reason"] == "local listener is active but remote session is not connected"
    assert snapshot["diag_fresh"] is True
    assert snapshot["transport_provenance"]["last_connect_error_class"] == "ConnectError"
    assert snapshot["transport_provenance"]["last_connect_error_message"] == "ConnectError: dial tcp timeout"
    assert snapshot["continuity_contract"]["pending_boundaries"] == []
    assert snapshot["progress"]["state"] == "in_progress"
    assert snapshot["progress"]["completed_milestones"] == 2
    assert snapshot["progress"]["current_milestone"] == "browser_events_ws_handoff"

    fallback_snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={
            "selected_server": "wss://ru.api.inimatic.com/nats",
            "effective_transport": "ws",
            "last_event": "connected",
            "recent_events": [
                {
                    "event": "connected",
                    "server": "wss://ru.api.inimatic.com/nats",
                    "transport": "ws",
                }
            ],
        },
        media_runtime={},
    )

    assert fallback_snapshot["status"] == "standby"
    assert fallback_snapshot["session_state"] == "standby"
    assert fallback_snapshot["remote_session_state"] == "standby"
    assert fallback_snapshot["transport_owner"] == "runtime"
    assert fallback_snapshot["control_ready"] == "delegated"
    assert fallback_snapshot["delegations"]["hub_root_transport"] is False


def test_sidecar_runtime_snapshot_does_not_reuse_historical_remote_connect_as_readiness(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    diag_path = tmp_path / "realtime_sidecar.jsonl"
    diag_path.write_text(
        json.dumps(
            {
                "ts": 100.0,
                "active_session": False,
                "active_session_total": 0,
                "remote_connected_ago_s": 52.0,
                "last_error": None,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("adaos.services.reliability.time.time", lambda: 101.0)
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: diag_path,
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None: {
                "listener_running": True,
                "listener_pid": 77,
            },
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda: {},
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={},
    )

    assert snapshot["status"] == "degraded"
    assert snapshot["transport_ready"] is False
    assert snapshot["remote_session_state"] == "down"
    assert snapshot["session_state"] == "local_only"


def test_sidecar_runtime_snapshot_marks_websocket_handoffs_ready_after_cutover(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: tmp_path / "realtime_sidecar.jsonl",
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None: {"listener_running": True, "listener_pid": 88},
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda: {
                "current_support": "ready",
                "lifecycle_manager": "supervisor",
                "ownership_boundary": "transport_only",
                "ws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "delegation_mode": "local_ws_proxy",
                    "listener_ready": True,
                    "handoff_ready": True,
                    "blockers": [],
                },
                "yws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "delegation_mode": "local_ws_proxy",
                    "listener_ready": True,
                    "handoff_ready": True,
                    "blockers": [],
                },
            },
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={},
    )

    assert snapshot["route_ready"] == "ready"
    assert snapshot["sync_ready"] == "ready"
    assert snapshot["route_tunnel_contract"]["ws"]["listener_ready"] is True
    assert snapshot["route_tunnel_contract"]["yws"]["listener_ready"] is True
    assert snapshot["progress"]["state"] == "ready"
    assert snapshot["progress"]["current_milestone"] is None
    assert snapshot["scope"]["current_boundaries"] == [
        "hub_root_transport",
        "browser_events_ws",
        "browser_yjs_ws",
    ]


def test_sidecar_runtime_snapshot_keeps_process_route_contract_in_sync_with_diag(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    diag_path = tmp_path / "realtime_sidecar.jsonl"
    ready_contract = {
        "current_support": "ready",
        "lifecycle_manager": "supervisor",
        "ownership_boundary": "transport_only",
        "ws": {
            "current_owner": "sidecar",
            "planned_owner": "sidecar",
            "delegation_mode": "local_ws_proxy",
            "listener_ready": True,
            "handoff_ready": True,
            "blockers": [],
        },
        "yws": {
            "current_owner": "sidecar",
            "planned_owner": "sidecar",
            "delegation_mode": "local_ws_proxy",
            "listener_ready": True,
            "handoff_ready": True,
            "blockers": [],
        },
    }
    stale_contract = {
        "current_support": "planned",
        "lifecycle_manager": "supervisor",
        "ownership_boundary": "transport_only",
        "ws": {
            "current_owner": "runtime",
            "planned_owner": "sidecar",
            "delegation_mode": "local_ws_proxy",
            "listener_ready": False,
            "handoff_ready": False,
            "blockers": ["sidecar local websocket proxy listener is not running yet"],
        },
        "yws": {
            "current_owner": "runtime",
            "planned_owner": "sidecar",
            "delegation_mode": "local_ws_proxy",
            "listener_ready": False,
            "handoff_ready": False,
            "blockers": ["sidecar local websocket proxy listener is not running yet"],
        },
    }
    diag_path.write_text(
        json.dumps(
            {
                "ts": 100.0,
                "remote_connected_ago_s": 0.5,
                "active_session": True,
                "route_tunnel_contract": ready_contract,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("adaos.services.reliability.time.time", lambda: 101.0)
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: diag_path,
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_listener_snapshot=lambda proc=None, **kwargs: {
                "listener_running": True,
                "listener_pid": 88,
                "route_tunnel_contract": stale_contract,
            },
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda **kwargs: stale_contract,
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={},
    )

    assert snapshot["route_tunnel_contract"]["ws"]["current_owner"] == "sidecar"
    assert snapshot["process"]["route_tunnel_contract"]["ws"]["current_owner"] == "sidecar"
    assert snapshot["process"]["route_tunnel_contract"]["yws"]["handoff_ready"] is True


def test_sidecar_runtime_snapshot_keeps_runtime_enablement_policy_authoritative(
    monkeypatch, tmp_path
) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    diag_path = tmp_path / "realtime_sidecar.jsonl"
    diag_path.write_text(
        json.dumps(
            {
                "ts": 100.0,
                "remote_connected_ago_s": 0.5,
                "active_session": True,
                "enablement_policy": {
                    "role": None,
                    "enabled": True,
                    "default_enabled": False,
                    "explicit": True,
                    "source": "env_override",
                    "env_var": "ADAOS_REALTIME_ENABLE",
                    "env_value": "1",
                    "reason": "ADAOS_REALTIME_ENABLE=1",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("adaos.services.reliability.time.time", lambda: 101.0)
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.realtime_sidecar",
        SimpleNamespace(
            realtime_sidecar_diag_path=lambda: diag_path,
            realtime_sidecar_enabled=lambda **kwargs: True,
            realtime_sidecar_enablement_policy=lambda **kwargs: {
                "role": "hub",
                "enabled": True,
                "default_enabled": True,
                "explicit": False,
                "source": "role_default",
                "env_var": None,
                "env_value": None,
                "reason": "hub runtimes use sidecar as the default realtime transport",
            },
            realtime_sidecar_listener_snapshot=lambda proc=None, **kwargs: {
                "listener_running": True,
                "listener_pid": 88,
            },
            realtime_sidecar_local_url=lambda: "nats://127.0.0.1:7422",
            realtime_sidecar_route_tunnel_contract=lambda **kwargs: {},
        ),
    )

    snapshot = sidecar_runtime_snapshot(
        role="hub",
        readiness_tree={},
        hub_root_protocol={},
        transport_strategy={},
        media_runtime={},
    )

    assert snapshot["enablement"]["role"] == "hub"
    assert snapshot["enablement"]["default_enabled"] is True
    assert snapshot["enablement"]["explicit"] is False
    assert snapshot["enablement"]["source"] == "role_default"
    assert snapshot["last_diag"]["enablement_policy"]["source"] == "env_override"


def test_yjs_sync_runtime_snapshot_exposes_transport_ownership(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        SimpleNamespace(
            ystore_runtime_snapshot=lambda **kwargs: {
                "webspace_total": 1,
                "active_webspace_total": 1,
                "webspaces": {
                    "default": {
                        "log_mode": "snapshot_plus_diff",
                        "update_log_entries": 3,
                        "max_update_log_entries": 128,
                        "replay_window_entries": 2,
                        "replay_window_bytes": 512,
                        "compact_total": 0,
                        "runtime_compaction_eligible": True,
                        "backup_fast_path_total": 1,
                        "backup_skipped_total": 0,
                    }
                },
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway_ws",
        SimpleNamespace(
            gateway_transport_snapshot=lambda **_kwargs: {
                "transports": {
                    "yws": {
                        "active_connections": 2,
                        "last_close_ago_s": 4.0,
                        "recent_open_10s": 1,
                        "recent_open_60s": 2,
                        "storm_detected": False,
                        "hot_clients": [],
                        "room_open_total": 5,
                        "room_cold_open_total": 2,
                        "room_reuse_total": 3,
                        "room_single_pass_bootstrap_total": 2,
                    }
                },
                "servers": {"yws": {"requested": True, "started_event": True, "task_running": True, "ready": True, "room_total": 1}},
                "commands": {
                    "reload_total": 3,
                    "reload_duplicate_total": 2,
                    "reload_recent_60s": 2,
                    "reset_total": 1,
                    "reset_duplicate_total": 0,
                    "reset_recent_60s": 1,
                    "last_reload": {
                        "client": "http:/api/node/yjs/webspaces/default/reload:127.0.0.1:53301",
                        "webspace_id": "default",
                        "fingerprint": "abc123def456",
                        "duplicate_recent": True,
                        "age_s": 1.25,
                    },
                    "last_reset": {
                        "client": "events_ws:127.0.0.1:54421",
                        "webspace_id": "default",
                        "fingerprint": "rst123def456",
                        "duplicate_recent": False,
                        "age_s": 0.75,
                    },
                    "recent": [
                        {
                            "kind": "desktop.webspace.reload",
                            "webspace_id": "default",
                            "client": "http:/api/node/yjs/webspaces/default/reload:127.0.0.1:53301",
                            "fingerprint": "abc123def456",
                            "duplicate_recent": True,
                            "age_s": 1.25,
                        }
                    ],
                },
                "ownership": {
                    "yws": {
                        "current_owner": "runtime",
                        "lifecycle_manager": "supervisor",
                        "planned_owner": "sidecar",
                        "migration_phase": "phase_2_route_tunnel_ownership",
                        "handoff_ready": False,
                        "handoff_blockers": ["Yjs websocket/session ownership still lives in the runtime gateway"],
                    }
                },
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.webrtc.peer",
        SimpleNamespace(
            webrtc_peer_snapshot=lambda: {
                "peer_total": 1,
                "connected_peers": 1,
                "open_events_channels": 1,
                "open_yjs_channels": 1,
            }
        ),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_selected_webspace_snapshot",
        lambda webspace_id: {"webspace_id": webspace_id or "default"},
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_recovery_policy",
        lambda selected_entry, selected_webspace: ({}, {}, {}),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_webspace_guidance",
        lambda selected_webspace, action_overrides: {},
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.load_mark",
        SimpleNamespace(
            yjs_load_mark_snapshot=lambda **kwargs: {
                "window_sec": 60,
                "bucket_sec": 1,
                "thresholds": {"high_bps": 32768, "critical_bps": 131072},
                "assessment": {"state": "high", "reason": "selected_or_cached_webspaces_above_high_threshold"},
                "selected_webspace_id": kwargs.get("webspace_id") or "default",
                "selected_webspace": {
                    "webspace_id": kwargs.get("webspace_id") or "default",
                    "assessment": {"state": "high", "reason": "recent_root_flow_above_high_threshold"},
                    "items": [
                        {"root": "data", "status": "high", "avg_bps": 1024.0, "peak_bps": 4096.0},
                    ],
                },
                "webspace_total": 1,
                "active_root_total": 1,
                "webspaces": {
                    "default": {
                        "webspace_id": "default",
                        "assessment": {"state": "high", "reason": "recent_root_flow_above_high_threshold"},
                        "items": [
                            {"root": "data", "status": "high", "avg_bps": 1024.0, "peak_bps": 4096.0},
                        ],
                    }
                },
            }
        ),
    )

    snapshot = yjs_sync_runtime_snapshot(role="hub", webspace_id="default")
    contract = snapshot["channel_contract"]
    transport = snapshot["transport"]
    ownership = snapshot["ownership_boundaries"]

    assert snapshot["available"] is True
    assert contract["channel_type"] == "sync_channel"
    assert contract["recovery_model"] == "snapshot_plus_diff"
    assert contract["replay_window"] == "bounded"
    assert contract["awareness_semantics"] == "ephemeral"
    assert contract["completed_for_scope"] is True
    assert transport["owner"] == "runtime"
    assert transport["planned_owner"] == "sidecar"
    assert transport["lifecycle_manager"] == "supervisor"
    assert transport["migration_phase"] == "phase_2_route_tunnel_ownership"
    assert transport["handoff_ready"] is False
    assert transport["room_total"] == 1
    assert transport["room_cold_open_total"] == 2
    assert transport["room_reuse_total"] == 3
    assert transport["room_single_pass_bootstrap_total"] == 2
    assert transport["webrtc_peer_total"] == 1
    assert transport["webrtc_open_yjs_channels"] == 1
    assert transport["reload_command_total"] == 3
    assert transport["reload_duplicate_total"] == 2
    assert transport["last_reload_client"] == "http:/api/node/yjs/webspaces/default/reload:127.0.0.1:53301"
    assert transport["last_reset_client"] == "events_ws:127.0.0.1:54421"
    assert snapshot["compaction_eligible_webspace_total"] == 1
    assert snapshot["replay_window_byte_total"] == 512
    assert snapshot["backup_fast_path_total"] == 1
    assert snapshot["load_mark"]["assessment"]["state"] == "high"
    assert snapshot["selected_webspace"]["load_mark"]["items"][0]["root"] == "data"
    assert snapshot["webspaces"]["default"]["load_mark"]["assessment"]["state"] == "high"
    assert ownership["state"] == "explicit"
    assert ownership["selector"]["owner"] == "shared"
    assert ownership["selector"]["status"] == "unset"
    assert ownership["effective_projection"]["owner"] == "runtime"
    assert ownership["effective_projection"]["ready"] is False
    assert ownership["effective_projection"]["branch_total"] == 6
    assert ownership["effective_projection"]["branches"][0]["status"] == "tracked"
    assert ownership["compatibility_caches"]["mode"] == "not_applicable"
    assert ownership["transport_session"]["owner"] == "runtime"
    assert ownership["transport_session"]["planned_owner"] == "sidecar"
    assert snapshot["selected_webspace"]["command_trace"]["last_reload"]["fingerprint"] == "abc123def456"
    assert snapshot["selected_webspace"]["command_trace"]["last_reset"]["fingerprint"] == "rst123def456"


def test_event_model_phase0_communication_checkpoint_tracks_remaining_runtime_gaps() -> None:
    checkpoint = _event_model_phase0_communication_checkpoint(
        sync_runtime={
            "channel_contract": {
                "completed_for_scope": True,
            },
            "transport": {
                "owner": "runtime",
                "planned_owner": "sidecar",
            },
        },
        sidecar_runtime={
            "enabled": True,
            "continuity_contract": {
                "required": False,
                "hub_runtime_update": "preserve_sidecar",
                "current_support": "planned",
                "pending_boundaries": ["browser_events_ws"],
            },
            "progress": {
                "state": "in_progress",
                "completed_milestones": 2,
                "milestone_total": 4,
                "current_milestone": "browser_events_ws_handoff",
            },
            "route_tunnel_contract": {
                "current_support": "planned",
                "ownership_boundary": "transport_only",
                "ws": {
                    "current_owner": "runtime",
                    "planned_owner": "sidecar",
                    "delegation_mode": "not_implemented",
                    "blockers": ["browser route websocket still terminates in the runtime FastAPI app"],
                },
                "yws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "delegation_mode": "sidecar_tunnel",
                    "handoff_ready": True,
                    "blockers": [],
                },
            },
        },
        hub_root_protocol={
            "hardening_coverage": {
                "state": "complete",
                "covered_flows": 6,
                "total_flows": 6,
            },
            "route_runtime": {
                "local_base_last_source": "supervisor_public_status",
                "local_base_last_value": "http://127.0.0.1:8777",
                "local_base_discovery_total": 2,
                "local_base_cache_hit_total": 1,
                "local_base_runtime_port_shortcut_total": 0,
                "local_base_error_total": 0,
                "last_open_base_total": 2,
            },
        },
        supervisor_runtime={
            "available": True,
            "source": "supervisor.public_update_status",
            "_served_by": "supervisor_fallback",
            "browser_safe_surface": {
                "state": "ready",
                "ready": True,
                "carried_by_reliability": True,
                "transition_state": "countdown",
                "transition_phase": "scheduled",
                "transition_mode_visible": True,
                "candidate_runtime_visible": True,
                "warm_switch_visible": True,
                "blockers": [],
            },
        },
    )

    assert checkpoint["state"] == "in_progress"
    assert checkpoint["ready"] is False
    assert checkpoint["completed_task_total"] == 1
    assert checkpoint["task_total"] == 2
    assert checkpoint["remaining_tasks"] == ["phase0.runtime_comm_ready"]
    node_browser = checkpoint["tasks"]["phase0.node_browser_ready"]
    runtime_comm = checkpoint["tasks"]["phase0.runtime_comm_ready"]
    assert node_browser["status"] == "done"
    assert node_browser["completed_criteria"] == [
        "browser_member_semantic_channels",
        "yjs_as_sync_channel",
        "browser_yjs_ws_handoff",
    ]
    assert node_browser["pending_reasons"] == []
    assert node_browser["evidence"]["browser_yjs_ws_handoff"]["state"] == "ready"
    assert runtime_comm["status"] == "in_progress"
    assert runtime_comm["completed_criteria"] == [
        "hub_root_class_a_hardening",
        "browser_yjs_ws_handoff",
        "sidecar_continuity",
        "browser_safe_supervisor_continuity",
    ]
    assert runtime_comm["pending_reasons"] == [
        "browser route websocket still terminates in the runtime FastAPI app",
    ]
    assert runtime_comm["evidence"]["hub_root_class_a"]["state"] == "complete"
    assert runtime_comm["evidence"]["sidecar_continuity"]["required"] is False
    assert runtime_comm["evidence"]["sidecar_continuity"]["hub_runtime_update"] == "preserve_sidecar"
    assert runtime_comm["evidence"]["browser_safe_supervisor_continuity"]["state"] == "ready"
    assert runtime_comm["evidence"]["browser_safe_supervisor_continuity"]["carried_by_reliability"] is True
    assert (
        runtime_comm["evidence"]["browser_safe_supervisor_continuity"]["routed_browser_proxy"]["state"]
        == "ready"
    )
    assert (
        runtime_comm["evidence"]["browser_safe_supervisor_continuity"]["routed_browser_proxy"]["source"]
        == "supervisor_public_status"
    )
    assert (
        runtime_comm["evidence"]["browser_safe_supervisor_continuity"]["routed_browser_proxy"]["selected_ws_base"]
        == "ws://127.0.0.1:8777"
    )


def test_supervisor_transition_runtime_snapshot_surfaces_browser_safe_transition_contract(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_SUPERVISOR_PORT", "8776")

    class _FakeResponse:
        status_code = 200

        def json(self):
            return {
                "status": {
                    "action": "update",
                    "state": "countdown",
                    "phase": "scheduled",
                },
                "attempt": {
                    "action": "update",
                    "state": "planned",
                },
                "runtime": {
                    "transition_role": "member",
                    "transition_mode": "warm_switch",
                    "candidate_slot": "B",
                    "candidate_runtime_url": "http://127.0.0.1:8778",
                    "candidate_runtime_port": 8778,
                    "candidate_runtime_instance_id": "rt-b-1",
                    "candidate_runtime_state": "ready",
                    "candidate_runtime_api_ready": True,
                    "candidate_transition_role": "candidate",
                    "warm_switch_supported": True,
                    "warm_switch_allowed": True,
                    "warm_switch_reason": "warm switch admitted",
                    "runtime_self_heal": {
                        "last_decision": {
                            "reason": "supervisor.runtime.api_unready",
                            "recorded_at": 123.0,
                            "pre_restart_evidence": {
                                "pid": 32123,
                                "evidence_path": "/root/.adaos/state/supervisor/evidence/self-heal.json",
                                "process": {"state": "D (disk sleep)", "wchan": "jbd2_log_wait_commit"},
                            },
                        },
                        "last_evidence": {
                            "pid": 32123,
                            "evidence_path": "/root/.adaos/state/supervisor/evidence/self-heal.json",
                            "process": {"state": "D (disk sleep)", "wchan": "jbd2_log_wait_commit"},
                        },
                    },
                    "member_hub_watchdog": {
                        "last_state": "ready",
                        "last_reason": "member-hub link is connected",
                        "reconnect_total": 2,
                        "cooldown_sec": 20,
                        "verify_timeout_sec": 10,
                    },
                    "required_upstream_link": {
                        "kind": "member_hub",
                        "role": "member",
                        "owner": "supervisor",
                        "state": "ready",
                        "reason": "member-hub link is connected",
                        "ready": True,
                        "visible": True,
                        "desired_state": "connected",
                        "current_owner": "runtime",
                        "planned_owner": "runtime",
                        "future_owner": "sidecar",
                        "continuity_mode": "runtime_bound",
                        "sidecar_enabled": False,
                        "reconnect_total": 2,
                        "cooldown_sec": 20,
                        "verify_timeout_sec": 10,
                        "served_by": "supervisor",
                        "watchdog": {
                            "last_state": "ready",
                        },
                        "blockers": [],
                    },
                },
                "_served_by": "supervisor_fallback",
            }

    class _FakeSession:
        trust_env = True

        def get(self, url, headers=None, timeout=None):
            assert url == "http://127.0.0.1:8776/api/supervisor/public/update-status"
            assert headers == {"Accept": "application/json"}
            assert timeout == 0.35
            return _FakeResponse()

        def close(self):
            return None

    monkeypatch.setitem(
        sys.modules,
        "requests",
        SimpleNamespace(Session=lambda: _FakeSession()),
    )

    snapshot = supervisor_transition_runtime_snapshot(timeout_sec=0.35)

    assert snapshot["available"] is True
    assert snapshot["source"] == "supervisor.public_update_status"
    assert snapshot["supervisor_url"] == "http://127.0.0.1:8776"
    assert snapshot["_served_by"] == "supervisor_fallback"
    assert snapshot["browser_safe_surface"]["state"] == "ready"
    assert snapshot["browser_safe_surface"]["ready"] is True
    assert snapshot["browser_safe_surface"]["carried_by_reliability"] is True
    assert snapshot["browser_safe_surface"]["transition_state"] == "countdown"
    assert snapshot["browser_safe_surface"]["transition_mode_visible"] is True
    assert snapshot["browser_safe_surface"]["candidate_runtime_visible"] is True
    assert snapshot["browser_safe_surface"]["warm_switch_visible"] is True
    assert snapshot["required_upstream_link"]["kind"] == "member_hub"
    assert snapshot["required_upstream_link"]["state"] == "ready"
    assert snapshot["required_upstream_link"]["ready"] is True
    assert snapshot["required_upstream_link"]["desired_state"] == "connected"
    assert snapshot["required_upstream_link"]["current_owner"] == "runtime"
    assert snapshot["required_upstream_link"]["future_owner"] == "sidecar"
    assert snapshot["required_upstream_link"]["reconnect_total"] == 2
    assert snapshot["runtime"]["runtime_self_heal"]["last_decision"]["reason"] == "supervisor.runtime.api_unready"
    assert snapshot["runtime"]["runtime_self_heal"]["last_evidence"]["process"]["wchan"] == "jbd2_log_wait_commit"


def test_required_upstream_link_is_enriched_with_sidecar_handoff_contract() -> None:
    enriched = _enrich_required_upstream_link_with_sidecar(
        required_upstream_link={
            "kind": "member_hub",
            "role": "member",
            "owner": "supervisor",
            "state": "ready",
            "ready": True,
            "desired_state": "connected",
            "current_owner": "runtime",
            "planned_owner": "runtime",
            "future_owner": "sidecar",
            "continuity_mode": "runtime_bound",
            "blockers": [],
        },
        sidecar_runtime={
            "enabled": True,
            "lifecycle_manager": "supervisor",
            "continuity_contract": {
                "current_support": "planned",
            },
            "route_tunnel_contract": {
                "ws": {
                    "current_owner": "runtime",
                    "planned_owner": "sidecar",
                    "handoff_ready": False,
                    "blockers": ["browser route websocket still terminates in the runtime FastAPI app"],
                },
                "yws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "handoff_ready": True,
                    "blockers": [],
                },
            },
        },
    )

    assert enriched["planned_owner"] == "sidecar"
    assert enriched["continuity_mode"] == "handoff_planned"
    assert enriched["current_support"] == "planned"
    assert enriched["handoff_state"] == "planned"
    assert enriched["handoff_ready"] is False
    assert enriched["recovery_policy"]["on_runtime_restart"] == "runtime_reconnect"
    assert any("browser_events_ws" in item for item in enriched["blockers"])


def test_event_model_phase0_communication_checkpoint_keeps_supervisor_and_optional_continuity_out_of_pending_reasons() -> None:
    checkpoint = _event_model_phase0_communication_checkpoint(
        sync_runtime={
            "channel_contract": {
                "completed_for_scope": True,
            },
        },
        sidecar_runtime={
            "enabled": True,
            "continuity_contract": {
                "required": False,
                "hub_runtime_update": "preserve_sidecar",
                "current_support": "planned",
            },
            "route_tunnel_contract": {
                "current_support": "planned",
                "ownership_boundary": "transport_only",
                "ws": {
                    "current_owner": "runtime",
                    "planned_owner": "sidecar",
                    "delegation_mode": "not_implemented",
                    "blockers": ["browser route websocket still terminates in the runtime FastAPI app"],
                },
                "yws": {
                    "current_owner": "sidecar",
                    "planned_owner": "sidecar",
                    "delegation_mode": "sidecar_tunnel",
                    "handoff_ready": True,
                    "blockers": [],
                },
            },
        },
        hub_root_protocol={
            "hardening_coverage": {
                "state": "complete",
                "covered_flows": 6,
                "total_flows": 6,
            },
            "route_runtime": {
                "local_base_last_source": "runtime_port_env",
                "local_base_last_value": "http://127.0.0.1:8777",
                "local_base_runtime_port_shortcut_total": 1,
            },
        },
        supervisor_runtime={
            "available": True,
            "source": "supervisor.public_update_status",
            "_served_by": "supervisor_fallback",
            "browser_safe_surface": {
                "state": "ready",
                "ready": True,
                "carried_by_reliability": True,
                "transition_state": "countdown",
                "transition_phase": "scheduled",
                "transition_mode_visible": True,
                "candidate_runtime_visible": True,
                "warm_switch_visible": True,
                "blockers": [],
            },
        },
    )

    runtime_comm = checkpoint["tasks"]["phase0.runtime_comm_ready"]

    assert runtime_comm["pending_reasons"] == [
        "browser route websocket still terminates in the runtime FastAPI app",
    ]
    assert "sidecar_continuity" not in runtime_comm["pending_criteria"]
    assert "browser_safe_supervisor_continuity" not in runtime_comm["pending_criteria"]
    assert (
        runtime_comm["evidence"]["browser_safe_supervisor_continuity"]["routed_browser_proxy"]["selection_mode"]
        == "runtime_port_env"
    )


def test_yjs_sync_runtime_snapshot_marks_reconnect_storm_as_pressure(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        SimpleNamespace(
            ystore_runtime_snapshot=lambda **kwargs: {
                "webspace_total": 1,
                "active_webspace_total": 1,
                "webspaces": {
                    "default": {
                        "log_mode": "snapshot_plus_diff",
                        "update_log_entries": 1,
                        "max_update_log_entries": 128,
                        "replay_window_entries": 0,
                        "replay_window_bytes": 0,
                        "compact_total": 1,
                        "runtime_compaction_eligible": False,
                        "backup_fast_path_total": 0,
                        "backup_skipped_total": 0,
                    }
                },
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway_ws",
        SimpleNamespace(
            gateway_transport_snapshot=lambda **_kwargs: {
                "transports": {
                    "yws": {
                        "active_connections": 1,
                        "recent_open_10s": 9,
                        "recent_open_60s": 12,
                        "storm_detected": True,
                        "hot_clients": [{"dev_id": "dev-1", "open_15s": 9}],
                    }
                },
                "servers": {"yws": {"requested": True, "started_event": True, "task_running": True, "ready": True, "room_total": 1}},
                "ownership": {"yws": {}},
            }
        ),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_selected_webspace_snapshot",
        lambda webspace_id: {"webspace_id": webspace_id or "default"},
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_recovery_policy",
        lambda selected_entry, selected_webspace: ({}, {}, {}),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_webspace_guidance",
        lambda selected_webspace, action_overrides: {},
    )

    snapshot = yjs_sync_runtime_snapshot(role="hub", webspace_id="default")

    assert snapshot["assessment"]["state"] == "pressure"
    assert "browser_yjs_reconnect_storm" in str(snapshot["assessment"]["reason"] or "")
    assert snapshot["transport"]["storm_detected"] is True
    assert snapshot["transport"]["hot_client_total"] == 1


def test_yjs_sync_runtime_snapshot_marks_recent_browser_disconnect_without_active_session_as_degraded(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        SimpleNamespace(
            ystore_runtime_snapshot=lambda **kwargs: {
                "webspace_total": 1,
                "active_webspace_total": 1,
                "webspaces": {
                    "default": {
                        "log_mode": "snapshot_plus_diff",
                        "update_log_entries": 1,
                        "max_update_log_entries": 128,
                        "replay_window_entries": 0,
                        "replay_window_bytes": 0,
                        "compact_total": 1,
                        "runtime_compaction_eligible": False,
                        "backup_fast_path_total": 0,
                        "backup_skipped_total": 0,
                    }
                },
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway_ws",
        SimpleNamespace(
            gateway_transport_snapshot=lambda **_kwargs: {
                "transports": {
                    "yws": {
                        "active_connections": 0,
                        "recent_open_10s": 1,
                        "recent_open_60s": 1,
                        "last_close_ago_s": 12.0,
                        "storm_detected": False,
                        "guard": {"last_short_session_recent": 1},
                    }
                },
                "servers": {"yws": {"requested": True, "started_event": True, "task_running": True, "ready": True, "room_total": 1}},
                "ownership": {"yws": {}},
            }
        ),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_selected_webspace_snapshot",
        lambda webspace_id: {"webspace_id": webspace_id or "default"},
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_recovery_policy",
        lambda selected_entry, selected_webspace: ({}, {}, {}),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_webspace_guidance",
        lambda selected_webspace, action_overrides: {},
    )

    snapshot = yjs_sync_runtime_snapshot(role="hub", webspace_id="default")

    assert snapshot["assessment"]["state"] == "degraded"
    assert "browser_yjs_no_active_session_after_recent_activity" in str(snapshot["assessment"]["reason"] or "")
    assert snapshot["transport"]["active_yws_connections"] == 0


def test_yjs_sync_runtime_snapshot_marks_browser_ws_without_yws_as_degraded(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        SimpleNamespace(
            ystore_runtime_snapshot=lambda **kwargs: {
                "webspace_total": 1,
                "active_webspace_total": 1,
                "webspaces": {
                    "default": {
                        "log_mode": "snapshot_plus_diff",
                        "update_log_entries": 1,
                        "max_update_log_entries": 128,
                        "replay_window_entries": 0,
                        "replay_window_bytes": 0,
                        "compact_total": 1,
                        "runtime_compaction_eligible": False,
                        "backup_fast_path_total": 0,
                        "backup_skipped_total": 0,
                    }
                },
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway_ws",
        SimpleNamespace(
            gateway_transport_snapshot=lambda **_kwargs: {
                "transports": {
                    "ws": {
                        "active_connections": 1,
                        "send_queue": {"connection_total": 1},
                    },
                    "yws": {
                        "active_connections": 0,
                        "recent_open_10s": 0,
                        "recent_open_60s": 0,
                        "storm_detected": False,
                    },
                },
                "servers": {"yws": {"requested": True, "started_event": True, "task_running": True, "ready": True, "room_total": 0}},
                "ownership": {"yws": {}},
            }
        ),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_selected_webspace_snapshot",
        lambda webspace_id: {"webspace_id": webspace_id or "default"},
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_recovery_policy",
        lambda selected_entry, selected_webspace: ({}, {}, {}),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_webspace_guidance",
        lambda selected_webspace, action_overrides: {},
    )

    snapshot = yjs_sync_runtime_snapshot(role="hub", webspace_id="default")

    assert snapshot["assessment"]["state"] == "degraded"
    assert "browser_yjs_no_active_session_with_browser_ws" in str(snapshot["assessment"]["reason"] or "")
    assert snapshot["transport"]["active_ws_connections"] == 1
    assert snapshot["transport"]["active_browser_event_connections"] == 1
    assert snapshot["transport"]["active_yws_connections"] == 0


def test_yjs_sync_runtime_snapshot_accepts_webrtc_yjs_without_active_yws(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        SimpleNamespace(
            ystore_runtime_snapshot=lambda **kwargs: {
                "webspace_total": 1,
                "active_webspace_total": 1,
                "webspaces": {
                    "default": {
                        "log_mode": "snapshot_plus_diff",
                        "update_log_entries": 1,
                        "max_update_log_entries": 128,
                        "replay_window_entries": 0,
                        "replay_window_bytes": 0,
                        "compact_total": 1,
                        "runtime_compaction_eligible": False,
                        "backup_fast_path_total": 0,
                        "backup_skipped_total": 0,
                    }
                },
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.gateway_ws",
        SimpleNamespace(
            gateway_transport_snapshot=lambda **_kwargs: {
                "transports": {
                    "ws": {
                        "active_connections": 1,
                        "send_queue": {"connection_total": 1},
                    },
                    "yws": {
                        "active_connections": 0,
                        "recent_open_10s": 1,
                        "recent_open_60s": 1,
                        "last_close_ago_s": 12.0,
                        "storm_detected": False,
                        "guard": {"last_short_session_recent": 1},
                    },
                },
                "servers": {"yws": {"requested": True, "started_event": True, "task_running": True, "ready": True, "room_total": 1}},
                "ownership": {"yws": {}},
            }
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.webrtc.peer",
        SimpleNamespace(
            webrtc_peer_snapshot=lambda: {
                "peer_total": 1,
                "connected_peers": 1,
                "open_events_channels": 1,
                "open_yjs_channels": 1,
            }
        ),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_selected_webspace_snapshot",
        lambda webspace_id: {"webspace_id": webspace_id or "default"},
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_recovery_policy",
        lambda selected_entry, selected_webspace: ({}, {}, {}),
    )
    monkeypatch.setattr(
        "adaos.services.reliability._build_yjs_webspace_guidance",
        lambda selected_webspace, action_overrides: {},
    )

    snapshot = yjs_sync_runtime_snapshot(role="hub", webspace_id="default")

    assert snapshot["assessment"]["state"] == "nominal"
    reason = str(snapshot["assessment"]["reason"] or "")
    assert "browser_yjs_no_active_session_after_recent_activity" not in reason
    assert "browser_yjs_no_active_session_with_browser_ws" not in reason
    assert snapshot["transport"]["active_yws_connections"] == 0
    assert snapshot["transport"]["webrtc_open_yjs_channels"] == 1


def test_media_plane_runtime_snapshot_reads_inventory_only_when_supplied(monkeypatch) -> None:
    from adaos.services import media_library

    def unexpected_scan():
        pytest.fail("Runtime diagnostics must not list media files")

    monkeypatch.setattr(media_library, "list_media_files", unexpected_scan)
    scope = dict(role="hub", route_mode="hub", connected_to_hub=None)

    health = media_plane_runtime_snapshot(**scope)
    explicit = media_plane_runtime_snapshot(inventory_items=[{"size_bytes": 12}], **scope)

    assert health["available"] is True
    assert health["counts"]["file_total"] is None
    assert health["counts"]["total_bytes"] is None
    assert explicit["counts"]["file_total"] == 1
    assert explicit["counts"]["total_bytes"] == 12


def test_media_plane_runtime_snapshot_exposes_live_update_guard(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.media_library",
        SimpleNamespace(
            media_runtime_snapshot=lambda: {
                "available": True,
                "paths": {
                    "direct_local_http": {"ready": True},
                    "root_routed_http": {"ready": True},
                    "webrtc_tracks": {"ready": True},
                },
                "member_browser_direct": {
                    "ready": True,
                    "admitted": True,
                    "browser_session_total": 1,
                    "connected_browser_session_total": 1,
                },
                "counts": {
                    "live_connected_peers": 0,
                    "incoming_audio_tracks": 0,
                    "incoming_video_tracks": 0,
                    "loopback_audio_tracks": 0,
                    "loopback_video_tracks": 0,
                },
                "route_intent": {"active_route": "member_browser_direct", "preferred_route": "member_browser_direct"},
                "attempt": {"active_route": "member_browser_direct", "preferred_route": "member_browser_direct"},
            }
        ),
    )

    snapshot = media_plane_runtime_snapshot(role="hub", route_mode="hub", connected_to_hub=None)
    guard = snapshot["update_guard"]

    assert guard["live_session_present"] is True
    assert guard["observed_live_topology"] == "member_browser_direct"
    assert guard["member_runtime_update"] == "defer"
    assert guard["hub_runtime_update"] == "preserve_sidecar"
    assert guard["hub_sidecar_continuity_required"] is True
    assert guard["current_support"] == "planned"


def test_media_plane_runtime_snapshot_defers_update_during_source_delivery(monkeypatch) -> None:
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.media_library",
        SimpleNamespace(
            media_runtime_snapshot=lambda: {
                "available": True,
                "paths": {
                    "direct_local_http": {"ready": True},
                    "root_routed_http": {"ready": True},
                    "webrtc_tracks": {"ready": False},
                },
                "delivery_activity": {
                    "schema": "adaos.media.delivery_activity.v1",
                    "active": True,
                    "active_streams": 1,
                    "tracked_streams": 1,
                    "kind_counts": {"audio": 0, "video": 1, "other": 0},
                    "saturated": False,
                },
                "counts": {},
            }
        ),
    )

    snapshot = media_plane_runtime_snapshot(role="hub", route_mode="hub", connected_to_hub=None)
    guard = snapshot["update_guard"]

    assert guard["live_session_present"] is True
    assert guard["observed_live_topology"] == "source_media_delivery"
    assert guard["member_runtime_update"] == "defer"
    assert guard["hub_runtime_update"] == "defer"
    assert guard["hub_sidecar_continuity_required"] is False
    assert guard["current_support"] == "ready"


def test_media_plane_runtime_snapshot_does_not_block_update_for_trackless_hub_peer(monkeypatch) -> None:
    def _snapshot_with_counts(counts: dict[str, int]) -> dict[str, object]:
        return {
            "available": True,
            "paths": {
                "direct_local_http": {"ready": True},
                "root_routed_http": {"ready": True},
                "webrtc_tracks": {"ready": True},
            },
            "member_browser_direct": {
                "ready": False,
                "admitted": False,
                "browser_session_total": 0,
                "connected_browser_session_total": 0,
            },
            "counts": counts,
            "route_intent": {"active_route": "hub_webrtc_loopback", "preferred_route": "hub_webrtc_loopback"},
            "attempt": {"active_route": "hub_webrtc_loopback", "preferred_route": "hub_webrtc_loopback"},
        }

    monkeypatch.setitem(
        sys.modules,
        "adaos.services.media_library",
        SimpleNamespace(
            media_runtime_snapshot=lambda: _snapshot_with_counts(
                {
                    "live_connected_peers": 1,
                    "incoming_audio_tracks": 0,
                    "incoming_video_tracks": 0,
                    "loopback_audio_tracks": 0,
                    "loopback_video_tracks": 0,
                }
            ),
        ),
    )

    snapshot = media_plane_runtime_snapshot(role="hub", route_mode="hub", connected_to_hub=None)
    guard = snapshot["update_guard"]

    assert guard["live_session_present"] is False
    assert guard["observed_live_topology"] is None
    assert guard["hub_runtime_update"] == "allow"
    assert guard["criticality"] == "idle"

    monkeypatch.setitem(
        sys.modules,
        "adaos.services.media_library",
        SimpleNamespace(
            media_runtime_snapshot=lambda: _snapshot_with_counts(
                {
                    "live_connected_peers": 1,
                    "incoming_audio_tracks": 0,
                    "incoming_video_tracks": 1,
                    "loopback_audio_tracks": 0,
                    "loopback_video_tracks": 0,
                }
            ),
        ),
    )

    snapshot = media_plane_runtime_snapshot(role="hub", route_mode="hub", connected_to_hub=None)
    guard = snapshot["update_guard"]

    assert guard["live_session_present"] is True
    assert guard["observed_live_topology"] == "hub_webrtc_loopback"
    assert guard["hub_runtime_update"] == "preserve_sidecar"
    assert guard["criticality"] == "hub_live_media"


def test_media_update_guard_runtime_snapshot_uses_live_webrtc_authority(monkeypatch) -> None:
    from adaos.services.reliability import media_update_guard_runtime_snapshot

    monkeypatch.setitem(
        sys.modules,
        "adaos.services.webrtc.peer",
        SimpleNamespace(
            webrtc_peer_snapshot=lambda: {
                "connected_peers": 1,
                "incoming_audio_tracks": 0,
                "incoming_video_tracks": 1,
                "loopback_audio_tracks": 0,
                "loopback_video_tracks": 1,
            }
        ),
    )

    snapshot = media_update_guard_runtime_snapshot(role="hub")

    assert snapshot["source"] == "live_session_authority"
    assert snapshot["inventory_scanned"] is False
    assert snapshot["update_guard"]["observed_live_topology"] == "hub_webrtc_loopback"
    assert snapshot["update_guard"]["hub_runtime_update"] == "preserve_sidecar"


def test_live_hub_member_connection_snapshot_uses_link_manager_only(monkeypatch) -> None:
    from adaos.services import reliability

    monkeypatch.setitem(
        sys.modules,
        "adaos.services.subnet.link_manager",
        SimpleNamespace(
            hub_link_manager_snapshot=lambda: {
                "members": [
                    {
                        "node_id": "member-1",
                        "connected": True,
                        "last_snapshot_ago_s": 2.0,
                        "node_snapshot": {"update_status": {"state": "succeeded"}},
                    }
                ],
                "updated_at": 123.0,
            }
        ),
    )

    snapshot = reliability._live_hub_member_connection_state_snapshot(
        role="hub",
        route_mode="hub",
        connected_to_hub=None,
    )

    assert snapshot["assessment"] == {
        "state": "nominal",
        "reason": "member_links_and_snapshots_connected",
    }
    assert snapshot["connected_total"] == 1
    assert snapshot["source"] == "hub_link_manager_live"
    assert snapshot["durable_inventory_scanned"] is False


def test_member_reliability_snapshot_uses_connected_to_hub_for_route_and_sync() -> None:
    _reset_state()

    disconnected = reliability_snapshot(
        node_id="node-2",
        subnet_id="sn_1",
        role="member",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="none",
        connected_to_hub=False,
    )
    assert disconnected["runtime"]["readiness_tree"]["root_control"]["status"] == "not_applicable"
    assert disconnected["runtime"]["readiness_tree"]["route"]["status"] == "down"
    assert disconnected["runtime"]["readiness_tree"]["sync"]["status"] == "down"

    connected = reliability_snapshot(
        node_id="node-2",
        subnet_id="sn_1",
        role="member",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="ws",
        connected_to_hub=True,
    )
    assert connected["runtime"]["readiness_tree"]["route"]["status"] == "ready"
    assert connected["runtime"]["readiness_tree"]["sync"]["status"] == "ready"
    assert connected["runtime"]["degraded_matrix"]["root_routed_browser_proxy"]["allowed"] is True
    assert connected["node"]["connected_to_subnet"] is True
    assert connected["node"]["connected_to_hub"] is True
    assert connected["runtime"]["media_runtime"]["transport"]["connected_to_subnet"] is True
    assert connected["runtime"]["media_runtime"]["transport"]["connected_to_hub"] is True


def test_member_transport_evidence_exposes_connected_to_subnet_alias() -> None:
    evidence = _hub_member_transport_evidence_snapshot(
        role="member",
        route_mode="p2p",
        connected_to_hub=False,
        hub_root_protocol={},
    )

    member_link = evidence["member_link_ws"]
    assert member_link["connected_to_subnet"] is False
    assert member_link["connected_to_hub"] is False


def test_node_reliability_endpoint_exposes_model_and_runtime_state(monkeypatch) -> None:
    _reset_state()
    mark_root_control_up(details={"server": "wss://api.inimatic.com/nats"})
    mark_route_ready(details={"subject": "route.to_hub.*"})

    fake_bootstrap = types.ModuleType("adaos.services.bootstrap")
    fake_bootstrap.is_ready = lambda: True
    fake_bootstrap.load_config = lambda: SimpleNamespace(node_id="node-1", subnet_id="sn_1", role="hub")
    fake_bootstrap.request_hub_root_reconnect = lambda *args, **kwargs: {"ok": True}
    fake_bootstrap.request_member_hub_refresh = lambda *args, **kwargs: {"ok": True, "accepted": True}
    fake_bootstrap.request_member_hub_reconnect = lambda *args, **kwargs: {"ok": True, "accepted": True}
    fake_bootstrap.request_hub_root_route_reset = lambda *args, **kwargs: {"ok": True}

    async def _fake_switch_role(*args, **kwargs):
        return fake_bootstrap.load_config()

    fake_bootstrap.switch_role = _fake_switch_role
    monkeypatch.setitem(sys.modules, "adaos.services.bootstrap", fake_bootstrap)

    fake_link_client_mod = types.ModuleType("adaos.services.subnet.link_client")
    fake_link_client_mod.get_member_link_client = lambda: SimpleNamespace(is_connected=lambda: False)
    monkeypatch.setitem(sys.modules, "adaos.services.subnet.link_client", fake_link_client_mod)

    sys.modules.pop("adaos.apps.api.node_api", None)
    node_api = importlib.import_module("adaos.apps.api.node_api")
    require_token = importlib.import_module("adaos.apps.api.auth").require_token

    app = FastAPI()
    app.include_router(node_api.router, prefix="/api/node")
    app.dependency_overrides[require_token] = lambda: None
    monkeypatch.setattr(
        node_api,
        "current_reliability_payload",
        lambda: reliability_snapshot(
            node_id="node-1",
            subnet_id="sn_1",
            role="hub",
            local_ready=True,
            node_state="ready",
            draining=False,
            route_mode="hub",
            connected_to_hub=None,
        ),
    )

    client = TestClient(app)
    response = client.get("/api/node/reliability")
    assert response.status_code == 200

    payload = response.json()
    assert payload["model"]["authority_boundaries"]["sidecar"]["must_not_own"]
    assert payload["runtime"]["readiness_tree"]["root_control"]["status"] == "ready"
    assert payload["runtime"]["degraded_matrix"]["root_routed_browser_proxy"]["allowed"] is True
    assert payload["runtime"]["connectivity"]["required_upstream_link"]["kind"] == "hub_root"
    assert payload["runtime"]["state_sync"]["replay"]["mode"] == "snapshot_plus_diff"
    assert payload["runtime"]["yjs_pressure"]["target"] == "primary_shared_doc"
    assert payload["runtime"]["yjs_projection_guard"]["schema"] == "adaos.yjs_projection_guard.v1"
    assert payload["runtime"]["webio_stream_guard"]["schema"] == "adaos.webio_stream_guard.v1"
    assert payload["runtime"]["skill_runtime_migration"]["diagnostics"]["schema"] == "adaos.skill_runtime_migration.diagnostics.v1"
    assert "top_webio_stream_controls" in payload["runtime"]["eventbus_backlog"]


def test_node_reliability_update_gate_is_compact(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.auth import require_token

    monkeypatch.setattr(
        node_api,
        "skill_runtime_migration_update_gate_snapshot",
        lambda: {
            "operation_id": "migration-1",
            "state": "running",
            "phase": "tests",
            "pending": True,
        },
    )
    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(node_api.router, prefix="/api/node")

    response = TestClient(app).get("/api/node/reliability/update-gate")

    assert response.status_code == 200
    payload = response.json()
    assert payload["schema"] == "adaos.reliability_update_gate.v1"
    assert payload["runtime"]["skill_runtime_migration"]["operation_id"] == "migration-1"
    assert len(response.content) < 1024


def test_node_reliability_supervisor_channel_is_bounded(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.auth import require_token

    monkeypatch.setattr(
        node_api,
        "supervisor_channel_runtime_snapshot",
        lambda **kwargs: {
            "node": {"role": kwargs["role"]},
            "readiness_tree": {"root_control": {"status": "ready"}},
        },
    )
    monkeypatch.setattr(
        node_api,
        "_runtime_node_config",
        lambda: SimpleNamespace(role="hub", node_id="node-1", node_names=[]),
    )
    monkeypatch.setattr(node_api, "route_info", lambda role: (role, True))
    monkeypatch.setattr(node_api, "runtime_lifecycle_snapshot", lambda: {"node_state": "ready"})
    monkeypatch.setattr(node_api, "is_ready", lambda: True)
    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(node_api.router, prefix="/api/node")

    response = TestClient(app).get("/api/node/reliability/supervisor-channel")

    assert response.status_code == 200
    assert response.json()["schema"] == "adaos.reliability_supervisor_channel.v1"
    assert response.json()["runtime"]["node"]["role"] == "hub"
    assert len(response.content) < 1024


def test_supervisor_channel_uses_bootstrap_config_without_reload(monkeypatch) -> None:
    from adaos.apps.api import node_api

    conf = SimpleNamespace(role="hub", node_id="node-1", node_names=[])
    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(config=conf))
    monkeypatch.setattr(
        node_api,
        "load_config",
        lambda: (_ for _ in ()).throw(AssertionError("runtime config must stay in memory")),
    )

    assert node_api._runtime_node_config() is conf


def test_node_reliability_supervisor_channel_collects_off_event_loop(monkeypatch) -> None:
    import threading
    from types import SimpleNamespace

    from adaos.apps.api import node_api

    collector_threads: list[int] = []

    def _record(value):
        collector_threads.append(threading.get_ident())
        return value

    monkeypatch.setattr(
        node_api,
        "_runtime_node_config",
        lambda: _record(SimpleNamespace(node_id="node-1", role="hub", node_names=[])),
    )
    monkeypatch.setattr(node_api, "route_info", lambda _role: _record(("online", True)))
    monkeypatch.setattr(
        node_api,
        "runtime_lifecycle_snapshot",
        lambda: _record({"node_state": "ready", "draining": False}),
    )
    monkeypatch.setattr(node_api, "is_ready", lambda: _record(True))
    monkeypatch.setattr(
        node_api,
        "supervisor_channel_runtime_snapshot",
        lambda **_kwargs: _record({"node": {"role": "hub"}}),
    )

    async def _call() -> tuple[int, dict]:
        loop_thread = threading.get_ident()
        return loop_thread, await node_api.node_reliability_supervisor_channel()

    loop_thread, payload = asyncio.run(_call())

    assert payload["runtime"]["node"]["role"] == "hub"
    assert collector_threads
    assert set(collector_threads).isdisjoint({loop_thread})


def test_supervisor_channel_runtime_snapshot_drops_unbounded_member_history(monkeypatch) -> None:
    from adaos.services import reliability

    monkeypatch.setattr(
        reliability,
        "channel_diagnostics_snapshot",
        lambda: {
            "root_control": {
                "status": "ready",
                "updated_at": 123.0,
                "recent_history": ["x" * 4096] * 100,
            }
        },
    )
    monkeypatch.setattr(reliability, "hub_root_transport_strategy_snapshot", lambda: {})
    monkeypatch.setattr(reliability, "hub_root_protocol_snapshot", lambda: {})
    monkeypatch.setattr(reliability, "hub_member_semantic_channels_snapshot", lambda **_kwargs: {})
    monkeypatch.setattr(
        reliability,
        "_live_hub_member_connection_state_snapshot",
        lambda **_kwargs: {
            "state": "ready",
            "connected_total": 1,
            "assessment": {"state": "healthy", "reason": "connected", "history": ["x" * 4096] * 100},
            "hub": {
                "connected": True,
                "transition_state": "stable",
                "history": ["x" * 4096] * 100,
            },
            "members": [{"payload": "x" * 4096}] * 100,
        },
    )
    monkeypatch.setattr(
        reliability,
        "build_readiness_tree",
        lambda **_kwargs: {
            "root_control": {"status": "ready", "history": ["x" * 4096] * 100},
            "route": {"status": "ready"},
            "hub_member": {"status": "ready"},
        },
    )
    monkeypatch.setattr(
        reliability,
        "channel_overview_snapshot",
        lambda **_kwargs: {
            "hub_root": {"effective_status": "ready", "effective_state": "stable", "history": ["x" * 4096] * 100},
            "hub_root_browser": {"effective_status": "ready", "effective_state": "stable"},
        },
    )
    monkeypatch.setattr(reliability, "media_update_guard_runtime_snapshot", lambda **_kwargs: {"update_guard": {}})
    monkeypatch.setattr(
        reliability,
        "sidecar_runtime_snapshot",
        lambda **_kwargs: {"continuity_contract": {}},
    )

    snapshot = reliability.supervisor_channel_runtime_snapshot(
        node_id="node-1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    encoded = json.dumps(snapshot, sort_keys=True).encode("utf-8")
    assert len(encoded) < 4096
    assert snapshot["hub_member_connection_state"]["connected_total"] == 1
    assert "members" not in snapshot["hub_member_connection_state"]
    assert "history" not in snapshot["readiness_tree"]["root_control"]
    assert snapshot["channel_diagnostics"]["root_control"] == {
        "status": "ready",
        "updated_at": 123.0,
    }
    assert snapshot["collection"]["profile"] == "critical_path_live_only"
    assert snapshot["collection"]["durable_inventory_scanned"] is False


def test_supervisor_channel_runtime_snapshot_avoids_durable_inventory(monkeypatch) -> None:
    from adaos.services import reliability

    monkeypatch.setattr(reliability, "channel_diagnostics_snapshot", lambda: {})
    monkeypatch.setattr(reliability, "hub_root_transport_strategy_snapshot", lambda: {})
    monkeypatch.setattr(reliability, "hub_root_protocol_snapshot", lambda: {})
    monkeypatch.setattr(reliability, "hub_member_semantic_channels_snapshot", lambda **_kwargs: {})
    monkeypatch.setattr(
        reliability,
        "_live_hub_member_connection_state_snapshot",
        lambda **_kwargs: {
            "assessment": {"state": "idle", "reason": "no_members_connected"},
            "member_total": 0,
            "connected_total": 0,
            "source": "hub_link_manager_live",
        },
    )
    monkeypatch.setattr(
        reliability,
        "hub_member_connection_state_snapshot",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("durable member inventory must not be scanned")),
    )
    monkeypatch.setattr(
        reliability,
        "media_plane_runtime_snapshot",
        lambda **_kwargs: (_ for _ in ()).throw(AssertionError("media inventory must not be scanned")),
    )
    monkeypatch.setattr(
        reliability,
        "media_update_guard_runtime_snapshot",
        lambda **_kwargs: {
            "source": "live_session_authority",
            "update_guard": {"live_session_present": False},
        },
    )
    monkeypatch.setattr(
        reliability,
        "build_readiness_tree",
        lambda **_kwargs: {
            "root_control": {"status": "ready"},
            "route": {"status": "ready"},
            "hub_member": {"status": "ready"},
        },
    )
    monkeypatch.setattr(
        reliability,
        "channel_overview_snapshot",
        lambda **_kwargs: {
            "hub_root": {"effective_status": "ready", "effective_state": "stable"},
            "hub_root_browser": {"effective_status": "ready", "effective_state": "stable"},
        },
    )
    monkeypatch.setattr(
        reliability,
        "sidecar_runtime_snapshot",
        lambda **_kwargs: {"continuity_contract": {}},
    )

    snapshot = reliability.supervisor_channel_runtime_snapshot(
        node_id="node-1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    assert snapshot["media_runtime"]["update_guard"]["live_session_present"] is False
    assert snapshot["collection"]["media_inventory_scanned"] is False


def test_skill_runtime_migration_update_gate_snapshot_omits_failure_details(monkeypatch) -> None:
    from adaos.services import reliability

    monkeypatch.setattr(
        reliability,
        "skill_runtime_migration_runtime_snapshot",
        lambda: {
            "available": True,
            "ok": False,
            "state": "failed",
            "phase": "complete",
            "pending": False,
            "operation_id": "migration-2",
            "failed_total": 7,
            "quarantined_total": 3,
            "skills": [{"skill": f"skill-{index}", "error": "failure"} for index in range(100)],
            "diagnostics": {"large": "x" * 10000},
        },
    )

    snapshot = reliability.skill_runtime_migration_update_gate_snapshot()

    assert snapshot["operation_id"] == "migration-2"
    assert snapshot["failed_total"] == 7
    assert snapshot["pending"] is False
    assert "skills" not in snapshot
    assert "diagnostics" not in snapshot


def test_yjs_projection_guard_runtime_snapshot_links_recovery_to_ystore(monkeypatch) -> None:
    def _guard_snapshot(**kwargs):
        assert kwargs["webspace_id"] == "desktop"
        assert kwargs["limit"] == 20
        return {
            "schema": "adaos.yjs_projection_guard.v1",
            "enabled": True,
            "webspace_id": "desktop",
            "total": 1,
            "totals": {"guarded": 2},
            "items": [
                {
                    "owner": "skill:mediaserver",
                    "slot": "mediaserver.library_summary",
                    "path": "data/nodes/hub/media/library_summary",
                    "reason": "yjs_projection_write_amplification",
                    "update_bytes": 57344,
                    "amplification_ratio": 36.2,
                    "suppressed_total": 2,
                    "last_suppressed_at": 14.0,
                    "suppressed_until": 132.5,
                    "last_suppressed_reason": "recent_projection_write_amplification",
                    "last_at": 12.5,
                    "guarded_total": 2,
                    "recovery": {
                        "action": "ystore_runtime_compaction",
                        "requested": True,
                        "reason": "projection_write_amplification",
                        "mode": "inline_after_detached_write",
                        "deferred_until": "detached_writer_flush_complete",
                    },
                }
            ],
        }

    monkeypatch.setattr("adaos.services.scenario.projection_service.yjs_projection_guard_snapshot", _guard_snapshot)

    snapshot = _yjs_projection_guard_runtime_snapshot(
        {
            "selected_webspace_id": "desktop",
            "webspaces": {
                "desktop": {
                    "log_mode": "snapshot_plus_diff",
                    "runtime_compaction_eligible": True,
                    "update_log_entries": 2,
                    "update_log_bytes": 600000,
                    "replay_window_entries": 1,
                    "replay_window_bytes": 57344,
                    "snapshot_file_exists": True,
                    "snapshot_file_size": 3162716,
                    "persisted_up_to_date": False,
                    "compact_total": 3,
                    "backup_total": 4,
                    "auto_backup_total": 4,
                    "auto_backup_large_update_bytes": 262144,
                    "auto_backup_large_update_debounce_sec": 30.0,
                    "last_auto_backup_reason": "projection_write_amplification",
                    "last_compact_reason": "backup_compaction",
                }
            },
        }
    )

    assert snapshot["available"] is True
    assert snapshot["recovery"]["requested_total"] == 1
    assert snapshot["recovery"]["inline_total"] == 1
    assert snapshot["recovery"]["background_total"] == 0
    assert snapshot["recovery"]["items"][0]["deferred_until"] == "detached_writer_flush_complete"
    assert snapshot["recovery"]["items"][0]["suppressed_total"] == 2
    assert snapshot["recovery"]["items"][0]["suppressed_until"] == 132.5
    assert snapshot["recovery"]["ystore"]["runtime_compaction_eligible"] is True
    assert snapshot["recovery"]["ystore"]["replay_window_bytes"] == 57344
    assert snapshot["recovery"]["ystore"]["last_auto_backup_reason"] == "projection_write_amplification"
    assert snapshot["recovery"]["ystore"]["auto_backup_large_update_bytes"] == 262144
    assert snapshot["recovery"]["ystore"]["auto_backup_large_update_debounce_sec"] == 30.0
    repair = snapshot["builder_repair_packets"][0]
    assert repair["schema"] == "adaos.llm_builder.yjs_projection_repair.v1"
    assert repair["skill"] == "mediaserver"
    assert repair["evidence"]["update_bytes"] == 57344
    assert repair["evidence"]["suppressed_total"] == 2
    assert repair["evidence"]["last_suppressed_reason"] == "recent_projection_write_amplification"
    assert repair["recovery"]["mode"] == "inline_after_detached_write"
    assert "move_rows_logs_and_large_artifacts_to_bounded_routes" in repair["recommended_actions"]


def test_node_reliability_summary_endpoint_returns_compact_runtime_snapshot(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services.status import StatusRegistry

    monkeypatch.setenv("ADAOS_WEBRTC_YJS_CHANNEL_ENABLED", "0")
    monkeypatch.setattr(
        "adaos.apps.api.node_api.current_reliability_payload",
        lambda webspace_id=None: {
            "runtime": {
                "hub_root_protocol": {
                    "hardening_coverage": {
                        "state": "complete",
                        "covered_flows": 6,
                        "total_flows": 6,
                        "flows": [{"id": "flow-1"}],
                    }
                },
                "sidecar_runtime": {
                    "enablement": {
                        "enabled": True,
                        "default_enabled": True,
                        "explicit": True,
                        "source": "env_override",
                        "env_var": "ADAOS_REALTIME_ENABLE",
                        "env_value": "1",
                        "role": "hub",
                        "reason": "ADAOS_REALTIME_ENABLE=1",
                    },
                    "continuity_contract": {
                        "current_support": "ready",
                        "hub_runtime_update": "preserve_sidecar",
                        "required": True,
                        "pending_boundaries": [],
                        "ready_boundaries": ["browser_yjs_ws"],
                        "blockers": [],
                    },
                    "progress": {
                        "state": "complete",
                        "percent": 100,
                        "completed_milestones": 4,
                        "milestone_total": 4,
                        "current_milestone": "done",
                    },
                    "route_tunnel_contract": {
                        "current_support": "ready",
                        "ownership_boundary": "sidecar",
                        "ws": {"current_owner": "sidecar", "handoff_ready": True, "blockers": []},
                        "yws": {"current_owner": "sidecar", "handoff_ready": True, "blockers": []},
                    },
                },
                "supervisor_runtime": {
                    "status": {"state": "countdown", "phase": "scheduled"},
                    "runtime": {"transition_mode": "warm_switch"},
                },
                "connectivity": {
                    "required_upstream_link": {
                        "kind": "hub_root",
                        "scope_id": "node-1",
                        "transport_state": "ready",
                        "transition_state": "waiting_restart",
                        "planned_transition": {"active": True, "reason": "update"},
                        "reason": None,
                        "blockers": [],
                        "served_by": "supervisor_fallback",
                    },
                    "browser_control_route": {
                        "kind": "browser_control_route",
                        "scope_id": "node-1",
                        "transport_state": "degraded",
                        "transition_state": "reconnecting",
                        "planned_transition": {"active": False, "reason": None},
                        "reason": "flapping",
                        "blockers": ["route.flapping"],
                        "served_by": "runtime",
                    },
                },
                "state_sync": {
                    "webspace_id": "desktop",
                    "transport_state": "attached",
                    "first_sync_state": "complete",
                    "semantic_state": "ready",
                    "freshness_state": "fresh",
                    "last_good_sync_at": 1778055331.0,
                    "last_materialization_at": 1778055331.0,
                    "replay": {"mode": "snapshot_plus_diff", "cursor": "3/32"},
                    "fallback_mode": "off",
                    "materialization": {
                        "ready": False,
                        "readiness_state": "hydrating",
                        "transition_expected": True,
                        "pending": True,
                        "status": "running",
                        "current_scenario": "builder",
                        "target_scenario": "builder",
                        "missing_branches": ["data.catalog"],
                    },
                    "blockers": [],
                },
                "sync_runtime": {
                    "transport": {
                        "active_ws_connections": 1,
                        "active_yws_connections": 1,
                        "webrtc_peer_total": 1,
                        "webrtc_connected_peers": 1,
                        "webrtc_open_yjs_channels": 0,
                    },
                },
                "hub_member_connection_state": {
                    "role": "hub",
                    "assessment": {
                        "state": "pressure",
                        "reason": "some_members_without_links",
                    },
                    "member_total": 1,
                    "connected_total": 1,
                    "known_total": 2,
                    "linkless_total": 1,
                    "members": [
                        {
                            "node_id": "member-1",
                            "label": "Member 1",
                            "connected": True,
                            "online": True,
                            "snapshot_state": "ready",
                            "rollout_state": "ready",
                            "media_capability": {"member_browser_direct": True},
                            "media_capable": True,
                        }
                    ],
                    "known_members": [
                        {
                            "node_id": "member-1",
                            "label": "Member 1",
                            "connected": True,
                            "online": True,
                            "snapshot_state": "ready",
                            "rollout_state": "ready",
                            "media_capability": {"member_browser_direct": True},
                            "media_capable": True,
                        },
                        {
                            "node_id": "member-2",
                            "label": "Member 2",
                            "connected": False,
                            "online": True,
                            "snapshot_state": "pending",
                            "rollout_state": "stale",
                            "media_capability": {"member_browser_direct": False},
                            "media_capable": False,
                        },
                    ],
                },
                "yjs_pressure": {
                    "webspace_id": "desktop",
                    "owner": "_by_owner/skill_infrastate_skill",
                    "recent_bytes": 167296,
                    "recent_writes": 1,
                    "peak_bps": 167296.0,
                    "peak_wps": 1.0,
                    "policy_state": "warn",
                    "target": "primary_shared_doc",
                    "reason": "write_amplification",
                    "blocked_roots": [],
                    "observed_state": "critical",
                },
                "yjs_projection_guard": {
                    "schema": "adaos.yjs_projection_guard.v1",
                    "available": True,
                    "enabled": True,
                    "webspace_id": "desktop",
                    "total": 1,
                    "totals": {"guarded": 2},
                    "items": [
                        {
                            "webspace_id": "desktop",
                            "owner": "skill:mediaserver",
                            "scope": "mediaserver",
                            "slot": "library",
                            "path": "data/nodes/hub-1/media/library",
                            "root": "data",
                            "reason": "yjs_projection_payload_budget_exceeded",
                            "payload_bytes": 409600,
                            "update_bytes": 88900,
                            "amplification_ratio": 12.5,
                            "degraded_bytes": 1536,
                            "max_payload_bytes": 262144,
                            "max_items": 1000,
                            "max_list_items": 1520,
                            "max_list_path": "items",
                            "list_item_total": 1520,
                            "guarded_total": 2,
                            "route": {
                                "kind": "yjs_projection",
                                "surface": "media.library",
                            },
                        }
                    ],
                },
                "webio_stream_guard": {
                    "available": True,
                    "webspace_id": "desktop",
                    "items": [
                        {
                            "receiver": "infrastate.realtime",
                            "owner": "skill:infrastate_skill",
                            "surface": "widget:realtime",
                            "attempted_total": 4,
                            "published_total": 2,
                            "suppressed_total": 1,
                            "throttled_total": 1,
                            "declared_max_payload_bytes": 4096,
                            "last_reason": "browser_stream_declared_payload_budget_pressure",
                        }
                    ],
                    "total": 1,
                    "totals": {
                        "attempted": 4,
                        "published": 2,
                        "suppressed": 1,
                        "throttled": 1,
                        "published_fanout": 2,
                    },
                },
                "eventbus_backlog": {
                    "available": True,
                    "pending_tasks": 1,
                    "pending_peak": 3,
                    "bounded_queue_total": 2,
                    "bounded_queue_peak": 5,
                    "bounded_active_workers": 1,
                    "top_webio_stream_controls": [
                        {
                            "event_type": "webio.stream.snapshot.requested",
                            "webspace_id": "desktop",
                            "target_node_id": "node-1",
                            "receiver": "infrastate.realtime",
                            "source": "events_ws",
                            "incoming_total": 9,
                            "queued_total": 5,
                            "superseded_total": 4,
                            "dropped_total": 0,
                            "last_action": "snapshot",
                        }
                    ],
                },
                "event_model_phase0_communication": {
                    "state": "complete",
                    "ready": True,
                    "tracked_tasks": ["phase0.node_browser_ready"],
                    "completed_task_total": 2,
                    "task_total": 2,
                    "remaining_tasks": [],
                    "tasks": {
                        "phase0.node_browser_ready": {
                            "id": "phase0.node_browser_ready",
                            "status": "done",
                            "summary": "ready",
                            "completed_criteria": ["browser_member_semantic_channels"],
                            "pending_criteria": [],
                            "pending_reasons": [],
                            "evidence": {},
                        }
                    },
                },
            }
        },
    )
    registry = StatusRegistry()
    registry.publish(
        {
            "id": "runtime",
            "owner": "skill:infrastate_skill",
            "kind": "runtime",
            "scope": "infrastate",
            "status": "warning",
            "summary": "route reconnecting",
            "webspace_id": "desktop",
            "ttl_ms": 30000,
            "details_ref": {"kind": "stream", "receiver": "infrastate.runtime"},
        }
    )
    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(status_registry=registry))

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    response = client.get("/api/node/reliability/summary")
    assert response.status_code == 200
    payload = response.json()

    assert "runtime" not in payload
    assert "model" not in payload
    assert payload["mode"] == "compat"
    assert payload["source"] == "api.node.reliability.summary"
    assert payload["hubRootHardening"]["coveredFlows"] == 6
    assert payload["sidecarEnablement"]["enabled"] is True
    assert payload["sidecarEnablement"]["defaultEnabled"] is True
    assert payload["sidecarEnablement"]["source"] == "env_override"
    assert payload["sidecarContinuity"]["currentSupport"] == "ready"
    assert payload["browserYwsHandoffReady"] is True
    assert payload["connectivity"]["requiredUpstreamLink"]["transitionState"] == "waiting_restart"
    assert payload["stateSync"]["replay"]["cursor"] == "3/32"
    assert payload["stateSync"]["materialization"] == {
        "ready": False,
        "readinessState": "hydrating",
        "transitionExpected": True,
        "pending": True,
        "status": "running",
        "currentScenario": "builder",
        "targetScenario": "builder",
        "missingBranches": ["data.catalog"],
    }
    assert payload["memberAvailability"]["total"] == 2
    assert payload["memberAvailability"]["online"] == 1
    assert payload["memberAvailability"]["stale"] == 1
    assert payload["memberAvailability"]["linklessTotal"] == 1
    assert payload["memberAvailability"]["blockingMembers"][0]["label"] == "Member 2"
    assert payload["webrtcYjs"]["enabled"] is False
    assert payload["webrtcYjs"]["state"] == "disabled"
    assert payload["webrtcYjs"]["envValue"] == "0"
    assert payload["hubBrowserQuality"]["schema"] == "adaos.hub_browser_quality.v1"
    assert payload["hubBrowserQuality"]["logicalState"] == "degraded"
    assert payload["hubBrowserQuality"]["qualityState"] == "degraded"
    assert payload["hubBrowserQuality"]["gates"]["browserControlRoute"]["state"] == "degraded"
    assert payload["hubBrowserQuality"]["gates"]["stateSync"]["state"] == "ready"
    assert payload["hubBrowserQuality"]["gates"]["yjsPressure"]["state"] == "warning"
    assert payload["hubBrowserQuality"]["fallbacks"][0]["from"] == "webrtc_data:yjs"
    assert payload["yjsPressure"]["policyState"] == "warn"
    assert payload["yjsProjectionGuard"]["top"]["owner"] == "skill:mediaserver"
    assert payload["yjsProjectionGuard"]["top"]["slot"] == "library"
    assert payload["yjsProjectionGuard"]["top"]["payloadBytes"] == 409600
    assert payload["yjsProjectionGuard"]["top"]["updateBytes"] == 88900
    assert payload["yjsProjectionGuard"]["top"]["amplificationRatio"] == 12.5
    assert payload["webioStreamGuard"]["totals"]["attempted"] == 4
    assert payload["webioStreamGuard"]["top"]["receiver"] == "infrastate.realtime"
    assert payload["eventbusBacklog"]["boundedQueueTotal"] == 2
    assert payload["eventbusBacklog"]["topWebioStreamControls"][0]["superseded"] == 4
    assert payload["phase0Communication"]["tasks"]["nodeBrowserReady"]["status"] == "done"
    assert payload["statusPlane"]["available"] is True
    assert payload["statusPlane"]["diagnostics"]["cardCount"] == 1
    assert payload["statusPlane"]["diagnostics"]["derivedCardCount"] == 4
    assert payload["statusPlane"]["total"] == 5
    cards_by_id = {card["id"]: card for card in payload["statusPlane"]["cards"]}
    assert cards_by_id["runtime"]["detailsRef"]["receiver"] == "infrastate.runtime"
    assert cards_by_id["guard:yjs_pressure"]["severity"] == "high"
    assert cards_by_id["guard:yjs_projection"]["guardRef"]["owner"] == "skill:mediaserver"
    assert cards_by_id["guard:yjs_projection"]["guardRef"]["budget"]["max_payload_bytes"] == 262144
    assert cards_by_id["guard:webio_stream"]["guardRef"]["receiver"] == "infrastate.realtime"
    assert cards_by_id["guard:webio_stream_control"]["status"] == "warning"

    full_response = client.get("/api/node/reliability/summary?mode=full")
    assert full_response.status_code == 200
    full_payload = full_response.json()
    assert full_payload["mode"] == "full"
    assert full_payload["hubRootHardening"]["coveredFlows"] == 6


def test_hub_browser_quality_treats_bounded_sync_observed_as_informational() -> None:
    from adaos.apps.api import node_api

    quality = node_api._compact_hub_browser_quality(
        connectivity={
            "requiredUpstreamLink": {"kind": "hub_root"},
            "browserControlRoute": {
                "transportState": "ready",
                "transitionState": "ready",
                "reason": "stable",
                "blockers": [],
                "servedBy": "runtime",
            },
        },
        state_sync={
            "transportState": "attached",
            "firstSyncState": "complete",
            "semanticState": "ready",
            "freshnessState": "fresh",
            "fallbackMode": "off",
            "blockers": ["bounded_sync_runtime_observed"],
        },
        webrtc_yjs={
            "enabled": True,
            "state": "standby",
            "reason": "relay_active_no_yjs_datachannel",
            "activeYwsConnections": 2,
        },
    )

    assert quality["logicalState"] == "ready"
    assert quality["qualityState"] == "fallback"
    assert quality["activeTransports"]["sync"] == "yws"
    assert quality["gates"]["stateSync"]["state"] == "ready"
    assert quality["blockers"] == []


def test_node_reliability_summary_runtime_mode_skips_diagnostic_details(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router

    sync_kwargs: dict[str, object] = {}

    def _unexpected_full(*args, **kwargs):
        raise AssertionError("runtime summary must not build the full reliability payload")

    def _unexpected_status(*args, **kwargs):
        raise AssertionError("runtime summary must not read the status registry")

    monkeypatch.setattr(node_api, "current_reliability_payload", _unexpected_full)
    monkeypatch.setattr(node_api, "_current_status_registry_snapshot", _unexpected_status)
    monkeypatch.setattr(
        node_api,
        "_thin_sidecar_runtime_fields",
        lambda: {
            "sidecarEnablement": {"enabled": False, "source": "role_default", "role": "hub"},
            "sidecarContinuity": {"currentSupport": "not_applicable"},
            "sidecarProgress": {},
            "routeTunnel": {},
            "browserWsHandoffReady": False,
            "browserYwsHandoffReady": False,
            "browserWsHandoffState": "disabled",
            "browserYwsHandoffState": "disabled",
        },
    )
    monkeypatch.setattr(
        node_api,
        "_current_compact_member_availability",
        lambda: {
            "source": "hub_member_connection_state",
            "role": "hub",
            "state": "nominal",
            "total": 1,
            "online": 1,
        },
    )
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    def _sync_snapshot(**kwargs):
        sync_kwargs.update(kwargs)
        return {
            "available": True,
            "assessment": {"state": "nominal", "reason": ""},
            "transport": {"server_ready": True, "active_yws_connections": 1},
            "selected_webspace_id": "desktop",
            "selected_webspace": {
                "rebuild": {"materialization": {"ready": True}},
                "gateway_room": {"ready": True, "open_total": 1},
            },
        }

    monkeypatch.setattr(node_api, "yjs_sync_runtime_snapshot", _sync_snapshot)
    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(), config=SimpleNamespace(role="hub")))
    monkeypatch.setattr(node_api, "load_config", _unexpected_full)

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    node_api._reset_runtime_support_snapshot_cache()
    try:
        response = client.get("/api/node/reliability/runtime?webspace_id=desktop")
        assert response.status_code == 200
        assert response.headers["x-adaos-summary-mode"] == "runtime"
        payload = response.json()
        assert payload["schema"] == "adaos.reliability_summary.runtime.v1"
        assert payload["observer"]["domain"] == "hub_browser"
        assert payload["observer"]["authority"] == "local_runtime_only"
        assert "root_browser" in payload["observer"]["doesNotImply"]
        assert "statusPlane" not in payload
        assert payload["runtimeSupportCache"]["memberAvailability"]["state"] == "refreshing"
        assert payload["memberAvailability"]["source"] == "runtime_support_snapshot"

        for _ in range(50):
            response = client.get("/api/node/reliability/runtime?webspace_id=desktop")
            payload = response.json()
            if payload["memberAvailability"]["source"] == "hub_member_connection_state":
                break
            time.sleep(0.01)

        assert payload["memberAvailability"]["source"] == "hub_member_connection_state"
        assert payload["memberAvailability"]["role"] == "hub"
        assert payload["runtimeSupportCache"]["memberAvailability"]["state"] == "fresh"
        assert sync_kwargs["prefer_cached_gateway"] is True
        assert sync_kwargs["compact_runtime"] is True

        unchanged = client.get(
            "/api/node/reliability/runtime?webspace_id=desktop",
            headers={"If-None-Match": response.headers["etag"]},
        )
        assert unchanged.status_code == 304
    finally:
        node_api._reset_runtime_support_snapshot_cache()


def test_runtime_support_refreshes_start_together_and_share_one_wait_budget(monkeypatch) -> None:
    from concurrent.futures import Future
    from adaos.apps.api import node_api

    clock = [100.0]
    submitted = []
    waits = []

    class Pending(Future):
        def result(self, timeout=None):
            if timeout is None:
                return super().result(timeout=0)
            assert submitted == [first, second]
            waits.append(timeout)
            clock[0] += timeout
            raise TimeoutError

    class Executor:
        def submit(self, callback):
            submitted.append(callback)
            return Pending()

    def first():
        return {"state": "ready"}

    def second():
        return {"state": "ready"}

    node_api._reset_runtime_support_snapshot_cache()
    monkeypatch.setattr(node_api, "_runtime_support_snapshot_executor", lambda: Executor())
    monkeypatch.setattr(node_api.time, "perf_counter", lambda: clock[0])
    # Hosted Linux runners may have less than 600 seconds of uptime. Keep the
    # expired warm timestamp positive instead of accidentally creating a cold cache.
    monkeypatch.setattr(node_api.time, "monotonic", lambda: 1000.0)
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_SUPPORT_EXPIRED_WAIT_S", "0.25")
    try:
        for name, builder in (("first", first), ("second", second)):
            node_api._RUNTIME_SUPPORT_SNAPSHOT_CACHE[(name, id(builder))] = {
                "payload": {"state": "ready"}, "captured_at": time.monotonic() - 600,
            }
        snapshots = node_api._runtime_support_snapshots((
            ("first", first, lambda: {"state": "refreshing"}),
            ("second", second, lambda: {"state": "refreshing"}),
        ))
        assert waits == [0.25]
        assert all(value[0]["state"] == "refreshing" and value[1]["state"] == "refreshing" for value in snapshots.values())
    finally:
        node_api._reset_runtime_support_snapshot_cache()


def test_runtime_support_snapshot_refreshes_expired_warm_value_on_demand(monkeypatch) -> None:
    from concurrent.futures import Future
    from adaos.apps.api import node_api

    # A fresh CI VM can have monotonic uptime below 60 seconds. Subtracting
    # 60 then produces a nonpositive timestamp, which denotes a cold cache.
    clock_now = 1000.0
    monkeypatch.setattr(node_api, "time", SimpleNamespace(monotonic=lambda: clock_now))

    def _builder() -> dict[str, object]:
        return {"state": "ready", "generation": 2}

    waits = []

    class RefreshOnWait(Future):
        def result(self, timeout=None):
            if timeout is not None and not self.done():
                waits.append(timeout)
                self.set_result(_builder())
            return super().result(timeout=0)

    class Executor:
        def submit(self, callback):
            assert callback is _builder
            return RefreshOnWait()

    # Isolate the bounded on-demand completion from scheduler timing and the
    # shared executor's earlier refreshes. Keep the warm timestamp positive on
    # newly started CI hosts as well.
    monkeypatch.setattr(node_api, '_runtime_support_snapshot_executor', lambda: Executor())
    monkeypatch.setattr(node_api.time, 'monotonic', lambda: 1000.0)
    monkeypatch.setenv('ADAOS_RELIABILITY_RUNTIME_SUPPORT_EXPIRED_WAIT_S', '0.25')
    key = ("expired-proof", id(_builder))
    node_api._reset_runtime_support_snapshot_cache()
    try:
        with node_api._RUNTIME_SUPPORT_SNAPSHOT_LOCK:
            node_api._RUNTIME_SUPPORT_SNAPSHOT_CACHE[key] = {
                "payload": {"state": "ready", "generation": 1},
                "captured_at": clock_now - 60.0,
                "refresh_total": 1,
                "refresh_failure_total": 0,
                "last_error": None,
            }

        payload, metadata = node_api._runtime_support_snapshot(
            "expired-proof",
            _builder,
            lambda: {"state": "refreshing"},
        )

        assert payload == {"state": "ready", "generation": 2}
        assert waits == [0.25]
        assert metadata["state"] == "fresh"
        assert metadata["refreshing"] is False
        assert metadata["refreshTotal"] == 2
    finally:
        node_api._reset_runtime_support_snapshot_cache()


def test_compact_yjs_selected_webspace_snapshot_avoids_workspace_index(monkeypatch) -> None:
    from adaos.services import reliability

    expected = {
        "webspace_id": "desktop-cold",
        "status": "ready",
        "pending": False,
        "materialization": {"ready": True},
    }
    monkeypatch.setattr(
        "adaos.services.scenario.webspace_runtime.describe_webspace_rebuild_state",
        lambda webspace_id: {**expected, "webspace_id": webspace_id},
    )

    snapshot = reliability._build_yjs_compact_selected_webspace_snapshot("desktop-cold")

    assert snapshot == {
        "webspace_id": "desktop-cold",
        "rebuild": expected,
    }
    assert "title" not in snapshot
    assert "projection_active_scenario" not in snapshot


def test_compact_member_availability_skips_full_device_inventory(monkeypatch) -> None:
    from adaos.apps.api import node_api

    captured: dict[str, object] = {}

    monkeypatch.setattr(
        node_api,
        "load_config",
        lambda: SimpleNamespace(role="hub", node_id="node-1", node_names=[]),
    )
    monkeypatch.setattr(node_api, "route_info", lambda _role: ("local", True))

    def _snapshot(**kwargs):
        captured.update(kwargs)
        return {"role": "hub", "members": [], "known_members": []}

    monkeypatch.setattr(node_api, "hub_member_connection_state_snapshot", _snapshot)

    payload = node_api._current_compact_member_availability()

    assert captured["include_device_inventory"] is False
    assert payload["role"] == "hub"


def test_node_reliability_runtime_builder_does_not_block_event_loop(monkeypatch) -> None:
    from adaos.apps.api import node_api

    build_started = threading.Event()
    release_build = threading.Event()
    build_finished = threading.Event()

    def _slow_payload(*args, **kwargs):  # noqa: ANN002, ANN003
        build_started.set()
        release_build.wait(timeout=1.0)
        build_finished.set()
        return {"ok": True, "schema": "test.runtime.v1"}

    monkeypatch.setattr(node_api, "_thin_runtime_reliability_payload", _slow_payload)

    async def _run() -> bool:
        response_task = asyncio.create_task(node_api.node_reliability_runtime(webspace_id="desktop"))
        while not build_started.is_set():
            await asyncio.sleep(0.005)
        await asyncio.sleep(0.01)
        responsive_during_build = not build_finished.is_set()
        release_build.set()
        response = await response_task
        assert response.status_code == 200
        return responsive_during_build

    assert asyncio.run(_run()) is True


def test_node_reliability_runtime_bypasses_saturated_default_executor(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    from adaos.apps.api import node_api
    from adaos.services.reliability_runtime_beacon import reliability_runtime_beacon_snapshot

    default_started = threading.Event()
    default_release = threading.Event()

    def _block_default_executor() -> None:
        default_started.set()
        default_release.wait(timeout=2.0)

    monkeypatch.setattr(
        node_api,
        "_thin_runtime_reliability_payload",
        lambda *_args, **_kwargs: {"ok": True, "schema": "test.runtime.v1"},
    )

    async def _run() -> None:
        loop = asyncio.get_running_loop()
        default_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="test-default-blocked")
        loop.set_default_executor(default_executor)
        blocker = loop.run_in_executor(None, _block_default_executor)
        while not default_started.is_set():
            await asyncio.sleep(0.005)
        try:
            response = await asyncio.wait_for(
                node_api.node_reliability_runtime(webspace_id="desktop"),
                timeout=0.5,
            )
            assert response.status_code == 200
            assert response.headers["x-adaos-runtime-executor"] == "dedicated"
            assert float(response.headers["x-adaos-runtime-queue-ms"]) < 250.0
            snapshot = reliability_runtime_beacon_snapshot()
            assert snapshot["executor"] == "dedicated_bounded"
            assert snapshot["failed_total"] == 0
        finally:
            default_release.set()
            await blocker

    asyncio.run(_run())


def test_node_reliability_summary_details_adds_on_demand_diagnostics(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services.status import StatusRegistry

    monkeypatch.setattr(
        node_api,
        "current_reliability_payload",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("details summary must not build the full reliability payload")
        ),
    )
    monkeypatch.setattr(
        node_api,
        "_current_compact_member_availability",
        lambda: {"source": "hub_member_connection_state", "total": 2, "online": 1},
    )
    registry = StatusRegistry()
    registry.publish(
        {
            "id": "runtime",
            "owner": "skill:infrastate_skill",
            "kind": "runtime",
            "scope": "infrastate",
            "status": "ready",
            "summary": "ready",
            "webspace_id": "desktop",
        }
    )
    monkeypatch.setattr(
        node_api,
        "get_ctx",
        lambda: SimpleNamespace(status_registry=registry, paths=SimpleNamespace()),
    )

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    payload = TestClient(app).get(
        "/api/node/reliability/details?webspace_id=desktop"
    ).json()

    assert payload["mode"] == "details"
    assert payload["statusPlane"]["total"] == 1
    assert payload["memberAvailability"]["total"] == 2
    assert payload["memberAvailability"]["online"] == 1


def test_node_reliability_summary_thin_mode_uses_status_plane_etag(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services.status import StatusRegistry

    def _unexpected_reliability(*args, **kwargs):
        raise AssertionError("thin summary must not build the full reliability payload")

    monkeypatch.setattr("adaos.apps.api.node_api.current_reliability_payload", _unexpected_reliability)
    monkeypatch.setenv("ADAOS_REALTIME_ENABLE", "1")
    monkeypatch.setenv("ADAOS_REALTIME_ROUTE_PROXY_ENABLE", "1")
    monkeypatch.setenv("ADAOS_REALTIME_ROUTE_WS_PORT", "17423")
    monkeypatch.setenv("ADAOS_REALTIME_ROUTE_YWS_PORT", "17424")
    registry = StatusRegistry()
    runtime_card = {
        "id": "runtime",
        "owner": "skill:infrastate_skill",
        "kind": "runtime",
        "scope": "infrastate",
        "status": "ready",
        "summary": "ready",
        "webspace_id": "desktop",
        "details_ref": {"kind": "stream", "receiver": "infrastate.runtime"},
    }
    registry.publish(runtime_card)
    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(status_registry=registry))

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    response = client.get("/api/node/reliability/summary?mode=thin&webspace_id=desktop")
    assert response.status_code == 200
    assert response.headers["x-adaos-summary-mode"] == "thin"
    assert response.headers["x-adaos-summary-cache"] == "miss"
    assert int(response.headers["x-adaos-summary-body-bytes"]) > 0
    etag = response.headers["etag"]
    payload = response.json()

    assert payload["mode"] == "thin"
    assert payload["schema"] == "adaos.reliability_summary.thin.v1"
    assert payload["statusPlane"]["total"] == 1
    assert set(payload["statusPlane"]["diagnostics"]) == {
        "cardCount",
        "staleCount",
        "derivedCardCount",
        "maxCardBytes",
        "maxCardBytesObserved",
        "oversizedCardTotal",
        "lastOversizedCard",
        "lastChangedAt",
    }
    assert payload["statusPlane"]["cards"][0]["detailsRef"]["receiver"] == "infrastate.runtime"
    assert "hubRootHardening" not in payload
    assert payload["sidecarEnablement"]["enabled"] is True
    assert payload["sidecarEnablement"]["source"] == "env_override"
    assert payload["sidecarContinuity"]["currentSupport"] == "not_applicable"
    assert payload["routeTunnel"]["ws"]["planned_owner"] == "sidecar"
    assert payload["hubBrowserQuality"]["schema"] == "adaos.hub_browser_quality.v1"
    assert payload["detailsRef"]["summaryFull"] == "/api/node/reliability/summary?mode=full"

    registry.publish(runtime_card)
    unchanged = client.get(
        "/api/node/reliability/summary?mode=thin&webspace_id=desktop",
        headers={"If-None-Match": etag},
    )
    assert unchanged.status_code == 304
    assert unchanged.headers["etag"] == etag
    assert unchanged.headers["x-adaos-summary-cache"] == "hit"
    assert unchanged.headers["x-adaos-summary-body-bytes"] == "0"
    assert unchanged.content == b""

    metrics_response = client.get("/api/node/reliability/summary/metrics")
    assert metrics_response.status_code == 200
    metrics = metrics_response.json()["metrics"]
    thin_metrics = metrics["modes"]["thin"]
    assert thin_metrics["not_modified_total"] >= 1
    assert thin_metrics["last_status_code"] == 304
    assert thin_metrics["last_body_bytes"] == 0


def test_reliability_summary_etag_ignores_incident_age() -> None:
    from adaos.apps.api.node_api import _summary_etag

    first = {
        "runtimeFault": {
            "state": "degraded",
            "incidentId": "incident-1",
            "lastSeenAgoS": 0.125,
        }
    }
    later = {
        "runtimeFault": {
            "state": "degraded",
            "incidentId": "incident-1",
            "lastSeenAgoS": 4.75,
        }
    }

    assert _summary_etag(first) == _summary_etag(later)


def test_node_reliability_summary_thin_mode_degrades_state_sync_on_yjs_thread_fault(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services import incident_registry
    from adaos.services.status import StatusRegistry

    incident_registry.reset_incident_registry()
    try:
        incident_registry.record_yjs_thread_affinity_fault(
            source="test",
            component="eventbus_plain_payload",
            operation="browser.session.changed",
            exc=RuntimeError("y_py::y_map::YMap is unsendbale, but is dropped on another thread!"),
        )

        monkeypatch.setattr(
            "adaos.apps.api.node_api.current_reliability_payload",
            lambda *args, **kwargs: (_ for _ in ()).throw(
                AssertionError("thin summary must not build the full reliability payload")
            ),
        )
        monkeypatch.setattr(
            node_api,
            "_thin_sidecar_runtime_fields",
            lambda: {
                "sidecarEnablement": {"enabled": False, "source": "role_default"},
                "sidecarContinuity": {"currentSupport": "not_applicable"},
                "sidecarProgress": {},
                "routeTunnel": {},
                "browserWsHandoffReady": False,
                "browserYwsHandoffReady": False,
                "browserWsHandoffState": "disabled",
                "browserYwsHandoffState": "disabled",
            },
        )
        monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
        monkeypatch.setattr(
            node_api,
            "yjs_sync_runtime_snapshot",
            lambda **_: {
                "available": True,
                "assessment": {"state": "nominal", "reason": ""},
                "transport": {"server_ready": True, "active_yws_connections": 1},
                "selected_webspace_id": "desktop",
                "selected_webspace": {
                    "rebuild": {"materialization": {"ready": True}},
                    "gateway_room": {"ready": True, "open_total": 1, "last_open_at": 1783554151.0},
                },
            },
        )
        registry = StatusRegistry()
        monkeypatch.setattr(
            node_api,
            "get_ctx",
            lambda: SimpleNamespace(status_registry=registry, paths=SimpleNamespace()),
        )

        app = FastAPI()
        app.dependency_overrides[require_token] = lambda: True
        app.include_router(router, prefix="/api/node")
        client = TestClient(app)

        response = client.get("/api/node/reliability/summary?mode=thin&webspace_id=desktop")
        assert response.status_code == 200
        payload = response.json()

        assert payload["runtimeFault"]["state"] == "degraded"
        assert payload["stateSync"]["transportState"] == "degraded"
        assert payload["stateSync"]["semanticState"] == "degraded"
        assert payload["stateSync"]["freshnessState"] == "stale"
        assert "yjs_thread_affinity_fault" in payload["stateSync"]["blockers"]
        assert payload["hubBrowserQuality"]["qualityState"] == "degraded"
        assert payload["hubBrowserQuality"]["gates"]["runtimeFault"]["state"] == "degraded"
        assert payload["statusPlane"]["diagnostics"]["derivedCardCount"] == 1
        assert payload["statusPlane"]["cards"][0]["incidentId"]
    finally:
        incident_registry.reset_incident_registry()


def test_node_reliability_summary_thin_mode_exposes_materialization_transition(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services.status import StatusRegistry

    monkeypatch.setattr(
        "adaos.apps.api.node_api.current_reliability_payload",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("thin summary must not build the full reliability payload")
        ),
    )
    monkeypatch.setattr(
        node_api,
        "_thin_sidecar_runtime_fields",
        lambda: {
            "sidecarEnablement": {"enabled": False, "source": "role_default"},
            "sidecarContinuity": {"currentSupport": "not_applicable"},
            "sidecarProgress": {},
            "routeTunnel": {},
            "browserWsHandoffReady": False,
            "browserYwsHandoffReady": False,
            "browserWsHandoffState": "disabled",
            "browserYwsHandoffState": "disabled",
        },
    )
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api,
        "yjs_sync_runtime_snapshot",
        lambda **_: {
            "available": True,
            "assessment": {"state": "nominal", "reason": ""},
            "transport": {"server_ready": True, "active_yws_connections": 1},
            "selected_webspace_id": "desktop",
            "channel_contract": {"recovery_model": "snapshot_plus_diff"},
            "selected_webspace": {
                "rebuild": {
                    "status": "running",
                    "pending": True,
                    "scenario_id": "prompt_engineer_scenario",
                    "materialization": {
                        "ready": False,
                        "readiness_state": "pending_structure",
                        "current_scenario": "prompt_engineer_scenario",
                        "missing_branches": ["ui.application", "data.catalog"],
                    },
                },
                "gateway_room": {"ready": True, "open_total": 1, "last_open_at": 1783554151.0},
            },
            "webspaces": {
                "desktop": {
                    "replay_window_entries": 2,
                    "replay_window_limit": 32,
                },
            },
        },
    )
    registry = StatusRegistry()
    monkeypatch.setattr(
        node_api,
        "get_ctx",
        lambda: SimpleNamespace(status_registry=registry, paths=SimpleNamespace()),
    )

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    response = client.get("/api/node/reliability/summary?mode=thin&webspace_id=desktop")
    assert response.status_code == 200
    payload = response.json()

    assert payload["stateSync"]["semanticState"] == "ready"
    assert payload["stateSync"]["freshnessState"] == "fresh"
    assert payload["stateSync"]["materialization"] == {
        "ready": False,
        "readinessState": "pending_structure",
        "transitionExpected": True,
        "pending": True,
        "status": "running",
        "currentScenario": "prompt_engineer_scenario",
        "targetScenario": "prompt_engineer_scenario",
        "missingBranches": ["ui.application", "data.catalog"],
    }
    assert payload["hubBrowserQuality"]["gates"]["stateSync"]["state"] == "ready"


def test_node_reliability_summary_thin_mode_keeps_member_runtime_route_ready(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.services.status import StatusRegistry

    registry = StatusRegistry()
    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(status_registry=registry, paths=SimpleNamespace()))
    monkeypatch.setattr(
        node_api,
        "load_config",
        lambda: SimpleNamespace(role="member"),
    )
    monkeypatch.setattr(
        node_api,
        "_thin_sidecar_runtime_fields",
        lambda: {
            "sidecarEnablement": {
                "enabled": False,
                "defaultEnabled": False,
                "explicit": False,
                "source": "role_default",
                "role": "member",
                "envVar": None,
                "envValue": None,
                "reason": "non-hub runtimes keep sidecar disabled by default",
            },
            "sidecarContinuity": {
                "currentSupport": "not_applicable",
                "hubRuntimeUpdate": "allow",
                "required": False,
                "pendingBoundaries": [],
                "readyBoundaries": [],
                "blockers": [],
            },
            "sidecarProgress": {
                "state": "in_progress",
                "percent": 50.0,
                "completedMilestones": 2,
                "milestoneTotal": 4,
                "currentMilestone": "browser_events_ws_handoff",
                "nextBlocker": "browser route websocket still terminates in the runtime FastAPI app",
            },
            "routeTunnel": {
                "currentSupport": "disabled",
                "ws": {"current_support": "disabled"},
                "yws": {"current_support": "disabled"},
            },
            "browserWsHandoffReady": False,
            "browserYwsHandoffReady": False,
            "browserWsHandoffState": "planned",
            "browserYwsHandoffState": "planned",
            "browserWsHandoffBlocker": "browser route websocket still terminates in the runtime FastAPI app",
            "browserYwsHandoffBlocker": "Yjs websocket/session ownership still lives in the runtime gateway",
        },
    )
    monkeypatch.setattr(
        node_api,
        "yjs_sync_runtime_snapshot",
        lambda **_: {
            "available": False,
            "assessment": {
                "state": "not_applicable",
                "reason": "local Yjs store runtime is observed on the hub only",
            },
            "transport": {},
        },
    )

    payload = node_api._thin_runtime_reliability_payload(registry.snapshot(), webspace_id="desktop")

    assert payload["connectivity"]["browserControlRoute"]["transportState"] == "ready"
    assert payload["connectivity"]["browserControlRoute"]["transitionState"] == "ready"
    assert payload["connectivity"]["browserControlRoute"]["reason"] == "runtime_browser_route_sidecar_disabled"
    assert payload["connectivity"]["requiredUpstreamLink"]["transportState"] == "ready"
    assert payload["connectivity"]["requiredUpstreamLink"]["servedBy"] == "runtime"
    assert payload["stateSync"]["transportState"] == "not_applicable"
    assert payload["stateSync"]["firstSyncState"] == "not_applicable"


def test_node_reliability_runtime_sidecar_identity_matches_api_serve(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.services.status import StatusRegistry

    registry = StatusRegistry()
    monkeypatch.setenv("ADAOS_RUNTIME_LAUNCH_MODE", "api_serve")
    monkeypatch.setattr(
        node_api,
        "get_ctx",
        lambda: SimpleNamespace(status_registry=registry, paths=SimpleNamespace()),
    )
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(
        node_api,
        "_thin_sidecar_runtime_fields",
        lambda: {
            "sidecarLifecycleManager": "runtime",
            "runtimeLaunchMode": "api_serve",
            "sidecarEnablement": {"enabled": True, "role": "hub"},
            "sidecarContinuity": {"currentSupport": "ready"},
            "sidecarProgress": {"state": "ready"},
            "sidecarTransportReady": True,
            "sidecarSessionState": "remote_ready",
            "sidecarStatusReason": "ready",
            "routeTunnel": {
                "currentSupport": "ready",
                "ws": {"current_owner": "sidecar", "handoff_ready": True},
                "yws": {"current_owner": "sidecar", "handoff_ready": True},
            },
            "browserWsHandoffReady": True,
            "browserYwsHandoffReady": True,
            "browserWsHandoffState": "ready",
            "browserYwsHandoffState": "ready",
        },
    )
    monkeypatch.setattr(
        node_api,
        "yjs_sync_runtime_snapshot",
        lambda **_: {
            "available": False,
            "assessment": {"state": "not_applicable", "reason": "test"},
            "transport": {},
        },
    )

    payload = node_api._thin_runtime_reliability_payload(
        registry.snapshot(),
        webspace_id="desktop",
    )

    assert payload["connectivity"]["requiredUpstreamLink"]["servedBy"] == "api_serve_sidecar"
    assert payload["connectivity"]["browserControlRoute"]["servedBy"] == "api_serve_sidecar"
    assert payload["connectivity"]["requiredUpstreamLink"]["transportState"] == "ready"


def test_node_reliability_summary_metrics_exposes_acceptance_diagnostics(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services.status import StatusRegistry

    registry = StatusRegistry()
    card = {
        "id": "runtime",
        "owner": "skill:infrastate_skill",
        "kind": "runtime",
        "scope": "infrastate",
        "status": "ready",
        "summary": "ready",
        "webspace_id": "desktop",
    }
    registry.publish(card)
    registry.publish(card)

    class _FakeBus:
        def backlog_snapshot(self):
            return {
                "pending_tasks": 1,
                "pending_peak": 2,
                "bounded_queue_total": 3,
                "bounded_queue_peak": 4,
                "bounded_active_workers": 1,
                "top_webio_stream_controls": [
                    {
                        "event_type": "webio.stream.snapshot.requested",
                        "webspace_id": "desktop",
                        "target_node_id": "node-1",
                        "receiver": "infrastate.realtime",
                        "source": "events_ws",
                        "incoming_total": 3,
                        "queued_total": 2,
                        "prefiltered_total": 7,
                        "superseded_total": 1,
                        "dropped_total": 0,
                        "last_action": "snapshot",
                    }
                ],
            }

    def _guard_snapshot(**kwargs):
        assert kwargs["webspace_id"] == "desktop"
        assert kwargs["receiver"] == "infrastate.realtime"
        return {
            "schema": "adaos.webio_stream_guard.v1",
            "webspace_id": "desktop",
            "receiver": "infrastate.realtime",
            "owner": None,
            "total": 1,
            "totals": {
                "attempted": 5,
                "published": 2,
                "suppressed": 1,
                "throttled": 1,
                "published_fanout": 4,
            },
            "items": [
                {
                    "webspace_id": "desktop",
                    "receiver": "infrastate.realtime",
                    "owner": "skill:infrastate_skill",
                    "surface": "widget:realtime",
                    "attempted_total": 5,
                    "published_total": 2,
                    "suppressed_total": 1,
                    "throttled_total": 1,
                    "published_fanout_total": 4,
                    "last_reason": "browser_stream_payload_pressure",
                }
            ],
        }

    def _yjs_guard_snapshot(**kwargs):
        assert kwargs["webspace_id"] == "desktop"
        assert kwargs["owner"] is None
        return {
            "enabled": True,
            "webspace_id": "desktop",
            "owner": "skill:infrastate_skill",
            "attempted_total": 9,
            "allowed_total": 6,
            "blocked_total": 2,
            "throttled_total": 1,
            "last_policy_state": "block",
            "last_reason": "write_amplification_blocked",
            "last_path": "event/subnet.member.link.up",
            "last_source": "skill_manager",
            "last_channel": "skill.tool",
            "last_update_bytes": 8192,
            "quarantined": True,
            "quarantine_enabled": True,
            "quarantine_total": 1,
            "quarantine_denied_total": 3,
            "quarantine_remaining_s": 120.25,
            "quarantine_reason": "write_amplification_blocked",
            "quarantine_trigger": "policy_block",
            "quarantine_path": "event/subnet.member.link.up",
            "quarantine_tool": "infrastate_skill:subscribe:subnet.member.link.up",
            "owner_guard": {"active_quarantines": [{"owner": "skill:infrastate_skill"}]},
        }

    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(status_registry=registry, bus=_FakeBus()))
    monkeypatch.setattr("adaos.services.router.service.webio_stream_guard_snapshot", _guard_snapshot)
    monkeypatch.setattr("adaos.services.yjs.governance.primary_doc_governance_snapshot", _yjs_guard_snapshot)

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    response = client.get(
        "/api/node/reliability/summary/metrics?webspace_id=desktop&receiver=infrastate.realtime"
    )
    assert response.status_code == 200
    acceptance = response.json()["metrics"]["acceptance"]

    assert acceptance["status_registry"]["diagnostics"]["unchanged_total"] == 1
    assert acceptance["yjs_guard"]["owner"] == "skill:infrastate_skill"
    assert acceptance["yjs_guard"]["blocked"] == 2
    assert acceptance["yjs_guard"]["throttled"] == 1
    assert acceptance["yjs_guard"]["quarantined"] is True
    assert acceptance["yjs_guard"]["quarantine_total"] == 1
    assert acceptance["yjs_guard"]["quarantine_denied_total"] == 3
    assert acceptance["yjs_guard"]["active_quarantine_total"] == 1
    assert acceptance["stream_guard"]["totals"]["published"] == 2
    assert acceptance["stream_guard"]["totals"]["suppressed"] == 1
    assert acceptance["stream_controls"]["totals"]["snapshot_requested"] == 3
    assert acceptance["stream_controls"]["totals"]["prefiltered"] == 7
    assert acceptance["stream_controls"]["totals"]["coalesced"] == 1
    assert acceptance["stream_controls"]["bounded_queue_total"] == 3

    receiver = acceptance["stream_receivers"][0]
    assert receiver["receiver"] == "infrastate.realtime"
    assert receiver["owner"] == "skill:infrastate_skill"
    assert receiver["published"] == 2
    assert receiver["suppressed"] == 1
    assert receiver["published_fanout"] == 4
    assert receiver["snapshot_requested"] == 3
    assert receiver["coalesced"] == 1


def test_node_status_cards_endpoint_reads_registry(monkeypatch) -> None:
    from adaos.apps.api import node_api
    from adaos.apps.api.node_api import require_token, router
    from adaos.services.status import StatusRegistry

    registry = StatusRegistry()
    registry.publish(
        {
            "id": "runtime",
            "owner": "skill:infrastate_skill",
            "kind": "runtime",
            "scope": "infrastate",
            "status": "ready",
            "summary": "ready",
            "webspace_id": "desktop",
        }
    )
    registry.publish(
        {
            "id": "other",
            "owner": "skill:other",
            "kind": "runtime",
            "scope": "infrastate",
            "status": "ready",
            "summary": "ready",
            "webspace_id": "other",
        }
    )
    monkeypatch.setattr(node_api, "get_ctx", lambda: SimpleNamespace(status_registry=registry))

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    response = client.get("/api/node/status/cards?webspace_id=desktop&owner=skill%3Ainfrastate_skill")

    assert response.status_code == 200
    payload = response.json()
    assert payload["source"] == "api.node.status.cards"
    assert payload["available"] is True
    assert payload["total"] == 1
    assert payload["cards"][0]["id"] == "runtime"
    assert payload["cards"][0]["status"] == "online"


def test_state_sync_keeps_ready_semantics_for_bounded_replay_maintenance_pressure() -> None:
    snapshot = _state_sync_snapshot(
        {
            "available": True,
            "selected_webspace_id": "desktop",
            "assessment": {
                "state": "pressure",
                "reason": "bounded_replay_window_near_limit",
            },
            "transport": {
                "server_ready": True,
                "active_yws_connections": 1,
            },
            "channel_contract": {
                "recovery_model": "snapshot_plus_diff",
            },
            "selected_webspace": {
                "webspace_id": "desktop",
                "rebuild": {
                    "finished_at": 1778055331.0,
                    "materialization": {
                        "ready": True,
                        "readiness_state": "ready",
                        "missing_branches": [],
                    },
                },
            },
            "webspaces": {
                "desktop": {
                    "replay_window_entries": 32,
                    "replay_window_limit": 32,
                },
            },
        }
    )

    assert snapshot["transport_state"] == "attached"
    assert snapshot["first_sync_state"] == "complete"
    assert snapshot["semantic_state"] == "ready"
    assert snapshot["freshness_state"] == "fresh"
    assert snapshot["replay"]["cursor"] == "32/32"
    assert snapshot["blockers"] == ["bounded_replay_window_near_limit"]


def test_state_sync_keeps_channel_fresh_during_expected_materialization_transition() -> None:
    snapshot = _state_sync_snapshot(
        {
            "available": True,
            "selected_webspace_id": "desktop",
            "assessment": {
                "state": "nominal",
                "reason": "",
            },
            "transport": {
                "server_ready": True,
                "active_yws_connections": 1,
            },
            "channel_contract": {
                "recovery_model": "snapshot_plus_diff",
            },
            "selected_webspace": {
                "webspace_id": "desktop",
                "rebuild": {
                    "status": "running",
                    "pending": True,
                    "scenario_id": "prompt_engineer_scenario",
                    "materialization": {
                        "ready": False,
                        "readiness_state": "pending_structure",
                        "current_scenario": "prompt_engineer_scenario",
                        "missing_branches": [
                            "ui.application",
                            "data.catalog.apps",
                        ],
                    },
                },
                "gateway_room": {
                    "ready": True,
                    "last_open_at": 1778055332.0,
                },
            },
            "webspaces": {
                "desktop": {
                    "replay_window_entries": 2,
                    "replay_window_limit": 32,
                },
            },
        }
    )

    assert snapshot["transport_state"] == "attached"
    assert snapshot["first_sync_state"] == "complete"
    assert snapshot["semantic_state"] == "ready"
    assert snapshot["freshness_state"] == "fresh"
    assert snapshot["materialization"]["transition_expected"] is True
    assert snapshot["materialization"]["readiness_state"] == "pending_structure"
    assert snapshot["semantic_health"]["materialization_seed"]["state"] == "staging"
    assert snapshot["semantic_health"]["materialization_seed"]["stale"] is False
    assert not any(str(item).startswith("missing_branch:") for item in snapshot["blockers"])


def test_state_sync_marks_ready_room_degraded_when_browser_transport_has_no_live_channel() -> None:
    snapshot = _state_sync_snapshot(
        {
            "available": True,
            "selected_webspace_id": "desktop",
            "assessment": {
                "state": "degraded",
                "reason": "browser_yjs_no_active_session_after_recent_activity",
            },
            "transport": {
                "server_ready": True,
                "active_yws_connections": 0,
                "webrtc_open_yjs_channels": 0,
            },
            "channel_contract": {
                "recovery_model": "snapshot_plus_diff",
            },
            "selected_webspace": {
                "webspace_id": "desktop",
                "rebuild": {
                    "finished_at": 1778055331.0,
                    "materialization": {
                        "ready": True,
                        "readiness_state": "ready",
                        "missing_branches": [],
                    },
                },
                "gateway_room": {
                    "ready": True,
                    "last_open_at": 1778055332.0,
                    "last_bootstrap_finished_at": 1778055331.0,
                },
            },
            "webspaces": {
                "desktop": {
                    "replay_window_entries": 21,
                    "replay_window_limit": 32,
                },
            },
        }
    )

    assert snapshot["transport_state"] == "degraded"
    assert snapshot["first_sync_state"] == "timeout"
    assert snapshot["semantic_state"] == "degraded"
    assert snapshot["blockers"] == ["browser_yjs_no_active_session_after_recent_activity"]


def test_state_sync_uses_gateway_effective_branches_when_rebuild_cache_missing() -> None:
    snapshot = _state_sync_snapshot(
        {
            "available": True,
            "selected_webspace_id": "desktop",
            "assessment": {
                "state": "nominal",
                "reason": "bounded_sync_runtime_observed",
            },
            "transport": {
                "server_ready": True,
            },
            "channel_contract": {
                "recovery_model": "snapshot_plus_diff",
            },
            "selected_webspace": {
                "webspace_id": "desktop",
                "rebuild": {
                    "status": "idle",
                    "materialization": {},
                },
                "gateway_room": {
                    "ready": True,
                    "last_open_at": 1778055332.0,
                    "last_bootstrap_finished_at": 1778055331.0,
                    "effective_branches": {
                        "ready": True,
                        "mode": "cached",
                    },
                },
            },
            "webspaces": {
                "desktop": {
                    "replay_window_entries": 21,
                    "replay_window_limit": 32,
                },
            },
        }
    )

    assert snapshot["transport_state"] == "attached"
    assert snapshot["first_sync_state"] == "complete"
    assert snapshot["semantic_state"] == "ready"
    assert snapshot["freshness_state"] == "fresh"
    assert snapshot["last_materialization_at"] == 1778055331.0
    assert snapshot["blockers"] == ["bounded_sync_runtime_observed"]


def test_replay_pressure_compaction_request_schedules_background_task(monkeypatch) -> None:
    async def _run() -> None:
        calls: list[tuple[str, dict[str, object]]] = []

        class _Store:
            async def request_runtime_compaction(self, **kwargs):
                calls.append(("desktop", dict(kwargs)))
                return True

        monkeypatch.setenv("ADAOS_YSTORE_AUTOCOMPACT_REPLAY_PRESSURE_QUIET_SEC", "0.25")
        monkeypatch.setitem(
            sys.modules,
            "adaos.services.yjs.store",
            SimpleNamespace(get_ystore_for_webspace=lambda webspace_id: _Store()),
        )

        requested = _request_yjs_replay_pressure_compaction(
            "desktop",
            {
                "runtime_compaction_eligible": True,
                "replay_window_entries": 32,
                "replay_window_limit": 32,
            },
            assessment_state="pressure",
            reasons=["bounded_replay_window_near_limit"],
        )

        assert requested is True
        await asyncio.sleep(0)
        assert calls == [
            (
                "desktop",
                {
                    "reason": "replay_pressure",
                    "min_quiet_sec": 0.25,
                },
            )
        ]

    asyncio.run(_run())


def test_replay_pressure_compaction_request_runs_without_event_loop(monkeypatch) -> None:
    done = threading.Event()
    calls: list[tuple[str, dict[str, object]]] = []

    class _Store:
        async def request_runtime_compaction(self, **kwargs):
            calls.append(("desktop", dict(kwargs)))
            done.set()
            return True

    monkeypatch.setenv("ADAOS_YSTORE_AUTOCOMPACT_REPLAY_PRESSURE_QUIET_SEC", "0.25")
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.yjs.store",
        SimpleNamespace(get_ystore_for_webspace=lambda webspace_id: _Store()),
    )

    requested = _request_yjs_replay_pressure_compaction(
        "desktop",
        {
            "runtime_compaction_eligible": True,
            "replay_window_entries": 32,
            "replay_window_limit": 32,
            "last_write_ago_s": 10.0,
            "auto_backup_inflight": False,
        },
        assessment_state="pressure",
        reasons=["bounded_replay_window_near_limit"],
    )

    assert requested is True
    assert done.wait(timeout=2.0)
    assert calls == [
        (
            "desktop",
            {
                "reason": "replay_pressure",
                "min_quiet_sec": 0.25,
            },
        )
    ]


def test_replay_pressure_compaction_request_respects_snapshot_quiet_gate(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_YSTORE_AUTOCOMPACT_REPLAY_PRESSURE_QUIET_SEC", "2.0")

    requested = _request_yjs_replay_pressure_compaction(
        "desktop",
        {
            "runtime_compaction_eligible": True,
            "replay_window_entries": 32,
            "replay_window_limit": 32,
            "last_write_ago_s": 0.25,
            "auto_backup_inflight": False,
        },
        assessment_state="pressure",
        reasons=["bounded_replay_window_near_limit"],
    )

    assert requested is False


def test_node_members_endpoint_returns_hub_member_connection_state(monkeypatch) -> None:
    from adaos.apps.api.node_api import require_token, router

    monkeypatch.setattr(
        "adaos.apps.api.node_api.load_config",
        lambda: SimpleNamespace(node_id="hub-1", subnet_id="sn_1", role="hub", node_names=[]),
    )
    monkeypatch.setattr("adaos.apps.api.node_api.route_info", lambda role: ("hub", None))
    def full_snapshot_forbidden(*args, **kwargs):
        pytest.fail("member inventory must not render full reliability/incident evidence")
    monkeypatch.setattr("adaos.services.reliability.reliability_snapshot", full_snapshot_forbidden)
    monkeypatch.setattr(
        "adaos.apps.api.node_api.hub_member_connection_state_snapshot",
        lambda **kwargs: {
            "assessment": {"state": "nominal", "reason": "linked"},
            "member_total": 1,
            "known_total": 1,
        },
    )

    app = FastAPI()
    app.dependency_overrides[require_token] = lambda: True
    app.include_router(router, prefix="/api/node")
    client = TestClient(app)

    response = client.get("/api/node/members")

    assert response.status_code == 200
    payload = response.json()
    assert payload["ok"] is True
    assert payload["hub_member_connection_state"]["member_total"] == 1
    assert payload["hub_member_connection_state"]["assessment"]["state"] == "nominal"


def test_reliability_snapshot_times_out_slow_sync_and_media_sections(monkeypatch) -> None:
    _reset_state()

    def _slow_sync(*, role: str, webspace_id: str | None = None):
        import time as _time

        _time.sleep(0.2)
        return {"available": True, "assessment": {"state": "nominal", "reason": "ok"}}

    def _slow_media(*, role: str, route_mode: str | None, connected_to_hub: bool | None):
        import time as _time

        _time.sleep(0.2)
        return {"available": True, "assessment": {"state": "nominal", "reason": "ok"}}

    monkeypatch.setattr("adaos.services.reliability.yjs_sync_runtime_snapshot", _slow_sync)
    monkeypatch.setattr("adaos.services.reliability.media_plane_runtime_snapshot", _slow_media)
    monkeypatch.setenv("ADAOS_RELIABILITY_RUNTIME_SECTION_TIMEOUT_SEC", "0.05")

    snapshot = reliability_snapshot(
        node_id="node-1",
        subnet_id="sn_1",
        role="hub",
        local_ready=True,
        node_state="ready",
        draining=False,
        route_mode="hub",
        connected_to_hub=None,
    )

    assert snapshot["runtime"]["sync_runtime"]["available"] is False
    assert snapshot["runtime"]["sync_runtime"]["_timed_out"] is True
    assert snapshot["runtime"]["sync_runtime"]["assessment"]["state"] == "unknown"
    assert snapshot["runtime"]["sync_runtime"]["readiness_impact"] == "none"
    assert snapshot["runtime"]["state_sync"]["diagnostic_status"] == "timed_out"
    assert snapshot["runtime"]["state_sync"]["transport_state"] == "unknown"
    assert snapshot["runtime"]["state_sync"]["semantic_state"] == "unknown"
    assert snapshot["runtime"]["media_runtime"]["available"] is False
    assert snapshot["runtime"]["media_runtime"]["_timed_out"] is True


def test_node_reliability_cli_prints_runtime_summary(monkeypatch) -> None:
    node_cli = importlib.import_module("adaos.apps.cli.commands.node")
    monkeypatch.setattr(node_cli, "load_config", lambda: SimpleNamespace(token="dev-token", role="hub", hub_url=None))
    monkeypatch.setattr(
        node_cli,
        "_control_get_json",
        lambda **kwargs: (
            200,
            {
                "node": {"node_id": "node-1", "role": "hub", "ready": True, "node_state": "ready"},
                "runtime": {
                    "readiness_tree": {
                        "hub_local_core": {"status": "ready"},
                        "root_control": {"status": "ready"},
                        "route": {"status": "degraded"},
                        "sync": {"status": "ready"},
                        "media": {"status": "unknown"},
                        "integration": {
                            "telegram": {"status": "ready"},
                            "github": {"status": "degraded"},
                            "llm": {"status": "unknown"},
                        },
                    },
                    "channel_diagnostics": {
                        "root_control": {
                            "stability": {"state": "flapping", "score": 62},
                            "recent_non_ready_transitions_5m": 2,
                            "recent_incidents_5m": 4,
                            "recent_impacting_incidents_5m": 1,
                        },
                        "route": {
                            "stability": {"state": "degraded", "score": 71},
                            "recent_non_ready_transitions_5m": 1,
                            "recent_incidents_5m": 7,
                            "recent_impacting_incidents_5m": 2,
                        },
                    },
                    "degraded_matrix": {
                        "new_root_backed_member_admission": {"allowed": True},
                        "root_routed_browser_proxy": {"allowed": False},
                        "telegram_action_completion": {"allowed": True},
                        "github_action_completion": {"allowed": False},
                        "llm_action_completion": {"allowed": False},
                        "core_update_coordination_via_root": {"allowed": True},
                    },
                    "connectivity": {
                        "required_upstream_link": {
                            "kind": "hub_root",
                            "transport_state": "ready",
                            "transition_state": "ready",
                            "planned_transition": {"active": False, "reason": None},
                            "served_by": "supervisor",
                        },
                        "browser_control_route": {
                            "kind": "browser_control_route",
                            "transport_state": "degraded",
                            "transition_state": "reconnecting",
                            "planned_transition": {"active": False, "reason": "flapping"},
                            "served_by": "runtime",
                        },
                    },
                    "state_sync": {
                        "webspace_id": "desktop",
                        "transport_state": "attached",
                        "first_sync_state": "complete",
                        "semantic_state": "degraded",
                        "freshness_state": "aging",
                        "replay": {"mode": "snapshot_plus_diff", "cursor": "3/32"},
                        "fallback_mode": "off",
                        "blockers": ["bounded_replay_window_near_limit"],
                    },
                    "yjs_pressure": {
                        "webspace_id": "desktop",
                        "owner": "_by_owner/skill_infrastate_skill",
                        "observed_state": "high",
                        "policy_state": "warn",
                        "recent_bytes": 65536,
                        "recent_writes": 2,
                        "peak_bps": 65536.0,
                        "peak_wps": 2.0,
                        "reason": "write_amplification",
                        "throttled_total": 3,
                        "blocked_total": 1,
                        "last_policy_state": "block",
                        "last_reason": "write_amplification_blocked",
                        "last_path": "data/infrastate",
                    },
                    "yjs_projection_guard": {
                        "schema": "adaos.yjs_projection_guard.v1",
                        "available": True,
                        "enabled": True,
                        "webspace_id": "desktop",
                        "total": 1,
                        "totals": {"guarded": 1},
                        "items": [
                            {
                                "owner": "skill:mediaserver",
                                "scope": "mediaserver",
                                "slot": "library",
                                "path": "data/nodes/hub-1/media/library",
                                "root": "data",
                                "reason": "yjs_projection_payload_budget_exceeded",
                                "payload_bytes": 409600,
                                "update_bytes": 88900,
                                "amplification_ratio": 12.5,
                                "degraded_bytes": 1536,
                                "max_payload_bytes": 262144,
                                "max_items": 1000,
                                "max_list_items": 1520,
                                "max_list_path": "items",
                                "list_item_total": 1520,
                                "guarded_total": 1,
                                "recovery": {
                                    "action": "ystore_runtime_compaction",
                                    "requested": True,
                                    "mode": "inline_after_detached_write",
                                    "reason": "projection_write_amplification",
                                    "deferred_until": "detached_writer_flush_complete",
                                },
                            }
                        ],
                        "recovery": {
                            "total": 1,
                            "requested_total": 1,
                            "inline_total": 1,
                            "background_total": 0,
                            "disabled_total": 0,
                            "items": [],
                            "ystore": {
                                "runtime_compaction_eligible": True,
                                "replay_window_bytes": 57344,
                                "last_auto_backup_reason": "projection_write_amplification",
                            },
                        },
                        "builder_repair_packets": [
                            {
                                "schema": "adaos.llm_builder.yjs_projection_repair.v1",
                                "skill": "mediaserver",
                                "slot": "library",
                                "evidence": {
                                    "update_bytes": 88900,
                                    "amplification_ratio": 12.5,
                                },
                                "recommended_actions": [
                                    "keep_yjs_projection_constant_size_summary",
                                    "move_rows_logs_and_large_artifacts_to_bounded_routes",
                                ],
                            }
                        ],
                    },
                    "webio_stream_guard": {
                        "available": True,
                        "webspace_id": "desktop",
                        "items": [
                            {
                                "receiver": "infrastate.realtime",
                                "owner": "skill:infrastate_skill",
                                "surface": "widget:realtime",
                                "attempted_total": 6,
                                "published_total": 3,
                                "suppressed_total": 2,
                                "throttled_total": 1,
                                "declared_max_payload_bytes": 4096,
                                "last_reason": "browser_stream_payload_pressure",
                            }
                        ],
                        "total": 1,
                        "totals": {
                            "attempted": 6,
                            "published": 3,
                            "suppressed": 2,
                            "throttled": 1,
                            "published_fanout": 3,
                        },
                    },
                    "eventbus_backlog": {
                        "available": True,
                        "pending_tasks": 1,
                        "pending_peak": 3,
                        "bounded_queue_total": 2,
                        "bounded_queue_peak": 4,
                        "bounded_active_workers": 1,
                        "top_webio_stream_controls": [
                            {
                                "event_type": "webio.stream.snapshot.requested",
                                "webspace_id": "desktop",
                                "target_node_id": "node-1",
                                "receiver": "infrastate.realtime",
                                "source": "events_ws",
                                "incoming_total": 11,
                                "queued_total": 7,
                                "superseded_total": 4,
                                "dropped_total": 0,
                            }
                        ],
                    },
                },
            },
        ),
    )

    result = CliRunner().invoke(node_cli.app, ["reliability"])

    assert result.exit_code == 0
    assert "root_control: ready" in result.output
    assert "integration.telegram: ready" in result.output
    assert "diag.root_control: flapping score=62 recent_non_ready_5m=2" in result.output
    assert "incidents_5m=4 impacting_5m=1" in result.output
    assert "root_routed_browser_proxy: blocked" in result.output
    assert "connectivity.required_upstream_link: kind=hub_root transport=ready transition=ready" in result.output
    assert "state_sync: webspace=desktop transport=attached first_sync=complete semantic=degraded freshness=aging" in result.output
    assert "yjs_pressure: webspace=desktop owner=_by_owner/skill_infrastate_skill state=high policy=warn" in result.output
    assert "throttled=3 blocked=1" in result.output
    assert "yjs_pressure.last: policy=block reason=write_amplification_blocked path=data/infrastate" in result.output
    assert "yjs_projection_guard: webspace=desktop enabled=yes total=1 guarded=1" in result.output
    assert "yjs_projection_guard.top: owner=skill:mediaserver slot=library path=data/nodes/hub-1/media/library" in result.output
    assert "payload=409600 update=88900 ratio=12.5 degraded=1536 max_payload=262144 max_items=1000 max_list=1520" in result.output
    assert "recovery=inline_after_detached_write" in result.output
    assert "yjs_projection_guard.recovery: requested=1 inline=1 background=0 disabled=0 ystore_replay_bytes=57344 eligible=yes last_auto=projection_write_amplification" in result.output
    assert "yjs_projection_guard.repair.top: skill=mediaserver slot=library update=88900 ratio=12.5 action=keep_yjs_projection_constant_size_summary" in result.output
    assert "webio_stream_guard: webspace=desktop total=1 attempted=6 published=3 suppressed=2 throttled=1 fanout=3" in result.output
    assert "webio_stream_guard.top: receiver=infrastate.realtime owner=skill:infrastate_skill" in result.output
    assert "eventbus: pending=1 bounded_queue=2 peak=4 active=1" in result.output
    assert "eventbus.webio_control.top: type=webio.stream.snapshot.requested receiver=infrastate.realtime" in result.output


def test_node_reliability_metrics_cli_prints_acceptance_summary(monkeypatch) -> None:
    node_cli = importlib.import_module("adaos.apps.cli.commands.node")
    seen_paths: list[str] = []
    monkeypatch.setattr(node_cli, "load_config", lambda: SimpleNamespace(token="dev-token", role="hub", hub_url=None))

    def _fake_get_json(**kwargs):
        seen_paths.append(kwargs["path"])
        return (
            200,
            {
                "ok": True,
                "metrics": {
                    "total": {
                        "response_total": 8,
                        "not_modified_total": 5,
                        "body_bytes_total": 2048,
                    },
                    "modes": {
                        "thin": {
                            "response_total": 6,
                            "not_modified_total": 5,
                            "body_bytes_total": 512,
                            "last_status_code": 304,
                            "last_body_bytes": 0,
                            "last_cache_hit": True,
                        }
                    },
                    "acceptance": {
                        "webspace_id": "desktop",
                        "receiver": "infrastate.realtime",
                        "owner": None,
                        "status_registry": {
                            "available": True,
                            "diagnostics": {
                                "card_count": 4,
                                "publish_total": 9,
                                "changed_total": 3,
                                "unchanged_total": 6,
                                "stale_count": 0,
                                "oversized_card_total": 0,
                                "max_card_bytes_observed": 1024,
                            },
                        },
                        "yjs_guard": {
                            "available": True,
                            "webspace_id": "desktop",
                            "owner": "skill:infrastate_skill",
                            "attempted": 9,
                            "allowed": 6,
                            "blocked": 2,
                            "throttled": 1,
                            "quarantined": True,
                            "quarantine_total": 1,
                            "quarantine_denied_total": 3,
                            "quarantine_remaining_s": 120.25,
                            "quarantine_reason": "write_amplification_blocked",
                            "quarantine_path": "event/subnet.member.link.up",
                            "quarantine_tool": "infrastate_skill:subscribe:subnet.member.link.up",
                            "last_policy_state": "block",
                        },
                        "stream_guard": {
                            "available": True,
                            "total": 1,
                            "totals": {
                                "attempted": 7,
                                "published": 4,
                                "suppressed": 2,
                                "throttled": 1,
                                "published_fanout": 8,
                            },
                        },
                        "stream_controls": {
                            "available": True,
                            "pending_tasks": 1,
                            "bounded_queue_total": 2,
                            "totals": {
                                "snapshot_requested": 5,
                                "queued": 3,
                                "coalesced": 2,
                                "dropped": 0,
                            },
                        },
                        "stream_receivers": [
                            {
                                "webspace_id": "desktop",
                                "receiver": "infrastate.realtime",
                                "owner": "skill:infrastate_skill",
                                "attempted": 7,
                                "published": 4,
                                "suppressed": 2,
                                "published_fanout": 8,
                                "snapshot_requested": 5,
                                "coalesced": 2,
                                "dropped": 0,
                            }
                        ],
                    },
                },
            },
        )

    monkeypatch.setattr(node_cli, "_control_get_json", _fake_get_json)

    result = CliRunner().invoke(
        node_cli.app,
        ["reliability-metrics", "--webspace", "desktop", "--receiver", "infrastate.realtime"],
    )

    assert result.exit_code == 0
    assert "webspace_id=desktop" in seen_paths[0]
    assert "receiver=infrastate.realtime" in seen_paths[0]
    assert "summary_metrics: responses=8 not_modified=5 bytes=2048" in result.output
    assert "summary_metrics.thin: responses=6 not_modified=5 bytes=512 last_status=304" in result.output
    assert "acceptance.status_registry: available=yes cards=4 published=9 changed=3 unchanged=6" in result.output
    assert "acceptance.yjs_guard: available=yes webspace=desktop owner=skill:infrastate_skill attempted=9" in result.output
    assert "acceptance.yjs_guard.last: policy=block reason=write_amplification_blocked path=event/subnet.member.link.up" in result.output
    assert "acceptance.stream_guard: available=yes total=1 attempted=7 published=4 suppressed=2" in result.output
    assert "acceptance.stream_controls: available=yes pending=1 bounded_queue=2 snapshot_requested=5" in result.output
    assert "acceptance.receiver.1: webspace=desktop receiver=infrastate.realtime owner=skill:infrastate_skill" in result.output


def test_node_reliability_cli_prints_sidecar_scope_and_sync_owner(monkeypatch) -> None:
    node_cli = importlib.import_module("adaos.apps.cli.commands.node")
    monkeypatch.setattr(node_cli, "load_config", lambda: SimpleNamespace(token="dev-token", role="hub", hub_url=None))
    monkeypatch.setattr(
        node_cli,
        "_control_get_json",
        lambda **kwargs: (
            200,
            {
                "node": {"node_id": "node-1", "role": "hub", "ready": True, "node_state": "ready"},
                "runtime": {
                    "signals": {
                        "event_loop": {
                            "status": "blocked",
                            "last_lag_ms": 301.234,
                            "max_lag_ms": 750.0,
                            "breach_total": 2,
                            "threshold_ms": 250.0,
                            "last_breach_ago_s": 1.5,
                        },
                    },
                    "readiness_tree": {},
                    "sidecar_runtime": {
                        "phase": "nats_transport_sidecar",
                        "enabled": True,
                        "status": "ready",
                        "transport_owner": "sidecar",
                        "lifecycle_manager": "supervisor",
                        "local_listener_state": "ready",
                        "remote_session_state": "ready",
                        "control_ready": "ready",
                        "route_ready": "not_owned",
                        "transport_ready": True,
                        "local_url": "nats://127.0.0.1:7422",
                        "diag_age_s": 1.5,
                        "transport_provenance": {
                            "remote_connect_total": 2,
                            "remote_connect_fail_total": 0,
                            "superseded_total": 0,
                        },
                        "process": {"listener_pid": 12345},
                        "scope": {
                            "planned_next_boundaries": ["browser_events_ws", "browser_yjs_ws"],
                        },
                        "continuity_contract": {
                            "required": False,
                            "current_support": "planned",
                            "hub_runtime_update": "preserve_sidecar",
                        },
                        "progress": {
                            "target": "first_browser_realtime_tunnel",
                            "state": "in_progress",
                            "completed_milestones": 2,
                            "milestone_total": 4,
                            "percent": 50,
                            "current_milestone": "browser_events_ws_handoff",
                            "next_blocker": "browser route websocket still terminates in the runtime FastAPI app",
                        },
                        "route_tunnel_contract": {
                            "current_support": "planned",
                            "ownership_boundary": "transport_only",
                            "ws": {
                                "current_owner": "runtime",
                                "planned_owner": "sidecar",
                                "delegation_mode": "not_implemented",
                                "blockers": ["browser route websocket still terminates in the runtime FastAPI app"],
                            },
                            "yws": {
                                "current_owner": "sidecar",
                                "planned_owner": "sidecar",
                                "delegation_mode": "sidecar_tunnel",
                                "handoff_ready": True,
                                "blockers": [],
                            },
                        },
                    },
                    "supervisor_runtime": {
                        "available": True,
                        "source": "supervisor.public_update_status",
                        "status": {
                            "action": "update",
                            "state": "countdown",
                            "phase": "scheduled",
                        },
                        "attempt": {
                            "action": "update",
                            "state": "planned",
                        },
                        "runtime": {
                            "transition_mode": "warm_switch",
                            "candidate_runtime_state": "ready",
                            "warm_switch_reason": "warm switch admitted",
                            "runtime_self_heal": {
                                "last_decision": {
                                    "reason": "supervisor.runtime.api_unready",
                                    "timeout_sec": 60.0,
                                    "pre_restart_evidence": {
                                        "pid": 32123,
                                        "evidence_path": "/root/.adaos/state/supervisor/evidence/self-heal.json",
                                        "process": {
                                            "state": "D (disk sleep)",
                                            "wchan": "jbd2_log_wait_commit",
                                        },
                                    },
                                },
                                "last_evidence": {
                                    "pid": 32123,
                                    "evidence_path": "/root/.adaos/state/supervisor/evidence/self-heal.json",
                                    "process": {
                                        "state": "D (disk sleep)",
                                        "wchan": "jbd2_log_wait_commit",
                                    },
                                },
                            },
                        },
                        "_served_by": "supervisor_fallback",
                        "browser_safe_surface": {
                            "state": "ready",
                            "ready": True,
                            "carried_by_reliability": True,
                            "transition_state": "countdown",
                            "transition_phase": "scheduled",
                            "transition_mode_visible": True,
                            "candidate_runtime_visible": True,
                            "warm_switch_visible": True,
                            "blockers": [],
                        },
                        "required_upstream_link": {
                            "kind": "member_hub",
                            "owner": "supervisor",
                            "state": "ready",
                            "ready": True,
                            "desired_state": "connected",
                            "current_owner": "runtime",
                            "planned_owner": "runtime",
                            "future_owner": "sidecar",
                            "continuity_mode": "runtime_bound",
                            "reconnect_total": 2,
                            "served_by": "supervisor_fallback",
                            "blockers": [],
                        },
                    },
                    "sync_runtime": {
                        "assessment": {"state": "nominal"},
                        "channel_contract": {
                            "channel_type": "sync_channel",
                            "recovery_model": "snapshot_plus_diff",
                            "replay_window": "bounded",
                            "awareness_semantics": "ephemeral",
                            "browser_local_persistence": "optional_indexeddb",
                            "completed_for_scope": True,
                        },
                        "webspace_total": 1,
                        "active_webspace_total": 1,
                        "compacted_webspace_total": 0,
                        "compaction_eligible_webspace_total": 1,
                        "update_log_total": 3,
                        "replay_window_total": 2,
                        "replay_window_byte_total": 512,
                        "webspaces": {
                            "default": {
                                "log_mode": "snapshot_plus_diff",
                                "update_log_entries": 3,
                                "max_update_log_entries": 128,
                            }
                        },
                        "transport": {
                            "active_yws_connections": 2,
                            "room_total": 1,
                            "room_cold_open_total": 2,
                            "room_reuse_total": 3,
                            "room_single_pass_bootstrap_total": 2,
                            "storm_detected": False,
                            "owner": "runtime",
                            "planned_owner": "sidecar",
                            "recent_open_10s": 1,
                            "reload_recent_60s": 4,
                            "reload_command_total": 5,
                            "reload_duplicate_total": 3,
                            "reset_recent_60s": 2,
                            "reset_command_total": 4,
                            "reset_duplicate_total": 1,
                            "last_reload_client": "http:/api/node/yjs/webspaces/default/reload:127.0.0.1:53301",
                            "last_reload_webspace_id": "default",
                            "last_reload_age_s": 1.25,
                            "last_reload_duplicate_recent": True,
                            "last_reload_fingerprint": "abc123def456",
                            "last_reset_client": "events_ws:127.0.0.1:54421",
                            "last_reset_webspace_id": "default",
                            "last_reset_age_s": 0.75,
                            "last_reset_duplicate_recent": False,
                            "last_reset_fingerprint": "rst123def456",
                        },
                        "ownership_boundaries": {
                            "state": "explicit",
                            "selector": {
                                "owner": "shared",
                                "current_scenario": "web_desktop",
                                "home_scenario": "web_desktop",
                            },
                            "effective_projection": {
                                "owner": "runtime",
                                "ready": True,
                                "readiness_state": "ready",
                            },
                            "compatibility_caches": {
                                "owner": "runtime",
                                "mode": "fallback_cache",
                            },
                            "transport_session": {
                                "owner": "runtime",
                                "planned_owner": "sidecar",
                            },
                        },
                    },
                    "event_model_phase0_communication": {
                        "state": "in_progress",
                        "ready": False,
                        "tracked_tasks": [
                            "phase0.node_browser_ready",
                            "phase0.runtime_comm_ready",
                        ],
                        "completed_task_total": 1,
                        "task_total": 2,
                        "remaining_tasks": ["phase0.runtime_comm_ready"],
                        "tasks": {
                            "phase0.node_browser_ready": {
                                "id": "phase0.node_browser_ready",
                                "status": "done",
                                "pending_reasons": [],
                                "evidence": {
                                    "yjs_sync_channel_ready": True,
                                    "browser_yjs_ws_handoff": {
                                        "state": "ready",
                                        "owner": "sidecar",
                                        "planned_owner": "sidecar",
                                        "blocker": None,
                                    },
                                },
                            },
                            "phase0.runtime_comm_ready": {
                                "id": "phase0.runtime_comm_ready",
                                "status": "in_progress",
                                "pending_reasons": [
                                    "browser route websocket still terminates in the runtime FastAPI app",
                                ],
                                "evidence": {
                                    "hub_root_class_a": {
                                        "state": "complete",
                                        "covered_flows": 6,
                                        "total_flows": 6,
                                    },
                                    "browser_events_ws_handoff": {
                                        "state": "planned",
                                        "owner": "runtime",
                                        "planned_owner": "sidecar",
                                    },
                                    "browser_yjs_ws_handoff": {
                                        "state": "ready",
                                        "owner": "sidecar",
                                        "planned_owner": "sidecar",
                                    },
                                    "sidecar_continuity": {
                                        "state": "planned",
                                        "required": False,
                                        "hub_runtime_update": "preserve_sidecar",
                                    },
                                    "browser_safe_supervisor_continuity": {
                                        "state": "ready",
                                        "routed_browser_proxy": {
                                            "state": "ready",
                                            "source": "supervisor_public_status",
                                        },
                                    },
                                },
                            },
                        },
                    },
                    "media_runtime": {
                        "assessment": {"state": "nominal"},
                        "counts": {
                            "file_total": 0,
                            "total_bytes": 0,
                            "live_peer_total": 1,
                            "live_connected_peers": 1,
                        },
                        "paths": {
                            "direct_local_http": {"ready": True},
                            "root_routed_http": {"ready": True, "playback": "full"},
                            "webrtc_tracks": {"ready": True},
                        },
                        "transport": {
                            "control_readiness_impact": "none",
                        },
                        "update_guard": {
                            "live_session_present": True,
                            "criticality": "member_live_media",
                            "member_runtime_update": "defer",
                            "hub_runtime_update": "preserve_sidecar",
                            "current_support": "planned",
                            "observed_live_topology": "member_browser_direct",
                        },
                    },
                },
            },
        ),
    )

    result = CliRunner().invoke(node_cli.app, ["reliability"])

    assert result.exit_code == 0
    assert "owner=sidecar manager=supervisor" in result.output
    assert "runtime.event_loop: status=blocked last_lag_ms=301.234 max_lag_ms=750.0 breaches=2 threshold_ms=250.0 last_breach_ago_s=1.5" in result.output
    assert "continuity=planned:preserve_sidecar" in result.output
    assert "next=browser_events_ws,browser_yjs_ws" in result.output
    assert "sidecar.progress: target=first_browser_realtime_tunnel state=in_progress done=2/4 percent=50 current=browser_events_ws_handoff" in result.output
    assert "sidecar.progress.blocker: browser route websocket still terminates in the runtime FastAPI app" in result.output
    assert "sidecar.route_tunnel: support=planned boundary=transport_only" in result.output
    assert "ws=runtime->sidecar:not_implemented" in result.output
    assert "yws=sidecar->sidecar:sidecar_tunnel" in result.output
    assert "status=ready session=-" in result.output
    assert "sidecar.route_tunnel.ws_blocker: browser route websocket still terminates in the runtime FastAPI app" in result.output
    assert "sidecar.route_tunnel.yws_blocker" not in result.output
    assert "eligible=1" in result.output
    assert "replay=2/512B" in result.output
    assert "reloads=4/5 dup=3 resets=2/4 rdup=1" in result.output
    assert "sync_runtime.reload_last: client=http:/api/node/yjs/webspaces/default/reload:127.0.0.1:53301" in result.output
    assert "sync_runtime.reset_last: client=events_ws:127.0.0.1:54421" in result.output
    assert "sync_runtime.contract: type=sync_channel recovery=snapshot_plus_diff replay=bounded awareness=ephemeral persistence=optional_indexeddb done=yes" in result.output
    assert "sync_runtime.boundaries: selector=shared:web_desktop effective=runtime:ready compat=runtime:fallback_cache transport=runtime->sidecar" in result.output
    assert "rooms=1 opens=2/3 single=2 storm=no" in result.output
    assert "owner=runtime->sidecar" in result.output
    assert "event_model.phase0.communication: state=in_progress done=1/2 open=phase0.runtime_comm_ready" in result.output
    assert "event_model.phase0.node_browser_ready: status=done yjs=yes yws=ready owner=sidecar->sidecar" in result.output
    assert "event_model.phase0.runtime_comm_ready: status=in_progress class_a=complete:6/6 ws=planned yws=ready continuity=planned supervisor=ready route-supervisor=ready:supervisor_public_status" in result.output
    assert "event_model.phase0.runtime_comm_ready.blockers: browser route websocket still terminates in the runtime FastAPI app" in result.output
    assert "supervisor_runtime: available=True state=countdown phase=scheduled mode=warm_switch candidate=ready warm_switch=warm switch admitted surface=ready served_by=supervisor_fallback" in result.output
    assert "supervisor_runtime.self_heal: reason=supervisor.runtime.api_unready timeout=60.0 pid=32123 state=D (disk sleep) wchan=jbd2_log_wait_commit evidence=/root/.adaos/state/supervisor/evidence/self-heal.json" in result.output
    assert "supervisor_runtime.upstream_link: kind=member_hub owner=supervisor state=ready desired=connected current_owner=runtime planned_owner=sidecar continuity=handoff_planned support=planned handoff=planned restart_policy=runtime_reconnect ready=True reconnects=2 served_by=supervisor_fallback" in result.output
    assert "media.update_guard: live=yes" in result.output
    assert "member=defer hub=preserve_sidecar" in result.output


def test_node_reliability_cli_reports_timeout_detail(monkeypatch) -> None:
    node_cli = importlib.import_module("adaos.apps.cli.commands.node")
    monkeypatch.setattr(node_cli, "load_config", lambda: SimpleNamespace(token="dev-token", role="hub", hub_url=None))
    monkeypatch.setattr(
        node_cli,
        "_control_get_json",
        lambda **kwargs: (None, {"error": "timeout", "detail": "Read timed out"}),
    )

    result = CliRunner().invoke(node_cli.app, ["reliability"])

    assert result.exit_code == 2
    assert "timed out" in result.output


def test_node_reliability_cli_falls_back_to_supervisor_transition(monkeypatch) -> None:
    node_cli = importlib.import_module("adaos.apps.cli.commands.node")
    monkeypatch.setattr(node_cli, "load_config", lambda: SimpleNamespace(token="dev-token", role="hub", hub_url=None))

    calls: list[str] = []

    def _fake_get_json(**kwargs):
        calls.append(str(kwargs.get("path") or ""))
        if kwargs.get("path") == "/api/node/reliability":
            return None, {"error": "connection_error", "detail": "connection refused"}
        if kwargs.get("path") == "/api/supervisor/public/memory-status":
            return (
                200,
                {
                    "ok": True,
                    "memory": {
                        "current_profile_mode": "normal",
                        "profile_control_mode": "phase2_supervisor_restart",
                        "suspicion_state": "idle",
                        "sessions_total": 1,
                        "last_session": {
                            "session_id": "mem-001",
                            "session_state": "planned",
                            "profile_mode": "sampled_profile",
                            "publish_state": "local_only",
                        },
                    },
                },
            )
        return (
            200,
            {
                "ok": True,
                "status": {
                    "state": "succeeded",
                    "phase": "root_promoted",
                    "message": "root bootstrap files promoted from validated slot; restart adaos.service to activate",
                },
                "attempt": {"state": "awaiting_root_restart"},
                "runtime": {"active_slot": "A"},
            },
        )

    monkeypatch.setattr(node_cli, "_control_get_json", _fake_get_json)

    result = CliRunner().invoke(node_cli.app, ["reliability"])

    assert result.exit_code == 0
    assert "/api/node/reliability" in calls
    assert "/api/supervisor/public/update-status" in calls
    assert "/api/supervisor/public/memory-status" in calls
    assert "runtime_restarting_under_supervisor: yes" in result.output
    assert "supervisor.attempt: awaiting_root_restart" in result.output
    assert "supervisor.memory: mode=normal control=phase2_supervisor_restart suspicion=idle sessions=1" in result.output


def test_node_reliability_cli_falls_back_to_supervisor_runtime_candidate(monkeypatch) -> None:
    node_cli = importlib.import_module("adaos.apps.cli.commands.node")
    monkeypatch.setattr(node_cli, "load_config", lambda: SimpleNamespace(token="dev-token", role="hub", hub_url=None))
    monkeypatch.setattr(node_cli, "_resolve_node_control_base_url", lambda explicit=None: "http://127.0.0.1:8778")

    calls: list[tuple[str, str]] = []

    def _fake_get_json(**kwargs):
        control = str(kwargs.get("control") or "")
        path = str(kwargs.get("path") or "")
        calls.append((control, path))
        if path == "/api/supervisor/public/update-status":
            return (
                200,
                {
                    "ok": True,
                    "runtime": {
                        "runtime_url": "http://127.0.0.1:8777",
                        "candidate_runtime_url": "http://127.0.0.1:8778",
                    },
                },
            )
        if path == "/api/node/reliability" and control == "http://127.0.0.1:8778":
            return None, {"error": "connection_error", "detail": "connection refused"}
        if path == "/api/node/reliability" and control == "http://127.0.0.1:8777":
            return (
                200,
                {
                    "ok": True,
                    "node": {"node_id": "node-1", "role": "hub", "ready": True, "node_state": "ready"},
                    "runtime": {},
                },
            )
        return 404, {"detail": "unexpected"}

    monkeypatch.setattr(node_cli, "_control_get_json", _fake_get_json)

    result = CliRunner().invoke(node_cli.app, ["reliability"])

    assert result.exit_code == 0
    assert ("http://127.0.0.1:8778", "/api/node/reliability") in calls
    assert ("http://127.0.0.1:8776", "/api/supervisor/public/update-status") in calls
    assert ("http://127.0.0.1:8777", "/api/node/reliability") in calls
    assert "reliability.control: requested=http://127.0.0.1:8778 selected=http://127.0.0.1:8777 reason=supervisor_runtime_fallback" in result.output
