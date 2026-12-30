from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
import sys
import threading
import time
import types
from uuid import uuid4

import pytest

from adaos.domain import Event
from adaos.services.eventbus import LocalEventBus
from adaos.services.scenario.node_data_scope import node_scope_data_path

try:
    import y_py  # noqa: F401
except ImportError:
    sys.modules["y_py"] = types.SimpleNamespace(YDoc=object)
try:
    import ypy_websocket  # noqa: F401
except ImportError:
    ystore_mod = types.SimpleNamespace(BaseYStore=object, YDocNotFound=RuntimeError)
    sys.modules["ypy_websocket"] = types.SimpleNamespace(ystore=ystore_mod)
    sys.modules["ypy_websocket.ystore"] = ystore_mod

from adaos.services.router import service as router_service_module
from adaos.services.router.service import RouterService


pytestmark = pytest.mark.anyio


async def _drain_voice_chat_persist(router: RouterService) -> None:
    for _ in range(3):
        append_pending = [
            task
            for task in getattr(router, "_voice_chat_append_tasks", set())
            if task is not None and not task.done()
        ]
        if append_pending:
            await asyncio.gather(*append_pending, return_exceptions=True)
        persist_pending = [
            task
            for task in getattr(router, "_voice_chat_persist_tasks", set())
            if task is not None and not task.done()
        ]
        if persist_pending:
            await asyncio.gather(*persist_pending, return_exceptions=True)
        trace_pending = [
            task
            for task in getattr(router, "_voice_turn_trace_tasks", set())
            if task is not None and not task.done()
        ]
        if trace_pending:
            await asyncio.gather(*trace_pending)
        dialog_pending = [
            task
            for task in getattr(router, "_dialog_state_tasks", {}).values()
            if task is not None and not task.done()
        ]
        if dialog_pending:
            await asyncio.gather(*dialog_pending, return_exceptions=True)
        if not append_pending and not persist_pending and not trace_pending and not dialog_pending:
            return


async def test_hub_lifecycle_notices_survive_restart_and_refresh_general_chat(monkeypatch) -> None:
    from adaos.services import conversation_store
    from adaos.services.agent_context import get_ctx

    ctx = get_ctx()
    config = SimpleNamespace(role="hub", subnet_id="lifecycle-test", node_id="hub-node")
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=config, paths=ctx.paths, sql=ctx.sql))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: lambda: None)
    monkeypatch.setattr(router_service_module, "_voice_snapshot_yroom_ready", lambda _ws: True)
    monkeypatch.setattr(router_service_module, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(router_service_module, "runtime_instance_id", lambda: "hub-before-restart")

    bus = LocalEventBus()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.publish(Event(type="sys.ready", source="lifecycle", ts=1, payload={}))
    for now in (2, 3):
        bus.publish(Event(type="core.update.status", source="core.update", ts=now, payload={
            "state": "countdown", "started_at": 2, "updated_at": now,
        }))
    for topic, now in (("subnet.stopping", 4), ("subnet.stopped", 5)):
        bus.publish(Event(type=topic, source="api", ts=now, payload={"reason": "cli.restart"}))
    assert await bus.wait_for_idle(timeout=5)
    await router.stop()

    monkeypatch.setattr(router_service_module, "runtime_instance_id", lambda: "hub-after-restart")
    bus = LocalEventBus()
    router = RouterService(eventbus=bus, base_dir=Path("."), hub_restarted=True)
    snapshots = []

    def observe_stream(ev: Event):
        if (ev.payload.get("params") or {}).get("feed_scope") == "all":
            snapshots.append(ev.payload["data"]["messages"])

    await router.start()
    bus.subscribe("io.out.stream.publish", observe_stream)
    bus.publish(Event(type="sys.ready", source="lifecycle", ts=6, payload={}))
    assert await bus.wait_for_idle(timeout=5)
    bus.publish(Event(type="webio.stream.subscription.changed", source="test", ts=7, payload={
        "receiver": "voice_chat.messages", "webspace_id": "dev1", "action": "subscribed",
        "params": {"feed_scope": "all"},
    }))
    assert await bus.wait_for_idle(timeout=5)
    before_update = [
        "Hub запущен.", "Обновление Hub запланировано.", "Hub перезапускается.",
        "Hub остановлен.", "Hub перезапущен.",
    ]
    assert [message["text"] for message in snapshots[-1]] == before_update

    bus.publish(Event(type="node.status", source="lifecycle", ts=8, payload={
        "node_id": "hub-node", "subnet_id": "lifecycle-test", "runtime": {"supervisor_runtime": {
            "available": True, "status": {"state": "succeeded", "phase": "validate", "updated_at": 8},
            "attempt": {"requested_at": 2},
        }},
    }))
    assert await bus.wait_for_idle(timeout=5)
    assert [message["text"] for message in snapshots[-1]] == [*before_update, "Обновление Hub завершено."]
    assert all(message["from"] == "system" for message in snapshots[-1])
    assert not conversation_store.list_webspace_projection("dev1")["messages"]
    await router.stop()


async def test_committed_shared_publication_reaches_origin_without_rematerializing_history(monkeypatch):
    from adaos.services import conversation_store, conversation_publication, dialog_runtime
    from adaos.services.agent_context import get_ctx as actual_ctx
    ctx = actual_ctx()
    bus, doc = LocalEventBus(), _Doc()
    monkeypatch.setattr(router_service_module, 'get_ctx', lambda: SimpleNamespace(
        config=SimpleNamespace(node_id='hub-node'), paths=ctx.paths, sql=ctx.sql,
        skill_ctx=ctx.skill_ctx, skills_repo=None, git=None, caps=None, settings=None))
    monkeypatch.setattr(router_service_module, 'load_rules', lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, 'watch_rules', lambda *_args, **_kwargs: lambda: None)
    monkeypatch.setattr(router_service_module, 'async_get_ydoc', lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, 'ystore_write_metadata', lambda **_kwargs: _MetaCtx())
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path('.'))
    await router.start()
    conversation_store.upsert_conversation(conversation_id='shared-result', webspace_id='global', owner='skill:builder_skill')
    conversation_store.upsert_dialog_channel(webspace_id='result-origin', channel_id='builder',
        owner='skill:builder_skill', conversation_id='shared-result')
    dialog_runtime.activate_channel(webspace_id='result-origin', channel_id='builder',
        owner='skill:builder_skill', default_skill='builder_skill', default_tool='chat',
        conversation_id='shared-result', active_agent_id='agent:builder_skill:builder', route_id='voice_chat')
    receipt = conversation_publication.publish(conversation_id='shared-result', webspace_id='global',
        owner='skill:builder_skill', publication_key='saved', text='Saved Alpha',
        channel_id='builder', thread_id='project:one', projection_webspace_id='result-origin', bus=bus)
    assert await bus.wait_for_idle(timeout=5)
    await _drain_voice_chat_persist(router)
    assert conversation_store.get_conversation('shared-result')['webspace_id'] == 'global'
    rows = conversation_store.list_messages('shared-result')
    assert len(rows) == 1 and rows[0]['id'] == receipt['message_id'] and rows[0]['webspace_id'] == 'global'
    messages = doc.get_map('data').get('voice_chat', {}).get('messages', [])
    assert any(row['id'] == receipt['message_id'] for row in messages)
    dialog_runtime.reset_all()


async def test_candidate_router_defers_shared_database_bootstrap_until_promotion(monkeypatch) -> None:
    calls: list[str] = []
    monkeypatch.setattr(router_service_module, "runtime_transition_role", lambda: "candidate")
    monkeypatch.setattr(
        router_service_module.conversation_store,
        "ensure_schema",
        lambda: calls.append("schema") or True,
    )
    monkeypatch.setattr(router_service_module, "_seed_conversation_registry", lambda: calls.append("seed"))
    monkeypatch.setattr(RouterService, "_start_rules_watch", lambda _self: None)
    router = RouterService(eventbus=LocalEventBus(), base_dir=Path("."))

    await router.start()
    assert calls == []
    assert router._conversation_store_active is False

    await router.activate_after_promotion()
    assert calls == ["schema", "seed"]
    assert router._conversation_store_active is True

    await router.activate_after_promotion()
    assert calls == ["schema", "seed"]


async def test_active_router_can_start_while_conversation_registry_refreshes(monkeypatch) -> None:
    entered, finish = threading.Event(), threading.Event()
    calls: list[str] = []

    def seed() -> None:
        entered.set()
        finish.wait(timeout=5.0)
        calls.append("seed")

    monkeypatch.setattr(router_service_module, "runtime_transition_role", lambda: "active")
    monkeypatch.setattr(router_service_module.conversation_store, "ensure_schema", lambda: calls.append("schema"))
    monkeypatch.setattr(router_service_module, "_seed_conversation_registry", seed)
    monkeypatch.setattr(RouterService, "_start_rules_watch", lambda _self: None)
    router = RouterService(eventbus=LocalEventBus(), base_dir=Path("."))
    await router.start(background_registry=True)
    try:
        assert await asyncio.to_thread(entered.wait, 2.0)
        assert router._subscribed is True
        assert calls == ["schema"]
    finally:
        finish.set()
    await router.activate_after_promotion()
    assert calls == ["schema", "seed"]
    await router.stop()


class _Txn:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class _Map(dict):
    def set(self, txn, key, value):  # noqa: ARG002
        self[key] = value

    def to_json(self):
        return dict(self)


class _Doc:
    def __init__(self) -> None:
        self._maps = {"data": _Map()}

    def get_map(self, name: str):
        return self._maps.setdefault(name, _Map())

    def begin_transaction(self):
        return _Txn()


class _AsyncDoc:
    def __init__(self, doc: _Doc) -> None:
        self.doc = doc

    async def __aenter__(self):
        return self.doc

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


@pytest.fixture(autouse=True)
async def _router_test_lifecycle(monkeypatch, anyio_backend):
    """Keep Router unit tests inside their event loop and controlled Yjs port.

    Native document ownership/recovery is covered by the Yjs gateway suites.
    These tests own their buses and must drain them before context teardown.
    """
    routers = []
    documents = {}
    start = RouterService.start

    async def tracked_start(router, **kwargs):
        routers.append(router)
        return await start(router, **kwargs)

    def document(webspace_id="default", *args, **kwargs):
        return _AsyncDoc(documents.setdefault(str(webspace_id), _Doc()))

    monkeypatch.setattr(RouterService, "start", tracked_start)
    monkeypatch.setattr(router_service_module, "selected_application", lambda *args, **kwargs: None)
    monkeypatch.setattr(router_service_module, "async_get_ydoc", document)
    monkeypatch.setattr(router_service_module, "async_read_ydoc", document)
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **kwargs: _MetaCtx())
    yield
    for router in reversed(routers):
        try:
            assert await router.bus.wait_for_idle(timeout=10), router.bus.backlog_snapshot()
            await _drain_voice_chat_persist(router)
        finally:
            await router.stop()


class _SlowAsyncDoc:
    def __init__(
        self,
        doc: _Doc,
        *,
        entered: asyncio.Event,
        release: asyncio.Event,
        exits: list[type[BaseException] | None],
    ) -> None:
        self.doc = doc
        self.entered = entered
        self.release = release
        self.exits = exits

    async def __aenter__(self):
        self.entered.set()
        await self.release.wait()
        return self.doc

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        self.exits.append(exc_type)
        return False


class _MetaCtx:
    async def __aenter__(self):
        return {}

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _SkillCtx:
    def get(self):
        return None

    def set(self, *_args, **_kwargs):
        return None

    def clear(self):
        return None


def _patch_general_agent_name(monkeypatch, label: str = "Домашний ассистент") -> None:
    monkeypatch.setattr(router_service_module, "load_subnet_alias", lambda *, subnet_id=None: label)
    monkeypatch.setattr(router_service_module, "display_subnet_alias", lambda alias, subnet_id: str(alias or "").strip() or label)


async def test_io_out_say_preserves_agent_tts_profile(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "tts-agent-profile-ws"
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="io.out.say",
            source="test",
            ts=1.0,
            payload={
                "text": "Арсений отвечает.",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "active_agent_id": "agent:conversation_companions:arseni",
                    "active_agent_label": "Арсений",
                    "active_agent_gender": "male",
                    "active_agent_voice": "ru-male",
                    "active_agent_icon": "male-outline",
                    "voice_profile": {"gender": "male", "voice": "ru-male", "lang": "ru-RU"},
                    "voice_output_owner": {
                        "kind": "browser",
                        "endpoint_id": "browser:page-1",
                        "label": "Chrome",
                    },
                },
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)

    queue = doc.get_map("data")["tts"]["queue"]
    assert queue
    assert queue[-1]["voice"] == "ru-male"
    assert queue[-1]["voice_gender"] == "male"
    assert queue[-1]["active_agent_id"] == "agent:conversation_companions:arseni"
    assert queue[-1]["active_agent_gender"] == "male"
    assert queue[-1]["voice_profile"]["gender"] == "male"
    assert queue[-1]["voice_output_owner"] == {
        "kind": "browser",
        "endpoint_id": "browser:page-1",
        "label": "Chrome",
    }


async def test_voice_chat_user_ignores_other_target_node(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="member-local")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    seen: list[object] = []
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen.append(ev))
    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Berlin",
                "webspace_id": "default",
                "target_node_id": "member-remote",
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    assert seen == []


def test_builder_transport_integrity_guard_is_scoped_to_builder() -> None:
    valid_russian = "\u041f\u043e\u043a\u0430\u0436\u0438 \u0442\u0435\u043a\u0443\u0449\u0438\u0439 \u043f\u0440\u043e\u0435\u043a\u0442"

    assert (
        router_service_module._builder_transport_integrity_error(
            valid_russian,
            meta={"active_agent_id": "agent:builder_skill:builder"},
        )
        is None
    )
    assert (
        router_service_module._builder_transport_integrity_error(
            "????? ??????",
            dialog_channel_id="builder",
        )
        == "suspicious_question_mark_run"
    )
    assert (
        router_service_module._builder_transport_integrity_error(
            "really????",
            dialog_channel_id="general",
        )
        is None
    )


async def test_builder_transport_corruption_is_rejected_before_user_persistence(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "builder-utf8-guard-ws"
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    seen_nlu: list[Event] = []
    seen_chat: list[Event] = []
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))
    bus.subscribe("io.out.chat.append", lambda ev: seen_chat.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "????? ?????? ???????",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "dialog_channel_id": "builder",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert len(seen_chat) == 1
    rejection = seen_chat[0].payload
    assert rejection["from"] == "hub"
    assert rejection["_meta"]["transport_integrity"] == "rejected"
    assert rejection["_meta"]["transport_integrity_reason"] == "suspicious_question_mark_run"
    assert rejection["_meta"]["skip_voice_chat"] is True
    assert "????" not in json.dumps(rejection, ensure_ascii=False)


async def test_voice_chat_not_obtained_uses_skill_fallback(monkeypatch) -> None:
    bus = LocalEventBus()
    calls: list[tuple[str, dict[str, object]]] = []
    class _SkillCtx:
        def get(self):
            return None
        def set(self, *_args, **_kwargs):
            return None
        def clear(self):
            return None
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="member-local",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.delenv("ADAOS_VOICE_CHAT_INTENT_DEMO", raising=False)
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))

    def _run_voice_fallback(_skill, _tool, payload, **_opts):
        meta = payload.get("_meta") if isinstance(payload.get("_meta"), dict) else {}
        meta["suppress_teacher_bridge"] = True
        calls.append((payload["text"], dict(meta)))
        return {"ok": True, "reply": "ok"}

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_voice_fallback),
    )
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    event_payload = {
        "text": "какая погода в москве",
        "reason": "no_intent",
        "_meta": {"route_id": "voice_chat", "webspace_id": "default"},
    }
    bus.publish(Event(type="nlp.intent.not_obtained", source="test", ts=1.0, payload=event_payload))

    await bus.wait_for_idle(timeout=1.0)
    assert calls == [
        (
            "какая погода в москве",
            {"route_id": "voice_chat", "webspace_id": "default", "suppress_teacher_bridge": True},
        )
    ]
    assert "suppress_teacher_bridge" not in event_payload["_meta"]


