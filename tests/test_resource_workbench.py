from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from adaos.apps.api import resources as resources_api
from adaos.services.development_tickets import DevelopmentTicketService
from adaos.services.resources import ResourceAccessDenied, ResourceConflict, ResourceWorkbenchService


def _client(service: ResourceWorkbenchService) -> TestClient:
    app = FastAPI()
    app.include_router(resources_api.router, prefix="/api/resources")
    app.dependency_overrides[resources_api._get_service] = lambda: service
    return TestClient(app)


def _headers() -> dict[str, str]:
    return {"X-AdaOS-Token": "dev-local-token"}


def test_addressed_builtin_query_does_not_read_any_mutable_provider_catalog(tmp_path, monkeypatch):
    from adaos.services.resources.local import LocalCrudResourceService
    from adaos.services.resources.prototype import PrototypeResourceService
    def forbidden(*_args):
        pytest.fail("immutable addressed definition enumerated unrelated provider state")
    monkeypatch.setattr(LocalCrudResourceService, "_read_registry", forbidden)
    monkeypatch.setattr(PrototypeResourceService, "_read_registry", forbidden)
    service = ResourceWorkbenchService(state_dir=tmp_path)
    definition = service.definition("demo.metric")
    assert definition["resource_type"] == "demo.metric"
    result = service.query({"resource_type": "demo.metric", "limit": 1})
    assert result["count"] == 1 and result["definition"] == definition
    definition["title"] = "consumer mutation"
    assert service.definition("demo.metric")["title"] != definition["title"]


@pytest.mark.parametrize("provider", ["local", "prototype"])
def test_resource_queries_bound_unsorted_work_and_keep_provider_ordering(tmp_path, monkeypatch, provider):
    from adaos.services.resources import LocalCrudResourceService, PrototypeResourceService, search_scope

    if provider == "local":
        from test_local_resource_workbench import _bundle
        owner = LocalCrudResourceService(state_dir=tmp_path)
    else:
        from test_prototype_resource_workbench import _bundle
        owner = PrototypeResourceService(state_dir=tmp_path)

    bundle = _bundle()
    records = []
    for index in range(20):
        title = f"Rank {19 - index:02d}"
        if index in {1, 10, 18}:
            title += " picked"
        record = {"id": f"item-{index:02d}", "title": title, "status": "done" if index % 4 == 2 else "planned",
                  "revision": 1}
        if provider == "prototype":
            record["priority"] = "medium"
        records.append(record)
    if provider == "local":
        bundle["seed"] = records
    else:
        bundle["data_definition"]["seed"] = records
    owner.materialize(bundle)
    resource_type = bundle["resource_definition"]["resource_type"]
    original_filter, original_search = owner._filter_matches, search_scope.search_text
    filtered, searched = [], []

    def filter_record(record, key, expected):
        filtered.append(record["id"])
        return original_filter(record, key, expected)

    def search_record(record, fields=None):
        searched.append(record["id"])
        return original_search(record, fields)

    monkeypatch.setattr(type(owner), "_filter_matches", staticmethod(filter_record))
    monkeypatch.setattr(search_scope, "search_text", search_record)
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    request = {"resource_type": resource_type, "filters": {"status": "done"}, "limit": 2}
    assert workbench.query(request)["items"] == [records[2], records[6]]
    assert filtered == [record["id"] for record in records[:7]]
    assert searched == []

    filtered.clear()
    assert workbench.query({**request, "sort": ["title"]})["items"] == [records[18], records[14]]
    assert filtered == [record["id"] for record in records]
    assert searched == []

    filtered.clear()
    assert workbench.query({**request, "search": "picked", "search_fields": ["title"], "limit": 1})["items"] == [records[10]]
    assert filtered == [record["id"] for record in records[:11]]
    assert searched == [records[index]["id"] for index in (2, 6, 10)]
    assert owner.query(resource_type, filters={}, search="", sort=None, limit=-1) == records[:-1]


def test_resource_declaration_limit_reports_constraint_without_logging_records():
    import traceback
    from adaos.services.resources.schema import validate_resource_declaration

    marker = "PRIVATE-RESOURCE-RECORD-VALUE"
    value = {"schema": "adaos.resource.local_crud.v1", "owner_ref": "skill:fixture", "resource_definition": {},
             "seed": [{"title": marker}] * 1001}
    with pytest.raises(ValueError) as error:
        validate_resource_declaration("resource.local_crud.v1.schema.json", value, label="local resource declaration")
    message = str(error.value)
    assert marker not in message
    assert marker not in "".join(traceback.format_exception(error.value))
    assert "seed" in message and "1000" in message


