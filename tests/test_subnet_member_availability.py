from dataclasses import replace

from adaos.services.registry import dedicated_member_power
from adaos.services.registry.subnet_member_availability import (
    subnet_member_availability_scope,
)


def test_subnet_member_availability_keeps_connected_and_online_members_active(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_MEMBER_AVAILABILITY_DORMANT_AFTER_S", "600")

    connected = subnet_member_availability_scope(
        connected=True,
        online=False,
        last_seen_at=1.0,
        now=10_000.0,
    )
    online = subnet_member_availability_scope(
        connected=False,
        online=True,
        last_seen_at=1.0,
        now=10_000.0,
    )

    assert connected["scope"] == "active"
    assert connected["reason"] == "member_link_connected"
    assert online["scope"] == "active"
    assert online["reason"] == "directory_online"


def test_subnet_member_availability_separates_recent_offline_from_dormant(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_MEMBER_AVAILABILITY_DORMANT_AFTER_S", "600")

    recent = subnet_member_availability_scope(
        connected=False,
        online=False,
        last_seen_at=9_500.0,
        now=10_000.0,
    )
    dormant = subnet_member_availability_scope(
        connected=False,
        online=False,
        last_seen_at=9_000.0,
        now=10_000.0,
    )
    unknown = subnet_member_availability_scope(
        connected=False,
        online=False,
        last_seen_at=None,
        now=10_000.0,
    )

    assert recent["scope"] == "active"
    assert recent["reason"] == "recently_offline"
    assert dormant["scope"] == "dormant"
    assert dormant["reason"] == "offline_retention"
    assert dormant["last_seen_ago_s"] == 1_000.0
    assert unknown["scope"] == "active"
    assert unknown["reason"] == "last_seen_unknown"


def test_dedicated_power_facts_follow_the_exact_allocation_and_freshness(monkeypatch) -> None:
    stopped = {"member_id": "cloud-member", "phase": "stopped", "profile_saved": True,
               "stop_releases_vm": True, "billing_state": "released"}
    project = dedicated_member_power._project_status
    sleep = project("sn_exact", {"node": stopped})
    assert sleep is not None
    monkeypatch.setattr(dedicated_member_power, "_observation", sleep)
    assert dedicated_member_power.dedicated_member_power_state("sn_exact", "cloud-member") == "sleeping"
    assert dedicated_member_power.dedicated_member_power_state("sn_other", "cloud-member") is None
    assert dedicated_member_power.dedicated_member_power_state("sn_exact", "former-cloud-member") is None
    assert project("sn_exact", {"node": {**stopped, "phase": "lost"}}) is None
    assert project("sn_exact", {"node": {**stopped, "profile_saved": False}}) is None
    wake = project("sn_exact", {"node": stopped, "operation": {"action": "start"}})
    assert wake is not None and wake.state == "waking"
    wake = project("sn_exact", {"node": {**stopped, "phase": "enrolling", "action": "start"}})
    assert wake is not None and wake.state == "waking"
    monkeypatch.setattr(dedicated_member_power, "_observation", replace(sleep, observed_at=sleep.observed_at - 60))
    assert dedicated_member_power.dedicated_member_power_state("sn_exact", "cloud-member") is None


def test_dedicated_sleep_outlives_the_directory_age_and_yields_to_live_presence() -> None:
    potential = {"last_seen_at": 1.0, "dedicated_power_state": "sleeping", "now": 1_000_000.0}
    sleeping = subnet_member_availability_scope(connected=False, online=False, **potential)
    rejoined = subnet_member_availability_scope(connected=True, online=True, **potential)

    assert sleeping["scope"] == "sleeping"
    assert sleeping["reason"] == "dedicated_cloud_stopped"
    assert rejoined["scope"] == "active"
