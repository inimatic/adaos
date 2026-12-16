from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi import Request

from adaos.sdk.developer import prototypes as developer_prototypes
from adaos.sdk.developer.prototypes import derive_board_resource_spec
from adaos.services.resources.prototype import prototype_webui_digest
from adaos.services.resources import (
    PrototypeResourceConflict,
    PrototypeResourceService,
    ResourceConflict,
    ResourceWorkbenchService,
)


def test_nested_groups_keep_resource_projection_identity_and_modal_crud():
    resource = 'prototype.nested.photos'
    listing = {'id': 'photos', 'type': 'ui.list', 'area': 'content',
               'inputs': {'itemIdKey': 'photo_key'},
               'dataSource': {'kind': 'resourceQuery', 'resourceType': resource}}
    form = {'id': 'edit-photo', 'type': 'ui.form', 'area': 'content',
            'inputs': {'fields': [{'id': 'goal', 'type': 'longText'}]},
            'actions': [{'on': 'submit', 'type': 'resourceOperation', 'target': resource,
                         'params': {'operation_id': 'create'}}]}
    def group(identity, children):
        return {'id': identity, 'type': 'layout.group', 'area': 'main',
                'inputs': {'layout': 'stack'}, 'children': children}
    application = {
        'desktop': {'pageSchema': {'widgets': [group('outer', [group('inner', [listing])])]}},
        'modals': {'edit': {'schema': {'widgets': [group('modal-group', [form])]}}},
    }
    webui = {'ui': {'application': application}}
    spec = developer_prototypes.derive_record_resource_spec(webui,
        [{'photo_key': 'one', 'goal': 'Retain texture'}], resource_type=resource)
    definition = spec['resource_definition']
    assert 'photo_key' in definition['record_schema']['required']
    assert 'id' not in definition['record_schema']['properties']
    assert {v['kind'] for v in definition['views']} == {'list', 'form'}
    assert 'create' in {operation['id'] for operation in definition['operations']}
    assert len(developer_prototypes._resource_query_widgets(webui)) == 1


def test_record_predicates_cannot_be_silently_ignored_as_top_level_query_keys():
    widget={'id':'selected-photo','type':'ui.list','dataSource':{
        'kind':'resourceQuery','resourceType':'prototype.photos','query':{'id':'one','kind':'photo'}}}
    webui={'ui':{'application':{'desktop':{'pageSchema':{'widgets':[widget]}}}}}
    records=[{'id':'one','kind':'photo'},{'id':'group','kind':'group'}]
    with pytest.raises(ValueError,match=r'query.filters'):
        developer_prototypes.derive_record_resource_spec(webui,records,resource_type='prototype.photos')
    widget['dataSource']['query']={'filters':{'id':'one','kind':'photo'}}
    spec=developer_prototypes.derive_record_resource_spec(webui,records,resource_type='prototype.photos')
    assert {'id','kind'} <= set(spec['resource_definition']['query']['filters'])


def test_legacy_prototype_state_migrates_without_reseeding_or_catalog_reads(tmp_path, monkeypatch):
    source = PrototypeResourceService(state_dir=tmp_path / "source")
    state = source.materialize(_bundle())["state"]
    state["records"][0]["title"] = "Retained edit"
    target = PrototypeResourceService(state_dir=tmp_path / "target")
    target.registry_path.write_text(json.dumps({"resources": {state["resource_type"]: state}}), encoding="utf-8")
    original = target.registry_path.read_bytes()
    assert target.materialize(_bundle())["duplicate"] is True
    monkeypatch.setattr(PrototypeResourceService, "_read_registry", lambda *_: pytest.fail("single-resource read enumerated catalog"))
    assert target.definition(state["resource_type"])["resource_type"] == state["resource_type"]
    rows = target.query(state["resource_type"], filters={}, search="", sort=[], limit=100)
    assert rows[0]["title"] == "Retained edit"
    assert target.registry_path.read_bytes() == original


def test_materialization_cannot_replace_another_projects_resource(tmp_path):
    service = PrototypeResourceService(state_dir=tmp_path)
    original = service.materialize(_bundle())["state"]
    foreign = _bundle(revision="ui-002")
    foreign["project_ref"] = "project:another"
    with pytest.raises(PrototypeResourceConflict, match="another Project"):
        service.materialize(foreign)
    assert service.snapshot(original["resource_type"]) == original