def test_resource_query_validation_keeps_caller_values_out_of_its_error(tmp_path):
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    marker = "PRIVATE-QUERY-NONINTEGER-LIMIT"
    with pytest.raises(ValueError) as error:
        workbench.query({"resource_type": "demo.metric", "limit": marker})
    assert marker not in str(error.value)
    assert "limit" in str(error.value) and "type" in str(error.value)


def test_resource_trace_preserves_request_shape_without_business_values(tmp_path):
    from adaos.services.resources.storage import ResourceStorage

    service = ResourceWorkbenchService(state_dir=tmp_path)
    resource = "demo.metric_note"
    private = "CONTROLLED-SYNTHETIC-PRIVATE-VALUE"
    query = service.query({"resource_type": resource, "filters": {"metric_id": private}, "search": private, "limit": 4})
    operation = service.operate({"resource_type": resource, "operation_id": "create", "idempotency_key": private,
                                 "payload": {"metric_id": "fixture", "title": private, "body": private},
                                 "context": {"source": private}})
    assert operation["result"]["record"]["title"] == private
    assert private not in json.dumps([query["trace"], operation["trace"], service.traces()])
    assert query["trace"]["request"]["limit"] == 4
    assert query["trace"]["request"]["filter_fields"] == ["metric_id"]
    assert operation["trace"]["request"]["payload_fields"] == ["body", "metric_id", "title"]

    journal = ResourceStorage(service.root)
    assert private.encode("utf-8") not in journal.path.read_bytes()
    previous_trace = {**query["trace"], "request": {**query["trace"]["request"], "search": private, "filters": {"metric_id": private}}}
    journal.append("traces", previous_trace)
    assert private not in json.dumps(service.traces(limit=1))


def test_trace_append_preserves_existing_journal_retention_and_utf8(tmp_path: Path) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)
    trace = {
        "schema": "adaos.resource.trace.v1", "trace_id": "old", "resource_type": "demo.metric",
        "semantic_type": "query", "status": "ready", "started_at": "2026-09-12T00:00:00Z",
    }
    history = [{**trace, "trace_id": str(index)} for index in range(1000)]
    service.trace_path.parent.mkdir(parents=True, exist_ok=True)
    service.trace_path.write_text(json.dumps({"schema": "adaos.resource.traces.v1", "items": history}), encoding="utf-8")
    original = service.trace_path.read_bytes()
    title = "\u041e\u0441\u043c\u043e\u0442\u0440"
    appended = {**trace, "trace_id": "new", "result": {"title": title}}
    service._append_trace(appended)
    assert service.trace_path.read_bytes() == original
    assert service._read_trace_state()["items"] == [*history[1:], appended]
    from adaos.services.resources.storage import ResourceStorage
    assert title.encode("utf-8") in ResourceStorage(service.root).path.read_bytes()
    assert ResourceWorkbenchService(state_dir=tmp_path).traces(limit=1)[0] == appended


