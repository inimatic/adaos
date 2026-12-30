from __future__ import annotations

import copy
from contextlib import contextmanager
from datetime import datetime
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from adaos.sdk import chat
from adaos.services import conversation_interactions, conversation_store
from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import LocalEventBus
from adaos.services.pending_action_projection import (
    PendingActionProjectionError,
    project_pending_action,
    project_pending_action_from_store,
    project_pending_action_page_from_store,
)


def _projection_fixture() -> tuple[dict, dict]:
    interaction = conversation_interactions.create_interaction(
        persist=False,
        interaction_id="interaction.pa.fixture",
        conversation_id="conversation.pa.fixture",
        owner="skill:builder",
        prompt="Create the reviewed repair tasks?",
        input_spec={
            "kind": "choice",
            "required_fields": [],
            "choices": [
                {"value": "preview", "label": "Preview", "description": None},
                {"value": "create", "label": "Create tasks", "description": None},
            ],
            "sensitive": False,
        },
        actions=[
            {
                "action_id": "preview",
                "label": "Preview",
                "command": "repair.preview",
                "value": "preview",
                "risk": "read",
                "confirmation_required": False,
                "principal_scope": ["user"],
                "target_ref": {"kind": "eval", "id": "eval.1"},
            },
            {
                "action_id": "create",
                "label": "Create tasks",
                "command": "repair.create",
                "value": "create",
                "risk": "local_write",
                "confirmation_required": True,
                "principal_scope": ["user:owner"],
                "target_ref": {"kind": "eval", "id": "eval.1"},
            },
        ],
        task_ref={"kind": "builder_eval", "id": "eval.1"},
        workflow_ref={"kind": "workflow", "id": "repair.eval.1", "generation": 3},
        metadata={
            "pending_action_kind": "builder.eval_repair.review",
            "evidence_refs": [{"kind": "report", "digest": "sha256:" + "a" * 64}],
        },
        now="2026-10-07T00:00:00+00:00",
    )
    profile = conversation_interactions.standard_capability_profile("web", persist=False)
    presentation = conversation_interactions.negotiate_presentation(
        interaction,
        profile,
        persist=False,
        now="2026-10-07T00:00:01+00:00",
    )
    return interaction, presentation


def test_personally_assigned_interaction_is_visible_from_the_current_desktop() -> None:
    interaction, _ = _projection_fixture()
    interaction["metadata"]["reply_webspace_id"] = "release-desk"
    conversation_store.save_interaction(interaction)

    def visible(actor):
        return conversation_interactions.query_interactions(
            principal={"kind": "user", "id": actor}, webspace_id="builder-desk", projection_view="active",
        )["items"]

    assert [record["interaction_id"] for record in visible("owner")] == [interaction["interaction_id"]]
    assert visible("guest") == []


def test_projection_is_a_bounded_typed_view_of_interaction_and_plan() -> None:
    interaction, presentation = _projection_fixture()

    projection = project_pending_action(interaction, presentation)

    schema_path = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "adaos"
        / "abi"
        / "pending_action.projection.v1.schema.json"
    )
    Draft202012Validator(json.loads(schema_path.read_text(encoding="utf-8"))).validate(projection)
    assert projection["status"] == "awaiting_decision"
    assert projection["interaction_ref"] == {
        "id": "interaction.pa.fixture",
        "generation": 0,
        "presentation_generation": 0,
        "presentation_id": presentation["presentation_id"],
    }
    assert projection["choices"][0]["assurance"] == {
        "voice_permitted": True,
        "trusted_interface_required": False,
        "step_up_required": False,
    }
    assert projection["choices"][0]["available"] is True
    assert projection["choices"][1]["assurance"] == {
        "voice_permitted": False,
        "trusted_interface_required": True,
        "step_up_required": False,
    }
    assert projection["subject_digest"].startswith("sha256:")
    assert projection["plan_digest"].startswith("sha256:")


