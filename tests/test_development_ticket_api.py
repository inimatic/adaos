from __future__ import annotations

import base64
import json
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace

import pytest
import anyio
from fastapi import FastAPI
from starlette.requests import Request
from fastapi.testclient import TestClient

from adaos.apps.api import development_tickets as tickets_api
from adaos.services.applications.runtime_channel import RuntimeChannelConflict
from adaos.services.builder.workspace import BuilderSourceRecoveryRequired
from adaos.services.development_tickets import DevelopmentTicketService


def _client(service: DevelopmentTicketService) -> TestClient:
    app = FastAPI()
    app.include_router(tickets_api.router, prefix="/api/development-tickets")
    app.dependency_overrides[tickets_api._get_service] = lambda: service
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {"X-AdaOS-Token": "dev-local-token"}


def test_builder_package_returns_the_exact_runtime_conflict(tmp_path, monkeypatch):
    service = DevelopmentTicketService(state_dir=tmp_path)
    reason = "This Application runtime is inactive; reopen the selected channel"

    def blocked(*args, **kwargs):
        raise RuntimeChannelConflict(reason)

    monkeypatch.setattr(DevelopmentTicketService, "start_autonomous_package", blocked)
    monkeypatch.setattr(tickets_api, "_get_automation_service", object)
    response = _client(service).post("/api/development-tickets/builder-packages/bpackage.test/start",
                                     headers=_headers(), json={"webspace_id": "desktop"})
    assert response.status_code == 409
    assert response.json()["detail"] == {
        "code": "builder_runtime_channel_conflict", "package_id": "bpackage.test", "message": reason,
    }


def test_builder_package_prototype_passes_the_authenticated_request_to_tool_admission(monkeypatch):
    from adaos.apps.api import tool_bridge

    request = Request({"type": "http", "headers": []})
    request.state.adaos_owner_node_credential = True
    digest = "sha256:" + "a" * 64

    def selection(webspace_id, application_id):
        assert (webspace_id, application_id) == ("desktop", "adaos_builder")
        return SimpleNamespace(release_digest=digest)

    async def invoke(call, origin, response, ctx):
        assert origin is request and origin.state.adaos_owner_node_credential
        assert call.context["application_release_digest"] == digest
        assert call.context["webspace_id"] == "desktop"
        assert call.tool == "builder_skill:update_current_scenario"
        assert call.intent == "mutation"
        assert call.idempotency_key == "m.package.prototype.request"
        return {"ok": True, "result": {"session_id": "scenario.example"}}

    monkeypatch.setattr(tool_bridge, "call_tool", invoke)
    service = SimpleNamespace(application_store=SimpleNamespace(get_runtime_selection=selection))
    tool_runner = tickets_api._package_tool_runner(request, service)

    async def execute():
        return await anyio.to_thread.run_sync(lambda: tool_runner(
            "builder_skill", "update_current_scenario",
            {"webspace_id": "desktop", "_meta": {"message_id": "m.package.prototype.request"}}, timeout=120,
        ))

    assert anyio.run(execute) == {"session_id": "scenario.example"}


def test_ticket_list_can_omit_duplicated_legacy_envelope(tmp_path, monkeypatch):
    service = DevelopmentTicketService(state_dir=tmp_path)
    monkeypatch.setattr(tickets_api, "_schedule_ticket_development_report_sync", lambda *_: None)
    client = _client(service)
    payload = client.get("/api/development-tickets?projection=summary&envelope=items", headers=_headers()).json()
    assert payload["items"] == []
    assert "tickets" not in payload
    legacy = client.get("/api/development-tickets?projection=summary", headers=_headers()).json()
    assert legacy["items"] == legacy["tickets"]


def test_evidence_preview_does_not_load_builder_or_qualify_sources(tmp_path, monkeypatch):
    service = DevelopmentTicketService(state_dir=tmp_path)
    result = service.report_stream_receiver_compatibility_finding(
        skill_id="legacy_skill",
        admission={"reason": "stream_receiver_policy_missing", "receiver": "foreign.panel"},
    )
    ticket_id = result["ticket"]["ticket_id"]
    original = service.get_ticket(ticket_id)

    def unexpected(*args, **kwargs):
        raise AssertionError("evidence preview invoked full Builder/source materialization")

    monkeypatch.setattr(tickets_api, "_ticket_detail", unexpected)
    client = _client(service)
    response = client.get(f"/api/development-tickets/{ticket_id}?projection=evidence", headers=_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["ticket"] == original
    assert body["projection"] == "evidence"
    assert body["evidence"]["evidence_refs"][0]["receiver"] == "foreign.panel"
    assert body["signals"][0]["signal_id"] == result["signal"]["signal_id"]
    assert "work_stream" not in body
    assert service.get_ticket(ticket_id) == original
    assert client.get("/api/development-tickets/missing?projection=evidence", headers=_headers()).status_code == 404
    assert client.get(f"/api/development-tickets/{ticket_id}?projection=unknown", headers=_headers()).status_code == 422


def test_report_sync_index_never_clones_history_and_returns_detached_links(tmp_path, monkeypatch):
    link = {"report_id": "report.1", "status": "queued"}
    snapshot = {"tickets": {
        "feedback": {"ticket_id": "feedback", "source": "ui_feedback", "comments": object()},
        "linked": {"ticket_id": "linked", "metadata": {"development_report": link}, "history": object()},
        "unrelated": {"ticket_id": "unrelated", "source": "runtime", "evidence": object()},
    }}
    monkeypatch.setattr(DevelopmentTicketService, "_read_snapshot", lambda self: snapshot)
    index = DevelopmentTicketService(state_dir=tmp_path).list_report_sync_candidates()
    assert [row["ticket_id"] for row in index] == ["feedback", "linked"]
    index[1]["metadata"]["development_report"]["status"] = "changed"
    assert link["status"] == "queued"


class _FakeAutomationService:
    def __init__(self) -> None:
        self.started: list[dict] = []
        self.workspace_service = _FakeWorkspaceService()
        self.latest_links: dict = {}
        self.latest_budget: dict = {"max_tokens": 200000}

    def start_from_execute(self, **kwargs):
        self.started.append(dict(kwargs))
        self.latest_links = dict(kwargs.get("links") or {})
        self.latest_budget = dict(kwargs.get("execution_budget") or self.latest_budget)
        return self._payload(status="running")

    def status(self, *, object_type: str, object_id: str):
        return self._payload(status="completed", object_type=object_type, object_id=object_id)

    def decide_aprobation(self, **kwargs):
        return {
            "ok": True,
            "decision": kwargs["decision"],
            "candidate_id": "candidate.api",
            "target": {
                "object_type": kwargs["object_type"],
                "object_id": kwargs["object_id"],
            },
        }

    def _payload(self, *, status: str, object_type: str = "skill", object_id: str = "demo_metrics_skill") -> dict:
        result = {
            "commit_hash": "abc123",
            "tests": {"status": "passed", "report": "reports/autonomous-tests.json"},
        }
        return {
            "ok": True,
            "automation": {
                "session_id": "automation.session.api",
                "task_id": "factory.task.api",
                "status": status,
                "phase": "completed" if status == "completed" else "running",
                "terminal": status == "completed",
                "busy": status != "completed",
                "change_id": "builder.change.api",
                "result_branch": "builder/api-dev-ticket",
                "webspace_id": "desktop",
                "project": {"object_type": object_type, "object_id": object_id},
                "links": dict(self.latest_links),
                "budget_usage": {
                    "declared": dict(self.latest_budget),
                    "observed": {"total_tokens": 321, "input_tokens": 200, "output_tokens": 121},
                },
            },
            "session": {
                "session_id": "automation.session.api",
                "status": status,
                "current_task_id": "factory.task.api",
                "task": {
                    "task_id": "factory.task.api",
                    "status": "completed",
                    "result": result,
                    "realize_request": {"links": dict(self.latest_links)},
                },
                "links": dict(self.latest_links),
                "completion_readiness": {"ok": True},
                "codex_usage_accounting": {
                    "status": "recorded",
                    "root_event_id": "codex.usage.api",
                    "total_tokens": 321,
                    "input_tokens": 200,
                    "output_tokens": 121,
                    "billable_tokens": 321,
                },
                "last_result": result,
            },
        }


class _FakeWorkspaceService:
    def __init__(self) -> None:
        self.materialized: list[dict] = []

    def materialize_dev_source(self, **kwargs):
        self.materialized.append(dict(kwargs))
        return {
            "ok": True,
            "status": "materialized",
            "development_source": {
                "status": "source_available",
                "source": "dev",
                "target_type": kwargs.get("kind"),
                "target_id": kwargs.get("artifact_id"),
                "project_id": kwargs.get("project_id"),
                "options": ["use_existing_dev_source"],
                "default_option": "use_existing_dev_source",
            },
            "components": [
                {
                    "kind": kwargs.get("kind"),
                    "name": kwargs.get("artifact_id"),
                    "status": "materialized",
                    "source_root": "workspace/source/that/must/not/reach/session",
                    "artifact_root": "dev/source/that/must/not/reach/session",
                }
            ],
        }

    def create_local_fork(self, **kwargs):
        result = self.materialize_dev_source(**kwargs)
        return {**result, "strategy": "create_local_fork"}

    def development_source_status(self, **kwargs):
        return {
            "status": "source_available",
            "source": "dev",
            "target_type": kwargs.get("kind"),
            "target_id": kwargs.get("artifact_id"),
            "project_id": kwargs.get("project_id"),
            "dev_source_path": f"dev/{kwargs.get('kind')}s/{kwargs.get('artifact_id')}",
            "options": ["use_existing_dev_source"],
            "default_option": "use_existing_dev_source",
        }


class _RecoveryRequiredWorkspaceService(_FakeWorkspaceService):
    def materialize_dev_source(self, **kwargs):
        raise BuilderSourceRecoveryRequired(
            {
                "status": "blocked",
                "safe_to_apply": False,
                "plan_digest": "sha256:recovery-plan",
                "target": {
                    "kind": kwargs.get("kind"),
                    "artifact_id": kwargs.get("artifact_id"),
                },
            }
        )


def test_development_ticket_api_create_list_show_evidence_and_defer(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Improve feedback modal wording",
            "kind": "feedback",
            "target_scope": {"type": "scenario", "id": "daily_dashboard", "source": "workspace"},
            "evidence_refs": [{"type": "ui", "id": "header.feedback"}],
        },
    )
    assert created.status_code == 201, created.text
    created_payload = created.json()
    ticket_id = created_payload["ticket"]["ticket_id"]
    assert created_payload["detail"]["development_source"]["status"] == "needs_materialization"

    listed = client.get(
        "/api/development-tickets?target_id=daily_dashboard",
        headers=_headers(),
    )
    assert listed.status_code == 200
    listed_payload = listed.json()
    assert [item["ticket_id"] for item in listed_payload["tickets"]] == [ticket_id]
    assert [item["ticket_id"] for item in listed_payload["items"]] == [ticket_id]
    assert listed_payload["count"] == 1

    shown = client.get(f"/api/development-tickets/{ticket_id}", headers=_headers())
    assert shown.status_code == 200
    assert shown.json()["ticket"]["summary"] == "Improve feedback modal wording"

    evidence = client.get(f"/api/development-tickets/{ticket_id}/evidence", headers=_headers())
    assert evidence.status_code == 200
    evidence_payload = evidence.json()["evidence"]
    assert evidence_payload["ticket_evidence_refs"] == [{"type": "ui", "id": "header.feedback"}]
    assert evidence_payload["evidence_refs"] == [{"type": "ui", "id": "header.feedback"}]

    deferred = client.post(
        f"/api/development-tickets/{ticket_id}/respond",
        headers=_headers(),
        json={"response_action_id": "postpone", "responder": {"id": "user:owner"}},
    )
    assert deferred.status_code == 200
    assert deferred.json()["ticket"]["status"] == "deferred"


