"""Native local declaration batching and exact Application/SDK resource binding."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

from adaos.domain.resource_declaration import LocalResourceDeclarationBinding
from adaos.domain.personalization_access import SubjectRef
from adaos.services.artifact_pipeline import ContentAddressedPackageStore
from adaos.services.resources import LocalCrudResourceService, ResourceAccessDenied, ResourceConflict, ResourceWorkbenchService
from adaos.services.resources.read_authority import ResourceReadAuthority
from adaos.services.skill.manager import _runtime_preparation_identity
from test_desktop_access_ingress import authority as desktop_authority  # noqa: F401
from test_exact_invocation_ingress import executor, call, owner_headers  # noqa: F401
from test_invocation_context import build_invocation_world, isolated_projection, issue_modal  # noqa: F401
from test_local_resource_workbench import _bundle


def collection(name: str, *, title: str | None = None):
    return json.loads(json.dumps(_bundle(title=title or name)).replace(
        "flowboard_skill", "worker",
    ).replace("work_items", name))


def resource_type(name: str) -> str:
    return f"skill.worker.{name}"


def test_native_batch_one_write_and_one_unchanged_read(tmp_path, monkeypatch):
    service = LocalCrudResourceService(state_dir=tmp_path)
    bundles = [collection("notes"), collection("tasks")]
    counters = {"reads": 0, "writes": 0}
    read, write = LocalCrudResourceService._read_registry, LocalCrudResourceService._write_registry

    def read_counted(provider):
        counters["reads"] += 1
        return read(provider)

    def write_counted(provider, value):
        counters["writes"] += 1
        return write(provider, value)

    monkeypatch.setattr(LocalCrudResourceService, "_read_registry", read_counted)
    monkeypatch.setattr(LocalCrudResourceService, "_write_registry", write_counted)
    initial = service.materialize_many(bundles, expected_owner_ref="skill:worker")
    assert counters == {"reads": 2, "writes": 1}
    assert [item["state"]["resource_type"] for item in initial] == [resource_type("notes"), resource_type("tasks")]
    assert all(not item["duplicate"] for item in initial)
    before = service.registry_path.read_bytes()
    counters.update(reads=0, writes=0)
    with monkeypatch.context() as patch:
        from adaos.services.resources import local
        patch.setattr(local, "mutation_lock", lambda *_args, **_kwargs: pytest.fail("unchanged batch acquired writer"))
        repeated = service.materialize_many(bundles, expected_owner_ref="skill:worker")
    assert counters == {"reads": 1, "writes": 0}
    assert all(item["duplicate"] for item in repeated)
    assert [item["state"] for item in repeated] == [item["state"] for item in initial]
    assert service.registry_path.read_bytes() == before
    with pytest.raises(ValueError, match="duplicate local resource declaration type"):
        service.materialize_many([bundles[0], bundles[0]])
    assert service.registry_path.read_bytes() == before


def test_batch_changed_declarations_are_atomic_and_preserve_native_receipts(tmp_path):
    service = LocalCrudResourceService(state_dir=tmp_path)
    service.materialize_many([collection("notes"), collection("tasks")])
    workbench = ResourceWorkbenchService(state_dir=tmp_path)
    request = {
        "schema": "adaos.resource.operation.v1", "resource_type": resource_type("notes"),
        "operation_id": "update", "record_id": "one", "expected_revision": 1,
        "payload": {"title": "Persisted change"}, "actor": {"id": "owner:test", "role": "owner"},
        "idempotency_key": "batch-existing-write", "context": {}, "subject": {}, "delegation": {},
    }
    written = workbench.operate(request)["result"]
    previous_notes = service.snapshot(resource_type("notes"))
    previous_tasks = service.snapshot(resource_type("tasks"))
    before = service.registry_path.read_bytes()
    first = collection("notes", title="Renamed notes")
    second = collection("tasks", title="Renamed tasks")
    incompatible = copy.deepcopy(second)
    record_schema = incompatible["resource_definition"]["record_schema"]
    record_schema["required"].append("new_field")
    record_schema["properties"]["new_field"] = {"type": "string"}
    for row in incompatible["seed"]:
        row["new_field"] = "valid new seed"
    with pytest.raises(ValueError, match="schema change requires migration"):
        service.materialize_many([first, incompatible])
    assert service.registry_path.read_bytes() == before
    service.materialize_many([first, second])
    for name, previous, title in (("notes", previous_notes, "Renamed notes"), ("tasks", previous_tasks, "Renamed tasks")):
        current = service.snapshot(resource_type(name))
        assert current["definition"]["title"] == title
        assert current["records"] == previous["records"]
        assert current["generation"] == previous["generation"]
        assert current["seed_digest"] == previous["seed_digest"]
        assert current.get("operation_receipts") == previous.get("operation_receipts")
    assert workbench.observe_operation(request)["result"] == written


@pytest.fixture
def world(tmp_path):
    return build_invocation_world(tmp_path, resource_bundles=[collection("notes"), collection("tasks")])


def test_verified_source_batch_bound_before_native_effect(world, tmp_path):
    package = world.release.project_release.components[0]
    packages = ContentAddressedPackageStore(world.state / "artifact_pipeline/packages")
    exact = packages.verify(package.digest)
    source = tmp_path / "materialized"
    packages.materialize(package.digest, source)
    manifest = json.loads((source / "skill.yaml").read_text(encoding="utf-8"))
    owner = LocalCrudResourceService(state_dir=tmp_path / "local-owner")
    # Both the authored declaration set and every addressed file are derived
    # from the verifier's existing immutable package manifest.
    changed = copy.deepcopy(manifest)
    changed["resource_runtime"]["declarations"].pop()
    with pytest.raises(ValueError, match="resolved resource declarations differ"):
        owner.load_manifest("worker", changed, artifact_root=source, verified_package=exact)
    assert not owner.registry_path.exists()
    second = source / "resources/declaration-1.json"
    original = second.read_bytes()
    second.write_bytes(original + b" ")
    with pytest.raises(ValueError, match="verified resource declaration source changed"):
        owner.load_manifest("worker", manifest, artifact_root=source, verified_package=exact)
    assert not owner.registry_path.exists()
    second.unlink()
    with pytest.raises(ValueError, match="resource declaration not found"):
        owner.load_manifest("worker", manifest, artifact_root=source)
    assert not owner.registry_path.exists()
    second.write_bytes(original)
    result = owner.load_manifest("worker", manifest, artifact_root=source, verified_package=exact)
    assert result["resource_types"] == [resource_type("notes"), resource_type("tasks")]
    binding = LocalResourceDeclarationBinding.from_mapping(result["resource_declaration_binding"])
    assert binding.to_dict() == result["resource_declaration_binding"]
    assert binding.component_ref == "skill:worker"
    assert binding.package_digest == package.digest
    assert binding.package_manifest_digest == package.manifest_digest
    for name, path in (("notes", "resources/declaration-0.json"), ("tasks", "resources/declaration-1.json")):
        witness = binding.declaration(resource_type(name))
        state = owner.snapshot(resource_type(name))
        assert witness.path == path
        assert witness.definition_digest == state["definition_digest"]
        assert witness.declaration_digest == state["declaration_digest"]


def test_verified_empty_set_is_distinct_from_legacy_owner_data(tmp_path):
    world = build_invocation_world(tmp_path, resource_bundles=[])
    package = world.release.project_release.components[0]
    packages = ContentAddressedPackageStore(world.state / "artifact_pipeline/packages")
    exact = packages.verify(package.digest)
    owner = LocalCrudResourceService(state_dir=tmp_path / "retained")
    owner.materialize(collection("retired"))
    manifest = json.loads((world.root / "skill.yaml").read_text(encoding="utf-8"))
    previous = owner.registry_path.read_bytes()
    qualified = owner.load_manifest("worker", manifest, artifact_root=world.root, verified_package=exact)
    legacy = owner.load_manifest("worker", manifest, artifact_root=world.root)
    binding = LocalResourceDeclarationBinding.from_mapping(qualified["resource_declaration_binding"])
    assert binding.declarations == ()
    assert legacy == {"loaded_resource_total": 0, "resource_types": []}
    assert owner.registry_path.read_bytes() == previous
    authority = ResourceReadAuthority.scoped_skill("worker", SubjectRef("user", "fixture"),
        lambda _capability: {"decision": "allow"}, declaration_binding=binding)
    service = ResourceWorkbenchService(state_dir=tmp_path / "retained")
    with pytest.raises(ResourceAccessDenied, match="resource_declaration_not_bound"):
        service.definition(resource_type("retired"), read_authority=authority)
    with pytest.raises(ResourceAccessDenied, match="resource_declaration_not_bound"):
        service.query({"resource_type": resource_type("retired"), "limit": 1}, read_authority=authority)


def test_verified_resource_owner_uses_canonical_package_identity(world, tmp_path):
    from adaos.services.artifact_pipeline import build_artifact_package

    path = world.root / "skill.yaml"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    manifest["name"] = " worker "
    path.write_text(json.dumps(manifest), encoding="utf-8")
    original = world.release.project_release.components[0]
    built = build_artifact_package(world.root, kind="skill", source_ref=original.source_ref)
    packages = ContentAddressedPackageStore(tmp_path / "canonical-package-store")
    packages.put(built.archive_bytes)
    exact = packages.verify(built.ref.digest)
    assert exact.ref.key == "skill:worker"
    owner = LocalCrudResourceService(state_dir=tmp_path / "canonical-resource-owner")
    observed = owner.load_manifest("worker", {**manifest, "name": "worker"},
                                   artifact_root=world.root, verified_package=exact)
    witness = LocalResourceDeclarationBinding.from_mapping(observed["resource_declaration_binding"])
    assert witness.component_ref == "skill:worker"
    assert witness.package_digest == exact.ref.digest
    assert len(witness.declarations) == 2


@pytest.fixture
def qualified(executor):
    """Use the actual existing exact slot activation, not a stubbed binding."""
    package = executor.world.release.project_release.components[0]
    source = ContentAddressedPackageStore(executor.world.state / "artifact_pipeline/packages")
    target = ContentAddressedPackageStore(executor.ctx.paths.state_dir() / "artifact_pipeline/packages")
    target.put(source.read(package.digest), expected_digest=package.digest)
    metadata = executor.env.read_version_metadata(package.version)
    metadata["slots"]["A"]["preparation_identity"] = _runtime_preparation_identity()
    executor.env.write_version_metadata(package.version, metadata)
    assert executor.manager.activate_runtime(
        "worker", version=package.version, slot="A", package_digest=package.digest,
        package_manifest_digest=package.manifest_digest, allow_prepare=False,
    ) == "A"
    return executor


def read_resource(fixture, ref, name, *, direct=False):
    response = fixture.client.post("/api/tools/call", headers=owner_headers(), json={
        "tool": "worker:resource_read", "arguments": {"resource_type": resource_type(name), "direct": direct},
        "invocation_context_ref": ref, "context": {"webspace_id": "desktop"}, "intent": "read", "timeout": 30,
    })
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_prepared_provider_waits_for_activation_through_the_exact_http_path(executor, monkeypatch):
    from adaos.services.applications.runtime_integrity import runtime_slot_observation

    f = executor
    package = f.world.release.project_release.components[0]
    packages = ContentAddressedPackageStore(f.world.state / "artifact_pipeline/packages")
    target = ContentAddressedPackageStore(f.ctx.paths.state_dir() / "artifact_pipeline/packages")
    target.put(packages.read(package.digest), expected_digest=package.digest)
    monkeypatch.setattr(f.manager, "_prepare_runtime_environment", lambda **_: (Path(sys.executable), []))
    f.manager.prepare_runtime(
        "worker", path=f.world.root, version_override=package.version, preferred_slot="A",
        package_digest=package.digest, package_manifest_digest=package.manifest_digest,
    )
    ref = issue_modal(f.world).ref
    assert not f.env.current_selection_marker().exists()

    def observe_unavailable(reason):
        response = call(f, ref, args={"value": 7})
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["reason"] == reason
        assert f.manager.runtime_status("worker")["ready"] is False
        assert runtime_slot_observation(f.ctx.paths.skills_dir(), "worker")["ready"] is False

    observe_unavailable("runtime_activation_pending")
    observed_during_activation = []
    fail_rehydrate = False
    actual_hook = f.manager._invoke_slot_lifecycle_hook

    def observe_hook(**kwargs):
        if kwargs["hook_key"] == "rehydrate" and not kwargs["payload"].get("rollback"):
            assert f.env.current_selection_marker().is_file()
            observe_unavailable("runtime_activation_pending")
            observed_during_activation.append(kwargs["slot"].slot)
            if fail_rehydrate:
                raise RuntimeError("fixture rehydrate failed")
        return actual_hook(**kwargs)

    monkeypatch.setattr(f.manager, "_invoke_slot_lifecycle_hook", observe_hook)

    def activate():
        return f.manager.activate_runtime(
            "worker", version=package.version, slot="A", package_digest=package.digest,
            package_manifest_digest=package.manifest_digest, allow_prepare=False,
        )

    fail_rehydrate = True
    with pytest.raises(RuntimeError, match="fixture rehydrate failed"):
        activate()
    observe_unavailable("runtime_activation_failed")

    fail_rehydrate = False
    for _ in range(2):
        assert activate() == "A"
        response = call(f, ref, args={"value": 7})
        assert response.status_code == 200 and response.json()["result"]["value"] == 7, response.text

    fail_rehydrate = True
    with pytest.raises(RuntimeError, match="fixture rehydrate failed"):
        activate()
    response = call(f, ref, args={"value": 7})
    assert response.status_code == 200 and response.json()["result"]["value"] == 7, response.text
    status = f.manager.runtime_status("worker")
    assert status["lifecycle"]["rollback"]["failed_activation_healthcheck"]["ok"] is False
    assert status["lifecycle"]["healthcheck"] == {"ok": True, "stage": "activate"}
    assert observed_during_activation == ["A"] * 4


@pytest.mark.parametrize("direct", [False, True], ids=["sdk", "direct-workbench"])
def test_actual_immutable_slot_and_accepted_resource_call_use_same_declaration(qualified, direct):
    f = qualified
    ref = issue_modal(f.world).ref
    owner = LocalCrudResourceService(state_dir=f.ctx.paths.state_dir())
    resolved = json.loads(f.slot.resolved_manifest.read_text(encoding="utf-8"))
    binding = LocalResourceDeclarationBinding.from_mapping(resolved["resource_declaration_binding"])
    assert {item.resource_type for item in binding.declarations} == {resource_type("notes"), resource_type("tasks")}
    assert binding.package_digest == f.world.release.project_release.components[0].digest
    for name in ("notes", "tasks"):
        value = read_resource(f, ref, name, direct=direct)
        assert value["ok"] and value["definition"]["title"] == name
        assert [row["id"] for row in value["items"]] == ["one", "two"]
        if direct:
            assert value["trace"]["actor"]["id"] == "user:owner"
            assert value["trace"]["subject"]["id"] == "user:owner"
            assert value["trace"]["access_decision"]["profile"] == "verified_skill_scope"
    request = dict(tool="resource_write", args={
        "resource_type": resource_type("notes"), "record_id": "one", "title": "Saved by exact package",
        "expected_revision": 1, "direct": direct,
    }, request_id="package-bound-resource-write")
    written = call(f, ref, **request)
    assert written.status_code == 200, written.text
    assert written.json()["result"]["result"]["record"]["revision"] == 2
    assert written.json()["result"]["trace"]["actor"]["id"] == "user:owner"
    assert written.json()["result"]["trace"]["subject"]["id"] == "user:owner"
    replay = call(f, ref, **request)
    assert replay.status_code == 200 and replay.headers["X-AdaOS-Idempotency-Replay"] == "1"
    before = owner.snapshot(resource_type("notes"))
    assert before["generation"] == 2 and len(before["operation_receipts"]) == 1
    service = ResourceWorkbenchService(state_dir=f.ctx.paths.state_dir())
    authority = ResourceReadAuthority.scoped_skill("worker", SubjectRef("user", "owner"),
        lambda _capability: {"decision": "allow"}, declaration_binding=binding)
    receipt_request = {
        "resource_type": resource_type("notes"), "operation_id": "update", "record_id": "one",
        "payload": {"title": "Saved by exact package"}, "expected_revision": 1,
        "idempotency_key": "package-bound-resource-write",
    }
    # The scoped passive port retains only effect generation, not historical
    # business payload; this uses the actual SDK mutation's native receipt.
    observed = service.observe_operation(receipt_request, operation_authority=authority)
    assert observed == {"ok": True, "status": "completed", "resource_type": resource_type("notes"),
                       "operation_id": "update", "effect_generation": 2}
    # A formerly declared, deliberately retained native collection is not
    # part of this prepared package's interface.
    owner.materialize(collection("retired"))
    assert read_resource(f, ref, "retired", direct=direct) == {"ok": False, "reason": "resource_declaration_not_bound"}
    owner.materialize(collection("notes", title="Another package declaration"))
    assert read_resource(f, ref, "notes", direct=direct) == {"ok": False, "reason": "resource_owner_declaration_changed"}
    with pytest.raises(ResourceConflict, match="resource_owner_declaration_changed"):
        service.observe_operation(receipt_request, operation_authority=authority)
    assert owner.definition(resource_type("notes"))["title"] == "Another package declaration"
    owner.materialize(collection("notes"))
    assert owner.snapshot(resource_type("notes")) == before
    assert read_resource(f, ref, "notes", direct=direct)["items"][0]["title"] == "Saved by exact package"


def test_direct_workbench_keeps_a_legacy_intent_from_executing_again(qualified):
    f = qualified
    key = "direct-workbench-previous-effect"
    title = "Retained direct effect"
    service = ResourceWorkbenchService(state_dir=f.ctx.paths.state_dir())
    owner = LocalCrudResourceService(state_dir=f.ctx.paths.state_dir())
    service.operate({"resource_type": resource_type("notes"), "operation_id": "update", "record_id": "one",
                     "payload": {"title": title}, "idempotency_key": key,
                     "actor": {"id": "skill:worker", "role": "owner"}})
    previous = owner.snapshot(resource_type("notes"))
    ref = issue_modal(f.world).ref
    response = call(f, ref, tool="resource_write", args={"resource_type": resource_type("notes"),
                    "record_id": "one", "title": title, "expected_revision": None, "direct": True}, request_id=key)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "outcome_unknown"
    assert owner.snapshot(resource_type("notes")) == previous


def test_exact_declaration_change_before_native_writer_never_replays(qualified, monkeypatch):
    f = qualified
    ref = issue_modal(f.world).ref
    owner = LocalCrudResourceService(state_dir=f.ctx.paths.state_dir())
    before = owner.snapshot(resource_type("notes"))
    changed = False
    original = LocalCrudResourceService.operate

    def change_before_native_lock(provider, selected_type, *args, **kwargs):
        nonlocal changed
        assert selected_type == resource_type("notes")
        assert kwargs["expected_declaration_digest"] == before["declaration_digest"]
        assert not changed
        changed = True
        # A new exact declaration can share its effective definition and still
        # be a different authored bundle (including seed bytes).
        other = collection("notes")
        other["seed"][0]["title"] = "Changed seed (never re-applied)"
        provider.materialize(other)
        assert provider.snapshot(selected_type)["definition_digest"] == before["definition_digest"]
        return original(provider, selected_type, *args, **kwargs)

    monkeypatch.setattr(LocalCrudResourceService, "operate", change_before_native_lock)
    request = dict(tool="resource_write", args={
        "resource_type": resource_type("notes"), "record_id": "one", "title": "Must not be written",
        "expected_revision": 1,
    }, request_id="changed-resource-declaration")
    response = call(f, ref, **request)
    assert changed and response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "outcome_unknown"
    assert response.json()["detail"]["attempt"]["accepted"] is True
    again = call(f, ref, **request)
    assert again.status_code == 409 and again.json()["detail"]["code"] == "outcome_unknown"
    assert again.headers["X-AdaOS-Idempotency-Replay"] == "1"
    after = owner.snapshot(resource_type("notes"))
    assert after["records"] == before["records"] and after["generation"] == before["generation"]
    assert after.get("operation_receipts") == before.get("operation_receipts")


def test_executor_rejects_a_mismatched_prepared_declaration_witness(qualified):
    f = qualified
    ref = issue_modal(f.world).ref
    owner = LocalCrudResourceService(state_dir=f.ctx.paths.state_dir())
    before = owner.registry_path.read_bytes()
    resolved = json.loads(f.slot.resolved_manifest.read_text(encoding="utf-8"))
    resolved["resource_declaration_binding"]["package_manifest_digest"] = "sha256:" + "0" * 64
    f.manager._write_resolved_manifest(f.slot, resolved)
    response = call(f, ref, tool="resource_write", args={
        "resource_type": resource_type("notes"), "record_id": "one",
        "expected_revision": 1, "title": "Must not be written",
    }, request_id="wrong-prepared-declaration")
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "binding_mismatch"
    assert response.json()["detail"]["attempt"]["accepted"] is False
    assert owner.registry_path.read_bytes() == before