async def test_voice_chat_teacher_only_evidence_skips_duplicate_dialog_fallback(
    monkeypatch,
) -> None:
    bus = LocalEventBus()
    calls: list[object] = []
    replies: list[Event] = []

    class _SkillCtx:
        def get(self):
            return None

        def set(self, *_args, **_kwargs):
            return None

        def clear(self):
            return None

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-local",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None)
    )
    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(
            run_tool=lambda *_args, **_kwargs2: calls.append(object())
        ),
    )
    monkeypatch.setattr(
        router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object()
    )
    bus.subscribe("io.out.chat.append", lambda event: replies.append(event))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="nlp.intent.not_obtained",
            source="android.nlu.rasa",
            ts=1.0,
            payload={
                "text": "unmapped mobile utterance",
                "reason": "low_confidence",
                "_meta": {
                    "route_id": "voice_chat",
                    "webspace_id": "desktop",
                    "nlu_teacher_only": True,
                },
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    assert calls == []
    assert replies == []


async def test_voice_chat_not_obtained_prefers_skill_fallback_before_teacher(monkeypatch) -> None:
    bus = LocalEventBus()
    calls: list[dict[str, object]] = []
    teacher_calls: list[object] = []

    class _SkillCtx:
        def get(self):
            return None

        def set(self, *_args, **_kwargs):
            return None

        def clear(self):
            return None

    async def _request_existing_candidate_confirmation(*_args, **_kwargs):
        teacher_calls.append(object())
        return True

    teacher_module = types.SimpleNamespace(
        request_existing_candidate_confirmation=_request_existing_candidate_confirmation,
    )
    monkeypatch.setitem(
        sys.modules,
        "adaos.services.nlu.teacher_confirmation_runtime",
        teacher_module,
    )
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="member-local",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.delenv("ADAOS_VOICE_CHAT_INTENT_DEMO", raising=False)
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(
            run_tool=lambda _skill, _tool, payload, **opts: calls.append((dict(payload), dict(opts)))
            or {"ok": True, "reply": "ok"}
        ),
    )
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="nlp.intent.not_obtained",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Berlin",
                "reason": "no_intent_mapping",
                "_meta": {"route_id": "voice_chat", "webspace_id": "desktop"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    assert calls == [
        (
            {
                "text": "weather in Berlin",
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat", "webspace_id": "desktop"},
            },
            {"bypass_yjs_guard": True},
        )
    ]
    assert teacher_calls == []


async def test_voice_chat_not_obtained_prefers_skill_fallback_during_intent_demo(monkeypatch) -> None:
    bus = LocalEventBus()
    calls: list[dict] = []

    class _SkillCtx:
        def get(self):
            return None

        def set(self, *_args, **_kwargs):
            return None

        def clear(self):
            return None

    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "1")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="member-local",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(
            run_tool=lambda _skill, _tool, payload, **opts: calls.append((dict(payload), dict(opts))) or {"ok": True}
        ),
    )
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="nlp.intent.not_obtained",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Moscow",
                "reason": "no_intent_mapping",
                "_meta": {"route_id": "voice_chat", "webspace_id": "default"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    assert calls == [
        (
            {
                "text": "weather in Moscow",
                "webspace_id": "default",
                "_meta": {"route_id": "voice_chat", "webspace_id": "default"},
            },
            {"bypass_yjs_guard": True},
        )
    ]


async def test_voice_chat_not_obtained_routes_active_dialog_followup(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    calls: list[tuple[str, str, dict, dict]] = []
    webspace_id = "companion-dialog-ws"

    class _SkillCtx:
        def get(self):
            return None

        def set(self, *_args, **_kwargs):
            return None

        def clear(self):
            return None

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="member-local",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "dialog reply",
            "dialog": {
                "dialog_channel_id": "conversational",
                "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
                "owner": "skill:conversation_companions",
                "default_tool": "conversation_companions.talk",
                "active_agent_id": "agent:conversation_companions:arseni",
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        route_id="voice_chat",
    )

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="nlp.intent.not_obtained",
            source="test",
            ts=1.0,
            payload={
                "text": "let us discuss my launch plan",
                "reason": "no_intent_mapping",
                "request_id": "req.dialog-followup",
                "_meta": {"route_id": "voice_chat", "webspace_id": webspace_id},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    turn_trace_id = calls[0][2]["_meta"]["turn_trace_id"]
    assert str(turn_trace_id).startswith("trace.")
    assert calls[0][0:2] == ("conversation_companions", "talk")
    assert calls[0][3] == {"bypass_yjs_guard": True}
    assert calls[0][2]["text"] == "let us discuss my launch plan"
    assert calls[0][2]["webspace_id"] == webspace_id
    assert calls[0][2]["conversation_id"] == f"conv.skill.conversation_companions.default.{webspace_id}"
    assert calls[0][2]["dialog_channel_id"] == "conversational"
    assert calls[0][2]["conversation_context"]["conversation_id"] == calls[0][2]["conversation_id"]
    scheduled_at = calls[0][2]["_meta"].pop("_router_tool_scheduled_at")
    assert isinstance(scheduled_at, float)
    assert calls[0][2]["_meta"] == {
        "route_id": "voice_chat",
        "webspace_id": webspace_id,
        "turn_trace_id": turn_trace_id,
        "dialog_channel_id": "conversational",
        "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
        "conversation_owner": "skill:conversation_companions",
        "active_agent_id": "agent:conversation_companions:arseni",
    }
    dialog_runtime.reset_all()


async def test_voice_chat_not_obtained_exits_active_dialog(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    messages: list[dict] = []
    calls: list[object] = []
    webspace_id = "companion-exit-ws"

    class _SkillCtx:
        def get(self):
            return None

        def set(self, *_args, **_kwargs):
            return None

        def clear(self):
            return None

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="member-local",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=lambda *_args, **_opts: calls.append(object()) or {"ok": True}),
    )
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        route_id="voice_chat",
    )

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("io.out.chat.append", lambda ev: messages.append(dict(ev.payload or {})))

    bus.publish(
        Event(
            type="nlp.intent.not_obtained",
            source="test",
            ts=1.0,
            payload={
                "text": "\u0432 \u043e\u0431\u0449\u0438\u0439 \u0440\u0435\u0436\u0438\u043c",
                "reason": "no_intent_mapping",
                "request_id": "req.dialog-exit",
                "_meta": {"route_id": "voice_chat", "webspace_id": webspace_id},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    assert calls == []
    assert dialog_runtime.get_active_channel(webspace_id) is None
    assert any(item.get("from") == "hub" and item.get("_meta", {}).get("route_id") == "voice_chat" for item in messages)
    dialog_runtime.reset_all()


def test_voice_chat_data_path_is_node_scoped() -> None:
    assert node_scope_data_path("data/voice_chat", "member-1") == "data/nodes/member-1/voice_chat"


async def test_voice_chat_open_projects_general_dialog_state(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    _patch_general_agent_name(monkeypatch)
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn_home")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="voice.chat.open",
            source="test",
            ts=1.0,
            payload={
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    dialog = doc.get_map("data")["dialog"]
    assert dialog["active_channel_id"] == "general"
    assert dialog["active_agent"]["id"] == "agent:core:general"
    assert dialog["active_agent"]["label"] == "Домашний ассистент"
    assert dialog["active_agent"]["voice_profile"]["gender"] == "male"
    assert [item["id"] for item in dialog["channels"][:2]] == ["general", "conversational"]


async def test_browser_session_projects_dialog_roster_without_media_route(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn_home")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="browser.session.changed",
            source="test",
            ts=1.0,
            payload={"webspace_id": "desktop", "connection_state": "connected"},
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    dialog = doc.get_map("data")["dialog"]
    agents = {item["id"]: item for item in dialog["agents"]}
    assert "agent:core:general" not in agents
    assert "agent:conversation_companions:arseni" in agents
    assert agents["agent:conversation_companions:arseni"]["gender"] == "male"
    assert "agent:builder_skill:builder" in agents
    assert [item["id"] for item in dialog["agents"][:4]] == [
        "agent:conversation_companions:arseni",
        "agent:conversation_companions:nika",
        "agent:conversation_companions:mira",
        "agent:builder_skill:builder",
    ]
    assert router._media_route_webspaces == set()


async def test_webspace_reload_reprojects_dialog_roster_after_materialization(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn_home")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="desktop.webspace.reloaded",
            source="scenario.webspace_runtime",
            ts=1.0,
            payload={
                "webspace_id": "desktop",
                "scenario_id": "web_desktop",
                "action": "scenario_switch_rebuild",
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    dialog = doc.get_map("data")["dialog"]
    agents = {item["id"]: item for item in dialog["agents"]}
    assert "agent:conversation_companions:arseni" in agents
    assert "agent:conversation_companions:nika" in agents
    assert "agent:conversation_companions:mira" in agents
    assert "agent:builder_skill:builder" in agents


async def test_dialog_projection_is_non_blocking_and_does_not_cancel_slow_ydoc(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    entered = asyncio.Event()
    release = asyncio.Event()
    exits: list[type[BaseException] | None] = []
    webspace_id = "dialog-slow-projection-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_YJS_TIMEOUT_S", "0.05")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    async def _no_live_room(*_args, **_kwargs):
        return {"accepted": False, "applied": False, "reason": "room_not_ready"}

    monkeypatch.setattr(router_service_module, "submit_live_room_mutation", _no_live_room)
    monkeypatch.setattr(
        router_service_module,
        "async_get_ydoc",
        lambda *_args, **_kwargs: _SlowAsyncDoc(
            doc,
            entered=entered,
            release=release,
            exits=exits,
        ),
    )
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.publish(
        Event(
            type="dialog.channel.activated",
            source="test",
            ts=1.0,
            payload={"webspace_id": webspace_id},
        )
    )

    assert await bus.wait_for_idle(timeout=0.2)
    # Snapshot assembly now runs outside the owner loop and may wait for the
    # serialized conversation-store worker before it reaches the YDoc write.
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    await asyncio.sleep(0.08)
    assert exits == []
    assert any(not task.done() for task in router._dialog_state_tasks.values())

    release.set()
    await _drain_voice_chat_persist(router)
    assert exits == [None]
    assert doc.get_map("data")["dialog"]["webspace_id"] == webspace_id


def test_general_agent_registry_uses_subnet_alias_without_ada_alias(monkeypatch) -> None:
    _patch_general_agent_name(monkeypatch)
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn_home")),
    )
    projection = router_service_module._general_agent_projection()

    assert projection["id"] == "agent:core:general"
    assert projection["label"] == "Домашний ассистент"
    assert projection["gender"] == "male"
    assert projection["voice"] == "ru-male"
    assert "Домашний ассистент" in projection["aliases"]
    assert "Ада" not in projection["aliases"]
    assert "Ada" not in projection["aliases"]


async def test_dialog_channel_select_conversational_activates_companion(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict]] = []
    webspace_id = "dialog-select-ws"
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(node_id="hub-node"),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **_opts):
        calls.append((skill, tool, dict(payload)))
        return {
            "ok": True,
            "message": "started",
            "dialog": {
                "dialog_channel_id": "conversational",
                "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
                "owner": "skill:conversation_companions",
                "default_tool": "conversation_companions.talk",
                "active_agent_id": "agent:conversation_companions:arseni",
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="dialog.channel.select",
            source="test",
            ts=1.0,
            payload={
                "channel_id": "conversational",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    dialog = doc.get_map("data")["dialog"]
    assert calls[0][0:2] == ("conversation_companions", "start")
    assert calls[0][2]["webspace_id"] == webspace_id
    assert dialog["active_channel_id"] == "conversational"
    assert dialog["active_channel"]["default_tool"] == "talk"
    dialog_runtime.reset_all()


async def test_dialog_channel_select_supports_builder_and_persisted_skill_channels(monkeypatch) -> None:
    from adaos.services import conversation_store, dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "dialog-dynamic-ws"
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    conversation_store.ensure_schema()
    conversation_store.upsert_dialog_channel(
        webspace_id=webspace_id,
        channel_id="research",
        label="Research",
        owner="skill:research_assistant",
        conversation_id=f"conv.skill.research_assistant.default.{webspace_id}",
        default_skill="research_assistant",
        default_tool="chat",
        route_id="voice_chat",
    )
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="dialog.channel.select",
            source="test",
            ts=1.0,
            payload={
                "channel_id": "builder",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0), "Channel activation must finish before its state is inspected"
    await _drain_voice_chat_persist(router)
    builder_state = dialog_runtime.get_active_channel(webspace_id)
    assert builder_state is not None
    assert builder_state.channel_id == "builder"
    assert builder_state.default_skill == "builder_skill"
    assert doc.get_map("data")["dialog"]["active_channel_id"] == "builder"
    builder_row = conversation_store.get_dialog_channel(webspace_id, "builder")
    assert builder_row is not None
    assert builder_row["meta"].get("manifest_validated") is True or builder_row["meta"].get("contract_validated") is True
    assert builder_row["meta"]["source"] in {"skill:builder_skill.skill_yaml", "core:builder_dialog"}
    assert "dialog.visible_tail" in builder_row["meta"]["renderer_capabilities"]["targets"]

    bus.publish(
        Event(
            type="dialog.channel.select",
            source="test",
            ts=2.0,
            payload={
                "channel_id": "research",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    research_state = dialog_runtime.get_active_channel(webspace_id)
    assert research_state is not None
    assert research_state.channel_id == "research"
    assert research_state.owner == "skill:research_assistant"
    dialog = doc.get_map("data")["dialog"]
    assert dialog["active_channel_id"] == "research"
    assert "builder" in {item["id"] for item in dialog["channels"]}
    assert "research" in {item["id"] for item in dialog["channels"]}
    dialog_runtime.reset_all()


@pytest.mark.parametrize(('verified_user', 'slow_builder'), [(True, False), (False, False), (True, True)])
async def test_voice_chat_addressed_builder_routes_to_builder_skill(monkeypatch, verified_user, slow_builder) -> None:
    from adaos.services import conversation_store, dialog_runtime
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import current_caller, verified_caller

    bus = LocalEventBus()
    observed_callers = []
    publish = bus.publish
    owner = SubjectRef('user', 'verified-builder-owner') if verified_user else None

    def publish_from_ingress(event):
        if event.type == 'voice.chat.user':
            from adaos.services.policy.invocation import verified_invocation
            with verified_caller(owner), verified_invocation(
                    request_id="browser-turn", idempotency_key="browser-turn", webspace_id=webspace_id,
                    conversation_actor_id=owner.ref() if owner else None):
                publish(event)
        else:
            publish(event)

    bus.publish = publish_from_ingress
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    seen_nlu: list[Event] = []
    seen_stream: list[Event] = []
    webspace_id = "builder-addressed-ws"
    allow_builder_result = threading.Event()
    acknowledgement_visible = asyncio.Event()
    from adaos.services import conversation_inference, conversation_inference_delivery
    monkeypatch.setattr(conversation_inference, "VISIBLE_DELAY", .01)
    accepted = threading.Event()

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "_voice_snapshot_yroom_ready", lambda _ws: True)

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        if verified_user and not slow_builder:
            from adaos.services import conversation_links
            from adaos.services.policy.invocation import dialog_source_message_id
            source = dialog_source_message_id(webspace_id)
            assert source == payload["_meta"]["source_message_id"]
            original = conversation_store.owned_user_turn(source, webspace_id=webspace_id,
                                                         channel_id="builder", owner=conversation_links.BUILDER_OWNER)
            assert original["thread_id"] == conversation_links.builder_intake_thread(webspace_id, owner.ref())
            assert original["text"] == "Строитель, создадим приложение список покупок"
        if slow_builder:
            conversation_inference.record(payload["_meta"]["source_message_id"], "confirmed-job", 0,
                                          "subscription", "ru", owner.ref())
            accepted.set()
            assert allow_builder_result.wait(timeout=10)
        return {
            "ok": True,
                "message": "builder draft created",
            "dialog": {
                "dialog_channel_id": "builder",
                "conversation_id": f"conv.skill.builder_skill.default.{webspace_id}",
                "owner": "skill:builder_skill",
                "default_tool": "builder_skill.chat",
                "active_agent_id": "agent:builder_skill:builder",
                "active_agent_label": "Строитель",
                "active_agent": {
                    "id": "agent:builder_skill:builder",
                    "label": "Строитель",
                    "owner": "skill:builder_skill",
                    "kind": "skill_agent",
                    "gender": "male",
                    "voice": "ru-male",
                    "icon": "construct-outline",
                },
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        active_agent_label="Арсений",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    def observe_stream(ev: Event):
        seen_stream.append(ev)
        data = ev.payload.get("data") or {}
        if (ev.payload.get("params") or {}).get("feed_scope") == "agent" and any(
            message.get("transient") is True for message in data.get("messages", [])
        ):
            acknowledgement_visible.set()

    bus.subscribe("io.out.stream.publish", observe_stream)

    bus.publish(
        Event(
            type="webio.stream.subscription.changed",
            source="test",
            ts=0.5,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": webspace_id,
                "action": "subscribed",
                "params": {
                    "feed_scope": "agent",
                    "dialog_channel_id": "builder",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            },
        )
    )
    bus.publish(
        Event(
            type="webio.stream.subscription.changed",
            source="test",
            ts=0.6,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": webspace_id,
                "action": "subscribed",
                "params": {"feed_scope": "all"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=10.0)
    seen_stream.clear()

    original_to_thread = router_service_module.asyncio.to_thread
    builder_ran_in_thread = False

    async def _guard_runtime_tool_to_thread(func, *args, **kwargs):
        if getattr(func, "__name__", "") == "_call_runtime_skill_tool" and args and args[0] == "builder_skill":
            nonlocal builder_ran_in_thread
            builder_ran_in_thread = True
            def checked_worker():
                observed_callers.append(current_caller())
                return func(*args, **kwargs)
            return await original_to_thread(checked_worker)
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(router_service_module.asyncio, "to_thread", _guard_runtime_tool_to_thread)

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "Строитель, создадим приложение список покупок",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    if slow_builder:
        try:
            assert await asyncio.to_thread(accepted.wait, 6)
            await asyncio.sleep(.02)
            assert conversation_inference_delivery.reconcile_once(bus)
            await asyncio.wait_for(acknowledgement_visible.wait(), timeout=6)
            await _drain_voice_chat_persist(router)
            trace = conversation_store.get_turn_trace(calls[0][2]["_meta"]["turn_trace_id"])
            assert trace["status"] == "started"
        finally:
            allow_builder_result.set()
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert builder_ran_in_thread is True
    assert observed_callers == [owner]
    assert calls
    assert calls[0][0:2] == ("builder_skill", "chat")
    assert calls[0][2]["text"] == "создадим приложение список покупок"
    assert calls[0][2]["_meta"]["dialog_channel_id"] == "builder"
    source_message_id = calls[0][2]["_meta"]["source_message_id"]
    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert any(row["id"] == source_message_id and row["from"] == "user" for row in messages), messages
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "builder"
    assert state.default_skill == "builder_skill"
    assert state.active_agent_id == "agent:builder_skill:builder"
    assert doc.get_map("data")["dialog"]["active_channel_id"] == "builder"
    builder_messages = doc.get_map("data")["voice_chat"]["messages"]
    assert builder_messages[0]["active_agent_id"] == "agent:builder_skill:builder"
    assert conversation_store.get_message(source_message_id)["conversation_id"] == state.conversation_id
    assert all(row["conversation_id"] == state.conversation_id for row in builder_messages)
    assert acknowledgement_visible.is_set() == slow_builder
    if slow_builder:
        waiting = [m for ev in seen_stream for m in ev.payload.get("data", {}).get("messages", []) if m.get("transient")]
        assert waiting and all(m["text"] == conversation_inference.notice("processing","ru") for m in waiting)
        reply = next(m for m in builder_messages if m.get("text") == "builder draft created")
        assert reply["id"] == waiting[0]["id"]
        assert not any(m.get("transient") for m in conversation_store.list_messages(state.conversation_id))
    assert any(
        item.get("from") == "hub" and item.get("text") == "builder draft created"
        for item in builder_messages
    )
    addressed_streams = [
        event.payload
        for event in seen_stream
        if (event.payload.get("params") or {}).get("feed_scope") == "agent"
        and (event.payload.get("params") or {}).get("dialog_channel_id") == "builder"
        and (event.payload.get("params") or {}).get("active_agent_id") == "agent:builder_skill:builder"
    ]
    assert any(
        any(item.get("from") == "hub" and item.get("text") == "builder draft created" for item in payload["data"]["messages"])
        for payload in addressed_streams
    )
    aggregate_streams = [
        event.payload
        for event in seen_stream
        if (event.payload.get("params") or {}).get("feed_scope") == "all"
    ]
    assert any(
        any(item.get("from") == "hub" and item.get("text") == "builder draft created" for item in payload["data"]["messages"])
        for payload in aggregate_streams
    )
    dialog_runtime.reset_all()


@pytest.mark.parametrize("runtime", ["workspace", "trial", "catalog_busy"])
async def test_voice_chat_requested_builder_channel_routes_without_nlu(monkeypatch, runtime) -> None:
    from adaos.services import conversation_store, dialog_runtime
    from adaos.services.agent_context import get_ctx as actual_ctx
    from adaos.services.nlu import teacher_confirmation_runtime, voice_control

    def forbidden(*args, **kwargs):
        pytest.fail("A free Builder turn reached a text matcher or Rasa")

    monkeypatch.setattr(voice_control, "detect_voice_control_intent", forbidden)
    monkeypatch.setattr(teacher_confirmation_runtime, "should_consume_voice_confirmation_answer", forbidden)
    monkeypatch.setattr(dialog_runtime, "repair_state_for_input", forbidden)
    monkeypatch.setattr(dialog_runtime, "is_exit_text", forbidden)
    monkeypatch.setattr(router_service_module, "correct_light_text", forbidden)

    ctx = actual_ctx()
    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    seen_nlu: list[Event] = []
    notices: list[Event] = []
    webspace_id = "builder-requested-ws"

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=ctx.paths,
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=ctx.sql,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [
        {"target": {"io_type": "telegram", "node_id": "this"}}])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "builder handled",
            "dialog": {
                "dialog_channel_id": "builder",
                "conversation_id": "conv.skill.builder_skill.default",
                "owner": "skill:builder_skill",
                "default_tool": "builder_skill.chat",
                "active_agent_id": "agent:builder_skill:builder",
            },
        }

    if runtime == "trial":
        trial_ctx = SimpleNamespace()
        def trial_tool(*args, **kwargs):
            assert actual_ctx() is trial_ctx
            return _run_tool(*args, **kwargs)
        def exact(_ctx, desk, app, release, kind, component, *, workspace_classified):
            assert (desk, app, release, kind, component) == (webspace_id, "adaos_builder", "exact-release", "skill", "builder_skill")
            return SimpleNamespace(ready_manager=lambda _skill: SimpleNamespace(ctx=trial_ctx, run_tool=trial_tool))
        authority = SimpleNamespace(application_id="adaos_builder", release_digest="exact-release", runtime_root_ref="trial:candidate")
        monkeypatch.setattr(router_service_module, "selected_application", lambda *a, **k: authority)
        monkeypatch.setattr(router_service_module, "selected_trial_exact", exact)
    if runtime == "catalog_busy":
        from adaos.services.policy import invocation
        from adaos.services.builder import dialogue_ingress
        from adaos.services.mutation_lock import MutationLockTimeout

        busy_source = "m.dialog.catalog-busy-test"
        monkeypatch.setattr(invocation, "dialog_source_message_id", lambda _ws: busy_source)
        def busy(*args, **kwargs):
            raise MutationLockTimeout("registry projection is busy")
        monkeypatch.setattr(dialogue_ingress, "route_thread", busy)
    monkeypatch.setattr(router_service_module, "SkillManager", lambda **_kwargs: SimpleNamespace(
        run_tool=_run_tool if runtime == "workspace" else forbidden, run_dev_tool=forbidden))
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    async def ignore_notify(_event):
        notices.append(_event)
    monkeypatch.setattr(router, "_handle_notify_event", ignore_notify)
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))
    bus.subscribe("ui.notify", lambda ev: notices.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "Объясни слово «стоп». Ничего не отменяй.",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "capture_id": "voice-capture",
                    "dialog_channel_id": "builder",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    if runtime == "catalog_busy":
        assert not calls
        retained = conversation_store.get_message(busy_source)
        assert retained and retained["text"] == "Объясни слово «стоп». Ничего не отменяй."
        assert retained["_meta"]["builder_route_resolution"] == "registry_busy"
        replies = conversation_store.list_messages(retained["conversation_id"])
        assert any("No model or work was started" in m["text"] or "Модель и работа не запускались" in m["text"] for m in replies)
        await router.stop()
        dialog_runtime.reset_all()
        return
    assert calls
    assert calls[0][0:2] == ("builder_skill", "chat")
    assert calls[0][2]["text"] == "Объясни слово «стоп». Ничего не отменяй."
    assert calls[0][2]["_meta"]["dialog_channel_id"] == "builder"
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "builder"
    assert state.default_skill == "builder_skill"
    tail = doc.get_map("data")["dialog"]["visible_tail"]
    messages = conversation_store.list_messages(tail["conversation_id"])
    assert sum(message["text"] == "builder handled" for message in messages) == 1
    visible = tail["messages"]
    assert sum(message["text"] == "builder handled" for message in visible) == 1
    # A browser reply reaches its local view. A legacy notification rule alone
    # cannot authorize another delivery outside the publication outbox.
    assert notices == []
    await router.stop()
    dialog_runtime.reset_all()


async def test_voice_chat_requested_builder_channel_refreshes_stale_active_tool(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    webspace_id = "builder-stale-active-ws"

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "builder handled",
            "dialog": {
                "dialog_channel_id": "builder",
                "conversation_id": f"conv.skill.builder_skill.default.{webspace_id}",
                "owner": "skill:builder_skill",
                "default_tool": "builder_skill.chat",
                "active_agent_id": "agent:builder_skill:builder",
            },
        }

    monkeypatch.setattr(router_service_module, "SkillManager", lambda **_kwargs: SimpleNamespace(run_tool=_run_tool))
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="builder",
        owner="skill:builder_skill",
        default_skill="builder_skill",
        default_tool="talk",
        conversation_id=f"conv.skill.builder_skill.default.{webspace_id}",
        active_agent_id="agent:builder_skill:builder",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "refresh the workbench",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "dialog_channel_id": "builder",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert calls
    assert calls[0][0:2] == ("builder_skill", "chat")
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.default_tool == "chat"
    dialog_runtime.reset_all()


async def test_voice_chat_requested_builder_channel_uses_authoritative_dev_runtime(monkeypatch, tmp_path) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, str]] = []
    seen_nlu: list[Event] = []
    webspace_id = "builder-dev-runtime-ws"
    dev_skills_root = tmp_path / "dev" / "skills"
    (dev_skills_root / "builder_skill").mkdir(parents=True)

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path("."), dev_skills_dir=lambda: dev_skills_root),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(router_service_module, "_dialog_runtime_uses_dev_webspace", lambda value: value == webspace_id)

    class _Mgr:
        def run_tool(self, skill, tool, payload, **_opts):
            raise AssertionError("Workspace runtime must not handle a DEV-webspace dialog")

        def run_dev_tool(self, skill, tool, payload):
            calls.append((skill, tool, dict(payload), "dev"))
            return {
                "ok": True,
                "message": "dev builder handled",
                "dialog": {
                    "dialog_channel_id": "builder",
                    "conversation_id": f"conv.skill.builder_skill.default.{webspace_id}",
                    "owner": "skill:builder_skill",
                    "default_tool": "builder_skill.chat",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            }

    monkeypatch.setattr(router_service_module, "SkillManager", lambda **_kwargs: _Mgr())
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "создадим приложение список покупок",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "dialog_channel_id": "builder",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            },
        )
    )
    await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert [call[3] for call in calls] == ["dev"]
    assert calls[0][0:2] == ("builder_skill", "chat")
    assert calls[0][2]["text"] == "создадим приложение список покупок"
    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert any(item["text"] == "dev builder handled" for item in messages)
    dialog_runtime.reset_all()


async def test_voice_chat_requested_builder_channel_does_not_fall_back_to_nlu_when_tool_missing(monkeypatch, tmp_path) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    seen_nlu: list[Event] = []
    webspace_id = "builder-missing-runtime-ws"

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path("."), dev_skills_dir=lambda: tmp_path),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(*_args, **_kwargs):
        raise RuntimeError("no versions installed")

    (tmp_path / "builder_skill").mkdir()
    monkeypatch.setattr(router_service_module, "SkillManager", lambda **_kwargs: SimpleNamespace(
        run_tool=_run_tool, run_dev_tool=lambda *a, **k: pytest.fail("A failed installed Builder invoked DEV")))
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "создадим приложение список покупок",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "dialog_channel_id": "builder",
                    "active_agent_id": "agent:builder_skill:builder",
                },
            },
        )
    )
    await bus.wait_for_idle(timeout=2.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert any("builder_skill.chat is not available" in item["text"] for item in messages)
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "builder"
    dialog_runtime.reset_all()


async def test_dialog_channel_select_general_deactivates_companion_without_greeting(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "dialog-general-ws"
    _patch_general_agent_name(monkeypatch)
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn_home")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="dialog.channel.select",
            source="test",
            ts=1.0,
            payload={
                "channel_id": "general",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    data = doc.get_map("data")
    assert data["dialog"]["active_channel_id"] == "general"
    assert data["dialog"]["active_agent"]["id"] == "agent:core:general"
    assert data["dialog"]["active_agent"]["label"] == "Домашний ассистент"
    assert data["dialog"]["active_agent"]["voice_profile"]["gender"] == "male"
    assert dialog_runtime.get_active_channel(webspace_id) is None
    assert not data.get("voice_chat", {}).get("messages")

    # Leaving and re-entering the same UI tab must remain silent, too.
    bus.publish(Event(
        type="dialog.channel.select", source="test", ts=2.0,
        payload={"channel_id": "general", "webspace_id": webspace_id},
    ))
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)
    assert data["dialog"]["active_agent"]["id"] == "agent:core:general"
    assert not data.get("voice_chat", {}).get("messages")
    dialog_runtime.reset_all()


async def test_voice_chat_user_defaults_history_to_local_node_when_target_missing(monkeypatch) -> None:
    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    doc = _Doc()
    bus = LocalEventBus()
    seen_nlu: list[Event] = []
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Moscow",
                "webspace_id": "desktop",
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    messages = doc.get_map("data")["nodes"]["hub-node"]["voice_chat"]["messages"]
    assert len(messages) == 1
    assert messages[0]["from"] == "user"
    assert messages[0]["text"] == "weather in Moscow"
    assert seen_nlu
    assert seen_nlu[0].payload["_meta"]["target_node_id"] == "hub-node"
    assert "suppress_teacher_bridge" not in seen_nlu[0].payload["_meta"]


async def test_dialog_user_message_uses_voice_compatibility_route(monkeypatch) -> None:
    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    doc = _Doc()
    bus = LocalEventBus()
    seen_nlu: list[Event] = []
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="dialog.user_message",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Moscow",
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat", "dialog_channel_id": "general"},
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    messages = doc.get_map("data")["nodes"]["hub-node"]["voice_chat"]["messages"]
    assert len(messages) == 1
    assert messages[0]["from"] == "user"
    assert messages[0]["text"] == "weather in Moscow"
    assert messages[0]["_meta"]["dialog_event_kind"] == "dialog.user_message"
    assert seen_nlu
    assert seen_nlu[0].payload["_meta"]["route_id"] == "voice_chat"
    assert seen_nlu[0].payload["_meta"]["dialog_channel_id"] == "general"
    assert seen_nlu[0].payload["_meta"]["dialog_event_kind"] == "dialog.user_message"
    assert seen_nlu[0].payload["_meta"]["canonical_event_kind"] == "dialog.user_message"
    assert seen_nlu[0].payload["_meta"]["input_event_kind"] == "dialog.user_message"


async def test_voice_chat_confirmation_answer_is_not_routed_to_nlu(monkeypatch) -> None:
    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    async def _fake_consume_confirmation_answer(webspace_id: str, text: str, **_kwargs) -> bool:
        return webspace_id == "desktop" and text == "Да"

    doc = _Doc()
    bus = LocalEventBus()
    seen_nlu: list[Event] = []
    from adaos.services.nlu import teacher_confirmation_runtime as conf

    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(conf, "should_consume_voice_confirmation_answer", _fake_consume_confirmation_answer)
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
            Event(
            type="dialog.user_message",
            source="test",
            ts=1.0,
            payload={
                "text": "Да",
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat"},
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    messages = doc.get_map("data")["nodes"]["hub-node"]["voice_chat"]["messages"]
    assert messages[-1]["from"] == "user"
    assert messages[-1]["text"] == "Да"
    assert seen_nlu == []


async def test_voice_chat_user_shared_scope_uses_shared_history(monkeypatch) -> None:
    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    doc = _Doc()
    bus = LocalEventBus()
    seen_nlu: list[Event] = []
    seen_stream: list[Event] = []
    async_get_calls: list[dict[str, object]] = []
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    def _fake_async_get_ydoc(*_args, **kwargs):
        async_get_calls.append(dict(kwargs))
        return _AsyncDoc()

    monkeypatch.setattr(router_service_module, "async_get_ydoc", _fake_async_get_ydoc)
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Moscow",
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    data = doc.get_map("data")
    messages = data["voice_chat"]["messages"]
    assert len(messages) == 1
    assert messages[0]["from"] == "user"
    assert messages[0]["text"] == "weather in Moscow"
    assert "nodes" not in data
    assert seen_nlu
    assert "target_node_id" not in seen_nlu[0].payload["_meta"]
    assert seen_nlu[0].payload["_meta"]["voice_chat_scope"] == "shared"
    assert "suppress_teacher_bridge" not in seen_nlu[0].payload["_meta"]
    assert seen_stream
    assert seen_stream[0].payload["receiver"] == "voice_chat.messages"
    assert seen_stream[0].payload["data"]["messages"][0]["text"] == "weather in Moscow"
    assert seen_stream[0].payload["data"]["message_count"] == 1

    persisted_call_count = len(async_get_calls)
    seen_stream.clear()
    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=2.0,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": "desktop",
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)

    assert seen_stream
    assert seen_stream[0].payload["receiver"] == "voice_chat.messages"
    assert seen_stream[0].payload["data"]["messages"][0]["text"] == "weather in Moscow"
    assert seen_stream[0].payload["data"]["message_count"] == 1
    assert len(async_get_calls) == persisted_call_count

    seen_stream.clear()
    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=2.5,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": "desktop",
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)

    assert seen_stream == []
    assert len(async_get_calls) == persisted_call_count


async def test_voice_chat_user_routes_active_dialog_directly_without_nlu(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _SkillCtx:
        def get(self):
            return None

        def set(self, *_args, **_kwargs):
            return None

        def clear(self):
            return None

    doc = _Doc()
    bus = LocalEventBus()
    calls: list[tuple[str, str, dict, dict]] = []
    seen_nlu: list[Event] = []
    seen_stream: list[Event] = []
    webspace_id = "active-dialog-voice-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "dialog reply",
            "dialog": {
                "dialog_channel_id": "conversational",
                "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
                "owner": "skill:conversation_companions",
                "default_tool": "conversation_companions.talk",
                "active_agent_id": "agent:conversation_companions:arseni",
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        route_id="voice_chat",
    )

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "free form companion turn",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=10.0), bus.backlog_snapshot()
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    turn_trace_id = calls[0][2]["_meta"]["turn_trace_id"]
    assert str(turn_trace_id).startswith("trace.")
    assert calls[0][0:2] == ("conversation_companions", "talk")
    assert calls[0][3] == {"bypass_yjs_guard": True}
    assert calls[0][2]["text"] == "free form companion turn"
    assert calls[0][2]["webspace_id"] == webspace_id
    assert calls[0][2]["conversation_id"] == f"conv.skill.conversation_companions.default.{webspace_id}"
    assert calls[0][2]["dialog_channel_id"] == "conversational"
    assert calls[0][2]["conversation_context"]["conversation_id"] == calls[0][2]["conversation_id"]
    scheduled_at = calls[0][2]["_meta"].pop("_router_tool_scheduled_at")
    assert isinstance(scheduled_at, float)
    assert calls[0][2]["_meta"] == {
        "route_id": "voice_chat",
        "voice_chat_scope": "shared",
        "webspace_id": webspace_id,
        "turn_trace_id": turn_trace_id,
        "dialog_policy_reason": "active_dialog_followup",
        "dialog_channel_id": "conversational",
        "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
        "conversation_owner": "skill:conversation_companions",
        "active_agent_id": "agent:conversation_companions:arseni",
        "source_message_id": doc.get_map("data")["voice_chat"]["messages"][0]["id"],
    }
    assert doc.get_map("data")["voice_chat"]["messages"][0]["text"] == "free form companion turn"
    assert seen_stream
    assert seen_stream[-1].payload["params"]["active_agent_id"] == "agent:conversation_companions:arseni"
    assert seen_stream[-1].payload["data"]["active_agent_id"] == "agent:conversation_companions:arseni"
    dialog_runtime.reset_all()


async def test_voice_chat_inactive_builder_append_stays_out_of_active_stream(monkeypatch) -> None:
    import adaos.services.conversation_store as conversation_store
    import adaos.services.dialog_runtime as dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "inactive-builder-append-ws"
    builder_conversation_id = f"conv.skill.builder.default.{webspace_id}"
    companion_conversation_id = f"conv.skill.conversation_companions.default.{webspace_id}"
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    conversation_store.ensure_schema()
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=companion_conversation_id,
        active_agent_id="agent:conversation_companions:arseni",
        active_agent_label="Арсений",
        route_id="voice_chat",
    )

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="io.out.chat.append",
            source="builder_skill",
            ts=1.0,
            payload={
                "id": "delayed-builder-message",
                "from": "hub",
                "text": "Строитель: обновил прототип. Ревизия UI: 015.",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "dialog_channel_id": "builder",
                    "conversation_id": builder_conversation_id,
                    "conversation_owner": "skill:builder_skill",
                    "active_agent_id": "agent:builder_skill:builder",
                    "active_agent_label": "Строитель",
                },
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    data = doc.get_map("data")
    visible_messages = list((data.get("voice_chat") or {}).get("messages") or [])
    assert all("Строитель: обновил прототип" not in str(item.get("text") or "") for item in visible_messages)
    projection = conversation_store.list_projection(builder_conversation_id, limit=8, max_items=8)
    stored_messages = projection.get("messages") if isinstance(projection, dict) else []
    assert any(item.get("text") == "Строитель: обновил прототип. Ревизия UI: 015." for item in stored_messages)
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "conversational"
    dialog_runtime.reset_all()


async def test_voice_chat_receipt_only_tool_message_does_not_append_fallback(monkeypatch) -> None:
    from adaos.services import conversation_store, dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    webspace_id = "receipt-only-dialog-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "Builder: restored UI revision 022.",
            "chat_emit": {
                "mode": "receipt_only",
                "persisted": False,
                "reason": "revision_current_success_not_persistent",
            },
            "dialog": {
                "dialog_channel_id": "builder",
                "conversation_id": f"conv.skill.builder.default.{webspace_id}",
                "owner": "skill:builder",
                "default_tool": "builder_skill.set_ui_revision_current",
                "active_agent_id": "agent:builder:builder",
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="builder",
        owner="skill:builder",
        default_skill="builder_skill",
        default_tool="set_ui_revision_current",
        conversation_id=f"conv.skill.builder.default.{webspace_id}",
        active_agent_id="agent:builder:builder",
        route_id="voice_chat",
    )

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "set current 022",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0), "Dialog dispatch must complete before its receipt is checked"
    await _drain_voice_chat_persist(router)

    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert [item["text"] for item in messages] == ["set current 022"]
    turn_trace_id = calls[0][2]["_meta"]["turn_trace_id"]
    trace = conversation_store.get_turn_trace(turn_trace_id)
    assert trace is not None
    assert trace["policy_decision"]["materialization_status"] == "suppressed"
    assert trace["policy_decision"]["diagnostic"] == "skill_result_message_receipt_only"
    assert trace["renderer"]["projection"] == "receipt_only"
    dialog_runtime.reset_all()


async def test_voice_chat_user_active_dialog_tool_failure_reports_runtime_and_execution_failures_without_nlu(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    doc = _Doc()
    bus = LocalEventBus()
    calls: list[tuple[str, str, dict]] = []
    seen_nlu: list[Event] = []
    failure = {"message": "skill runtime unavailable"}
    webspace_id = "active-dialog-missing-runtime-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **_opts):
        calls.append((skill, tool, dict(payload)))
        if failure.get('provider'):
            inner={'ok':False,'status':'blocked','error':'prototype_task_provider_failed',
                'detail':'PRIVATE','provider_rejection':{'kind':'schema','http_status':400}}
            return {'ok':False,'status':'llm_submit_failed','error':inner['error'],
                'detail':'PRIVATE-WRAPPER','llm_job':inner}
        if failure.get('blocked'):
            return {'ok': False, 'status': 'blocked', 'error': 'prototype_task_interpretation_rejected',
                'candidate_created': False, 'findings': [{'code': 'task.fact_not_source', 'detail': 'PRIVATE'}]}
        raise RuntimeError(failure["message"])

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "free form companion turn",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0), "The failed tool dispatch must finish before checking its diagnostic"
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert calls and calls[0][0:2] == ("conversation_companions", "talk")
    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert any("conversation_companions.talk is not available in runtime yet" in str(item.get("text") or "") for item in messages)
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "conversational"

    failure["message"] = "schema validation failed"
    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=2.0,
            payload={
                "text": "retry structured turn",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0), "The retry dispatch must finish before checking its diagnostic"
    await _drain_voice_chat_persist(router)

    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert "could not complete the request (RuntimeError)" in str(messages[-1].get("text") or "")
    assert "not available in runtime" not in str(messages[-1].get("text") or "")
    failure['blocked'] = True
    dialog_runtime.activate_channel(webspace_id=webspace_id, channel_id='builder', owner='skill:builder_skill',
        default_skill='builder_skill', default_tool='chat', conversation_id='conv.skill.builder_skill.default',
        active_agent_id='agent:builder_skill:builder', route_id='voice_chat')
    bus.publish(Event(type='voice.chat.user', source='test', ts=3.0, payload={
        'text': 'typed blocked turn', 'webspace_id': webspace_id,
        '_meta': {'route_id': 'voice_chat', 'voice_chat_scope': 'shared', 'locale': 'ru'}}))
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)
    text = str(doc.get_map('data')['voice_chat']['messages'][-1].get('text') or '')
    assert 'Прототип не изменён' in text and 'task.fact_not_source' in text
    assert 'PRIVATE' not in text and 'retry' not in text
    failure['provider'] = True
    bus.publish(Event(type='voice.chat.user', source='test', ts=4.0, payload={
        'text':'provider blocked turn','webspace_id':webspace_id,
        '_meta':{'route_id':'voice_chat','voice_chat_scope':'shared','locale':'ru'}}))
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)
    text=str(doc.get_map('data')['voice_chat']['messages'][-1].get('text') or '')
    assert 'Провайдер отклонил схему' in text and 'Прототип не изменён' in text
    assert 'PRIVATE' not in text and 'could not complete' not in text
    dialog_runtime.reset_all()