def test_development_ticket_api_create_accepts_signal_kind_with_ticket_kind(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback_note",
            "ticket_kind": "feedback",
            "status": "captured",
            "summary": "Screenshot feedback from header panel",
            "source": "client_feedback",
            "target_scope": {"type": "scenario", "id": "builder", "source": "workspace"},
            "artifact_refs": [{"type": "screenshot", "uri": "artifact://shot.png"}],
            "evidence_refs": [{"type": "trace", "source": "client_feedback_ui"}],
        },
    )

    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["signal"]["kind"] == "feedback_note"
    assert payload["ticket"]["kind"] == "feedback"
    assert payload["detail"]["evidence"]["artifact_refs"] == [
        {"type": "screenshot", "uri": "artifact://shot.png"},
    ]


def test_development_ticket_api_replays_create_request_without_new_occurrence(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))
    body = {
        "request_id": "browser:create:stable-1",
        "summary": "Keep the dialog width",
        "kind": "feedback",
        "target_scope": {"type": "scenario", "id": "builder"},
    }

    created = client.post("/api/development-tickets", headers=_headers(), json=body)
    replayed = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={**body, "summary": "A retry must not replace the accepted command"},
    )

    assert created.status_code == 201, created.text
    assert replayed.status_code == 201, replayed.text
    assert replayed.json()["request_replayed"] is True
    assert replayed.json()["ticket"]["ticket_id"] == created.json()["ticket"]["ticket_id"]
    assert replayed.json()["ticket"]["occurrence_count"] == 1


def test_feedback_acknowledgement_survives_overlapping_submissions(tmp_path, monkeypatch, caplog):
    service = DevelopmentTicketService(state_dir=tmp_path)
    monkeypatch.setattr(tickets_api, "_schedule_ticket_development_report_sync", lambda *args, **kwargs: None)
    monkeypatch.setattr(tickets_api, "_ticket_detail", lambda *args: pytest.fail("intake ran Builder qualification"))
    client = _client(service)
    path = "/api/development-tickets"
    headers = {**_headers(), "Origin": "https://inimatic.com", "X-AdaOS-Trace-Id": "devticket.test"}
    body = {"summary": "Private test note", "request_id": "create-1"}
    caplog.set_level(logging.INFO, logger="adaos.development_tickets")
    monkeypatch.setattr(tickets_api._LOG, "handlers", [caplog.handler])

    def submit(_):
        response = client.post(path + "?projection=evidence", headers=headers, json=body)
        assert response.status_code == 201
        return response.json()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, range(2)))
    assert sorted(result["request_replayed"] for result in results) == [False, True]
    saved = client.get(path + "/requests/create-1", headers=headers).json()
    assert saved["ticket"]["ticket_id"] == results[0]["ticket"]["ticket_id"] == results[1]["ticket"]["ticket_id"]
    assert saved["ticket"]["occurrence_count"] == saved["signals"][0]["occurrence_count"] == 1
    assert client.get(path + "/requests/missing", headers=headers).status_code == 404
    assert client.post(path, headers=headers, json={}).status_code == 422
    assert "trace_id=devticket.test status=201" in caplog.text
    assert "trace_id=devticket.test status=422" in caplog.text
    assert body["summary"] not in caplog.text


def test_ticket_validation_failure_leaves_no_signal_or_receipt(tmp_path):
    service = DevelopmentTicketService(state_dir=tmp_path)
    with pytest.raises(ValueError, match="priority"):
        service.capture_ticket("failed", signal_fields={"kind": "feedback_note", "summary": "Atomic intake"},
                               ticket_fields={"kind": "feedback", "priority": "invalid"})
    assert not service.state_path.exists()


def test_feedback_comment_and_priority_acknowledge_without_builder(tmp_path, monkeypatch):
    service = DevelopmentTicketService(state_dir=tmp_path)
    monkeypatch.setattr(tickets_api, "_schedule_ticket_development_report_sync", lambda *args, **kwargs: None)
    monkeypatch.setattr(tickets_api, "_ticket_detail", lambda *args: pytest.fail("intake ran Builder qualification"))
    assisted = []
    monkeypatch.setattr(DevelopmentTicketService, "assist_ticket_comment", lambda self, _, *, comment_id: assisted.append(comment_id))
    client = _client(service)
    base = "/api/development-tickets"
    created = client.post(base + "?projection=evidence", headers=_headers(), json={"summary": "Initial note"}).json()
    path = f"{base}/{created['ticket']['ticket_id']}"
    updated = client.patch(path + "?projection=evidence", headers=_headers(),
                           json={"priority": "must", "expected_revision": created["ticket"]["revision"]})
    assert updated.json()["ticket"]["priority"] == "must"
    comment_path = path + "/comment?projection=evidence"
    body = {"body": "Original comment", "request_id": "comment-1"}
    first = client.post(comment_path, headers=_headers(), json=body).json()
    client.post(comment_path, headers=_headers(), json={"body": "Another comment", "assist": False})
    replay = client.post(comment_path, headers=_headers(), json=body).json()
    assert assisted == [first["comment_id"]] == [replay["comment_id"]]
    assert replay["assistant_pending"]
    saved = client.get(path + "?projection=evidence", headers=_headers()).json()["ticket"]
    assert saved["priority"] == "must"
    assert [c.get("request_id") for c in saved["comments"]] == ["comment-1", None]


def test_alpha_review_findings_keep_their_edition_and_replay_after_supersession(tmp_path, monkeypatch):
    from adaos.services.builder.workbench import BuilderWorkbenchService

    client = _client(DevelopmentTicketService(state_dir=tmp_path))
    monkeypatch.setattr(tickets_api, "_schedule_ticket_development_report_sync", lambda *args, **kwargs: None)
    observed = {"type": "builder_alpha_preview", "id": "preview-1", "operation_id": "preview-1",
                "source_webspace_id": "dev1", "preview_webspace_id": "dev1-dev", "scenario_id": "recipes",
                "revision": "002", "stage": "prototype", "ui_digest": "sha256:" + "1" * 64}

    def verified(webspace_id, destination):
        if webspace_id != observed["preview_webspace_id"] or destination["expected_ui_digest"] != observed["ui_digest"]:
            raise ValueError("Reopen the reviewed Alpha")
        return dict(observed)

    monkeypatch.setattr(BuilderWorkbenchService, "from_context", lambda: SimpleNamespace(feedback_preview_ref=verified))
    def capture(summary, request_id, key):
        return client.post("/api/development-tickets", headers=_headers(), json={
            "summary": summary, "kind": "feedback", "owner_scope": {"type": "workspace", "id": "dev1-dev"},
            "target_scope": {"type": "scenario", "id": "recipes"}, "review_destination": {"expected_ui_digest": key},
            "request_id": request_id, "dedup_key": summary,
        })

    original = observed["ui_digest"]
    a = capture("Check labels", "first", original)
    b = capture("Check keyboard", "second", original)
    assert a.status_code == b.status_code == 201
    ticket = a.json()["ticket"]
    assert ticket["ticket_id"] != b.json()["ticket"]["ticket_id"]
    assert ticket["metadata"]["reviewed_alpha"]["ui_digest"] == original
    assert ticket["evidence_refs"] == [observed]
    observed.update(revision="003", ui_digest="sha256:" + "2" * 64)
    stale = capture("Check filters", "third", original)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "review_preview_changed"
    assert capture("Check labels", "first", original).json()["ticket"]["ticket_id"] == ticket["ticket_id"]
    next_edition = capture("Check labels", "fourth", observed["ui_digest"])
    assert next_edition.status_code == 201 and next_edition.json()["ticket"]["ticket_id"] != ticket["ticket_id"]


def test_development_ticket_api_updates_and_filters_priority(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    first = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Keep the primary action visible",
            "kind": "feedback",
            "target_scope": {"type": "scenario", "id": "builder"},
        },
    )
    assert first.status_code == 201, first.text
    ticket = first.json()["ticket"]
    assert ticket["priority"] == "should"

    updated = client.patch(
        f"/api/development-tickets/{ticket['ticket_id']}",
        headers=_headers(),
        json={
            "priority": "must",
            "actor": "test",
            "expected_revision": ticket["revision"],
        },
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["ticket"]["priority"] == "must"

    second = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Optional visual polish",
            "kind": "feedback",
            "priority": "deferred",
            "target_scope": {"type": "scenario", "id": "builder"},
        },
    )
    assert second.status_code == 201, second.text

    must = client.get("/api/development-tickets?priority=must", headers=_headers())
    assert must.status_code == 200, must.text
    assert [item["ticket_id"] for item in must.json()["items"]] == [ticket["ticket_id"]]

    non_deferred = client.get(
        "/api/development-tickets?priority=non_deferred",
        headers=_headers(),
    )
    assert non_deferred.status_code == 200, non_deferred.text
    assert [item["ticket_id"] for item in non_deferred.json()["items"]] == [ticket["ticket_id"]]


