import json
import runpy
import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from adaos.domain.personalization_access import SubjectRef
from adaos.services import (
    conversation_delivery,
    conversation_inference as wait,
    conversation_inference_delivery as delivery,
)
from adaos.services import (
    conversation_response,
    conversation_store as store,
    max_delivery,
)
from adaos.services.agent_context import get_ctx
from adaos.services.notifications.endpoints import EndpointService
from adaos.services.policy.caller import verified_caller


@pytest.fixture
def turn(monkeypatch):
    source = "human." + uuid4().hex
    address = dict(
        conversation_id="conversation." + source,
        webspace_id="desk",
        thread_id="thread." + source,
        channel_id="builder",
        owner="skill:builder_skill",
    )
    store.upsert_conversation(
        conversation_id=address["conversation_id"],
        webspace_id="desk",
        owner=address["owner"],
    )
    store.append_message(
        **address,
        role="user",
        text="Find my current project",
        payload={"id": source, "from": "user"},
        route_id="voice_chat",
    )
    hub = SimpleNamespace(sql=get_ctx().sql, config=SimpleNamespace(subnet_id="h"))
    monkeypatch.setattr(max_delivery, "get_ctx", lambda: hub)
    monkeypatch.setattr(
        EndpointService,
        "personal_dialog_principal",
        lambda self, transport, route: "user:alice",
    )
    return source, address


def answer(turn, text="Here is the result", actions=None):
    source, address = turn
    return conversation_response.materialize_response(
        {"content": [{"type": "text", "text": text}], "actions": actions or []},
        **address,
        source="router.voice_chat",
        meta={"source_message_id": source},
        route_id="voice_chat",
        request_id=source,
        publish_chat_event=False,
    )["stored_message"]


def private_route(transport):
    return dict(
        io_type=transport,
        hub_id="h",
        bot_id="b",
        chat_id="42",
        user_id="42",
        binding_id="bound",
        webspace_id="desk",
    )


def observe_stand_turn(source, channel):
    stand = Path(__file__).resolve().parents[1] / "e2e/stand/observe-builder-channel-turn.py"
    observe = runpy.run_path(str(stand))["observe"]
    with get_ctx().sql.connect(read_only=True) as con:
        return observe(con, source, channel)["status"]


def test_stand_distinguishes_a_delivered_router_error_from_a_reply(turn):
    source, address = turn
    wait.record(source, "job", 1, "processing", "en", "user:alice")
    conversation_response.materialize_response(
        {"content": [{"type": "text", "text": "The request failed"}]}, **address,
        source="router.voice_chat", meta={"source_message_id": source, "dialog_error_class": "tool_non_ok"},
        route_id="voice_chat", request_id=source, publish_chat_event=False)
    delivery.reconcile_once(SimpleNamespace(publish=lambda _: None), now=time.time() + 1)
    stand = Path(__file__).resolve().parents[1] / "e2e/stand/observe-builder-channel-turn.py"
    with get_ctx().sql.connect(read_only=True) as con:
        result = runpy.run_path(str(stand))["observe"](con, source, "web")
    assert result["status"] == "reply_recorded" and result["dialog_error"]


def outbound_command(transport, events):
    if transport == "telegram":
        body = next(
            item.payload
            for item in reversed(events)
            if item.type == "tg.output.b.chat.42"
        )
        return body, body["_protocol"]
    with get_ctx().sql.connect() as con:
        body = json.loads(
            con.execute(
                "SELECT request_json FROM max_outbound_attempts ORDER BY rowid DESC LIMIT 1"
            ).fetchone()[0]
        )
    return body, body


def acknowledge(transport, protocol, mid):
    receipt = {
        "schema": f"adaos.{transport}.delivery_receipt.v1",
        "receipt_id": uuid4().hex,
        "transport": transport,
        "delivered": True,
        "delivery_attempt_id": protocol["delivery_attempt_id"],
        "operation_key": protocol["operation_key"],
        "external_message_ids": [mid],
        "completed_at": "2026-12-08T12:00:00Z",
    }
    if transport == "max":
        max_delivery.complete({**receipt, "error": None})
    else:
        conversation_delivery.apply_receipt(receipt)


