from __future__ import annotations

import asyncio
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from uuid import uuid4

import pytest

from adaos.services import named_entities


class _FakeDeviceInventory:
    def __init__(self, devices: list[dict[str, object]]) -> None:
        self._devices = list(devices)

    def list_devices(self, kind=None) -> list[dict[str, object]]:
        return [
            dict(item)
            for item in self._devices
            if kind is None or str(item.get("kind") or "") == str(kind)
        ]

    def get_device(self, device_ref: str) -> dict[str, object] | None:
        for item in self._devices:
            if str(item.get("ref") or "") == str(device_ref):
                return dict(item)
        return None


def _empty_lookup_provider(*, webspace_id: str = "desktop") -> dict[str, object]:
    return {"webspace_id": webspace_id, "lookups": {}}


def test_named_entity_service_exposes_current_subnet_assistant(monkeypatch: pytest.MonkeyPatch) -> None:
    from adaos.services import node_config, subnet_alias

    monkeypatch.setattr(
        node_config,
        "load_config",
        lambda: SimpleNamespace(subnet_id="sn_home", node_id="node-1"),
    )
    monkeypatch.setattr(subnet_alias, "load_subnet_alias", lambda *, subnet_id=None: "Home Assistant")

    service = named_entities.NamedEntityService(
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
        include_runtime_subnet_entity=True,
    )

    records = service.list_entities(kind="assistant")

    assert records[0].canonical_ref == "assistant:sn_home"
    assert records[0].display_label == "Home Assistant"


def test_named_entity_display_priority_prefers_registered_over_fallback() -> None:
    record = named_entities.NamedEntityRecord(
        canonical_ref="device:member:node-1",
        kind="device.member",
        registered_names=("Kitchen Display",),
        observed_name="ZVERZVE-A1BNQF7",
        fallback_label="Node 0",
    )

    assert record.display_label == "Kitchen Display"
    assert [label for label, _kind in record.label_candidates()] == [
        "Kitchen Display",
        "ZVERZVE-A1BNQF7",
    ]
    assert [label for label, _kind in record.label_candidates(include_fallback=True)][-1] == "Node 0"


def test_named_entity_record_exposes_locale_label_metadata() -> None:
    record = named_entities.NamedEntityRecord(
        canonical_ref="device:member:node-1",
        kind="device.member",
        display_name="Kitchen Display",
        labels=[
            {
                "text": "кухонный экран",
                "locale": "ru",
                "role": "alias",
                "source": "user",
            }
        ],
    )

    labels = record.to_dict()["labels"]

    assert {"text": "Kitchen Display", "locale": "und", "role": "display", "status": "confirmed"} in labels
    assert {
        "text": "кухонный экран",
        "locale": "ru",
        "role": "alias",
        "status": "confirmed",
        "source": "user",
    } in labels


def test_named_entity_service_builds_device_records_from_inventory() -> None:
    service = named_entities.NamedEntityService(
        device_inventory_service=_FakeDeviceInventory(
            [
                {
                    "ref": "member:node-1",
                    "kind": "member",
                    "identity": {
                        "node_id": "node-1",
                        "hostname": "ZVERZVE-A1BNQF7",
                        "node_names": ["Kitchen Display"],
                    },
                    "policy": {"display_name": "", "managed_state": "observed_only"},
                    "observation": {"source": "subnet_directory", "last_seen_at": 100.0},
                    "diagnostics": {"policy_source": "none"},
                }
            ]
        ),
        lookup_payload_provider=_empty_lookup_provider,
    )

    records = service.list_entities()

    assert len(records) == 1
    assert records[0].canonical_ref == "device:member:node-1"
    assert records[0].kind == "device.member"
    assert records[0].display_label == "Kitchen Display"
    assert records[0].observed_name == "ZVERZVE-A1BNQF7"


def test_named_entity_service_suggests_browser_draft_name_without_display_overwrite() -> None:
    service = named_entities.NamedEntityService(
        device_inventory_service=_FakeDeviceInventory(
            [
                {
                    "ref": "browser:browser-1",
                    "kind": "browser",
                    "identity": {
                        "browser_device_id": "browser-1",
                        "browser_family": "edge",
                        "os_name": "windows",
                        "form_factor": "desktop",
                    },
                    "policy": {"display_name": "", "managed_state": "observed_only"},
                    "observation": {"source": "browser_session", "last_seen_at": 120.0, "online": True},
                    "diagnostics": {},
                }
            ]
        ),
        lookup_payload_provider=_empty_lookup_provider,
    )

    record = service.list_entities()[0]

    assert record.canonical_ref == "device:browser:browser-1"
    assert record.display_name is None
    assert record.draft_name == "Edge on Windows"
    assert record.display_label == "Edge on Windows"
    assert record.status == "draft"


def test_named_entity_service_uses_browser_device_display_name_before_endpoint_name() -> None:
    service = named_entities.NamedEntityService(
        device_inventory_service=_FakeDeviceInventory(
            [
                {
                    "ref": "browser:browser-1",
                    "kind": "browser",
                    "identity": {
                        "browser_device_id": "browser-1",
                        "browser_family": "chrome",
                        "os_name": "android",
                    },
                    "policy": {
                        "display_name": "Chrome",
                        "device_display_name": "Мой телефон",
                        "managed_state": "managed",
                    },
                    "observation": {"source": "browser_session", "last_seen_at": 120.0},
                    "diagnostics": {},
                }
            ]
        ),
        lookup_payload_provider=_empty_lookup_provider,
    )

    record = service.list_entities()[0]

    assert record.canonical_ref == "device:browser:browser-1"
    assert record.display_name == "Мой телефон"
    assert record.display_label == "Мой телефон"
    assert record.source_authority["display_name"] == "access_links.device_display_name"


