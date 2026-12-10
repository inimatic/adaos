from __future__ import annotations

import json
import asyncio
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from jsonschema import Draft202012Validator
import pytest

from adaos.services import realtime_ingress as ingress


def _entry(port: int) -> dict:
    return {
        "current_owner": "sidecar",
        "listener_ready": True,
        "handoff_ready": True,
        "delegation_mode": "local_ws_proxy",
        "listener": {"host": "127.0.0.1", "port": port, "url": "ignored"},
        "upstream": {"host": "127.0.0.1", "port": 8777},
    }


def _inputs() -> dict:
    return {
        "node_id": "node-1",
        "subnet_id": "sn_1",
        "runtime_pid": 100,
        "runtime_port": 8777,
        "enabled": True,
        "now": 1000.0,
        "runtime": {
            "runtime_instance_id": "rt-a",
            "transition_role": "active",
            "shared_state_write_authorized": True,
        },
        "expected_ports": {"ws": 7423, "yws": 7424},
        "record": {
            "ts": 999.0,
            "pid": 99,
            "local_client_pid": 100,
            "runtime_instance_id": "rt-a",
            "lifecycle_report": {"source_epoch": "epoch-1"},
            "route_tunnel_contract": {"ws": _entry(7423), "yws": _entry(7424)},
        },
    }


def test_discovery_is_node_bound_and_credential_free() -> None:
    value = ingress.build_local_realtime_ingress(**_inputs())
    assert value is not None
    schema_path = (
        Path(__file__).parents[1] / "src/adaos/abi/realtime.ingress.v1.schema.json"
    )
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(
        value
    )
    assert value["sidecar_epoch"] == "epoch-1"
    assert value["routes"]["ws"]["port"] == 7423
    assert value["routes"]["yws"]["port"] == 7424
    assert "ignored" not in json.dumps(value)


@pytest.mark.parametrize(
    "changed",
    [
        {"ts": 980.0},
        {"ts": 1001.0},
        {"pid": 100},
        {"local_client_pid": 101},
        {"runtime_instance_id": "rt-old"},
        {"transition_role": "candidate"},
        {"lifecycle_report": {}},
    ],
)
def test_stale_or_foreign_observation_cannot_select_new_listener(changed: dict) -> None:
    args = _inputs()
    args["record"].update(changed)
    value = ingress.build_local_realtime_ingress(**args)
    assert value and value["sidecar_epoch"] is None
    assert all(
        route["owner"] == "sidecar_proxy" and route["state"] == "waiting" and route["port"] is None
        for route in value["routes"].values()
    )
    schema_path = Path(__file__).parents[1] / "src/adaos/abi/realtime.ingress.v1.schema.json"
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(value)


def test_only_explicit_disablement_selects_runtime_ingress() -> None:
    args = _inputs()
    args["enabled"] = False
    value = ingress.build_local_realtime_ingress(**args)
    assert value and value["sidecar_epoch"] is None
    assert all(
        route == {"owner": "runtime", "state": "fallback", "reason": "sidecar_disabled", "port": None}
        for route in value["routes"].values()
    )
    schema_path = Path(__file__).parents[1] / "src/adaos/abi/realtime.ingress.v1.schema.json"
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(value)


@pytest.mark.parametrize(
    "changed", [{"host": "0.0.0.0"}, {"port": 9999}, {"port": "7423"}]
)
def test_route_validation_is_independent_and_rejects_unverified_listener(
    changed: dict,
) -> None:
    args = _inputs()
    args["record"]["route_tunnel_contract"]["ws"]["listener"].update(changed)
    value = ingress.build_local_realtime_ingress(**args)
    assert value and value["routes"]["ws"]["state"] == "waiting"
    assert value["routes"]["yws"]["owner"] == "sidecar_proxy"


def test_non_active_or_unfenced_runtime_cannot_publish_ingress() -> None:
    for changed in (
        {"transition_role": "candidate"},
        {"shared_state_write_authorized": False},
    ):
        args = _inputs()
        args["runtime"].update(changed)
        assert ingress.build_local_realtime_ingress(**args) is None


def test_upstream_must_match_current_runtime_port() -> None:
    args = _inputs()
    args["runtime_port"] = 8778
    args["record"]["route_tunnel_contract"]["yws"]["upstream"]["port"] = 8778
    value = ingress.build_local_realtime_ingress(**args)
    assert value and value["routes"]["ws"]["state"] == "waiting"
    assert value["routes"]["yws"]["port"] == 7424


