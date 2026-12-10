from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from adaos.services.resources import local as local_resource_module

from adaos.services.resources import (
    LocalCrudResourceService,
    ResourceConflict,
    ResourceWorkbenchService,
)
from adaos.services.resources.local import declaration_paths
from adaos.services.skill.validation import SkillValidationService
from adaos.services.agent_context import get_ctx


def _bundle(*, title: str = "Work items") -> dict:
    record_schema = {
        "type": "object",
        "required": ["id", "title", "status", "revision"],
        "properties": {
            "id": {"type": "string", "minLength": 1},
            "title": {"type": "string", "minLength": 1},
            "status": {"enum": ["planned", "in_progress", "done"]},
            "revision": {"type": "integer", "minimum": 1},
        },
        "additionalProperties": False,
    }
    return {
        "schema": "adaos.resource.local_crud.v1",
        "owner_ref": "skill:flowboard_skill",
        "seed_policy": "if_missing",
        "resource_definition": {
            "schema": "adaos.resource.definition.v1",
            "resource_type": "skill.flowboard_skill.work_items",
            "version": "1.0.0",
            "title": title,
            "description": "Durable work items owned by the Flowboard skill.",
            "scope": {"owner": "skill:flowboard_skill"},
            "authority": {
                "provider": "local_crud",
                "binding": "flowboard_skill",
                "writes": "optimistic",
                "source_of_truth": "local_skill_state",
            },
            "record_schema_ref": "inline:skill.flowboard_skill.work_items",
            "record_schema": record_schema,
            "query": {
                "default": "all",
                "filters": ["id", "status", "search"],
                "sort": ["title"],
                "cursor": False,
                "include": [],
            },
            "operations": [
                {"id": "list", "kind": "list", "risk": "read"},
                {"id": "show", "kind": "show", "risk": "read"},
                {"id": "create", "kind": "create", "risk": "low"},
                {"id": "update", "kind": "update", "risk": "low"},
                {"id": "delete", "kind": "delete", "risk": "medium"},
            ],
            "views": [
                {"id": "board", "kind": "board", "title": "Board"},
                {"id": "form", "kind": "form", "title": "Form"},
            ],
            "events": {
                "emits": [
                    "resource.record.created",
                    "resource.record.updated",
                    "resource.record.deleted",
                ]
            },
            "i18n": {"default_locale": "en", "locales": ["en", "ru"]},
            "access": {
                "role_fixtures": {
                    "owner": {"create": "allowed", "update": "allowed", "delete": "allowed"},
                    "member": {"create": "allowed", "update": "allowed", "delete": "allowed"},
                    "guest": {"create": "denied", "update": "denied", "delete": "denied"},
                }
            },
            "privacy": {
                "sensitivity": "workspace",
                "retention": "skill_owned",
                "external_export": "denied",
            },
            "readiness": {"states": ["ready", "empty", "validation_error"]},
        },
        "seed": [
            {"id": "one", "title": "Plan release", "status": "planned", "revision": 1},
            {"id": "two", "title": "Ship release", "status": "done", "revision": 1},
        ],
    }


def _operate(service: ResourceWorkbenchService, operation_id: str, **values) -> dict:
    return service.operate(
        {
            "schema": "adaos.resource.operation.v1",
            "resource_type": "skill.flowboard_skill.work_items",
            "operation_id": operation_id,
            "actor": {"id": "owner:test", "role": "owner"},
            **values,
        }
    )


def test_owned_resource_receipt_is_observed_after_restart_without_a_second_write(tmp_path):
    LocalCrudResourceService(state_dir=tmp_path).materialize(_bundle())
    request = {
        "schema": "adaos.resource.operation.v1",
        "resource_type": "skill.flowboard_skill.work_items",
        "operation_id": "update",
        "idempotency_key": "item-one-first-update",
        "record_id": "one",
        "expected_revision": 1,
        "payload": {"title": "Saved once"},
        "context": {},
        "actor": {"id": "owner:test", "role": "owner"},
        "subject": {},
        "delegation": {},
    }
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    assert workbench.observe_operation(request)["status"] == "unknown"
    written = workbench.operate(request, recovery_key="verified-browser-recovery")["result"]
    reopened = ResourceWorkbenchService(state_dir=tmp_path)
    assert reopened.observe_operation(request)["result"] == written
    assert reopened.recover_operation(request["resource_type"], "update", "verified-browser-recovery") == {
        "ok": True, "status": "completed", "resource_type": request["resource_type"], "operation_id": "update",
    }
    replay = reopened.operate(request)
    assert replay["replayed"] and replay["result"]["record"]["revision"] == 2
    with pytest.raises(ResourceConflict, match="different intent"):
        reopened.operate({**request, "payload": {"title": "Changed intent"}})
    foreign = {**request, "actor": {"id": "another", "role": "owner"}}
    assert reopened.observe_operation(foreign)["status"] == "unknown"