def test_development_ticket_api_persists_and_filters_web_component(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))
    web_component = {
        "ref": "widget:application-header",
        "kind": "widget",
        "type": "item.details",
        "label": "Applications",
        "widget_id": "application-header",
    }

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback_note",
            "ticket_kind": "feedback",
            "status": "captured",
            "summary": "Align the application header actions.",
            "source": "client_dev_tickets",
            "component_ref": web_component["ref"],
            "web_component": web_component,
            "target_scope": {
                "type": "scenario",
                "id": "applications",
                "component_ref": web_component["ref"],
                "web_component": web_component,
            },
        },
    )

    assert created.status_code == 201, created.text
    payload = created.json()
    assert payload["signal"]["web_component"] == web_component
    assert payload["ticket"]["web_component"] == web_component

    listed = client.get(
        f"/api/development-tickets?component_ref={web_component['ref']}&projection=summary",
        headers=_headers(),
    )
    assert listed.status_code == 200, listed.text
    assert listed.json()["tickets"][0]["web_component"] == web_component


def test_development_ticket_api_prepares_and_applies_zero_model_qualification(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path / "state")
    client = _client(service)
    source = tmp_path / "demo_metrics_skill"
    (source / "handlers").mkdir(parents=True)
    (source / "tests").mkdir()
    (source / "webui.json").write_text(
        json.dumps({"semantic": {"views": [{"id": "metrics", "title": "Live metrics"}]}}),
        encoding="utf-8",
    )
    (source / "handlers" / "main.py").write_text(
        "def refresh_metrics():\n    return []\n",
        encoding="utf-8",
    )
    (source / "tests" / "test_demo_metrics.py").write_text(
        "def test_metrics_refresh():\n    assert True\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "adaos.services.development_tickets.development_source_options",
        lambda _scope: {
            "status": "source_available",
            "source": "dev",
            "target_type": "skill",
            "target_id": "demo_metrics_skill",
            "dev_source_path": str(source),
        },
    )
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Refresh должен сразу обновлять таблицу Metrics.",
            "kind": "feedback",
            "status": "captured",
            "owner_area": "skill",
            "component_ref": "skill:demo_metrics_skill",
            "target_scope": {
                "type": "skill",
                "id": "demo_metrics_skill",
                "source": "workspace",
                "surface": "modal",
            },
        },
    )
    ticket = created.json()["ticket"]

    prepared = client.post(
        f"/api/development-tickets/{ticket['ticket_id']}/builder-qualification/prepare",
        headers=_headers(),
        json={"apply": False},
    )
    assert prepared.status_code == 200, prepared.text
    candidate = prepared.json()["qualification_candidate"]
    assert candidate["ready"] is True
    assert candidate["model_call_expected"] is False
    assert candidate["estimated_model_tokens"] == 0

    applied = client.post(
        f"/api/development-tickets/{ticket['ticket_id']}/builder-qualification/prepare",
        headers=_headers(),
        json={"apply": True, "expected_revision": ticket["revision"]},
    )
    assert applied.status_code == 200, applied.text
    payload = applied.json()
    assert payload["applied"] is True
    assert payload["autonomous_repair_qualification"]["ready"] is True
    assert payload["ticket"]["metadata"]["builder_repair"]["source_preconditions"]


def test_development_ticket_api_applies_root_accounted_language_qualification(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path / "state")
    client = _client(service)
    source = tmp_path / "demo_metrics_skill"
    (source / "handlers").mkdir(parents=True)
    (source / "tests").mkdir()
    (source / "webui.json").write_text(
        json.dumps({"semantic": {"views": [{"id": "metrics", "title": "Live metrics"}]}}),
        encoding="utf-8",
    )
    (source / "handlers" / "main.py").write_text(
        "def refresh_metrics():\n    return []\n",
        encoding="utf-8",
    )
    (source / "tests" / "test_demo_metrics.py").write_text(
        "def test_metrics_refresh():\n    assert True\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "adaos.services.development_tickets.development_source_options",
        lambda _scope: {
            "status": "source_available",
            "source": "dev",
            "target_type": "skill",
            "target_id": "demo_metrics_skill",
            "dev_source_path": str(source),
        },
    )
    monkeypatch.setattr(
        "adaos.sdk.llm.llm_client.send_response",
        lambda _messages, **_kwargs: {
            "id": "resp.api.language",
            "output_text": json.dumps(
                {
                    "schema": "adaos.builder.language_qualification_proposal.v1",
                    "concepts": ["ui"],
                    "prompt_facts": {
                        "schema": "adaos.builder.prompt_facts.v1",
                        "concepts": ["ui"],
                        "surface_kinds": ["modal"],
                        "operation_kinds": ["update"],
                        "data_planes": [],
                        "effects": ["local_write"],
                        "requires_i18n": False,
                        "requires_access": False,
                            "requires_human_decision": False,
                        "requires_conversation": False,
                        "requires_lifecycle": False
                    },
                    "candidate_paths": [
                        "skills/demo_metrics_skill/webui.json",
                    ],
                    "confidence": 0.91,
                    "clarification_question": None,
                    "rationale": "The visible metrics view is the bounded target.",
                }
            ),
            "usage": {
                "input_tokens": 200,
                "output_tokens": 70,
                "total_tokens": 270,
            },
        },
    )
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Make this better.",
            "kind": "feedback",
            "status": "captured",
            "owner_area": "skill",
            "component_ref": "skill:demo_metrics_skill",
            "target_scope": {
                "type": "skill",
                "id": "demo_metrics_skill",
                "source": "workspace",
                "surface": "modal",
            },
        },
    )
    ticket = created.json()["ticket"]

    qualified = client.post(
        f"/api/development-tickets/{ticket['ticket_id']}/builder-qualification/language",
        headers=_headers(),
        json={"apply": True, "expected_revision": ticket["revision"]},
    )

    assert qualified.status_code == 200, qualified.text
    payload = qualified.json()
    assert payload["applied"] is True
    assert payload["language_model_called"] is True
    assert payload["language_qualification_usage"]["total_tokens"] == 270
    assert payload["autonomous_repair_qualification"]["ready"] is True
    assert payload["detail"]["ticket"]["metadata"]["builder_language_qualification"][
        "status"
    ] == "applied"


def test_development_ticket_api_plans_and_starts_builder_package(
    tmp_path: Path,
    monkeypatch,
) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    automation = _FakeAutomationService()
    client = _client(service)
    signal = service.capture_signal(
        kind="development_request",
        summary="Rename the Demo Metrics table heading",
        target_scope={
            "type": "skill",
            "id": "demo_metrics_skill",
            "source": "dev",
            "project_id": "demo_metrics",
            "project_ref": "project:demo_metrics",
        },
        source="client_feedback",
        owner_area="skill",
        metadata={
            "builder_repair": {
                "profile": "surgical_ui",
                "change_summary": "Rename only the selected heading.",
                "target_files": ["skills/demo_metrics_skill/webui.json"],
                "target_refs": ["widget:metrics-table.title"],
                "acceptance_checks": ["The table heading is Live metrics."],
                "max_changed_files": 1,
                "requires_root_mcp": False,
            }
        },
    )["signal"]
    ticket = service.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="ready_for_builder",
        owner_area="skill",
    )["ticket"]

    planned = client.post(
        "/api/development-tickets/builder-packages/plan",
        headers=_headers(),
        json={"ticket_ids": [ticket["ticket_id"]], "actor": "builder:qualifier"},
    )

    assert planned.status_code == 201, planned.text
    package_id = planned.json()["package_id"]
    shown = client.get(
        f"/api/development-tickets/builder-packages/{package_id}",
        headers=_headers(),
    )
    assert shown.status_code == 200, shown.text
    assert shown.json()["rollup"]["ticket_ids"] == [ticket["ticket_id"]]

    monkeypatch.setattr(tickets_api, "_get_automation_service", lambda: automation)
    started = client.post(
        f"/api/development-tickets/builder-packages/{package_id}/start",
        headers=_headers(),
        json={"actor": "builder:automation", "webspace_id": "desktop"},
    )

    assert started.status_code == 200, started.text
    assert len(automation.started) == 1
    assert automation.started[0]["links"]["development_ticket_ids"] == [
        ticket["ticket_id"]
    ]


def test_development_ticket_api_uploads_screenshot_artifact(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))
    content = b"\x89PNG\r\n\x1a\nfake screenshot"

    uploaded = client.post(
        "/api/development-tickets/artifacts",
        headers=_headers(),
        json={
            "kind": "screenshot",
            "content_type": "image/png",
            "content_base64": base64.b64encode(content).decode("ascii"),
            "filename": "feedback.png",
            "origin_scope": {"type": "client", "surface": "dev_tickets_panel_screenshot"},
            "target_scope": {"type": "scenario", "id": "builder"},
        },
    )

    assert uploaded.status_code == 201, uploaded.text
    ref = uploaded.json()["artifact_ref"]
    assert ref["type"] == "screenshot"
    assert ref["content_api_path"].startswith("/api/development-tickets/artifacts/")
    assert ref["sha256"].startswith("sha256:")

    content_response = client.get(ref["content_api_path"], headers=_headers())
    assert content_response.status_code == 200
    assert content_response.content == content

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback_note",
            "summary": "Screenshot feedback",
            "source": "client_feedback",
            "target_scope": {"type": "scenario", "id": "builder", "source": "workspace"},
            "artifact_refs": [ref],
            "evidence_refs": [{"type": "trace", "source": "client_feedback_ui"}],
        },
    )

    assert created.status_code == 201, created.text
    assert created.json()["detail"]["evidence"]["artifact_refs"] == [ref]


def test_development_ticket_api_uploads_document_as_comment_evidence(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))
    content = b"%PDF-1.4\nreview evidence"
    uploaded = client.post(
        "/api/development-tickets/artifacts",
        headers=_headers(),
        json={
            "kind": "attachment",
            "content_type": "application/pdf",
            "content_base64": base64.b64encode(content).decode("ascii"),
            "filename": "review.pdf",
        },
    )
    assert uploaded.status_code == 201, uploaded.text
    ref = uploaded.json()["artifact_ref"]
    assert ref["type"] == "attachment"
    assert ref["filename"] == "review.pdf"

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback_note",
            "summary": "Add evidence later",
            "target_scope": {"type": "scenario", "id": "applications"},
        },
    ).json()["ticket"]
    commented = client.post(
        f"/api/development-tickets/{created['ticket_id']}/comment",
        headers=_headers(),
        json={"actor": "browser", "body": "Attached file.", "evidence_refs": [ref], "assist": False},
    )

    assert commented.status_code == 200, commented.text
    assert commented.json()["ticket"]["comments"][-1]["evidence_refs"] == [ref]


