from __future__ import annotations

from collections.abc import Mapping
from typing import Any

import pytest

from adaos.sdk.builder import prototype
from adaos.services.builder.prototype_requests import candidate_status, submit_request


class FakePrototypeExecution:
    adapter_id = "fake.prototype.v1"

    def __init__(self) -> None:
        self.turns: list[tuple[dict[str, Any], float]] = []
        self.sessions: list[tuple[str, str, float]] = []

    def submit_turn(
        self, payload: Mapping[str, Any], *, timeout_seconds: float
    ) -> Mapping[str, Any]:
        self.turns.append((dict(payload), timeout_seconds))
        return {"ok": True, "status": "accepted", "session_id": "session-1"}

    def get_session(
        self,
        session_id: str,
        *,
        webspace_id: str,
        timeout_seconds: float,
    ) -> Mapping[str, Any]:
        self.sessions.append((session_id, webspace_id, timeout_seconds))
        return {"ok": True, "session": {"id": session_id}}


def test_personal_resource_selects_the_dedicated_port_not_legacy_chat(monkeypatch):
    personal, legacy = FakePrototypeExecution(), FakePrototypeExecution()
    monkeypatch.setattr(prototype, '_PERSONAL_PORT', personal)
    monkeypatch.setattr(prototype, '_COMPATIBILITY_PORT', legacy)
    monkeypatch.setattr(prototype, '_WORKSPACE_PORT', legacy)
    prototype.submit_request('Rename this existing heading', webspace_id='host', metadata={
        'builder_ai_resource_ref': 'ai-resource:personal-chatgpt',
        'builder_semantic_edit_mode': 'bounded_ops',
        'builder_selected_target': {'object_type': 'scenario', 'object_id': 'owned'},
    })
    assert len(personal.turns) == 1 and not legacy.turns


@pytest.mark.parametrize("adapter", ["personal_chatgpt_prototype.v1", "workspace_skill.v1"])
def test_candidate_status_uses_the_receipts_exact_installed_adapter(monkeypatch, adapter):
    from types import SimpleNamespace
    port = FakePrototypeExecution()
    port.adapter_id = adapter
    monkeypatch.setattr("adaos.services.agent_context.get_ctx", lambda: SimpleNamespace())
    monkeypatch.setattr(prototype, "_PERSONAL_PORT" if adapter.startswith("personal") else "_WORKSPACE_PORT", port)
    monkeypatch.setattr(prototype, "_compatibility_execution_port",
                        lambda: pytest.fail("Installed session must not fall back to mutable DEV"))
    result = prototype.candidate_status("session-1", webspace_id="host", execution_adapter=adapter)
    assert result["sdk"]["execution_adapter"] == adapter
    assert port.sessions == [("session-1", "host", 30.0)]
    with pytest.raises(ValueError, match="Unknown Prototype execution adapter"):
        prototype.candidate_status("session-1", webspace_id="host", execution_adapter="unknown")


def test_selected_native_undo_receives_the_same_fenced_conversation_as_model_edits():
    from adaos.services.builder.prototype_requests import submit_request
    port = FakePrototypeExecution()
    submit_request(port, 'Undo the last semantic change', webspace_id='host', locale='en',
        metadata={'builder_selected_target': {'object_type': 'scenario', 'object_id': 'owned'}})
    meta = port.turns[-1][0]['_meta']
    assert meta['thread_id'] == 'prompt-project:scenario:owned'
    assert meta['builder_topic']['scenario_id'] == 'owned'
    import pytest
    with pytest.raises(ValueError, match='conversation target disagree'):
        submit_request(port, 'Undo the last semantic change', webspace_id='host', locale='en',
            metadata={'builder_selected_target': {'object_type': 'scenario', 'object_id': 'owned'},
                      'thread_id': 'prompt-project:scenario:someone-else'})