def test_resource_trace_writer_reuses_one_connection_across_workers(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import sqlite3

    from adaos.services.resources.storage import ResourceStorage, close_cached_resource_trace_writer

    store = ResourceStorage(tmp_path / "resources")
    store.append("traces", {"trace_id": "initial"})
    opens = []
    open_normally = ResourceStorage._open

    def observe_open(self, *, shareable=False):
        connection = open_normally(self, shareable=shareable)
        if self.path == store.path and shareable:
            opens.append(connection)
        return connection

    monkeypatch.setattr(ResourceStorage, "_open", observe_open)
    try:
        store.append("traces", {"trace_id": "current"}, reuse_writer=True)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pool.submit(ResourceStorage(store.root).append, "traces", {"trace_id": "next"},
                        reuse_writer=True).result(timeout=10)
        assert len(opens) == 1
        assert store.journal("traces") == [{"trace_id": value} for value in ("initial", "current", "next")]
        close_cached_resource_trace_writer()
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            opens[0].execute("SELECT 1")
        store.append("traces", {"trace_id": "reopened"}, reuse_writer=True)
        assert len(opens) == 2 and store.journal("traces")[-1] == {"trace_id": "reopened"}
    finally:
        close_cached_resource_trace_writer()


def test_resource_trace_writer_retires_failed_and_inflight_connections(tmp_path):
    import sqlite3

    from adaos.services.resources.storage import ResourceStorage, close_cached_resource_trace_writer

    store = ResourceStorage(tmp_path / "resources")
    store.append("traces", {"trace_id": "original"})
    try:
        with pytest.raises(RuntimeError, match="rollback fixture"), store._trace_writer() as failed, failed:
            failed.execute("INSERT INTO resource_journal (stream, body) VALUES (?, ?)",
                           ("traces", json.dumps({"trace_id": "aborted"})))
            raise RuntimeError("rollback fixture")
        assert store.journal("traces") == [{"trace_id": "original"}]
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            failed.execute("SELECT 1")
        with store._trace_writer() as inflight:
            close_cached_resource_trace_writer()
            assert inflight.execute("SELECT 1").fetchone() == (1,)
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            inflight.execute("SELECT 1")
        store.append("traces", {"trace_id": "recovered"}, reuse_writer=True)
        assert store.journal("traces") == [{"trace_id": "original"}, {"trace_id": "recovered"}]
    finally:
        close_cached_resource_trace_writer()


def test_resource_trace_reuses_writer_only_for_native_core_state(tmp_path, monkeypatch):
    from adaos.services.resources import workbench
    from adaos.services.resources.storage import ResourceStorage

    authority = tmp_path / "core"
    active = authority
    seen = []
    append_normally = ResourceStorage.append

    def observe_append(self, stream, payload, *, legacy_path=None, reuse_writer=False):
        seen.append((self.root.parent, reuse_writer))
        return append_normally(self, stream, payload, legacy_path=legacy_path)

    monkeypatch.setattr(workbench, "current_state_dir", lambda: active)
    monkeypatch.setattr(workbench, "current_authority_state_dir", lambda: authority)
    monkeypatch.setattr(ResourceStorage, "append", observe_append)
    assert ResourceWorkbenchService().query({"resource_type": "demo.metric", "limit": 1})["ok"]
    active = tmp_path / "isolated-trial"
    assert ResourceWorkbenchService().query({"resource_type": "demo.metric", "limit": 1})["ok"]
    assert ResourceWorkbenchService(state_dir=authority).query({"resource_type": "demo.metric", "limit": 1})["ok"]
    assert seen == [(authority, True), (active, False), (authority, False)]


def test_zero_limit_trace_and_event_reads_do_not_touch_owner_state(tmp_path, monkeypatch):
    from adaos.services.resources.storage import ResourceStorage
    def forbidden(*_args, **_kwargs):
        pytest.fail("a zero limit must not hydrate journal state")
    monkeypatch.setattr(ResourceStorage, "_connect", forbidden)
    monkeypatch.setattr(ResourceWorkbenchService, "_read_event_state", forbidden)
    service = ResourceWorkbenchService(state_dir=tmp_path)
    assert service.traces(limit=0) == []
    assert service.events(limit=0) == []


def test_resource_definitions_validate_and_include_dev_tickets_and_demo_metrics(tmp_path: Path) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)
    schema_path = Path(__file__).parents[1] / "src" / "adaos" / "abi" / "resource.definition.v1.schema.json"
    schema = schema_path.read_text(encoding="utf-8")
    validator = Draft202012Validator(__import__("json").loads(schema))

    definitions = service.definitions()
    resource_types = {item["resource_type"] for item in definitions}
    dev_ticket = next(item for item in definitions if item["resource_type"] == "adaos.dev.ticket")

    assert {
        "adaos.dev.ticket",
        "adaos.development.feedback",
        "demo.metric",
        "demo.metric_note",
        "demo.metric_event",
        "adaos.context.capsule",
        "adaos.context.relationship",
        "adaos.context.subject_binding",
        "adaos.context.plan",
        "adaos.context.memory_candidate",
        "adaos.agent.context_receipt",
    } <= resource_types
    assert {"owner_area", "component_ref"} <= set(dev_ticket["query"]["filters"])
    assert {"core_request", "core_transition", "sdk_understanding"} <= {
        item["id"] for item in dev_ticket["operations"]
    }
    for definition in definitions:
        validator.validate(definition)
        assert definition["i18n"]["default_locale"] == "en"
        assert "access" in definition
        assert "privacy" in definition


