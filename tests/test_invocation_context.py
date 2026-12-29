"""Core launch references are actual owner receipts, not Yjs/app hints."""
import asyncio
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import replace
import json
import threading
import time
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from adaos.domain.application import ApplicationRelease
from adaos.domain.application_access import ApplicationPermissionProfile, normalize_application_roles
from adaos.domain.artifact_release import (
    ArtifactSourceRef, ProjectCompositionLock, ProjectMemberLock, ProjectRelease, sha256_digest,
)
from adaos.domain.invocation import InvocationAdmissionError, InvocationPrincipal
from adaos.domain.personalization_access import SubjectRef
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.invocation_context import InvocationContextReferences, InvocationContextService
from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline import ContentAddressedPackageStore, build_artifact_package
from adaos.services.scenario.invocation_surfaces import (
    MaterializedLauncher, local_immutable_ui_source, resolved_launch_surfaces,
)
from adaos.services.scenario.webspace_runtime import canonical_materialization_identity
from adaos.services.yjs import projection_convergence as convergence
from test_application_invocation_authority import add_selected
from test_application_registry_navigation import application, digest, installation, selection
from test_desktop_access_ingress import authority as desktop_authority, credential


@pytest.fixture(autouse=True)
def isolated_projection(monkeypatch):
    for name in ("_projections", "_navigations", "_navigation_requests", "_browser_navigation_sequences"):
        monkeypatch.setattr(convergence, name, OrderedDict())


def principal(user="owner", session=None):
    subject = SubjectRef("user", user)
    actor = SubjectRef("session", session) if session else subject
    return InvocationPrincipal(actor, subject, f"session:{session}" if session else None)


def operation_profile():
    return ApplicationPermissionProfile.from_mapping({
        "schema": "adaos.application.permission_profile.v1",
        "required": [
            {"id": "workspace.read", "purpose": "Read fixture state"},
            {"id": "workspace.write", "purpose": "Write fixture state"},
            {"id": "storage.blob", "purpose": "Store fixture attachments"},
        ],
        "optional": [],
    })


def operation_roles(profile):
    return normalize_application_roles([{
        "id": "operator", "title": "Operator", "grants": ["app.view", "app.write"],
        "assignable_to": ["owner", "member"], "requires_permissions": [],
    }], known_permissions=profile.flat_permissions)


@pytest.fixture
def world(tmp_path, request):
    return build_invocation_world(tmp_path, durable_tool=getattr(request, "param", False))