def test_submit_request_admits_intent_and_brief_before_execution() -> None:
    port = FakePrototypeExecution()

    result = submit_request(
        port,
        "List requests and let a coordinator assign them.",
        webspace_id="e2e-sdk",
        locale="en",
        metadata={"message_id": "message-1"},
        source_kind="e2e",
        timeout_seconds=12,
    )

    payload, timeout = port.turns[0]
    assert timeout == 12
    assert payload["_meta"]["prototype_intent_id"].startswith("intent:")
    assert payload["_meta"]["prototype_brief_digest"].startswith("sha256:")
    assert payload["_meta"]["prototype_intent"]["statement"].startswith("List")
    assert payload["_meta"]["prototype_brief"] == result["sdk"]["brief"]
    assert payload["_meta"]["prototype_request_source"] == "e2e"
    assert payload["_meta"]["message_id"] == "message-1"
    assert result["sdk"]["intent"]["source"]["kind"] == "e2e"
    assert result["sdk"]["execution_adapter"] == "fake.prototype.v1"
    assert [item["kind"] for item in result["sdk"]["brief"]["operations"]] == [
        "list",
        "assign",
    ]


def test_submit_request_carries_an_accepted_interface_context() -> None:
    port = FakePrototypeExecution()
    interface_context = {
        "schema": "adaos.builder.interface_context.v1",
        "authority": "accepted_design_contract",
        "surface": "workspace",
        "viewports": [{
            "id": "wide", "viewport_width_px": 1280,
            "shell_reserved_px": 80, "page_gutter_px": 16,
            "usable_width_px": 1168, "region_gap_px": 16,
        }],
        "layout": {
            "pattern": "workbench", "density": "compact",
            "content_width": "fluid", "scroll": "regions",
            "regions": [{
                "id": "main", "role": "main", "priority": 100,
                "scroll": "region", "wide": "pane", "compact": "stack",
                "min_px": 480, "preferred_px": None, "max_px": None, "grow": 1,
            }],
        },
        "initial_selection": None,
        "capability_refs": ["layout.workbench"],
        "acceptance": [],
    }

    result = submit_request(
        port,
        "Show the editing workspace.",
        webspace_id="site-studio",
        locale="en",
        interface_context=interface_context,
    )

    payload, _timeout = port.turns[0]
    assert payload["_meta"]["prototype_brief"]["interface_context"] == interface_context
    assert result["sdk"]["brief"]["interface_context"] == interface_context


def test_confirmed_chat_prototype_keeps_the_author_turn_as_its_source():
    from adaos.services.builder.task_pipeline import admit_task_source

    port = FakePrototypeExecution()
    instruction = "Add the dispatcher field to the existing prototype."
    submit_request(port, instruction, webspace_id="desktop", locale="en", source_kind="chat", metadata={
        "message_id": "response.signed-decision", "source_message_id": "m.dialog.author",
        "builder_selected_target": {"object_type": "scenario", "object_id": "harbor"},
        "builder_change_ref": "change:harbor-edit"})
    meta = port.turns[0][0]["_meta"]
    intent = admit_task_source(instruction, metadata=meta)["intent"]
    assert intent["source"] == {"kind": "chat", "ref": "m.dialog.author"}
    assert intent["scope"] == {"project_ref": "scenario:harbor", "change_ref": "change:harbor-edit"}
    assert meta["message_id"] == "response.signed-decision"