def test_task_review_reference_retains_exact_decision_address_without_execution_authority() -> None:
    from adaos.services.pending_action_projection import task_review_reference
    interaction, presentation = _projection_fixture()
    projection = project_pending_action(interaction, presentation)
    action = task_review_reference(projection)
    assert action == {"type": "review_pending_action", "address": {
        "projection_id": projection["projection_id"], "interaction_ref": projection["interaction_ref"],
        "subject_digest": projection["subject_digest"], "plan_digest": projection["plan_digest"]}}
    assert "action_token" not in json.dumps(action) and "command" not in json.dumps(action)
    stale = copy.deepcopy(projection)
    stale["lineage"]["current_interaction_generation"] += 1
    assert task_review_reference(stale) is None
    completed = copy.deepcopy(projection)
    completed["status"] = "succeeded"
    assert task_review_reference(completed) is None
    denied = copy.deepcopy(projection)
    for choice in denied["choices"]:
        choice.update(available=False, action_token=None)
    assert task_review_reference(denied) is None


def test_projection_rebuilds_decision_dispatch_and_outcome_without_live_tokens() -> None:
    interaction = conversation_interactions.create_interaction(
        interaction_id="interaction.pa.lifecycle",
        conversation_id="conversation.pa.lifecycle",
        owner="skill:builder",
        prompt="Run the reviewed operation?",
        input_spec={
            "kind": "choice",
            "required_fields": [],
            "choices": [{"value": "run", "label": "Run", "description": None}],
            "sensitive": False,
        },
        actions=[
            {
                "action_id": "run",
                "label": "Run",
                "command": "operation.run",
                "value": "run",
                "risk": "local_reversible",
                "confirmation_required": True,
                "principal_scope": ["user"],
            }
        ],
        now="2026-10-07T00:00:00+00:00",
    )
    presentation = conversation_interactions.negotiate_presentation(
        interaction,
        conversation_interactions.standard_capability_profile("web"),
        now="2026-10-07T00:00:01+00:00",
    )
    from adaos.services.pending_action_projection import task_review_reference
    principal = {"kind": "user", "id": "local", "actor_id": "user:local"}
    before = project_pending_action_from_store(interaction["interaction_id"], principal=principal)
    reference = task_review_reference(before)
    assert reference["address"]["interaction_ref"]["presentation_id"] == presentation["presentation_id"]
    answered = conversation_interactions.submit_action_token(
        presentation["actions"][0]["token"],
        actor_id="user:local",
        idempotency_key="pa-lifecycle:run",
        now="2026-10-07T00:00:02+00:00",
    )

    principal = {"kind": "user", "id": "local", "actor_id": "user:local"}
    pending = project_pending_action_from_store(
        interaction["interaction_id"],
        principal=principal,
    )
    assert pending["status"] == "dispatch_pending"
    assert task_review_reference(pending) is None  # A decision is not a second invitation or execution.
    assert pending["receipts"]["decision"]["response_id"] == answered["response"]["response_id"]
    assert pending["receipts"]["execution"]["dispatch_id"] == answered["dispatch"]["dispatch_id"]
    assert pending["choices"][0]["available"] is False
    assert pending["choices"][0]["action_token"] is None
    assert pending["interaction_ref"]["generation"] == 1
    assert pending["interaction_ref"]["presentation_generation"] == 0
    batch = conversation_store.read_interaction_projection_inputs([interaction["interaction_id"]])
    assert project_pending_action_from_store(interaction["interaction_id"], principal=principal,
        _inputs=batch[interaction["interaction_id"]]) == pending
    with pytest.raises(PendingActionProjectionError, match="not authorized"):
        project_pending_action_from_store(interaction["interaction_id"], principal={"actor_id": "transport:denied"},
            _inputs=batch[interaction["interaction_id"]])

    claimed = conversation_store.claim_interaction_dispatch(
        answered["response"]["response_id"],
        lease_owner="worker:test",
        now_epoch=100,
        now_iso="2026-10-07T00:00:03+00:00",
    )
    conversation_store.complete_interaction_dispatch(
        claimed["dispatch_id"],
        lease_owner="worker:test",
        status="succeeded",
        outcome={"result": "ok"},
        now_epoch=101,
        now_iso="2026-10-07T00:00:04+00:00",
    )
    completed = project_pending_action_from_store(
        interaction["interaction_id"],
        principal=principal,
    )
    assert completed["status"] == "succeeded"
    assert completed["receipts"]["outcome"]["result"] == "ok"
    fresh = conversation_store.read_interaction_projection_inputs([interaction["interaction_id"]])
    assert project_pending_action_from_store(interaction["interaction_id"], principal=principal,
        _inputs=fresh[interaction["interaction_id"]]) == completed
    assert fresh != batch, "A completed dispatch must never come from a stale page cache"