def test_prototype_create_receipt_is_correlated_and_replays_without_creating_again(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from adaos.apps.api import resources
    from adaos.domain.personalization_access import SubjectRef

    state = PrototypeResourceService(state_dir=tmp_path).materialize(_bundle())["state"]
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    request = {
        "schema": "adaos.resource.operation.v1",
        "resource_type": state["resource_type"],
        "operation_id": "create",
        "idempotency_key": "new-card",
        "payload": {"title": "One new card", "status": "planned"},
        "context": {},
        "actor": {"id": "author", "role": "owner"},
        "subject": {},
        "delegation": {},
    }
    recovery = {name: request[name] for name in ("resource_type", "operation_id", "idempotency_key")}
    recovery["resume_ref"] = "a" * 32
    caller = "local-owner"
    owner_credential = True

    def authenticate(http_request: Request) -> None:
        http_request.state.adaos_verified_caller = SubjectRef("user", caller)
        # This dependency double represents the facts supplied by the real
        # authenticated owner-node credential, not just a verified identity.
        http_request.state.adaos_owner_node_credential = owner_credential

    app = FastAPI()
    app.include_router(resources.router, prefix="/api/resources")
    app.dependency_overrides[resources.require_token] = authenticate
    app.dependency_overrides[resources._get_service] = lambda: ResourceWorkbenchService(state_dir=tmp_path)
    with TestClient(app) as client:
        assert client.post("/api/resources/operation-recovery", json=recovery).json() == {"ok": False, "status": "unknown"}
        owner_credential = False
        denied = client.post("/api/resources/operate", json={**request, "resume_ref": recovery["resume_ref"]})
        assert denied.status_code == 403
        assert denied.json()["detail"] == "resource_workbench_owner_required"
        owner_credential = True
        committed = client.post("/api/resources/operate", json={**request, "resume_ref": recovery["resume_ref"]})
        assert committed.status_code == 200
        first = committed.json()["result"]
        observed = client.post("/api/resources/operation-outcome", json=request)
        assert observed.status_code == 200 and observed.json()["result"] == first
        recovered = client.post("/api/resources/operation-recovery", json=recovery)
        assert recovered.json() == {
            "ok": True, "status": "completed", "resource_type": state["resource_type"], "operation_id": "create",
        }
        caller = "another-owner"
        assert client.post("/api/resources/operation-recovery", json=recovery).json() == {"ok": False, "status": "unknown"}
        # Idempotency belongs to the verified caller. A direct invocation
        # with the unrelated actor in the untrusted request body is not a
        # replay of the admitted HTTP operation.
        caller = "local-owner"
        replay = client.post("/api/resources/operate", json={**request, "resume_ref": recovery["resume_ref"]})
        assert replay.status_code == 200 and replay.json()["result"] == first
    rows = workbench.query({"resource_type": state["resource_type"]})["items"]
    assert [row["id"] for row in rows if row["title"] == "One new card"] == [first["record_id"]]


def _record_schema() -> dict:
    return {
        "type": "object",
        "required": ["id", "title", "status", "revision"],
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "title": {"type": "string", "minLength": 1},
            "status": {"enum": ["planned", "doing", "done"]},
            "priority": {"enum": ["low", "medium", "high"]},
            "revision": {"type": "integer", "minimum": 1},
        },
        "additionalProperties": False,
    }


def _activity(activity_id: str, operation: str, input_schema: dict, output_schema: dict) -> dict:
    return {
        "activity_id": activity_id,
        "operation": operation,
        "input_schema": input_schema,
        "output_schema": output_schema,
        "side_effect_class": "read_only" if operation in {"list", "get"} else "local_reversible",
        "implementation_status": "prototype_only",
        "implementation_ref": None,
    }


def _bundle(*, revision: str = "ui-001") -> dict:
    record_schema = _record_schema()
    data_definition = {
        "schema": "adaos.builder.prototype_data.v1",
        "source_id": "kanban.cards",
        "mode": "local_crud",
        "record_schema": record_schema,
        "seed": [
            {"id": "one", "title": "Plan release", "status": "planned", "priority": "high", "revision": 1},
            {"id": "two", "title": "Review UI", "status": "doing", "priority": "medium", "revision": 1},
        ],
        "activities": [
            _activity(
                "list",
                "list",
                {"type": "object", "additionalProperties": False},
                {"type": "array", "items": record_schema},
            ),
            _activity(
                "show",
                "get",
                {
                    "type": "object",
                    "required": ["id"],
                    "properties": {"id": {"type": "string"}},
                    "additionalProperties": False,
                },
                {"oneOf": [record_schema, {"type": "null"}]},
            ),
            _activity(
                "create",
                "create",
                {
                    "type": "object",
                    "required": ["record"],
                    "properties": {"record": record_schema},
                    "additionalProperties": False,
                },
                record_schema,
            ),
            _activity(
                "update",
                "update",
                {
                    "type": "object",
                    "required": ["id", "patch"],
                    "properties": {
                        "id": {"type": "string"},
                        "patch": {"type": "object"},
                    },
                    "additionalProperties": False,
                },
                record_schema,
            ),
            _activity(
                "delete",
                "delete",
                {
                    "type": "object",
                    "required": ["id"],
                    "properties": {"id": {"type": "string"}},
                    "additionalProperties": False,
                },
                record_schema,
            ),
            _activity(
                "reset",
                "reset",
                {"type": "object", "additionalProperties": False},
                {"type": "array", "items": record_schema},
            ),
        ],
    }
    definition = {
        "schema": "adaos.resource.definition.v1",
        "resource_type": "prototype.kanban.cards",
        "version": "0.0.0-prototype",
        "title": "Kanban cards",
        "description": "Disposable cards for Builder Preview.",
        "scope": {"owner": "project:kanban", "target_refs": ["project:kanban"]},
        "authority": {
            "provider": "prototype",
            "binding": "kanban.cards",
            "writes": "local_reversible",
            "source_of_truth": "builder_preview",
        },
        "record_schema_ref": "inline:prototype.kanban.cards",
        "record_schema": record_schema,
        "query": {
            "default": "all",
            "filters": ["id", "status", "priority", "search"],
            "sort": ["title", "priority"],
            "cursor": False,
            "include": [],
        },
        "operations": [
            {"id": "list", "kind": "list", "risk": "read"},
            {"id": "show", "kind": "show", "risk": "read"},
            {"id": "create", "kind": "create", "risk": "low"},
            {"id": "update", "kind": "update", "risk": "low"},
            {"id": "delete", "kind": "delete", "risk": "medium"},
            {"id": "reset", "kind": "reset", "risk": "low"},
        ],
        "views": [
            {"id": "board", "kind": "board", "title": "Board"},
            {"id": "detail", "kind": "detail", "title": "Card"},
            {"id": "form", "kind": "form", "title": "Card form"},
        ],
        "events": {"emits": ["resource.record.created", "resource.record.updated", "resource.record.deleted"]},
        "i18n": {"default_locale": "en", "locales": ["en", "ru"]},
        "access": {
            "role_fixtures": {
                "owner": {"create": "allowed", "update": "allowed", "delete": "allowed", "reset": "allowed"},
                "guest": {"create": "denied", "update": "denied", "delete": "denied", "reset": "denied"},
            }
        },
        "privacy": {"sensitivity": "synthetic", "retention": "preview", "external_export": "denied"},
        "readiness": {"states": ["ready", "empty", "validation_error"]},
    }
    return {
        "schema": "adaos.builder.prototype_resource.v1",
        "project_ref": "project:kanban",
        "change_id": "change-kanban",
        "revision": revision,
        "webui_digest": "sha256:" + ("1" if revision == "ui-001" else "2") * 64,
        "resource_definition": definition,
        "data_definition": data_definition,
    }