def test_named_entity_service_collapses_browser_pages_to_stable_parent() -> None:
    service = named_entities.NamedEntityService(
        device_inventory_service=_FakeDeviceInventory(
            [
                {
                    "ref": "browser:browser-1",
                    "kind": "browser",
                    "identity": {"browser_device_id": "browser-1", "browser_family": "chrome"},
                    "policy": {"device_display_name": "Office browser"},
                    "observation": {"source": "browser_session", "last_seen_at": 100.0},
                },
                {
                    "ref": "browser:browser-1::page-a",
                    "kind": "browser",
                    "identity": {
                        "browser_device_id": "browser-1::page-a",
                        "parent_browser_device_id": "browser-1::page-a",
                        "browser_family": "chrome",
                    },
                    "policy": {"device_display_name": "Office browser"},
                    "observation": {"source": "browser_session", "last_seen_at": 200.0, "online": True},
                },
                {
                    "ref": "browser:browser-1::page-b",
                    "kind": "browser",
                    "identity": {
                        "browser_device_id": "browser-1::page-b",
                        "parent_browser_device_id": "browser-1",
                        "browser_family": "chrome",
                    },
                    "policy": {"device_display_name": "Office browser"},
                    "observation": {"source": "browser_session", "last_seen_at": 300.0, "online": True},
                },
            ]
        ),
        lookup_payload_provider=_empty_lookup_provider,
    )

    records = service.list_entities(kind="device.browser")

    assert len(records) == 1
    assert records[0].canonical_ref == "device:browser:browser-1"
    assert records[0].display_label == "Office browser"
    assert records[0].updated_at == 300.0


def test_resolver_matches_exact_labels_without_dispatch_side_effects() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
                aliases=("kitchen screen",),
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    result = service.resolve_text("show logs for kitchen screen")

    assert result.normalized_text == "show logs for kitchen screen"
    assert [item.canonical_ref for item in result.resolved_entities] == ["device:member:node-1"]
    assert result.resolved_entities[0].match_type == "alias"
    assert result.ambiguities == ()


def test_resolver_accepts_locale_hints_without_changing_canonical_refs() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
                labels=[
                    named_entities.EntityLabel(
                        text="кухонный экран",
                        locale="ru",
                        role="alias",
                        source="user",
                    )
                ],
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    result = service.resolve_text(
        "покажи логи кухонный экран",
        request_locale="ru-RU",
        preferred_locales=("en",),
    )

    assert [item.canonical_ref for item in result.resolved_entities] == ["device:member:node-1"]
    assert result.resolved_entities[0].locale == "ru"
    assert result.to_dict()["request_locale"] == "ru-RU"
    assert result.to_dict()["preferred_locales"] == ["ru-RU", "ru", "en"]


def test_resolver_reports_ambiguity_instead_of_guessing() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
                aliases=("screen",),
            ),
            named_entities.NamedEntityRecord(
                canonical_ref="device:browser:browser-1",
                kind="device.browser",
                display_name="Edge on Windows",
                aliases=("screen",),
            ),
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    result = service.resolve_text("open screen settings")

    assert result.resolved_entities == ()
    assert len(result.ambiguities) == 1
    assert result.ambiguities[0].normalized == "screen"
    assert {item.canonical_ref for item in result.ambiguities[0].candidates} == {
        "device:browser:browser-1",
        "device:member:node-1",
    }


def test_sdk_entities_helpers_delegate_to_service(monkeypatch) -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="webspace:desktop",
                kind="webspace",
                display_name="Desktop",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)

    from adaos.sdk.data import entities as sdk_entities

    assert sdk_entities.list_entities()[0]["canonical_ref"] == "webspace:desktop"
    assert sdk_entities.resolve_text("open Desktop")["resolved_entities"][0]["kind"] == "webspace"


def test_named_entity_service_projects_lookup_tables_as_addressed_entities() -> None:
    def _lookup_payload_provider(*, webspace_id: str) -> dict[str, object]:
        return {
            "webspace_id": webspace_id,
            "lookups": {
                "modal_id": [
                    {
                        "value": "browser_link_settings_modal",
                        "labels": ["Browser Link Settings"],
                        "sources": ["registry.modals"],
                    }
                ],
                "app_id": [{"value": "browsers_app", "labels": ["Browsers"]}],
                "scenario_id": [{"value": "web_desktop"}],
                "webspace_id": [{"value": "desktop"}],
                "skill_id": [{"value": "browsers_skill", "labels": ["Browsers Skill", "browser tools"]}],
                "node_ref": [{"value": "Node 0", "labels": ["Node 0"]}],
            },
        }

    service = named_entities.NamedEntityService(
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_lookup_payload_provider,
    )

    records = service.list_entities(webspace_id="desktop")
    refs = {record.canonical_ref: record for record in records}

    assert "modal:browser_link_settings_modal" in refs
    assert refs["modal:browser_link_settings_modal"].display_label == "Browser Link Settings"
    assert refs["modal:browser_link_settings_modal"].registered_names == ("browser_link_settings_modal",)
    assert "app:browsers_app" in refs
    assert "scenario:web_desktop" in refs
    assert "webspace:desktop" in refs
    assert "skill:browsers_skill" in refs
    assert refs["skill:browsers_skill"].display_label == "Browsers Skill"
    assert refs["skill:browsers_skill"].aliases == ("browser tools",)
    assert "node:Node 0" not in refs

    result = service.resolve_text("open Browser Link Settings", webspace_id="desktop")
    assert result.resolved_entities[0].canonical_ref == "modal:browser_link_settings_modal"


