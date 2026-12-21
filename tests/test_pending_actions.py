from __future__ import annotations

import sys
import asyncio
import types
import importlib.util
from contextlib import asynccontextmanager, contextmanager
from types import SimpleNamespace

import pytest

if "y_py" not in sys.modules and importlib.util.find_spec("y_py") is None:
    sys.modules["y_py"] = types.SimpleNamespace(
        YDoc=type("YDoc", (), {}),
        encode_state_vector=lambda *args, **kwargs: b"",
        encode_state_as_update=lambda *args, **kwargs: b"",
        apply_update=lambda *args, **kwargs: None,
    )
if "ypy_websocket.ystore" not in sys.modules and importlib.util.find_spec("ypy_websocket.ystore") is None:
    ystore_module = types.ModuleType("ypy_websocket.ystore")
    ystore_module.BaseYStore = type("BaseYStore", (), {})
    ystore_module.YDocNotFound = type("YDocNotFound", (Exception,), {})
    sys.modules["ypy_websocket.ystore"] = ystore_module
if "ypy_websocket" not in sys.modules and importlib.util.find_spec("ypy_websocket") is None:
    pkg = types.ModuleType("ypy_websocket")
    pkg.ystore = sys.modules["ypy_websocket.ystore"]
    sys.modules["ypy_websocket"] = pkg

import adaos.services.pending_actions as pending_actions


class _FakeMap(dict):
    def get(self, key, default=None):  # type: ignore[override]
        return super().get(key, default)

    def set(self, txn, key, value):
        self[key] = value


class _FakeTxn:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class _FakeYDoc:
    def __init__(self):
        self._maps = {"data": _FakeMap()}

    def get_map(self, name: str):
        return self._maps.setdefault(name, _FakeMap())

    def begin_transaction(self):
        return _FakeTxn()


class _FakeBus:
    def __init__(self) -> None:
        self.events: list[object] = []

    def publish(self, event) -> None:
        self.events.append(event)


def _make_ctx() -> SimpleNamespace:
    return SimpleNamespace(
        bus=_FakeBus(),
        config=SimpleNamespace(
            node_id="node-test",
            node_id_value="node-test",
            node_settings=SimpleNamespace(id="node-test"),
        ),
    )


@pytest.fixture
def pending_action_docs(monkeypatch):
    docs: dict[str, _FakeYDoc] = {}

    @contextmanager
    def _get_ydoc(webspace_id: str, **kwargs):
        yield docs.setdefault(webspace_id, _FakeYDoc())

    @asynccontextmanager
    async def _async_get_ydoc(webspace_id: str, **kwargs):
        yield docs.setdefault(webspace_id, _FakeYDoc())

    monkeypatch.setattr(pending_actions, "get_ydoc", _get_ydoc)
    monkeypatch.setattr(pending_actions, "async_get_ydoc", _async_get_ydoc)
    monkeypatch.setattr(pending_actions, "default_webspace_id", lambda: "default")
    return docs


def _publish(ctx: SimpleNamespace, **overrides):
    payload = {
        "ctx": ctx,
        "webspace_id": "default",
        "kind": "nlu.teacher.candidate_confirmation",
        "title": "Confirm command understanding",
        "summary": "Open Face Vision?",
        "producer": {"type": "skill", "skill_id": "nlu_teacher"},
        "actions": ["test", "approve", "refuse", "postpone"],
        "ttl_s": 60,
        "response_topic": "nlp.teacher.candidate.confirmation.response",
        "domain_ref": {"candidate_id": "cand.123"},
    }
    payload.update(overrides)
    return pending_actions.publish_pending_action(**payload)


@pytest.mark.parametrize(("kind", "increment"), [("runtime.action_approval", 1), ("nlu.teacher.candidate_confirmation", 0)])
def test_approval_response_diagnostics_exclude_retries_and_other_actions(pending_action_docs, kind, increment) -> None:
    from adaos.services.policy.live_input_diagnostics import live_policy_input_commit_counts

    ctx = _make_ctx()
    baseline = live_policy_input_commit_counts()["approval_response_commit_total"]
    inputs = {"kind": kind}
    if kind == "runtime.action_approval":
        inputs.update(response_topic="runtime.action_approval.response", actions=["approve", "refuse", "postpone"])
    action = _publish(ctx, **inputs)
    first = pending_actions.respond_pending_action(action["id"], "approve", ctx=ctx, idempotency_key="approval")
    repeat = pending_actions.respond_pending_action(action["id"], "approve", ctx=ctx, idempotency_key="approval")
    assert not first["duplicate"] and repeat["duplicate"]
    assert live_policy_input_commit_counts()["approval_response_commit_total"] == baseline + increment