@pytest.mark.parametrize("transport", ["telegram", "max"])
def test_slow_reply_coalesces_wait_edits_and_reconciles_the_original_copy_after_restart(
    turn, transport
):
    source, address = turn
    route = private_route(transport)
    wait.record(source, "job-a", 0, "subscription", "en", "user:alice", route)
    now = time.time() + 1
    events = []
    bus = SimpleNamespace(publish=events.append)

    assert delivery.reconcile_once(bus, now=now)
    initial, first = outbound_command(transport, events)
    assert "your subscription" in initial["messages"][0]["text"] and not initial.get(
        "options"
    )
    wait.record(source, "job-a", 0, "service_demand", "en", "user:alice", route)
    wait.record(source, "job-a", 0, "processing", "en", "user:alice", route)
    options = [{"label": "View plan", "url": "https://example.test/plan"}]
    reply = answer(turn, "X" * 3002, actions=options)
    assert delivery.owns_copy(reply, route) and delivery.owns_copy(
        reply, {**route, "chat_id": "somewhere else"}
    )
    # A new worker sees a final answer before the first send has a receipt.
    bus = SimpleNamespace(publish=events.append)
    assert delivery.reconcile_once(bus, now=now + 4)
    _, pending = outbound_command(transport, events)
    assert pending["operation_key"] == first["operation_key"]
    assert observe_stand_turn(source, transport) == "awaiting_final"
    mid = "123" if transport == "telegram" else "mid.123"
    acknowledge(transport, first, mid)
    assert delivery.reconcile_once(bus, now=now + 8)
    assert delivery.reconcile_once(bus, now=now + 9)
    edit, edit_identity = outbound_command(transport, events)
    assert str(edit["options"]["edit_message_id"]) == mid
    assert len(edit["messages"]) == 1 and edit["messages"][0]["text"] == "X" * 3000
    assert (
        edit["messages"][0]["keyboard"]["inline_keyboard"][0][0]["url"]
        == options[0]["url"]
    )
    with pytest.raises(ValueError, match="original provider message"):
        acknowledge(transport, edit_identity, "999")
    acknowledge(transport, edit_identity, mid)
    assert delivery.reconcile_once(bus, now=now + 13)
    assert delivery.reconcile_once(bus, now=now + 14)
    tail, tail_id = outbound_command(transport, events)
    assert not tail.get("options") and [x["text"] for x in tail["messages"]] == ["XX"]
    acknowledge(transport, tail_id, "124")
    assert delivery.reconcile_once(bus, now=now + 18)
    wait.record(source, "old-job", 0, "provider", "en", "user:alice", route)
    assert not delivery.reconcile_once(bus, now=now + 24)
    assert observe_stand_turn(source, transport) == "original_message_edited"
    history = store.list_messages(address["conversation_id"])
    assert wait.overlays(history) == history and [x["id"] for x in history] == [
        source,
        reply["id"],
    ]