def test_compact_registry_payload_is_ui_safe_and_fingerprinted() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="skill:browsers_skill",
                kind="skill",
                display_name="Browsers Skill",
                aliases=("browser tools",),
                source="test",
                status="confirmed",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    payload = named_entities.compact_registry_payload(service=service, webspace_id="desktop")

    assert payload["version"] == 1
    assert payload["webspace_id"] == "desktop"
    assert payload["items"] == [
        {
            "canonical_ref": "skill:browsers_skill",
            "kind": "skill",
            "display_label": "Browsers Skill",
            "labels": [
                {
                    "text": "Browsers Skill",
                    "locale": "und",
                    "role": "display",
                    "status": "confirmed",
                    "source": "test",
                },
                {
                    "text": "browser tools",
                    "locale": "und",
                    "role": "alias",
                    "status": "confirmed",
                    "source": "test",
                },
            ],
            "status": "confirmed",
            "scope": {},
            "source": "test",
            "fingerprint": payload["items"][0]["fingerprint"],
        }
    ]
    assert payload["summary"]["count"] == 1
    assert payload["summary"]["conflict_count"] == 0
    assert payload["conflicts"] == []
    assert payload["summary"]["fingerprint"]


def test_compact_registry_payload_reports_label_conflicts_without_resolving_them() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen",
            ),
            named_entities.NamedEntityRecord(
                canonical_ref="device:browser:browser-1",
                kind="device.browser",
                aliases=("Kitchen",),
            ),
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    payload = named_entities.compact_registry_payload(service=service, webspace_id="desktop")

    assert payload["summary"]["conflict_count"] == 1
    assert payload["conflicts"][0]["locale"] == "und"
    assert payload["conflicts"][0]["normalized"] == "kitchen"
    assert {item["canonical_ref"] for item in payload["conflicts"][0]["candidates"]} == {
        "device:browser:browser-1",
        "device:member:node-1",
    }


def test_compact_registry_payload_reports_conflicts_per_locale() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                labels=[
                    named_entities.EntityLabel(text="экран", locale="ru", role="alias"),
                    named_entities.EntityLabel(text="screen", locale="en", role="alias"),
                ],
            ),
            named_entities.NamedEntityRecord(
                canonical_ref="device:browser:browser-1",
                kind="device.browser",
                labels=[
                    named_entities.EntityLabel(text="экран", locale="ru", role="alias"),
                    named_entities.EntityLabel(text="screen", locale="en", role="alias"),
                ],
            ),
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    payload = named_entities.compact_registry_payload(service=service, webspace_id="desktop")

    assert payload["summary"]["conflict_count"] == 2
    assert {(item["locale"], item["normalized"]) for item in payload["conflicts"]} == {
        ("en", "screen"),
        ("ru", "экран"),
    }


def test_named_entity_registry_snapshot_revisions_only_change_with_content() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="skill:browsers_skill",
                kind="skill",
                display_name="Browsers Skill",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    registry = named_entities.NamedEntityRegistry()

    first = registry.refresh(webspace_id="desktop", service=service)
    second = registry.refresh(webspace_id="desktop", service=service)

    assert first.revision == 1
    assert second is first
    assert first.changed_refs == ("skill:browsers_skill",)
    diagnostics = registry.diagnostics_snapshot(webspace_id="desktop")
    assert diagnostics["refresh_total"] == 2
    assert diagnostics["changed_total"] == 1
    assert diagnostics["unchanged_total"] == 1


def test_named_entity_registry_refresh_rebuilds_only_dirty_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="skill:browsers_skill",
                kind="skill",
                display_name="Browsers Skill",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    calls = {source: 0 for source in named_entities.REGISTRY_SOURCES}
    original = service.list_source_entities

    def _counted(source, **kwargs):
        calls[source] += 1
        return original(source, **kwargs)

    monkeypatch.setattr(service, "list_source_entities", _counted)
    registry = named_entities.NamedEntityRegistry()

    first = registry.refresh(webspace_id="desktop", service=service)
    second = registry.refresh(
        webspace_id="desktop",
        service=service,
        dirty_sources=("devices",),
    )

    assert second is first
    assert calls == {"static": 1, "subnet": 1, "devices": 2, "lookups": 1}
    entity_fingerprint = first.records_by_ref["skill:browsers_skill"]["fingerprint"]
    assert registry.fingerprints_match(
        {"skill:browsers_skill": entity_fingerprint},
        webspace_id="desktop",
    )
    third = registry.refresh(
        webspace_id="desktop",
        service=service,
        dirty_sources=("unknown-source",),
    )
    assert third is first
    assert calls == {"static": 2, "subnet": 2, "devices": 3, "lookups": 2}
    diagnostics = registry.diagnostics_snapshot(webspace_id="desktop")
    assert diagnostics["source_build_total"] == 9
    assert diagnostics["source_reuse_total"] == 3
    assert diagnostics["fingerprint_hit_total"] == 1


def test_named_entity_registry_refreshes_one_exact_device_without_inventory_scan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    inventory = _FakeDeviceInventory(
        [
            {
                "ref": "browser:browser-1",
                "kind": "browser",
                "identity": {
                    "browser_device_id": "browser-1",
                    "browser_family": "chrome",
                    "os_name": "windows",
                },
                "policy": {"display_name": "Browser one"},
                "observation": {"source": "browser_session", "last_seen_at": 100.0, "online": True},
                "diagnostics": {},
            }
        ]
    )
    service = named_entities.NamedEntityService(
        device_inventory_service=inventory,
        lookup_payload_provider=_empty_lookup_provider,
    )
    registry = named_entities.NamedEntityRegistry()
    first = registry.refresh(webspace_id="desktop", service=service)
    assert first.records_by_ref["device:browser:browser-1"]["display_label"] == "Browser one"

    inventory._devices[0]["policy"] = {"display_name": "Renamed browser"}

    def _unexpected_scan(*_args, **_kwargs):
        raise AssertionError("exact device invalidation must not scan the full inventory")

    monkeypatch.setattr(service, "list_source_entities", _unexpected_scan)
    second = registry.refresh(
        webspace_id="desktop",
        service=service,
        dirty_sources=("devices",),
        dirty_refs=("device:browser:browser-1",),
    )

    assert second.revision == first.revision + 1
    assert second.changed_refs == ("device:browser:browser-1",)
    assert second.records_by_ref["device:browser:browser-1"]["display_label"] == "Renamed browser"
    assert second.source_timings_ms["devices"] < 50