def _query(service: ResourceWorkbenchService, **values) -> dict:
    return service.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "prototype.kanban.cards",
            "actor": {"id": "reviewer:test", "role": "owner"},
            **values,
        }
    )


def test_workbench_reports_effective_prototype_query_capabilities(tmp_path):
    bundle = _bundle()
    bundle["resource_definition"]["query"]["cursor"] = True
    bundle["resource_definition"]["query"]["include"] = ["history"]
    prototype = PrototypeResourceService(state_dir=tmp_path)
    resource_type = prototype.materialize(bundle)["state"]["resource_type"]
    workbench = ResourceWorkbenchService(state_dir=tmp_path)

    definition = workbench.definition(resource_type)
    assert definition["query"]["cursor"] is False
    assert definition["query"]["include"] == []
    assert definition["query"]["sort"] == ["title", "priority"]
    with pytest.raises(ValueError, match="unsupported resource query fields: cursor"):
        _query(workbench, cursor="next-page")


def test_prototype_decision_availability_works_without_a_related_record(tmp_path):
    from adaos.services.resources.prototype import COMMAND_AVAILABILITY_FIELD, COMMAND_AVAILABILITY_INCLUDE

    bundle = _bundle()
    definition = bundle['resource_definition']
    definition.setdefault('metadata', {})['prototype_policy'] = {
        'commands': {'review': {'kind': 'transition', 'input_field_refs': [], 'required_field_refs': [],
                                'fixed_values': {'status': 'done'}}},
        'read_only_when': {'field_ref': 'title', 'operator': 'equals', 'value': 'Already reviewed'},
    }
    resource = PrototypeResourceService(state_dir=tmp_path).materialize(bundle)['state']['resource_type']
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    assert workbench.definition(resource)['query']['include'] == [COMMAND_AVAILABILITY_INCLUDE]

    record = _query(workbench)['items'][0]
    assert COMMAND_AVAILABILITY_FIELD not in record
    projected = _query(workbench, filters={'id': record['id']}, include=[COMMAND_AVAILABILITY_INCLUDE])['items']
    assert projected == [{**record, COMMAND_AVAILABILITY_FIELD: {'review': True}}]
    with pytest.raises(ValueError, match='unsupported resource query fields: include'):
        _query(workbench, include=['history'])


def _operate(service: ResourceWorkbenchService, operation_id: str, **values) -> dict:
    return service.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "prototype.kanban.cards",
            "operation_id": operation_id,
            "actor": {"id": "reviewer:test", "role": "owner"},
            **values,
        }
    )


def test_prototype_resource_sorts_numeric_rank_as_numbers(tmp_path: Path) -> None:
    bundle = _bundle()
    bundle["resource_definition"]["record_schema"]["properties"]["order"] = {
        "type": "number"
    }
    for index, record in enumerate(bundle["data_definition"]["seed"]):
        record["order"] = [10, 2][index]
    PrototypeResourceService(state_dir=tmp_path).materialize(bundle)

    rows = PrototypeResourceService(state_dir=tmp_path).query(
        "prototype.kanban.cards",
        filters={},
        search="",
        sort=[{"field": "order", "direction": "asc"}],
        limit=None,
    )

    assert [item["order"] for item in rows] == [2, 10]