def test_recovery_edits_the_original_wait_for_an_already_recorded_alias_reply(turn, monkeypatch):
    from adaos.services.builder import dialogue_recovery
    from adaos.services.conversation_links import BUILDER_CONVERSATION_ID

    source = "human." + uuid4().hex
    trace, request = "trace." + source, "request." + source
    addr = {**turn[1], "conversation_id": BUILDER_CONVERSATION_ID}
    old = BUILDER_CONVERSATION_ID + "." + addr["webspace_id"]
    route = private_route("max")
    for cid in (old, addr["conversation_id"]):
        store.upsert_conversation(conversation_id=cid, owner=addr["owner"], webspace_id=addr["webspace_id"])
    store.append_message(**{**addr, "conversation_id": old}, role="user", text="Show status",
                         payload={"id": source, "conversation_id": old}, meta={"request_id": request},
                         request_id=request, turn_trace_id=trace)
    wait.record(source, "original-job", 0, "processing", "en", "user:alice", route, recovery={"transport": "personal"})
    now = time.time() + 1
    events = []
    bus = SimpleNamespace(publish=events.append)
    assert delivery.reconcile_once(bus, now=now)
    _, first = outbound_command("max", events)
    acknowledge("max", first, "mid.123")
    assert delivery.reconcile_once(bus, now=now + 5)

    answer_text = "The original task is in review"
    stored = conversation_response.materialize_response(
        {"message": answer_text}, **addr, request_id=request, turn_trace_id=trace, source="router.voice_chat",
        meta={"source_message_id": source, "io_type": "max", "request_id": request},
        publish_chat_event=False)["stored_message"]
    assert stored["id"] != wait._reply_id(source)
    store.merge_conversations(source_conversation_id=old, target_conversation_id=addr["conversation_id"], expected_owner=addr["owner"])
    assert delivery._existing_alias_reply(store.get_message(source), "Unrelated answer") is None
    monkeypatch.setattr(dialogue_recovery, "read_accepted", lambda row: {"message": answer_text})
    assert wait.recover_failed_invocation(source, addr["webspace_id"], addr["conversation_id"], addr["thread_id"])
    assert delivery.reconcile_once(bus, now=now + 8)
    edit, operation = outbound_command("max", events)
    assert edit["options"]["edit_message_id"] == "mid.123"
    assert operation["operation_key"].startswith("inference-edit:" + wait._reply_id(source) + ".-1:")
    acknowledge("max", operation, "mid.123")
    assert delivery.reconcile_once(bus, now=now + 12)
    assert wait.reply_for(source, addr["webspace_id"], addr["conversation_id"], addr["owner"], thread=addr["thread_id"]) == stored["id"]
    assert delivery.owns_copy(stored, stored["_meta"])
    assert not store.get_message(wait._reply_id(source))
    assert observe_stand_turn(source, "max") == "historical_reply_reconciled"


@pytest.mark.parametrize("transport", ["max", "telegram"])
def test_stand_rejects_an_extra_messenger_send_for_the_same_reply(turn, transport):
    from adaos.services.router import max_projection, telegram_projection

    source, _ = turn
    route = private_route(transport)
    wait.record(source, "accepted", 0, "processing", "en", "user:alice", route)
    reply = answer(turn)
    events = []
    bus = SimpleNamespace(publish=events.append)
    now = time.time() + 1
    assert delivery.reconcile_once(bus, now=now)
    _, protocol = outbound_command(transport, events)
    acknowledge(transport, protocol, "101")
    assert delivery.reconcile_once(bus, now=now + 5)
    assert observe_stand_turn(source, transport) == "final_sent_once"

    if transport == "max":
        assert max_projection.project(reply, route)
        _, standalone = outbound_command("max", events)
    else:
        _, output = telegram_projection._telegram_output_projection(reply, route)
        standalone = output["_protocol"]
    assert observe_stand_turn(source, transport) == "separate_dialog_attempt"
    acknowledge(transport, standalone, "102")
    assert observe_stand_turn(source, transport) == "duplicate_final_observed"


@pytest.mark.parametrize("reason", ["subscription", "provider_verification"])
def test_web_shared_projection_and_private_viewer_reconnect_never_add_wait_text_to_history(
    turn,
    reason,
):
    source, address = turn
    timeline = store.list_messages(address["conversation_id"])
    assert wait.overlays(timeline) == timeline
    wait.record(source, "job", 0, reason, "en", "user:alice")
    assert wait.overlays(timeline, now=time.time() - 0.1) == timeline
    public = wait.overlays(timeline, now=time.time() + 1)
    key = public[-1]["id"]
    assert public[-1]["text"] == wait.notice("processing", "en")
    assert store.list_messages(address["conversation_id"]) == timeline
    assert (
        store.search_messages(
            "subscription", conversation_id=address["conversation_id"]
        )
        == []
    )
    for who in ("alice", "bob"):
        with verified_caller(SubjectRef("user", who)):
            expected = (
                {key: wait.notice(reason, "en", personal=True)}
                if who == "alice"
                else {}
            )
            assert wait.personal_notices("desk", [key]) == expected
            assert not wait.personal_notices("other", [key])
    assert answer(turn)["id"] == key
    wait.record(source, "late", 1, "service_demand", "en", "user:alice")
    assert len(wait.overlays(store.list_messages(address["conversation_id"]))) == 2
    with verified_caller(SubjectRef("user", "alice")):
        assert not wait.personal_notices("desk", [key])