def test_development_ticket_comment_assistant_answers_in_same_thread(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    signal = service.capture_signal(
        kind="feedback_note",
        summary="Clarify desktop update behavior",
        target_scope={"type": "scenario", "id": "applications"},
    )["signal"]
    ticket = service.ensure_ticket_for_signal(signal, kind="feedback")["ticket"]
    commented = service.comment_ticket(
        ticket["ticket_id"],
        body="Обновится ли приложение автоматически?",
        actor="browser",
        assistant_requested=True,
    )
    comment_id = commented["comments"][-1]["id"]

    assisted = service.assist_ticket_comment(
        ticket["ticket_id"],
        comment_id=comment_id,
        llm_call=lambda *_args, **_kwargs: {
            "id": "resp_comment_1",
            "output_text": json.dumps(
                {
                    "intent": "question",
                    "message": "Да, если для приложения включено автообновление.",
                    "qualification": "",
                    "clarification_question": "",
                    "confidence": 0.9,
                },
                ensure_ascii=False,
            ),
            "usage": {"input_tokens": 120, "output_tokens": 24},
        },
    )

    assert assisted is not None
    comments = assisted["comments"]
    assert comments[-2]["assistant_status"] == "completed"
    assert comments[-1]["actor"] == "assistant:dev_ticket"
    assert comments[-1]["reply_to_comment_id"] == comment_id
    assert comments[-1]["body"].startswith("Да")
    assert comments[-1]["analysis"]["usage"]["accounting_scope"] == (
        "development_ticket_comment_assistance"
    )


def test_development_ticket_comment_assistant_uses_model_portable_request(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    signal = service.capture_signal(
        kind="feedback_note",
        summary="Clarify compact chat layout",
        target_scope={"type": "scenario", "id": "web_desktop"},
    )["signal"]
    ticket = service.ensure_ticket_for_signal(signal, kind="feedback")["ticket"]
    commented = service.comment_ticket(
        ticket["ticket_id"],
        body="The composer must remain visible.",
        actor="browser",
        assistant_requested=True,
    )
    calls: list[dict[str, object]] = []

    def call_llm(*_args: object, **kwargs: object) -> dict[str, object]:
        calls.append(dict(kwargs))
        return {
            "id": "resp_comment_portable",
            "output_text": json.dumps(
                {
                    "intent": "remark",
                    "message": "",
                    "qualification": "Keep controls outside the scrolling feed.",
                    "clarification_question": "",
                    "confidence": 0.98,
                }
            ),
            "usage": {"input_tokens": 90, "output_tokens": 20},
        }

    assisted = service.assist_ticket_comment(
        ticket["ticket_id"],
        comment_id=commented["comments"][-1]["id"],
        llm_call=call_llm,
    )

    assert assisted is not None
    assert calls and "reasoning" not in calls[0]


def test_development_ticket_api_projects_direct_resolution_as_development_work(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback_note",
            "summary": "Direct Codex repair",
            "target_scope": {"type": "scenario", "id": "applications"},
        },
    ).json()["ticket"]
    resolved = client.post(
        f"/api/development-tickets/{created['ticket_id']}/resolve",
        headers=_headers(),
        json={
            "actor": "codex",
            "resolved_by_version": "applications 0.1.13",
            "evidence_refs": [{"type": "test", "id": "browser:direct-repair", "status": "passed"}],
        },
    )
    assert resolved.status_code == 200, resolved.text

    shown = client.get(f"/api/development-tickets/{created['ticket_id']}", headers=_headers())
    stream = shown.json()["work_stream"]
    assert stream["builder_work_count"] == 0
    assert stream["development_work_count"] == 1
    assert stream["development_work_items"][0]["kind"] == "direct_resolution"
    assert stream["development_work_items"][0]["actor"] == "codex"
    assert shown.json()["development_work_items"] == stream["development_work_items"]


def test_development_ticket_api_redacts_legacy_host_absolute_evidence_paths(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "runtime_failure",
            "summary": "Legacy publication report",
            "target_scope": {"type": "scenario", "id": "applications"},
        },
    ).json()["ticket"]
    state = json.loads(service.state_path.read_text(encoding="utf-8"))
    absolute = (
        r"D:\git\inimatic\adaos\.adaos\state\skill_factory\local_runs"
        r"\task.01M2PFNWR6HCPG1GX2JQG071ED\output\test_report.json"
    )
    state["tickets"][created["ticket_id"]]["evidence_refs"] = [
        {"type": "file", "id": absolute, "path": absolute, "source": "builder.worker"}
    ]
    service.state_path.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")

    shown = client.get(f"/api/development-tickets/{created['ticket_id']}", headers=_headers())
    ref = shown.json()["ticket"]["evidence_refs"][0]

    assert ref["id"] == ".adaos/tasks/task.01M2PFNWR6HCPG1GX2JQG071ED/test_report.json"
    assert ref["logical_path"] == ref["id"]
    assert "path" not in ref
    assert absolute not in json.dumps(shown.json())


def test_development_ticket_api_updates_summary_and_keeps_artifact_refs(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback_note",
            "ticket_kind": "feedback",
            "status": "captured",
            "summary": "Screenshot for Capabilities",
            "source": "client_feedback",
            "target_scope": {"type": "scenario", "id": "web_desktop", "source": "workspace"},
            "artifact_refs": [{"type": "screenshot", "uri": "dev-ticket-artifact:shot"}],
            "evidence_refs": [{"type": "trace", "source": "client_feedback_ui"}],
        },
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["ticket"]["ticket_id"]
    updated = client.patch(
        f"/api/development-tickets/{ticket_id}",
        headers=_headers(),
        json={
            "summary": "Unify Dev Tickets icon in scenario header and skill modal",
            "actor": "user:owner",
        },
    )

    assert updated.status_code == 200, updated.text
    payload = updated.json()
    assert payload["ticket"]["summary"] == "Unify Dev Tickets icon in scenario header and skill modal"
    assert payload["evidence"]["artifact_refs"] == [{"type": "screenshot", "uri": "dev-ticket-artifact:shot"}]
    assert payload["ticket"]["history"][-1]["kind"] == "summary_updated"
    assert payload["ticket"]["history"][-1]["previous_summary"] == "Screenshot for Capabilities"

    listed = client.get("/api/development-tickets", headers=_headers())
    assert listed.status_code == 200
    assert listed.json()["tickets"][0]["summary"] == "Unify Dev Tickets icon in scenario header and skill modal"


def test_development_ticket_api_rejects_terminal_summary_update(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback",
            "summary": "Already closed",
            "target_scope": {"type": "scenario", "id": "web_desktop"},
        },
    )
    ticket_id = created.json()["ticket"]["ticket_id"]
    service.close_ticket(ticket_id, reason="stale", actor="test")

    updated = client.patch(
        f"/api/development-tickets/{ticket_id}",
        headers=_headers(),
        json={"summary": "Edited after close", "actor": "test"},
    )

    assert updated.status_code == 400
    assert "terminal Dev Ticket cannot be edited" in updated.text


def test_development_ticket_api_lists_project_and_component_scope(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    project = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback",
            "summary": "Project level feedback",
            "target_scope": {
                "type": "project",
                "id": "recipes",
                "ref": "project:recipes",
                "component_refs": ["scenario:recipes", "skill:recipes_worker"],
            },
        },
    )
    skill = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "review_debt",
            "summary": "Skill component feedback",
            "target_scope": {
                "type": "skill",
                "id": "recipes_worker",
                "ref": "skill:recipes_worker",
                "project_ref": "project:recipes",
            },
        },
    )
    unrelated = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "kind": "feedback",
            "summary": "Unrelated feedback",
            "target_scope": {"type": "scenario", "id": "clock", "ref": "scenario:clock"},
        },
    )
    assert project.status_code == 201, project.text
    assert skill.status_code == 201, skill.text
    assert unrelated.status_code == 201, unrelated.text

    listed = client.get(
        "/api/development-tickets"
        "?target_ref=project:recipes"
        "&target_ref=skill:recipes_worker"
        "&kind=feedback"
        "&kind=review_debt",
        headers=_headers(),
    )

    assert listed.status_code == 200, listed.text
    summaries = {item["summary"] for item in listed.json()["tickets"]}
    assert summaries == {"Project level feedback", "Skill component feedback"}