def test_prototype_resource_runs_generic_query_and_crud_across_service_instances(tmp_path: Path) -> None:
    prototypes = PrototypeResourceService(state_dir=tmp_path)
    first = prototypes.materialize(_bundle())
    duplicate = prototypes.materialize(_bundle())

    assert first["duplicate"] is False
    assert duplicate["duplicate"] is True

    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    definition = workbench.definition("prototype.kanban.cards")
    assert definition is not None
    assert definition["metadata"]["revision"] == "ui-001"
    assert definition["authority"]["source_of_truth"] == "builder_preview"

    filtered = _query(
        workbench,
        filters={"status": "planned"},
        search="release",
        sort=[{"field": "title", "direction": "asc"}],
    )
    assert [item["id"] for item in filtered["items"]] == ["one"]
    unfiltered = _query(workbench, filters={"status": ""})
    assert [item["id"] for item in unfiltered["items"]] == ["one", "two"]

    created = _operate(
        workbench,
        "create",
        payload={"title": "Test prototype", "status": "planned", "priority": "low"},
    )["result"]["record"]
    assert created["id"].startswith("prec.")
    assert created["revision"] == 1

    updated = _operate(
        ResourceWorkbenchService(state_dir=tmp_path),
        "update",
        record_id=created["id"],
        expected_revision=1,
        payload={"status": "doing"},
    )["result"]["record"]
    assert updated["status"] == "doing"
    assert updated["revision"] == 2

    with pytest.raises(ResourceConflict, match="revision conflict"):
        _operate(
            workbench,
            "update",
            record_id=created["id"],
            expected_revision=1,
            payload={"status": "done"},
        )

    deleted = _operate(
        workbench,
        "delete",
        record_id=created["id"],
        expected_revision=2,
    )
    assert deleted["result"]["deleted"] is True
    assert all(item["id"] != created["id"] for item in _query(workbench)["items"])


def test_prototype_lookup_does_not_enumerate_catalog_or_cache_revision(tmp_path, monkeypatch) -> None:
    prototypes = PrototypeResourceService(state_dir=tmp_path)
    prototypes.materialize(_bundle())
    workbench = ResourceWorkbenchService(state_dir=tmp_path)

    def forbidden_catalog(self):
        raise AssertionError("A prototype lookup must not enumerate the full catalog")

    monkeypatch.setattr(ResourceWorkbenchService, "definitions", forbidden_catalog)
    assert workbench.definition("prototype.kanban.cards")["metadata"]["revision"] == "ui-001"
    assert workbench.definition("prototype.missing") is None
    assert _query(workbench)["items"]
    prototypes.materialize(_bundle(revision="ui-002"))
    assert workbench.definition("prototype.kanban.cards")["metadata"]["revision"] == "ui-002"


def test_live_relationships_accept_new_targets_and_reject_dangling_writes(tmp_path) -> None:
    service = PrototypeResourceService(state_dir=tmp_path)
    source = _bundle()
    target = _bundle()
    target["resource_definition"]["resource_type"] = "prototype.kanban.people"
    target["resource_definition"]["authority"]["binding"] = "kanban.people"
    target["data_definition"]["source_id"] = "kanban.people"
    # Existing title is a string property, used here as a declared foreign key.
    for record in source["data_definition"]["seed"]:
        record["title"] = "one"
    source["resource_definition"]["metadata"] = {"prototype_policy": {"relationships": [{
        "field_ref": "title", "target_resource_type": "prototype.kanban.people", "target_field_ref": "id",
    }]}}
    service.materialize(source)
    service.materialize(target)
    created = service.operate("prototype.kanban.people", "create", record_id="", payload={"title": "New person", "status": "planned"})
    identifier = created["record_id"]
    assigned = service.operate("prototype.kanban.cards", "update", record_id="one", payload={"title": identifier})
    assert assigned["record"]["title"] == identifier
    with pytest.raises(PrototypeResourceConflict, match="missing record"):
        service.operate("prototype.kanban.cards", "update", record_id="one", payload={"title": "missing"})
    with pytest.raises(PrototypeResourceConflict, match="missing record"):
        service.operate("prototype.kanban.people", "delete", record_id=identifier, payload={})
    assert service.operate("prototype.kanban.cards", "show", record_id="one", payload={})["record"]["title"] == identifier
    assert service.operate("prototype.kanban.people", "show", record_id=identifier, payload={})["record"]["id"] == identifier


def test_one_to_one_relationship_rejects_duplicate_assignment_atomically(tmp_path) -> None:
    service = PrototypeResourceService(state_dir=tmp_path)
    source, target = _bundle(), _bundle()
    target["resource_definition"]["resource_type"] = "prototype.kanban.people"
    target["resource_definition"]["authority"]["binding"] = "kanban.people"
    target["data_definition"]["source_id"] = "kanban.people"
    for record in source["data_definition"]["seed"]:
        record["title"] = record["id"]
    source["resource_definition"]["metadata"] = {"prototype_policy": {"relationships": [{
        "field_ref": "title", "target_resource_type": "prototype.kanban.people", "target_field_ref": "id", "unique_source": True,
    }]}}
    service.materialize(source)
    service.materialize(target)
    records = source["data_definition"]["seed"]
    with pytest.raises(PrototypeResourceConflict, match="source values must be unique"):
        service.operate("prototype.kanban.cards", "update", record_id=records[1]["id"], payload={"title": records[0]["id"]})
    assert service.operate("prototype.kanban.cards", "show", record_id=records[1]["id"], payload={})["record"]["title"] == records[1]["id"]


@pytest.mark.parametrize("difference", ["project_ref", "webui_digest"])
def test_relationships_cannot_cross_project_or_revision(tmp_path, difference: str) -> None:
    service = PrototypeResourceService(state_dir=tmp_path)
    source = _bundle()
    target = _bundle()
    target["resource_definition"]["resource_type"] = "prototype.kanban.people"
    target["resource_definition"]["authority"]["binding"] = "kanban.people"
    target["data_definition"]["source_id"] = "kanban.people"
    target[difference] = "project:other" if difference == "project_ref" else "sha256:" + "3" * 64
    source["resource_definition"]["metadata"] = {"prototype_policy": {"relationships": [{
        "field_ref": "title", "target_resource_type": "prototype.kanban.people", "target_field_ref": "id",
    }]}}
    service.materialize(source)
    service.materialize(target)
    with pytest.raises(PrototypeResourceConflict, match="not materialized in this revision"):
        service.operate("prototype.kanban.cards", "update", record_id="one", payload={"title": "one"})