def build_invocation_world(tmp_path, *, logical_operations=False, invalid_logical_output=False,
                           resource_bundles=None, durable_tool=False, partition_reads=False, file_mount_tools=False,
                           roleless=False, optional_mount_read=False):
    state = tmp_path / "state"
    store = ApplicationStore(state)
    host, host_release = add_selected(store, "desktop-host", presentation="web_desktop", room="desktop")
    source = ArtifactSourceRef(
        forge="github", repository="example/launcher", revision="a" * 40, path_scope=("skills/worker/",),
    )
    root = tmp_path / "worker"
    root.mkdir()
    tools = []
    for tool, effect, permission, capability in (
        ("read", "read_only", "workspace.read", "app.view"),
        ("write", "local_write", "workspace.write", "app.write"),
        ("upload", "local_write", "workspace.write", "app.write"),
        ("read_attachment", "read_only", "workspace.read", "app.view"),
    ):
        tools.append({
            "name": tool, "entry": f"handlers.main:{tool}", "side_effects": effect,
            "permissions": [permission, "storage.blob"],
            "application_access": {"permission": permission, "capability": capability},
            **({"input_schema": {
                "type": "object",
                "properties": {
                    "value": {},
                    "delay": {"type": "number"},
                    "period": {
                        "type": "object", "required": ["start", "end"],
                        "properties": {
                            "start": {"type": "string", "format": "date"},
                            "end": {"type": "string", "format": "date"},
                        },
                        "additionalProperties": False,
                    },
                },
                "additionalProperties": False,
            }} if tool == "write" else {}),
        })
    if durable_tool:
        tools.append({
            "name": "recover", "entry": "handlers.main:recover", "side_effects": "local_write",
            "permissions": ["workspace.write"], "durable_replay": True,
            "application_access": {"permission": "workspace.write", "capability": "app.write"},
        })
    if logical_operations:
        # Logical operation ids deliberately differ from physical tool names.
        # Both schemas are authored on the exact skill package and compiled
        # into its portable capability by the real package verifier.
        tools[0]["input_schema"] = {
            "type": "object", "properties": {"value": {}, "require_other": {"type": "boolean"}},
            "additionalProperties": False,
        }
        if partition_reads:
            tools[0]["input_schema"]["properties"]["resource_ref"] = {"type": "string"}
            tools[0]["application_access"]["resource_argument"] = "resource_ref"
        tools[0]["output_schema"] = {
            "type": "object", "required": ["value", "application", "invocation_id"],
        }
        tools[1]["output_schema"] = {
            "type": "object", "required": ["count", "value", "invocation_id"],
            "properties": {"count": {"type": "string" if invalid_logical_output else "integer"}},
        }
        operations = [{"operation_id": "value.read", "tool": "read", "errors": ["permission_denied"]},
                      {"operation_id": "value.write", "tool": "write", "errors": ["permission_denied"]}]
        capability_ref = "capability:fixture.worker.operations"
        if file_mount_tools:
            from adaos.services.storage.file_mounts import FILES_CAPABILITY

            capability_ref = FILES_CAPABILITY
            operations = []
            for operation, tool, required_result in (
                ("directory.list", "mount_list", "items"), ("file.read", "mount_read", "data_base64"),
            ):
                operations.append({"operation_id": operation, "tool": tool, "errors": ["permission_denied"]})
                tools.append({
                    "name": tool, "entry": f"handlers.main:{tool}", "side_effects": "read_only",
                    "permissions": ["workspace.read"],
                    "application_access": {"permission": "workspace.read", "capability": "app.view",
                                           "resource_argument": "resource_ref"},
                    "input_schema": {"type": "object", "required": ["resource_ref", "relative"],
                        "properties": {"resource_ref": {"type": "string"}, "relative": {"type": "string"}},
                        "additionalProperties": False},
                    "output_schema": {"type": "object", "required": [required_result]},
                })
        contracts = root / "contracts"
        contracts.mkdir()
        (contracts / "provider.cbs.yaml").write_text(json.dumps({
            "schema": "adaos.cbs.provider_authoring.v1",
            "authorship": {"origin": "human_authored"},
            "capability": {
                "ref": capability_ref, "version": "1.0.0",
                "title": "Fixture worker operations",
                "operations": operations,
                "authority_requirements": ["workspace.read", "workspace.write"],
                "conformance_refs": ["test:logical_invocation"],
            },
            "binding": {
                "ref": "binding-definition:fixture.worker.tools", "version": "1.0.0",
                "entry_protocol": "adaos.skill.tools.v1", "logical_entrypoint": "fixture.worker",
                "physical_member": "handlers/main.py", "modes": ["production"],
            },
        }), encoding="utf-8")
    resource_runtime = {}
    if resource_bundles is not None:
        resource_dir = root / "resources"
        resource_dir.mkdir()
        paths = []
        for number, bundle in enumerate(resource_bundles):
            path = f"resources/declaration-{number}.json"
            (root / path).write_text(json.dumps(bundle), encoding="utf-8")
            paths.append(path)
        resource_runtime = {"resource_runtime": {"declarations": paths}}
        for tool, effect, permission, capability in (
            ("resource_read", "read_only", "workspace.read", "app.view"),
            ("resource_write", "local_write", "workspace.write", "app.write"),
        ):
            tools.append({
                "name": tool, "entry": f"handlers.main:{tool}", "side_effects": effect,
                "permissions": [permission], "application_access": {"permission": permission, "capability": capability},
            })
    # JSON is also a valid YAML document. Build and materialize the actual
    # immutable package rather than testing a fabricated tool-manager result.
    (root / "skill.yaml").write_bytes(json.dumps({
        "name": "worker", "version": "1.0.0", "capabilities": ["workspace.read", "workspace.write", "storage.blob"],
        "tools": tools, **resource_runtime,
    }).encode())
    handlers = root / "handlers"
    handlers.mkdir()
    (handlers / "__init__.py").write_bytes(b"")
    (handlers / "main.py").write_text(
        """from adaos.sdk import access
from adaos.sdk.data import blob
from adaos.services.agent_context import get_ctx
import time

def read(value=None, require_other=False, resource_ref=None):
    access.require("workspace.read")
    if require_other:
        access.require("workspace.write")
    app = access.application()
    invocation = access.invocation()
    return {"value": value, "application": app["application_id"],
            "provider": app["provider_application_id"], "invocation_id": invocation["invocation_id"],
            "modal_ref": invocation["modal_ref"], "caller": access.caller(),
            **({"logical_target": invocation["logical_target"]} if "logical_target" in invocation else {})}

def write(value=None, delay=0, period=None):
    access.require("workspace.write")
    path = get_ctx().paths.state_dir() / "fixture-write-count.txt"
    count = int(path.read_text() or "0") if path.is_file() else 0
    path.write_text(str(count + 1))
    if delay:
        time.sleep(float(delay))
    return {"count": count + 1, "value": value, "period": period, "invocation_id": access.invocation()["invocation_id"]}

def upload():
    access.require("workspace.write")
    return blob.put_upload()

def read_attachment(ref):
    access.require("workspace.read")
    blob.read_bytes(ref)
    return {"ok": True, "ref": ref}
""", encoding="utf-8")
    if file_mount_tools:
        with (handlers / "main.py").open("a", encoding="utf-8") as stream:
            stream.write("""
from adaos.sdk.providers import file_mounts

def mount_list(resource_ref, relative):
    return file_mounts.list_directory(relative)

def mount_read(resource_ref, relative):
    return file_mounts.read_range(relative)
""")
    if durable_tool:
        with (handlers / "main.py").open("a", encoding="utf-8") as stream:
            stream.write("""
def recover(value):
    import json
    from adaos.sdk import continuations

    identity = access.invocation()
    key = identity["idempotency_key"]
    previous = continuations.get(key)
    receipt = continuations.defer_current(key=key, retry_after_s=1, ttl_s=120)
    if previous is not None:
        assert previous["id"] == receipt["id"]
    if continuations.is_replay():
        path = get_ctx().paths.state_dir() / "fixture-resumed.json"
        path.write_text(json.dumps({"value": value, "identity": identity}), encoding="utf-8")
        continuations.complete(key)
    return receipt
""")
    if resource_bundles is not None:
        with (handlers / "main.py").open("a", encoding="utf-8") as stream:
            stream.write("""
def resource_read(resource_type, limit=10, direct=False):
    from adaos.sdk import resources
    from adaos.services.resources import ResourceAccessDenied, ResourceConflict, ResourceWorkbenchService
    try:
        if direct:
            service = ResourceWorkbenchService()
            return service.query({"resource_type": resource_type, "limit": limit,
                "actor": {"id": "skill:worker", "role": "owner"}})
        return {"ok": True, "definition": resources.definition(resource_type),
                "items": resources.query(resource_type, limit=limit)["items"]}
    except (ResourceAccessDenied, ResourceConflict) as exc:
        return {"ok": False, "reason": str(exc)}

def resource_write(resource_type, record_id, title, expected_revision, direct=False):
    from adaos.sdk import resources
    if direct:
        from adaos.services.resources import ResourceWorkbenchService
        return ResourceWorkbenchService().operate({
            "resource_type": resource_type, "operation_id": "update", "record_id": record_id,
            "payload": {"title": title}, "expected_revision": expected_revision,
            "idempotency_key": access.invocation()["idempotency_key"],
            "actor": {"id": "skill:worker", "role": "owner"},
        })
    return resources.operate(resource_type, "update", record_id=record_id,
        payload={"title": title}, expected_revision=expected_revision,
        idempotency_key=access.invocation()["idempotency_key"])
""")
    ui = {
        "apps": [{"id": "worker_app", "title": "Worker", "launchModal": "worker_modal"}],
        "registry": {"modals": {"worker_modal": {"title": "Worker", "schema": {"widgets": []}}}},
    }
    ui_source = json.dumps(ui, sort_keys=True).encode()
    (root / "webui.json").write_bytes(ui_source)
    built = build_artifact_package(root, kind="skill", source_ref=source)
    ContentAddressedPackageStore(state / "artifact_pipeline/packages").put(built.archive_bytes)
    package = built.ref
    app = replace(application("modal-app", "unused"), entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "worker_app"},
    ))
    lock = ProjectCompositionLock(
        project_definition_digest=digest("modal-app-project"), profiles=("adaos.demo.v1",),
        members=(ProjectMemberLock(package.key, package.digest, "primary", "application", "bound", ("presents",)),),
        project_dependencies=(),
        entrypoints=({"id": "main", "presentation": "worker_app", "default": True},),
        compatibility={}, lifecycle={},
    )
    profile = operation_profile()
    if optional_mount_read:
        declaration = profile.to_dict()
        declaration["required"] = [item for item in declaration["required"] if item["id"] != "workspace.read"]
        declaration["optional"] = [{"id": "workspace.read", "purpose": "Read a connected folder", "approval_policy": "ask_in_context"}]
        profile = ApplicationPermissionProfile.from_mapping(declaration)
    project = ProjectRelease(
        project_id=app.legacy_project_id, version=package.version, source_ref=source,
        components=(package,), composition_lock=lock, permissions=profile.flat_permissions,
    ).seal()
    release = ApplicationRelease(
        application_id=app.application_id, publisher_ref=app.publisher_ref,
        project_release=project, accepted_candidate_id="modal-candidate",
        acceptance_evidence=({"status": "passed"},), provenance_refs=(project.release_digest,),
        permission_profile=profile, application_roles=() if roleless else operation_roles(profile),
    )
    store.save_application(app, expected_revision=0)
    store.put_release(release)
    store.save_installation(installation(release), expected_revision=0)
    store.save_runtime_selection(selection(release, trial=False), expected_revision=0)
    ApplicationRegistryProjection(state).navigation.rebuild(store)
    surface = MaterializedLauncher(
        "worker_app", "worker_app", "node:local:worker_modal", "worker_modal",
        "skill:worker", sha256_digest(ui_source),
    )
    identity = canonical_materialization_identity(
        webspace_id="desktop", scenario_id="web_desktop", user_id="guest",
        application_id=host.application_id, application_release_digest=host_release.release_digest,
    )
    contract = {
        "scenario_id": "web_desktop", "generation": "g1", "payload_hash": "payload",
        "complete": True, "identity": identity,
    }
    convergence.publish("desktop", contract, launch_surfaces=[surface.to_dict()])
    service = InvocationContextService(
        state, references=InvocationContextReferences(), observe=convergence.invocation_surface,
    )
    return SimpleNamespace(state=state, store=store, host=host, host_release=host_release,
                           app=app, release=release, surface=surface, service=service,
                           contract=contract, ui=ui, ui_source=ui_source, root=root)