def test_resolved_manifest_without_resource_declarations_is_a_noop() -> None:
    assert declaration_paths({"resource_runtime": {}}) == []
    with pytest.raises(ValueError, match="must be an array"):
        declaration_paths({"resource_runtime": {"declarations": None}})


def test_addressed_local_query_uses_one_native_cut_without_inventory(tmp_path, monkeypatch):
    from adaos.services.resources.prototype import PrototypeResourceService
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(_bundle())
    sibling = copy.deepcopy(_bundle(title="Another skill"))
    sibling["owner_ref"] = "skill:another"
    sibling["resource_definition"]["resource_type"] = "skill.another.work_items"
    sibling["resource_definition"]["authority"]["binding"] = "another"
    owner.materialize(sibling)
    real_read = LocalCrudResourceService._read_registry
    reads = []
    def read(service):
        reads.append(service.registry_path)
        return real_read(service)
    monkeypatch.setattr(LocalCrudResourceService, "_read_registry", read)
    def forbidden(*_args):
        pytest.fail("addressed lookup expanded unrelated definitions")
    monkeypatch.setattr(LocalCrudResourceService, "definitions", forbidden)
    monkeypatch.setattr(PrototypeResourceService, "definitions", forbidden)
    service = ResourceWorkbenchService(state_dir=tmp_path, local_service=owner)
    result = service.query({"resource_type": "skill.flowboard_skill.work_items",
                            "filters": {"status": "planned"}, "sort": ["title"], "limit": 1})
    assert [r["id"] for r in result["items"]] == ["one"]
    assert len(reads) == 1
    result["definition"]["title"] = "changed by consumer"
    reads.clear()
    assert service.definition("skill.flowboard_skill.work_items")["title"] == "Work items"
    assert len(reads) == 1


@pytest.mark.parametrize("limit", [0, 1])
def test_current_local_query_rejects_a_changed_owner_cut(tmp_path, monkeypatch, limit):
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(_bundle())
    service = ResourceWorkbenchService(state_dir=tmp_path, local_service=owner)
    real_current = LocalCrudResourceService.require_query_current
    def replace_and_check(provider, observation):
        owner.materialize(_bundle(title="A new current declaration"))
        return real_current(provider, observation)
    monkeypatch.setattr(LocalCrudResourceService, "require_query_current", replace_and_check)
    with pytest.raises(ResourceConflict, match="resource_owner_changed_during_observation"):
        service.query({"resource_type": "skill.flowboard_skill.work_items", "limit": limit})
    assert service.traces(resource_type="skill.flowboard_skill.work_items", limit=1)[0]["status"] == "conflict"


def test_local_resource_survives_declaration_refresh_and_supports_crud(tmp_path: Path) -> None:
    local = LocalCrudResourceService(state_dir=tmp_path)
    local.materialize(_bundle())
    workbench = ResourceWorkbenchService(state_dir=tmp_path)

    created = _operate(
        workbench,
        "create",
        payload={"title": "Review result", "status": "in_progress"},
    )["result"]["record"]
    updated = _operate(
        workbench,
        "update",
        record_id=created["id"],
        expected_revision=created["revision"],
        payload={"status": "done"},
    )["result"]["record"]

    refreshed = local.materialize(_bundle(title="Work items v2"))
    queried = workbench.query(
        {
            "schema": "adaos.resource.query.v1",
            "resource_type": "skill.flowboard_skill.work_items",
            "filters": {"status": "done"},
            "search": "review",
            "actor": {"id": "owner:test", "role": "owner"},
        }
    )

    assert refreshed["duplicate"] is False
    assert queried["definition"]["title"] == "Work items v2"
    assert queried["items"] == [updated]
    assert _operate(
        workbench,
        "delete",
        record_id=created["id"],
        expected_revision=updated["revision"],
    )["result"]["deleted"] is True