def test_new_prototype_revision_replaces_disposable_mutations(tmp_path: Path) -> None:
    prototypes = PrototypeResourceService(state_dir=tmp_path)
    prototypes.materialize(_bundle())
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    _operate(
        workbench,
        "update",
        record_id="one",
        expected_revision=1,
        payload={"status": "done"},
    )

    rematerialized = prototypes.materialize(_bundle(revision="ui-002"))

    assert rematerialized["duplicate"] is False
    records = _query(ResourceWorkbenchService(state_dir=tmp_path))["items"]
    assert next(item for item in records if item["id"] == "one")["status"] == "planned"


def test_prototype_resource_rejects_durable_or_mismatched_authority(tmp_path: Path) -> None:
    service = PrototypeResourceService(state_dir=tmp_path)
    durable = copy.deepcopy(_bundle())
    durable["resource_definition"]["resource_type"] = "kanban.cards"
    with pytest.raises(ValueError, match="must start"):
        service.materialize(durable)

    mismatch = copy.deepcopy(_bundle())
    mismatch["resource_definition"]["authority"]["binding"] = "other.cards"
    with pytest.raises(ValueError, match="must equal"):
        service.materialize(mismatch)


def test_board_projection_derives_typed_disposable_resource(tmp_path: Path) -> None:
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "kanban",
                        "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                        "widgets": [
                            {
                                "id": "cards",
                                "type": "collection.board",
                                "area": "main",
                                "title": "Delivery board",
                                "inputs": {
                                    "lanes": [
                                        {"id": "planned", "label": "Planned"},
                                        {"id": "done", "label": "Done"},
                                    ],
                                    "laneKey": "status",
                                    "titleKey": "title",
                                    "dragDrop": True,
                                },
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": "prototype.delivery.cards",
                                    "queryId": "all",
                                },
                                "actions": [
                                    {
                                        "on": "move",
                                        "type": "resourceOperation",
                                        "target": "prototype.delivery.cards",
                                        "params": {"operation_id": "update"},
                                    },
                                    {
                                        "on": "add",
                                        "type": "openModal",
                                        "params": {"modalId": "create-card"},
                                    },
                                    {
                                        "on": "delete",
                                        "type": "resourceOperation",
                                        "target": "prototype.delivery.cards",
                                        "params": {"operation_id": "delete"},
                                    },
                                ],
                            }
                        ],
                    }
                },
                "modals": {
                    "create-card": {
                        "id": "create-card",
                        "schema": {
                            "id": "create-card",
                            "layout": {"type": "single", "areas": [{"id": "main", "role": "main"}]},
                            "widgets": [
                                {
                                    "id": "create-card-form",
                                    "type": "ui.form",
                                    "area": "main",
                                    "actions": [
                                        {
                                            "on": "submit",
                                            "type": "resourceOperation",
                                            "target": "prototype.delivery.cards",
                                            "params": {"operation_id": "create", "payload": "$event.values"},
                                        }
                                    ],
                                }
                            ],
                        },
                    }
                },
            }
        },
    }
    spec = derive_board_resource_spec(
        webui,
        [
            {"id": "one", "title": "Plan release", "status": "planned", "priority": "high"},
            {"id": "two", "title": "Ship release", "status": "done", "priority": "medium"},
        ],
    )

    definition = spec["resource_definition"]
    assert definition["resource_type"] == "prototype.delivery.cards"
    assert {item["id"] for item in definition["operations"]} == {
        "list",
        "show",
        "create",
        "update",
        "delete",
    }
    assert definition["record_schema"]["properties"]["status"]["enum"] == [
        "planned",
        "done",
    ]
    service = PrototypeResourceService(state_dir=tmp_path)
    materialized = service.materialize(
        {
            "schema": "adaos.builder.prototype_resource.v1",
            "project_ref": "project:delivery",
            "change_id": "change-delivery",
            "revision": "003",
            "webui_digest": "sha256:" + "3" * 64,
            **spec,
        }
    )
    assert materialized["state"]["records"][0]["revision"] == 1
    snapshots = service.acceptance_snapshots(
        project_ref="project:delivery",
        change_id="change-delivery",
        revision="003",
        webui_digest="sha256:" + "3" * 64,
        resource_types=["prototype.delivery.cards"],
    )
    assert snapshots[0]["record_count"] == 2
    assert snapshots[0]["records"] == materialized["state"]["records"]
    assert snapshots[0]["records_digest"].startswith("sha256:")

    evaluation = service.evaluation_snapshots(
        project_ref="project:delivery",
        revision="003",
        webui_digest="sha256:" + "3" * 64,
        resource_types=["prototype.delivery.cards"],
    )
    assert evaluation[0]["records"] == materialized["state"]["records"]

    with pytest.raises(
        PrototypeResourceConflict,
        match="not the evaluated revision: project_ref",
    ):
        service.evaluation_snapshots(
            project_ref="project:another",
            revision="003",
            webui_digest="sha256:" + "3" * 64,
            resource_types=["prototype.delivery.cards"],
        )