def test_observer_offers_verification_only_for_the_held_personal_connection():
    from adaos.services.ai.wait_status import admission_observer

    changes = []
    observe = admission_observer(lambda job, reason: changes.append((job, reason)))
    record = {"job_id": "job", "status": "queued", "wait_reason": "provider"}
    observe(record)
    observe(
        {
            **record,
            "funding_source": "managed",
            "resume_action": "verify_personal_access",
        }
    )
    observe({**record, "funding_source": "personal_subscription"})
    observe(
        {
            **record,
            "funding_source": "personal_subscription",
            "resume_action": "verify_personal_access",
        }
    )
    observe({**record, "status": "running"})
    assert changes == [
        ("job", "provider"),
        ("job", "provider_verification"),
        ("job", "processing"),
    ]


def test_lost_worker_emits_one_truthful_final_without_dispatching_inference(turn):
    source, address = turn
    wait.record(source, "durable-inference", 0, "processing", "ru", "user:alice")
    with get_ctx().sql.connect() as con:
        con.execute(
            "UPDATE conversation_inference_turns SET pid=2147483647 WHERE source_id=?",
            (source,),
        )
        con.commit()
    bus = SimpleNamespace(publish=lambda _: None)
    now = time.time() + 1
    assert delivery.reconcile_once(bus, now=now)
    assert len(store.list_messages(address["conversation_id"])) == 1
    assert delivery.reconcile_once(bus, now=now + delivery.INTERRUPTION_GRACE_SECONDS)
    history = store.list_messages(address["conversation_id"])
    assert len(history) == 2 and "перезапуске Hub" in history[1]["text"]
    assert history[1]["id"] == wait.reply_for(
        source, "desk", address["conversation_id"], address["owner"]
    )
    assert not delivery.reconcile_once(bus, now=now + 60)


@pytest.mark.parametrize("transport", ["web", "telegram", "max"])
def test_verified_builder_observes_each_root_poll_and_only_its_original_turn(
    transport, monkeypatch
):
    from adaos.sdk.io.context import io_meta
    from adaos.sdk.llm import llm_client
    from adaos.services.policy.invocation import (
        dialog_source_message_id,
        verified_invocation,
    )

    workspace = "w-" + uuid4().hex
    actor = "user:alice" if transport == "web" else f"transport:{transport}:alice"
    route = dict(
        io_type=transport,
        hub_id="h",
        bot_id="b",
        chat_id="15",
        user_id="15",
        binding_id="bound",
    )
    ctx = get_ctx()
    monkeypatch.setattr(
        type(ctx.skill_ctx), "get", lambda self: SimpleNamespace(name="builder_skill")
    )
    monkeypatch.setattr(
        EndpointService,
        "personal_dialog_principal",
        lambda self, kind, meta: "user:alice",
    )
    with (
        verified_invocation(
            request_id=workspace,
            idempotency_key=workspace,
            webspace_id=workspace,
            conversation_actor_id=actor,
        ),
        verified_caller(SubjectRef("user", "alice")),
        io_meta(route),
    ):
        source = dialog_source_message_id(workspace)
        store.upsert_conversation(
            conversation_id=workspace,
            webspace_id=workspace,
            owner="skill:builder_skill",
        )
        store.append_message(
            conversation_id=workspace,
            webspace_id=workspace,
            thread_id="project",
            channel_id="builder",
            owner="skill:builder_skill",
            role="user",
            text="What needs review?",
            payload={"id": source, "from": "user"},
        )
        observe = wait.observer(source, locale="ru")
        assert observe and wait.observer("another-turn") is None
        job = "llmjob.fixture"
        observed = []
        statuses = iter(
            [
                ("queued", "subscription"),
                ("queued", "subscription"),
                ("queued", "service_demand"),
                ("running", None),
                ("succeeded", None),
            ]
        )

        def poll(*args, **kwargs):
            with ctx.sql.connect() as con:
                row = con.execute(
                    "SELECT reason,revision FROM conversation_inference_turns WHERE source_id=?",
                    (source,),
                ).fetchone()
                observed.append(tuple(row) if row else None)
            status, reason = next(statuses)
            return {
                "job_id": job,
                "status": status,
                "wait_reason": reason,
                "response": {"private": "never in the wait record"},
            }

        monkeypatch.setattr(llm_client, "get_response_job", poll)
        result = llm_client._wait_response_job_loop(
            job, poll_interval_s=0.25, timeout_s=6, on_admission=observe
        )
        assert result["status"] == "succeeded"
        assert observed == [
            None,
            ("subscription", 1),
            ("subscription", 1),
            ("service_demand", 2),
            ("processing", 3),
        ]
        with ctx.sql.connect() as con:
            row = con.execute(
                "SELECT language,route_json FROM conversation_inference_turns WHERE source_id=?",
                (source,),
            ).fetchone()
        assert row[0] == "ru"
        if transport == "web":
            assert row[1] is None
        else:
            assert json.loads(row[1]) == {**route, "webspace_id": workspace}
        with verified_caller(SubjectRef("user", "bob")):
            assert wait.observer(source) is None