def test_development_ticket_api_handoff_and_resolution_require_evidence(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Skill legacy_skill lacks receiver/data-route declaration for legacy.panel",
            "kind": "runtime_compatibility_debt",
            "target_scope": {"type": "skill", "id": "legacy_skill", "version": "1.0.0", "source": "installed"},
            "blocking": True,
            "source": "runtime_guard",
            "metadata": {"code": "compat.stream_receiver_policy_missing"},
            "policy": {
                "blocking": True,
                "run_policy": "degrade",
                "design_time_fixable": True,
                "autonomous_repair_eligible": True,
            },
        },
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["ticket"]["ticket_id"]
    assert created.json()["detail"]["development_source"]["status"] == "needs_materialization"

    handoff = client.post(
        f"/api/development-tickets/{ticket_id}/handoff",
        headers=_headers(),
        json={"mode": "autonomous", "actor": "user:owner"},
    )
    assert handoff.status_code == 200, handoff.text
    handoff_payload = handoff.json()
    assert handoff_payload["ticket"]["status"] == "in_builder"
    assert handoff_payload["repair"]["project_id"] == "legacy_skill"
    assert handoff_payload["repair"]["context"]["development_source"]["status"] == "needs_materialization"
    assert "materialize_dev_source" in handoff_payload["repair"]["context"]["development_source"]["options"]

    shown_after_handoff = client.get(f"/api/development-tickets/{ticket_id}", headers=_headers())
    assert shown_after_handoff.status_code == 200, shown_after_handoff.text
    work_stream = shown_after_handoff.json()["work_stream"]
    assert work_stream["schema"] == "adaos.builder.ticket_work_stream.v1"
    assert work_stream["lifecycle_split"]["one_user_ticket_can_spawn_many_builder_items"] is True
    assert work_stream["builder_work_count"] == 1
    assert work_stream["builder_work_items"][0]["repair_id"] == handoff_payload["repair"]["repair_id"]
    assert work_stream["builder_work_items"][0]["status"] == "planned"
    assert work_stream["builder_work_items"][0]["compatibility_status"] == "open"
    assert work_stream["builder_work_items"][0]["authority"] == "adaos.builder.work_item"
    assert work_stream["builder_work_items"][0]["human_manageable"] is False
    assert work_stream["builder_work_items"][0]["token_accounting"]["subscription_resource"] == "codex.api.tokens"

    rejected = client.post(
        f"/api/development-tickets/{ticket_id}/resolve",
        headers=_headers(),
        json={"evidence_refs": [], "actor": "builder:test"},
    )
    assert rejected.status_code in {400, 422}

    resolved = client.post(
        f"/api/development-tickets/{ticket_id}/resolve",
        headers=_headers(),
        json={
            "evidence_refs": [
                {"type": "test", "id": "tests/test_skill_activation.py::receiver_contract", "status": "passed"},
                {"type": "activation", "id": "legacy_skill@1.0.1", "status": "passed"},
            ],
            "actor": "builder:test",
            "resolved_by_version": "legacy_skill@1.0.1",
        },
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["ticket"]["status"] == "resolved"
    assert resolved.json()["closure"]["resolved_by_version"] == "legacy_skill@1.0.1"

    close_too_early = client.post(
        f"/api/development-tickets/{ticket_id}/close",
        headers=_headers(),
        json={"reason": "closed", "actor": "user:owner"},
    )
    assert close_too_early.status_code == 400
    assert "verified status" in close_too_early.text

    verified = client.post(
        f"/api/development-tickets/{ticket_id}/verify",
        headers=_headers(),
        json={
            "evidence_refs": [{"type": "runtime_guard", "id": "receiver_contract_after_fix", "status": "passed"}],
            "actor": "validation:test",
        },
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["ticket"]["status"] == "verified"

    closed = client.post(
        f"/api/development-tickets/{ticket_id}/close",
        headers=_headers(),
        json={"reason": "closed", "actor": "user:owner"},
    )
    assert closed.status_code == 200, closed.text
    assert closed.json()["ticket"]["status"] == "closed"

    reopened = client.post(
        f"/api/development-tickets/{ticket_id}/reopen",
        headers=_headers(),
        json={
            "reason": "smoke failed on runtime",
            "actor": "user:owner",
            "evidence_refs": [{"type": "trace", "id": "runtime.trace.after-close"}],
        },
    )
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["ticket"]["status"] == "in_progress"


def test_development_ticket_api_starts_autonomous_repair_and_exposes_builder_usage(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    automation = _FakeAutomationService()
    client = _client(service)
    client.app.dependency_overrides[tickets_api._get_automation_service] = lambda: automation

    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Tune Demo Metrics Resource Workbench edit/delete controls",
            "kind": "development_request",
            "target_scope": {
                "type": "skill",
                "id": "demo_metrics_skill",
                "source": "workspace",
                "component_ref": "skill:demo_metrics_skill",
            },
            "owner_area": "skill",
            "component_ref": "skill:demo_metrics_skill",
            "metadata": {
                "builder_repair": {
                    "profile": "resource_crud",
                    "target_files": ["skills/demo_metrics_skill/webui.json"],
                    "target_refs": ["modal:resource-workbench.operations"],
                    "acceptance_checks": ["Edit and delete controls remain operable."],
                    "max_changed_files": 1,
                }
            },
        },
    )
    assert created.status_code == 201, created.text
    ticket_id = created.json()["ticket"]["ticket_id"]
    preflight = created.json()["detail"]["autonomous_repair_qualification"]
    assert preflight["status"] == "ready"
    assert preflight["execution_route"] == "bounded_patch_agent"
    assert preflight["estimated_budget"]["max_tokens"] == 24000

    started = client.post(
        f"/api/development-tickets/{ticket_id}/autonomous-repair",
        headers=_headers(),
        json={
            "actor": "browser",
            "webspace_id": "desktop",
            "source_strategy": "create_local_fork",
            "mcp": {
                "root_mcp": {
                    "url": "https://ru.api.inimatic.com/v1/root/mcp",
                    "server_name": "adaos-root",
                    "bearer_token_env_var": "ADAOS_ROOT_MCP_AUTH",
                    "enabled_tools": ["get_status"],
                }
            },
        },
    )

    assert started.status_code == 200, started.text
    payload = started.json()
    assert payload["started"] is True
    assert payload["qualification"]["execution_route"] == "bounded_patch_agent"
    assert payload["sync"]["resolved"] is True
    assert payload["ticket"]["status"] == "resolved"
    assert automation.started[0]["object_type"] == "skill"
    assert automation.started[0]["object_id"] == "demo_metrics_skill"
    assert automation.started[0]["links"]["development_ticket_id"] == ticket_id
    assert automation.started[0]["execution_budget"]["max_tokens"] == 24000
    assert automation.started[0]["mcp"]["root_mcp"]["server_name"] == "adaos-root"
    assert "bearer_token_env_var" in automation.started[0]["mcp"]["root_mcp"]
    materialization_ref = automation.started[0]["links"][
        "development_source_materialization"
    ]
    assert materialization_ref["strategy"] == "create_local_fork"
    assert materialization_ref["component_count"] == 1
    assert "source_root" not in materialization_ref["components"][0]
    assert len(json.dumps(materialization_ref)) < 1_000
    assert automation.workspace_service.materialized[0]["kind"] == "skill"
    assert automation.workspace_service.materialized[0]["artifact_id"] == "demo_metrics_skill"
    assert payload["materialization"]["strategy"] == "create_local_fork"
    work_item = payload["detail"]["work_stream"]["builder_work_items"][0]
    assert work_item["repair_id"] == payload["repair"]["repair_id"]
    assert work_item["automation_session_id"] == "automation.session.api"
    assert work_item["automation_task_id"] == "factory.task.api"
    assert work_item["token_accounting"]["reported_usage"]["total_tokens"] == 321
    assert work_item["token_accounting"]["estimate"]["max_tokens"] == 24000

    synced = client.post(
        f"/api/development-tickets/{ticket_id}/builder-sync",
        headers=_headers(),
        json={"actor": "browser", "repair_id": payload["repair"]["repair_id"]},
    )
    assert synced.status_code == 200, synced.text
    assert synced.json()["detail"]["work_stream"]["builder_work_count"] == 1
    assert synced.json()["detail"]["work_stream"]["builder_work_items"][0]["automation_status"] == "completed"


def test_autonomous_repair_reports_reviewed_source_recovery_as_conflict(
    tmp_path: Path,
) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    automation = _FakeAutomationService()
    automation.workspace_service = _RecoveryRequiredWorkspaceService()
    client = _client(service)
    client.app.dependency_overrides[tickets_api._get_automation_service] = lambda: automation
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Use plain language in the skill description",
            "kind": "development_request",
            "target_scope": {
                "type": "skill",
                "id": "greet_on_boot_skill",
                "source": "workspace",
                "project_id": "web_desktop",
            },
            "owner_area": "skill",
            "component_ref": "skill:greet_on_boot_skill",
            "metadata": {
                "builder_repair": {
                    "profile": "metadata_text",
                    "target_files": ["skills/greet_on_boot_skill/skill.yaml"],
                    "acceptance_checks": ["Skill description uses plain language."],
                    "max_changed_files": 1,
                }
            },
        },
    )
    assert created.status_code == 201, created.text

    response = client.post(
        f"/api/development-tickets/{created.json()['ticket']['ticket_id']}/autonomous-repair",
        headers=_headers(),
        json={
            "actor": "builder:test",
            "source_strategy": "materialize_dev_source",
        },
    )

    assert response.status_code == 409, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "source_recovery_required"
    assert detail["plan"]["plan_digest"] == "sha256:recovery-plan"
    assert detail["allowed_source_strategies"] == ["create_local_fork", "defer"]
    assert automation.started == []


def test_builder_work_stream_keeps_task_usage_and_repair_aggregate_separate() -> None:
    ref = {
        "repair_id": "repair.1",
        "automation_task_id": "task.continuation",
        "token_usage": {"total_tokens": 0, "receipt_status": "not_applicable"},
    }
    task = {
        "context": {
            "usage": {
                "total_tokens": 155_768,
                "output_tokens": 1_835,
                "root_event_ids": ["codex_usage.initial"],
            }
        }
    }

    accounting = tickets_api._builder_token_accounting(ref, task)

    assert tickets_api._builder_work_id(ref, 0) == "task.continuation"
    assert accounting["reported_usage"]["total_tokens"] == 0
    assert accounting["aggregate_usage"]["total_tokens"] == 155_768


def test_builder_work_stream_preserves_attempt_status_and_snapshot(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    signal = service.capture_signal(
        summary="Apply two bounded Builder attempts",
        kind="development_request",
        target_scope={"type": "skill", "id": "demo_metrics_skill", "source": "dev"},
        source="client_feedback",
        owner_area="skill",
    )["signal"]
    created = service.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="accepted",
        owner_area="skill",
    )["ticket"]
    repair = service.handoff_ticket(
        created["ticket_id"],
        mode="autonomous",
        actor="user:owner",
    )["repair"]
    repair_id = repair["repair_id"]
    trial = {
        "schema": "adaos.builder.aprobation_runtime_overlay.v1",
        "ok": True,
        "mode": "devspace_to_workspace_runtime_overlay",
        "webspace_id": "desktop",
        "skills": [
            {
                "id": "demo_metrics_skill",
                "version": "0.13.23",
                "source_space": "dev",
                "runtime_space": "default",
                "webspace_projection": {"large": "payload" * 10_000},
            }
        ],
        "trial": {
            "status": "trial",
            "candidate_id": "candidate.demo",
            "candidate_digest": "sha256:" + "a" * 64,
            "version": "0.13.23",
        },
    }
    repair_service = tickets_api._repair_service_for(service)
    repair_service.link_automation(
        repair_id,
        automation={
            "automation": {
                "session_id": "automation.demo",
                "task_id": "task.completed",
                "status": "completed",
            },
            "session": {
                "session_id": "automation.demo",
                "current_task_id": "task.completed",
                "status": "completed",
                "completion_readiness": {"ok": True, "aprobation": trial},
            },
        },
        actor="builder.automation",
    )
    first_ref = {
        "type": "builder_repair_task",
        "repair_id": repair_id,
        "automation_task_id": "task.failed",
        "status": "failed",
        "automation_status": "failed",
        "automation": {"task_id": "task.failed", "status": "failed", "error": "budget"},
        "token_usage": {"total_tokens": 10},
    }
    second_ref = {
        "type": "builder_repair_task",
        "repair_id": repair_id,
        "automation_task_id": "task.completed",
        "status": "resolved",
        "automation_status": "completed",
        "automation": {"task_id": "task.completed", "status": "completed"},
        "token_usage": {"total_tokens": 0},
    }
    service._update_ticket(
        created["ticket_id"],
        builder_refs=[first_ref, second_ref],
    )

    stream = tickets_api._builder_work_stream(
        service,
        service.get_ticket(created["ticket_id"]),
    )

    assert [item["status"] for item in stream["builder_work_items"]] == [
        "failed",
        "resolved",
    ]
    assert [item["automation"]["task_id"] for item in stream["builder_work_items"]] == [
        "task.failed",
        "task.completed",
    ]
    assert stream["builder_work_items"][0]["parent_work_status"] == "validating"
    assert stream["builder_work_items"][0]["current_attempt"] is False
    assert stream["builder_work_items"][1]["current_attempt"] is True
    assert stream["builder_work_items"][1]["repair_current_attempt"] is True
    assert stream["builder_work_items"][0]["acceptance"] == {}
    assert all(item["trial"] == {} for item in stream["builder_work_items"])
    assert all("timeline" not in item for item in stream["builder_work_items"])
    assert stream["builder_work_items"][0]["timeline_summary"]["event_count"] == 0
    assert stream["builder_work_items"][0]["parent_timeline_summary"]["event_count"] > 0
    assert all("token_accounting" not in item for item in stream["entries"])
    assert stream["trial"]["schema"] == "adaos.builder.ticket_trial_summary.v1"
    assert stream["trial"]["trial"]["candidate_id"] == "candidate.demo"
    assert stream["trial"]["skills"] == [
        {
            "id": "demo_metrics_skill",
            "version": "0.13.23",
            "source_space": "dev",
            "runtime_space": "default",
        }
    ]
    assert len(json.dumps(stream["trial"])) < 2_000
    assert len(json.dumps(stream)) < 20_000


