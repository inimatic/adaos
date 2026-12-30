import pytest

from adaos.apps.api import node_api


def test_compact_member_availability_excludes_revoked_and_dormant_members() -> None:
    payload = {
        "role": "hub",
        "known_total": 4,
        "connected_total": 1,
        "known_members": [
            {
                "node_id": "member-online",
                "label": "Online member",
                "connected": True,
                "online": True,
                "managed_state": "managed",
            },
            {
                "node_id": "member-offline",
                "label": "Offline member",
                "connected": False,
                "managed_state": "managed",
            },
            {
                "node_id": "member-dormant",
                "label": "Old codespace",
                "connected": False,
                "managed_state": "managed",
                "availability_scope": "dormant",
                "availability_reason": "offline_retention",
            },
            {
                "node_id": "member-revoked",
                "label": "Retired phone",
                "connected": False,
                "managed_state": "revoked",
                "revoked": True,
            },
        ],
    }

    result = node_api._compact_member_availability(payload)

    assert result["knownTotal"] == 4
    assert result["total"] == 2
    assert result["online"] == 1
    assert result["offline"] == 1
    assert result["excluded"] == 1
    assert result["dormant"] == 1
    assert [item["nodeId"] for item in result["blockingMembers"]] == ["member-offline"]
    assert {item["nodeId"]: item["state"] for item in result["unavailableMembers"]} == {
        "member-dormant": "disconnected", "member-offline": "offline",
    }


@pytest.mark.parametrize("power_state", ["sleeping", "waking"])
def test_managed_power_does_not_count_as_stale_or_media_ready(power_state) -> None:
    payload = {
        "role": "hub",
        "connected_total": 1,
        "known_members": [
            {"node_id": "online", "connected": True, "media_capable": True},
            {"node_id": "cloud", "connected": False, "snapshot_state": "stale",
             "availability_scope": power_state, "media_capable": True},
            {"node_id": "old", "connected": False, "availability_scope": "dormant"},
        ],
    }

    result = node_api._compact_member_availability(payload)

    assert (result["online"], result["total"], result[power_state], result["dormant"]) == (1, 2, 1, 1)
    assert result["stale"] == result["offline"] == 0
    assert result["blockingMembers"] == []
    assert result["unavailableMembers"] == [
        {"nodeId": "cloud", "state": power_state},
        {"nodeId": "old", "state": "disconnected"},
    ]
    assert (result["mediaCapableReady"], result["mediaCapableTotal"]) == (1, 2)