def test_named_entity_registry_serializes_cross_webspace_refreshes() -> None:
    registry = named_entities.NamedEntityRegistry()
    state = {"active": 0, "maximum": 0}
    state_lock = threading.Lock()

    class _MeasuredService:
        def list_source_entities(self, _source, **_kwargs):
            with state_lock:
                state["active"] += 1
                state["maximum"] = max(state["maximum"], state["active"])
            try:
                time.sleep(0.01)
                return []
            finally:
                with state_lock:
                    state["active"] -= 1

    service = _MeasuredService()
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(
                registry.refresh,
                webspace_id=webspace_id,
                service=service,
            )
            for webspace_id in ("desktop", "preview-test")
        ]
        snapshots = [future.result(timeout=2.0) for future in futures]

    assert [snapshot.webspace_id for snapshot in snapshots] == [
        "desktop",
        "preview-test",
    ]
    assert state["maximum"] == 1


def test_entity_event_payload_carries_locale_metadata() -> None:
    payload = named_entities.entity_event_payload(
        entity_ref="device:member:node-1",
        entity_kind="device.member",
        source="test",
        locale="ru-RU",
        preferred_locales=("en",),
    )

    assert payload["locale"] == "ru-RU"
    assert payload["preferred_locales"] == ["ru-RU", "ru", "en"]


def test_device_lifecycle_events_include_browser_observation_and_draft() -> None:
    events = named_entities.device_entity_lifecycle_event_envelopes(
        kind="browser",
        entry_id="dev-browser",
        previous={},
        current={
            "browser_family": "Edge",
            "os_name": "Windows",
            "form_factor": "Desktop",
            "last_webspace_id": "desktop",
        },
        source="access_links",
        reason="browser_session.changed",
    )

    assert [event["topic"] for event in events] == [
        named_entities.ENTITY_OBSERVED,
        named_entities.ENTITY_DRAFT_NAME_SUGGESTED,
    ]
    assert events[0]["payload"]["current"]["browser_family"] == "Edge"
    assert events[1]["payload"]["current"]["draft_name"] == "Edge on Windows"
    assert events[1]["payload"]["scope"]["webspace_id"] == "desktop"


def test_device_lifecycle_events_include_display_and_member_observation() -> None:
    events = named_entities.device_entity_lifecycle_event_envelopes(
        kind="member",
        entry_id="node-1",
        previous={"display_name": "Old node"},
        current={
            "display_name": "Kitchen hub",
            "hostname": "ZVERZVE-A1BNQF7",
            "node_names": ["Kitchen hub"],
        },
        source="access_links",
        reason="member_link.changed",
    )

    assert [event["topic"] for event in events] == [
        named_entities.ENTITY_DISPLAY_NAME_CHANGED,
        named_entities.ENTITY_OBSERVED,
    ]
    assert events[0]["payload"]["current"]["display_name"] == "Kitchen hub"
    assert events[1]["payload"]["current"]["observed_name"] == "ZVERZVE-A1BNQF7"


def test_governed_alias_add_returns_updated_record_and_lifecycle_events() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    proposal = service.propose_alias_add(
        canonical_ref="device:member:node-1",
        alias="kitchen screen",
        locale="en",
        actor="user:operator",
        source="test",
        request_id="req-1",
    )
    result = service.apply_alias_add(proposal)

    assert proposal.ok is True
    assert proposal.status == "proposed"
    assert result.ok is True
    assert result.status == "applied"
    assert result.updated_record is not None
    assert {
        "text": "kitchen screen",
        "locale": "en",
        "role": "alias",
        "status": "confirmed",
        "source": "test",
    } in [item.to_dict() for item in result.updated_record.label_records()]
    assert [item["topic"] for item in result.events] == [
        named_entities.ENTITY_ALIAS_ADDED,
        named_entities.ENTITY_REGISTRY_CHANGED,
    ]
    assert result.events[0]["payload"]["locale"] == "en"
    assert result.events[0]["payload"]["current"]["label"]["text"] == "kitchen screen"


def test_governed_alias_add_reports_conflict_without_mutation() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
            ),
            named_entities.NamedEntityRecord(
                canonical_ref="device:browser:browser-1",
                kind="device.browser",
                labels=[named_entities.EntityLabel(text="screen", locale="en", role="alias")],
            ),
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    proposal = service.propose_alias_add(
        canonical_ref="device:member:node-1",
        alias="screen",
        locale="en",
        source="test",
    )
    result = service.apply_alias_add(proposal)

    assert proposal.ok is False
    assert proposal.status == "conflict"
    assert proposal.conflicts[0]["canonical_ref"] == "device:browser:browser-1"
    assert result.ok is False
    assert result.updated_record is None
    assert [item["topic"] for item in result.events] == [named_entities.ENTITY_ALIAS_CONFLICT_DETECTED]
    assert result.events[0]["payload"]["current"]["conflicts"][0]["canonical_ref"] == "device:browser:browser-1"


def test_governed_alias_add_rejects_stale_base_fingerprint() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    proposal = service.propose_alias_add(
        canonical_ref="device:member:node-1",
        alias="kitchen screen",
        locale="en",
        source="test",
        base_fingerprint="stale-fingerprint",
    )
    result = service.apply_alias_add(proposal)

    assert proposal.ok is False
    assert proposal.status == "stale"
    assert proposal.reason == "base_fingerprint_mismatch"
    assert proposal.conflicts[0]["base_fingerprint"] == "stale-fingerprint"
    assert proposal.conflicts[0]["current_fingerprint"]
    assert result.ok is False
    assert result.status == "stale"
    assert [item["topic"] for item in result.events] == [named_entities.ENTITY_ALIAS_CONFLICT_DETECTED]
    assert result.events[0]["payload"]["current"]["base_fingerprint"] == "stale-fingerprint"