def test_builder_work_stream_selects_latest_trial_across_repair_cycles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DevelopmentTicketService()
    ticket = {
        "ticket_id": "dticket.retried",
        "summary": "Retry one user request",
        "status": "resolved",
        "builder_refs": [
            {
                "repair_id": "repair.new",
                "automation_task_id": "task.new",
                "status": "resolved",
            },
            {
                "repair_id": "repair.old",
                "automation_task_id": "task.old",
                "status": "resolved",
            },
        ],
    }

    class _RepairReadModel:
        def list(self):
            return [
                {
                    "repair_id": "repair.old",
                    "updated_at": "2026-09-01T10:01:00+00:00",
                    "acceptance": {"accepted": True, "actor": "builder:old"},
                    "context": {
                        "automation": {"task_id": "task.old"},
                        "trial": {
                            "ok": True,
                            "trial": {
                                "candidate_id": "candidate.old",
                                "started_at": "2026-09-01T10:00:00+00:00",
                            },
                        },
                    },
                },
                {
                    "repair_id": "repair.new",
                    "updated_at": "2026-09-01T11:01:00+00:00",
                    "acceptance": {"accepted": True, "actor": "builder:new"},
                    "context": {
                        "automation": {"task_id": "task.new"},
                        "trial": {
                            "ok": True,
                            "trial": {
                                "candidate_id": "candidate.new",
                                "started_at": "2026-09-01T11:00:00+00:00",
                            },
                        },
                    },
                },
            ]

    monkeypatch.setattr(tickets_api, "_repair_service_for", lambda _service: _RepairReadModel())

    stream = tickets_api._builder_work_stream(service, ticket)

    assert stream["trial"]["trial"]["candidate_id"] == "candidate.new"
    assert [item["current_attempt"] for item in stream["builder_work_items"]] == [
        True,
        False,
    ]
    assert [item["repair_current_attempt"] for item in stream["builder_work_items"]] == [
        True,
        True,
    ]
    assert [item["acceptance"]["actor"] for item in stream["builder_work_items"]] == [
        "builder:new",
        "builder:old",
    ]


def test_builder_work_stream_reconciles_published_trial_from_ticket_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DevelopmentTicketService()
    ticket = {
        "ticket_id": "dticket.published",
        "summary": "Publish one accepted change",
        "status": "closed",
        "evidence_refs": [
            {
                "type": "builder_trial",
                "id": "candidate.published",
                "digest": "sha256:" + "a" * 64,
                "status": "accepted",
                "decision": "accept",
            },
            {
                "type": "project_release",
                "id": "demo@0.2.0",
                "digest": "sha256:" + "b" * 64,
                "status": "published",
            },
        ],
        "builder_refs": [
            {
                "repair_id": "repair.published",
                "automation_task_id": "task.published",
                "status": "resolved",
            }
        ],
    }

    class _RepairReadModel:
        def list(self):
            return [
                {
                    "repair_id": "repair.published",
                    "updated_at": "2026-09-03T00:00:00+00:00",
                    "context": {
                        "automation": {"task_id": "task.published"},
                        "trial": {
                            "ok": True,
                            "trial": {
                                "status": "trial",
                                "candidate_id": "candidate.published",
                                "candidate_digest": "sha256:" + "a" * 64,
                                "release_digest": "sha256:" + "b" * 64,
                            },
                        },
                    },
                }
            ]

    monkeypatch.setattr(tickets_api, "_repair_service_for", lambda _service: _RepairReadModel())

    stream = tickets_api._builder_work_stream(service, ticket)

    assert stream["trial"]["trial"]["status"] == "published"
    assert stream["trial"]["trial"]["decision"] == "accept"


def test_builder_work_stream_compacts_acceptance_evidence_and_timeline() -> None:
    acceptance = tickets_api._compact_builder_acceptance(
        {
            "status": "accepted",
            "accepted": True,
            "actor": "builder.automation",
            "recorded_at": "2026-09-01T00:00:00+00:00",
            "evidence_refs": [
                {"type": "trace", "payload": "large" * 10_000},
                {"type": "test", "id": "focused"},
            ],
        }

    )
    timeline = tickets_api._compact_builder_timeline(
        [
            {"kind": "created", "payload": "large" * 10_000},
            {
                "kind": "validated",
                "actor": "builder.automation",
                "recorded_at": "2026-09-01T00:00:00+00:00",
                "payload": "large" * 10_000,
            },
        ]
    )

    assert acceptance == {
        "status": "accepted",
        "accepted": True,
        "actor": "builder.automation",
        "recorded_at": "2026-09-01T00:00:00+00:00",
        "evidence_ref_count": 2,
    }
    assert timeline == {
        "event_count": 2,
        "last_event": {
            "kind": "validated",
            "actor": "builder.automation",
            "recorded_at": "2026-09-01T00:00:00+00:00",
        },
    }


def test_development_ticket_list_summary_projection_omits_heavy_fields(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Keep list projection bounded",
            "kind": "development_request",
            "target_scope": {"type": "skill", "id": "demo_metrics_skill"},
            "evidence_refs": [{"type": "trace", "payload": "large" * 10_000}],
        },
    ).json()["ticket"]

    response = client.get(
        "/api/development-tickets?projection=summary",
        headers=_headers(),
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["projection"] == "summary"
    assert payload["items"] == [
        tickets_api._ticket_list_item(service.get_ticket(created["ticket_id"]))
    ]
    assert "evidence_refs" not in payload["items"][0]
    assert len(response.content) < 2_000


def test_development_ticket_list_excludes_platform_debt_before_limit(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    user_ticket = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Keep the user request visible",
            "kind": "feedback",
            "target_scope": {"type": "scenario", "id": "applications"},
        },
    ).json()["ticket"]
    client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Generated compatibility finding",
            "kind": "runtime_compatibility_debt",
            "target_scope": {"type": "skill", "id": "legacy_skill"},
        },
    )

    response = client.get(
        "/api/development-tickets"
        "?projection=summary"
        "&exclude_kind=runtime_compatibility_debt"
        "&limit=1",
        headers=_headers(),
    )

    assert response.status_code == 200, response.text
    assert [item["ticket_id"] for item in response.json()["items"]] == [
        user_ticket["ticket_id"]
    ]


def test_header_counts_survive_filters_and_limits_and_refresh_after_close(tmp_path, monkeypatch):
    from adaos.services import development_tickets

    service = DevelopmentTicketService(state_dir=tmp_path)
    monkeypatch.setattr(tickets_api, "_schedule_ticket_development_report_sync", lambda *args, **kwargs: None)
    client = _client(service)
    base = "/api/development-tickets"

    def create(summary, target, **extra):
        response = client.post(base + "?projection=evidence", headers=_headers(), json={
            "summary": summary, "target_scope": target, **extra,
        })
        assert response.status_code == 201, response.text
        return response.json()["ticket"]["ticket_id"]

    form = create("Edit drive file", {"type": "modal", "id": "rename_file", "scenario_id": "drive"},
                  origin_scope={"scenario_ref": "scenario:drive"})
    create("Second drive note", {"type": "application", "id": "drive"}, origin_scope={"scenario_id": "catalog"})
    create("Catalog note", {"type": "scenario", "id": "catalog"})
    create("Legacy report", {"type": "client", "id": "browser"}, metadata={"current_scenario": "legacy_app"})
    create("Platform finding", {"type": "scenario", "id": "drive"}, kind="runtime_compatibility_debt")

    classified = []
    classify = development_tickets._ticket_application_key

    def observe(ticket):
        classified.append(ticket["ticket_id"])
        return classify(ticket)

    monkeypatch.setattr(development_tickets, "_ticket_application_key", observe)
    path = base + "?projection=summary&include_application_counts=true&limit=1"
    payload = client.get(path, headers=_headers()).json()
    assert len(payload["items"]) == 1
    expected = {"drive": 2, "catalog": 1, "legacy_app": 1}
    assert payload["active_by_application"] == expected
    assert len(classified) == 4
    filtered = client.get(path + "&search=unmatched", headers=_headers()).json()
    assert filtered["items"] == []
    assert filtered["active_by_application"] == expected
    assert len(classified) == 4
    assert "active_by_application" not in client.get(base + "?projection=summary", headers=_headers()).json()

    closed = client.post(f"{base}/{form}/close", headers=_headers(), json={"reason": "refused"})
    assert closed.status_code == 200, closed.text
    assert client.get(path, headers=_headers()).json()["active_by_application"] == {"drive": 1, "catalog": 1, "legacy_app": 1}


def test_development_ticket_list_applies_target_before_limit(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    matching = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Applications feedback",
            "target_scope": {"type": "scenario", "id": "applications"},
        },
    ).json()["ticket"]
    client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Newer unrelated feedback",
            "target_scope": {"type": "scenario", "id": "builder"},
        },
    )

    response = client.get(
        "/api/development-tickets"
        "?projection=summary"
        "&target_id=applications"
        "&limit=1",
        headers=_headers(),
    )

    assert response.status_code == 200, response.text
    assert [item["ticket_id"] for item in response.json()["items"]] == [
        matching["ticket_id"]
    ]


