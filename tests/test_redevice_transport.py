from __future__ import annotations

import sys
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from adaos.sdk.redevice import choose_endpoint, current_endpoint_records, endpoint_id, select_transport, with_local_content_route


def test_registry_refresh_is_deferred_and_coalesces_root_reads(monkeypatch) -> None:
    from adaos.sdk import redevice
    from adaos.services import agent_context

    entered, finish = Event(), Event()
    workers: list[Thread] = []
    requests, applied = [], []
    endpoints = [{"endpoint_id": "desktop-demo"}]

    def fetch(**options):
        requests.append(options)
        entered.set()
        if not finish.wait(5):
            raise RuntimeError("test fetch was not released")
        return {"remote": {"ok": True}, "endpoints": endpoints}

    def create_worker(**options):
        worker = Thread(**options)
        workers.append(worker)
        return worker

    monkeypatch.setattr(agent_context, "get_ctx", lambda: SimpleNamespace())
    monkeypatch.setattr(redevice, "_local_scope", lambda: ("local-hub", "local-owner"))
    monkeypatch.setattr(redevice, "_root_base", lambda: "http://127.0.0.1:8765")
    monkeypatch.setattr(redevice, "Thread", create_worker)
    monkeypatch.setattr(redevice, "_registry_refresh_completed", None)
    monkeypatch.setattr(redevice, "_registry_refresh_running", False)
    monkeypatch.setattr(redevice, "bridge", lambda _: SimpleNamespace(
        fetch_endpoint_snapshot=fetch, sync_local_registry=applied.append,
    ))

    try:
        assert redevice.request_registry_refresh() is True
        assert entered.wait(1)
        assert redevice.request_registry_refresh() is False
        assert applied == []
    finally:
        finish.set()
        for worker in workers:
            worker.join(timeout=5)

    assert requests == [{"sync_registry": False, "hub_id": "local-hub", "owner_id": "local-owner"}]
    assert applied == [endpoints]
    assert redevice.request_registry_refresh() is False


def test_redevice_audio_capture_transport_uses_audio_in_direction() -> None:
    endpoint = {
        "code": "ABC123",
        "endpoint_manifest": {"endpoint_id": "endpoint-1"},
        "transport_profile": {
            "schema_version": "transport-profile.v1",
            "preferred_order": ["redevice_poll", "segment_upload"],
            "routes": {
                "redevice_poll": {
                    "available": True,
                    "state": "ready",
                    "directions": ["control", "events"],
                    "legacy_safe": True,
                },
                "segment_upload": {
                    "available": True,
                    "state": "ready",
                    "directions": ["audio_in"],
                },
            },
        },
    }

    selected = select_transport(endpoint, intent="audio.capture.ptt")

    assert selected["selected_transport"] == "segment_upload"
    assert selected["content"]["direction"] == "audio_in"
    assert selected["control"]["transport"] == "redevice_poll"


def test_redevice_audio_capture_falls_back_to_control_when_media_unavailable() -> None:
    endpoint = {
        "code": "ABC123",
        "transport_profile": {
            "preferred_order": ["redevice_poll"],
            "routes": {
                "redevice_poll": {
                    "available": True,
                    "state": "ready",
                    "directions": ["control", "events"],
                    "legacy_safe": True,
                }
            },
        },
    }

    selected = select_transport(endpoint, intent="audio.capture.ptt")

    assert selected["selected_transport"] == "redevice_poll"
    assert selected["content"]["direction"] == "audio_in"
    assert selected["content"]["transport"] == "unavailable"


def test_redevice_display_transport_prefers_command_local_content_route() -> None:
    endpoint = {
        "code": "ABC123",
        "endpoint_manifest": {"endpoint_id": "endpoint-1"},
    }

    selected = select_transport(with_local_content_route(endpoint), intent="display.slideshow", content_bytes=20_000)

    assert selected["selected_transport"] == "local_http"
    assert selected["content"]["direction"] == "content_in"
    assert selected["content"]["transport"] == "local_http"
    assert selected["requires_root_relay"] is False
    assert selected["degraded"] is False