def test_resource_query_does_not_advertise_or_ignore_cursor_pagination(tmp_path: Path) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)

    assert all(definition["query"]["cursor"] is False for definition in service.definitions())
    assert all(definition["query"]["include"] == [] for definition in service.definitions())
    assert all(definition["query"]["sort"] == [] for definition in service.definitions())
    with pytest.raises(ValueError, match="unsupported resource query fields: cursor"):
        service.query({"resource_type": "demo.metric", "cursor": "next-page"})

    trace = service.traces(limit=1)[0]
    assert trace["status"] == "unsupported_query"
    assert trace["readiness"]["unsupported_fields"] == ["cursor"]


def test_resource_query_defaults_to_a_bounded_limit(tmp_path: Path) -> None:
    result = ResourceWorkbenchService(state_dir=tmp_path).query(
        {"resource_type": "demo.metric"}
    )

    assert result["trace"]["request"]["limit"] == 200


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("relation_filters", {"parent": "record:one"}),
        ("include", ["history"]),
        ("relevance_context", {"scenario_ref": "scenario:one"}),
        ("locale", "ru"),
        ("search_fields", ["title"]),
        ("sort", ["id"]),
    ],
)
def test_resource_query_rejects_ignored_extensions(
    tmp_path: Path, field: str, value: object
) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)
    with pytest.raises(ValueError, match=f"unsupported resource query fields: {field}"):
        service.query({"resource_type": "demo.metric", field: value})

    trace = service.traces(limit=1)[0]
    assert trace["status"] == "unsupported_query"
    assert trace["readiness"]["unsupported_fields"] == [field]


def test_resource_workbench_exposes_development_feedback_triage(tmp_path: Path) -> None:
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    created = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.development.feedback",
            "operation_id": "capture",
            "payload": {
                "source": "codex",
                "category": "inefficient_contract",
                "summary": "The SDK contract requires repeated full snapshots for a narrow query.",
                "impact": ["efficiency", "generalization"],
                "target_refs": ["sdk:resources.query", "core:resource_query"],
                "classification": {
                    "application_trace": {
                        "schema": "adaos.development.application_trace.v1",
                        "contract_ref": "sdk:resources.query",
                        "operation_id": "resources.query",
                        "input_summary": "One redacted metric filter.",
                        "expected_behavior": "Return one metric projection.",
                        "observed_behavior": "Returned the full snapshot.",
                        "validation_result": "failed",
                        "trace_refs": [],
                    }
                },
            },
            "actor": {"id": "codex:test", "role": "builder"},
        }
    )
    feedback = created["result"]["record"]
    queried = workbench.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "adaos.development.feedback",
            "filters": {
                "category": "inefficient_contract",
                "contract_ref": "sdk:resources.query",
                "operation_id": "resources.query",
            },
            "search": "full snapshots",
            "actor": {"id": "human:test", "role": "owner"},
        }
    )
    assert [item["feedback_id"] for item in queried["items"]] == [feedback["feedback_id"]]

    preview = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.development.feedback",
            "operation_id": "qualification_preview",
            "record_id": feedback["feedback_id"],
            "actor": {"id": "codex:test", "role": "builder"},
        }
    )
    assert preview["result"]["record"]["recommended"]["owner_route"] == (
        "sdk_implementation"
    )
    qualified = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.development.feedback",
            "operation_id": "qualify",
            "record_id": feedback["feedback_id"],
            "expected_revision": feedback["revision"],
            "payload": {
                "owner_route": "sdk_implementation",
                "promotion_route": "core",
                "owner_ref": "core:resource_query",
                "rationale": "The query contract needs a bounded core capability.",
            },
            "actor": {"id": "human:test", "role": "owner"},
        }
    )
    feedback = qualified["result"]["record"]

    accepted = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.development.feedback",
            "operation_id": "accept",
            "record_id": feedback["feedback_id"],
            "expected_revision": feedback["revision"],
            "payload": {"reason": "Useful SDK product feedback"},
            "actor": {"id": "human:test", "role": "owner"},
        }
    )
    assert accepted["result"]["record"]["status"] == "accepted"