def test_bounded_projection_inputs_use_one_connection_and_constant_queries(monkeypatch) -> None:
    identities, expected = [], {}
    principal = {"actor_id": "user:local"}
    for index in range(20):
        interaction, presentation = _projection_fixture()
        identity = f"interaction.pa.batch.{index}"
        interaction["interaction_id"] = identity
        presentation["interaction_id"] = identity
        presentation["presentation_id"] = f"presentation.pa.batch.{index}"
        conversation_store.save_interaction(interaction)
        conversation_store.append_interaction_presentation(presentation)
        identities.append(identity)
        expected[identity] = project_pending_action_from_store(identity, principal=principal)
    sql = get_ctx().sql
    original_connect = sql.connect
    connections, statements = [], []

    @contextmanager
    def traced_connect(**kwargs):
        connections.append(True)
        assert kwargs == {"read_only": True}
        with original_connect(**kwargs) as con:
            con.set_trace_callback(statements.append)
            try:
                yield con
            finally:
                con.set_trace_callback(None)

    monkeypatch.setattr(sql, "connect", traced_connect)
    batch = conversation_store.read_interaction_projection_inputs([*identities, identities[0], "missing"])
    assert len(connections) == 1
    assert len([s for s in statements if s.lstrip().upper().startswith(("SELECT", "WITH"))]) <= 4
    assert not any(s.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for s in statements)
    assert set(batch) == set(identities)
    for identity in identities:
        assert project_pending_action_from_store(identity, principal=principal, _inputs=batch[identity]) == expected[identity]
    assert len(connections) == 1, "Projection of a supplied snapshot must not reopen the durable store"
    with pytest.raises(ValueError, match="exceeds 100"):
        conversation_store.read_interaction_projection_inputs([str(i) for i in range(101)])
    with pytest.raises(PendingActionProjectionError, match="identity mismatch"):
        project_pending_action_from_store("different", principal=principal, _inputs=batch[identities[0]])


def test_projection_rejects_stale_or_unsupported_presentation() -> None:
    interaction, presentation = _projection_fixture()
    stale = copy.deepcopy(presentation)
    stale["interaction_generation"] = 1
    with pytest.raises(PendingActionProjectionError, match="generation is stale"):
        project_pending_action(interaction, stale)

    unsupported = copy.deepcopy(presentation)
    unsupported["supported"] = False
    with pytest.raises(PendingActionProjectionError, match="unsupported presentation"):
        project_pending_action(interaction, unsupported)


def test_projection_keeps_receipts_distinct_and_outcome_controls_status() -> None:
    interaction, presentation = _projection_fixture()

    projection = project_pending_action(
        interaction,
        presentation,
        delivery_receipt={"status": "delivered"},
        decision_receipt={"status": "accepted", "response_id": "response.1"},
        execution_receipt={"status": "running", "attempt_id": "attempt.1"},
        outcome_receipt={"outcome": "outcome_unknown", "attempt_id": "attempt.1"},
    )

    assert projection["status"] == "outcome_unknown"
    assert projection["receipts"] == {
        "delivery": {"status": "delivered"},
        "decision": {"status": "accepted", "response_id": "response.1"},
        "execution": {"status": "running", "attempt_id": "attempt.1"},
        "outcome": {"outcome": "outcome_unknown", "attempt_id": "attempt.1"},
    }