def test_publish_pending_action_projects_node_aware_action_to_yjs(pending_action_docs) -> None:
    ctx = _make_ctx()

    action = _publish(ctx)

    assert action["producer"]["node_id"] == "node-test"
    assert action["producer"]["instance_id"] == "nlu_teacher@node-test"
    assert action["expires_at"] > action["created_at"]
    allowed = {item["id"]: item for item in action["allowed_actions"]}
    assert allowed["test"]["terminal"] is False
    assert allowed["approve"]["terminal"] is True
    assert allowed["approve"]["label_i18n"]["key"] == "pending_actions.action.approve"

    data = pending_action_docs["default"].get_map("data")
    projection = data.get("pending_actions")
    assert projection["schema_version"] == 1
    assert projection["active"] == [action["id"]]
    assert projection["by_id"][action["id"]]["producer"]["node_id"] == "node-test"

    topics = [event.type for event in ctx.bus.events]
    assert topics == ["pending_actions.created", "pending_actions.changed"]


def test_publish_pending_action_rejects_zero_ttl(pending_action_docs) -> None:
    ctx = _make_ctx()

    with pytest.raises(ValueError, match="ttl_s"):
        _publish(ctx, ttl_s=0)

    assert pending_action_docs == {}


def test_worker_publication_and_cancellation_use_the_live_room_owner(monkeypatch):
    doc = _FakeYDoc()
    calls = []

    @contextmanager
    def live_doc(*args, **kwargs):
        raise RuntimeError("sync_get_ydoc_live_room_requires_owner_handoff")
        yield

    async def submit(ws, mutator, **kwargs):
        calls.append((ws, kwargs))
        # The owner owns the transaction; opening another would be a borrow error.
        doc.begin_transaction = lambda: pytest.fail("nested YDoc transaction")
        return {"applied": True, "mutator_result": mutator(doc, _FakeTxn())}

    monkeypatch.setattr(pending_actions, "get_ydoc", live_doc)
    monkeypatch.setattr(pending_actions, "submit_live_room_mutation", submit)
    ctx = _make_ctx()
    action = _publish(ctx)
    assert len(calls) == 1
    assert doc.get_map("data")["pending_actions"]["active"] == [action["id"]]
    assert [event.type for event in ctx.bus.events] == ["pending_actions.created", "pending_actions.changed"]

    retained = _publish(ctx, action_id=action["id"], retain_existing=True)
    assert retained == action
    assert len(calls) == 2
    assert len(ctx.bus.events) == 2
    with pytest.raises(ValueError, match="pending action already exists"):
        _publish(ctx, action_id=action["id"], retain_existing=True, domain_ref={"candidate_id": "other"})

    closed = pending_actions.cancel_pending_action(action["id"], webspace_id="default", ctx=ctx, reason="ticket_closed")
    assert closed["action"]["status"] == "cancelled"
    assert doc.get_map("data")["pending_actions"]["active"] == []
    assert [event.type for event in ctx.bus.events][-2:] == ["pending_actions.cancelled", "pending_actions.changed"]


def test_async_publication_prefers_live_owner_and_does_not_emit_on_failed_mutation(monkeypatch):
    async def submit(*args, **kwargs):
        return {"applied": False, "reason": "room_generation_changed"}

    monkeypatch.setattr(pending_actions, "submit_live_room_mutation", submit)
    ctx = _make_ctx()
    with pytest.raises(RuntimeError, match="room_generation_changed"):
        asyncio.run(pending_actions.publish_pending_action_async(
            ctx=ctx,
            webspace_id="default",
            kind="nlu.teacher.candidate_confirmation",
            title="Test",
            actions=["test", "approve", "refuse", "postpone"],
            response_topic="nlp.teacher.candidate.confirmation.response",
        ))
    assert ctx.bus.events == []