def test_materialize_resources_stamps_authoritative_revision_identity(monkeypatch) -> None:
    captured: list[dict] = []

    class _PrototypeService:
        def materialize(self, payload):
            captured.append(copy.deepcopy(dict(payload)))
            return {
                "duplicate": False,
                "state": {
                    "resource_type": payload["resource_definition"]["resource_type"],
                    "bundle_digest": "sha256:" + "b" * 64,
                    "generation": 1,
                },
            }

    monkeypatch.setattr(
        developer_prototypes,
        "PrototypeResourceService",
        _PrototypeService,
    )
    webui = {"schema": "adaos.webui.v1", "ui": {"application": {}}}
    spec = {
        "resource_definition": {"resource_type": "prototype.cards"},
        "data_definition": {"source_id": "cards"},
    }

    result = developer_prototypes.materialize_resources(
        project_ref="project:kanban",
        change_id="change-1",
        revision="007",
        webui=webui,
        resources=[spec],
    )

    assert captured[0]["project_ref"] == "project:kanban"
    assert captured[0]["change_id"] == "change-1"
    assert captured[0]["revision"] == "007"
    assert captured[0]["webui_digest"] == prototype_webui_digest(webui)
    assert result["webui_digest"] == captured[0]["webui_digest"]


def test_carry_forward_resources_preserves_records_and_rebinds_revision(
    monkeypatch,
) -> None:
    captured: list[dict] = []

    class _PrototypeService:
        def snapshot(self, resource_type):
            assert resource_type == "prototype.messages"
            return {
                "project_ref": "scenario:mail",
                "records": [{"id": "m1", "subject": "Retained", "revision": 4}],
            }

        def materialize(self, payload):
            captured.append(copy.deepcopy(dict(payload)))
            return {
                "duplicate": False,
                "state": {
                    "resource_type": payload["resource_definition"]["resource_type"],
                    "bundle_digest": "sha256:" + "c" * 64,
                    "generation": 1,
                },
            }

    monkeypatch.setattr(
        developer_prototypes,
        "PrototypeResourceService",
        _PrototypeService,
    )
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "widgets": [
                            {
                                "id": "messages",
                                "type": "ui.list",
                                "inputs": {"itemIdKey": "id", "titleKey": "subject"},
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": "prototype.messages",
                                    "query": {},
                                },
                            }
                        ]
                    }
                }
            }
        },
    }

    result = developer_prototypes.carry_forward_resources(
        project_ref="scenario:mail",
        change_id="change-2",
        revision="006",
        webui=webui,
    )

    assert result is not None
    assert captured[0]["revision"] == "006"
    assert captured[0]["change_id"] == "change-2"
    assert captured[0]["data_definition"]["seed"][0]["subject"] == "Retained"


def test_derive_generic_record_resource_spec_without_board() -> None:
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "widgets": [
                            {
                                "id": "requests",
                                "type": "ui.list",
                                "title": "Requests",
                                "inputs": {"itemIdKey": "id", "titleKey": "title"},
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": "prototype.requests",
                                    "query": {},
                                },
                            },
                            {
                                "id": "request-form",
                                "type": "ui.form",
                                "inputs": {
                                    "fields": [
                                        {"id": "title", "type": "text", "required": True}
                                    ]
                                },
                                "actions": [
                                    {
                                        "on": "submit",
                                        "type": "resourceOperation",
                                        "target": "prototype.requests",
                                        "params": {
                                            "operation_id": "create",
                                            "payload": "$event.values",
                                        },
                                    }
                                ],
                            },
                        ]
                    }
                }
            }
        },
    }
    spec = developer_prototypes.derive_resource_spec(
        webui, [{"id": "one", "title": "Inspect pump", "priority": 2}]
    )
    definition = spec["resource_definition"]
    assert definition["resource_type"] == "prototype.requests"
    assert {item["id"] for item in definition["operations"]} == {"list", "show", "create"}
    assert {item["kind"] for item in definition["views"]} == {"list", "form"}
    assert spec["data_definition"]["seed"][0]["revision"] == 1


def test_record_lock_uses_stored_record_and_cannot_be_cleared_in_patch(tmp_path):
    service = PrototypeResourceService(state_dir=tmp_path)
    bundle = _bundle()
    bundle["resource_definition"]["metadata"] = {"prototype_policy": {"read_only_when": {"field_ref": "status", "operator": "equals", "value": "doing"}}}
    resource_type = bundle["resource_definition"]["resource_type"]
    service.materialize(bundle)
    for operation in ("update", "delete"):
        with pytest.raises(PrototypeResourceConflict, match="read-only"):
            service.operate(resource_type, operation, record_id="two", payload={"status": "planned"})
    service.operate(resource_type, "update", record_id="one", payload={"status": "doing"})
    with pytest.raises(PrototypeResourceConflict, match="read-only"):
        service.operate(resource_type, "update", record_id="one", payload={"status": "planned"})