def test_workspace_adapter_sends_the_confirmed_edit_to_the_prototype_owner(monkeypatch):
    from adaos.adapters.builder.legacy_dev_skill import WorkspaceSkillPrototypeExecution
    from adaos.services.builder.semantic_request_scope import confirmed_decision

    text = "Make the dispatcher status visible in the prototype."
    choice = {
        "operation": "builder.prototype.edit", "input_text": text, "project_ref": "scenario:harbor",
        "change_ref": "change:edit", "prototype_revision": "002", "webspace_id": "desktop",
        "source_message_id": "m.author", "response_id": "response.reviewed",
        "conversation_id": "conversation", "thread_id": "prompt-project:scenario:harbor",
    }
    metadata = {
        "builder_selected_target": {"object_type": "scenario", "object_id": "harbor"},
        "builder_change_ref": choice["change_ref"], "message_id": choice["response_id"],
        "source_message_id": choice["source_message_id"], "conversation_id": choice["conversation_id"],
        "thread_id": choice["thread_id"], "builder_llm_model": "gpt-4.1",
    }
    port = WorkspaceSkillPrototypeExecution()
    calls = []

    def invoke(tool, payload, *, timeout_seconds):
        calls.append((tool, payload))
        return {"ok": True, "scenario_id": "harbor", "status": "llm_pending",
                "llm_job": {"status": "queued", "job_id": "job-1"}}

    monkeypatch.setattr(port, "_invoke", invoke)
    context = {key: choice[key] for key in ("thread_id", "conversation_id")}
    with confirmed_decision(choice):
        result = submit_request(port, text, webspace_id="desktop", locale="en", source_kind="chat",
                                expected_ui_revision="002", conversation_context=context, metadata=metadata)
    tool, payload = calls.pop()
    assert tool == "update_current_scenario"
    assert payload["scenario_id"] == "harbor"
    assert payload["instruction"] == text and "text" not in payload
    assert payload["expected_ui_revision"] == "002"
    assert payload["conversation_context"] == context
    assert payload["_meta"]["source_message_id"] == "m.author"
    assert payload["_meta"]["message_id"] == "response.reviewed"
    assert result["sdk"]["decision_outcome"] == {"status": "dispatched", "attempt_id": "job-1"}

    submit_request(port, text, webspace_id="desktop", locale="en", source_kind="chat",
                   expected_ui_revision="002", conversation_context=context,
                   metadata={**metadata, "reviewed_native_edit": True})
    tool, payload = calls.pop()
    assert tool == ("prototype_execute", "chat")
    assert "reviewed_native_edit" not in payload["_meta"]


def test_confirmed_implementation_conflict_becomes_a_specific_chat_question():
    from adaos.services.builder.errors import SemanticBaselineDrift
    from adaos.services.builder.semantic_request_scope import confirmed_decision

    class ChangedImplementation(FakePrototypeExecution):
        def submit_turn(self, payload, *, timeout_seconds):
            super().submit_turn(payload, timeout_seconds=timeout_seconds)
            raise SemanticBaselineDrift("The destination binding changed", commands=[{"en": "Copy (F5)"}])

    text = "Continue the file browser changes."
    choice = {
        "operation": "builder.prototype.edit", "input_text": text, "project_ref": "scenario:harbor",
        "change_ref": "change:edit", "prototype_revision": "005", "webspace_id": "desktop",
        "source_message_id": "m.author", "response_id": "response.reviewed",
        "conversation_id": "conversation", "thread_id": "prompt-project:scenario:harbor",
    }
    with confirmed_decision(choice):
        result = submit_request(ChangedImplementation(), text, webspace_id=choice["webspace_id"], locale="en",
            expected_ui_revision=choice["prototype_revision"], source_kind="chat", metadata={
                "builder_selected_target": {"object_type": "scenario", "object_id": "harbor"},
                "message_id": choice["response_id"], "source_message_id": choice["source_message_id"],
                "builder_change_ref": choice["change_ref"], "conversation_id": choice["conversation_id"],
                "thread_id": choice["thread_id"],
            })
    outcome = result["sdk"]["decision_outcome"]
    assert outcome["status"] == "input_required"
    assert outcome["reason_code"] == "semantic_implementation_resolution_required"
    assert "Copy (F5)" in outcome["message"] and "destination" in outcome["message"]
    assert result["sdk"]["intent"]["statement"] == text


