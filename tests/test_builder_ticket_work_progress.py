from __future__ import annotations

from copy import deepcopy
import json
import os

import pytest
from jsonschema import Draft202012Validator

from adaos.services.artifact_pipeline.storage import atomic_write_json, atomic_json_file_identity
from adaos.services.builder import automation
from adaos.services.builder.ticket_progress import observe_ticket_work_progress, work_progress_schema
from adaos.services.development_tickets import DevelopmentTicketService


def _session(status="queued", *, ticket_id="dticket.exact", task_id="task.exact"):
    return {
        "object_type": "scenario", "object_id": "example",
        "session_id": "automation.scenario.example", "current_task_id": task_id,
        "status": status, "links": {"development_ticket_id": ticket_id},
        "updated_at": "2026-12-11T01:00:00+03:00",
        **({"last_failure": {"stage": "browser_feedback", "message": "Reconnect account",
                             "failure_class": "environment_interruption", "retryable": True,
                             "details": {"reason": "account_not_connected", "preserved_task_id": task_id,
                                         "recovery_command": "recover_validated_result", "model_rerun_required": False,
                                         "requires_user_action": True, "private": "not part of read profile"}}}
           if status == "failed" else {}),
    }


def _owner(tmp_path):
    return automation.BuilderAutomationService(tmp_path, tmp_path, tmp_path / "skills", tmp_path / "scenarios")


def test_owner_summary_is_current_and_interrupted_summary_commit_reads_native_once(tmp_path, monkeypatch):
    service = _owner(tmp_path)
    service._save_session(_session(), emit_projection=False)
    primary = service._session_path("scenario", "example")
    summary = service._compact_status_path("scenario", "example")
    old = summary.read_bytes()
    raw_summary = json.loads(old)
    assert raw_summary["source_witness"]["file_identity"] == list(atomic_json_file_identity(primary))
    real_read = automation.read_atomic_json
    reads = []
    def read(path):
        reads.append(path)
        return real_read(path)
    monkeypatch.setattr(automation, "read_atomic_json", read)
    monkeypatch.setattr(automation.BuilderAutomationService, "get_session",
                        lambda *args: pytest.fail("passive exact observation hydrated DEV"))
    def observe():
        return automation.observe_saved_automation_status(tmp_path, "scenario", "example")
    current = observe()
    assert current.state == "current" and current.payload["automation"]["status"] == "queued"
    assert reads == [summary]
    assert "source_witness" not in current.payload
    # Primary was committed, worker did not reach the derived summary write.
    atomic_write_json(primary, _session("failed"))
    reads.clear()
    current = observe()
    assert current.state == "current" and current.payload["automation"]["status"] == "failed"
    assert current.payload["automation"]["recovery"]["preserved_task_id"] == "task.exact"
    assert reads == [summary, primary] and summary.read_bytes() == old
    assert service.projection(object_type="scenario", object_id="example")["automation"]["status"] == "failed"
    primary.unlink()
    missing = observe()
    assert missing.state == "unavailable" and missing.payload is None
    assert summary.read_bytes() == old