def test_resource_workbench_queries_and_operates_dev_ticket_lifecycle(tmp_path: Path) -> None:
    tickets = DevelopmentTicketService(state_dir=tmp_path)
    workbench = ResourceWorkbenchService(state_dir=tmp_path, ticket_service=tickets)

    created = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "create",
            "payload": {
                "kind": "review_debt",
                "summary": "Check modal action order",
                "target_scope": {
                    "type": "modal",
                    "id": "media_center_player",
                    "project_ref": "project:media_center",
                    "scenario_ref": "scenario:media_center",
                    "skill_ref": "skill:media_center",
                },
            },
            "actor": {"id": "codex:test", "role": "owner"},
        }
    )
    ticket_id = created["result"]["ticket"]["ticket_id"]

    listed = workbench.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "adaos.dev.ticket",
            "filters": {"status_group": "open", "project_id": "project:media_center"},
            "search": "action order",
            "actor": {"id": "codex:test", "role": "owner"},
        }
    )
    assert [item["ticket_id"] for item in listed["items"]] == [ticket_id]
    assert listed["trace"]["result"]["count"] == 1

    empty_page = workbench.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "adaos.dev.ticket",
            "filters": {"status_group": "open", "project_id": "project:media_center"},
            "limit": 0,
            "actor": {"id": "codex:test", "role": "owner"},
        }
    )
    assert empty_page["items"] == []
    assert empty_page["count"] == 0

    workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "claim",
            "record_id": ticket_id,
            "payload": {"owner": "codex"},
            "actor": {"id": "codex:test", "role": "owner"},
        }
    )
    resolved = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "resolve",
            "record_id": ticket_id,
            "evidence_refs": [{"type": "test", "id": "tests/test_resource_workbench.py", "status": "passed"}],
            "actor": {"id": "builder:test", "role": "owner"},
        }
    )
    assert resolved["result"]["ticket"]["status"] == "resolved"

    verified = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "verify",
            "record_id": ticket_id,
            "evidence_refs": [{"type": "runtime_guard", "id": "manual_acceptance", "status": "passed"}],
            "actor": {"id": "human:test", "role": "owner"},
        }
    )
    assert verified["result"]["ticket"]["status"] == "verified"


def test_resource_workbench_core_and_sdk_ticket_routes(tmp_path: Path) -> None:
    tickets = DevelopmentTicketService(state_dir=tmp_path)
    workbench = ResourceWorkbenchService(state_dir=tmp_path, ticket_service=tickets)

    project = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "create",
            "payload": {
                "kind": "development_request",
                "summary": "Builder needs a clearer artifact contract",
                "owner_area": "project",
                "component_ref": "scenario:demo.modal:ticket",
                "target_scope": {
                    "type": "scenario",
                    "id": "demo",
                    "component_ref": "scenario:demo.modal:ticket",
                },
            },
            "actor": {"id": "codex:test", "role": "owner"},
        }
    )
    project_ticket_id = project["result"]["ticket"]["ticket_id"]

    core = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "core_request",
            "record_id": project_ticket_id,
            "payload": {
                "summary": "Expose ticket artifact helpers",
                "component_ref": "core:sdk",
                "desired_contract": "Provide typed Dev Ticket artifact open/read helper methods.",
                "impact": "blocker",
            },
            "evidence_refs": [{"type": "trace", "id": "artifact.helper.missing"}],
            "actor": {"id": "builder:test", "role": "owner"},
        }
    )
    assert core["result"]["ticket"]["owner_area"] == "core"
    assert core["result"]["blocked_tickets"][0]["status"] == "waiting_for_core"

    core_ticket_id = core["result"]["ticket"]["ticket_id"]
    released = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "core_transition",
            "record_id": core_ticket_id,
            "payload": {
                "transition": "released",
                "release_ref": {"project_id": "adaos", "version": "1.2.3"},
                "publish_pending_actions": False,
            },
            "evidence_refs": [{"type": "release", "id": "adaos@1.2.3"}],
            "actor": {"id": "core:maintainer", "role": "owner"},
        }
    )
    verified_core = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "core_transition",
            "record_id": core_ticket_id,
            "payload": {"transition": "verified", "publish_pending_actions": False},
            "evidence_refs": [{"type": "test", "id": "core-contract"}],
            "actor": {"id": "core:evaluator", "role": "owner"},
        }
    )
    assert released["result"]["ticket"]["status"] == "resolved"
    assert verified_core["result"]["ticket"]["status"] == "verified"
    assert tickets.get_ticket(project_ticket_id)["status"] == "ready_for_builder"

    sdk = workbench.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.dev.ticket",
            "operation_id": "sdk_understanding",
            "record_id": project_ticket_id,
            "payload": {
                "kind": "sdk_unclear_definition",
                "summary": "Artifact helper behavior is unclear",
                "method_ref": "dev_ticket.artifact",
                "diagnosis": "sdk_doc_ambiguity",
            },
            "actor": {"id": "builder:test", "role": "owner"},
        }
    )
    assert sdk["result"]["ticket"]["owner_area"] == "sdk"

    listed = workbench.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "adaos.dev.ticket",
            "filters": {"owner_area": "core", "component_ref": "core:sdk"},
            "actor": {"id": "codex:test", "role": "owner"},
        }
    )
    assert [item["ticket_id"] for item in listed["items"]] == [core["result"]["ticket"]["ticket_id"]]


