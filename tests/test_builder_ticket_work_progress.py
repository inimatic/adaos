from __future__ import annotations

from copy import deepcopy
import json
import os
import subprocess
import sys
import time

import psutil
import pytest
from jsonschema import Draft202012Validator

from adaos.services.artifact_pipeline.storage import atomic_write_json, atomic_json_file_identity
from adaos.services.builder import automation
from adaos.services.builder.ticket_progress import observe_ticket_work_progress, work_progress_schema
from adaos.services.development_tickets import DevelopmentTicketService


def test_ticket_discovery_loads_builder_services_on_demand():
    result = subprocess.run(
        [sys.executable, "-B", "-c", """
import sys
from adaos.services import builder
from adaos.services.root_mcp.service import list_tool_contracts

ticket = next(contract for contract in list_tool_contracts() if contract.id == 'dev_ticket.show')
assert 'work_progress' in ticket.input_schema['properties']['projection']['enum']
for name in ('automation', 'workflow', 'workbench'):
    assert f'adaos.services.builder.{name}' not in sys.modules, name
assert 'BuilderWorkbenchService' in dir(builder)
from adaos.services.builder import BuilderWorkbenchService
from adaos.services.builder.workbench import BuilderWorkbenchService as owner_service
from adaos.services.builder.workflow import BuilderWorkflowError
assert BuilderWorkbenchService is owner_service
assert BuilderWorkflowError is builder.BuilderWorkflowError
"""],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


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


def test_worker_observation_distinguishes_actual_task_and_detached_launcher(tmp_path, monkeypatch):
    """A real task-owned child; never start a model/repair or a user Project."""
    from adaos.apps.api import development_tickets as api
    from adaos.sdk import development_tickets as sdk
    from adaos.services.root_mcp import service as root
    from adaos.services.builder.worker_observation import observe_builder_workers
    from adaos.services.skill_factory_worker import LOCAL_SESSION_SCHEMA

    service, ticket_id, owner = _linked_ticket(tmp_path)
    launch_path = tmp_path / "builder/automation_workers/automation.scenario.example/launch.json"
    local_path = tmp_path / "skill_factory/local_runs/task.exact/runtime/state.json"
    marker = tmp_path / "actual-child.json"
    command = [sys.executable, "-c",
               "import json,os,psutil,sys;from pathlib import Path;"
               "Path(sys.argv[1]).write_text(json.dumps({'pid':os.getpid(),"
               "'create_time':psutil.Process().create_time()}));sys.stdin.read()",
               str(marker)]
    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0)
    try:
        deadline = time.monotonic() + 30
        task_owner = None
        while time.monotonic() < deadline and process.poll() is None:
            try:
                task_owner = json.loads(marker.read_text())
                break
            except (OSError, ValueError):
                time.sleep(.05)
        assert task_owner is not None
        # On Windows the venv launcher and actual Python child can be different.
        launch = {"schema": "adaos.builder.automation_worker_launch.v1",
                  "session_id": "automation.scenario.example", "status": "ready",
                  "pid": process.pid, "create_time": psutil.Process(process.pid).create_time(),
                  "private_path": "not part of the work profile"}
        task = {"schema": LOCAL_SESSION_SCHEMA, "status": "in_progress", "owner": task_owner}
        atomic_write_json(launch_path, launch)
        atomic_write_json(local_path, task)
        before = (launch_path.read_bytes(), local_path.read_bytes(), service.get_ticket(ticket_id))
        monkeypatch.setattr(sdk, "_service", lambda: service)
        monkeypatch.setattr(api, "_get_automation_service", lambda: pytest.fail("observation hydrated DEV"))
        monkeypatch.setattr(automation.BuilderAutomationService, "get_session",
                            lambda *args: pytest.fail("observation entered Builder command owner"))
        http = api.get_ticket(ticket_id, service=service, projection="work_progress")
        assert http == sdk.get_ticket_work_progress(ticket_id)
        assert http["observation_state"] == "current" and http["automation"]["busy"] is True
        assert http["workers"] == {"session_launch": {"state": "live", "launch_state": "ready"},
                                    "task_owner": {"state": "live", "task_state": "in_progress"}}
        mcp = root.invoke_tool("dev_ticket.show", arguments={"ticket_id": ticket_id, "projection": "work_progress"},
                               actor="qualification:test", auth_method="mcp_session",
                               auth_context={"capabilities": ["development.read.tickets"]})
        assert mcp.ok and mcp.result == http
        Draft202012Validator(work_progress_schema()).validate(http)
        assert (launch_path.read_bytes(), local_path.read_bytes(), service.get_ticket(ticket_id)) == before
        assert "private_path" not in repr(http["workers"]) and "pid" not in repr(http["workers"])

        # The nested task can finish before the orchestration owner.
        atomic_write_json(local_path, {**task, "status": "completed"})
        current = observe_ticket_work_progress(service, ticket_id)
        assert current["automation"]["status"] == "queued"
        assert current["workers"] == {"session_launch": {"state": "live", "launch_state": "ready"},
                                      "task_owner": {"state": "settled", "task_state": "completed"}}
        atomic_write_json(launch_path, {**launch, "create_time": launch["create_time"] - 60})
        assert observe_builder_workers(tmp_path, "automation.scenario.example", "task.exact")["session_launch"]["state"] == "replaced"
        atomic_write_json(launch_path, launch)
        atomic_write_json(local_path, task)
    finally:
        if process.stdin:
            process.stdin.close()
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.terminate()
            process.wait(timeout=10)
    current = observe_ticket_work_progress(service, ticket_id)
    assert current["observation_state"] == "current" and current["automation"]["busy"] is True
    assert current["workers"] == {"session_launch": {"state": "exited", "launch_state": "ready"},
                                  "task_owner": {"state": "exited", "task_state": "in_progress"}}
    # Absence is not a terminal outcome, an automatic retry or a new repair.
    assert "recovery" not in current["automation"]
    launch_path.unlink()
    local_path.write_bytes(b"x" * (64 * 1024 + 1))
    observed = observe_ticket_work_progress(service, ticket_id)
    assert observed["workers"] == {"session_launch": {"state": "not_observed"}, "task_owner": {"state": "unavailable"}}
    assert service.get_ticket(ticket_id) == before[2]