def test_development_ticket_create_schedules_publisher_forward_without_waiting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scheduled: list[tuple[DevelopmentTicketService, str]] = []

    def schedule(
        service: DevelopmentTicketService,
        *,
        ticket_id: str | None = None,
    ) -> None:
        scheduled.append((service, str(ticket_id or "")))

    monkeypatch.setattr(
        tickets_api,
        "_schedule_ticket_development_report_sync",
        schedule,
    )
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)

    response = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Forward this feedback",
            "source": "client_feedback",
            "target_scope": {"type": "scenario", "id": "applications"},
        },
    )

    assert response.status_code == 201, response.text
    assert scheduled == [(service, response.json()["ticket"]["ticket_id"])]


def test_builder_prototype_projection_recovers_model_call_fact_from_job_id() -> None:
    projected = tickets_api._builder_prototype_context(
        {
            "context": {
                "prototype": {
                    "schema": "adaos.builder.repair_prototype_link.v1",
                    "llm_job_id": "llm.prototype",
                    "model_call_expected": False,
                }
            }
        }
    )

    assert projected["llm_job_id"] == "llm.prototype"
    assert projected["model_call_expected"] is True


def test_development_ticket_api_delegates_trial_decision_to_scoped_builder_target(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    automation = _FakeAutomationService()
    client = _client(service)
    client.app.dependency_overrides[tickets_api._get_automation_service] = lambda: automation
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Review Demo Metrics trial",
            "kind": "development_request",
            "target_scope": {"type": "skill", "id": "demo_metrics_skill", "source": "dev"},
        },
    )
    ticket_id = created.json()["ticket"]["ticket_id"]

    response = client.post(
        f"/api/development-tickets/{ticket_id}/trial/decision",
        headers=_headers(),
        json={
            "decision": "accept",
            "actor": "user:owner",
            "reason": "Checked in UI",
            "expected_candidate_id": "candidate.api",
            "expected_candidate_digest": "sha256:" + "a" * 64,
        },
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["decision"] == "accept"
    assert payload["target"] == {"object_type": "skill", "object_id": "demo_metrics_skill"}
    assert payload["detail"]["ticket"]["ticket_id"] == ticket_id


def test_ticket_detail_uses_qualified_modal_owner_for_development_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    signal = service.capture_signal(
        kind="development_request",
        summary="Open Subscription details only once",
        target_scope={
            "type": "modal",
            "id": "subscription_status_modal",
            "source": "dev",
        },
        source="client_feedback",
        owner_area="project",
        metadata={
            "builder_repair": {
                "profile": "surgical_ui",
                "target_object_type": "skill",
                "target_object_id": "subscription_status_skill",
            }
        },
    )["signal"]
    ticket = service.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="ready_for_builder",
    )["ticket"]
    observed_scope: dict = {}

    def _source_options(scope):
        observed_scope.update(scope)
        return {"status": "source_available"}

    monkeypatch.setattr(tickets_api, "development_source_options", _source_options)

    detail = tickets_api._ticket_detail(service, ticket)

    assert detail["development_source"]["status"] == "source_available"
    assert observed_scope["type"] == "skill"
    assert observed_scope["id"] == "subscription_status_skill"


def test_development_ticket_api_requalifies_builder_envelope_with_revision_guard(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Rename a Demo Metrics action",
            "kind": "development_request",
            "status": "ready_for_builder",
            "target_scope": {"type": "skill", "id": "demo_metrics_skill", "source": "dev"},
            "metadata": {
                "builder_repair": {
                    "profile": "surgical_ui",
                    "target_files": ["skills/demo_metrics_skill/missing.py"],
                }
            },
        },
    )
    ticket = created.json()["ticket"]
    payload = {
        "actor": "builder:qualifier",
        "reason": "Discovery found the focused test file.",
        "expected_updated_at": ticket["updated_at"],
        "builder_repair": {
            "profile": "surgical_ui",
            "target_files": ["skills/demo_metrics_skill/webui.json"],
            "target_refs": ["ydoc_defaults.data/demo_metrics/summary.buttons[id=open-operations]"],
            "max_changed_files": 1,
        },
    }

    response = client.post(
        f"/api/development-tickets/{ticket['ticket_id']}/builder-qualification",
        headers=_headers(),
        json=payload,
    )
    assert response.status_code == 200, response.text
    assert response.json()["ticket"]["history"][-1]["kind"] == "builder_repair_requalified"

    conflict = client.post(
        f"/api/development-tickets/{ticket['ticket_id']}/builder-qualification",
        headers=_headers(),
        json={**payload, "builder_repair": {**payload["builder_repair"], "max_changed_files": 2}},
    )
    assert conflict.status_code == 409, conflict.text


def test_development_ticket_api_creates_core_and_sdk_qualification_tickets(tmp_path: Path) -> None:
    client = _client(DevelopmentTicketService(state_dir=tmp_path))

    project = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Autonomous repair cannot proceed with current SDK docs",
            "kind": "development_request",
            "owner_area": "project",
            "component_ref": "modal:nlu_teacher_modal",
            "target_scope": {
                "type": "modal",
                "id": "nlu_teacher_modal",
                "project_ref": "project:homepoint",
                "component_ref": "modal:nlu_teacher_modal",
            },
        },
    )
    assert project.status_code == 201, project.text
    project_ticket_id = project.json()["ticket"]["ticket_id"]

    core = client.post(
        "/api/development-tickets/core-capability-requests",
        headers=_headers(),
        json={
            "summary": "Builder needs an artifact-open SDK helper",
            "component_ref": "core:sdk",
            "desired_contract": "Expose ticket artifact open/read helpers for agent workflows.",
            "impact": "blocker",
            "actor": "builder:test",
            "blocked_ticket_ids": [project_ticket_id],
            "evidence_refs": [{"type": "trace", "id": "builder.artifact.lookup"}],
        },
    )
    assert core.status_code == 201, core.text
    core_ticket = core.json()["ticket"]
    assert core_ticket["owner_area"] == "core"
    assert core_ticket["component_ref"] == "core:sdk"
    assert core.json()["blocked_tickets"][0]["status"] == "waiting_for_core"

    sdk = client.post(
        "/api/development-tickets/sdk-understanding",
        headers=_headers(),
        json={
            "kind": "sdk_unclear_definition",
            "summary": "Artifact refs are readable but not directly openable by Codex",
            "method_ref": "dev_ticket.artifact",
            "actor": "codex:test",
            "diagnosis": "sdk_example_gap",
            "project_ticket_id": project_ticket_id,
        },
    )
    assert sdk.status_code == 201, sdk.text
    assert sdk.json()["ticket"]["kind"] == "sdk_understanding"
    assert sdk.json()["ticket"]["relation_refs"][0]["ticket_id"] == project_ticket_id

    listed = client.get("/api/development-tickets?owner_area=core&component_ref=core:sdk", headers=_headers())
    assert listed.status_code == 200, listed.text
    assert [item["ticket_id"] for item in listed.json()["tickets"]] == [core_ticket["ticket_id"]]


def test_development_ticket_api_core_lifecycle_and_change_feed(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    project = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Project needs a new public SDK capability",
            "kind": "development_request",
            "target_scope": {"type": "skill", "id": "demo_metrics_skill"},
        },
    ).json()["ticket"]
    core_response = client.post(
        "/api/development-tickets/core-capability-requests",
        headers=_headers(),
        json={
            "summary": "Add the public SDK capability",
            "component_ref": "core:sdk",
            "desired_contract": "sdk.demo.capability",
            "impact": "blocker",
            "blocked_ticket_ids": [project["ticket_id"]],
            "evidence_refs": [{"type": "trace", "id": "api-core-gap"}],
        },
    )
    assert core_response.status_code == 201, core_response.text
    core_ticket_id = core_response.json()["ticket"]["ticket_id"]

    released = client.post(
        f"/api/development-tickets/{core_ticket_id}/core-lifecycle",
        headers=_headers(),
        json={
            "transition": "released",
            "actor": "core:maintainer",
            "evidence_refs": [{"type": "release", "id": "adaos@1.2.3"}],
            "release_ref": {"project_id": "adaos", "version": "1.2.3"},
            "publish_pending_actions": False,
        },
    )
    verified = client.post(
        f"/api/development-tickets/{core_ticket_id}/core-lifecycle",
        headers=_headers(),
        json={
            "transition": "verified",
            "actor": "core:evaluator",
            "evidence_refs": [{"type": "test", "id": "sdk-contract"}],
            "publish_pending_actions": False,
        },
    )
    feed = client.get(
        "/api/development-tickets/events?owner_area=core&include_snapshot=true",
        headers=_headers(),
    )

    assert released.status_code == 200, released.text
    assert verified.status_code == 200, verified.text
    assert feed.status_code == 200, feed.text
    assert feed.json()["schema"] == "adaos.dev_ticket.change_feed.v1"
    assert feed.json()["snapshot"][0]["ticket_id"] == core_ticket_id
    assert feed.json()["events"][-1]["semantic_type"] == "core_ticket.verified"
    assert service.get_ticket(project["ticket_id"])["status"] == "ready_for_builder"


def test_development_ticket_api_rejects_stale_revision(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Original wording",
            "target_scope": {"type": "skill", "id": "demo_metrics_skill"},
        },
    ).json()["ticket"]

    updated = client.patch(
        f"/api/development-tickets/{created['ticket_id']}",
        headers=_headers(),
        json={
            "summary": "Updated wording",
            "actor": "user:owner",
            "expected_revision": created["revision"],
        },
    )
    stale = client.post(
        f"/api/development-tickets/{created['ticket_id']}/comment",
        headers=_headers(),
        json={
            "body": "This was loaded before the edit",
            "actor": "builder:worker",
            "expected_revision": created["revision"],
            "assist": False,
        },
    )

    assert updated.status_code == 200, updated.text
    assert updated.json()["ticket"]["revision"] == created["revision"] + 1
    assert stale.status_code == 409, stale.text
    assert "revision conflict" in stale.json()["detail"]
    assert service.get_ticket(created["ticket_id"]).get("comments", []) == []


def test_development_ticket_change_feed_is_project_relevant_and_cursor_safe(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)

    def create(project_id: str, summary: str) -> dict:
        return client.post(
            "/api/development-tickets",
            headers=_headers(),
            json={
                "summary": summary,
                "target_scope": {
                    "type": "skill",
                    "id": f"{project_id}_skill",
                    "project_id": project_id,
                    "project_ref": f"project:{project_id}",
                },
            },
        ).json()["ticket"]

    alpha = create("alpha", "Alpha ticket")
    beta = create("beta", "Beta ticket")
    initial = client.get(
        "/api/development-tickets/events?project_id=alpha&include_snapshot=true",
        headers=_headers(),
    ).json()

    service.comment_ticket(beta["ticket_id"], body="Beta changed", actor="builder:beta")
    service.comment_ticket(alpha["ticket_id"], body="Alpha changed", actor="builder:alpha")
    changed = client.get(
        f"/api/development-tickets/events?project_id=alpha&after={initial['cursor']}",
        headers=_headers(),
    ).json()

    assert [item["ticket_id"] for item in initial["snapshot"]] == [alpha["ticket_id"]]
    assert {item["ticket_id"] for item in changed["events"]} == {alpha["ticket_id"]}
    assert changed["scanned_event_count"] == 2
    assert changed["matched_event_count"] == 1
    assert changed["cursor"] != initial["cursor"]