def test_redevice_display_transport_command_route_overrides_policy_for_command() -> None:
    endpoint = {
        "code": "ABC123",
        "endpoint_manifest": {"endpoint_id": "endpoint-1"},
        "endpoint_policy": {
            "transport_profile": {
                "schema_version": "transport-profile.v1",
                "preferred_order": ["redevice_poll", "root_relay_inline"],
                "routes": {
                    "redevice_poll": {
                        "available": True,
                        "state": "ready",
                        "directions": ["control", "events"],
                    },
                    "root_relay_inline": {
                        "available": True,
                        "state": "degraded",
                        "directions": ["content_in"],
                        "requires_root_relay": True,
                    },
                },
            }
        },
    }

    selected = select_transport(with_local_content_route(endpoint), intent="display.slideshow", content_bytes=20_000)

    assert selected["selected_transport"] == "local_http"
    assert selected["content"]["transport"] == "local_http"
    assert selected["requires_root_relay"] is False
    assert selected["degraded"] is False


def test_choose_endpoint_heals_stale_pair_code_for_same_endpoint() -> None:
    endpoints = [
        {
            "state": "consumed",
            "code": "OLD",
            "endpoint_id": "redevice-1",
            "last_seen_at": 1,
        },
        {
            "state": "consumed",
            "code": "NEW",
            "endpoint_id": "redevice-1",
            "last_seen_at": 1_000_000_000_000,
        },
    ]

    selected = choose_endpoint(endpoints, "OLD")

    assert selected is not None
    assert selected["code"] == "NEW"


def test_current_endpoint_records_keeps_current_identity_and_history() -> None:
    endpoints = [
        {
            "state": "revoked",
            "code": "OLD",
            "endpoint_id": "redevice-1",
            "last_seen_at": 10,
        },
        {
            "state": "consumed",
            "code": "NEW",
            "endpoint_id": "redevice-1",
            "last_seen_at": 1_000_000_000_000,
        },
    ]

    records = current_endpoint_records(endpoints)

    assert len(records) == 1
    assert records[0]["code"] == "NEW"
    assert records[0]["admission_history"][0]["code"] == "OLD"
    assert records[0]["admission_history"][0]["state"] == "revoked"


def test_current_endpoint_records_collapses_policy_identity_aliases() -> None:
    endpoints = [
        {
            "state": "consumed",
            "code": "FR57P7TC",
            "endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54",
            "endpoint_manifest": {"endpoint_id": "redevice-53f793b0"},
            "endpoint_policy": {
                "endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54",
                "transport_profile": {"endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54"},
            },
            "last_seen_at": 1_900_000_001,
        },
        {
            "state": "consumed",
            "code": "SNX68P2A",
            "endpoint_id": "redevice-be511fc0",
            "endpoint_manifest": {"endpoint_id": "redevice-be511fc0"},
            "endpoint_policy": {
                "endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54",
                "transport_profile": {"endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54"},
            },
            "last_seen_at": 1_900_000_003,
        },
        {
            "state": "consumed",
            "code": "FR57P7TC",
            "endpoint_id": "redevice-53f793b0",
            "endpoint_manifest": {"endpoint_id": "redevice-53f793b0"},
            "endpoint_policy": {
                "endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54",
                "transport_profile": {"endpoint_id": "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54"},
            },
            "last_seen_at": 1_900_000_002,
        },
    ]

    records = current_endpoint_records(endpoints)

    assert endpoint_id(endpoints[1]) == "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54"
    assert len(records) == 1
    assert records[0]["endpoint_id"] == "redevice-5a3a7b0f-b204-41ad-9637-d00898498c54"
    assert records[0]["code"] == "FR57P7TC"
    assert records[0]["endpoint_alias_ids"] == ["redevice-53f793b0", "redevice-be511fc0"]