@pytest.mark.parametrize("legacy_focus", [False, True])
async def test_telegram_addressed_builder_uses_same_dialog_and_projects_reply(monkeypatch, legacy_focus) -> None:
    from adaos.services import conversation_inference, conversation_links, conversation_store, dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    outputs: list[Event] = []
    seen_nlu: list[Event] = []
    webspace_id = "builder-telegram-ws"

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                subnet_id="sn-test",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        if legacy_focus:
            conversation_inference.record(payload["_meta"]["source_message_id"], "job", 1, "processing", "en", "user:owner",
                                          {"io_type": "telegram", "hub_id": "sn-test", "bot_id": "main-bot",
                                           "chat_id": "42", "user_id": "42", "webspace_id": webspace_id})
        return {
            "ok": True,
            "message": "Builder: выбран проект test05_recipes.",
            "dialog": {
                "dialog_channel_id": "builder",
                "conversation_id": f"conv.skill.builder_skill.default.{webspace_id}",
                "owner": "skill:builder_skill",
                "default_tool": "builder_skill.chat",
                "active_agent_id": "agent:builder_skill:builder",
                "active_agent_label": "Строитель",
            },
        }

    monkeypatch.setattr(router_service_module, "SkillManager", lambda **_kwargs: SimpleNamespace(run_tool=_run_tool))
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda event: seen_nlu.append(event))
    bus.subscribe("tg.output.", lambda event: outputs.append(event))

    bus.publish(
        Event(
            type="dialog.user_message",
            source="chat_io.telegram",
            ts=1.0,
            payload={
                "text": "Строитель, покажи текущий проект",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "telegram",
                    "io_type": "telegram",
                    "bot_id": "main-bot",
                    "hub_id": "sn-test",
                    "chat_id": "42",
                    "user_id": "7",
                    "update_id": "100",
                    "reply_to": 55,
                    "idempotency_key": "transport:tg:main-bot:42:100",
                    **({"conversation_id": f"{conversation_links.BUILDER_CONVERSATION_ID}.{webspace_id}"} if legacy_focus else {}),
                },
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert calls and calls[0][0:2] == ("builder_skill", "chat")
    assert calls[0][2]["text"] == "покажи текущий проект"
    assert calls[0][2]["_meta"]["route_id"] == "telegram"
    assert calls[0][2]["_meta"]["dialog_channel_id"] == "builder"
    assert calls[0][2]["_meta"]["_router_tool_scheduled_at"] > 0
    source_message_id = calls[0][2]["_meta"]["source_message_id"]
    messages = doc.get_map("data")["nodes"]["hub-node"]["voice_chat"]["messages"]
    assert any(row["id"] == source_message_id and row["from"] == "user" for row in messages)
    if legacy_focus:
        final = conversation_store.get_message(conversation_inference._reply_id(source_message_id))
        assert final and final["conversation_id"] == conversation_links.builder_conversation_id(webspace_id)
        assert final["text"] == "Builder: выбран проект test05_recipes."
        assert outputs == []  # The worker owns delivery to this verified route.
    else:
        assert len(outputs) == 1
        assert outputs[0].type == "tg.output.main-bot.chat.42"
        assert outputs[0].payload["messages"] == [
            {"type": "text", "text": "Builder: выбран проект test05_recipes."}
        ]
        assert outputs[0].payload["options"] == {"reply_to": 55}
        assert outputs[0].payload["_protocol"]["operation_key"].startswith(
            "tg-dialog:sn-test:main-bot:42:"
        )
    state = dialog_runtime.get_active_channel(webspace_id, scope_meta=calls[0][2]["_meta"])
    assert state is not None and state.channel_id == "builder"
    assert state.route_id == "telegram"
    desktop_state = dialog_runtime.get_active_channel(webspace_id)
    assert desktop_state is None or desktop_state.route_id != "telegram"
    dialog_runtime.reset_all()


async def test_voice_chat_user_active_companion_uses_dev_fallback_when_runtime_tool_missing(
    monkeypatch,
    tmp_path,
) -> None:
    from adaos.services import dialog_runtime

    doc = _Doc()
    bus = LocalEventBus()
    calls: list[tuple[str, str, str, dict]] = []
    seen_nlu: list[Event] = []
    webspace_id = "active-companion-dev-fallback-ws"
    dev_skills_dir = tmp_path / "dev-skills"
    (dev_skills_dir / "conversation_companions").mkdir(parents=True)
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(
                skills_workspace_dir=lambda: Path("."),
                dev_skills_dir=lambda: dev_skills_dir,
            ),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    class _SkillManager:
        def __init__(self, **_kwargs):
            pass

        def run_tool(self, skill, tool, payload, **_opts):
            calls.append(("runtime", skill, tool, dict(payload)))
            raise KeyError("tool 'talk' not found (available: <none>)")

        def run_dev_tool(self, skill, tool, payload, **_opts):
            calls.append(("dev", skill, tool, dict(payload)))
            return {
                "ok": True,
                "message": "Arseni: dev fallback reply",
                "dialog": {
                    "dialog_channel_id": "conversational",
                    "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
                    "owner": "skill:conversation_companions",
                    "default_tool": "conversation_companions.talk",
                    "active_agent_id": "agent:conversation_companions:arseni",
                    "active_agent_label": "Arseni",
                },
            }

    monkeypatch.setattr(router_service_module, "SkillManager", _SkillManager)
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "How far is Mercury from the Sun?",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert [item[0:3] for item in calls] == [
        ("runtime", "conversation_companions", "talk"),
        ("dev", "conversation_companions", "talk"),
    ]
    messages = doc.get_map("data")["voice_chat"]["messages"]
    assert messages[-1]["text"] == "Arseni: dev fallback reply"
    assert not any("conversation_companions.talk is not available" in str(item.get("text") or "") for item in messages)
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "conversational"
    dialog_runtime.reset_all()


async def test_voice_chat_active_companion_agent_derives_channel_and_uses_fallback_when_manifest_missing(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    doc = _Doc()
    bus = LocalEventBus()
    calls: list[tuple[str, str, dict, dict]] = []
    seen_nlu: list[Event] = []
    webspace_id = "requested-conversational-node-ws"
    target_node_id = "node-30"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(router_service_module, "_conversation_manifest_channel_records", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id=target_node_id,
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "Arseni: Mercury averages 57.9 million km from the Sun.",
            "dialog": {
                "dialog_channel_id": "conversational",
                "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
                "owner": "skill:conversation_companions",
                "default_tool": "conversation_companions.talk",
                "active_agent_id": "agent:conversation_companions:arseni",
                "active_agent_label": "Arseni",
                "active_agent": {
                    "id": "agent:conversation_companions:arseni",
                    "label": "Arseni",
                    "owner": "skill:conversation_companions",
                    "kind": "skill_agent",
                    "gender": "male",
                    "voice": "ru-male",
                    "icon": "male-outline",
                    "voice_profile": {"gender": "male", "voice": "ru-male", "lang": "ru-RU"},
                },
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "How far is Mercury from the Sun?",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "node",
                    "target_node_id": target_node_id,
                    "active_agent_id": "agent:conversation_companions:arseni",
                    "active_agent_label": "Arseni",
                },
            },
        )
    )

    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert calls and calls[0][0:2] == ("conversation_companions", "talk")
    assert calls[0][2]["webspace_id"] == webspace_id
    assert calls[0][2]["target_node_id"] == target_node_id
    assert calls[0][2]["_meta"]["dialog_channel_id"] == "conversational"
    assert calls[0][2]["_meta"]["target_node_id"] == target_node_id
    assert calls[0][2]["_meta"]["active_agent_id"] == "agent:conversation_companions:arseni"
    assert calls[0][2]["character_id"] == "arseni"
    assert calls[0][2]["_meta"]["active_agent_label"] == "Арсений"
    assert calls[0][2]["conversation_context"]["conversation_id"] == (
        f"conv.skill.conversation_companions.default.{webspace_id}"
    )
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "conversational"
    assert state.default_skill == "conversation_companions"
    assert state.default_tool == "talk"
    data = doc.get_map("data")
    messages = data["nodes"][target_node_id]["voice_chat"]["messages"]
    assert messages[0]["dialog_channel_id"] == "conversational"
    assert messages[-1]["dialog_channel_id"] == "conversational"
    assert not any("runtime tool is not available" in str(item.get("text") or "") for item in messages)
    dialog_runtime.reset_all()


async def test_voice_chat_user_general_agent_address_exits_active_dialog(monkeypatch) -> None:
    from adaos.services import dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    seen_nlu: list[Event] = []
    webspace_id = "general-agent-address-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    _patch_general_agent_name(monkeypatch)
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                subnet_id="sn_home",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(
            run_tool=lambda skill, tool, payload, **opts: calls.append((skill, tool, dict(payload), dict(opts)))
            or {"ok": True}
        ),
    )
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "Домашний ассистент, weather in Paris",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    assert calls == []
    assert dialog_runtime.get_active_channel(webspace_id) is None
    assert len(seen_nlu) == 1
    assert seen_nlu[0].payload["text"] == "weather in Paris"
    assert seen_nlu[0].payload["_meta"]["dialog_channel_id"] == "general"
    assert seen_nlu[0].payload["_meta"]["active_agent_id"] == "agent:core:general"
    data = doc.get_map("data")
    assert data["dialog"]["active_channel_id"] == "general"
    assert data["dialog"]["active_agent"]["label"] == "Домашний ассистент"
    assert data["dialog"]["active_agent"]["voice_profile"]["gender"] == "male"
    assert "Домашний ассистент" in data["voice_chat"]["messages"][-1]["text"]
    dialog_runtime.reset_all()