def test_governed_alias_remove_returns_updated_record_and_lifecycle_events() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
                labels=[named_entities.EntityLabel(text="kitchen screen", locale="en", role="alias")],
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    proposal = service.propose_alias_remove(
        canonical_ref="device:member:node-1",
        alias="kitchen screen",
        locale="en",
        actor="user:operator",
        source="test",
        request_id="req-1",
    )
    result = service.apply_alias_remove(proposal)

    assert proposal.ok is True
    assert proposal.action == "alias.remove"
    assert result.ok is True
    assert result.status == "applied"
    assert result.updated_record is not None
    assert [
        item
        for item in result.updated_record.label_records()
        if item.role == "alias" and item.text == "kitchen screen"
    ] == []
    assert [item["topic"] for item in result.events] == [
        named_entities.ENTITY_ALIAS_REMOVED,
        named_entities.ENTITY_REGISTRY_CHANGED,
    ]
    assert result.events[0]["payload"]["current"]["action"] == "alias.remove"


def test_governed_alias_deprecate_marks_label_but_keeps_compat_resolution() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
                labels=[named_entities.EntityLabel(text="kitchen screen", locale="en", role="alias")],
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    proposal = service.propose_alias_deprecate(
        canonical_ref="device:member:node-1",
        alias="kitchen screen",
        locale="en",
        source="test",
    )
    result = service.apply_alias_deprecate(proposal)

    assert proposal.ok is True
    assert proposal.action == "alias.deprecate"
    assert result.ok is True
    assert result.updated_record is not None
    deprecated = [
        item
        for item in result.updated_record.label_records()
        if item.role == "alias" and item.text == "kitchen screen"
    ]
    assert deprecated[0].status == "deprecated"
    assert [item["topic"] for item in result.events] == [
        named_entities.ENTITY_ALIAS_DEPRECATED,
        named_entities.ENTITY_REGISTRY_CHANGED,
    ]

    resolved = named_entities.NamedEntityService(
        static_entities=[result.updated_record],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    ).resolve_text("open kitchen screen")
    assert [item.canonical_ref for item in resolved.resolved_entities] == ["device:member:node-1"]


def test_governed_alias_remove_rejects_stale_base_fingerprint() -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                labels=[named_entities.EntityLabel(text="kitchen screen", locale="en", role="alias")],
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )

    proposal = service.propose_alias_remove(
        canonical_ref="device:member:node-1",
        alias="kitchen screen",
        locale="en",
        source="test",
        base_fingerprint="stale-fingerprint",
    )
    result = service.apply_alias_remove(proposal)

    assert proposal.ok is False
    assert proposal.status == "stale"
    assert proposal.action == "alias.remove"
    assert result.ok is False
    assert result.status == "stale"
    assert [item["topic"] for item in result.events] == [named_entities.ENTITY_ALIAS_CONFLICT_DETECTED]


def test_sdk_entities_alias_helpers_delegate_to_named_entity_service(monkeypatch) -> None:
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="device:member:node-1",
                kind="device.member",
                display_name="Kitchen Display",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)

    from adaos.sdk.data import entities as sdk_entities

    proposal = sdk_entities.propose_alias_add(
        canonical_ref="device:member:node-1",
        alias="kitchen screen",
        locale="en",
    )
    result = sdk_entities.apply_alias_add(proposal)

    assert proposal["status"] == "proposed"
    assert result["ok"] is True
    assert result["status"] == "applied"
    assert result["updated_record"]["labels"][-1]["text"] == "kitchen screen"


@pytest.mark.anyio
async def test_project_named_entity_registry_stays_pending_without_live_room(monkeypatch) -> None:
    from adaos.services import named_entity_projection

    webspace_id = f"named-entities-{uuid4().hex}"
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="assistant:test-subnet",
                kind="assistant",
                display_name="Test Assistant",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)
    monkeypatch.setattr(named_entity_projection, "_is_shared_workspace", lambda _webspace_id: True)
    named_entity_projection.reset_named_entity_projection_diagnostics()
    named_entity_projection.clear_named_entity_projection_reconciler(webspace_id=webspace_id)
    named_entities.clear_named_entity_registry(webspace_id=webspace_id)
    async def _pending_room(_snapshot, **_kwargs):
        return {
            "accepted": False,
            "written": False,
            "payload": {},
            "command": {"reason": "room_not_ready"},
        }

    monkeypatch.setattr(named_entity_projection, "_apply_snapshot_to_live_room", _pending_room)

    payload = await named_entity_projection.project_named_entity_registry(webspace_id=webspace_id)

    assert {row["canonical_ref"] for row in payload["items"]} == {
        "assistant:test-subnet", f"webspace:{webspace_id}",
    }
    reconcile = named_entity_projection.named_entity_projection_reconciler_snapshot(webspace_id=webspace_id)
    assert reconcile["pending_total"] == 1
    assert reconcile["states"][0]["desired_revision"] == 1
    assert reconcile["states"][0]["applied_revision"] == 0
    diagnostics = named_entity_projection.named_entity_projection_diagnostics_snapshot()
    assert diagnostics["attempt_total"] == 1
    assert diagnostics["pending_total"] == 1
    assert diagnostics["detached_total"] == 0
    assert diagnostics["last_payload_bytes"] > 0
    assert diagnostics["last_timings_ms"]["snapshot_build"] >= 0