def test_projection_cache_rechecks_access_and_exact_inputs(monkeypatch):
    from adaos.services import pending_action_projection as module

    interaction, presentation = _projection_fixture()
    inputs = {"interaction": interaction, "presentation": presentation, "response": None, "dispatch": None}
    monkeypatch.setattr(conversation_interactions, "principal_can_read_interaction",
                        lambda item, principal: principal.get("actor_id") == "allowed")
    original = module.project_pending_action
    calls = []
    def measured(*args, **kwargs):
        calls.append(True)
        return original(*args, **kwargs)
    monkeypatch.setattr(module, "project_pending_action", measured)
    module._PROJECTION_CACHE.clear()
    first = module.project_pending_action_from_store(interaction["interaction_id"], principal={"actor_id": "allowed"}, _inputs=inputs)
    first["prompt"] = "client mutation"
    second = module.project_pending_action_from_store(interaction["interaction_id"], principal={"actor_id": "allowed"}, _inputs=inputs)
    assert second["prompt"] != "client mutation"
    assert len(calls) == 1
    with pytest.raises(PendingActionProjectionError, match="not authorized"):
        module.project_pending_action_from_store(interaction["interaction_id"], principal={"actor_id": "denied"}, _inputs=inputs)
    changed = copy.deepcopy(inputs)
    changed["interaction"]["prompt"] = "Changed canonical prompt"
    result = module.project_pending_action_from_store(interaction["interaction_id"], principal={"actor_id": "allowed"}, _inputs=changed)
    assert result["prompt"] == second["prompt"]  # Presentation owns the visible prompt.
    assert len(calls) == 2


def test_active_page_retains_dispatch_obligations_but_excludes_archive(monkeypatch):
    from adaos.services.pending_action_projection import project_pending_action_page_from_store

    queries = []
    monkeypatch.setattr(conversation_interactions, "query_interactions", lambda **kw: queries.append(kw) or {"items": []})
    project_pending_action_page_from_store(principal={"actor_id": "allowed"}, view="active")
    assert {"answered", "accepted", "awaiting_input"} <= set(queries[-1]["statuses"])
    assert queries[-1]["projection_view"] == "active"
    project_pending_action_page_from_store(principal={"actor_id": "allowed"}, view="history")
    assert queries[-1]["projection_view"] == "history"


def test_projection_pages_partition_by_dispatch_outcome_not_only_interaction_status(monkeypatch):
    records = [
        {"interaction_id": "done", "status": "accepted", "metadata": {"accepted_response_id": "response.done"}},
        {"interaction_id": "running", "status": "accepted", "metadata": {"accepted_response_id": "response.running"}},
        {"interaction_id": "unknown", "status": "accepted", "metadata": {"accepted_response_id": "response.unknown"}},
        {"interaction_id": "more-input", "status": "accepted", "metadata": {"accepted_response_id": "response.input"}},
    ]
    monkeypatch.setattr(conversation_store, "list_interactions", lambda **kw: records)
    monkeypatch.setattr(conversation_interactions, "_principal_can_read_interaction", lambda *args: True)
    states = {"response.done": "succeeded", "response.running": "dispatching",
              "response.unknown": "outcome_unknown", "response.input": "input_required"}
    monkeypatch.setattr(conversation_store, "read_interaction_dispatch_statuses", lambda ids: states)
    active = conversation_interactions.query_interactions(principal={"actor_id": "allowed"}, projection_view="active")
    history = conversation_interactions.query_interactions(principal={"actor_id": "allowed"}, projection_view="history")
    assert {item["interaction_id"] for item in active["items"]} == {"running"}
    assert {item["interaction_id"] for item in history["items"]} == {"done", "unknown", "more-input"}