def issue_modal(world, who=None, **claims):
    return world.service.issue(
        who or principal(), webspace_id="desktop", generation="g1", scenario_id="web_desktop",
        modal_id=world.surface.modal_id, launcher_id=world.surface.launcher_id, **claims,
    )


def test_actual_frozen_launcher_package_not_desktop_is_invoking_application(world, monkeypatch):
    issued = issue_modal(world)
    assert issued.launch.application.application_id == "modal-app"
    assert issued.launch.origin.scenario_id == "web_desktop"
    assert issued.launch.origin.presentation_ref == "worker_app"
    assert issued.launch.origin.modal_ref == world.surface.modal_id
    assert issued.launch.application.release_digest == world.release.release_digest
    # The admitted context lookup is addressed; no second owner discovery.
    monkeypatch.setattr(world.service.authority.navigation, "lookup",
                        lambda *a, **kw: pytest.fail("launch ref must not reverse-discover owner"))
    launch, selected = world.service.resolve(issued.ref, principal(), webspace_id="desktop")
    assert launch == issued.launch and selected.identity == launch.application
    assert "principal" not in issued.to_dict() and "grant" not in str(issued.to_dict())
    assert "_launch_surfaces" not in convergence.snapshot("desktop")


def test_page_context_and_modal_context_are_distinct(world):
    page = world.service.issue(principal(), webspace_id="desktop", generation="g1", scenario_id="web_desktop")
    modal = issue_modal(world)
    assert page.launch.application.application_id == "desktop-host"
    assert modal.launch.application.application_id == "modal-app"
    assert page.launch.origin.materialization_digest != modal.launch.origin.materialization_digest
    with pytest.raises(InvocationAdmissionError, match="application_claim_mismatch"):
        issue_modal(world, claimed_application_id="desktop-host")
    with pytest.raises(InvocationAdmissionError, match="application_claim_mismatch"):
        world.service.resolve(modal.ref, principal(), webspace_id="desktop", claimed_application_id="desktop-host")


def test_launch_reference_is_bound_to_actor_session_scope_and_subject(world):
    issued = issue_modal(world, principal("owner", "s1"))
    for other in (principal("owner", "s2"), principal("other", "s1"), principal("owner")):
        with pytest.raises(InvocationAdmissionError, match="launch_principal_mismatch"):
            world.service.resolve(issued.ref, other, webspace_id="desktop")
    with pytest.raises(InvocationAdmissionError, match="launch_scope_mismatch"):
        world.service.resolve(issued.ref, principal("owner", "s1"), webspace_id="other")
    with pytest.raises(InvocationAdmissionError, match="launch_scope_mismatch"):
        world.service.resolve(issued.ref, principal("owner", "s1"), webspace_id="desktop", claimed_generation="g2")
    assert world.service.resolve(issued.ref, principal("owner", "s1"), webspace_id="desktop")[0] == issued.launch


def test_private_materialization_cannot_issue_another_subjects_context(world):
    private = {**world.contract, "identity": {**world.contract["identity"], "user_id": "owner"}}
    convergence.publish("desktop", private, launch_surfaces=[world.surface.to_dict()])
    with pytest.raises(InvocationAdmissionError, match="materialization_subject_mismatch"):
        issue_modal(world, principal("other"))
    assert issue_modal(world, principal("owner", "s")).launch.subject.id == "owner"


def test_renderer_receipt_requires_actual_immutable_ui_package_bytes(world):
    changed = replace(world.surface, ui_source_digest=digest("other-ui"))
    convergence.publish("desktop", world.contract, launch_surfaces=[changed.to_dict()])
    with pytest.raises(InvocationAdmissionError, match="launcher_ui_package_changed"):
        issue_modal(world)
    foreign = replace(world.surface, component_ref="skill:unrelated")
    convergence.publish("desktop", world.contract, launch_surfaces=[foreign.to_dict()])
    with pytest.raises(InvocationAdmissionError, match="launcher_component_not_owned"):
        issue_modal(world)


def test_raw_room_publication_cannot_mint_or_replace_core_origin(world):
    issued = issue_modal(world)
    convergence.publish("desktop", world.contract)  # exact trusted reuse
    assert world.service.resolve(issued.ref, principal(), webspace_id="desktop")[0] == issued.launch
    convergence.publish("desktop", {**world.contract, "payload_hash": "different"})
    with pytest.raises(InvocationAdmissionError, match="materialization_origin_unqualified"):
        issue_modal(world)


