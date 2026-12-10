from __future__ import annotations

from adaos.services.eventbus import LocalEventBus, emit
from adaos.domain import Event, InvocationRef, normalize_event_envelope


def test_eventbus_emit_enriches_event_envelope_metadata() -> None:
    bus = LocalEventBus()
    events = []
    bus.subscribe("demo.event", lambda event: events.append(event))

    emit(
        bus,
        "demo.event",
        {"value": 1},
        "test",
        source_authority="platform",
        scope={"webspace_id": "desktop"},
        schema="demo.event",
        version=1,
        generate_event_id=True,
        ts=12.0,
    )

    envelope = normalize_event_envelope(events[0])
    assert envelope.type == "demo.event"
    assert envelope.source_authority == "platform"
    assert envelope.scope == {"webspace_id": "desktop"}
    assert envelope.schema == "demo.event"
    assert envelope.version == 1
    assert envelope.event_id


def test_local_eventbus_stamps_current_invocation_ref_without_mutating_event(monkeypatch) -> None:
    admitted = InvocationRef("inv-current", "inv-current", attempt_id="attempt-current")
    forged = InvocationRef("inv-asserted", "inv-asserted")
    monkeypatch.setattr(
        "adaos.services.policy.invocation.current_invocation_ref",
        lambda: admitted,
    )
    bus = LocalEventBus()
    events = []
    bus.subscribe("demo.event", lambda event: events.append(event))
    original = Event(
        type="demo.event",
        payload={
            "value": 1,
            "_meta": {
                "event": {
                    "event_id": "evt-child",
                    "trace_id": "trace-current",
                    "cause_event_id": "evt-parent",
                    "invocation_ref": forged.to_dict(),
                }
            },
        },
        source="test",
        ts=12.0,
    )

    bus.publish(original)

    assert original.payload["_meta"]["event"]["invocation_ref"] == forged.to_dict()
    assert events[0] is not original
    observed = normalize_event_envelope(events[0])
    assert observed.invocation_ref == admitted
    assert observed.event_id == "evt-child"
    assert observed.trace_id == "trace-current"
    assert observed.cause_event_id == "evt-parent"


def test_local_eventbus_preserves_external_ref_without_local_admission(monkeypatch) -> None:
    external = InvocationRef("inv-external", "inv-external", attempt_id="attempt-external")
    monkeypatch.setattr(
        "adaos.services.policy.invocation.current_invocation_ref",
        lambda: None,
    )
    bus = LocalEventBus()
    events = []
    bus.subscribe("demo.event", events.append)
    original = Event(
        type="demo.event",
        payload={"value": 1, "_meta": {"event": {"invocation_ref": external.to_dict()}}},
        source="remote-transport",
        ts=12.0,
    )

    bus.publish(original)

    assert events[0] is original
    assert normalize_event_envelope(events[0]).invocation_ref == external