def test_core_backlog_ranks_and_filters_affected_projects(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    project = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={
            "summary": "Project is blocked by missing SDK method",
            "target_scope": {
                "type": "skill",
                "id": "demo_metrics_skill",
                "project_id": "demo_metrics",
                "project_ref": "project:demo_metrics",
                "subnet_id": "subnet:local",
            },
        },
    ).json()["ticket"]
    blocker = client.post(
        "/api/development-tickets/core-capability-requests",
        headers=_headers(),
        json={
            "summary": "Expose a typed metrics query",
            "component_ref": "core:sdk",
            "desired_contract": "sdk.metrics.query",
            "impact": "blocker",
            "blocked_ticket_ids": [project["ticket_id"]],
            "metadata": {"release_target": {"version": "1.4"}},
        },
    )
    client.post(
        "/api/development-tickets/core-capability-requests",
        headers=_headers(),
        json={
            "summary": "Make metrics query faster",
            "component_ref": "core:sdk",
            "desired_contract": "sdk.metrics.query.batch",
            "impact": "speed",
        },
    )
    backlog = client.get(
        "/api/development-tickets/core-backlog?affected_project_id=demo_metrics&release_target=1.4",
        headers=_headers(),
    )

    assert blocker.status_code == 201, blocker.text
    assert backlog.status_code == 200, backlog.text
    assert [item["ticket_id"] for item in backlog.json()["items"]] == [
        blocker.json()["ticket"]["ticket_id"]
    ]
    item = backlog.json()["items"][0]
    assert item["impact"] == "blocker"
    assert item["affected_project_ids"] == ["demo_metrics"]
    assert item["affected_subnet_ids"] == ["subnet:local"]
    assert item["priority_score"] >= 125


def test_external_issue_projection_is_redacted_and_human_approved(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    created = client.post(
        "/api/development-tickets/core-capability-requests",
        headers=_headers(),
        json={
            "summary": "SDK fails at C:\\Users\\Dmitry\\private\\state.json",
            "component_ref": "core:sdk",
            "desired_contract": "sdk.metrics.query without access_token=secret-value",
            "impact": "contract_gap",
            "motivation": "Bearer rmcp_private_token must never leave the subnet",
            "observed_limitation": "See /home/adaos/private/runtime.log",
            "evidence_refs": [
                {"type": "screenshot", "artifact_id": "private-shot"},
                {"type": "trace", "id": "private-trace"},
                {"type": "release", "version": "1.3.0", "digest": "sha256:public"},
            ],
        },
    ).json()["ticket"]
    prepared = client.post(
        f"/api/development-tickets/{created['ticket_id']}/external-drafts",
        headers=_headers(),
        json={
            "actor": "builder:worker",
            "policy_mode": "public_upstream_issue",
            "provider": "github",
            "repository": "inimatic/adaos",
            "visibility": "public",
            "expected_revision": created["revision"],
        },
    )
    assert prepared.status_code == 200, prepared.text
    payload = prepared.json()
    draft = payload["draft"]
    serialized = json.dumps(draft, ensure_ascii=False)
    assert "Dmitry" not in serialized
    assert "rmcp_private_token" not in serialized
    assert "/home/adaos" not in serialized
    assert draft["issue_id"] is None
    assert draft["status"] == "awaiting_approval"
    assert draft["redaction"]["excluded_evidence_types"] == ["screenshot", "trace"]
    assert draft["draft"]["safe_evidence_refs"] == [
        {"type": "release", "version": "1.3.0", "digest": "sha256:public"}
    ]

    denied = client.post(
        f"/api/development-tickets/{created['ticket_id']}/external-drafts/{draft['external_ref_id']}/approve",
        headers=_headers(),
        json={"actor": "builder:worker", "expected_revision": payload["ticket"]["revision"]},
    )
    approved = client.post(
        f"/api/development-tickets/{created['ticket_id']}/external-drafts/{draft['external_ref_id']}/approve",
        headers=_headers(),
        json={"actor": "user:owner", "expected_revision": payload["ticket"]["revision"]},
    )

    assert denied.status_code == 400, denied.text
    assert approved.status_code == 200, approved.text
    assert approved.json()["draft"]["status"] == "approved_for_export"
    assert approved.json()["draft"]["issue_id"] is None


def test_existing_external_issue_can_be_linked_without_becoming_authoritative(tmp_path: Path) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    client = _client(service)
    created = client.post(
        "/api/development-tickets",
        headers=_headers(),
        json={"summary": "Link an existing private issue"},
    ).json()["ticket"]
    linked = client.post(
        f"/api/development-tickets/{created['ticket_id']}/external-links",
        headers=_headers(),
        json={
            "provider": "github",
            "repository": "inimatic/private",
            "issue_id": "42",
            "actor": "user:owner",
            "privacy": "private",
            "sync_mode": "link_only",
            "expected_revision": created["revision"],
        },
    )

    assert linked.status_code == 200, linked.text
    ref = linked.json()["external_ref"]
    assert ref["issue_id"] == "42"
    assert ref["sync_mode"] == "link_only"
    assert linked.json()["ticket"]["status"] == created["status"]


def test_report_sync_retries_unlinked_feedback_and_coalesces_polling(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    service = DevelopmentTicketService(state_dir=tmp_path)
    signal = service.capture_signal(
        kind="feedback_note",
        summary="Publisher should receive this ticket",
        owner_scope={"type": "workspace", "id": "local"},
        origin_scope={"type": "ui", "surface": "application"},
        target_scope={"type": "application", "id": "mail_focus_reader"},
        source="client_feedback",
    )["signal"]
    ticket = service.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        source="client_feedback",
    )["ticket"]

    class _Reports:
        def __init__(self) -> None:
            self.flushes = 0
            self.receives = 0
            self.application_reads = []
            self.application_store = self

        def application_definitions_for_identities(self, identities):
            self.application_reads.append(set(identities))
            return ()

        def flush_outbox(self, *, limit: int) -> None:
            self.flushes += limit

        def receive(self, *, limit: int) -> None:
            self.receives += limit

        def public_status(self, report_id: str):
            return None

    reports = _Reports()
    monkeypatch.setattr(tickets_api, "_REPORT_SYNC_NEXT_AT", 0.0)
    monkeypatch.setattr(
        "adaos.services.applications.get_development_report_service",
        lambda: reports,
    )

    tickets_api._sync_ticket_development_reports(service)
    tickets_api._sync_ticket_development_reports(service)

    assert service.get_ticket(ticket["ticket_id"])["source"] == "client_feedback"
    assert reports.flushes == 50
    assert reports.receives == 50
    assert reports.application_reads == [{"mail_focus_reader"}]


def test_report_forwarding_reads_one_scope_and_keeps_ambiguous_feedback_local() -> None:
    shared = {
        "mail": {
            "source": "client_feedback", "summary": "Mail feedback",
            "target_scope": {"type": "scenario", "id": "reader"},
        },
        "ambiguous": {
            "source": "ui_feedback", "summary": "Shared project feedback",
            "target_scope": {"type": "project", "id": "shared"},
        },
    }
    candidates = [
        SimpleNamespace(application_id="mail", legacy_project_id="mail", slug="mail",
                        publisher_ref="subnet:publisher", entrypoints=({"presentation_ref": "scenario:Reader"},)),
        SimpleNamespace(application_id="one", legacy_project_id="shared", slug="one",
                        publisher_ref="subnet:publisher", entrypoints=()),
        SimpleNamespace(application_id="two", legacy_project_id="shared", slug="two",
                        publisher_ref="subnet:other", entrypoints=()),
    ]
    reads = []
    sent = []
    linked = []

    def observe(identities):
        reads.append(set(identities))
        return candidates

    def create(**payload):
        sent.append((payload["application_id"], payload["idempotency_key"]))
        return {"report": {"report_id": "pending"}}

    reports = SimpleNamespace(
        subnet_ref="subnet:local",
        application_store=SimpleNamespace(application_definitions_for_identities=observe),
        create_report=create,
    )
    service = SimpleNamespace(get_ticket=shared.get, link_development_report=lambda ticket_id, **_: linked.append(ticket_id))
    tickets_api._forward_ticket_development_reports(((ticket_id, service) for ticket_id in shared), reports=reports)

    assert reads == [{"reader", "shared"}]
    assert sent == [("mail", "dev-ticket:mail")]
    assert linked == ["mail"]


def test_application_tokens_include_nested_scenario_identity() -> None:
    tokens = tickets_api._development_ticket_application_tokens(
        {
            "target_scope": {
                "type": "modal",
                "id": "message-editor",
                "scenario_ref": "scenario:mail_focus_reader",
            },
            "origin_scope": {"application_id": "adaos_drive"},
        }
    )

    assert tokens == {"message-editor", "mail_focus_reader", "adaos_drive"}


def test_ticket_application_resolution_prefers_primary_modal_over_ambient_scenario() -> None:
    applications = [
        SimpleNamespace(
            application_id="adaos_drive",
            legacy_project_id="adaos_drive",
            slug="adaos-drive",
            entrypoints=(),
        ),
        SimpleNamespace(
            application_id="web_desktop",
            legacy_project_id="web_desktop",
            slug="management",
            entrypoints=(),
        ),
    ]

    resolved = tickets_api._resolve_ticket_application(
        {
            "target_scope": {
                "type": "modal",
                "id": "adaos_drive",
                "scenario_id": "web_desktop",
            }
        },
        applications,
    )

    assert resolved is applications[0]


def test_ticket_application_resolution_remains_fail_closed_on_equal_evidence() -> None:
    applications = [
        SimpleNamespace(
            application_id="app_one",
            legacy_project_id="shared",
            slug="one",
            entrypoints=(),
        ),
        SimpleNamespace(
            application_id="app_two",
            legacy_project_id="shared",
            slug="two",
            entrypoints=(),
        ),
    ]

    assert (
        tickets_api._resolve_ticket_application(
            {"target_scope": {"type": "project", "id": "shared"}},
            applications,
        )
        is None
    )