def test_webspace_partition_precedes_bounded_page_and_binds_cursor():
    conversation_store.upsert_conversation(conversation_id='conversation.pa.scoped',webspace_id='desktop',owner='skill:builder')
    base,_=_projection_fixture()
    metas=[{}, {'source_webspace_id':'desktop-dev'}, {'webspace_id':'dev1'},
           {'source_webspace_id':'desktop-dev','reply_webspace_id':'default'}]
    for index,metadata in enumerate(metas):
        item=copy.deepcopy(base);item.update(interaction_id=f'interaction.pa.scope.{index}',
            conversation_id='conversation.pa.scoped',metadata=metadata)
        conversation_store.save_interaction(item)
    def ids(ws):return {r['interaction_id'] for r in conversation_store.list_interactions(webspace_id=ws,projection_view='active')}
    assert ids('desktop')=={'interaction.pa.scope.0'}
    assert ids('desktop-dev')=={'interaction.pa.scope.1'}
    assert ids('dev1')=={'interaction.pa.scope.2'}
    assert ids('default')=={'interaction.pa.scope.3'}
    principal={'actor_id':'user:owner'}
    page=conversation_interactions.query_interactions(principal=principal,webspace_id='desktop-dev',limit=1)
    assert [r['interaction_id'] for r in page['items']]==['interaction.pa.scope.1']


def test_optional_builder_menu_is_not_a_pending_obligation_but_reviews_remain():
    base,_=_projection_fixture()
    for identity,extra in [('menu',{}),('review',{'pending_action_kind':'builder.prototype.review'}),
            ('continuation',{'continuation':{'surface_command':'builder.prototype.approve'}})]:
        item=copy.deepcopy(base);item.update(interaction_id='interaction.pa.'+identity,owner='skill:builder_skill',
            metadata={'domain':'builder','surface_commands':{'help':'builder.help'},**extra})
        conversation_store.save_interaction(item)
    for kind in ('project_selection','builder_context_selection'):
        item=copy.deepcopy(base);item.update(interaction_id='interaction.pa.'+kind,
            owner='skill:builder_skill',metadata={'domain':'builder','interaction_kind':kind})
        conversation_store.save_interaction(item)
    records=conversation_store.list_interactions(conversation_id=base['conversation_id'],projection_view='active')
    assert {r['interaction_id'] for r in records}=={'interaction.pa.review','interaction.pa.continuation'}
    # No audit or conversation action was removed.
    assert conversation_store.get_interaction('interaction.pa.menu')['status']==base['status']


def test_old_builder_context_shortcuts_do_not_enter_the_pending_action_projection():
    base, _ = _projection_fixture()
    optional = {**base, "interaction_id": "old-builder-menu", "owner": "skill:builder_skill",
        "prompt": "Конструктор: сейчас выбран Builder — рабочее место разработки (builder).",
        "task_ref": None, "workflow_ref": None, "expires_at": None, "metadata": {"domain": "builder"},
        "actions": [{**base["actions"][0], "command": "builder.process.inspect"},
                    {**base["actions"][0], "action_id": "extend", "command": "builder.change.extend"}]}
    review = {**optional, "interaction_id": "unconfirmed-builder-decision",
              "actions": [optional["actions"][0], {**optional["actions"][1], "confirmation_required": True}]}
    for interaction in (optional, review):
        conversation_store.save_interaction(interaction)
    records = conversation_store.list_interactions(conversation_id=base["conversation_id"], projection_view="active")
    assert [row["interaction_id"] for row in records] == [review["interaction_id"]]
    assert conversation_store.get_interaction(optional["interaction_id"])["status"] == optional["status"]


def test_app_authored_menu_stays_in_its_conversation() -> None:
    conversation_id = "conversation.pa.menu"
    result = chat.request(
        "Open the current report",
        conversation_id=conversation_id,
        owner="skill:reports",
        actions=[{"action_id": "open", "label": "Open report", "command": "report.open", "value": "report"}],
        bus=LocalEventBus(),
    )
    interaction = result["interaction"]
    interaction_id = interaction["interaction_id"]
    assert interaction["metadata"]["interaction_role"] == "action_menu"
    assert (datetime.fromisoformat(interaction["expires_at"]) -
            datetime.fromisoformat(interaction["created_at"])).total_seconds() == 3600
    assert result["presentation"]["actions"][0]["token"]
    principal = {"kind": "user", "id": "owner"}
    assert [
        item["interaction_id"]
        for item in conversation_interactions.query_interactions(
            principal=principal, conversation_id=conversation_id,
        )["items"]
    ] == [interaction_id]
    for view in ("all", "active", "history"):
        page = project_pending_action_page_from_store(
            principal=principal, conversation_id=conversation_id, view=view,
        )
        assert page["items"] == page["skipped"] == []
    with pytest.raises(PendingActionProjectionError, match="action menus belong to their conversation"):
        project_pending_action_from_store(interaction_id, principal=principal)
    conversation_interactions.expire_due_interactions(now=interaction["expires_at"])
    assert conversation_store.get_interaction(interaction_id)["status"] == "expired"