def test_workbench_reports_only_implemented_local_query_capabilities(tmp_path: Path) -> None:
    bundle = _bundle()
    bundle["resource_definition"]["query"]["cursor"] = True
    bundle["resource_definition"]["query"]["include"] = ["history"]
    LocalCrudResourceService(state_dir=tmp_path).materialize(bundle)
    workbench = ResourceWorkbenchService(state_dir=tmp_path)

    definition = workbench.definition("skill.flowboard_skill.work_items")
    assert definition["query"]["cursor"] is False
    assert definition["query"]["include"] == []
    assert definition["query"]["sort"] == ["title"]
    sorted_items = workbench.query(
        {"resource_type": "skill.flowboard_skill.work_items", "sort": ["title"], "limit": 2}
    )
    assert [item["title"] for item in sorted_items["items"]] == ["Plan release", "Ship release"]
    with pytest.raises(ValueError, match="unsupported resource query sort fields: revision"):
        workbench.query({"resource_type": "skill.flowboard_skill.work_items", "sort": ["revision"]})
    trace = workbench.traces(limit=1)[0]
    assert trace["status"] == "unsupported_query"
    assert trace["readiness"]["unsupported_sort_fields"] == ["revision"]
    with pytest.raises(ValueError, match="unsupported resource query fields: cursor"):
        workbench.query({"resource_type": "skill.flowboard_skill.work_items", "cursor": "next-page"})


def test_identical_local_resource_mount_does_not_take_mutation_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    local = LocalCrudResourceService(state_dir=tmp_path)
    first = local.materialize(_bundle())
    assert first["duplicate"] is False

    monkeypatch.setattr(
        local_resource_module,
        "mutation_lock",
        lambda *_args, **_kwargs: pytest.fail(
            "an identical declaration must remain on the read-only path"
        ),
    )

    duplicate = local.materialize(_bundle())

    assert duplicate["duplicate"] is True


def test_local_resource_rejects_foreign_namespace_conflict_and_schema_break(tmp_path: Path) -> None:
    local = LocalCrudResourceService(state_dir=tmp_path)
    local.materialize(_bundle())

    foreign = copy.deepcopy(_bundle())
    foreign["owner_ref"] = "skill:other_skill"
    foreign["resource_definition"]["authority"]["binding"] = "other_skill"
    with pytest.raises(ValueError, match="must start"):
        local.materialize(foreign)

    incompatible = copy.deepcopy(_bundle())
    incompatible["resource_definition"]["record_schema"]["required"].append("assignee")
    incompatible["resource_definition"]["record_schema"]["properties"]["assignee"] = {
        "type": "string",
        "minLength": 1,
    }
    for item in incompatible["seed"]:
        item["assignee"] = "seed"
    with pytest.raises(ValueError, match="requires migration"):
        local.materialize(incompatible)


def test_local_resource_conflict_and_manifest_activation_contract(tmp_path: Path) -> None:
    skill_dir = tmp_path / "flowboard_skill"
    (skill_dir / "handlers").mkdir(parents=True)
    (skill_dir / "resources").mkdir()
    (skill_dir / "handlers" / "main.py").write_text("def ping():\n    return {'ok': True}\n", encoding="utf-8")
    (skill_dir / "skill.yaml").write_text(
        "\n".join(
            [
                "name: flowboard_skill",
                "version: 0.1.0",
                "resource_runtime:",
                "  declarations:",
                "    - resources/work_items.resource.json",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    declaration = skill_dir / "resources" / "work_items.resource.json"
    declaration.write_text(json.dumps(_bundle(), ensure_ascii=False), encoding="utf-8")

    report = SkillValidationService(get_ctx()).validate_path(skill_dir, install_mode=True)
    assert report.ok is True, [(item.code, item.message) for item in report.issues]

    local = LocalCrudResourceService(state_dir=tmp_path / "state")
    loaded = local.load_manifest(
        "flowboard_skill",
        {"resource_runtime": {"declarations": ["resources/work_items.resource.json"]}},
        artifact_root=skill_dir,
    )
    assert loaded["resource_types"] == ["skill.flowboard_skill.work_items"]

    workbench = ResourceWorkbenchService(state_dir=tmp_path / "state")
    with pytest.raises(ResourceConflict, match="revision conflict"):
        _operate(
            workbench,
            "update",
            record_id="one",
            expected_revision=0,
            payload={"status": "done"},
        )

    declaration.unlink()
    invalid = SkillValidationService(get_ctx()).validate_path(skill_dir, install_mode=True)
    assert "resource_runtime.declaration.missing" in {item.code for item in invalid.issues}