@pytest.mark.parametrize("trace_write_delay", [0.0, 0.1])
async def test_voice_chat_user_addressed_companion_switches_channel_without_nlu(monkeypatch, trace_write_delay) -> None:
    from adaos.services import conversation_store, dialog_runtime

    if trace_write_delay:
        finish_trace = conversation_store.finish_turn_trace

        def _delayed_finish_trace(*args, **kwargs):
            time.sleep(trace_write_delay)
            return finish_trace(*args, **kwargs)

        monkeypatch.setattr(conversation_store, "finish_turn_trace", _delayed_finish_trace)

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    seen_nlu: list[Event] = []
    seen_stream: list[Event] = []
    webspace_id = "addressed-companion-ws"
    user_text = "Ника, назови 3 последних русских царей"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=True)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "_voice_snapshot_yroom_ready", lambda _ws: True)
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _run_tool(skill, tool, payload, **opts):
        calls.append((skill, tool, dict(payload), dict(opts)))
        return {
            "ok": True,
            "message": "Ника: ответ",
            "dialog": {
                "dialog_channel_id": "conversational",
                "conversation_id": f"conv.skill.conversation_companions.default.{webspace_id}",
                "owner": "skill:conversation_companions",
                "default_tool": "conversation_companions.talk",
                "active_agent_id": "agent:conversation_companions:nika",
                "active_agent_label": "Ника",
                "active_agent": {
                    "id": "agent:conversation_companions:nika",
                    "label": "Ника",
                    "owner": "skill:conversation_companions",
                    "kind": "skill_agent",
                    "gender": "female",
                    "voice": "ru-female",
                    "icon": "female-outline",
                    "voice_profile": {"gender": "female", "voice": "ru-female", "lang": "ru-RU"},
                },
            },
        }

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    dialog_runtime.activate_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        owner="skill:conversation_companions",
        default_skill="conversation_companions",
        default_tool="talk",
        conversation_id=f"conv.skill.conversation_companions.default.{webspace_id}",
        active_agent_id="agent:conversation_companions:arseni",
        active_agent_label="Арсений",
        route_id="voice_chat",
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    bus.publish(
        Event(
            type="webio.stream.subscription.changed",
            source="test",
            ts=0.5,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": webspace_id,
                "action": "subscribed",
                "params": {
                    "feed_scope": "general",
                    "dialog_channel_id": "general",
                    "active_agent_id": "agent:core:general",
                },
            },
        )
    )
    assert await bus.wait_for_idle(timeout=1.0)
    seen_stream.clear()

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": user_text,
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "dialog_channel_id": "general",
                },
            },
        )
    )

    assert await bus.wait_for_idle(timeout=5.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    assert calls
    assert calls[0][0:2] == ("conversation_companions", "talk")
    assert calls[0][2]["text"] == user_text
    assert calls[0][2]["_meta"]["dialog_channel_id"] == "conversational"
    assert calls[0][2]["_meta"]["active_agent_id"] == "agent:conversation_companions:nika"
    assert calls[0][2]["character_id"] == "nika"
    assert calls[0][2]["_meta"]["active_agent_label"] == "Ника"
    assert calls[0][2]["_meta"]["active_agent_gender"] == "female"
    assert calls[0][2]["_meta"]["voice_gender"] == "female"
    assert calls[0][2]["_meta"]["voice"] == "ru-female"
    assert calls[0][2]["_meta"]["active_agent_icon"] == "female-outline"
    assert calls[0][2]["conversation_context"]["conversation_id"] == f"conv.skill.conversation_companions.default.{webspace_id}"
    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "conversational"
    assert state.active_agent_id == "agent:conversation_companions:nika"
    assert state.active_agent_label == "Ника"
    assert state.active_agent_gender == "female"
    assert state.active_agent_voice == "ru-female"
    assert state.active_agent_icon == "female-outline"
    data = doc.get_map("data")
    assert data["dialog"]["active_channel_id"] == "conversational"
    assert data["dialog"]["active_agent"]["id"] == "agent:conversation_companions:nika"
    assert data["dialog"]["active_agent"]["label"] == "Ника"
    assert data["dialog"]["active_agent"]["gender"] == "female"
    assert data["dialog"]["active_agent"]["icon"] == "female-outline"
    assert data["voice_chat"]["messages"][0]["dialog_channel_id"] == "conversational"
    assert data["voice_chat"]["messages"][0]["active_agent_id"] == "agent:conversation_companions:nika"
    assert data["voice_chat"]["messages"][-1]["dialog_channel_id"] == "conversational"
    turn_trace_id = calls[0][2]["_meta"]["turn_trace_id"]
    trace = conversation_store.get_turn_trace(turn_trace_id)
    assert trace is not None
    assert trace["channel_id"] == "conversational"
    assert trace["agent_id"] == "agent:conversation_companions:nika"
    assert trace["selected_tool"] == "conversation_companions.talk"
    assert trace["status"] == "materialized"
    assert trace["policy_decision"]["reason"] == "addressed_agent"
    assert trace["policy_decision"]["selected_agent_id"] == "agent:conversation_companions:nika"
    assert trace["policy_decision"]["materialization_status"] == "materialized"
    assert trace["renderer"]["projection"] in {"skill_emitted_message", "compact_tail"}
    assert data["dialog"]["last_turn_trace"]["status"] == "materialized"
    assert data["dialog"]["last_turn_trace"]["renderer"]["projection"] in {"skill_emitted_message", "compact_tail"}
    user_streams = [
        event.payload
        for event in seen_stream
        if any(
            item.get("from") == "user" and item.get("text") == user_text
            for item in (event.payload.get("data") or {}).get("messages") or []
        )
    ]
    assert user_streams
    assert all(
        str((payload.get("params") or {}).get("active_agent_id") or "")
        != "agent:conversation_companions:arseni"
        for payload in user_streams
    )
    general_streams = [
        event.payload
        for event in seen_stream
        if str((event.payload.get("params") or {}).get("feed_scope") or "") == "general"
    ]
    assert general_streams
    assert any(
        any(item.get("from") == "user" and item.get("text") == user_text for item in payload["data"]["messages"])
        and any(item.get("from") == "hub" for item in payload["data"]["messages"])
        for payload in general_streams
    )

    # Switching away and back must rebuild both filtered feeds from the
    # durable ledger: the addressed turn belongs only to Nika and cannot be
    # lost after the optimistic browser echo is gone.
    snapshots: dict[str, dict] = {}
    for requested_agent_id in (
        "agent:conversation_companions:arseni",
        "agent:conversation_companions:nika",
    ):
        seen_stream.clear()
        bus.publish(
            Event(
                type="webio.stream.snapshot.requested",
                source="test",
                ts=2.0,
                payload={
                    "receiver": "voice_chat.messages",
                    "webspace_id": webspace_id,
                    "params": {
                        "dialog_channel_id": "conversational",
                        "active_agent_id": requested_agent_id,
                    },
                },
            )
        )
        assert await bus.wait_for_idle(timeout=2.0)
        matching = [
            event.payload
            for event in seen_stream
            if str((event.payload.get("params") or {}).get("active_agent_id") or "") == requested_agent_id
        ]
        assert matching
        snapshots[requested_agent_id] = matching[-1]

    assert not any(
        item.get("text") == user_text
        for item in snapshots["agent:conversation_companions:arseni"]["data"]["messages"]
    )
    assert any(
        item.get("text") == user_text
        for item in snapshots["agent:conversation_companions:nika"]["data"]["messages"]
    )
    dialog_runtime.reset_all()


async def test_voice_chat_golden_companion_dialog_flow(monkeypatch) -> None:
    from adaos.services import conversation_store, dialog_runtime

    bus = LocalEventBus()
    doc = _Doc()
    calls: list[tuple[str, str, dict, dict]] = []
    nlu_events: list[Event] = []
    webspace_id = "golden-companion-ws"
    conversation_id = f"conv.skill.conversation_companions.default.{webspace_id}"

    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    _patch_general_agent_name(monkeypatch)
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                subnet_id="sn_home",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=SimpleNamespace(skills_workspace_dir=lambda: Path(".")),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())

    def _agent_meta(character: str, meta: dict) -> dict:
        profiles = {
            "arseni": ("agent:conversation_companions:arseni", "Арсений", "male", "ru-male", "male-outline"),
            "nika": ("agent:conversation_companions:nika", "Ника", "female", "ru-female", "female-outline"),
        }
        agent_id, label, gender, voice, icon = profiles[character]
        return {
            **meta,
            "dialog_channel_id": "conversational",
            "conversation_id": conversation_id,
            "conversation_owner": "skill:conversation_companions",
            "active_agent_id": agent_id,
            "active_agent_label": label,
            "active_agent_gender": gender,
            "active_agent_voice": voice,
            "active_agent_icon": icon,
            "voice_gender": gender,
            "voice": voice,
        }

    def _dialog(character: str, meta: dict) -> dict:
        agent_meta = _agent_meta(character, meta)
        return {
            "dialog_channel_id": "conversational",
            "conversation_id": conversation_id,
            "owner": "skill:conversation_companions",
            "default_tool": "conversation_companions.talk",
            "active_agent_id": agent_meta["active_agent_id"],
            "active_agent_label": agent_meta["active_agent_label"],
            "active_agent": {
                "id": agent_meta["active_agent_id"],
                "label": agent_meta["active_agent_label"],
                "owner": "skill:conversation_companions",
                "kind": "skill_agent",
                "gender": agent_meta["active_agent_gender"],
                "voice": agent_meta["active_agent_voice"],
                "icon": agent_meta["active_agent_icon"],
            },
        }

    def _emit_skill_reply(text: str, character: str, meta: dict) -> None:
        agent_meta = _agent_meta(character, meta)
        bus.publish(
            Event(
                type="io.out.chat.append",
                source="test.skill",
                ts=1.0,
                payload={
                    "id": f"golden.{len(calls)}",
                    "from": "hub",
                    "text": text,
                    "ts": 1.0,
                    "_meta": agent_meta,
                    "active_agent_id": agent_meta["active_agent_id"],
                    "active_agent_label": agent_meta["active_agent_label"],
                    "active_agent_gender": agent_meta["active_agent_gender"],
                    "active_agent_voice": agent_meta["active_agent_voice"],
                    "active_agent_icon": agent_meta["active_agent_icon"],
                },
            )
        )

    def _run_tool(skill, tool, payload, **opts):
        meta = dict(payload.get("_meta") or {})
        calls.append((skill, tool, dict(payload), dict(opts)))
        text = str(payload.get("text") or "")
        character = "nika" if meta.get("active_agent_id") == "agent:conversation_companions:nika" else "arseni"
        if "говори короче" in text.lower():
            message = "Обновил профиль Ника: тон - прямее, теплее; длина - коротко, одна-две главные мысли."
        elif character == "nika":
            message = "Ника: проверяю слабые места идеи."
        else:
            message = "Арсений: разложим ситуацию спокойно."
        _emit_skill_reply(message, character, meta)
        return {"ok": True, "message": message, "dialog": _dialog(character, meta)}

    def _on_nlu(ev: Event) -> None:
        nlu_events.append(ev)
        payload = ev.payload or {}
        text = str(payload.get("text") or "").strip().lower()
        if text not in {"поговорим", "pogovorim"}:
            return
        meta = _agent_meta("arseni", dict(payload.get("_meta") or {}))
        dialog_runtime.activate_channel(
            webspace_id=webspace_id,
            channel_id="conversational",
            owner="skill:conversation_companions",
            default_skill="conversation_companions",
            default_tool="talk",
            conversation_id=conversation_id,
            active_agent_id="agent:conversation_companions:arseni",
            active_agent_label="Арсений",
            active_agent_gender="male",
            active_agent_voice="ru-male",
            active_agent_icon="male-outline",
            route_id="voice_chat",
            bus=bus,
            source="test.nlu",
        )
        _emit_skill_reply("Я Арсений. Готов к разговору.", "arseni", meta)

    monkeypatch.setattr(
        router_service_module,
        "SkillManager",
        lambda **_kwargs: SimpleNamespace(run_tool=_run_tool),
    )
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", _on_nlu)

    for text in (
        "Поговорим",
        "Помоги выбрать формат интервью",
        "Ника, проверь идею",
        "говори короче и теплее",
        "Домашний ассистент, погода в Париже",
    ):
        bus.publish(
            Event(
                type="voice.chat.user",
                source="test",
                ts=1.0,
                payload={
                    "text": text,
                    "webspace_id": webspace_id,
                    "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
                },
            )
        )
        await bus.wait_for_idle(timeout=1.0)
        await _drain_voice_chat_persist(router)

    data = doc.get_map("data")
    messages = conversation_store.list_projection(conversation_id, limit=20)["messages"]
    assert any(item.get("text") == "Я Арсений. Готов к разговору." for item in messages)
    assert any(str(item.get("text") or "").startswith("Ника:") for item in messages)
    assert any("Обновил профиль Ника" in str(item.get("text") or "") for item in messages)
    assert calls[0][0:2] == ("conversation_companions", "talk")
    assert calls[0][2]["text"] == "Помоги выбрать формат интервью"
    assert calls[1][2]["_meta"]["active_agent_id"] == "agent:conversation_companions:nika"
    assert calls[2][2]["text"] == "говори короче и теплее"
    assert dialog_runtime.get_active_channel(webspace_id) is None
    assert data["dialog"]["active_channel_id"] == "general"
    assert data["dialog"]["active_agent"]["id"] == "agent:core:general"
    assert nlu_events[-1].payload["text"] == "погода в Париже"
    assert nlu_events[-1].payload["_meta"]["active_agent_id"] == "agent:core:general"
    trace = conversation_store.latest_turn_trace(webspace_id=webspace_id)
    assert trace is not None
    assert trace["selected_tool"] == "nlp.intent.detect.request"
    assert trace["policy_decision"]["selected_channel"] == "general"
    dialog_runtime.reset_all()