@pytest.mark.parametrize("current_available", [True, False])
def test_missing_brief_routes_the_confirmed_goal_to_current_webui(monkeypatch, current_available):
    from adaos.services.builder import semantic_continuation, webui_continuation
    from adaos.services.builder.errors import PrototypeBriefUnavailable
    from adaos.services.builder.semantic_request_scope import confirmed_decision

    def missing_brief(_submission):
        raise PrototypeBriefUnavailable(brief_ref="brief:retained", brief_digest="sha256:retained")

    def apply_to_current(submission, *, locale, original_brief_missing=False):
        assert submission["input_text"] == text and locale == "en"
        if not original_brief_missing or not current_available:
            return None
        return {"ok": True, "status": "applied", "scenario_id": "harbor",
                "ui_revision": {"revision": "009"}, "patch": {"status": "applied", "revision": "009"}}

    monkeypatch.setattr(semantic_continuation, "continue_reviewed_label", missing_brief)
    monkeypatch.setattr(webui_continuation, "continue_reviewed_webui", apply_to_current)
    text = 'Rename field "Size" to "File size" in English.'
    project = "scenario:harbor"
    thread = "prompt-project:" + project
    port = FakePrototypeExecution()
    with confirmed_decision({
        "operation": "builder.prototype.edit", "input_text": text, "project_ref": project,
        "change_ref": "change:edit", "prototype_revision": "008", "webspace_id": "desktop",
        "source_message_id": "m.author", "response_id": "response.reviewed",
        "conversation_id": "conversation", "thread_id": thread,
    }):
        result = submit_request(port, text, webspace_id="desktop", locale="en",
                                expected_ui_revision="008", source_kind="chat", metadata={
            "builder_selected_target": {"object_type": "scenario", "object_id": "harbor"},
            "message_id": "response.reviewed", "source_message_id": "m.author",
            "builder_change_ref": "change:edit", "conversation_id": "conversation", "thread_id": thread,
        })

    outcome = result["sdk"]["decision_outcome"]
    if current_available:
        assert outcome == {"status": "succeeded", "receipt_ref": "009"}
    else:
        assert outcome == {"status": "rejected", "reason_code": "prototype_current_source_unavailable"}
        assert "Dev tickets" in result["message"]
    assert result["sdk"]["intent"]["statement"] == text
    assert port.turns == []


@pytest.mark.parametrize(("confirmed", "head", "redesign"), [
    (False, {"head_revision": "001"}, False),
    (True, {"head_revision": "001"}, False),
    (True, {"head_revision": "001", "publication_ref": "prototype-publication:current"}, True),
    (True, {"head_revision": "002", "publication_ref": "prototype-publication:newer"}, False),
])
def test_design_basis_reaches_only_confirmed_prototype_turns(monkeypatch, confirmed, head, redesign):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from adaos.sdk.developer import prompt_context
    from adaos.services.builder import semantic_request_scope
    from adaos.services.builder.prototype_requests import _apply_design_basis
    from adaos.services.builder.workflow import BuilderWorkflowService

    port = FakePrototypeExecution()
    reference = {"ref": "application-design-basis"}
    monkeypatch.setattr(semantic_request_scope, "matches_reviewed_edit", lambda _: confirmed)
    monkeypatch.setattr(prompt_context, "get", lambda kind, identity: {"prototype_basis": {"reference": reference}})
    monkeypatch.setattr("adaos.sdk.core.authoring._authoring_context", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(
        lifecycle_state=lambda kind, identity: {"prototype": head},
    ))
    submit_request(port, "Redesign the existing workspace.", webspace_id="desktop", locale="en",
        source_kind="chat", expected_ui_revision="001", reviewed_context=_apply_design_basis, metadata={
            "builder_selected_target": {"object_type": "scenario", "object_id": "study"},
        })
    meta = port.turns[0][0]["_meta"]
    assert meta.get("builder_reference_receipts") == ([reference] if confirmed else None)
    assert "builder_llm_reasoning_effort" not in meta
    assert meta.get("builder_revision_design_mode") == ("redesign" if redesign else None)


