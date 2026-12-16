from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from adaos.services.resources import local as local_resource_module

from adaos.services.resources import (
    LocalCrudResourceService,
    ResourceConflict,
    ResourceWorkbenchService,
)
from adaos.services.resources.local import declaration_paths
from adaos.services.skill.validation import SkillValidationService
from adaos.services.agent_context import get_ctx
from test_application_invocation_authority import graph, envelope_for  # noqa: F401 - joined invocation fixture
from test_sdk_caller_access import caller_access  # noqa: F401 - shared native policy fixture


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


def test_current_local_query_survives_another_collection_commit(tmp_path, monkeypatch):
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(_bundle())
    other = _bundle(title="Another collection")
    other_type = "skill.flowboard_skill.other_items"
    other["resource_definition"]["resource_type"] = other_type
    owner.materialize(other)
    current = LocalCrudResourceService.require_query_current

    def commit_another_collection(provider, observation):
        other["resource_definition"]["title"] = "Updated collection"
        owner.materialize(other)
        return current(provider, observation)

    monkeypatch.setattr(LocalCrudResourceService, "require_query_current", commit_another_collection)
    workbench = ResourceWorkbenchService(state_dir=tmp_path, local_service=owner)
    resource_type = "skill.flowboard_skill.work_items"
    result = workbench.query({"resource_type": resource_type, "filters": {"status": "planned"}, "limit": 1})
    assert result["trace"]["status"] == "completed"
    assert [item["id"] for item in result["items"]] == ["one"]
    assert owner.definition(other_type)["title"] == "Updated collection"


def test_declared_collection_read_denial_precedes_provider_dispatch(tmp_path, monkeypatch):
    from adaos.services.resources import ResourceAccessDenied
    bundle = _bundle()
    bundle["resource_definition"]["access"]["role_fixtures"]["guest"]["list"] = "denied"
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(bundle)
    service = ResourceWorkbenchService(state_dir=tmp_path)
    def forbidden(*_args, **_kwargs):
        pytest.fail("denied query entered the provider")
    monkeypatch.setattr(ResourceWorkbenchService, "_query_items", forbidden)
    with pytest.raises(ResourceAccessDenied, match="role_guest_denied"):
        service.query({"resource_type": bundle["resource_definition"]["resource_type"],
                       "actor": {"id": "fixture:guest", "role": "guest"}})
    trace = service.traces(limit=1)[0]
    assert trace["status"] == "permission_denied" and trace["access_decision"]["profile"] == "internal_compatibility"


def test_sdk_current_skill_resource_read_uses_native_caller_policy_and_rechecks(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.sdk import resources
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import OWNER, READER
    ctx, path = caller_access
    bundle = _bundle()
    resource_type = "skill.sample.work_items"
    bundle["owner_ref"] = "skill:sample"
    definition = bundle["resource_definition"]
    definition["resource_type"] = resource_type
    definition["authority"]["binding"] = "sample"
    definition["access"]["read"] = {"required_capabilities": ["workspace.read"]}
    local = LocalCrudResourceService(state_dir=tmp_path)
    local.materialize(bundle)
    service = ResourceWorkbenchService(state_dir=tmp_path, local_service=local)
    monkeypatch.setattr(resources, "get_current_skill", lambda: ctx.skill_ctx.get())
    monkeypatch.setattr(resources, "ResourceWorkbenchService", lambda: service)
    with verified_caller(READER, ScopeRef("skill", "sample")):
        assert resources.definition(resource_type)["resource_type"] == resource_type
        result = resources.query(resource_type, limit=1)
        assert [r["id"] for r in result["items"]] == ["one"]
        assert result["trace"]["access_decision"]["profile"] == "verified_skill_scope"
        assert result["trace"]["actor"] == {"id": READER.ref(), "role": "member"}
        assert result["trace"]["subject"] == {"id": READER.ref(), "kind": "user"}
    with verified_caller(None), pytest.raises(PermissionError, match="resource_caller_required"):
        resources.query(resource_type, limit=1)
    with verified_caller(None), pytest.raises(PermissionError, match="resource_caller_required"):
        resources.definition(resource_type)
    with verified_caller(READER, ScopeRef("skill", "another")), pytest.raises(PermissionError, match="resource_capability_denied"):
        resources.query(resource_type, limit=1)
    # The existing access owner changes the real grant between reading the
    # provider and delivering the result. The same current decision refuses.
    original = ResourceWorkbenchService._query_items
    def revoke_after_read(owner, *args, **kwargs):
        result = original(owner, *args, **kwargs)
        PersonalizationAccessService(PersonalizationAccessStore(path), owner=OWNER).revoke_grant("reader-data", actor=OWNER)
        return result
    monkeypatch.setattr(ResourceWorkbenchService, "_query_items", revoke_after_read)
    with verified_caller(READER, ScopeRef("skill", "sample")), pytest.raises(PermissionError, match="resource_capability_denied"):
        resources.query(resource_type, limit=1)
    assert service.traces(limit=1)[0]["status"] == "permission_denied"


def _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access, *, configure=None):
    from adaos.domain.personalization_access import Grant, ScopeRef
    from adaos.sdk import resources
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
    from test_sdk_caller_access import OWNER, READER

    ctx, path = caller_access
    bundle = _bundle()
    resource_type = "skill.sample.work_items"
    bundle["owner_ref"] = "skill:sample"
    definition = bundle["resource_definition"]
    definition["resource_type"] = resource_type
    definition["authority"]["binding"] = "sample"
    if configure:
        configure(definition)
    native = LocalCrudResourceService(state_dir=tmp_path)
    native.materialize(bundle)
    workbench = ResourceWorkbenchService(state_dir=tmp_path, local_service=native)
    policy = PersonalizationAccessService(PersonalizationAccessStore(path), owner=OWNER)

    def grant_writer():
        policy.put_grant(Grant(grant_id="writer-data", subject=READER, scope=ScopeRef("skill", "sample"),
                               capabilities=("workspace.write",), issued_by=OWNER), actor=OWNER)

    monkeypatch.setattr(resources, "get_current_skill", lambda: ctx.skill_ctx.get())
    monkeypatch.setattr(resources, "ResourceWorkbenchService", lambda: workbench)
    return resources, resource_type, native, workbench, policy, grant_writer, bundle