async def test_voice_chat_snapshot_request_does_not_publish_uncached_empty_history(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))
    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=1.0,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": "desktop",
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)

    assert seen_stream == []


async def test_voice_chat_snapshot_handler_ignores_unrelated_receiver_before_logging(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    debug_calls: list[tuple[object, tuple[object, ...]]] = []
    monkeypatch.setattr(
        router._vlog,
        "debug",
        lambda message, *args, **_kwargs: debug_calls.append((message, args)),
    )

    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=1.0,
            payload={"receiver": "notebook_skill.notes", "webspace_id": "desktop"},
        )
    )
    await bus.wait_for_idle(timeout=1.0)

    assert not any(message == "voice_chat.snapshot requested type=%s receiver=%s" for message, _args in debug_calls)
    snapshot = bus.backlog_snapshot()
    assert snapshot["prefiltered_total"] == 1
    assert snapshot["bounded_queue_total"] == 0


async def test_voice_chat_snapshot_ledger_recovery_does_not_block_event_loop(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))

    event_loop_thread_id = threading.get_ident()
    recovery_thread_ids: list[int] = []

    def _slow_recovery(*_args, **_kwargs):
        recovery_thread_ids.append(threading.get_ident())
        time.sleep(0.2)
        return {"messages": [], "total_message_count": 0}

    monkeypatch.setattr(
        router_service_module.conversation_store,
        "recover_projection_from_store",
        _slow_recovery,
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=1.0,
            payload={"receiver": "voice_chat.messages", "webspace_id": "desktop"},
        )
    )
    assert await bus.wait_for_idle(timeout=1.0)
    assert recovery_thread_ids
    assert all(thread_id != event_loop_thread_id for thread_id in recovery_thread_ids)