@pytest.mark.anyio
async def test_named_entity_projection_defers_background_build_until_room_ready(monkeypatch) -> None:
    from adaos.services import named_entity_projection

    webspace_id = f"named-entities-{uuid4().hex}"
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="skill:browsers_skill",
                kind="skill",
                display_name="Browsers Skill",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    calls = {source: 0 for source in (*named_entities.REGISTRY_SOURCES, "workspace_identity")}
    original = service.list_source_entities

    def _counted(source, **kwargs):
        calls[source] += 1
        return original(source, **kwargs)

    room_generation: int | None = None
    applied: list[tuple[int, tuple[str, ...] | None]] = []

    async def _applied(snapshot, **kwargs):
        changed_refs = kwargs.get("changed_refs")
        applied.append(
            (
                snapshot.revision,
                tuple(changed_refs) if changed_refs is not None else None,
            )
        )
        return {
            "accepted": True,
            "written": True,
            "payload": dict(snapshot.payload),
            "command": {
                "accepted": True,
                "applied": True,
                "changed": True,
                "reason": "applied",
                "room_generation": room_generation,
            },
        }

    monkeypatch.setattr(service, "list_source_entities", _counted)
    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)
    monkeypatch.setattr(named_entity_projection, "_is_shared_workspace", lambda _webspace_id: True)
    monkeypatch.setattr(named_entity_projection, "_current_live_room_generation", lambda _webspace_id: room_generation)
    monkeypatch.setattr(named_entity_projection, "_apply_snapshot_to_live_room", _applied)
    named_entity_projection.reset_named_entity_projection_diagnostics()
    named_entity_projection.clear_named_entity_projection_reconciler(webspace_id=webspace_id)
    named_entities.clear_named_entity_registry(webspace_id=webspace_id)

    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="browser_session.changed",
        refresh=True,
        wait=False,
        dirty_sources=("devices",),
        dirty_refs=("device:browser:browser-1",),
    )
    reconcile = {}
    for _ in range(20):
        await asyncio.sleep(0.01)
        reconcile = named_entity_projection.named_entity_projection_reconciler_snapshot(webspace_id=webspace_id)
        states = reconcile.get("states") if isinstance(reconcile, dict) else None
        if isinstance(states, list) and states and states[0].get("last_snapshot_mode") == "deferred_room_not_ready":
            break

    assert not any(calls.values())
    assert applied == []
    assert reconcile["pending_total"] == 1
    assert reconcile["states"][0]["last_snapshot_mode"] == "deferred_room_not_ready"
    assert reconcile["states"][0]["dirty_sources"] == ["devices"]
    assert reconcile["states"][0]["dirty_refs"] == ["device:browser:browser-1"]

    room_generation = 7
    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="room_ready",
        refresh=False,
        wait=True,
    )

    assert calls == {"static": 1, "subnet": 1, "devices": 1, "lookups": 0, "workspace_identity": 1}
    assert applied == [(1, None)]
    diagnostics = named_entity_projection.named_entity_projection_diagnostics_snapshot()
    assert diagnostics["pending_total"] == 1
    assert diagnostics["live_room_total"] == 1
    assert diagnostics["last_snapshot_mode"] == "source_refresh"


@pytest.mark.anyio
async def test_named_entity_projection_skips_applied_fingerprint_until_room_changes(monkeypatch) -> None:
    from adaos.services import named_entity_projection

    webspace_id = f"named-entities-{uuid4().hex}"
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="skill:browsers_skill",
                kind="skill",
                display_name="Browsers Skill",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    room_generation = [1]
    reject_incremental_once = [True]
    applied: list[tuple[int, int, tuple[str, ...] | None]] = []

    async def _applied(snapshot, **kwargs):
        changed_refs = kwargs.get("changed_refs")
        applied.append(
            (
                snapshot.revision,
                room_generation[0],
                tuple(changed_refs) if changed_refs is not None else None,
            )
        )
        if changed_refs is not None and reject_incremental_once[0]:
            reject_incremental_once[0] = False
            expected_generation = room_generation[0]
            room_generation[0] += 1
            return {
                "accepted": False,
                "written": False,
                "payload": dict(snapshot.payload),
                "command": {
                    "accepted": False,
                    "applied": False,
                    "changed": False,
                    "reason": "room_generation_changed",
                    "room_generation": room_generation[0],
                    "expected_room_generation": expected_generation,
                },
            }
        return {
            "accepted": True,
            "written": True,
            "payload": dict(snapshot.payload),
            "command": {
                "accepted": True,
                "applied": True,
                "changed": True,
                "reason": "applied",
                "room_generation": room_generation[0],
            },
        }

    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)
    monkeypatch.setattr(named_entity_projection, "_is_shared_workspace", lambda _webspace_id: False)
    monkeypatch.setattr(
        named_entity_projection,
        "_current_live_room_generation",
        lambda _webspace_id: room_generation[0],
    )
    monkeypatch.setattr(named_entity_projection, "_apply_snapshot_to_live_room", _applied)
    named_entity_projection.reset_named_entity_projection_diagnostics()
    named_entity_projection.clear_named_entity_projection_reconciler(webspace_id=webspace_id)
    named_entities.clear_named_entity_registry(webspace_id=webspace_id)

    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="initial",
        refresh=True,
        wait=True,
    )
    cached = named_entities.named_entity_registry_snapshot(webspace_id=webspace_id)
    fingerprint = cached.records_by_ref["skill:browsers_skill"]["fingerprint"]
    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="duplicate",
        refresh=True,
        wait=True,
        dirty_sources=("static",),
        fingerprint_hints={"skill:browsers_skill": fingerprint},
    )

    assert applied == [(1, 1, None)]
    diagnostics = named_entity_projection.named_entity_projection_diagnostics_snapshot()
    assert diagnostics["already_applied_total"] == 1
    assert diagnostics["unchanged_total"] == 1
    assert diagnostics["fingerprint_skip_total"] == 1
    assert diagnostics["last_snapshot_mode"] == "fingerprint_hit"

    room_generation[0] = 2
    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="room_ready",
        refresh=False,
        wait=True,
    )

    assert applied == [(1, 1, None), (1, 2, None)]
    reconcile = named_entity_projection.named_entity_projection_reconciler_snapshot(
        webspace_id=webspace_id
    )
    assert reconcile["states"][0]["applied_room_generation"] == 2

    service._static_entities = (
        named_entities.NamedEntityRecord(
            canonical_ref="skill:browsers_skill",
            kind="skill",
            display_name="Browser Automation",
        ),
    )
    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="entity_changed",
        refresh=True,
        wait=True,
        dirty_sources=("static",),
    )

    assert applied == [
        (1, 1, None),
        (1, 2, None),
        (2, 2, ("skill:browsers_skill",)),
        (2, 3, None),
    ]
    diagnostics = named_entity_projection.named_entity_projection_diagnostics_snapshot()
    assert diagnostics["room_generation_retry_total"] == 1
    assert diagnostics["error_total"] == 0
    reconcile = named_entity_projection.named_entity_projection_reconciler_snapshot(
        webspace_id=webspace_id
    )
    assert reconcile["states"][0]["applied_room_generation"] == 3


