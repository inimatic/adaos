from adaos.services.device_presence import project_device_presence


def _device(*, online: bool, last_seen_at: float) -> dict:
    return {
        "ref": "browser:device-1",
        "observation": {
            "online": online,
            "connection_state": "connected" if online else "closed",
            "last_seen_at": last_seen_at,
        },
    }


def test_device_presence_projects_online_grace_and_offline_states() -> None:
    assert project_device_presence(_device(online=True, last_seen_at=990), now=1000)["state"] == "online"

    grace = project_device_presence(
        _device(online=False, last_seen_at=990),
        now=1000,
        grace_seconds=30,
    )
    assert grace["state"] == "grace"
    assert grace["available"] is True

    offline = project_device_presence(
        _device(online=False, last_seen_at=900),
        now=1000,
        grace_seconds=30,
    )
    assert offline["state"] == "offline"
    assert offline["available"] is False


def test_redevice_metadata_change_emits_inventory_invalidation_without_presence_edge(monkeypatch):
    from types import SimpleNamespace

    from adaos.services import access_links, agent_context, eventbus

    topics = []
    monkeypatch.setattr(agent_context, "get_ctx", lambda: SimpleNamespace(bus=object()))
    monkeypatch.setattr(eventbus, "emit", lambda bus, topic, payload, **kwargs: topics.append((topic, payload)))
    previous = {"id": "tablet-demo", "display_name": "Tablet", "online": False, "connection_state": "offline"}
    access_links._emit_entity_registry_changed_if_needed(
        "redevice", previous, {**previous, "display_name": "Kitchen tablet"}, reason="profile_changed",
    )

    assert ("device.inventory.changed", {"kind": "redevice"}) in topics
    assert not any(topic == "device.presence.changed" for topic, _ in topics)


def test_device_inventory_observes_active_transports_without_loading_optional_runtime(monkeypatch):
    import sys
    from types import SimpleNamespace

    from adaos.services import access_links

    yws = "adaos.services.yjs.gateway_ws"
    rtc = "adaos.services.webrtc.peer"
    monkeypatch.delitem(sys.modules, yws, raising=False)
    monkeypatch.delitem(sys.modules, rtc, raising=False)
    assert access_links.browser_runtime_snapshots() == ({}, {})
    assert yws not in sys.modules and rtc not in sys.modules

    snapshot = {"peers": [{"device_id": "browser-demo", "webspace_id": "desktop-demo"}]}
    monkeypatch.setitem(sys.modules, yws, SimpleNamespace(active_browser_session_snapshot=lambda: snapshot))
    assert access_links.browser_runtime_snapshots() == (snapshot, {})