@pytest.mark.parametrize('blocked_status', ['doing', 'done', None])
def test_inverse_transition_policy_blocks_other_and_null_states_without_draft_bypass(tmp_path, blocked_status):
    service = PrototypeResourceService(state_dir=tmp_path)
    bundle = _bundle()
    for schema in (bundle['resource_definition']['record_schema'], bundle['data_definition']['record_schema']):
        schema['properties']['status']['enum'].append(None)
    bundle['data_definition']['seed'][1]['status'] = blocked_status
    bundle['resource_definition']['metadata'] = {'prototype_policy': {
        'read_only_when': {'field_ref': 'status', 'operator': 'not_equals', 'value': 'planned'}}}
    resource_type = bundle['resource_definition']['resource_type']
    service.materialize(bundle)
    before = service.operate(resource_type, 'show', record_id='two', payload={})['record']
    for operation in ('update', 'delete'):
        with pytest.raises(PrototypeResourceConflict, match='read-only'):
            service.operate(resource_type, operation, record_id='two', payload={'status': 'planned'})
    assert service.operate(resource_type, 'show', record_id='two', payload={})['record'] == before
    original = service.operate(resource_type, 'show', record_id='one', payload={})['record']
    changed = service.operate(resource_type, 'update', record_id='one', payload={'status': 'done'})['record']
    assert changed['status'] == 'done'
    assert {key: value for key, value in changed.items() if key not in {'status', 'revision'}} == {
        key: value for key, value in original.items() if key not in {'status', 'revision'}}
    with pytest.raises(PrototypeResourceConflict, match='read-only'):
        service.operate(resource_type, 'update', record_id='one', payload={'status': 'planned'})
    assert service.operate(resource_type, 'show', record_id='two', payload={})['record'] == before


def test_attachment_bytes_round_trip_are_scoped_and_declared(tmp_path):
    import hashlib
    from adaos.services.resources.prototype_attachments import PrototypeAttachmentStore, MAX_ATTACHMENT_BYTES
    service = PrototypeResourceService(state_dir=tmp_path)
    bundle = _bundle()
    for schema in (bundle["resource_definition"]["record_schema"], bundle["data_definition"]["record_schema"]):
        schema["properties"]["photo"] = {"type": ["string", "null"], "format": "adaos-attachment"}
    resource_type = bundle["resource_definition"]["resource_type"]
    service.materialize(bundle)
    store = PrototypeAttachmentStore(service)
    content = b"\x89PNG\r\n\x1a\nexample-content"
    receipt = store.put(resource_type, "photo", "photo.png", content)
    assert receipt["sha256"] == hashlib.sha256(content).hexdigest()
    path, mime = store.get(resource_type, receipt["sha256"], "photo.png")
    assert path.read_bytes() == content
    assert mime == "image/png"
    service.operate(resource_type, "update", record_id="one", payload={"photo": receipt["ref"]})
    assert service.query(resource_type, filters={"id": "one"}, search="", sort=None, limit=None)[0]["photo"] == receipt["ref"]
    assert store.put(resource_type, "photo", "photo.png", content) == receipt
    with pytest.raises(KeyError):
        store.get("prototype.unknown", receipt["sha256"], "photo.png")
    with pytest.raises(ValueError, match="declared attachment"):
        store.put(resource_type, "title", "photo.png", content)
    for filename in ("../photo.png", "..\\photo.png", "x\x00.png"):
        with pytest.raises(ValueError, match="filename"):
            store.put(resource_type, "photo", filename, content)
    with pytest.raises(ValueError, match="10 MiB"):
        store.put(resource_type, "photo", "large.png", b"x" * (MAX_ATTACHMENT_BYTES + 1))
    assert store.get(resource_type, receipt["sha256"], "untrusted.svg")[1] == "application/octet-stream"