@pytest.mark.anyio
async def test_subnet_alias_change_projects_named_entities_to_current_and_default_webspaces(monkeypatch) -> None:
    from adaos.services import named_entity_projection

    webspace_id = f"named-entities-{uuid4().hex}"
    default_id = f"named-default-{uuid4().hex}"
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="assistant:sn_home",
                kind="assistant",
                display_name="HomeAssistant",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)
    monkeypatch.setattr(named_entity_projection, "default_webspace_id", lambda: default_id)
    async def _applied(snapshot, **_kwargs):
        return {
            "accepted": True,
            "written": True,
            "payload": dict(snapshot.payload),
            "command": {
                "accepted": True,
                "applied": True,
                "changed": True,
                "reason": "applied",
            },
        }

    monkeypatch.setattr(named_entity_projection, "_apply_snapshot_to_live_room", _applied)
    named_entity_projection.clear_named_entity_projection_reconciler()
    named_entities.clear_named_entity_registry()

    await named_entity_projection.on_entity_registry_changed(
        SimpleNamespace(type="subnet.alias.changed", payload={"webspace_id": webspace_id}),
    )
    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="test_wait",
        refresh=False,
        wait=True,
    )
    await named_entity_projection.request_named_entity_projection(
        webspace_id=default_id,
        reason="test_wait",
        refresh=False,
        wait=True,
    )

    current = named_entity_projection.named_entity_projection_reconciler_snapshot(webspace_id=webspace_id)
    default_current = named_entity_projection.named_entity_projection_reconciler_snapshot(webspace_id=default_id)
    assert current["states"][0]["applied_revision"] == 1
    assert default_current["states"][0]["applied_revision"] == 1
    assert current["pending_total"] == 0
    assert default_current["pending_total"] == 0


@pytest.mark.anyio
async def test_sys_ready_reuses_warm_named_entity_sources(monkeypatch) -> None:
    from adaos.services import named_entity_projection

    webspace_id = f"named-entities-{uuid4().hex}"
    service = named_entities.NamedEntityService(
        static_entities=[
            named_entities.NamedEntityRecord(
                canonical_ref="skill:browsers_skill",
                kind="skill",
                display_name="Browsers Skill",
            )
        ],
        device_inventory_service=_FakeDeviceInventory([]),
        lookup_payload_provider=_empty_lookup_provider,
    )
    calls = {source: 0 for source in (*named_entities.REGISTRY_SOURCES, "workspace_identity")}
    original = service.list_source_entities

    def _counted(source, **kwargs):
        calls[source] += 1
        return original(source, **kwargs)

    async def _applied(snapshot, **_kwargs):
        return {
            "accepted": True,
            "written": True,
            "payload": dict(snapshot.payload),
            "command": {
                "accepted": True,
                "applied": True,
                "changed": True,
                "reason": "applied",
                "room_generation": 1,
            },
        }

    monkeypatch.setattr(service, "list_source_entities", _counted)
    monkeypatch.setattr(named_entities, "get_named_entity_service", lambda: service)
    monkeypatch.setattr(named_entity_projection, "_is_shared_workspace", lambda _webspace_id: True)
    monkeypatch.setattr(named_entity_projection, "_current_live_room_generation", lambda _webspace_id: 1)
    monkeypatch.setattr(named_entity_projection, "_apply_snapshot_to_live_room", _applied)
    named_entity_projection.clear_named_entity_projection_reconciler(webspace_id=webspace_id)
    named_entities.clear_named_entity_registry(webspace_id=webspace_id)

    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="initial",
        refresh=True,
        wait=True,
    )
    assert calls == {"static": 1, "subnet": 1, "devices": 1, "lookups": 0, "workspace_identity": 1}

    await named_entity_projection.on_sys_ready(
        SimpleNamespace(type="sys.ready", payload={"webspace_id": webspace_id})
    )
    await named_entity_projection.request_named_entity_projection(
        webspace_id=webspace_id,
        reason="test_wait",
        refresh=False,
        wait=True,
    )

    assert calls == {"static": 1, "subnet": 1, "devices": 1, "lookups": 0, "workspace_identity": 1}


def test_browser_registry_events_only_invalidate_device_entities() -> None:
    from adaos.services import named_entity_projection

    assert named_entity_projection._registry_invalidation_sources(
        "entity.registry.changed",
        {
            "source": "browser_session",
            "entity_ref": "browser:dev-1::page-1",
            "entity_kind": "device.browser",
        },
    ) == ("devices",)