async def test_voice_chat_snapshot_waits_for_live_yroom_and_coalesces(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    room = {"ready": False}
    monkeypatch.setattr(
        router_service_module,
        "_voice_snapshot_yroom_ready",
        lambda _webspace_id: room["ready"],
    )
    recovery_calls: list[str] = []

    def _recover(*_args, **_kwargs):
        recovery_calls.append("recover")
        return {"messages": [], "total_message_count": 0}

    monkeypatch.setattr(
        router_service_module.conversation_store,
        "recover_projection_from_store",
        _recover,
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    event = Event(
        type="webio.stream.snapshot.requested",
        source="test",
        ts=1.0,
        payload={"receiver": "voice_chat.messages", "webspace_id": "desktop"},
    )

    bus.publish(event)
    bus.publish(event)
    assert await bus.wait_for_idle(timeout=1.0)
    await asyncio.sleep(0.05)
    assert recovery_calls == []
    assert len(router._voice_chat_snapshot_deferred_tasks) == 1

    room["ready"] = True
    for _ in range(20):
        if recovery_calls:
            break
        await asyncio.sleep(0.05)
    assert recovery_calls
    await router.stop()


async def test_voice_chat_unsubscribe_cancels_matching_deferred_snapshot(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "_voice_snapshot_yroom_ready", lambda _ws: False)
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    payload = {
        "receiver": "voice_chat.messages",
        "webspace_id": "desktop",
        "params": {
            "dialog_channel_id": "arseni",
            "active_agent_id": "agent:arseni",
        },
    }

    bus.publish(Event(type="webio.stream.subscription.changed", source="test", ts=1.0, payload={**payload, "action": "subscribed"}))
    assert await bus.wait_for_idle(timeout=1.0)
    assert len(router._voice_chat_snapshot_deferred_tasks) == 1

    bus.publish(Event(type="webio.stream.subscription.changed", source="test", ts=2.0, payload={**payload, "action": "unsubscribed"}))
    assert await bus.wait_for_idle(timeout=1.0)
    await asyncio.sleep(0)
    assert router._voice_chat_snapshot_deferred_tasks == {}
    await router.stop()


async def test_voice_chat_snapshot_identity_lookup_does_not_block_event_loop(monkeypatch) -> None:
    bus = LocalEventBus()
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))

    event_loop_thread_id = threading.get_ident()
    lookup_thread_ids: list[int] = []

    def _slow_active_channel(*_args, **_kwargs):
        lookup_thread_ids.append(threading.get_ident())
        time.sleep(0.2)
        return None

    monkeypatch.setattr(
        router_service_module.conversation_store,
        "get_active_dialog_channel",
        _slow_active_channel,
    )
    monkeypatch.setattr(
        router_service_module.conversation_store,
        "recover_projection_from_store",
        lambda *_args, **_kwargs: {"messages": [], "total_message_count": 0},
    )
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=1.0,
            payload={"receiver": "voice_chat.messages", "webspace_id": "desktop"},
        )
    )
    assert await bus.wait_for_idle(timeout=1.0)
    assert lookup_thread_ids
    assert all(thread_id != event_loop_thread_id for thread_id in lookup_thread_ids)


async def test_voice_chat_snapshot_request_recovers_requested_thread_when_cache_has_another_thread(monkeypatch) -> None:
    from adaos.services import conversation_store

    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "VOICE_CHAT_VISIBLE_TAIL", 8)
    suffix = uuid4().hex[:8]
    webspace_id = f"builder-history-ws-{suffix}"
    conversation_id = f"conv.skill.builder_skill.default.{webspace_id}"
    thread_a = f"prompt-project:scenario:cached_{suffix}"
    thread_b = f"prompt-project:scenario:requested_{suffix}"
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    conversation_store.ensure_schema()
    conversation_store.upsert_conversation(
        conversation_id=conversation_id,
        webspace_id=webspace_id,
        owner="skill:builder_skill",
    )
    for thread_id, prefix in ((thread_a, "cached"), (thread_b, "requested")):
        for index in range(10):
            conversation_store.append_message(
                conversation_id=conversation_id,
                thread_id=thread_id,
                webspace_id=webspace_id,
                channel_id="builder",
                owner="skill:builder_skill",
                role="hub",
                text=f"{prefix} turn {index}",
                payload={"id": f"{prefix}.{suffix}.{index}", "from": "hub", "text": f"{prefix} turn {index}"},
                actor_id="agent:builder_skill:builder",
                actor_label="Конструктор",
                route_id="voice_chat",
                ts=100.0 + index,
            )

    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    for thread_id in (thread_a, thread_b):
        bus.publish(
            Event(
                type="webio.stream.snapshot.requested",
                source="test",
                ts=1.0,
                payload={
                    "receiver": "voice_chat.messages",
                    "webspace_id": webspace_id,
                    "conversation_id": conversation_id,
                    "dialog_channel_id": "builder",
                    "thread_id": thread_id,
                    "params": {
                        "conversation_id": conversation_id,
                        "dialog_channel_id": "builder",
                        "conversation_topic_id": thread_id,
                    },
                },
            )
        )
        await bus.wait_for_idle(timeout=1.0)

    assert len(seen_stream) == 2
    requested = seen_stream[-1].payload["data"]
    assert requested["conversation_id"] == conversation_id
    assert requested["conversation_topic_id"] == thread_b
    assert requested["message_count"] == 8
    assert requested["total_message_count"] == 10
    assert requested["has_more_before"] is True
    assert requested["messages"][0]["text"] == "requested turn 2"
    assert requested["messages"][-1]["text"] == "requested turn 9"