def test_supervised_binding_does_not_require_an_active_nats_client() -> None:
    args = _inputs()
    args["supervised"] = True
    args["record"].update(
        local_client_pid=None,
        runtime_instance_id=None,
        transport_epoch="transport-2",
        runtime_binding={
            "source": "supervisor_active_runtime",
            "runtime_instance_id": "rt-a",
            "runtime_port": 8777,
            "transition_role": "active",
            "observed_at": 999.0,
        },
    )
    value = ingress.build_local_realtime_ingress(**args)
    assert value and value["sidecar_epoch"] == "transport-2"
    assert value["routes"]["ws"]["owner"] == "sidecar_proxy"
    args["record"]["runtime_binding"]["runtime_instance_id"] = "rt-other"
    value = ingress.build_local_realtime_ingress(**args)
    assert value and value["routes"]["ws"]["state"] == "waiting"


def test_supervised_ingress_never_lets_nats_readiness_override_writer_admission() -> None:
    args = _inputs()  # a valid, active local NATS client is present
    args["supervised"] = True
    assert ingress.build_local_realtime_ingress(**args)["routes"]["ws"]["state"] == "waiting"
    args["record"]["runtime_binding"] = {
        "source": "supervisor_active_runtime", "runtime_instance_id": "rt-a", "runtime_port": 8777,
        "transition_role": "active", "observed_at": 999.0,
    }
    assert ingress.build_local_realtime_ingress(**args)["routes"]["ws"]["state"] == "ready"
    args["record"]["runtime_binding_observation"] = {
        "route_admitted": False, "runtime_instance_id": "rt-a", "runtime_port": 8777,
        "authority_state": "last_verified", "serving_state": "recovering",
    }
    value = ingress.build_local_realtime_ingress(**args)
    assert value["sidecar_epoch"] is None
    assert all(route["state"] == "waiting" for route in value["routes"].values())


def test_supervisor_binding_requires_fresh_observation_and_actual_writer_role(
    tmp_path,
) -> None:
    from adaos.services.realtime_runtime_binding import read_active_binding

    path = tmp_path / "realtime-binding.json"
    record = {
        "schema": "adaos.realtime.active-binding.v1",
        "ready": True,
        "runtime_instance_id": "active-core",
        "transition_role": "active",
        "shared_state_write_authorized": True,
        "runtime_host": "127.0.0.1",
        "runtime_port": 8777,
        "observed_at": 1000.0,
    }
    path.write_text(json.dumps(record))
    assert read_active_binding(path, now=1002)["observed_at"] == 1000
    assert read_active_binding(path, now=1020) is None
    path.write_text(json.dumps({**record, "shared_state_write_authorized": False}))
    assert read_active_binding(path, now=1002) is None


@pytest.mark.anyio
async def test_discovery_requests_are_loopback_only(monkeypatch) -> None:
    calls = []

    def current(**kwargs):
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(ingress, "current_local_realtime_ingress", current)
    args = {"identity": {}, "runtime": {}}
    remote = SimpleNamespace(
        scope={"client": ("192.0.2.1", 123), "server": ("127.0.0.1", 8777)}
    )
    assert await ingress.discover_local_realtime_ingress(request=remote, **args) is None
    assert calls == []
    local = SimpleNamespace(
        scope={"client": ("127.0.0.1", 123), "server": ("127.0.0.1", 8777)}
    )
    assert await ingress.discover_local_realtime_ingress(request=local, **args) == {
        "ok": True
    }
    assert calls[0]["runtime_port"] == 8777


@pytest.mark.anyio
async def test_ingress_uses_fresh_cached_binding_without_default_executor(monkeypatch) -> None:
    from adaos.services import realtime_sidecar as sidecar

    args = _inputs()
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "0")
    record = {**args["record"], "ts": time.time(), "local_client_pid": os.getpid(), "pid": os.getpid() + 1}

    async def forbidden(*args, **kwargs):
        pytest.fail("discovery must not wait on the default executor")

    def cached(*, max_age_s, allow_sync_refresh):
        assert max_age_s == 1.0
        assert allow_sync_refresh is False
        return {"record": record}

    monkeypatch.setattr(asyncio, "to_thread", forbidden)
    monkeypatch.setattr(sidecar, "realtime_sidecar_enabled", lambda **_: True)
    monkeypatch.setattr(sidecar, "realtime_sidecar_diag_cache_snapshot", cached)
    monkeypatch.setattr(sidecar, "_route_tunnel_listener_port", lambda kind: args["expected_ports"][kind])
    request = SimpleNamespace(scope={"client": ("127.0.0.1", 123), "server": ("127.0.0.1", 8777)})
    value = await ingress.discover_local_realtime_ingress(
        request=request, identity={"node_id": "node-1", "subnet_id": "sn_1", "role": "hub"},
        runtime=args["runtime"],
    )
    assert value and value["routes"]["ws"]["port"] == 7423
    assert value["routes"]["yws"]["port"] == 7424