def test_resource_workbench_demo_metric_note_crud_validation_roles_and_traces(tmp_path: Path) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)

    with __import__("pytest").raises(ResourceAccessDenied):
        service.operate(
            {
                "schema": "adaos.resource.operation.v1",
                "resource_type": "demo.metric_note",
                "operation_id": "create",
                "payload": {"metric_id": "cpu", "title": "Guest write"},
                "actor": {"id": "guest:test", "role": "guest"},
            }
        )

    with __import__("pytest").raises(ValueError, match="title"):
        service.operate(
            {
                "schema": "adaos.resource.operation.v1",
                "resource_type": "demo.metric_note",
                "operation_id": "create",
                "payload": {"metric_id": "cpu", "title": ""},
                "actor": {"id": "owner:test", "role": "owner"},
            }
        )

    created = service.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "demo.metric_note",
            "operation_id": "create",
            "payload": {"metric_id": "memory", "title": "Check memory pressure", "body": "demo"},
            "actor": {"id": "owner:test", "role": "owner"},
        }
    )
    note = created["result"]["record"]

    with __import__("pytest").raises(ResourceConflict):
        service.operate(
            {
                "schema": "adaos.resource.operation.v1",
                "resource_type": "demo.metric_note",
                "operation_id": "update",
                "record_id": note["id"],
                "expected_revision": 0,
                "payload": {"title": "stale"},
                "actor": {"id": "owner:test", "role": "owner"},
            }
        )

    updated = service.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "demo.metric_note",
            "operation_id": "update",
            "record_id": note["id"],
            "expected_revision": note["revision"],
            "payload": {"title": "Memory pressure acknowledged"},
            "actor": {"id": "owner:test", "role": "owner"},
        }
    )

    assert updated["result"]["record"]["revision"] == 2
    assert service.traces(resource_type="demo.metric_note")
    assert service.events(resource_type="demo.metric_note")


def test_resource_workbench_context_inspector_resources(tmp_path: Path) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)
    created = service.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "adaos.context.capsule",
            "operation_id": "create",
            "payload": {
                "kind": "project",
                "subject_refs": ["project:demo"],
                "authority_ref": "project:demo",
                "trust_class": "accepted",
                "summary": "Demo project context",
                "bind": True,
            },
            "actor": {"id": "builder:test", "role": "builder"},
        }
    )
    capsule = created["result"]["record"]
    listed = service.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "adaos.context.capsule",
            "filters": {"subject_ref": "project:demo", "trust_class": "accepted"},
            "search": "demo",
            "actor": {"id": "builder:test", "role": "builder"},
        }
    )
    bindings = service.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "adaos.context.subject_binding",
            "filters": {"subject_ref": "project:demo"},
            "actor": {"id": "builder:test", "role": "builder"},
        }
    )
    assert [item["capsule_id"] for item in listed["items"]] == [capsule["capsule_id"]]
    assert bindings["items"][0]["capsule_id"] == capsule["capsule_id"]