async def test_voice_chat_snapshot_request_uses_builder_workbench_topic_when_thread_missing(monkeypatch) -> None:
    from adaos.services import conversation_store
    from adaos.services.builder import workbench as builder_workbench_module

    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "VOICE_CHAT_VISIBLE_TAIL", 8)
    suffix = uuid4().hex[:8]
    webspace_id = f"builder-topicless-history-ws-{suffix}"
    conversation_id = f"conv.skill.builder_skill.default.{webspace_id}"
    thread_id = f"prompt-project:scenario:prototype_{suffix}"
    owner_thread_id = threading.get_ident()
    binding_thread_ids: list[int] = []

    class _Workbench:
        def get_workspace_binding(self, _webspace_id: str) -> dict:
            binding_thread_ids.append(threading.get_ident())
            return {
                "dialog": {
                    "thread_id": thread_id,
                    "topic_id": thread_id,
                    "topic": {"thread_id": thread_id, "topic_id": thread_id},
                }
            }

    monkeypatch.setattr(builder_workbench_module, "BuilderWorkbenchService", lambda: _Workbench())
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    conversation_store.ensure_schema()
    conversation_store.upsert_conversation(
        conversation_id=conversation_id,
        webspace_id=webspace_id,
        owner="skill:builder_skill",
    )
    for index in range(10):
        conversation_store.append_message(
            conversation_id=conversation_id,
            thread_id=thread_id,
            webspace_id=webspace_id,
            channel_id="builder",
            owner="skill:builder_skill",
            role="hub" if index % 2 else "user",
            text=f"builder turn {index}",
            payload={"id": f"builder.{suffix}.{index}", "from": "hub" if index % 2 else "user", "text": f"builder turn {index}"},
            actor_id="agent:builder_skill:builder" if index % 2 else "",
            actor_label="Конструктор" if index % 2 else "",
            route_id="voice_chat",
            ts=100.0 + index,
        )

    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    bus.publish(
        Event(
            type="webio.stream.snapshot.requested",
            source="test",
            ts=1.0,
            payload={
                "receiver": "voice_chat.messages",
                "webspace_id": webspace_id,
                "conversation_id": conversation_id,
                "dialog_channel_id": "builder",
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)

    assert len(seen_stream) == 1
    recovered = seen_stream[-1].payload["data"]
    assert recovered["conversation_id"] == conversation_id
    assert recovered["conversation_topic_id"] == thread_id
    assert recovered["message_count"] == 8
    assert binding_thread_ids
    assert all(worker_thread_id != owner_thread_id for worker_thread_id in binding_thread_ids)
    assert recovered["total_message_count"] == 10
    assert recovered["has_more_before"] is True
    assert recovered["messages"][0]["text"] == "builder turn 2"
    assert recovered["messages"][-1]["text"] == "builder turn 9"


async def test_voice_chat_snapshot_request_recovers_stale_same_thread_cache(monkeypatch) -> None:
    from adaos.services import conversation_store

    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "VOICE_CHAT_VISIBLE_TAIL", 8)
    suffix = uuid4().hex[:8]
    webspace_id = f"builder-stale-history-ws-{suffix}"
    conversation_id = f"conv.skill.builder_skill.default.{webspace_id}"
    thread_id = f"prompt-project:scenario:prototype_{suffix}"
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    conversation_store.ensure_schema()
    conversation_store.upsert_conversation(
        conversation_id=conversation_id,
        webspace_id=webspace_id,
        owner="skill:builder_skill",
    )
    conversation_store.append_message(
        conversation_id=conversation_id,
        thread_id=thread_id,
        webspace_id=webspace_id,
        channel_id="builder",
        owner="skill:builder_skill",
        role="hub",
        text="initial builder response",
        payload={"id": f"initial.{suffix}", "from": "hub", "text": "initial builder response"},
        actor_id="agent:builder_skill:builder",
        actor_label="Конструктор",
        route_id="voice_chat",
        ts=100.0,
    )

    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    snapshot_payload = {
        "receiver": "voice_chat.messages",
        "webspace_id": webspace_id,
        "conversation_id": conversation_id,
        "dialog_channel_id": "builder",
        "thread_id": thread_id,
        "params": {
            "conversation_id": conversation_id,
            "dialog_channel_id": "builder",
            "conversation_topic_id": thread_id,
        },
    }
    bus.publish(Event(type="webio.stream.snapshot.requested", source="test", ts=1.0, payload=dict(snapshot_payload)))
    await bus.wait_for_idle(timeout=1.0)
    assert len(seen_stream) == 1
    assert seen_stream[-1].payload["data"]["total_message_count"] == 1

    conversation_store.append_message(
        conversation_id=conversation_id,
        thread_id=thread_id,
        webspace_id=webspace_id,
        channel_id="builder",
        owner="skill:builder_skill",
        role="user",
        text="Добавь поля: ФИО и пол",
        payload={"id": f"user.{suffix}", "from": "user", "text": "Добавь поля: ФИО и пол"},
        route_id="voice_chat",
        ts=101.0,
    )
    conversation_store.append_message(
        conversation_id=conversation_id,
        thread_id=thread_id,
        webspace_id=webspace_id,
        channel_id="builder",
        owner="skill:builder_skill",
        role="hub",
        text="updated prototype",
        payload={"id": f"hub.{suffix}", "from": "hub", "text": "updated prototype"},
        actor_id="agent:builder_skill:builder",
        actor_label="Конструктор",
        route_id="voice_chat",
        ts=102.0,
    )

    bus.publish(Event(type="webio.stream.snapshot.requested", source="test", ts=2.0, payload=dict(snapshot_payload)))
    await bus.wait_for_idle(timeout=1.0)

    assert len(seen_stream) == 2
    recovered = seen_stream[-1].payload["data"]
    assert recovered["conversation_id"] == conversation_id
    assert recovered["conversation_topic_id"] == thread_id
    assert recovered["total_message_count"] == 3
    assert [item["from"] for item in recovered["messages"]] == ["hub", "user", "hub"]
    assert recovered["messages"][1]["text"] == "Добавь поля: ФИО и пол"


async def test_voice_chat_open_restores_active_channel_and_history_from_ledger(monkeypatch) -> None:
    from adaos.services import conversation_store, dialog_runtime
    from adaos.services.agent_context import get_ctx as real_get_ctx

    bus = LocalEventBus()
    doc = _Doc()
    async_get_calls: list[dict[str, object]] = []
    ctx = real_get_ctx()
    webspace_id = "restore-ledger-ws"
    conversation_id = f"conv.skill.conversation_companions.default.{webspace_id}"
    conversation_store.ensure_schema()
    conversation_store.seed_agents(
        [
            {
                "id": "agent:conversation_companions:arseni",
                "label": "Арсений",
                "owner": "skill:conversation_companions",
                "channel_id": "conversational",
                "skill": "conversation_companions",
                "kind": "skill_agent",
                "aliases": ["Арсений"],
                "gender": "male",
                "voice": "ru-male",
                "icon": "male-outline",
                "talk_tool": "talk",
            }
        ],
        source="test",
    )
    conversation_store.upsert_conversation(
        conversation_id=conversation_id,
        webspace_id=webspace_id,
        owner="skill:conversation_companions",
        kind="dialog",
        title="Conversational",
        active_agent_id="agent:conversation_companions:arseni",
    )
    conversation_store.upsert_dialog_channel(
        webspace_id=webspace_id,
        channel_id="conversational",
        label="Conversational",
        owner="skill:conversation_companions",
        conversation_id=conversation_id,
        active_agent_id="agent:conversation_companions:arseni",
        default_skill="conversation_companions",
        default_tool="talk",
        route_id="voice_chat",
        meta={
            "active_agent_label": "Арсений",
            "active_agent_owner": "skill:conversation_companions",
            "active_agent_kind": "skill_agent",
            "active_agent_gender": "male",
            "active_agent_voice": "ru-male",
            "active_agent_icon": "male-outline",
        },
    )
    for index in range(9):
        conversation_store.append_message(
            conversation_id=conversation_id,
            webspace_id=webspace_id,
            channel_id="conversational",
            owner="skill:conversation_companions",
            role="hub",
            text=f"turn {index}",
            payload={"id": f"restore.{index}", "from": "hub", "text": f"turn {index}"},
            actor_id="agent:conversation_companions:arseni",
            actor_label="Арсений",
            actor_icon="male-outline",
            route_id="voice_chat",
            ts=100.0 + index,
        )

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            ),
            paths=ctx.paths,
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=ctx.sql,
            git=None,
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    def _fake_async_get_ydoc(*_args, **kwargs):
        async_get_calls.append(dict(kwargs))
        return _AsyncDoc(doc)

    monkeypatch.setattr(router_service_module, "async_get_ydoc", _fake_async_get_ydoc)
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    dialog_runtime.reset_all()
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    bus.publish(
        Event(
            type="voice.chat.open",
            source="test",
            ts=1.0,
            payload={
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=2.0)
    await _drain_voice_chat_persist(router)

    state = dialog_runtime.get_active_channel(webspace_id)
    assert state is not None
    assert state.channel_id == "conversational"
    assert state.active_agent_id == "agent:conversation_companions:arseni"
    data = doc.get_map("data")
    assert data["dialog"]["active_channel_id"] == "conversational"
    assert data["dialog"]["active_agent"]["label"] == "Арсений"
    visible_tail = data["dialog"]["visible_tail"]
    assert visible_tail["conversation_id"] == conversation_id
    assert visible_tail["recovery"]["recovered"] is True
    assert visible_tail["recovery"]["reason"] == "empty_projection"
    assert visible_tail["messages"][0]["text"] == "turn 0"
    assert seen_stream
    stream = seen_stream[-1].payload["data"]
    assert stream["conversation_id"] == conversation_id
    assert stream["dialog_channel_id"] == "conversational"
    assert stream["message_count"] == 9
    assert stream["total_message_count"] == 9
    assert stream["has_more_before"] is False
    assert stream["messages"][0]["text"] == "turn 0"
    assert data["voice_chat"]["conversation_id"] == conversation_id
    assert data["voice_chat"]["dialog_channel_id"] == "conversational"
    assert any(call.get("publish_live_room") is True for call in async_get_calls)
    dialog_runtime.reset_all()


@pytest.mark.parametrize("same_clock_tick", [False, True])
async def test_voice_chat_history_more_publishes_older_window(monkeypatch, same_clock_tick) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "history-more-ws"
    monkeypatch.setattr(router_service_module, "VOICE_CHAT_VISIBLE_TAIL", 8)
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    if same_clock_tick:
        # Distinct admitted messages must survive even on a coarse/frozen wall
        # clock. Replace only Router's clock; asyncio deadlines remain real.
        monkeypatch.setattr(router_service_module, "time", SimpleNamespace(
            **{**vars(time), "time": lambda: 1794000000.0}))
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            )
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    for index in range(10):
        bus.publish(
            Event(
                type="voice.chat.user",
                source="test",
                ts=1.0 + index,
                payload={
                    "text": f"turn {index}",
                    "webspace_id": webspace_id,
                    "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
                },
            )
        )
        # Establish turn order explicitly. Concurrent handlers may finish
        # workspace resolution in a different order than publish() calls.
        assert await bus.wait_for_idle(timeout=10.0), bus.backlog_snapshot()
        await _drain_voice_chat_persist(router)

    last_tail = seen_stream[-1].payload["data"]
    assert last_tail["message_count"] == 8
    assert last_tail["total_message_count"] == 10
    assert last_tail["has_more_before"] is True
    assert last_tail["before_cursor"] == "2"
    assert last_tail["messages"][0]["text"] == "turn 2"

    bus.publish(
        Event(
            type="conversation.history.more",
            source="test",
            ts=20.0,
            payload={
                "webspace_id": webspace_id,
                "before_cursor": last_tail["before_cursor"],
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    assert await bus.wait_for_idle(timeout=10.0), bus.backlog_snapshot()
    await _drain_voice_chat_persist(router)

    expanded = seen_stream[-1].payload["data"]
    assert expanded["message_count"] == 10
    assert expanded["total_message_count"] == 10
    assert expanded["has_more_before"] is False
    assert expanded["before_cursor"] == "0"
    assert expanded["messages"][0]["text"] == "turn 0"
    assert expanded["messages"][-1]["text"] == "turn 9"
    assert len({message["id"] for message in expanded["messages"]}) == 10
    await router.stop()


async def test_voice_chat_stream_compacts_heavy_message_payloads(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    webspace_id = "compact-stream-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            )
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    seen_stream: list[Event] = []
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    heavy_notes = "x" * 80000
    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "apply notes",
                "webspace_id": webspace_id,
                "_meta": {
                    "route_id": "voice_chat",
                    "voice_chat_scope": "shared",
                    "prototype_review_notes": {"notes": heavy_notes},
                },
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    assert seen_stream
    message = seen_stream[-1].payload["data"]["messages"][-1]
    assert message["text"] == "apply notes"
    assert message["_meta"] == {"route_id": "voice_chat"}
    assert "prototype_review_notes" not in json.dumps(message, ensure_ascii=False)


async def test_chat_stream_compaction_retains_exact_bounded_source_message_identity():
    from adaos.services.router.voice_chat_stream import _compact_voice_chat_stream_message
    value = {"id": "reply", "text": "Applied", "thread_id": "project:mine",
             "_meta": {"source_message_id": "real-user-turn", "private_context": "not exported"}}
    compact = _compact_voice_chat_stream_message(value)
    assert compact["source_message_id"] == "real-user-turn"
    assert compact["thread_id"] == "project:mine"
    assert "private_context" not in compact.get("_meta", {})
    for invalid in (1, "", "x" * 241):
        assert "source_message_id" not in _compact_voice_chat_stream_message({"text": "Legacy", "source_message_id": invalid})


def test_voice_chat_stream_tail_is_utf8_byte_bounded_and_keeps_progress_sequence() -> None:
    messages = [
        {
            "id": f"message-{index}",
            "from": "hub",
            "text": "данные " * 300,
            "progress_group_id": "job-1",
            "progress_phase": f"phase-{index}",
            "progress_seq": index,
        }
        for index in range(24)
    ]

    compact = router_service_module._compact_voice_chat_stream_messages(messages)
    bounded, omitted = router_service_module._bound_voice_chat_stream_messages(compact, max_bytes=4096)

    encoded = json.dumps(bounded, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    assert len(encoded) <= 4096
    assert omitted > 0
    assert bounded[-1]["id"] == "message-23"
    assert bounded[-1]["progress_seq"] == 23
    assert [item["progress_seq"] for item in bounded] == sorted(item["progress_seq"] for item in bounded)


def test_builder_chat_stream_keeps_the_complete_review_within_a_bounded_tail() -> None:
    prompt = ("Описание проверяемого изменения. " * 182) + "Последнее условие."
    message = {"id": "review", "dialog_channel_id": "builder", "text": prompt}
    compact = router_service_module._compact_voice_chat_stream_messages(
        [{**message, "id": "previous"}, message],
    )
    visible, omitted = router_service_module._bound_voice_chat_stream_messages(compact, max_bytes=4096)

    assert omitted == 1
    assert [row["id"] for row in visible] == ["review"]
    assert visible[0]["text"] == prompt
    assert len(json.dumps(visible, ensure_ascii=False).encode("utf-8")) < 65536


@pytest.mark.parametrize(
    "dispatch, feedback",
    [
        ({"status": "pending"}, "Prototype · Confirmation received. Preparing to start."),
        ({"status": "dispatched", "outcome": {"attempt_id": "job-1"}}, "Prototype · The generation job was accepted."),
        ({"status": "outcome_unknown"}, "Prototype · The launch could not be confirmed."),
        ({"status": "input_required", "outcome": {"requested_input": "Where should Copy (F5) send the file?"}},
         "Where should Copy (F5) send the file?"),
        ({"status": "rejected", "outcome": {"reason_code": "prototype_current_source_unavailable"}},
         "Your request is saved. Builder could not verify the current interface for this edit. "
         "Use Dev tickets to report this problem from the current Change."),
        ({"status": "succeeded", "outcome": {"receipt_ref": "interface-locales:en,fr"}},
         "Builder saved the interface languages for new Prototype work."),
        ({"status": "succeeded", "outcome": {"receipt_ref": "localization-delta:sha256:example"}},
         "Builder identified the missing translations. The localization delta preserves existing wording."),
        ({"status": "succeeded", "outcome": {"receipt_ref": "locale-current:sha256:example"}},
         "This language already covers the localized interface keys in this Prototype."),
        ({"status": "succeeded", "outcome": {"receipt_ref": "semantic-source-current:003"}},
         "The working Prototype already uses the migrated source."),
    ],
)
def test_builder_chat_projects_the_actual_launch_status_on_the_consumed_review(monkeypatch, dispatch, feedback):
    from adaos.services.builder.prototype_chat_feedback import project

    message = {
        "id": "review", "dialog_channel_id": "builder", "conversation_id": "conversation",
        "thread_id": "prompt-project:scenario:example", "text": "Full plan\n\n✓ Selected: Correct prototype",
        "interaction_consumed": {"interaction_id": "interaction", "response_id": "answer"},
    }
    interaction = {
        "owner": "skill:builder_skill", "conversation_id": "conversation",
        "thread_id": message["thread_id"], "locale_context": {"locale": "en"},
        "metadata": {"proposal_digest": "reviewed"},
    }
    response = {
        "response_id": "answer", "status": "answered", "metadata": {"io_type": "web", "source_message_id": "review"},
        "consumed_command": {"command": "builder.prototype.edit"},
    }
    monkeypatch.setattr(
        router_service_module.conversation_store, "read_interaction_projection_inputs",
        lambda ids: {identity: {"interaction": interaction, "response": response, "dispatch": dispatch} for identity in ids},
    )
    view, states = project(router_service_module._compact_voice_chat_stream_messages([
        message, {**message, "id": "different-message"},
    ]))

    assert states == [("review", dispatch["status"])]
    assert view[0]["text"] == message["text"] + "\n\n" + feedback
    assert view[1]["text"] == message["text"]
    assert all("interaction_consumed" not in row and not row.get("actions") for row in view)


def test_voice_chat_stream_compaction_keeps_bounded_message_provenance() -> None:
    compact = router_service_module._compact_voice_chat_stream_message(
        {
            "id": "message-1",
            "from": "hub",
            "text": "done",
            "_meta": {
                "route_id": "voice_chat",
                "dialog_event_kind": "dialog.user_message",
                "origin_kind": "api",
                "private_payload": {"prompt": "x" * 10_000},
            },
        }
    )

    assert compact["_meta"] == {
        "route_id": "voice_chat",
        "dialog_event_kind": "dialog.user_message",
        "origin_kind": "api",
    }


async def test_voice_chat_user_autocorrects_text_before_nlu(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    seen_nlu: list[Event] = []
    webspace_id = "autocorrect-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            )
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "открой слайшоу",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    assert len(seen_nlu) == 1
    assert seen_nlu[0].payload["text"] == "открой слайдшоу"
    assert seen_nlu[0].payload["_meta"]["original_text"] == "открой слайшоу"
    assert seen_nlu[0].payload["_meta"]["autocorrected_text"] == "открой слайдшоу"
    assert doc.get_map("data")["voice_chat"]["messages"][0]["text"] == "открой слайшоу"


async def test_voice_chat_general_agent_describes_available_agents(monkeypatch) -> None:
    bus = LocalEventBus()
    doc = _Doc()
    seen_nlu: list[Event] = []
    webspace_id = "agent-roster-ws"
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    _patch_general_agent_name(monkeypatch)
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                node_id="hub-node",
                subnet_id="sn_home",
                root_settings=SimpleNamespace(llm=SimpleNamespace(allow_nlu_teacher=False)),
            )
        ),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc(doc))
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())
    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "Домашний ассистент, расскажи о своих агентах",
                "webspace_id": webspace_id,
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )

    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    assert seen_nlu == []
    response = doc.get_map("data")["voice_chat"]["messages"][-1]
    assert response["active_agent_id"] == "agent:core:general"
    assert response["active_agent_label"] == "Домашний ассистент"
    assert response["active_agent_gender"] == "male"
    assert response["active_agent_icon"] == "sparkles-outline"
    assert "Домашний ассистент" in response["text"]
    assert "Арсений" in response["text"]
    assert "Ника" in response["text"]
    assert "Мира" in response["text"]


async def test_voice_chat_user_continues_when_yjs_history_write_times_out(monkeypatch) -> None:
    class _SlowAsyncDoc:
        async def __aenter__(self):
            await asyncio.sleep(10)
            return object()

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    bus = LocalEventBus()
    seen_nlu: list[Event] = []
    seen_stream: list[Event] = []
    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "0")
    monkeypatch.setenv("ADAOS_VOICE_CHAT_YJS_TIMEOUT_S", "0.05")
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    async def _no_live_room(*_args, **_kwargs):
        return {"accepted": False, "applied": False, "reason": "room_not_ready"}

    monkeypatch.setattr(router_service_module, "submit_live_room_mutation", _no_live_room)
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _SlowAsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("nlp.intent.detect.request", lambda ev: seen_nlu.append(ev))
    bus.subscribe("io.out.stream.publish", lambda ev: seen_stream.append(ev))

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "Покажи браузеры",
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat", "voice_chat_scope": "shared"},
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)

    assert seen_nlu
    assert seen_nlu[0].payload["text"] == "Покажи браузеры"
    assert seen_stream
    assert seen_stream[0].payload["receiver"] == "voice_chat.messages"
    assert seen_stream[0].payload["data"]["messages"][0]["text"] == "Покажи браузеры"


async def test_voice_chat_user_appends_neural_intent_demo(monkeypatch) -> None:
    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    async def _fake_parse_text(text: str, **kwargs):
        calls.append((text, kwargs))
        return {
            "ok": True,
            "accepted": True,
            "intent": "weather.get",
            "via": "neural",
            "confidence": 0.91,
            "slots": {"city": "Moscow"},
        }

    doc = _Doc()
    bus = LocalEventBus()
    calls: list[tuple[str, dict[str, object]]] = []
    from adaos.services.nlu import neural_service_bridge

    monkeypatch.setenv("ADAOS_VOICE_CHAT_INTENT_DEMO", "1")
    monkeypatch.setattr(neural_service_bridge, "parse_text", _fake_parse_text)
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="voice.chat.user",
            source="test",
            ts=1.0,
            payload={
                "text": "weather in Moscow",
                "webspace_id": "desktop",
                "_meta": {"route_id": "voice_chat"},
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    messages = doc.get_map("data")["nodes"]["hub-node"]["voice_chat"]["messages"]
    assert messages[0]["from"] == "user"
    assert messages[1]["from"] == "hub"
    assert "Intent detector: weather.get" in messages[1]["text"]
    assert "via=neural" in messages[1]["text"]
    assert calls
    assert calls[0][0] == "weather in Moscow"
    assert calls[0][1]["webspace_id"] == "desktop"
    assert calls[0][1]["meta"]["voice_chat_intent_demo"] is True


async def test_io_out_chat_append_writes_node_scoped_history_without_crashing(monkeypatch) -> None:
    class _Txn:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb) -> bool:
            return False

    class _Map(dict):
        def set(self, txn, key, value):  # noqa: ARG002
            self[key] = value

        def to_json(self):
            return dict(self)

    class _Doc:
        def __init__(self) -> None:
            self._maps = {"data": _Map()}

        def get_map(self, name: str):
            return self._maps.setdefault(name, _Map())

        def begin_transaction(self):
            return _Txn()

    doc = _Doc()

    class _AsyncDoc:
        async def __aenter__(self):
            return doc

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    async def _fake_async_get_ydoc(*_args, **_kwargs):
        return _AsyncDoc()

    class _MetaCtx:
        async def __aenter__(self):
            return {}

        async def __aexit__(self, exc_type, exc, tb) -> bool:
            return False

    bus = LocalEventBus()
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(router_service_module, "async_get_ydoc", lambda *_args, **_kwargs: _AsyncDoc())
    monkeypatch.setattr(router_service_module, "ystore_write_metadata", lambda **_kwargs: _MetaCtx())

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()

    bus.publish(
        Event(
            type="io.out.chat.append",
            source="test",
            ts=1.0,
            payload={
                "text": "hello",
                "_meta": {
                    "webspace_id": "desktop",
                    "target_node_id": "member-3",
                    "voice_output_owner": {
                        "kind": "browser",
                        "endpoint_id": "browser:page-1",
                        "label": "Chrome",
                    },
                },
            },
        )
    )
    await bus.wait_for_idle(timeout=1.0)
    await _drain_voice_chat_persist(router)

    projected = doc.get_map("data")["nodes"]["member-3"]["voice_chat"]["messages"][0]
    assert projected["text"] == "hello"
    assert projected["voice_output_owner"] == {
        "kind": "browser",
        "endpoint_id": "browser:page-1",
        "label": "Chrome",
    }
    assert float(doc.get_map("data")["nodes"]["member-3"]["voice_chat"]["last_refresh_ts"]) > 0