def test_publish_rejects_unknown_or_unclosed_legacy_family(pending_action_docs) -> None:
    ctx = _make_ctx()

    with pytest.raises(ValueError, match="pending_action_kind_not_admitted"):
        _publish(ctx, kind="application.unknown")
    with pytest.raises(ValueError, match="pending_action_choice_closure_missing"):
        _publish(
            ctx,
            kind="memory.write.review",
            actions=["approve", "refuse", "postpone"],
            response_topic="memory.pending_action.response",
        )

    assert pending_action_docs == {}


def test_publish_rejects_route_or_choice_drift_before_storage(pending_action_docs) -> None:
    ctx = _make_ctx()

    with pytest.raises(ValueError, match="pending_action_response_route_mismatch"):
        _publish(ctx, response_topic="foreign.response")
    with pytest.raises(ValueError, match="pending_action_choice_contract_mismatch"):
        _publish(ctx, actions=["approve", "refuse", "postpone"])

    assert pending_action_docs == {}


def test_response_marks_action_terminal_and_routes_once(pending_action_docs) -> None:
    ctx = _make_ctx()
    action = _publish(ctx)

    result = pending_actions.respond_pending_action(
        action["id"],
        "approve",
        ctx=ctx,
        webspace_id="default",
        responder={"type": "user", "user_id": "owner"},
        response_payload={"source": "test"},
    )

    assert result["terminal"] is True
    assert result["duplicate"] is False
    assert result["response"]["response_action_id"] == "approve"

    projection = pending_action_docs["default"].get_map("data").get("pending_actions")
    stored = projection["by_id"][action["id"]]
    assert stored["status"] == "responded"
    assert projection["active"] == []

    topics = [event.type for event in ctx.bus.events]
    assert topics.count("pending_actions.responded") == 1
    assert topics.count("nlp.teacher.candidate.confirmation.response") == 1

    duplicate = pending_actions.respond_pending_action(
        action["id"],
        "approve",
        ctx=ctx,
        webspace_id="default",
    )

    assert duplicate["duplicate"] is True
    topics = [event.type for event in ctx.bus.events]
    assert topics.count("nlp.teacher.candidate.confirmation.response") == 1


def test_response_to_missing_action_fails_closed(pending_action_docs) -> None:
    ctx = _make_ctx()

    with pytest.raises(ValueError, match="pending action not found"):
        pending_actions.respond_pending_action(
            "pa.missing",
            "approve",
            ctx=ctx,
            webspace_id="default",
        )

    assert [event.type for event in ctx.bus.events] == []


def test_non_terminal_test_action_keeps_pending_action_active(pending_action_docs) -> None:
    ctx = _make_ctx()
    action = _publish(ctx)

    result = pending_actions.respond_pending_action(
        action["id"],
        "test",
        ctx=ctx,
        webspace_id="default",
    )

    assert result["terminal"] is False
    projection = pending_action_docs["default"].get_map("data").get("pending_actions")
    stored = projection["by_id"][action["id"]]
    assert stored["status"] == "pending"
    assert projection["active"] == [action["id"]]
    assert stored["last_response"]["response_action_id"] == "test"


def test_expire_pending_actions_marks_stale_items(pending_action_docs) -> None:
    ctx = _make_ctx()
    action = _publish(ctx)
    stored = pending_action_docs["default"].get_map("data")["pending_actions"]["by_id"][action["id"]]
    stored["expires_at"] = 1

    result = pending_actions.expire_pending_actions(ctx=ctx, webspace_id="default")

    assert [item["id"] for item in result["expired"]] == [action["id"]]
    projection = pending_action_docs["default"].get_map("data").get("pending_actions")
    assert projection["by_id"][action["id"]]["status"] == "expired"
    assert projection["active"] == []
    assert any(event.type == "pending_actions.expired" for event in ctx.bus.events)


def test_list_projects_due_action_as_expired_without_client_command(pending_action_docs) -> None:
    ctx = _make_ctx()
    action = _publish(ctx)
    stored = pending_action_docs["default"].get_map("data")["pending_actions"]["by_id"][action["id"]]
    stored["expires_at"] = 1

    snapshot = pending_actions.list_pending_actions(webspace_id="default")

    assert snapshot["by_id"][action["id"]]["status"] == "expired"
    assert snapshot["active"] == []
    assert snapshot["history_items"][0]["id"] == action["id"]