def test_persisted_yjs_projection_retains_exact_resolver_origin_with_omitted_nulls(world):
    from y_py import YDoc, apply_update, encode_state_as_update

    from adaos.services.scenario.webspace_runtime import _set_map_value_if_changed
    from adaos.services.yjs.gateway_ws import _room_branch_items

    contract = {**world.contract, "identity": {**world.contract["identity"], "revision": None}}
    convergence.publish("desktop", contract, launch_surfaces=[world.surface.to_dict()])
    issued = issue_modal(world)
    source = YDoc()
    with source.begin_transaction() as transaction:
        _set_map_value_if_changed(source.get_map("runtime"), transaction, "materialization", contract)
    restored = YDoc()
    apply_update(restored, encode_state_as_update(source))
    projection = dict(_room_branch_items(restored.get_map("runtime").get("materialization")))
    assert "revision" not in tuple(projection["identity"].keys())
    convergence.publish("desktop", projection)

    assert world.service.resolve(issued.ref, principal(), webspace_id="desktop")[0] == issued.launch
    assert issue_modal(world).launch.origin.materialization_digest == issued.launch.origin.materialization_digest

    # A missing non-null field describes a different resolver identity.
    changed = {**contract, "identity": {**contract["identity"], "revision": "next"}}
    convergence.publish("desktop", changed, launch_surfaces=[world.surface.to_dict()])
    convergence.publish("desktop", projection)
    with pytest.raises(InvocationAdmissionError, match="materialization_origin_unqualified"):
        issue_modal(world)


def test_navigation_fence_and_current_installation_invalidate_reference(world):
    issued = issue_modal(world)
    convergence.claim_navigation("desktop", "next")
    with pytest.raises(InvocationAdmissionError, match="navigation_pending"):
        world.service.resolve(issued.ref, principal(), webspace_id="desktop")
    assert convergence.complete_retained_navigation("desktop", "next", "web_desktop")
    assert world.service.resolve(issued.ref, principal(), webspace_id="desktop")[0] == issued.launch
    world.store.save_installation(installation(world.release, revision=2), expected_revision=1)
    with pytest.raises(InvocationAdmissionError, match="application_runtime_changed"):
        world.service.resolve(issued.ref, principal(), webspace_id="desktop")


def test_native_room_incarnation_fences_existing_launch_reference(world):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    issued = issue_modal(world)
    channel = ApplicationRuntimeChannel(world.state, world.app.application_id)
    initial = channel.read_snapshot()
    placement = initial.placement("desktop")
    channel.select(replace(placement, webspace_id="other-room"), expected_revision=0,
                   join_existing=True, expected_edition_revision=initial.edition_revision)
    before = channel.read_snapshot()
    assert before.placement_generation("desktop") == initial.placement_generation("desktop")
    assert world.service.resolve(issued.ref, principal(), webspace_id="desktop")[0] == issued.launch

    assert channel.detach_placement(placement, expected_channel=before.review_payload()) == "detached"
    channel.select(placement, expected_revision=0, join_existing=True, expected_edition_revision=before.edition_revision)
    after = channel.read_snapshot()
    assert after.placement("desktop") == placement
    assert after.placement_generation("desktop") > before.placement_generation("desktop")
    with pytest.raises(InvocationAdmissionError, match="application_runtime_changed"):
        world.service.resolve(issued.ref, principal(), webspace_id="desktop")


def publish_native_host(world, generation):
    from adaos.services.applications.runtime_selection import selected_application

    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: world.state))
    observations = []
    selected_application(
        ctx, "desktop", "scenario", "web_desktop", workspace_is_dev=False, require_addressed=True,
        authority_observation=observations,
    )
    (observed,) = observations
    assert observed.admission(world.state, world.store)["admission"] == "admitted"
    identity = canonical_materialization_identity(
        webspace_id="desktop", scenario_id="web_desktop", user_id="guest",
        application_id=world.host.application_id, application_release_digest=world.host_release.release_digest,
        runtime_authority_digest=observed.digest,
    )
    convergence.publish(
        "desktop", {**world.contract, "generation": generation, "identity": identity},
        launch_surfaces=[world.surface.to_dict()],
    )
    return observed


@pytest.mark.parametrize("surface", ["page", "modal"])
def test_stale_materialized_runtime_cannot_issue_a_fresh_launch(world, surface):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    def issue(generation):
        return world.service.issue(
            principal(), webspace_id="desktop", generation=generation, scenario_id="web_desktop", **(
                {"modal_id": world.surface.modal_id, "launcher_id": world.surface.launcher_id}
                if surface == "modal" else {}
            ),
        )

    publish_native_host(world, "g1")
    first = issue("g1")
    expected_application = world.host if surface == "page" else world.app
    assert first.launch.application.application_id == expected_application.application_id
    channel = ApplicationRuntimeChannel(world.state, world.host.application_id)
    initial = channel.read_snapshot()
    placement = initial.placement("desktop")
    channel.select(replace(placement, webspace_id="other-room"), expected_revision=0,
                   join_existing=True, expected_edition_revision=initial.edition_revision)
    assert issue("g1").launch.application == first.launch.application
    before = channel.read_snapshot()
    assert channel.detach_placement(placement, expected_channel=before.review_payload()) == "detached"
    channel.select(placement, expected_revision=0, join_existing=True, expected_edition_revision=before.edition_revision)
    after = channel.read_snapshot()
    assert after.placement("desktop") == placement
    assert after.placement_generation("desktop") > before.placement_generation("desktop")

    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        issue("g1")
    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        world.service.resolve(first.ref, principal(), webspace_id="desktop")

    publish_native_host(world, "g2")
    assert issue("g2").launch.application.application_id == expected_application.application_id


def test_current_implicit_materialization_can_host_a_declared_modal(world):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.runtime_selection import InstalledApplicationAuthority

    channel = ApplicationRuntimeChannel(world.state, world.host.application_id)
    stored = channel.read_snapshot()
    placement = stored.placement("desktop")
    assert channel.detach_placement(placement, expected_channel=stored.review_payload()) == "detached"
    observation = publish_native_host(world, "g1")
    assert isinstance(observation.authority, InstalledApplicationAuthority)
    issued = issue_modal(world)
    assert issued.launch.application.application_id == world.app.application_id
    assert world.service.resolve(issued.ref, principal(), webspace_id="desktop")[0] == issued.launch