def test_atomic_source_replacement_at_equal_mtime_and_size_is_not_current_summary(tmp_path):
    service = _owner(tmp_path)
    service._save_session(_session("failed"), emit_projection=False)
    primary = service._session_path("scenario", "example")
    before = primary.stat()
    raw = json.loads(primary.read_text("utf8"))
    # The exact next task has the same length and occurs in the same second.
    raw["current_task_id"] = "task.after"
    raw["last_failure"]["details"]["preserved_task_id"] = "task.after"
    atomic_write_json(primary, raw)
    os.utime(primary, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert primary.stat().st_size == before.st_size and primary.stat().st_mtime_ns == before.st_mtime_ns
    current = automation.observe_saved_automation_status(tmp_path, "scenario", "example")
    assert current.state == "current" and current.payload["automation"]["task_id"] == "task.after"


def test_bounded_changing_primary_never_projects_old_busy_state(tmp_path, monkeypatch):
    service = _owner(tmp_path)
    service._save_session(_session(), emit_projection=False)
    primary = service._session_path("scenario", "example")
    summary = service._compact_status_path("scenario", "example")
    real_read = automation.read_atomic_json
    writes = []
    def racing_read(path):
        if path == summary:
            writes.append(1)
            atomic_write_json(primary, _session("tests_running", task_id=f"task.new{len(writes)}"))
        return real_read(path)
    monkeypatch.setattr(automation, "read_atomic_json", racing_read)
    observed = automation.observe_saved_automation_status(tmp_path, "scenario", "example")
    assert observed.state == "changing" and observed.payload is None and len(writes) == 2


def _linked_ticket(tmp_path):
    service = DevelopmentTicketService(state_dir=tmp_path)
    signal = service.capture_signal(kind="development_request", summary="Observe exact work",
                                    target_scope={"type": "scenario", "id": "example"}, source="qualification")["signal"]
    ticket = service.ensure_ticket_for_signal(signal, kind="development_request", status="accepted")["ticket"]
    session = _session(ticket_id=ticket["ticket_id"])
    owner = _owner(tmp_path)
    owner._save_session(session, emit_projection=False)
    service._link_builder_automation(ticket["ticket_id"], repair_id="repair.exact",
        automation={"automation": owner.project_session(session), "session": session}, actor="builder:test")
    return service, ticket["ticket_id"], owner


def test_http_sdk_mcp_share_exact_current_attempt_and_no_stale_recovery(tmp_path, monkeypatch):
    from adaos.apps.api import development_tickets as api
    from adaos.sdk import development_tickets as sdk
    from adaos.services.root_mcp import service as root
    service, ticket_id, owner = _linked_ticket(tmp_path)
    atomic_write_json(owner._session_path("scenario", "example"), _session("failed", ticket_id=ticket_id))
    saved_ticket = service.get_ticket(ticket_id)
    monkeypatch.setattr(sdk, "_service", lambda: service)
    monkeypatch.setattr(api, "_get_automation_service", lambda: pytest.fail("progress resolved mutable DEV"))
    monkeypatch.setattr(automation.BuilderAutomationService, "get_session",
                        lambda *args: pytest.fail("progress hydrated artifacts"))
    http = api.get_ticket(ticket_id, service=service, projection="work_progress")
    assert http == sdk.get_ticket_work_progress(ticket_id)
    assert http["observation_state"] == "current" and http["automation"]["status"] == "failed"
    assert http["automation"]["recovery"] == {"reason": "account_not_connected", "preserved_task_id": "task.exact",
        "recovery_command": "recover_validated_result", "model_rerun_required": False, "requires_user_action": True}
    Draft202012Validator(work_progress_schema()).validate(http)
    def mcp():
        return root.invoke_tool("dev_ticket.show", arguments={"ticket_id": ticket_id, "projection": "work_progress"},
            actor="qualification:test", auth_method="mcp_session", auth_context={"capabilities": ["development.read.tickets"]})
    response = mcp()
    assert response.ok and response.result == http
    # Next attempt is for the same Project, but not this linked task.
    atomic_write_json(owner._session_path("scenario", "example"), _session("failed", ticket_id=ticket_id, task_id="task.after"))
    retained = sdk.get_ticket_work_progress(ticket_id)
    assert retained["observation_state"] == "superseded"
    assert retained["automation"]["task_id"] == "task.exact"
    assert retained["automation"]["status"] == "queued" and "busy" not in retained["automation"]
    assert "model_rerun_required" not in retained["automation"].get("recovery", {})
    assert mcp().result == retained
    Draft202012Validator(work_progress_schema()).validate(retained)
    assert service.get_ticket(ticket_id) == saved_ticket


def test_joined_ticket_revision_recheck_never_delivers_superseded_ref(tmp_path, monkeypatch):
    from adaos.services.builder import ticket_progress
    service, ticket_id, owner = _linked_ticket(tmp_path)
    original = service.get_ticket(ticket_id)
    successor = deepcopy(original)
    successor["revision"] += 1
    successor["builder_refs"][-1]["automation_task_id"] = "task.after"
    successor["builder_refs"][-1]["automation"] = {"session_id": "automation.scenario.example",
                                                   "task_id": "task.after", "status": "queued"}
    observations = iter([original, successor])
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket", lambda *_: next(observations))
    monkeypatch.setattr(DevelopmentTicketService, "get_ticket_revision", lambda *_: successor["revision"])
    result = observe_ticket_work_progress(service, ticket_id)
    assert result["revision"] == successor["revision"]
    assert result["observation_state"] == "superseded" and result["attempt"]["task_id"] == "task.after"
    Draft202012Validator(ticket_progress.work_progress_schema()).validate(result)


def test_ticket_cache_observes_same_timestamp_size_atomic_replacement(tmp_path):
    service, ticket_id, _ = _linked_ticket(tmp_path)
    cached = service.get_ticket(ticket_id)
    path = service.state_path
    before = path.stat()
    state = json.loads(path.read_text("utf8"))
    # Simulate another actual owner process atomically committing the next revision.
    state["tickets"][ticket_id]["revision"] += 1
    atomic_write_json(path, state)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert path.stat().st_size == before.st_size
    assert service.get_ticket(ticket_id)["revision"] == cached["revision"] + 1