def test_bounded_query_uses_digest_bound_cursor_and_field_mask(pending_action_docs) -> None:
    ctx = _make_ctx()
    for index in range(3):
        _publish(ctx, action_id=f"pa.page.{index}")

    first = pending_actions.query_pending_actions(
        webspace_id="default",
        limit=2,
        field_mask="summary",
    )
    second = pending_actions.query_pending_actions(
        webspace_id="default",
        limit=2,
        field_mask="summary",
        cursor=first["next_cursor"],
    )

    assert [item["id"] for item in first["items"]] == ["pa.page.2", "pa.page.1"]
    assert [item["id"] for item in second["items"]] == ["pa.page.0"]
    assert first["has_more"] is True
    assert second["next_cursor"] is None
    assert "metadata" not in first["items"][0]
    with pytest.raises(ValueError, match="does not match"):
        pending_actions.query_pending_actions(
            webspace_id="default",
            limit=2,
            field_mask="audit",
            cursor=first["next_cursor"],
        )


def test_bounded_query_cursor_is_invalidated_by_projection_change(pending_action_docs) -> None:
    ctx = _make_ctx()
    _publish(ctx, action_id="pa.change.1")
    _publish(ctx, action_id="pa.change.2")
    first = pending_actions.query_pending_actions(webspace_id="default", limit=1)
    _publish(ctx, action_id="pa.change.3")

    with pytest.raises(ValueError, match="does not match"):
        pending_actions.query_pending_actions(
            webspace_id="default",
            limit=1,
            cursor=first["next_cursor"],
        )


def test_bounded_query_applies_application_and_user_scope_acl(pending_action_docs) -> None:
    ctx = _make_ctx()
    _publish(
        ctx,
        action_id="pa.app.a",
        owner_scope={"webspace_id": "default", "application_id": "app.a"},
    )
    _publish(
        ctx,
        action_id="pa.app.b",
        owner_scope={"webspace_id": "default", "application_id": "app.b"},
    )
    _publish(
        ctx,
        action_id="pa.user.a",
        owner_scope={"webspace_id": "default", "type": "user", "id": "user.a"},
    )

    page = pending_actions.query_pending_actions(
        webspace_id="default",
        principal={"kind": "user", "id": "user.a", "application_id": "app.a"},
    )

    assert {item["id"] for item in page["items"]} == {"pa.app.a", "pa.user.a"}