def test_fast_final_and_definitive_refusal_do_not_create_a_wait_message(turn):
    source, address = turn
    from adaos.services.ai.wait_status import admission_observer

    history = store.list_messages(address["conversation_id"])
    callback = admission_observer(
        lambda job, reason: wait.record(source, job, 0, reason, "en", "user:alice")
    )
    callback({"status": "rejected", "error": "llm_queue_capacity_exhausted"})
    assert observe_stand_turn(source, "web") == "accepted_turn_not_observed"
    assert (
        wait.reply_for(source, "desk", address["conversation_id"], address["owner"])
        is None
    )
    callback({"status": "running", "job_id": "accepted"})
    assert wait.overlays(history) == history
    reply = answer(turn)
    bus = SimpleNamespace(publish=lambda _: None)
    assert delivery.reconcile_once(bus, now=time.time() + 2)
    assert observe_stand_turn(source, "web") == "reply_recorded"
    assert len(store.list_messages(address["conversation_id"])) == 2
    assert not delivery.reconcile_once(
        bus, now=time.time() + delivery.RECEIPT_RETENTION_SECONDS + 20
    )
    assert (
        wait.reply_for(source, "desk", address["conversation_id"], address["owner"])
        == reply["id"]
    )


@pytest.mark.parametrize("transport", ["web", "telegram", "max"])
def test_restarted_hub_follows_the_original_managed_job_to_a_validated_reply(
    turn, monkeypatch, transport
):
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from adaos.sdk.llm import llm_client
    from adaos.services.root.client import RootHttpClient

    source, address = turn
    job = "accepted-root-job"
    reads = []

    class Root(BaseHTTPRequestHandler):
        def do_GET(self):
            reads.append((self.path, self.headers.get("X-AdaOS-Inference-Viewer")))
            record = {"job_id": job, "request_id": source + ".dialogue.1"}
            if len(reads) == 1:
                record.update(status="queued", wait_reason="service_demand")
            else:
                result = json.dumps(
                    {
                        "reply": "Here is the checked result",
                        "proposals": [],
                        "observation_ref": None,
                    }
                )
                record.update(status="succeeded", response={"output_text": result})
            data = json.dumps(record).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *_):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Root)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    origin = "http://127.0.0.1:" + str(server.server_port)
    http = RootHttpClient(base_url=origin)
    monkeypatch.setattr(
        llm_client,
        "_root_http_client",
        lambda ctx: (http, SimpleNamespace(subnet_id="subnet-1")),
    )
    monkeypatch.setenv("ADAOS_SUBNET_ID", "subnet-1")
    try:
        route = private_route(transport) if transport != "web" else None
        wait.record(
            source,
            job,
            1,
            "subscription",
            "en",
            "user:alice",
            route,
            recovery={"transport": "root", "origin": origin, "context_read": True},
        )
        with get_ctx().sql.connect() as con:
            path = con.execute("PRAGMA database_list").fetchone()[2]
        # A separate foreground process owns the durable record up to its abrupt exit.
        worker = subprocess.run(
            [
                sys.executable,
                "-c",
                "import os,psutil,sqlite3,sys; c=sqlite3.connect(sys.argv[1]); "
                "c.execute('UPDATE conversation_inference_turns SET pid=?,birth=? WHERE source_id=?',"
                "(os.getpid(),int(psutil.Process().create_time()*1000),sys.argv[2])); c.commit(); os._exit(17)",
                path,
                source,
            ],
            timeout=15,
        )
        assert worker.returncode == 17
        events = []
        bus = SimpleNamespace(publish=events.append)
        now = time.time() + 1
        assert delivery.reconcile_once(bus, now=now)
        if route:
            initial, pending = outbound_command(transport, events)
            assert "your subscription" in initial["messages"][0][
                "text"
            ] and not initial.get("options")
            mid = "123" if transport == "telegram" else "mid.123"
            acknowledge(transport, pending, mid)
        assert delivery.reconcile_once(bus, now=now + 31)
        with verified_caller(SubjectRef("user", "alice")):
            assert (
                "high demand"
                in wait.personal_notices("desk", [wait._reply_id(source)])[
                    wait._reply_id(source)
                ]
            )
        assert delivery.reconcile_once(bus, now=now + 42)
        history = store.list_messages(address["conversation_id"])
        assert [row["text"] for row in history] == [
            "Find my current project",
            "Here is the checked result",
        ]
        assert history[1]["id"] == wait._reply_id(source)
        if route:
            edit, final = outbound_command(transport, events)
            assert str(edit["options"]["edit_message_id"]) == mid
            assert edit["messages"][0]["text"] == history[1]["text"]
            acknowledge(transport, final, mid)
            assert delivery.reconcile_once(bus, now=now + 50)
        assert len(reads) == 2 and reads[0] == reads[1]
        assert reads[0][0] == "/v1/hub/llm/jobs/" + job
        import hashlib

        assert reads[0][1] == hashlib.sha256(b"subnet-1\0user:alice").hexdigest()
        assert not delivery.reconcile_once(bus, now=now + 100)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def test_personal_recovery_verifies_connection_read_and_actions_before_presenting_text(
    monkeypatch,
):
    from adaos.services.builder import dialogue, dialogue_recovery

    record = {
        "status": "completed",
        "binding_ref": "bound",
        "output_text": json.dumps({"reply": "Private answer", "proposals": []}),
        "tool_telemetry": {
            "toolset": dialogue.TOOLSET,
            "tool_calls": [{"name": dialogue.READ["name"], "status": "completed"}],
        },
    }

    def job(principal, consumer, identifier):
        assert (principal, consumer, identifier) == (
            "user:alice",
            "skill:builder_skill",
            "private-job",
        )
        return record

    service = SimpleNamespace(
        job=job, provider=SimpleNamespace(binding_ref=lambda: "bound")
    )
    monkeypatch.setattr(
        "adaos.services.ai.service.ai_service", lambda ctx, existing_only: service
    )
    row = dict(
        recovery_json=json.dumps({"transport": "personal", "binding": "bound"}),
        principal="user:alice",
        job_id="private-job",
        language="en",
    )
    read = lambda: dialogue_recovery.read_accepted(row)
    assert read() == {"message": "Private answer"}
    record["tool_telemetry"]["tool_calls"] = []
    assert "current project context" in read()["message"]
    record.update(status="queued", wait_reason="provider")
    assert read() == {"reason": "provider"}
    record["status"] = "cancelled"
    assert "cancelled" in read()["message"]
    service.provider.binding_ref = lambda: "replacement"
    assert "current connection" in read()["message"]
    assert (
        dialogue.recovered_text(
            json.dumps(
                {
                    "reply": "obsolete",
                    "proposals": [],
                    "observation_ref": "current_prototype_submission",
                }
            )
        )
        is None
    )