def test_attachment_api_requires_auth_and_preserves_bytes(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import resources, auth
    from adaos.services.resources.prototype_attachments import PrototypeAttachmentStore
    service = PrototypeResourceService(state_dir=tmp_path)
    bundle = _bundle()
    for schema in (bundle["resource_definition"]["record_schema"], bundle["data_definition"]["record_schema"]):
        schema["properties"]["photo"] = {"type": ["string", "null"], "format": "adaos-attachment"}
    resource_type = bundle["resource_definition"]["resource_type"]
    service.materialize(bundle)
    app = FastAPI()
    app.include_router(resources.router, prefix="/api/resources")
    app.dependency_overrides[resources._get_attachment_store] = lambda: PrototypeAttachmentStore(service)
    monkeypatch.setattr(auth, "ensure_token", lambda token: None if token == "test-token" else (_ for _ in ()).throw(auth.HTTPException(401)))
    with TestClient(app) as client:
        url = f"/api/resources/prototypes/{resource_type}/attachments?field_id=photo&filename=test.png"
        assert client.put(url, content=b"test").status_code == 401
        headers = {"X-AdaOS-Token": "test-token"}
        uploaded = client.put(url, content=b"test", headers=headers)
        assert uploaded.status_code == 200
        ref = uploaded.json()["ref"]
        assert client.get(ref).status_code == 401
        downloaded = client.get(ref, headers=headers)
        assert downloaded.content == b"test"
        assert downloaded.headers["x-content-type-options"] == "nosniff"
        assert client.put(url, content=b"x" * (10 * 1024 * 1024 + 1), headers=headers).status_code == 413

@pytest.mark.parametrize("component", ["ui.table", "collection.board"])
def test_derived_filters_execute_without_leaking_across_resources(tmp_path: Path, component: str) -> None:
    widget = {
        "id": "items",
        "type": component,
        "inputs": {
            "itemIdKey": "id", "titleKey": "title", "laneKey": "status",
            "lanes": [{"id": "planned", "label": "Planned"}],
        },
        "dataSource": {
            "kind": "resourceQuery", "resourceType": "prototype.items",
            "query": {"filters": {"priority": "$state.priority"}},
        },
    }
    other = copy.deepcopy(widget)
    other["id"] = "other"
    other["dataSource"]["resourceType"] = "prototype.other"
    other["dataSource"]["query"]["filters"] = {"category": "$state.category"}
    webui = {"ui": {"application": {"desktop": {"pageSchema": {"widgets": [widget, other]}}}}}
    records = [
        {"id": "one", "title": "First", "status": "planned", "priority": "high"},
        {"id": "two", "title": "Second", "status": "planned", "priority": "low"},
    ]
    spec = developer_prototypes.derive_resource_spec(webui, records, resource_type="prototype.items")
    filters = spec["resource_definition"]["query"]["filters"]
    assert "priority" in filters
    assert "category" not in filters
    PrototypeResourceService(state_dir=tmp_path).materialize({
        "schema": "adaos.builder.prototype_resource.v1", "project_ref": "project:items",
        "change_id": "change-items", "revision": "001", "webui_digest": prototype_webui_digest(webui),
        **spec,
    })
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    result = _query(workbench, resource_type="prototype.items", filters={"priority": "high"})
    assert [item["id"] for item in result["items"]] == ["one"]
    assert len(_query(workbench, resource_type="prototype.items", filters={"priority": ""})["items"]) == 2
    with pytest.raises(ValueError, match="unsupported resource query filters"):
        _query(workbench, resource_type="prototype.items", filters={"category": "arbitrary"})
    widget["dataSource"]["query"]["filters"]["missing"] = "value"
    with pytest.raises(ValueError, match="unknown record properties: missing"):
        developer_prototypes.derive_resource_spec(webui, records, resource_type="prototype.items")


@pytest.mark.parametrize("path,expected", [("item.date", "flat"), ("values.item.date", "nested-flat"), ("values.title", "nested")])
def test_resource_paths_prefer_literal_dotted_keys(path, expected) -> None:
    value = {"item.date": "flat", "item": {"date": "wrong"},
             "values": {"item.date": "nested-flat", "title": "nested"}}
    assert developer_prototypes._read_path(value, path) == expected


@pytest.mark.parametrize("wanted,matching,other", [(False, False, True), (0, 0, 3), ("false", False, True)])
def test_false_and_zero_are_real_query_filters_not_clear_signals(wanted, matching, other) -> None:
    assert PrototypeResourceService._filter_matches({"value": matching}, "value", wanted)
    assert not PrototypeResourceService._filter_matches({"value": other}, "value", wanted)
    assert PrototypeResourceService._filter_matches({"value": other}, "value", "")


def test_optional_numeric_prototype_field_accepts_explicit_empty_value() -> None:
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "widgets": [
                            {
                                "id": "inspections",
                                "type": "ui.list",
                                "inputs": {"itemIdKey": "id"},
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": "prototype.inspections",
                                    "query": {},
                                },
                            },
                            {
                                "id": "inspection-form",
                                "type": "ui.form",
                                "inputs": {
                                    "fields": [
                                        {"id": "measure", "type": "number"},
                                    ]
                                },
                                "actions": [
                                    {
                                        "on": "submit",
                                        "type": "resourceOperation",
                                        "target": "prototype.inspections",
                                        "params": {
                                            "operation_id": "update",
                                            "payload": "$event.values",
                                        },
                                    }
                                ],
                            },
                        ]
                    }
                }
            }
        },
    }

    spec = developer_prototypes.validate_resource_spec(
        webui,
        [
            {"id": "inspection-1", "measure": 10.5},
            {"id": "inspection-empty", "measure": None},
        ],
    )

    measure_schema = spec["data_definition"]["record_schema"]["properties"][
        "measure"
    ]
    assert measure_schema == {
        "anyOf": [{"type": "null"}, {"type": "number"}]
    }


def test_required_form_answer_may_be_absent_from_saved_draft_record() -> None:
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "widgets": [
                            {
                                "id": "inspections",
                                "type": "ui.list",
                                "inputs": {"itemIdKey": "id"},
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": "prototype.inspections",
                                    "query": {},
                                },
                            },
                            {
                                "id": "inspection-form",
                                "type": "ui.form",
                                "inputs": {
                                    "fields": [
                                        {
                                            "id": "result",
                                            "type": "singleChoice",
                                            "required": True,
                                        }
                                    ]
                                },
                                "actions": [
                                    {
                                        "on": "submit",
                                        "type": "resourceOperation",
                                        "target": "prototype.inspections",
                                        "params": {
                                            "operation_id": "update",
                                            "payload": "$event.values",
                                        },
                                    }
                                ],
                            },
                        ]
                    }
                }
            }
        },
    }

    spec = developer_prototypes.validate_resource_spec(
        webui,
        [
            {"id": "draft-1", "status": "draft"},
            {"id": "complete-1", "status": "complete", "result": "ok"},
        ],
    )

    record_schema = spec["data_definition"]["record_schema"]
    assert record_schema["required"] == ["id", "revision"]
    assert record_schema["properties"]["result"] == {"type": "string"}


def test_prototype_webui_digest_ignores_release_version_only() -> None:
    first = {
        "schema": "adaos.webui.v1",
        "ui": {"version": "0.1.0", "application": {"desktop": {"pageSchema": {"widgets": []}}}},
    }
    bumped = copy.deepcopy(first)
    bumped["ui"]["version"] = "0.1.1"
    changed = copy.deepcopy(bumped)
    changed["ui"]["application"]["desktop"]["pageSchema"]["widgets"].append(
        {"id": "board", "type": "collection.board"}
    )

    assert prototype_webui_digest(first) == prototype_webui_digest(bumped)
    assert prototype_webui_digest(first) != prototype_webui_digest(changed)