def test_projection_limit_never_evicts_active_actions(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_PENDING_ACTIONS_MAX_ITEMS", "20")
    projection = {
        "by_id": {
            f"pa.{index}": {"id": f"pa.{index}", "status": "pending"}
            for index in range(21)
        },
        "order": [f"pa.{index}" for index in range(21)],
    }

    snapshot = pending_actions._build_projection(projection, updated_at=1.0)

    assert len(snapshot["active"]) == 21
    assert len(snapshot["by_id"]) == 21


def test_projection_limit_prunes_terminal_before_active(monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_PENDING_ACTIONS_MAX_ITEMS", "20")
    projection = {
        "by_id": {
            "pa.done": {"id": "pa.done", "status": "responded"},
            **{
                f"pa.{index}": {"id": f"pa.{index}", "status": "pending"}
                for index in range(20)
            },
        },
        "order": ["pa.done", *[f"pa.{index}" for index in range(20)]],
    }

    snapshot = pending_actions._build_projection(projection, updated_at=1.0)

    assert "pa.done" not in snapshot["by_id"]
    assert len(snapshot["active"]) == 20


def test_publish_rejects_oversized_payload_before_storage(pending_action_docs, monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_PENDING_ACTION_MAX_BYTES", "1024")
    ctx = _make_ctx()

    with pytest.raises(ValueError, match="pending_action_payload_too_large"):
        _publish(ctx, request_text="x" * 2000)

    assert pending_action_docs["default"].get_map("data").get("pending_actions") is None


def test_publish_enforces_per_producer_outstanding_limit(pending_action_docs, monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_PENDING_ACTION_MAX_OUTSTANDING_PER_PRODUCER", "2")
    ctx = _make_ctx()
    _publish(ctx, action_id="pa.1")
    _publish(ctx, action_id="pa.2")

    with pytest.raises(ValueError, match="pending_action_producer_outstanding_limit"):
        _publish(ctx, action_id="pa.3")

    projection = pending_action_docs["default"].get_map("data")["pending_actions"]
    assert projection["active"] == ["pa.1", "pa.2"]


def test_publish_enforces_quota_for_legacy_producer_id(pending_action_docs, monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_PENDING_ACTION_MAX_OUTSTANDING_PER_PRODUCER", "1")
    ctx = _make_ctx()
    producer = {"type": "skill", "id": "legacy-producer"}
    _publish(ctx, action_id="pa.1", producer=producer)

    with pytest.raises(ValueError, match="pending_action_producer_outstanding_limit"):
        _publish(ctx, action_id="pa.2", producer=producer)


def test_expired_action_does_not_consume_outstanding_quota(pending_action_docs, monkeypatch) -> None:
    monkeypatch.setenv("ADAOS_PENDING_ACTION_MAX_OUTSTANDING_PER_PRODUCER", "1")
    ctx = _make_ctx()
    first = _publish(ctx, action_id="pa.1")
    stored = pending_action_docs["default"].get_map("data")["pending_actions"]["by_id"][first["id"]]
    stored["expires_at"] = 1

    second = _publish(ctx, action_id="pa.2")

    projection = pending_action_docs["default"].get_map("data")["pending_actions"]
    assert projection["by_id"]["pa.1"]["status"] == "expired"
    assert projection["active"] == [second["id"]]


def test_cancel_pending_action_closes_obsolete_action_without_user_response(
    pending_action_docs,
) -> None:
    ctx = _make_ctx()
    action = _publish(ctx)

    result = pending_actions.cancel_pending_action(
        action["id"],
        reason="qualification_superseded",
        ctx=ctx,
        webspace_id="default",
        actor={"type": "system", "system_id": "development_tickets"},
    )

    assert result["duplicate"] is False
    stored = result["snapshot"]["by_id"][action["id"]]
    assert stored["status"] == "cancelled"
    assert stored["cancellation"]["reason"] == "qualification_superseded"
    assert result["snapshot"]["active"] == []
    assert not stored.get("response")
    assert any(event.type == "pending_actions.cancelled" for event in ctx.bus.events)


def test_async_cancellation_preserves_the_first_evidence(pending_action_docs):
    ctx = _make_ctx()
    action = _publish(ctx)
    proof = {"application_id": "sample", "version": "1.2.3"}

    async def run():
        first = await pending_actions.cancel_pending_action_async(
            action["id"], ctx=ctx, webspace_id="default", reason="selected_component_has_no_service",
            evidence=proof,
        )
        repeat = await pending_actions.cancel_pending_action_async(
            action["id"], ctx=ctx, webspace_id="default", reason="another_reason",
        )
        assert not first["duplicate"] and repeat["duplicate"]
        assert repeat["action"]["cancellation"]["evidence"] == proof
        assert repeat["action"]["status"] == "cancelled"
        assert not repeat["action"].get("response")
        assert first["snapshot"]["active"] == []

    asyncio.run(run())


def test_historical_service_fence_cannot_trigger_a_restart(pending_action_docs):
    from adaos.services.applications.runtime_channel import RUNTIME_TRANSITION_PENDING_MESSAGE
    from adaos.services.skill.service_recovery import SERVICE_RECOVERY_KIND

    ctx = _make_ctx()
    action = _publish(
        ctx, kind=SERVICE_RECOVERY_KIND, title="Service recovery needs attention",
        producer={"type": "system", "system_id": "runtime_recovery"},
        domain_ref={"skill_name": "sample", "operation": "restart_service"},
        actions=["retry", "open_diagnostics", "postpone", "dismiss"],
        response_topic="runtime.recovery.service_supervisor.response",
        metadata={"source": "service_supervisor_runtime", "error_type": "RuntimeChannelConflict",
                  "error": RUNTIME_TRANSITION_PENDING_MESSAGE},
    )

    with pytest.raises(ValueError, match="Open Applications"):
        pending_actions.respond_pending_action(action["id"], "retry", ctx=ctx, webspace_id="default")

    stored = pending_actions.list_pending_actions(webspace_id="default")["by_id"][action["id"]]
    assert stored["status"] == "pending"
    assert not stored.get("response")
    assert [event.type for event in ctx.bus.events] == ["pending_actions.created", "pending_actions.changed"]