def test_router_handoff_after_skill_failure_rechecks_the_exact_source_and_topic(turn):
    source, address = turn
    job = "accepted-job"
    wait.record(
        source,
        job,
        0,
        "processing",
        "en",
        "user:alice",
        recovery={
            "transport": "root",
            "origin": "http://localhost:9000",
            "context_read": True,
        },
    )
    args = (
        source,
        address["webspace_id"],
        address["conversation_id"],
        address["thread_id"],
    )
    for column in range(len(args)):
        wrong_scope = list(args)
        wrong_scope[column] = "different"
        assert not wait.recover_failed_invocation(*wrong_scope)
    assert wait.recover_failed_invocation(*args)
    with get_ctx().sql.connect() as con:
        assert tuple(
            con.execute(
                "SELECT job_id,pid,abandoned_since FROM conversation_inference_turns WHERE source_id=?",
                (source,),
            ).fetchone()
        ) == (job, 0, 0)
    answer(turn)
    assert wait.recover_failed_invocation(*args)
    assert len(store.list_messages(address["conversation_id"])) == 2


def test_builder_transfers_an_accepted_job_on_foreground_timeout(monkeypatch):
    from adaos.sdk.builder import conversation
    from adaos.sdk.llm.llm_client import LlmJobWaitTimeout
    from adaos.services.policy.invocation import (
        dialog_source_message_id,
        verified_invocation,
    )

    workspace = "w-" + uuid4().hex
    owner = "skill:builder_skill"
    job = "root-job"
    ctx = get_ctx()
    monkeypatch.setattr(
        type(ctx.skill_ctx), "get", lambda self: SimpleNamespace(name="builder_skill")
    )
    monkeypatch.setattr(
        conversation, "_dialog_model", lambda _: ("managed", {}, "user")
    )
    with (
        verified_invocation(
            request_id=workspace,
            idempotency_key=workspace,
            webspace_id=workspace,
            conversation_actor_id="user:alice",
        ),
        verified_caller(SubjectRef("user", "alice")),
    ):
        source = dialog_source_message_id(workspace)
        store.upsert_conversation(
            conversation_id=workspace, webspace_id=workspace, owner=owner
        )
        store.append_message(
            conversation_id=workspace,
            webspace_id=workspace,
            thread_id="project",
            owner=owner,
            channel_id="builder",
            role="user",
            text="What needs review?",
            payload={"id": source, "from": "user"},
        )

        def disconnected(messages, **opts):
            observer = wait.observer(
                opts["request_id"], dialogue_transport="root", context_read=True
            )
            observer(
                {
                    "job_id": job,
                    "status": "queued",
                    "_client": {"base_url": "http://localhost:9000"},
                }
            )
            with verified_caller(SubjectRef("user", "bob")):
                assert not wait.release_observer(source, job)
            assert not wait.release_observer(source, "another-job")
            raise LlmJobWaitTimeout(
                dict(
                    job_id=job,
                    root_status="queued",
                    reason="poll_unavailable",
                    elapsed_ms=60000,
                    last_poll_error="fixture",
                )
            )

        monkeypatch.setattr(conversation, "_root_dialogue", disconnected)
        result = conversation.respond(
            "What needs review?",
            frame={},
            request_id=source,
            locale="ru",
            conversation_id=workspace,
            thread_id="project",
        )
        assert (
            result["status"] == "observing" and result["message_mode"] == "receipt_only"
        )
        assert conversation.prepare_reply(result)["message_mode"] == "receipt_only"
        assert result["effects"] == []
        with ctx.sql.connect() as con:
            assert tuple(
                con.execute(
                    "SELECT job_id,pid,abandoned_since FROM conversation_inference_turns WHERE source_id=?",
                    (source,),
                ).fetchone()
            ) == (job, 0, 0)