async def test_io_out_chat_append_projects_telegram_controls_before_local_skip(monkeypatch) -> None:
    bus = LocalEventBus()
    outputs: list[Event] = []
    monkeypatch.setenv("HUB_TG_REPLY_VIA_ROOT_HTTP", "1")
    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(node_id="hub-node", subnet_id="sn-test")),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("tg.output.", lambda event: outputs.append(event))

    bus.publish(
        Event(
            type="io.out.chat.append",
            source="test",
            ts=1.0,
            payload={
                "id": "interaction-message-1",
                "from": "hub",
                "text": "Строитель: выбран проект test05_recipes.",
                "actions": [
                    {
                        "label": "Показать процесс",
                        "token": "ia:0:builder-process",
                    },
                    {
                        "label": "Открыть Preview",
                        "action": {
                            "type": "openUrl",
                            "params": {"url": "https://inimatic.com/?webspace=dev1-dev"},
                        },
                    }
                ],
                "_meta": {
                    "io_type": "telegram",
                    "route_id": "telegram",
                    "bot_id": "main-bot",
                    "hub_id": "sn-test",
                    "chat_id": "42",
                    "reply_to": 55,
                    "skip_voice_chat": True,
                },
            },
        )
    )
    assert await bus.wait_for_idle(timeout=1.0)

    assert len(outputs) == 1
    assert outputs[0].type == "tg.output.main-bot.chat.42"
    assert outputs[0].payload["messages"][0]["keyboard"]["inline_keyboard"] == [
        [{"text": "Показать процесс", "callback_data": "ia:0:builder-process"}],
        [{"text": "Открыть Preview", "url": "https://inimatic.com/?webspace=dev1-dev"}],
    ]


@pytest.mark.parametrize("selected", [False, True])
async def test_builder_publication_delivers_once_only_to_selected_route(monkeypatch, selected) -> None:
    from adaos.services import conversation_delivery, conversation_publication, conversation_store, durable_delivery

    bus = LocalEventBus()
    notices: list[Event] = []
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: SimpleNamespace(
        config=SimpleNamespace(node_id="hub-node", subnet_id="sn-test")))
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [
        {"target": {"io_type": "telegram", "node_id": "this"}}])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    router = RouterService(eventbus=bus, base_dir=Path("."))
    async def collect_notify(event):
        notices.append(event)
    monkeypatch.setattr(router, "_handle_notify_event", collect_notify)
    await router.start()
    bus.subscribe("ui.notify", lambda event: notices.append(event))
    conversation_id, route_id = "builder:browser", "builder:telegram"
    routes = [route_id] if selected else []
    conversation_store.upsert_conversation(conversation_id=conversation_id,
        owner="skill:builder_skill", webspace_id="builder-browser",
        policy={"output_route_ids": routes})
    durable_delivery.create_reply_route(conversation_id, transport="telegram", route_id=route_id,
        destination_ref={"hub_id": "sn-test", "bot_id": "test-bot", "chat_id": "test-chat"},
        principal_scope=["user:test"])
    receipts = []
    for role, identity in (("user", "brief-1"), ("hub", "answer-1"), ("user", "brief-1")):
        receipts.append(conversation_publication.publish(publication_key=identity,
            conversation_id=conversation_id, owner="skill:builder_skill", webspace_id="builder-browser",
            role=role, text=identity, channel_id="builder", route_ids=routes,
            meta={"skip_voice_chat": True}, bus=bus))
    assert await bus.wait_for_idle(timeout=10.0), bus.backlog_snapshot()
    assert receipts[0] == receipts[2]
    assert len(conversation_store.list_messages(conversation_id)) == 2
    sent = []

    class Adapter:
        def send(self, envelope, route, attempt):
            sent.append((envelope["payload"]["text"], route["destination_ref"]))
            return {"delivered": True, "receipt": {"external_message_ids": [str(len(sent))]}}

    adapter = Adapter()
    if selected:
        assert conversation_delivery.dispatch_once(adapter)
        assert conversation_delivery.dispatch_once(adapter)
        assert [text for text, _ in sent] == ["brief-1", "answer-1"]
        assert all(address["chat_id"] == "test-chat" for _, address in sent)
        assert all(conversation_publication.output_status(receipt["publication_id"])[0]["status"] == "delivered"
                   for receipt in receipts)
    assert not conversation_delivery.dispatch_once(adapter)
    assert len(sent) == (2 if selected else 0)
    assert notices == []
    await router.stop()


async def test_notification_delivery_uses_owner_root_after_skill_context_changes(monkeypatch) -> None:
    owner = SimpleNamespace(config=SimpleNamespace(node_id="owner-node", subnet_id="sn-owner",
        root_settings=SimpleNamespace(base_url="https://owner-root.example")))
    ambient = SimpleNamespace(config=SimpleNamespace(node_id="skill-node", subnet_id="sn-skill",
        root_settings=SimpleNamespace(base_url="https://skill-root.example")))
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: owner)
    router = RouterService(eventbus=LocalEventBus(), base_dir=Path("."))
    async def no_bootstrap():
        return None
    monkeypatch.setattr(router, "activate_after_promotion", no_bootstrap)
    monkeypatch.setattr(router, "_compose_handlers", lambda: [])
    monkeypatch.setattr(router, "_start_rules_watch", lambda: None)
    await router.start()
    router._rules = [{"target": {"io_type": "telegram", "node_id": "this"}}]
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: ambient)
    monkeypatch.setattr(router_service_module, "load_subnet_alias", lambda **_: None)
    sent = []
    monkeypatch.setattr(router_service_module.requests, "post", lambda url, **kwargs:
        sent.append((url, kwargs)) or SimpleNamespace(status_code=200))
    await router._handle_notify_event(Event(type="ui.notify", source="test", ts=1.0, payload={"text": "Builder completed"}))
    assert len(sent) == 1 and sent[0][0] == "https://owner-root.example/io/tg/send"
    assert sent[0][1]["json"]["hub_id"] == "sn-owner"


def test_interaction_dispatch_rehydrates_the_digest_protected_records(monkeypatch) -> None:
    durable_interaction = {
        "interaction_id": "interaction.builder",
        "generation": 1,
        "conversation_id": "conv.builder",
        "metadata": {
            "domain": "builder",
            "latest_response_id": "response.builder",
        },
    }
    durable_response = {
        "response_id": "response.builder",
        "interaction_id": "interaction.builder",
        "interaction_generation": 0,
        "actor_id": "transport:telegram:42",
        "values": {"confirmed": True},
        "metadata": {"io_type": "telegram"},
    }
    monkeypatch.setattr(
        router_service_module.conversation_store,
        "get_interaction",
        lambda interaction_id: dict(durable_interaction) if interaction_id == "interaction.builder" else None,
    )
    monkeypatch.setattr(
        router_service_module.conversation_store,
        "get_interaction_response",
        lambda response_id: dict(durable_response) if response_id == "response.builder" else None,
    )
    event_payload = {
        "interaction": {
            **durable_interaction,
            "metadata": {"domain": "builder", "delivery_only": True},
        },
        "response": {
            **durable_response,
            "metadata": {"io_type": "telegram", "delivery_only": True},
        },
        "duplicate": False,
    }

    hydrated = router_service_module._rehydrate_durable_interaction_event(event_payload)

    assert hydrated["interaction"] == durable_interaction
    assert hydrated["response"] == durable_response
    assert event_payload["response"]["metadata"]["delivery_only"] is True

    durable_interaction["metadata"]["latest_response_id"] = "response.newer"
    with pytest.raises(ValueError, match="superseded"):
        router_service_module._rehydrate_durable_interaction_event(event_payload)


async def test_runtime_update_interaction_dispatches_to_exact_executor(monkeypatch) -> None:
    from adaos.services import artifact_subscription_update

    calls: list[dict] = []

    class _Coordinator:
        def __init__(self, ctx):
            calls.append({"ctx": ctx})

        async def execute_qualified_runtime_update_interaction(
            self,
            interaction_id,
            response_id,
            **kwargs,
        ):
            calls.append(
                {
                    "interaction_id": interaction_id,
                    "response_id": response_id,
                    **kwargs,
                }
            )
            return {"ok": True}

    context = SimpleNamespace(name="runtime-context")
    monkeypatch.setattr(router_service_module, "get_ctx", lambda: context)
    monkeypatch.setattr(
        artifact_subscription_update,
        "ArtifactSubscriptionUpdateCoordinator",
        _Coordinator,
    )
    owned = await router_service_module._dispatch_runtime_compatibility_interaction(
        {
            "interaction": {
                "interaction_id": "interaction.update",
                "metadata": {
                    "pending_action_kind": "runtime_compatibility_exact_update"
                },
            },
            "response": {
                "response_id": "response.update",
                "metadata": {"webspace_id": "desktop-dev"},
            },
        }
    )
    unrelated = await router_service_module._dispatch_runtime_compatibility_interaction(
        {
            "interaction": {
                "interaction_id": "interaction.other",
                "metadata": {"pending_action_kind": "another_kind"},
            },
            "response": {"response_id": "response.other"},
        }
    )

    assert owned is True
    assert unrelated is False
    assert calls == [
        {"ctx": context},
        {
            "interaction_id": "interaction.update",
            "response_id": "response.update",
            "webspace_id": "desktop-dev",
            "lease_owner": "router:artifact-subscription-update",
        },
    ]


async def test_builder_interaction_response_dispatches_to_authoritative_dev_runtime(monkeypatch) -> None:
    bus = LocalEventBus()
    calls: list[tuple[str, str, dict]] = []
    outputs: list[Event] = []
    message_updates: list[dict] = []

    class _Manager:
        def __init__(self, **_kwargs):
            pass

        def run_dev_tool(self, skill, tool, payload, *, timeout=None):
            assert timeout == 180.0
            calls.append((skill, tool, dict(payload)))
            return {"ok": True, "status": "handled"}

    monkeypatch.setattr(
        router_service_module,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(node_id="hub-node", subnet_id="sn-test"),
            skill_ctx=_SkillCtx(),
            skills_repo=None,
            sql=None,
            git=None,
            paths=SimpleNamespace(),
            caps=None,
            settings=None,
        ),
    )
    monkeypatch.setattr(router_service_module, "SkillManager", _Manager)
    monkeypatch.setattr(router_service_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(router_service_module, "_dialog_runtime_uses_dev_webspace", lambda value: value == "dev1-dev")
    monkeypatch.setattr(
        router_service_module,
        "_rehydrate_durable_interaction_event",
        lambda payload: dict(payload),
    )
    monkeypatch.setattr(router_service_module, "load_rules", lambda *_args, **_kwargs: [])
    monkeypatch.setattr(router_service_module, "watch_rules", lambda *_args, **_kwargs: (lambda: None))
    monkeypatch.setattr(
        router_service_module.conversation_store,
        "get_message",
        lambda message_id: {
            "id": message_id,
            "webspace_id": "dev1",
            "text": "Choose a project",
            "actions": [{"label": "Recipes"}],
        },
    )

    def _update_message(message_id, **kwargs):
        message_updates.append({"message_id": message_id, **kwargs})
        return {
            "id": message_id,
            "webspace_id": "dev1",
            "text": kwargs["text"],
            **dict(kwargs.get("payload") or {}),
        }

    monkeypatch.setattr(router_service_module.conversation_store, "update_message", _update_message)

    router = RouterService(eventbus=bus, base_dir=Path("."))
    await router.start()
    bus.subscribe("tg.output.", lambda event: outputs.append(event))
    bus.publish(
        Event(
            type="conversation.interaction.responded",
            source="test",
            ts=1.0,
            payload={
                "interaction": {
                    "interaction_id": "interaction.builder",
                    "conversation_id": "conv.builder",
                    "prompt": "Конструктор: проекты в разработке:\n- Recipes (recipes)",
                    "metadata": {
                        "domain": "builder",
                        "project_ref": "scenario:builder",
                        "source_webspace_id": "dev1",
                        "execution_webspace_id": "dev1-dev",
                    },
                },
                "response": {
                    "response_id": "response.builder",
                    "idempotency_key": "fixture:response.builder",
                    "consumed_command": {
                        "action_id": "select-recipes",
                        "label": "Выбрать recipes",
                        "command": "builder.project.select",
                        "value": "recipes",
                        "target_ref": {"kind": "scenario", "id": "recipes", "title": "Recipes"},
                    },
                    "metadata": {
                        "io_type": "telegram",
                        "route_id": "telegram",
                        "bot_id": "main-bot",
                        "hub_id": "sn-test",
                        "chat_id": "42",
                        "telegram_source_message_id": 900,
                        "telegram_callback_query_id": "callback-3230",
                    },
                },
                "duplicate": False,
            },
        )
    )
    assert await bus.wait_for_idle(timeout=2.0)

    assert len(calls) == 1
    assert calls[0][0:2] == ("builder_skill", "handle_interaction_response")
    assert calls[0][2]["webspace_id"] == "dev1-dev"
    assert calls[0][2]["_meta"]["source_webspace_id"] == "dev1"
    # An event cannot authorize a provider edit. The persisted native callback
    # owns delivery separately from this Builder execution.
    assert outputs == []

    bus.publish(
        Event(
            type="conversation.interaction.responded",
            source="test",
            ts=2.0,
            payload={
                "interaction": {
                    "interaction_id": "interaction.builder.web",
                    "conversation_id": "conv.builder",
                    "locale_context": {"locale": "en"},
                    "metadata": {
                        "domain": "builder",
                        "project_ref": "scenario:builder",
                        "source_webspace_id": "dev1",
                        "execution_webspace_id": "dev1-dev",
                    },
                },
                "response": {
                    "response_id": "response.builder.web",
                    "idempotency_key": "fixture:response.builder.web",
                    "status": "answered",
                    "consumed_command": {
                        "action_id": "select-recipes",
                        "label": "Recipes",
                        "command": "builder.project.select",
                        "value": "recipes",
                        "target_ref": {"kind": "scenario", "id": "recipes"},
                    },
                    "metadata": {
                        "io_type": "web",
                        "webspace_id": "dev1",
                        "source_message_id": "message.builder.web",
                    },
                },
                "duplicate": False,
            },
        )
    )
    assert await bus.wait_for_idle(timeout=2.0)
    assert message_updates == [
        {
            "message_id": "message.builder.web",
            "text": "Choose a project\n\n✓ Selected: Recipes",
            "payload": {
                "actions": [],
                "interaction_consumed": {
                    "interaction_id": "interaction.builder.web",
                    "response_id": "response.builder.web",
                    "command": "builder.project.select",
                    "label": "Recipes",
                },
            },
        }
    ]