@pytest.mark.parametrize("trial", [False, True])
def test_page_runtime_qualification_reuses_the_launch_authority_reads(world, monkeypatch, trial):
    from collections import Counter
    from contextlib import contextmanager

    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    if trial:
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

        release = world.host_release
        TrialActivationStore(world.state / "artifact_pipeline/trial-activations").save({
            "schema": "adaos.trial.activation.v1", "status": "active", "data_mode": "empty",
            "candidate_ref": {"candidate_id": release.accepted_candidate_id, "release_digest": release.release_digest},
            "runtime_binding": {"authority": "immutable_candidate", "kind": "isolated_trial_workspace",
                                "path": str(world.root), "workspace_lock_digest": digest("trial-workspace")},
            "package_refs": [item.to_dict() for item in release.project_release.components],
        })
        world.store.save_runtime_selection(selection(release, trial=True, revision=2), expected_revision=1)

    original_connection = ApplicationRuntimeChannel._connection
    original_release = ApplicationStore._release_record_bytes
    counts = Counter()

    @contextmanager
    def channel_connection(owner, **options):
        counts["native_channel"] += 1
        with original_connection(owner, **options) as con:
            yield con

    def release_read(store, application_id, release_digest):
        counts["immutable_release"] += 1
        return original_release(store, application_id, release_digest)

    monkeypatch.setattr(ApplicationRuntimeChannel, "_connection", channel_connection)
    monkeypatch.setattr(ApplicationStore, "_release_record_bytes", release_read)

    def exercise_launch(generation):
        counts.clear()
        issued = world.service.issue(principal(), webspace_id="desktop", generation=generation, scenario_id="web_desktop")
        issue_reads = dict(counts)
        counts.clear()
        resolved, _ = world.service.resolve(issued.ref, principal(), webspace_id="desktop")
        assert resolved == issued.launch
        resolve_reads = dict(counts)
        return issue_reads, resolve_reads

    baseline = exercise_launch("g1")
    publish_native_host(world, "g2")
    assert baseline == (
        {"native_channel": 2, "immutable_release": 2},
        {"native_channel": 1, "immutable_release": 1},
    )
    assert exercise_launch("g2") == (
        {"native_channel": 1, "immutable_release": 1},
        {"native_channel": 1, "immutable_release": 1},
    )