def test_resource_api_query_and_operation(tmp_path: Path) -> None:
    service = ResourceWorkbenchService(state_dir=tmp_path)
    client = _client(service)

    definitions = client.get("/api/resources/definitions", headers=_headers())
    assert definitions.status_code == 200
    assert any(item["resource_type"] == "demo.metric_note" for item in definitions.json()["items"])

    created = client.post(
        "/api/resources/operate",
        headers=_headers(),
        json={
            "resource_type": "demo.metric_note",
            "operation_id": "create",
            "payload": {"metric_id": "queue", "title": "Queue is stable"},
            "actor": {"id": "owner:test", "role": "owner"},
        },
    )
    assert created.status_code == 200, created.text

    queried = client.post(
        "/api/resources/query",
        headers=_headers(),
        json={
            "resource_type": "demo.metric_note",
            "filters": {"metric_id": "queue"},
            "search": "stable",
            "actor": {"id": "owner:test", "role": "owner"},
        },
    )
    assert queried.status_code == 200, queried.text
    assert queried.json()["count"] == 1

    unsupported = client.post(
        "/api/resources/query",
        headers=_headers(),
        json={"resource_type": "demo.metric_note", "filters": {"unknown": "x"}},
    )
    assert unsupported.status_code == 400


def test_resource_api_uses_verified_caller_for_query_and_operation_audit(
    tmp_path: Path, monkeypatch,
) -> None:
    monkeypatch.setattr(
        "adaos.services.personalization_runtime.current_user_id",
        lambda: "verified",
    )
    service = ResourceWorkbenchService(state_dir=tmp_path)
    client = _client(service)

    queried = client.post(
        "/api/resources/query",
        headers=_headers(),
        json={
            "resource_type": "demo.metric_note",
            "actor": {"id": "forged:actor", "role": "guest"},
            "subject": {"id": "forged:subject"},
        },
    )
    assert queried.status_code == 200, queried.text
    query_trace = service.traces(resource_type="demo.metric_note", limit=1)[0]
    assert query_trace["actor"] == {"id": "user:verified", "role": "owner"}
    assert query_trace["subject"] == {"id": "user:verified", "kind": "user"}
    assert query_trace["request"]["actor"] == query_trace["actor"]
    assert query_trace["access_decision"]["profile"] == "verified_node_owner"
    assert query_trace["access_decision"]["capability_admission"] == "node_owner"

    operated = client.post(
        "/api/resources/operate",
        headers=_headers(),
        json={
            "resource_type": "demo.metric_note",
            "operation_id": "create",
            "payload": {"metric_id": "identity", "title": "Verified actor"},
            "actor": {"id": "forged:actor", "role": "guest"},
            "subject": {"id": "forged:subject"},
        },
    )
    assert operated.status_code == 200, operated.text
    operation_trace = service.traces(resource_type="demo.metric_note", limit=1)[0]
    assert operation_trace["actor"] == {"id": "user:verified", "role": "owner"}
    assert operation_trace["subject"] == {"id": "user:verified", "kind": "user"}
    assert operation_trace["access_decision"]["profile"] == "verified_node_owner"
    assert operation_trace["access_decision"]["capability_admission"] == "node_owner"
    assert operated.json()["event"]["actor"] == operation_trace["actor"]


def test_workbench_http_inventory_and_traces_share_owner_admission(tmp_path):
    from adaos.domain.personalization_access import SubjectRef
    service = ResourceWorkbenchService(state_dir=tmp_path)
    app = FastAPI()
    app.include_router(resources_api.router, prefix="/api/resources")
    app.dependency_overrides[resources_api._get_service] = lambda: service
    def scoped_caller(request: Request):
        request.state.adaos_verified_caller = SubjectRef("session", "scope-fixture")
        request.state.adaos_owner_node_credential = False
    app.dependency_overrides[resources_api.require_token] = scoped_caller
    client = TestClient(app)
    for route in ("definitions", "definitions/demo.metric", "traces", "events"):
        response = client.get("/api/resources/" + route)
        assert response.status_code == 403
    assert client.post("/api/resources/query", json={"resource_type": "demo.metric"}).status_code == 403
    request = {"resource_type": "demo.metric", "operation_id": "list", "idempotency_key": "fixture"}
    assert client.post("/api/resources/operation-outcome", json=request).status_code == 403
    assert client.post("/api/resources/operation-recovery",
                       json={**request, "resume_ref": "a" * 32}).status_code == 403
    assert client.put("/api/resources/prototypes/prototype.fixture/attachments",
                      params={"field_id": "file", "filename": "fixture.txt"}, content=b"fixture").status_code == 403
    assert client.get("/api/resources/prototypes/prototype.fixture/attachments/" + "a" * 64 + "/fixture.txt").status_code == 403