def test_named_entity_projection_v2_is_keyed_and_idempotent(monkeypatch) -> None:
    import json

    import y_py as Y

    from adaos.services import named_entity_projection

    monkeypatch.delenv("ADAOS_NAMED_ENTITY_LEGACY_PROJECTION", raising=False)
    ydoc = Y.YDoc()
    payload = {
        "webspace_id": "desktop",
        "items": [
            {
                "canonical_ref": "device:member:node-1",
                "kind": "device.member",
                "display_name": "Kitchen Display",
            },
            {
                "canonical_ref": "skill:browsers_skill",
                "kind": "skill",
                "display_name": "Browsers Skill",
            },
        ],
        "summary": {
            "registry_revision": 7,
            "fingerprint": "registry-v7",
            "updated_at": 123.0,
        },
        "conflicts": [
            {
                "locale": "en",
                "normalized": "screen",
                "canonical_refs": ["device:member:node-1", "skill:browsers_skill"],
            }
        ],
    }

    with ydoc.begin_transaction() as txn:
        assert named_entity_projection._write_payload_to_doc(ydoc, txn, payload) is True

    registry = ydoc.get_map("registry")
    v2 = registry.get(named_entity_projection.NAMED_ENTITIES_V2_KEY)
    assert isinstance(v2, Y.YMap)
    assert isinstance(v2.get("entities"), Y.YMap)
    assert isinstance(v2.get("conflicts"), Y.YMap)
    assert registry.get("named_entities") is None
    rendered = json.loads(v2.to_json())
    assert rendered["meta"]["revision"] == 7
    assert rendered["meta"]["projection_version"] == named_entity_projection.NAMED_ENTITIES_PROJECTION_VERSION
    assert rendered["entities"]["device:member:node-1"]["display_name"] == "Kitchen Display"
    assert rendered["conflicts"]["en:screen"]["locale"] == "en"

    with ydoc.begin_transaction() as txn:
        assert named_entity_projection._write_payload_to_doc(ydoc, txn, payload) is False

    changed = dict(payload)
    changed["items"] = [dict(item) for item in payload["items"]]
    changed["items"][0]["display_name"] = "Kitchen Screen"
    changed["summary"] = {
        **payload["summary"],
        "registry_revision": 8,
        "fingerprint": "registry-v8",
    }
    with ydoc.begin_transaction() as txn:
        assert named_entity_projection._write_payload_to_doc(
            ydoc,
            txn,
            changed,
            changed_refs=("device:member:node-1",),
        ) is True

    rendered = json.loads(v2.to_json())
    assert rendered["meta"]["revision"] == 8
    assert rendered["entities"]["device:member:node-1"]["display_name"] == "Kitchen Screen"
    assert rendered["entities"]["skill:browsers_skill"]["display_name"] == "Browsers Skill"

    deleted = dict(changed)
    deleted["items"] = [dict(changed["items"][0])]
    deleted["summary"] = {
        **changed["summary"],
        "registry_revision": 9,
        "fingerprint": "registry-v9",
    }
    with ydoc.begin_transaction() as txn:
        assert named_entity_projection._write_payload_to_doc(
            ydoc,
            txn,
            deleted,
            changed_refs=("skill:browsers_skill",),
        ) is True

    rendered = json.loads(v2.to_json())
    assert rendered["meta"]["revision"] == 9
    assert "skill:browsers_skill" not in rendered["entities"]


@pytest.mark.anyio
async def test_room_ready_reuses_persisted_named_entity_projection(monkeypatch) -> None:
    import y_py as Y

    from adaos.services import named_entity_projection
    from adaos.services.yjs import gateway_ws

    webspace_id = f"named-entities-{uuid4().hex}"
    ydoc = Y.YDoc()
    payload = {
        "webspace_id": webspace_id,
        "items": [],
        "summary": {
            "registry_revision": 7,
            "fingerprint": "registry-v7",
            "updated_at": 123.0,
        },
        "conflicts": [],
    }
    with ydoc.begin_transaction() as txn:
        assert named_entity_projection._write_payload_to_doc(ydoc, txn, payload) is True

    monkeypatch.setattr(
        gateway_ws,
        "y_server",
        SimpleNamespace(rooms={webspace_id: SimpleNamespace(ydoc=ydoc)}),
    )
    monkeypatch.setattr(
        named_entity_projection,
        "_current_live_room_generation",
        lambda _webspace_id: 9,
    )
    named_entity_projection.clear_named_entity_projection_reconciler(
        webspace_id=webspace_id
    )

    result = await named_entity_projection.notify_named_entity_room_ready(webspace_id)

    assert result["persisted_projection_reused"] is True
    assert result["deferred"] is False
    assert result["applied_revision"] == 7
    assert result["applied_room_generation"] == 9
    assert result["last_snapshot_mode"] == "persisted_projection_reused"


def test_named_entity_projection_can_dual_write_legacy_payload(monkeypatch) -> None:
    import y_py as Y

    from adaos.services import named_entity_projection

    monkeypatch.setenv("ADAOS_NAMED_ENTITY_LEGACY_PROJECTION", "1")
    ydoc = Y.YDoc()
    payload = {
        "webspace_id": "desktop",
        "items": [{"canonical_ref": "skill:browsers_skill", "kind": "skill"}],
        "summary": {"registry_revision": 1, "fingerprint": "registry-v1"},
        "conflicts": [],
    }

    with ydoc.begin_transaction() as txn:
        assert named_entity_projection._write_payload_to_doc(ydoc, txn, payload) is True

    registry = ydoc.get_map("registry")
    assert isinstance(registry.get(named_entity_projection.NAMED_ENTITIES_V2_KEY), Y.YMap)
    assert isinstance(registry.get("named_entities"), Y.YMap)