def test_legacy_lab_drafts_stay_in_chat_and_explicit_gates_keep_their_process():
    base, _ = _projection_fixture()
    common = {
        "owner": "skill:conversational_workflow_lab_skill",
        "task_ref": None,
        "status": "awaiting_input",
    }
    metadata = {"workflow_type": "conversational_lab.request", "state": "collecting"}
    draft = {**base, **common, "interaction_id": "lab-draft", "metadata": metadata}
    gate = {
        **base, **common, "interaction_id": "lab-gate", "expires_at": "2026-10-08T00:00:00+00:00",
        "metadata": {**metadata, "interaction_role": "required_decision",
                     "process_title": "Release request", "process_stage": "Review"},
    }
    for interaction in (draft, gate):
        conversation_store.save_interaction(interaction)
    page = conversation_store.list_interactions(conversation_id=base["conversation_id"], projection_view="active")
    assert [item["interaction_id"] for item in page] == ["lab-gate"]
    assert conversation_store.get_interaction("lab-draft")["status"] == "awaiting_input"
    profile = conversation_interactions.standard_capability_profile("web", persist=False)
    for interaction in (draft, gate):
        presentation = conversation_interactions.negotiate_presentation(
            interaction, profile, persist=False, now="2026-10-07T01:00:00+00:00",
        )
        if interaction is draft:
            with pytest.raises(PendingActionProjectionError, match="action menus belong to their conversation"):
                project_pending_action(interaction, presentation)
        else:
            action = project_pending_action(interaction, presentation)
            assert action["process"] == {"id": "repair.eval.1", "title": "Release request", "stage": "Review"}
            assert action["owner"] == common["owner"]

def _exact_review(*, actor="user:owner", identity="interaction.exact-review", expires_at=None):
    from adaos.services.pending_action_projection import task_review_reference
    interaction = conversation_interactions.create_interaction(
        interaction_id=identity, conversation_id="conversation.exact-review", owner="skill:reviewer",
        prompt="Review the retained candidate (fixture)?",
        input_spec={"kind":"choice","choices":[{"value":"accept","label":"Accept"}]},
        actions=[{"action_id":"accept","label":"Accept","command":"fixture.review.accept",
                  "value":"accept","risk":"read","confirmation_required":False,"principal_scope":[actor],
                  "target_ref":{"kind":"artifact","id":"fixed-result"}}],
        metadata={"reply_webspace_id":"desktop","participants":["user:reader"]}, expires_at=expires_at)
    presentation = conversation_interactions.negotiate_presentation(interaction, conversation_interactions.standard_capability_profile("web"))
    address = task_review_reference(project_pending_action_from_store(identity, principal={"actor_id":actor}))["address"]
    return conversation_store.get_interaction(identity), presentation, address