@pytest.mark.anyio
async def test_proactive_ingress_observation_is_independent_of_owner_demand(monkeypatch, tmp_path) -> None:
    from adaos.services import realtime_sidecar as sidecar

    args = _inputs()
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setattr(sidecar, "realtime_sidecar_enabled", lambda **_: True)
    monkeypatch.setattr(sidecar, "_route_tunnel_listener_port", lambda kind: args["expected_ports"][kind])
    diag_path = tmp_path / "realtime_sidecar.jsonl"
    monkeypatch.setattr(sidecar, "realtime_sidecar_diag_path", lambda: diag_path)
    record = {**args["record"], "ts": time.time(), "pid": os.getpid() + 1,
              "local_client_pid": None, "runtime_binding": {
                  "source": "supervisor_active_runtime", "runtime_instance_id": "rt-a",
                  "runtime_port": 8777, "transition_role": "active", "observed_at": time.time(),
              }}
    diag_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
    sidecar._reset_realtime_sidecar_diag_cache()
    refreshed = threading.Event()
    original = sidecar._complete_realtime_sidecar_diag_refresh
    owner = threading.get_ident()

    def completed(*a, **kw):
        assert threading.get_ident() != owner
        original(*a, **kw)
        refreshed.set()

    monkeypatch.setattr(sidecar, "_complete_realtime_sidecar_diag_refresh", completed)

    async def forbidden(*args, **kwargs):
        pytest.fail("discovery must not wait on the Core default executor")

    monkeypatch.setattr(asyncio, "to_thread", forbidden)
    monitor = sidecar.RealtimeSidecarDiagMonitor(enabled=lambda: True, interval_s=0.1)
    monitor.start()
    try:
        # Even a paused owner loop with no discovery requests gets fresh
        # evidence. Do not invoke the demand-cache function to prime it.
        assert refreshed.wait(timeout=2)
        request = SimpleNamespace(scope={"client": ("127.0.0.1", 123), "server": ("127.0.0.1", 8777)})
        identity = {"node_id": "node-1", "subnet_id": "sn_1", "role": "hub"}
        value = await ingress.discover_local_realtime_ingress(request=request, identity=identity, runtime=args["runtime"])
        assert value and all(route["state"] == "ready" for route in value["routes"].values())

        # Refreshing a stale file must not renew the underlying binding.
        record["runtime_binding"]["observed_at"] -= 20
        diag_path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        refreshed.clear()
        assert refreshed.wait(timeout=2)
        value = await ingress.discover_local_realtime_ingress(request=request, identity=identity, runtime=args["runtime"])
        assert value and all(route["state"] == "waiting" for route in value["routes"].values())
        assert value["sidecar_epoch"] is None
    finally:
        monitor.stop()
        monitor._thread.join(timeout=2)
        sidecar._reset_realtime_sidecar_diag_cache()


def test_cold_ingress_cache_schedules_refresh_without_synchronous_disk_read(monkeypatch) -> None:
    from adaos.services import realtime_sidecar as sidecar

    sidecar._reset_realtime_sidecar_diag_cache()
    scheduled = []
    monkeypatch.setattr(sidecar, "_schedule_realtime_sidecar_diag_refresh", lambda: scheduled.append(True))
    monkeypatch.setattr(sidecar, "_refresh_realtime_sidecar_diag_cache_sync", lambda: pytest.fail("synchronous discovery refresh"))
    monkeypatch.setattr(sidecar, "realtime_sidecar_enabled", lambda **_: True)
    try:
        value = ingress.current_local_realtime_ingress(
            identity={"node_id": "node-1", "subnet_id": "sn_1", "role": "hub"},
            runtime=_inputs()["runtime"], runtime_port=8777,
        )
        assert scheduled == [True]
        assert value and value["routes"]["ws"]["state"] == "waiting"
        assert value["sidecar_epoch"] is None
    finally:
        sidecar._reset_realtime_sidecar_diag_cache()