def test_sdk_resource_discovery_describes_actual_current_query_bounds_and_field_search(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import READER
    from adaos.sdk.core.exporter import _public_facade_symbols
    from jsonschema import Draft202012Validator

    sdk, kind, native, _, _, _, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    with verified_caller(READER, ScopeRef("skill", "sample")):
        definition = sdk.definition(kind)
        assert definition == native.definition(kind)
        assert sdk.definition("skill.sample.absent") is None
        metadata = sdk.query(kind, limit=0)
        assert metadata["count"] == 0 and metadata["items"] == [] and metadata["definition"] == definition
        result = sdk.query(kind, search="Plan release", search_fields=["title"], sort=["title"], limit=1)
        assert [item["id"] for item in result["items"]] == ["one"]
        assert sdk.query(kind, search="Plan release", search_fields=["id"], limit=1)["items"] == []
        with pytest.raises(ValueError, match="Scoped search requires unique declared record fields"):
            sdk.query(kind, search="Plan", search_fields=["not_declared"])
        with pytest.raises(ValueError, match="invalid resource.query.v1"):
            sdk.query(kind, search_fields=["title", "title"])
    symbols = {s["name"]: s for s in _public_facade_symbols("compact") if s["name"].startswith("adaos.sdk.resources.")}
    contract = symbols["adaos.sdk.resources.query"]
    assert contract["meta"]["boundedness"]["maximum_items"] == 1000
    assert contract["meta"]["boundedness"]["native_shared_document_parse_bounded_by_result"] is False
    assert contract["meta"]["pagination"] == {"cursor": False, "retained_snapshot": False}
    assert contract["meta"]["runtime_support"]["definition_schema"] == "adaos.resource.definition.v1"
    input_schema = Draft202012Validator(contract["input_schema"])
    assert input_schema.is_valid({"resource_type": kind, "search_fields": ["title"], "limit": 0})
    assert not input_schema.is_valid({"resource_type": kind, "limit": 1001})
    assert not input_schema.is_valid({"resource_type": kind, "search_fields": ["title", "title"]})
    output = Draft202012Validator(contract["output_schema"])
    assert output.is_valid(result) and output.is_valid(metadata)
    assert not output.is_valid({**result, "cursor": "unsupported"})
    definition_symbol = symbols["adaos.sdk.resources.definition"]
    assert definition_symbol["meta"]["runtime_support"]["definition_schema"] == "adaos.resource.definition.v1"
    assert Draft202012Validator(definition_symbol["output_schema"]).is_valid(definition)


def test_sdk_declared_read_recheck_does_not_duplicate_success_audit(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import READER

    def configure(definition):
        definition["access"]["read"] = {"required_capabilities": ["workspace.write"]}

    sdk, kind, _, _, policy, grant_writer, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access, configure=configure)
    grant_writer()
    count = len(policy.list_audit(event_type="policy.allow", limit=200))
    with verified_caller(READER, ScopeRef("skill", "sample")):
        result = sdk.query(kind, limit=1)
        assert result["count"] == 1 and result["trace"]["access_decision"]["required_capabilities"] == ["workspace.write"]
    # The initial declared capability admission is recorded, the second
    # current owner-law observation is not a second successful access event.
    assert len(policy.list_audit(event_type="policy.allow", limit=200)) == count + 1


def test_sdk_resource_command_binds_current_caller_and_never_replays_after_revocation(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import OWNER, READER

    sdk, kind, native, workbench, policy, grant_writer, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    scope = ScopeRef("skill", "sample")
    before = native.snapshot(kind)
    with verified_caller(READER, scope):
        assert sdk.operate(kind, "show", record_id="one")["result"]["record"]["id"] == "one"
        with monkeypatch.context() as guard:
            guard.setattr(LocalCrudResourceService, "operate", lambda *_a, **_kw: pytest.fail("read-only caller entered mutation owner"))
            with pytest.raises(ResourceAccessDenied, match="resource_capability_denied"):
                sdk.operate(kind, "update", record_id="one", payload={"title": "Denied"}, expected_revision=1)
    assert native.snapshot(kind) == before
    grant_writer()
    request = {"record_id": "one", "expected_revision": 1, "payload": {"title": "Written once"}, "idempotency_key": "qualified-update"}
    def allow_audits():
        return len(policy.list_audit(event_type="policy.allow", limit=200))
    # Every accepted command has one initial policy allow audit; the same
    # current pre-effect check must not rewrite another successful audit.
    count = allow_audits()
    with verified_caller(READER, scope):
        first = sdk.operate(kind, "update", **request)
        assert first["result"]["record"]["revision"] == 2
        trace = first["trace"]
        assert trace["actor"] == {"id": READER.ref(), "role": "member"}
        assert trace["subject"] == {"id": READER.ref(), "kind": "user"}
        assert trace["access_decision"]["profile"] == "verified_skill_scope"
        assert trace["access_decision"]["required_capabilities"] == ["workspace.write"]
        assert allow_audits() == count + 1
        replay = sdk.operate(kind, "update", **request)
        assert replay["replayed"] and replay["result"] == first["result"]
        from adaos.sdk.core.exporter import _public_facade_symbols
        from jsonschema import Draft202012Validator
        contract = next(s for s in _public_facade_symbols("compact") if s["name"] == "adaos.sdk.resources.operate")
        assert contract["meta"]["runtime_support"]["mutation_default_permission"] == "workspace.write"
        assert contract["meta"]["runtime_support"]["legacy_receipt"] == "conflict_without_replay"
        schema = Draft202012Validator(contract["output_schema"])
        assert schema.is_valid(first) and schema.is_valid(replay)
    after = native.snapshot(kind)
    assert after["generation"] == before["generation"] + 1
    policy.revoke_grant("writer-data", actor=OWNER)
    with verified_caller(READER, scope), pytest.raises(ResourceAccessDenied, match="resource_capability_denied"):
        sdk.operate(kind, "update", **request)
    assert native.snapshot(kind) == after
    assert workbench.traces(limit=1)[0]["status"] == "permission_denied"


def test_sdk_passive_outcome_reads_one_native_cut_without_effect_or_historical_payload(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import OWNER, READER
    from adaos.sdk.core.exporter import _public_facade_symbols
    from jsonschema import Draft202012Validator

    sdk, kind, native, workbench, policy, grant_writer, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    scope = ScopeRef("skill", "sample")
    request = {"record_id": "one", "expected_revision": 1, "payload": {"title": "Original effect"},
               "idempotency_key": "passive-observation"}
    grant_writer()
    with verified_caller(READER, scope):
        unknown = sdk.observe_operation(kind, "update", **request)
        assert unknown == {"ok": False, "status": "unknown"}
        with pytest.raises(ValueError, match="resource_operation_identity_required"):
            sdk.observe_operation(kind, "update", **{**request, "idempotency_key": "  "})
        first = sdk.operate(kind, "update", **request)
    before = native.registry_path.read_bytes()
    traces, events = workbench.traces(), workbench.events()
    allows = len(policy.list_audit(event_type="policy.allow", limit=200))
    reads = []
    original = LocalCrudResourceService._read_registry

    def read(provider):
        reads.append(provider.registry_path)
        return original(provider)

    with monkeypatch.context() as guard:
        # Reopen the actual retained owner after losing the original reply.
        guard.setattr(sdk, "ResourceWorkbenchService", lambda: ResourceWorkbenchService(state_dir=tmp_path))
        guard.setattr(LocalCrudResourceService, "_read_registry", read)
        guard.setattr(LocalCrudResourceService, "operate", lambda *_a, **_kw: pytest.fail("passive observation executed a command"))
        guard.setattr(LocalCrudResourceService, "_write_registry", lambda *_a, **_kw: pytest.fail("passive observation wrote owner"))
        guard.setattr(local_resource_module, "mutation_lock", lambda *_a, **_kw: pytest.fail("passive observation locked writer"))
        with verified_caller(READER, scope):
            result = sdk.observe_operation(kind, "update", **request)
            assert result == {"ok": True, "status": "completed", "resource_type": kind, "operation_id": "update",
                              "effect_generation": first["result"]["generation"]}
            assert len(reads) == 1
            assert sdk.observe_operation(kind, "update", **{**request, "idempotency_key": "missing"}) == unknown
            with pytest.raises(ResourceConflict, match="different intent"):
                sdk.observe_operation(kind, "update", **{**request, "payload": {"title": "Different"}})
        with verified_caller(OWNER, scope):
            assert sdk.observe_operation(kind, "update", **request) == unknown
    assert native.registry_path.read_bytes() == before
    assert workbench.traces() == traces and workbench.events() == events
    assert len(policy.list_audit(event_type="policy.allow", limit=200)) == allows
    contract = next(s for s in _public_facade_symbols("compact") if s["name"] == "adaos.sdk.resources.observe_operation")
    output = Draft202012Validator(contract["output_schema"])
    assert output.is_valid(result) and output.is_valid(unknown)
    assert not output.is_valid({**result, "result": first["result"]})
    assert not output.is_valid({**unknown, "effect_generation": 2})
    assert contract["meta"]["effects"] == []
    assert contract["meta"]["runtime_support"]["unknown"] == "no_proof_never_retry_authority"
    policy.revoke_grant("writer-data", actor=OWNER)
    with verified_caller(READER, scope), pytest.raises(ResourceAccessDenied, match="resource_capability_denied"):
        sdk.observe_operation(kind, "update", **request)
    assert native.registry_path.read_bytes() == before


def test_sdk_passive_outcome_after_native_retention_eviction_remains_unknown(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.policy.caller import verified_caller
    from adaos.services.resources.operation_receipts import operation_intent
    from test_sdk_caller_access import READER

    sdk, kind, native, _, _, grant_writer, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    grant_writer()
    scope = ScopeRef("skill", "sample")
    request = {"record_id": "one", "expected_revision": 1, "payload": {"title": "Original effect"},
               "idempotency_key": "old-exact-intent"}
    with verified_caller(READER, scope):
        assert sdk.operate(kind, "update", **request)["result"]["generation"] == 2
        assert sdk.observe_operation(kind, "update", **request)["status"] == "completed"
    # Fill the existing native retention through real fixture-owned effects,
    # not a second receipt store or a fake outcome response.
    for revision in range(2, 130):
        payload = {"title": f"Later effect {revision}"}
        intent = operation_intent({"resource_type": kind, "operation_id": "update", "record_id": "one",
            "actor": {"id": READER.ref(), "role": "member"}, "subject": {"id": READER.ref(), "kind": "user"},
            "delegation": {}, "context": {}, "payload": payload, "expected_revision": revision,
            "idempotency_key": f"later-effect-{revision}"})
        native.operate(kind, "update", record_id="one", payload=payload, expected_revision=revision, intent=intent)
    snapshot = native.snapshot(kind)
    assert len(snapshot["operation_receipts"]) == 128 and snapshot["generation"] == 130
    before = native.registry_path.read_bytes()
    monkeypatch.setattr(LocalCrudResourceService, "operate", lambda *_a, **_kw: pytest.fail("expired receipt was retried"))
    with verified_caller(READER, scope):
        assert sdk.observe_operation(kind, "update", **request) == {"ok": False, "status": "unknown"}
    assert native.registry_path.read_bytes() == before


@pytest.mark.parametrize("changed", ["grant", "declaration", "grant_on_conflict"])
def test_sdk_passive_outcome_rechecks_policy_and_owner_before_any_disclosure(tmp_path, monkeypatch, caller_access, changed):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import OWNER, READER

    sdk, kind, native, workbench, policy, grant_writer, bundle = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    grant_writer()
    request = {"record_id": "one", "expected_revision": 1, "payload": {"title": "Original effect"},
               "idempotency_key": "outcome-current-cut"}
    scope = ScopeRef("skill", "sample")
    with verified_caller(READER, scope):
        sdk.operate(kind, "update", **request)
    before, traces, events = native.snapshot(kind), workbench.traces(), workbench.events()
    original = LocalCrudResourceService.observe_operation

    def change_after_read(provider, *args, **kwargs):
        try:
            return original(provider, *args, **kwargs)
        finally:
            if changed.startswith("grant"):
                policy.revoke_grant("writer-data", actor=OWNER)
            else:
                revised = copy.deepcopy(bundle)
                revised["resource_definition"]["title"] = "Changed owner declaration"
                native.materialize(revised)

    monkeypatch.setattr(LocalCrudResourceService, "observe_operation", change_after_read)
    if changed == "grant_on_conflict":
        request["payload"] = {"title": "Different intent"}
    error = ResourceAccessDenied if changed.startswith("grant") else ResourceConflict
    reason = "resource_capability_denied" if error is ResourceAccessDenied else "resource_owner_changed_during_observation"
    with verified_caller(READER, scope), pytest.raises(error, match=reason):
        sdk.observe_operation(kind, "update", **request)
    after = native.snapshot(kind)
    assert after["records"] == before["records"] and after["generation"] == before["generation"]
    assert after["operation_receipts"] == before["operation_receipts"]
    assert workbench.traces() == traces and workbench.events() == events


def test_sdk_passive_outcome_requires_current_collection_read_even_with_command_grant(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import READER

    def configure(definition):
        definition["access"]["role_fixtures"]["member"]["query"] = "denied"

    sdk, kind, native, _, _, grant_writer, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access, configure=configure)
    grant_writer()
    request = {"record_id": "one", "expected_revision": 1, "payload": {"title": "Allowed command"},
               "idempotency_key": "read-denied-outcome"}
    with verified_caller(READER, ScopeRef("skill", "sample")):
        sdk.operate(kind, "update", **request)
        before = native.registry_path.read_bytes()
        monkeypatch.setattr(LocalCrudResourceService, "observe_operation", lambda *_a, **_kw: pytest.fail("receipt read before current collection admission"))
        with pytest.raises(ResourceAccessDenied, match="role_member_denied"):
            sdk.observe_operation(kind, "update", **request)
        assert native.registry_path.read_bytes() == before


def test_local_owner_http_outcome_keeps_existing_exact_result_and_single_cut(tmp_path, monkeypatch):
    from adaos.apps.api import resources as resources_api
    from adaos.domain.personalization_access import SubjectRef

    native = LocalCrudResourceService(state_dir=tmp_path)
    native.materialize(_bundle())
    service = ResourceWorkbenchService(state_dir=tmp_path, local_service=native)
    app = FastAPI()
    app.include_router(resources_api.router, prefix="/api/resources")
    app.dependency_overrides[resources_api._get_service] = lambda: service

    def owner(request: Request):
        request.state.adaos_verified_caller = SubjectRef("user", "http-owner")
        request.state.adaos_owner_node_credential = True

    app.dependency_overrides[resources_api.require_token] = owner
    client = TestClient(app)
    request = {"resource_type": "skill.flowboard_skill.work_items", "operation_id": "update", "record_id": "one",
               "expected_revision": 1, "payload": {"title": "Native HTTP effect"}, "idempotency_key": "http-outcome",
               "actor": {"id": "forged", "role": "owner"}, "subject": {"id": "forged"}}
    observed = client.post("/api/resources/operation-outcome", json=request)
    assert observed.status_code == 200 and observed.json() == {"ok": False, "status": "unknown"}
    written = client.post("/api/resources/operate", json=request)
    assert written.status_code == 200, written.text
    before = native.registry_path.read_bytes()
    reads = []
    original = LocalCrudResourceService._read_registry

    def read(provider):
        reads.append(provider.registry_path)
        return original(provider)

    monkeypatch.setattr(LocalCrudResourceService, "_read_registry", read)
    monkeypatch.setattr(LocalCrudResourceService, "operate", lambda *_a, **_kw: pytest.fail("HTTP outcome executed an effect"))
    observed = client.post("/api/resources/operation-outcome", json=request)
    assert observed.status_code == 200
    assert observed.json() == {"ok": True, "status": "completed", "resource_type": request["resource_type"],
                               "operation_id": "update", "result": written.json()["result"]}
    assert len(reads) == 1 and native.registry_path.read_bytes() == before


@pytest.mark.parametrize("changed", ["grant", "declaration"])
def test_sdk_resource_command_current_owner_boundary_refuses_intervening_change(tmp_path, monkeypatch, caller_access, changed):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import OWNER, READER

    sdk, kind, native, workbench, policy, grant_writer, bundle = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    grant_writer()
    before = native.snapshot(kind)
    original = LocalCrudResourceService.operate
    def change_then_operate(provider, *args, **kwargs):
        if changed == "grant":
            policy.revoke_grant("writer-data", actor=OWNER)
        else:
            revised = copy.deepcopy(bundle)
            revised["resource_definition"]["title"] = "Different current declaration"
            native.materialize(revised)
        return original(provider, *args, **kwargs)
    monkeypatch.setattr(LocalCrudResourceService, "operate", change_then_operate)
    with verified_caller(READER, ScopeRef("skill", "sample")):
        error = ResourceAccessDenied if changed == "grant" else ResourceConflict
        with pytest.raises(error, match="resource_capability_denied" if changed == "grant" else "resource_owner_declaration_changed"):
            sdk.operate(kind, "update", record_id="one", expected_revision=1,
                        payload={"title": "Must not execute"}, idempotency_key="current-boundary")
    after = native.snapshot(kind)
    assert after["records"] == before["records"] and after["generation"] == before["generation"]
    assert after.get("operation_receipts") == before.get("operation_receipts")
    assert workbench.traces(limit=1)[0]["status"] == ("permission_denied" if changed == "grant" else "conflict")


def test_sdk_resource_legacy_internal_receipt_is_fenced_not_replayed_as_qualified_caller(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import OWNER

    sdk, kind, native, _, _, _, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access)
    # Execute the historical no-caller intent shape explicitly, then the
    # upgraded internal SDK must retain the exact existing receipt identity.
    request = {"resource_type": kind, "operation_id": "update", "record_id": "one", "expected_revision": 1,
               "payload": {"title": "Legacy internal effect"}, "idempotency_key": "legacy-internal",
               "actor": {"id": "skill:sample", "role": "member"}}
    first = ResourceWorkbenchService(state_dir=tmp_path).operate(request)
    after = native.snapshot(kind)
    sdk_params = {k: request[k] for k in ("record_id", "expected_revision", "payload", "idempotency_key")}
    with verified_caller(None):
        replay = sdk.operate(kind, "update", **sdk_params)
        assert replay["replayed"] and replay["result"] == first["result"]
        observed = sdk.observe_operation(kind, "update", **sdk_params)
        assert observed["status"] == "completed" and observed["effect_generation"] == first["result"]["generation"]
    with verified_caller(OWNER, ScopeRef("skill", "sample")), pytest.raises(ResourceConflict, match="resource_legacy_receipt_requires_resolution"):
        sdk.operate(kind, "update", **sdk_params)
    with verified_caller(OWNER, ScopeRef("skill", "sample")), pytest.raises(ResourceConflict, match="resource_legacy_receipt_requires_resolution"):
        sdk.observe_operation(kind, "update", **sdk_params)
    assert native.snapshot(kind) == after


def test_sdk_internal_command_cannot_claim_declared_caller_capability(tmp_path, monkeypatch, caller_access):
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    def configure(definition):
        next(op for op in definition["operations"] if op["id"] == "update")["required_capabilities"] = ["workspace.write"]
    sdk, kind, native, _, _, _, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access, configure=configure)
    before = native.snapshot(kind)
    with verified_caller(None), pytest.raises(ResourceAccessDenied, match="resource_caller_required"):
        sdk.operate(kind, "update", record_id="one", payload={"title": "Denied"})
    assert native.snapshot(kind) == before


def test_scoped_mutation_declaration_cannot_substitute_collection_read(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.services.resources import ResourceAccessDenied
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import READER
    def configure(definition):
        next(op for op in definition["operations"] if op["id"] == "update")["required_capabilities"] = ["workspace.read"]
    sdk, kind, native, _, _, _, _ = _sdk_owned_command_fixture(tmp_path, monkeypatch, caller_access, configure=configure)
    before = native.snapshot(kind)
    with verified_caller(READER, ScopeRef("skill", "sample")), pytest.raises(ResourceAccessDenied, match="resource_operation_policy_invalid"):
        sdk.operate(kind, "update", record_id="one", payload={"title": "Denied"})
    assert native.snapshot(kind) == before


def test_sdk_owned_read_keeps_the_exact_accepted_invocation_ceiling(tmp_path, monkeypatch, caller_access, graph):
    from dataclasses import replace
    from types import SimpleNamespace
    from adaos.domain.personalization_access import SubjectRef
    from adaos.sdk import resources
    from adaos.services.applications.invocation_attempt import LocalInvocationAttempt
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import (
        admitted_invocation, invocation_execution_scope, mark_invocation_accepted, verified_invocation,
    )

    ctx, _ = caller_access
    ctx.skill_ctx.get = lambda: SimpleNamespace(name="worker")
    owner = LocalCrudResourceService(state_dir=tmp_path)
    for suffix, required in (("work_items", None), ("restricted_items", "workspace.read")):
        bundle = _bundle()
        bundle["owner_ref"] = "skill:worker"
        definition = bundle["resource_definition"]
        definition["resource_type"] = f"skill.worker.{suffix}"
        definition["authority"]["binding"] = "worker"
        if required:
            definition["access"]["read"] = {"required_capabilities": [required]}
        owner.materialize(bundle)
    service = ResourceWorkbenchService(state_dir=tmp_path, local_service=owner)
    monkeypatch.setattr(resources, "get_current_skill", lambda: ctx.skill_ctx.get())
    monkeypatch.setattr(resources, "ResourceWorkbenchService", lambda: service)
    original = envelope_for(graph)
    envelope = replace(original, permission_id="board.read",
        principal=replace(original.principal, subject=SubjectRef("user", "effective-subject")))
    attempt = LocalInvocationAttempt(envelope)
    with verified_caller(envelope.principal.actor), verified_invocation(
        request_id=envelope.control.request_id, idempotency_key=envelope.control.idempotency_key, webspace_id="desktop",
    ), admitted_invocation(envelope, attempt=attempt), invocation_execution_scope():
        with pytest.raises(PermissionError, match="resource_capability_denied"):
            resources.query("skill.worker.work_items", limit=1)
        mark_invocation_accepted()
        result = resources.query("skill.worker.work_items", limit=1)
        assert result["items"][0]["id"] == "one"
        decision = result["trace"]["access_decision"]
        assert decision["required_capabilities"] == ["board.read"]
        assert decision["admission_bases"] == ["application_invocation_authorized"]
        assert result["trace"]["actor"]["id"] == envelope.principal.actor.ref()
        assert result["trace"]["subject"]["id"] == "user:effective-subject"
        with pytest.raises(PermissionError, match="resource_capability_denied"):
            resources.query("skill.worker.restricted_items", limit=1)
        before = owner.snapshot("skill.worker.work_items")
        with pytest.raises(PermissionError, match="resource_capability_denied"):
            resources.operate("skill.worker.work_items", "update", record_id="one", expected_revision=1,
                              payload={"title": "Read invocation must not mutate"})
        assert owner.snapshot("skill.worker.work_items") == before

    write = replace(original, permission_id="workspace.write",
        principal=replace(original.principal, subject=SubjectRef("user", "effective-writer")))
    with verified_caller(write.principal.actor), verified_invocation(
        request_id=write.control.request_id, idempotency_key=write.control.idempotency_key, webspace_id="desktop",
    ), admitted_invocation(write, attempt=LocalInvocationAttempt(write)), invocation_execution_scope():
        mark_invocation_accepted()
        result = resources.operate("skill.worker.work_items", "update", record_id="one", expected_revision=1,
            payload={"title": "Exact accepted writer"}, idempotency_key="accepted-writer")
        assert result["result"]["record"]["revision"] == 2
        assert result["trace"]["subject"]["id"] == "user:effective-writer"
        assert result["trace"]["access_decision"]["admission_bases"] == ["application_invocation_authorized"]
        observed = resources.observe_operation("skill.worker.work_items", "update", record_id="one", expected_revision=1,
            payload={"title": "Exact accepted writer"}, idempotency_key="accepted-writer")
        assert observed["status"] == "completed" and observed["effect_generation"] == result["result"]["generation"]
    different_subject = replace(write, principal=replace(write.principal, subject=SubjectRef("user", "another-subject")))
    with verified_caller(different_subject.principal.actor), verified_invocation(
        request_id=different_subject.control.request_id, idempotency_key=different_subject.control.idempotency_key, webspace_id="desktop",
    ), admitted_invocation(different_subject, attempt=LocalInvocationAttempt(different_subject)), invocation_execution_scope():
        mark_invocation_accepted()
        assert resources.observe_operation("skill.worker.work_items", "update", record_id="one", expected_revision=1,
            payload={"title": "Exact accepted writer"}, idempotency_key="accepted-writer") == {"ok": False, "status": "unknown"}


def test_sdk_definition_rechecks_actual_owner_after_read_admission(tmp_path, monkeypatch, caller_access):
    from adaos.domain.personalization_access import ScopeRef
    from adaos.sdk import access, resources
    from adaos.services.policy.caller import verified_caller
    from test_sdk_caller_access import READER

    ctx, _ = caller_access
    bundle = _bundle()
    resource_type = "skill.sample.work_items"
    bundle["owner_ref"] = "skill:sample"
    definition = bundle["resource_definition"]
    definition["resource_type"] = resource_type
    definition["authority"]["binding"] = "sample"
    definition["access"]["read"] = {"required_capabilities": ["workspace.read"]}
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(bundle)
    service = ResourceWorkbenchService(state_dir=tmp_path, local_service=owner)
    monkeypatch.setattr(resources, "get_current_skill", lambda: ctx.skill_ctx.get())
    monkeypatch.setattr(resources, "ResourceWorkbenchService", lambda: service)
    original = access.require
    changed = copy.deepcopy(bundle)
    changed["resource_definition"]["title"] = "Current declaration"
    def require(capability):
        decision = original(capability)
        owner.materialize(changed)
        return decision
    monkeypatch.setattr(access, "require", require)
    with verified_caller(READER, ScopeRef("skill", "sample")), pytest.raises(ResourceConflict):
        resources.definition(resource_type)
    monkeypatch.setattr(access, "require", original)
    with verified_caller(READER, ScopeRef("skill", "sample")):
        assert resources.definition(resource_type)["title"] == "Current declaration"


@pytest.mark.parametrize("extension", [
    {"fields": {"title": {"visibility": "owner_only"}}},
    {"rows": {"owner": "current_subject"}},
    {"read": {"required_capabilities": ["workspace.read"], "row_scope": "current_subject"}},
])
def test_scoped_read_refuses_unqualified_field_or_row_policy(tmp_path, extension):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.resources.read_authority import ResourceReadAuthority
    bundle = _bundle()
    definition = bundle["resource_definition"]
    definition["access"].update(extension)
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(bundle)
    service = ResourceWorkbenchService(state_dir=tmp_path)
    authority = ResourceReadAuthority.scoped_skill("flowboard_skill", SubjectRef("user", "reader"), lambda _: None)
    with pytest.raises(PermissionError, match="resource_scoped_policy_unavailable"):
        service.query({"resource_type": definition["resource_type"]}, read_authority=authority)
    assert service.traces(limit=1)[0]["status"] == "permission_denied"
    before = owner.snapshot(definition["resource_type"])
    with pytest.raises(PermissionError, match="resource_scoped_policy_unavailable"):
        service.operate({"resource_type": definition["resource_type"], "operation_id": "update",
                         "record_id": "one", "payload": {"title": "Denied"}}, operation_authority=authority)
    assert owner.snapshot(definition["resource_type"]) == before


def test_scoped_read_does_not_treat_unsupported_role_condition_as_allow(tmp_path):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.resources.read_authority import ResourceReadAuthority
    bundle = _bundle()
    definition = bundle["resource_definition"]
    definition["access"]["role_fixtures"]["member"]["query"] = "approval_required"
    owner = LocalCrudResourceService(state_dir=tmp_path)
    owner.materialize(bundle)
    service = ResourceWorkbenchService(state_dir=tmp_path)
    authority = ResourceReadAuthority.scoped_skill("flowboard_skill", SubjectRef("user", "reader"),
        lambda _: pytest.fail("unqualified read condition reached caller admission"))
    with pytest.raises(PermissionError, match="resource_read_policy_unavailable"):
        service.query({"resource_type": definition["resource_type"]}, read_authority=authority)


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