def test_bound_page_launch_uses_the_transition_fence_from_its_native_cut(world, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep

    publish_native_host(world, "g1")
    issued = world.service.issue(principal(), webspace_id="desktop", generation="g1", scenario_id="web_desktop")
    channel = ApplicationRuntimeChannel(world.state, world.host.application_id)
    snapshot = channel.read_snapshot()
    with pytest.raises(RuntimeChannelConflict):
        ApplicationRuntimeTransition(channel).run(
            "bound-launch-pending", contract_digest=digest("launch-transition"), expected=snapshot.placements,
            expected_channel=snapshot.review_payload(), target=snapshot.selected_edition,
            steps=[TransitionStep("verify", lambda _: {"ok": False})],
        )

    def unexpected_reopen(_owner):
        pytest.fail("Exact launch reopened the native channel's transition ledger")

    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions", unexpected_reopen)
    with pytest.raises(InvocationAdmissionError, match="runtime_admission_unavailable"):
        world.service.issue(principal(), webspace_id="desktop", generation="g1", scenario_id="web_desktop")
    with pytest.raises(InvocationAdmissionError, match="runtime_admission_unavailable"):
        world.service.resolve(issued.ref, principal(), webspace_id="desktop")


def test_bound_page_launch_rechecks_publication_after_reading_native_authority(world, monkeypatch):
    publish_native_host(world, "g1")
    selected = world.service.authority.selected

    def select_and_replace_publication(*args, **kwargs):
        current = selected(*args, **kwargs)
        convergence.publish("desktop", {**world.contract, "generation": "g2"}, launch_surfaces=[])
        return current

    monkeypatch.setattr(world.service.authority, "selected", select_and_replace_publication)
    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        world.service.issue(principal(), webspace_id="desktop", generation="g1", scenario_id="web_desktop")


def test_first_reads_use_the_committed_navigation_while_rebuild_finishes(world, monkeypatch):
    from adaos.services.scenario import webspace_runtime

    record = {"pending": True, "status": "running", "action": "scenario_switch_rebuild",
              "scenario_id": "web_desktop", "request_id": "new-navigation"}
    monkeypatch.setattr(webspace_runtime._RUNTIME.tasks, "get_record", lambda *_: record)
    observe = webspace_runtime.observe_invocation_materialization
    convergence.claim_navigation("desktop", "new-navigation")
    # The previous render remains unqualified until the new navigation commits.
    with pytest.raises(InvocationAdmissionError, match="navigation_pending"):
        observe("desktop", "g1", "web_desktop")
    committed = {**world.contract, "generation": "g2", "navigation_id": "new-navigation"}
    convergence.publish("desktop", committed, launch_surfaces=[world.surface.to_dict()])
    assert observe("desktop", "g2", "web_desktop").generation == "g2"
    assert observe("desktop", "g2", "web_desktop", modal_id=world.surface.modal_id).launcher == world.surface
    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        observe("desktop", "g1", "web_desktop")
    # No bypass for an unrelated invalidation, reload, failed rebuild or a
    # later pending navigation, even if that navigation retains this page.
    for status, action in (("invalidated", "scenario_switch_rebuild"),
                           ("running", "reload"), ("failed", "scenario_switch_rebuild")):
        record.update(status=status, action=action)
        with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
            observe("desktop", "g2", "web_desktop")
    record.update(status="running", action="scenario_switch_rebuild", request_id="later")
    convergence.claim_navigation("desktop", "later")
    assert convergence.complete_retained_navigation("desktop", "later", "web_desktop")
    with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
        observe("desktop", "g2", "web_desktop")


def test_exact_staged_generation_can_wait_but_cannot_issue_or_replace_a_launch(world):
    from adaos.domain.application import ApplicationReleaseExpectation

    space, request = "desktop", "nav:staged-provider"
    original = world.service.issue(principal(), webspace_id=space, generation="g1", scenario_id="web_desktop")
    assert convergence.claim_navigation(space, request, target=convergence.NavigationTarget(
        "web_desktop", release_expectation=ApplicationReleaseExpectation(
            world.host.application_id, world.host_release.release_digest,
        ),
    ))
    staged = {**world.contract, "generation": "g2", "navigation_id": request}
    assert convergence.stage_navigation_generation(space, request, staged)
    with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
        world.service.issue(principal(), webspace_id=space, generation="g2", scenario_id="web_desktop")
    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        world.service.issue(principal(), webspace_id=space, generation="arbitrary", scenario_id="web_desktop")
    with pytest.raises(InvocationAdmissionError, match="navigation_pending"):
        world.service.resolve(original.ref, principal(), webspace_id=space)
    # A live/persisted YDoc report about the staged generation is not the
    # owner-published launch receipt and cannot turn the navigation ready.
    convergence.publish(space, staged)
    assert convergence.snapshot(space)["generation"] == "g1"
    assert not convergence.current_navigation_projection(space)["ready"]
    with pytest.raises(InvocationAdmissionError, match="materialization_rebuilding"):
        world.service.issue(principal(), webspace_id=space, generation="g2", scenario_id="web_desktop")
    convergence.publish(space, staged, launch_surfaces=[])
    issued = world.service.issue(principal(), webspace_id=space, generation="g2", scenario_id="web_desktop")
    assert issued.launch.origin.materialization_generation == "g2"
    assert issued.launch.application.release_digest == world.host_release.release_digest
    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        world.service.resolve(original.ref, principal(), webspace_id=space)


@pytest.mark.parametrize("outcome", ["failed", "superseded"])
def test_failed_or_superseded_staged_generation_is_not_retryable(world, outcome):
    from adaos.domain.application import ApplicationReleaseExpectation

    request = "nav:staged-old"
    target = convergence.NavigationTarget("web_desktop", release_expectation=ApplicationReleaseExpectation(
        world.host.application_id, world.host_release.release_digest,
    ))
    assert convergence.claim_navigation("desktop", request, target=target)
    staged = {**world.contract, "generation": "g2", "navigation_id": request}
    assert not convergence.stage_navigation_generation("desktop", request, {
        **staged, "identity": {**staged["identity"], "application_release_digest": "sha256:" + "f" * 64},
    })
    assert convergence.stage_navigation_generation("desktop", request, staged)
    if outcome == "failed":
        assert convergence.fail_navigation_commit("desktop", request)
    else:
        assert convergence.claim_navigation("desktop", "nav:new", target=target)
    assert not convergence.stage_navigation_generation("desktop", request, staged)
    with pytest.raises(InvocationAdmissionError, match="materialization_changed"):
        convergence.invocation_surface("desktop", "g2", "web_desktop")


def test_rejected_navigation_retains_projection_but_rechecks_current_application(world):
    issued = issue_modal(world)
    assert convergence.claim_navigation('desktop', 'nav:missing')
    assert convergence.reject_navigation_before_materialization(
        'desktop', 'nav:missing', previous_scenario='web_desktop')
    assert world.service.resolve(issued.ref, principal(), webspace_id='desktop')[0] == issued.launch
    world.store.save_installation(installation(world.release, revision=2), expected_revision=1)
    with pytest.raises(InvocationAdmissionError, match='application_runtime_changed'):
        world.service.resolve(issued.ref, principal(), webspace_id='desktop')


def test_reference_expiry_eviction_and_core_namespace_are_bounded(world):
    now = [10.0]
    refs = InvocationContextReferences(max_entries=1, ttl_seconds=10, monotonic=lambda: now[0], wall=lambda: 100.0)
    refs1 = refs.issue("one", issue_modal(world).launch)
    with pytest.raises(InvocationAdmissionError, match="launch_reference_unavailable"):
        refs.lookup(refs1.ref, "two", principal())
    refs2 = refs.issue("one", refs1.launch)
    with pytest.raises(InvocationAdmissionError, match="launch_reference_unavailable"):
        refs.lookup(refs1.ref, "one", principal())
    now[0] += 10
    with pytest.raises(InvocationAdmissionError, match="launch_reference_expired"):
        refs.lookup(refs2.ref, "one", principal())


def test_resolver_keeps_only_actual_winning_launcher_and_modal(world):
    row = {"id": world.surface.launcher_id, "launchModal": world.surface.modal_id}
    launch = [(row, world.surface)]
    sources = {world.surface.modal_id: ("skill:worker", world.surface.ui_source_digest, "worker_modal")}
    assert resolved_launch_surfaces(launch, [row], sources) == [world.surface.to_dict()]
    assert resolved_launch_surfaces(launch, [dict(row)], sources) == []
    assert resolved_launch_surfaces(launch, [row], {}) == []
    decl = {"skill": "worker", "node_id": "local", "space": "default",
            "source_authority": "active_runtime_slot", "ui_source_digest": world.surface.ui_source_digest}
    assert local_immutable_ui_source(decl, "local") == ("skill:worker", world.surface.ui_source_digest)
    assert local_immutable_ui_source({**decl, "space": "dev"}, "local") is None
    assert local_immutable_ui_source({**decl, "node_id": "remote"}, "local") is None


def test_browser_profile_qualifies_only_exact_selected_launcher_and_page(world, monkeypatch):
    navigation = world.service.authority.navigation
    monkeypatch.setattr(world.store, "list_applications",
                        lambda *a, **kw: pytest.fail("launch profile cannot enumerate definitions"))
    unregistered = replace(world.surface, presentation_ref="unregistered", launcher_id="unregistered")
    profile = navigation.invocation_launch_profile(
        "desktop", "web_desktop", world.contract["identity"], [
            world.surface.to_dict(), unregistered.to_dict(),
        ],
    )
    assert profile["page"] == {"application_id": "desktop-host", "release_digest": world.host_release.release_digest}
    assert len(profile["modals"]) == 1
    assert profile["modals"][0]["application_id"] == "modal-app"
    assert navigation.invocation_launch_profile(
        "another-desktop", "web_desktop", world.contract["identity"], [world.surface.to_dict()],
    ) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("changed_cut", [False, True])
async def test_live_profile_is_prepared_off_owner_and_matches_following_native_admission(world, monkeypatch, changed_cut):
    import threading
    import y_py as Y
    from adaos.domain.application import ApplicationReleaseExpectation
    from adaos.services.applications import runtime_selection
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from adaos.services.scenario import webspace_runtime as runtime_module

    nav = world.service.authority.navigation
    with nav._write() as con:
        con.execute("UPDATE application_navigation_state SET epoch_id='live-profile-epoch' WHERE singleton=1")
    world.store.save_runtime_selection(
        selection(world.host_release, room="neighbor", trial=False), expected_revision=0,
    )
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: world.state))
    monkeypatch.setattr(runtime_module, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    observed = runtime_selection.addressed_scenario_release_observation(
        ctx, "desktop", "web_desktop", observe_admission=True)
    assert observed.component_cut is not None and observed.admission_fact["admission"] == "admitted"
    assert observed.component_cut[0] != nav.current_generation()
    identity = canonical_materialization_identity(
        webspace_id="desktop", scenario_id="web_desktop", user_id="guest",
        application_id=world.host.application_id, application_release_digest=world.host_release.release_digest,
        runtime_authority_digest=observed.digest,
    )
    request = "nav:live-profile"
    expectation = ApplicationReleaseExpectation(world.host.application_id, world.host_release.release_digest)
    assert convergence.claim_navigation("desktop", request, target=convergence.NavigationTarget(
        "web_desktop", release_expectation=expectation))
    convergence.bind_navigation_runtime_authority(
        "desktop", request, "web_desktop", observed.digest, component_cut=observed.component_cut)
    monkeypatch.setattr(runtime_module, "describe_webspace_rebuild_state", lambda *_: {"request_id": request})
    surfaces = [world.surface.to_dict()]
    expected = nav.invocation_launch_profile("desktop", "web_desktop", identity, surfaces)
    assert expected and expected["modals"][0]["application_id"] == "modal-app"
    threads = []
    owner = threading.get_ident()
    original = ApplicationNavigationProjection.observe_invocation_launch_profile
    def observe_profile(*args):
        threads.append(threading.get_ident())
        profile, cut = original(*args)
        assert cut == observed.component_cut
        if changed_cut:
            world.store.save_application(application("unrelated_owner", "other_screen"), expected_revision=0)
        else:
            world.store.save_runtime_selection(
                selection(world.host_release, room="second_neighbor", trial=False), expected_revision=0,
            )
        return profile, cut
    monkeypatch.setattr(ApplicationNavigationProjection, "observe_invocation_launch_profile", observe_profile)
    profile = await runtime_module.require_current_navigation_release(
        "desktop", request, "web_desktop", identity, launch_surfaces=surfaces, launch_profile_state=world.state)
    assert len(threads) == 1 and threads[0] != owner
    assert profile == (None if changed_cut else expected)

    # The actual owner consumes the prepared hint or its explicit absence.
    # A changed discovery cut cannot fall back to another sync query.
    monkeypatch.setattr(ApplicationNavigationProjection, "invocation_launch_profile",
                        lambda *_: pytest.fail("YDoc owner synchronously queried launch profile"))
    runtime = runtime_module.WebspaceScenarioRuntime(ctx)
    resolved = runtime_module.WebspaceResolverOutputs(
        webspace_id="desktop", scenario_id="web_desktop", source_mode="workspace",
        application={"desktop": {"pageSchema": {"id": "desktop", "widgets": []}},
                     "modals": {"apps_catalog": {}, "widgets_catalog": {}}},
        launch_surfaces=surfaces,
    )
    payload = runtime_module._resolved_outputs_to_materialized_payload(resolved)
    payload["metadata"] = {"application": {"id": world.host.application_id,
        "release_digest": world.host_release.release_digest}, "materialization": {"identity": identity}}
    doc = Y.YDoc()
    prepared = await runtime_module.prepare_live_materialized_projection(doc, payload, {})
    runtime.apply_materialized_payload_to_doc(
        doc, "desktop", payload, expected_request_id=request, materialization_identity=identity,
        defer_publication=True, prepared_projection=prepared, invocation_profile_prepared=True,
        prepared_invocation_profile=profile,
    )
    marker = json.loads(doc.get_map("runtime").to_json())["materialization"]
    assert marker.get("invocation_context_profile") == (None if changed_cut else expected)


def test_actual_resolution_and_apply_preserve_private_launch_receipt(world, monkeypatch):
    import y_py as Y
    from adaos.services.agent_context import get_ctx
    from adaos.services.scenario import webspace_runtime as runtime_module

    monkeypatch.setattr(runtime_module, "_local_node_id", lambda: "local")
    runtime = runtime_module.WebspaceScenarioRuntime(get_ctx())
    runtime.ctx.authority_state_dir = world.state
    declaration = runtime._load_webui(
        "worker", "trial", root_override=world.root.parent,
        source_authority_override="immutable_trial_workspace",
    )
    assert declaration["ui_source_digest"] == world.surface.ui_source_digest
    inputs = runtime_module.WebspaceResolverInputs(
        webspace_id="desktop", scenario_id="web_desktop", source_mode="workspace",
        scenario_application={"desktop": {"pageSchema": {"id": "desktop", "widgets": []}}},
        scenario_catalog={"apps": [], "widgets": []},
        skill_decls=[declaration], desktop_scenarios=[],
        metadata={"materialization": {**world.contract, "identity": world.contract["identity"]}},
    )
    resolved = runtime.resolve_webspace(inputs)
    assert resolved.launch_surfaces == [world.surface.to_dict()]
    # Cached/resolved-payload application must retain the same private
    # evidence without placing any credential in a collaborative branch.
    payload = runtime_module._resolved_outputs_to_materialized_payload(resolved, inputs=inputs)
    restored = runtime_module._resolved_outputs_from_cache_payload(payload)
    assert restored.launch_surfaces == resolved.launch_surfaces
    doc = Y.YDoc()
    runtime._apply_resolved_state_in_doc(doc, "desktop", restored, inputs=inputs)
    generation = convergence.snapshot("desktop")["generation"]
    observed = convergence.invocation_surface(
        "desktop", generation, "web_desktop",
        modal_id=world.surface.modal_id, launcher_id=world.surface.launcher_id,
    )
    assert observed.launcher == world.surface
    marker = json.loads(doc.get_map("runtime").to_json())["materialization"]
    profile = marker["invocation_context_profile"]
    assert profile["page"]["application_id"] == "desktop-host"
    assert profile["modals"][0]["application_id"] == "modal-app"
    assert profile["modals"][0]["modal_id"] == world.surface.modal_id
    assert "invocation_context_ref" not in str(profile)
    assert "_launch_surfaces" not in doc.get_map("runtime").to_json()
    assert "ui_source_digest" not in doc.get_map("runtime").to_json()
    # A scenario-authored collision is not the actual package modal, even
    # when it uses the same id and authors its own origin metadata.
    collision = replace(inputs, scenario_application={
        **inputs.scenario_application,
        "modals": {world.surface.modal_id: {"_adaos": {"component": {"type": "skill", "id": "worker"}}}},
    })
    assert runtime.resolve_webspace(collision).launch_surfaces == []


@pytest.fixture
def invocation_context_http(world, monkeypatch):
    from adaos.apps.api import invocation_context as api, node_api
    from adaos.apps.api.desktop_access import require_desktop_launch_caller

    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: world.state))
    monkeypatch.setattr(node_api, "get_ctx", lambda: ctx)
    monkeypatch.setattr(api, "invocation_context_service", lambda ctx: world.service)
    app = FastAPI()
    path = "/api/node/yjs/webspaces/{webspace_id}/invocation-context"
    app.add_api_route(path, node_api.node_yjs_webspace_invocation_context, methods=["POST"],
                      dependencies=[Depends(require_desktop_launch_caller)])
    url = path.replace("{webspace_id}", "desktop")
    with TestClient(app) as client:
        yield client, url