def test_reviewed_working_presentation_becomes_the_first_semantic_design_basis(tmp_path, monkeypatch):
    import json
    from contextlib import nullcontext
    from hashlib import sha256
    from types import SimpleNamespace

    from adaos.sdk.developer import prompt_context
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.services.builder.prototype_requests import _apply_design_basis
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.resources.prototype import prototype_webui_digest

    webui = {"ui": {"application": {"desktop": {"pageSchema": {"widgets": [{"id": "existing"}]}}}}}
    source = tmp_path / "webui.json"
    source.write_text(json.dumps(webui), encoding="utf-8")
    ref = "sha256:" + sha256(source.read_bytes()).hexdigest()
    state = {"active_phase": "prototype", "prototype": {"head_revision": "001"}, "change": {
        "change_id": "CH-new", "runs": [{"activity": "prototype_revision_recorded", "output_refs": ["ui_revision:001"],
                                         "evidence_refs": [ref]}],
    }}
    history = {"ref": "retained-working-app"}
    def retain(scenario, **options):
        assert scenario == "study"
        assert options["expected_revision"] == "001"
        assert options["expected_webui_digest"] == prototype_webui_digest(webui)
        return history

    monkeypatch.setattr(prompt_context, "get", lambda *_: {})
    monkeypatch.setattr("adaos.sdk.core.authoring._authoring_context", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(
        lifecycle_state=lambda *_: state, project_root=lambda *_: tmp_path,
    ))
    monkeypatch.setattr(PrototypeHistoryService, "read", lambda *_: {"after_webui": webui})
    monkeypatch.setattr(prototype, "design_history_reference", retain)
    meta = {"builder_change_ref": "change:CH-new"}
    _apply_design_basis(meta, "study", "001")
    assert meta["builder_reference_receipts"] == [history]
    assert meta["builder_llm_output_mode"] == "semantic_v2"
    assert meta["builder_reviewed_working_source_ref"] == history["ref"]
    source.write_text('{"ui":{}}', encoding="utf-8")
    with pytest.raises(ValueError, match="reviewed working presentation changed"):
        _apply_design_basis({"builder_change_ref": "change:CH-new"}, "study", "001")


@pytest.mark.parametrize("effort,generation_profile,explicit,expected", [
    ("max", None, None, "max"),
    ("default", None, None, "default"),
    ("max", "s2-inline-fresh-first-pass-low-v1", None, None),
    ("max", None, "high", "high"),
])
def test_reviewed_prototype_inherits_selected_reasoning(monkeypatch, effort, generation_profile, explicit, expected):
    from contextlib import nullcontext
    from types import SimpleNamespace

    from adaos.sdk.developer import prompt_context
    from adaos.services.builder.prototype_requests import _apply_design_basis
    from adaos.services.builder.workflow import BuilderWorkflowService

    model = "gpt-6.2-sol"
    resource = "ai-resource:personal-chatgpt"
    monkeypatch.setattr(prompt_context, "get", lambda *_: {
        "builder_llm_model": model, "builder_llm_selected_reasoning_effort": effort,
        "llm_profile": {"resource_ref": resource, "binding_ref": "bound-account"},
        "prototype_generation_profile": generation_profile,
    })
    monkeypatch.setattr("adaos.sdk.core.authoring._authoring_context", lambda *args, **kwargs: nullcontext())
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(
        lifecycle_state=lambda *_: {"prototype": {"head_revision": "002"}},
    ))
    meta = {"builder_llm_model": model, "builder_ai_resource_ref": resource, "builder_ai_expected_binding": "bound-account"}
    if explicit:
        meta["builder_llm_reasoning_effort"] = explicit
    _apply_design_basis(meta, "study", "002")
    assert meta.get("builder_llm_reasoning_effort") == expected
    if expected == "default":
        assert prototype.model_reasoning(model, expected) is None


def test_candidate_status_keeps_backend_addressing_below_service() -> None:
    port = FakePrototypeExecution()

    result = candidate_status(
        port,
        "session-1",
        webspace_id="e2e-sdk",
        timeout_seconds=4,
    )

    assert port.sessions == [("session-1", "e2e-sdk", 4)]
    assert result["session"]["id"] == "session-1"
    assert result["sdk"]["schema"] == "adaos.builder.prototype_candidate_status.v1"


def test_public_prototype_sdk_uses_named_execution_port(monkeypatch) -> None:
    port = FakePrototypeExecution()
    monkeypatch.setattr(prototype, "_compatibility_execution_port", lambda: port)

    result = prototype.submit_request(
        "Show entries.",
        webspace_id="sdk-public",
        locale="en",
    )

    assert result["ok"] is True
    assert result["sdk"]["execution_adapter"] == "fake.prototype.v1"
    assert "decision_outcome" not in result["sdk"]