def test_worker_read_does_not_reassert_superseded_primary(tmp_path, monkeypatch):
    from adaos.services.builder import worker_observation

    service, ticket_id, owner = _linked_ticket(tmp_path)
    read = worker_observation.observe_builder_workers
    def replacing(*args):
        result = read(*args)
        atomic_write_json(owner._session_path("scenario", "example"),
                          _session("tests_running", ticket_id=ticket_id, task_id="task.after"))
        return result
    monkeypatch.setattr(worker_observation, "observe_builder_workers", replacing)
    result = observe_ticket_work_progress(service, ticket_id)
    assert result["observation_state"] == "changing"
    assert result["reason"] == "automation_session_changed"
    assert "workers" not in result and "busy" not in result["automation"]
    Draft202012Validator(work_progress_schema()).validate(result)
    assert observe_ticket_work_progress(service, ticket_id)["observation_state"] == "superseded"


@pytest.mark.parametrize("replaced", [False, True])
def test_worker_ready_handshake_refines_only_its_current_launch(tmp_path, replaced):
    service, ticket_id, _ = _linked_ticket(tmp_path)
    session = "automation.scenario.example"
    root = tmp_path / "builder/automation_workers" / session
    process = psutil.Process()
    identity = {"worker_sha256": "exact-core"}
    stamp = process.create_time()
    launch = {"schema": "adaos.builder.automation_worker_launch.v1", "status": "booting", "session_id": session,
              "pid": process.pid, "create_time": stamp, "worker_pid": process.pid, "worker_create_time": stamp,
              "core_identity": identity}
    ready = {"schema": "adaos.builder.automation_worker_ready.v1", "status": "ready", "session_id": session,
             "pid": process.pid, "create_time": stamp - 30 if replaced else stamp, "core_identity": identity}
    atomic_write_json(root / "launch.json", launch)
    atomic_write_json(root / "ready.json", ready)
    result = observe_ticket_work_progress(service, ticket_id)
    assert result["observation_state"] == "current"
    assert result["workers"]["session_launch"] == {"state": "live", "launch_state": "booting" if replaced else "ready"}
    assert result["workers"]["task_owner"] == {"state": "not_observed"}