def test_authenticated_context_http_is_not_shared_snapshot_cache(
    world, desktop_authority, invocation_context_http, monkeypatch,
):
    from adaos.services.desktop_access import DesktopAccessService

    attachments = []
    require_attachment = DesktopAccessService.require_attachment

    def observe_attachment(self, principal, desktop_id):
        attachments.append(desktop_id)
        return require_attachment(self, principal, desktop_id)

    monkeypatch.setattr(DesktopAccessService, "require_attachment", observe_attachment)
    client, url = invocation_context_http
    request = {
        "projection_generation": "g1", "scenario_id": "web_desktop",
        "modal_id": world.surface.modal_id, "launcher_id": world.surface.launcher_id,
    }
    assert client.post(url, json=request).status_code == 401
    assert attachments == []
    guest = SubjectRef("user", "guest-user")
    guest_token = credential(desktop_authority, guest)
    assert client.post(url, json=request, headers={"X-AdaOS-Desktop-Credential": guest_token}).status_code == 403
    assert attachments == ["desktop"]
    result = client.post(url, json=request, headers={"X-AdaOS-Token": "owner-node-secret"})
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    assert {item.split(";")[0] for item in result.headers["server-timing"].split(", ")} == {
        "ingress", "authentication-queue", "authentication",
        "control-queue", "principal", "authority", "total",
        "principal-store", "principal-facts", "principal-desktop", "principal-subject",
        "launch-surface", "launch-surface-recheck", "native-channel", "launcher-package",
        "release-source", "release-interface", "runtime-admission",
    }
    assert attachments == ["desktop", "desktop"]
    assert result.json()["application_id"] == "modal-app"
    assert world.service.resolve(result.json()["invocation_context_ref"], principal(), webspace_id="desktop")
    aliased = client.post(url.replace("/desktop/", "/default/"), json=request,
                          headers={"X-AdaOS-Token": "owner-node-secret"})
    assert aliased.status_code == 200
    assert attachments[-2:] == ["default", "desktop"]