@pytest.mark.parametrize(("evidence", "outcome"), (
    ({"ui_revision": {"revision": "018", "path": "/private/source"},
      "patch": {"status": "applied", "revision": "018"}},
     {"status": "succeeded", "receipt_ref": "018"}),
    ({"status": "llm_pending", "llm_job": {"status": "queued", "job_id": "job.55"}},
     {"status": "dispatched", "attempt_id": "job.55"}),
    ({"status": "llm_pending", "llm_job": {"status": "queued"}},
     {"status": "input_required", "reason_code": "prototype_result_unconfirmed"}),
    ({"ui_revision": {"revision": "017"}, "patch": {"status": "applied", "revision": "017"}},
     {"status": "input_required", "reason_code": "prototype_result_unconfirmed"}),
    ({"ui_revision": {"revision": "018"}, "patch": {"status": "proposed", "revision": "018"}},
     {"status": "input_required", "reason_code": "prototype_result_unconfirmed"}),
    ({"ui_revision": {"revision": "018"}, "patch": {"status": "applied", "revision": "019"}},
     {"status": "input_required", "reason_code": "prototype_result_unconfirmed"}),
    ({"scenario_id": "other", "status": "llm_pending", "llm_job": {"status": "running", "job_id": "foreign"}},
     {"status": "input_required", "reason_code": "prototype_target_mismatch"}),
    ({"ok": False, "ui_revision": {"revision": "019"}},
     {"status": "input_required", "reason_code": "prototype_owner_unavailable"}),
    ({"ok": False, "error": "prototype_task_interpretation_rejected", "next_action": "answer_material_questions",
      "questions": ["Which panel owns the selection?", "What should the menu open?"]},
     {"status": "input_required", "reason_code": "prototype_clarification_required",
      "message": "1. Which panel owns the selection?\n2. What should the menu open?"}),
))
def test_chat_edit_receipt_requires_evidence_from_the_addressed_owner(monkeypatch, evidence, outcome):
    port = FakePrototypeExecution()
    monkeypatch.setattr(port, "submit_turn", lambda *args, **kwargs: {"ok": True, "scenario_id": "harbor", **evidence})
    result = submit_request(port, "Change the existing field", webspace_id="desktop", locale="en",
                            metadata={"builder_selected_target": {"object_type": "scenario", "object_id": "harbor"}},
                            source_kind="chat", expected_ui_revision="017")
    assert result["sdk"]["decision_outcome"] == outcome


def test_only_the_original_signed_chat_edit_enables_its_reviewed_plan():
    from adaos.services.builder.semantic_request_scope import confirmed_decision

    choice = {"operation": "builder.prototype.edit", "input_text": "Make the approved prototype",
              "project_ref": "scenario:harbor", "change_ref": "change:one", "prototype_revision": "017",
              "webspace_id": "desktop", "thread_id": "prompt-project:scenario:harbor", "conversation_id": "c1",
              "source_message_id": "m.author", "response_id": "response.signed"}
    meta = {"builder_selected_target": {"object_type": "scenario", "object_id": "harbor"},
            "builder_change_ref": choice["change_ref"], "source_message_id": choice["source_message_id"],
            "message_id": choice["response_id"], "conversation_id": "c1", "thread_id": choice["thread_id"],
            "reviewed_native_edit": True}
    port = FakePrototypeExecution()

    def submit(metadata, source_kind="chat"):
        return submit_request(port, choice["input_text"], source_kind=source_kind, locale="en", webspace_id="desktop",
                              metadata=metadata, expected_ui_revision="017")

    with confirmed_decision(choice):
        submit(meta)
        assert port.turns[-1][0]["_meta"]["reviewed_native_edit"] is True
        for key in ("builder_change_ref", "message_id", "source_message_id", "conversation_id"):
            with pytest.raises(ValueError, match="confirmed edit"):
                submit({**meta, key: "another"})
        assert len(port.turns) == 1
    for source_kind in ("chat", "api", "e2e", "unknown"):
        submit(meta, source_kind)
        assert "reviewed_native_edit" not in port.turns[-1][0]["_meta"]