def test_exact_decision_observes_only_current_presented_owner_and_retains_settled_dispatch():
    from adaos.services.pending_action_projection import observe_exact_pending_decision
    interaction, presentation, address = _exact_review()
    identity = interaction["interaction_id"]
    principal = {"kind":"user","id":"owner","actor_id":"user:owner"}
    def read(target=address, who=principal, webspace="desktop", include_question=False):
        return observe_exact_pending_decision(target, principal=who, webspace_id=webspace, include_question=include_question)
    initial = read()
    assert initial == {"task":{"id":identity,"revision":0,"status":"input_required","can_cancel":False},
                       "next_action":{"type":"review_pending_action","address":address}}
    assert "token" not in json.dumps(initial) and "command" not in json.dumps(initial)
    with_question = read(include_question=True)
    assert with_question == {**initial, "task": {**initial["task"], "message": presentation["prompt"]}}
    reader = read(who={"kind":"user","id":"reader"}, include_question=True)
    assert reader["next_action"] is None and "message" not in reader["task"]
    with pytest.raises(PendingActionProjectionError):
        read(who={"kind":"user","id":"stranger"})
    with pytest.raises(PendingActionProjectionError):
        read(webspace="foreign-desktop")
    with pytest.raises(PendingActionProjectionError):
        read(who={"kind":"transport","id":"owner","actor_id":"user:owner"})
    for field in ("plan_digest","subject_digest"):
        altered = {**address,field:"sha256:"+"0"*64}
        assert read(altered, include_question=True) == {"task":{"id":identity,"status":"unknown","can_cancel":False},"next_action":None}
    altered = copy.deepcopy(address)
    altered["interaction_ref"]["presentation_id"] += "-different"
    assert read(altered)["task"]["status"] == "unknown"
    assert "revision" not in read(altered)["task"]
    with pytest.raises(PendingActionProjectionError):
        read({**address,"action_token":"not-an-address"})
    with pytest.raises(PendingActionProjectionError):
        read({**address,"projection_id":"some-other-projection"})
    assert conversation_store.get_interaction(identity) == interaction

    response = conversation_interactions.submit_action_token(presentation["actions"][0]["token"],
        actor_id="user:owner",idempotency_key="fixture:exact-review")
    waiting = read()
    assert waiting["task"]["status"] == "queued" and waiting["next_action"] is None
    claimed = conversation_store.claim_interaction_dispatch(response["response"]["response_id"],lease_owner="worker:review")
    assert read()["task"]["status"] == "running"
    conversation_store.complete_interaction_dispatch(claimed["dispatch_id"],lease_owner="worker:review",status="succeeded",
        outcome={"receipt":"fixture:actual-owner-completion"})
    terminal = read()
    assert terminal["task"]["status"] == "completed" and terminal["next_action"] is None
    assert terminal["task"]["revision"] >= 1
    assert read(include_question=True) == terminal


def test_exact_decision_stale_cancelled_expired_unknown_are_not_reopened(monkeypatch):
    from adaos.services.pending_action_projection import observe_exact_pending_decision
    principal = {"kind":"user","id":"owner"}
    interaction, presentation, address = _exact_review(identity="interaction.exact-review.cancel")
    identity = interaction["interaction_id"]
    conversation_interactions.transition_interaction(identity, "cancel", expected_generation=interaction["generation"], reason="fixture superseded")
    result = observe_exact_pending_decision(address,principal=principal,webspace_id="desktop")
    assert result["next_action"] is None and result["task"]["status"] == "unknown"
    interaction, _, address = _exact_review(identity="interaction.exact-review.expired",expires_at="2099-01-01T00:00:00Z")
    with monkeypatch.context() as clock:
        clock.setattr(conversation_interactions,"_now",lambda:"2099-01-02T00:00:00+00:00")
        result = observe_exact_pending_decision(address,principal=principal,webspace_id="desktop")
        assert result["next_action"] is None and result["task"]["status"] == "unknown"
    interaction, presentation, address = _exact_review(identity="interaction.exact-review.unresolved")
    response = conversation_interactions.submit_action_token(presentation["actions"][0]["token"],
        actor_id="user:owner",idempotency_key="fixture:exact-review:unknown")
    claimed = conversation_store.claim_interaction_dispatch(response["response"]["response_id"],lease_owner="worker:review")
    conversation_store.complete_interaction_dispatch(claimed["dispatch_id"],lease_owner="worker:review",status="outcome_unknown",
        outcome={"receipt":"fixture:unresolved-owner-outcome"})
    result = observe_exact_pending_decision(address,principal=principal,webspace_id="desktop")
    assert result["task"]["status"] == "unknown" and result["next_action"] is None