@pytest.mark.parametrize("outcome", ["published", "revoked", "superseded", "reused_generation", "timeout"])
def test_http_context_waits_for_the_exact_staged_navigation(
    world, desktop_authority, invocation_context_http, monkeypatch, outcome,
):
    from adaos.apps.api import invocation_context as api
    from adaos.domain.application import ApplicationReleaseExpectation

    client, url = invocation_context_http
    space, request, scenario = "desktop", "nav:context-wait", "web_desktop"
    target = convergence.NavigationTarget(scenario, release_expectation=ApplicationReleaseExpectation(
        world.host.application_id, world.host_release.release_digest,
    ))
    assert convergence.claim_navigation(space, request, target=target)
    staged = {**world.contract, "generation": "g2", "navigation_id": request}
    assert convergence.stage_navigation_generation(space, request, staged)
    owner = desktop_authority.access.owner
    headers = {"X-AdaOS-Desktop-Credential": credential(desktop_authority, owner)}
    body = {"projection_generation": "g2", "scenario_id": scenario}
    attempted = threading.Event()
    observe = world.service.observe

    def observe_before_publication(*args, **kwargs):
        try:
            return observe(*args, **kwargs)
        except InvocationAdmissionError as exc:
            if exc.reason == "materialization_rebuilding":
                attempted.set()
            raise

    monkeypatch.setattr(world.service, "observe", observe_before_publication)
    if outcome == "reused_generation":
        require_principal = api.verified_browser_invocation_principal

        def recheck_after_new_claim(*args, **kwargs):
            if attempted.is_set():
                assert convergence.claim_navigation(space, "nav:replacement", target=target)
                convergence.publish(space, {**staged, "navigation_id": "nav:replacement"}, launch_surfaces=[])
            return require_principal(*args, **kwargs)

        monkeypatch.setattr(api, "verified_browser_invocation_principal", recheck_after_new_claim)

    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(client.post, url, json=body, headers=headers)
        assert attempted.wait(timeout=10)
        convergence.publish(space, staged)
        with pytest.raises(FutureTimeout):
            pending.result(timeout=0.075)
        if outcome == "revoked":
            desktop_authority.access.revoke_session("session-" + owner.id, actor=owner)
        if outcome == "superseded":
            assert convergence.claim_navigation(space, "nav:replacement", target=target)
        elif outcome != "timeout":
            convergence.publish(space, staged, launch_surfaces=[])
        result = pending.result(timeout=10)

    assert result.headers["cache-control"] == "no-store"
    timings = dict(item.split(";dur=", 1) for item in result.headers["server-timing"].split(", "))
    assert float(timings["publication-wait"]) >= 0
    assert float(timings["total"]) >= float(timings["publication-wait"])
    assert float(timings["launch-surface"]) >= 0
    if outcome == "published":
        assert result.status_code == 200, result.json()
        assert result.json()["projection_generation"] == "g2"
        assert result.json()["application_id"] == world.host.application_id
        assert {"launch-surface-recheck", "native-channel", "release-source", "release-interface",
                "runtime-admission"} <= timings.keys()
        assert "launcher-package" not in timings
    else:
        assert result.status_code == (403 if outcome == "revoked" else 409)
        assert "invocation_context_ref" not in result.json()
        assert "native-channel" not in timings


@pytest.mark.asyncio
async def test_publication_wait_releases_its_bounded_slot_on_cancellation(world, monkeypatch):
    from adaos.domain.application import ApplicationReleaseExpectation

    monkeypatch.setattr(convergence, "_MAX_INVOCATION_PUBLICATION_WAITERS", 1)
    target = convergence.NavigationTarget("web_desktop", release_expectation=ApplicationReleaseExpectation(
        world.host.application_id, world.host_release.release_digest,
    ))
    assert convergence.claim_navigation("desktop", "nav:waiter", target=target)
    staged = {**world.contract, "generation": "g2", "navigation_id": "nav:waiter"}
    assert convergence.stage_navigation_generation("desktop", "nav:waiter", staged)
    with pytest.raises(convergence.InvocationPublicationPending) as pending:
        convergence.invocation_surface("desktop", "g2", "web_desktop")
    publication = pending.value.publication

    first = asyncio.create_task(publication.wait(timeout=1))
    await asyncio.sleep(0)
    assert not await publication.wait(timeout=1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    second = asyncio.create_task(publication.wait(timeout=1))
    await asyncio.sleep(0)
    convergence.publish("desktop", staged, launch_surfaces=[])
    assert await second
