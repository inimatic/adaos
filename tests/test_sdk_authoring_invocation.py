"""Authoring SDK operation authority is attenuated by the exact invocation."""

from contextlib import contextmanager
from dataclasses import replace
import json
import time
from types import SimpleNamespace

import pytest

from adaos.adapters.fs.path_provider import PathProvider
from adaos.adapters.sdk.inproc_skill_context import _current_skill
from adaos.domain.application_access import (
    ApplicationAccessGrant, ApplicationPermissionProfile, normalize_application_roles,
)
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.invocation import (
    ComponentBinding, InvocationAdmissionError, InvocationControl, InvocationEnvelope,
    InvocationOrigin, InvocationPrincipal,
)
from adaos.domain.personalization_access import ScopeRef, SubjectRef
from adaos.sdk import access
from adaos.sdk.builder import automation, preview, project_catalog, workflow
from adaos.sdk.core import authoring
from adaos.sdk.developer import projects
from adaos.services.agent_context import get_ctx, use_ctx
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.access import application_grant_set_digest
from adaos.services.applications.invocation_attempt import LocalInvocationAttempt
from adaos.services.applications.invocation_authority import ApplicationInvocationAuthority
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.trial_runtime import NativeTrialRuntime
from adaos.services.personalization_runtime import personalization_access_service
from adaos.services.policy.caller import CallerAccessDenied, verified_caller
from adaos.services.policy.invocation import (
    admitted_invocation, bind_accepted_executor_facts, current_accepted_executor_facts,
    invocation_execution_scope, mark_invocation_accepted, verified_invocation,
)
from adaos.services.skill.tool_contract import tool_contract_from_manifest
from test_application_registry_navigation import application, digest, installation, release, selection


@pytest.fixture
def authoring_case(tmp_path):
    def create(
        *, capability_in_tool=True, capability_in_release=True,
        capability_in_grant=True, explicit_deny=False, role_denies=False,
        constraints=None, approval_policy="owner_only", authorization_details=None,
        subject_is_owner=True, effect="none", primary="workspace.read",
    ):
        current = get_ctx()
        owner = replace(current, paths=PathProvider(current.settings))
        state = owner.paths.state_dir()
        owner.authority_state_dir = state
        app = application("authoring-fixture", "editor")
        initial = release(app, "editor", supporting=("skill:worker",))
        permissions = [
            {"id": "workspace.read", "purpose": "Observe"},
            {"id": "workspace.write", "purpose": "Edit fixture data"},
        ]
        if capability_in_release:
            permissions.append({
                "id": "applications.develop", "purpose": "Author fixture source",
                "approval_policy": approval_policy,
                "authorization_details": authorization_details or {},
            })
        profile = ApplicationPermissionProfile.from_mapping({
            "schema": "adaos.application.permission_profile.v1",
            "required": permissions, "optional": [],
        })
        role_values = normalize_application_roles([{
            "id": "viewer", "title": "Viewer", "grants": ["workspace.read", "workspace.write"],
            "assignable_to": ["owner"], "requires_permissions": [],
        }], known_permissions=profile.flat_permissions) if role_denies else ()
        project = replace(initial.project_release, permissions=profile.flat_permissions, release_digest=None).seal()
        published = replace(
            initial, project_release=project, permission_profile=profile,
            application_roles=role_values, provenance_refs=(project.release_digest,),
        )
        store = ApplicationStore(state)
        store.save_application(app, expected_revision=0)
        store.put_release(published)
        store.save_installation(installation(published), expected_revision=0)
        store.save_runtime_selection(selection(published, trial=False), expected_revision=0)
        ApplicationRegistryProjection(state).navigation.rebuild(store)
        authority = ApplicationInvocationAuthority(state, store=store)
        chosen = authority.selected("desktop", app.application_id)
        provider = authority.component(chosen, "skill:worker")
        subject = (
            personalization_access_service(owner).owner if subject_is_owner
            else SubjectRef("user", "fixture-member")
        )
        ceiling = tuple(
            value for value in profile.flat_permissions
            if value != "applications.develop" or capability_in_grant and not explicit_deny
        )
        grant = ApplicationAccessGrant(
            grant_id="grant:authoring-fixture", subject_ref=subject.ref(),
            application_id=app.application_id, application_roles=("viewer",) if role_denies else (),
            permission_ceiling=ceiling,
            explicit_denies=("applications.develop",) if explicit_deny else (),
            constraints=constraints or {}, issuer_ref=personalization_access_service(owner).owner.ref(),
            reviewed_permission_profile_digest=profile.digest,
        )
        contract = tool_contract_from_manifest({
            "tools": {"catalog": {
                "side_effects": effect,
                "permissions": ["workspace.read", "workspace.write"] + (
                    ["applications.develop"] if capability_in_tool else []
                ),
            }},
        }, "catalog")
        envelope = InvocationEnvelope(
            invocation_id="inv:authoring-fixture", root_invocation_id="inv:authoring-fixture",
            parent_invocation_id=None, created_at=time.time(),
            principal=InvocationPrincipal(subject, subject),
            application=chosen.identity,
            origin=InvocationOrigin("desktop", "editor", "scenario:editor", "generation-1",
                                    digest("projection"), "launch:fixture"),
            effective_scope=ScopeRef("webspace", "desktop"),
            permission_id=primary, app_capability=primary, decision_digest=digest("decision"),
            grant_ref=grant.grant_id, approval_ref=None,
            binding=ComponentBinding(
                "skill:worker", provider.package_digest, provider.version, "worker.catalog",
                canonical_payload_digest(contract), "slot:fixture", provider.provider.identity,
                provider.package.manifest_digest, digest("resolved-manifest"),
            ),
            input_digest=digest("arguments"), effect=contract["side_effects"],
            control=InvocationControl("request:fixture", "key:fixture", time.time() + 60),
            admitted_by="node:fixture", grant_revision=grant.revision,
            grant_set_digest=application_grant_set_digest((grant,)),
        )
        # These SDK tests start at the accepted boundary. The actual worker's
        # declaration and grant-set verification are covered by joined ingress
        # qualification; the same application grant is independently evaluated
        # for the secondary SDK operation here.
        trial = NativeTrialRuntime(owner, published.accepted_candidate_id, published.release_digest,
                                   tmp_path / "trial", ()).context()
        source = tmp_path / "skill-source"
        source.mkdir()
        (source / "skill.yaml").write_text(json.dumps({
            "name": "worker", "capabilities": ["applications.develop", "workspace.read", "workspace.write"],
        }), encoding="utf-8")
        scenario = owner.paths.dev_scenarios_dir() / "fixture"
        scenario.mkdir(parents=True)
        fixture_file = scenario / "scenario.yaml"
        fixture_file.write_text("id: fixture\nversion: 1.0.0\n", encoding="utf-8")
        return SimpleNamespace(
            owner=owner, trial=trial, source=source, fixture_file=fixture_file,
            envelope=envelope, contract=contract, grant=grant,
        )
    return create


@contextmanager
def accepted(case, *, ctx=None, bind=True, contract=None, grant=None):
    envelope = case.envelope
    attempt = LocalInvocationAttempt(envelope)
    skill = _current_skill.set(SimpleNamespace(name="worker", path=case.source))
    try:
        with (
            use_ctx(ctx or case.trial),
            verified_caller(envelope.principal.actor),
            verified_invocation(request_id=envelope.control.request_id,
                                idempotency_key=envelope.control.idempotency_key, webspace_id="desktop"),
            admitted_invocation(envelope, attempt=attempt),
            invocation_execution_scope(),
        ):
            mark_invocation_accepted()
            if bind:
                bind_accepted_executor_facts(contract or case.contract, grant or case.grant)
            yield attempt
    finally:
        _current_skill.reset(skill)


@pytest.mark.parametrize("stable", [False, True])
def test_qualified_authoring_read_keeps_primary_gate_and_context(authoring_case, stable):
    case = authoring_case()
    ctx = case.owner if stable else case.trial
    with accepted(case, ctx=ctx):
        result = projects.read_file("scenario", "fixture", "scenario.yaml")
        assert result["content"] == case.fixture_file.read_bytes().decode("utf-8")
        assert project_catalog.list_projects(kind="project") == []
        assert get_ctx() is ctx
        assert access.require("workspace.read")["decision"] == "allow"
        with pytest.raises(CallerAccessDenied, match="invocation_permission_ceiling"):
            access.require("applications.develop")
        with pytest.raises(CallerAccessDenied, match="invocation_permission_ceiling"):
            access.require("workspace.write")
    assert current_accepted_executor_facts() is None


def test_trial_workbench_can_read_activity_projections(authoring_case):
    case = authoring_case()
    state = {
        "object_id": "fixture", "generation": 7, "active_phase": "prototype",
        "change": {"change_id": "CH-7", "request": "Review the design", "status": "in_progress"},
        "prototype": {"head_revision": "003", "status": "working", "acceptance_required": True},
        "workflow_description": {"state": "prototype_editing"},
    }
    with accepted(case):
        activity = workflow.project_activity(state, subject_ref="project:fixture")
        experience = workflow.project_activity_content(state, subject_ref="project:fixture", title="Fixture")
        assert activity["current_ref"] == "prototype"
        assert activity["subject_ref"] == experience["subject_ref"] == "project:fixture"
        assert activity["generation"] == experience["generation"] == 7
        assert experience["idea"]["request"] == "Review the design"
        assert get_ctx() is case.trial


def test_beta_access_review_can_read_saved_automation_evidence(authoring_case, monkeypatch):
    case = authoring_case()

    def projection(**scope):
        assert get_ctx() is case.owner
        assert scope == {"object_type": "scenario", "object_id": "fixture", "webspace_id": "desktop"}
        return {"automation": {"task_id": "task-fixture", "status": "completed", "terminal": True},
                "session": {"validation_scope": "whole_project"}}

    service = SimpleNamespace(projection=projection)
    monkeypatch.setattr(automation, "_service", lambda: service)

    def read_evidence(bound_service, *, task_id, object_id):
        assert bound_service is service
        assert (task_id, object_id) == ("task-fixture", "fixture")
        return {"status": "ready", "task_id": task_id}

    monkeypatch.setattr(automation, "_sealed_trial_verification_evidence_for_task", read_evidence)
    with accepted(case):
        result = automation.trial_verification_evidence(object_type="scenario", object_id="fixture")
        assert result == {"status": "ready", "task_id": "task-fixture"}
        assert get_ctx() is case.trial


@pytest.mark.parametrize("options,reason", [
    ({"capability_in_tool": False}, "capability_undeclared"),
    ({"capability_in_release": False}, "permission_undeclared"),
    ({"capability_in_grant": False}, "permission_not_granted"),
    ({"explicit_deny": True}, "explicit_deny"),
    ({"role_denies": True}, "application_role_capability_missing"),
    ({"constraints": {"resource_scope": ["project:fixture"]}}, "resource_scope_mismatch"),
    ({"constraints": {"requires_trusted_device": True}}, "device_trust_required"),
    ({"subject_is_owner": False}, "owner_required"),
    ({"approval_policy": "per_operation"}, "approval_required"),
    ({"authorization_details": {"resource": "project:fixture"}}, "approval_required"),
])
def test_secondary_authority_is_not_implied_by_primary_read(authoring_case, options, reason):
    case = authoring_case(**options)
    with accepted(case), pytest.raises(CallerAccessDenied, match=reason):
        project_catalog.list_projects(kind="project")


def test_unqualified_executor_facts_cannot_open_authoring(authoring_case):
    case = authoring_case()
    with accepted(case, bind=False), pytest.raises(CallerAccessDenied, match="executor_mismatch"):
        project_catalog.list_projects(kind="project")
    changed = dict(case.contract, permissions=("applications.develop",))
    with pytest.raises(InvocationAdmissionError, match="executor_policy_facts_mismatch"):
        with accepted(case, contract=changed):
            pytest.fail("different component contract reached SDK")
    with pytest.raises(InvocationAdmissionError, match="executor_policy_facts_mismatch"):
        with accepted(case, grant=replace(case.grant, revision=case.grant.revision + 1)):
            pytest.fail("different grant receipt reached SDK")


def test_read_admission_does_not_become_a_mutation_at_nested_owner_scope(authoring_case, monkeypatch):
    case = authoring_case()
    original = case.fixture_file.read_bytes()
    seen = []
    def observe_catalog(**kwargs):
        # Execute a supported SDK operation inside the delegated owner scope;
        # the nested effect is still independently guarded.
        assert get_ctx() is case.owner
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            projects.write_file("scenario", "fixture", "scenario.yaml", "id: changed")
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            workflow.build_context_packet("scenario", "fixture", persist=True)
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            preview.select_project("scenario", "fixture")
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            with authoring.development_context("unclassified-bridge"):
                pytest.fail("read acquired an unqualified authoring context")
        seen.append(True)
        return []
    monkeypatch.setattr(project_catalog, "_service", lambda: SimpleNamespace(list_projects=observe_catalog))
    with accepted(case):
        assert project_catalog.list_projects() == []
        assert get_ctx() is case.trial
    assert seen == [True] and case.fixture_file.read_bytes() == original


def test_reviewed_local_write_keeps_exact_capability_and_unclassified_effect_gate(authoring_case):
    case = authoring_case(effect="local_write", primary="workspace.write")
    with accepted(case):
        assert access.require("workspace.write")["decision"] == "allow"
        assert projects.write_file("scenario", "fixture", "scenario.yaml", "id: fixture-updated")["ok"]
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            with authoring.development_context("unclassified-bridge"):
                pytest.fail("writer acquired a mixed-effect operation")
    assert case.fixture_file.read_text(encoding="utf-8") == "id: fixture-updated"


def test_explicit_primary_authoring_still_has_a_separate_effect_boundary(authoring_case):
    case = authoring_case(primary="applications.develop")
    with accepted(case):
        assert access.require("applications.develop")["decision"] == "allow"
        assert projects.read_file("scenario", "fixture", "scenario.yaml")["ok"]
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            projects.write_file("scenario", "fixture", "scenario.yaml", "id: changed")


@pytest.fixture
def owner_preview(tmp_path, monkeypatch):
    """A real one-level self-host relation and a stub for the owner transport."""
    from adaos.services.builder.workbench import BuilderWorkbenchService
    from adaos.services.workspaces.relations import BUILDER_SELF_HOST, WebspaceRelationshipRegistry
    from test_builder_preview_architecture import _Sql

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "preview-relation.db"))
    registry.sql.workspace("desktop")
    registry.ensure("desktop", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    registry.sql.workspace("desktop-dev", kind="dev", scenario="builder")
    service = BuilderWorkbenchService(state_dir=tmp_path / "preview-state", relationship_registry=registry)
    binding = {"selection": {"object_type": "scenario", "object_id": "builder"}}
    monkeypatch.setattr(BuilderWorkbenchService, "get_workspace_binding", lambda _self, _source: binding)
    monkeypatch.setattr(preview, "_service", lambda: service)
    calls = []
    class Response:
        def raise_for_status(self):
            pass

        def json(self):
            return {"ok": True, "accepted": True, "preview_operation_id": "exact-operation"}

    class Session:
        def post(self, url, **kwargs):
            calls.append((url, kwargs["json"]))
            return Response()

        def close(self):
            pass

    credentials = []
    monkeypatch.setattr("requests.Session", Session)
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_base_url", lambda **kw: "http://owner.test")
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_token",
                        lambda **kw: credentials.append(True) or "fixture-token")
    return SimpleNamespace(service=service, binding=binding, calls=calls, credentials=credentials)


def test_navigation_selects_and_materializes_exact_owner_preview(authoring_case, owner_preview, monkeypatch):
    from adaos.services.builder.workflow import BuilderWorkflowService

    case = authoring_case(effect="ui_navigation")
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(describe=lambda *_: {
        "active_phase": "prototype", "capabilities": {"can_preview_prototype": True},
        "prototype": {"head_revision": "013"},
    }))
    monkeypatch.setattr(preview, "select_project", lambda *a, **kw: {
        "ok": True, "preview_webspace_id": "desktop-dev", "binding": owner_preview.binding,
    })
    monkeypatch.setattr("adaos.sdk.data.events.publish", lambda *a, **kw: None)
    monkeypatch.setattr(type(owner_preview.service.reconciler), "describe", lambda _self, _source: {
        "operation_id": "exact-operation", "status": "ready", "preview_webspace_id": "desktop-dev",
        "selected_project": {"kind": "scenario", "id": "builder"}, "desired_scenario": "builder",
        "exact_target": {"stage": "prototype", "revision": "013"},
    } if owner_preview.calls else {"status": "idle"})
    monkeypatch.setattr(type(owner_preview.service), "set_preview_target", lambda _self, **kw: owner_preview.binding)
    with accepted(case):
        result = preview.select_target("scenario", "builder", stage="prototype", source_webspace_id="desktop")
        assert result["ok"] and result["target"]["revision"] == "013"
        assert get_ctx() is case.trial
        with pytest.raises(CallerAccessDenied, match="effect_ceiling"):
            projects.write_file("scenario", "fixture", "scenario.yaml", "id: changed")
        for kw in ({"source_webspace_id": "another-desktop"}, {"via_owner": False}):
            with pytest.raises(CallerAccessDenied, match="navigation_scope_mismatch"):
                preview.select_target("scenario", "builder", stage="prototype", **kw)
    assert owner_preview.credentials == [True]
    assert len(owner_preview.calls) == 1
    url, body = owner_preview.calls[0]
    assert url == "http://owner.test/api/node/yjs/webspaces/desktop-dev/builder-materialize"
    assert body["source_webspace_id"] == "desktop" and body["exact_preview_operation"] is True
    assert body["revision"] == "013" and body["user_id"] == "guest"


@pytest.mark.parametrize("overrides", [
    {"event_payload": {"source_webspace_id": "desktop"}},
    {"event_payload": {"source_webspace_id": "another-desktop", "exact_preview_operation": True}},
    {"webspace_id": "another-desktop-dev"}, {"scenario_id": "another-app"},
    {"revision": None}, {"preview_stage": None},
    {"user_id": "another-user"}, {"roles": ["editor"]},
    {"source_fingerprint": "other-bytes"}, {"policy_fingerprint": "other-policy"},
    {"prewarm_room": True},
    {"event_payload": {"source_webspace_id": "desktop", "exact_preview_operation": True, "draft_id": "draft.other"}},
    {"event_payload": {"source_webspace_id": "desktop", "exact_preview_operation": True, "_meta": {"cmd_id": "other"}}},
])
def test_navigation_materializer_rejects_unbounded_scope_before_owner_access(authoring_case, owner_preview, overrides):
    case = authoring_case(effect="ui_navigation")
    kw = {"webspace_id": "desktop-dev", "scenario_id": "builder", "revision": "013",
          "preview_stage": "prototype", "event_payload": {"source_webspace_id": "desktop", "exact_preview_operation": True}}
    with accepted(case), pytest.raises(CallerAccessDenied, match="navigation_scope_mismatch"):
        preview.materialize_revision_via_owner(**{**kw, **overrides})
    assert not owner_preview.credentials and not owner_preview.calls


@pytest.mark.parametrize("options, reason", [
    ({"effect": "none"}, "effect_ceiling"),
    ({"effect": "local_write", "primary": "workspace.write"}, "effect_ceiling"),
    ({"effect": "ui_navigation", "capability_in_grant": False}, "permission_not_granted"),
])
def test_owner_preview_does_not_expand_primary_or_secondary_authority(authoring_case, owner_preview, options, reason):
    case = authoring_case(**options)
    with accepted(case), pytest.raises(CallerAccessDenied, match=reason):
        preview.materialize_revision_via_owner("desktop-dev", scenario_id="builder", revision="013",
            preview_stage="prototype", event_payload={"source_webspace_id": "desktop", "exact_preview_operation": True})
    assert not owner_preview.credentials and not owner_preview.calls


def test_finished_attempt_cannot_delegate_another_sdk_operation(authoring_case):
    case = authoring_case()
    with accepted(case) as attempt:
        attempt.finish("completed", result_digest=digest("completed"))
        assert current_accepted_executor_facts() is None
        with pytest.raises(CallerAccessDenied, match="executor_mismatch"):
            project_catalog.list_projects(kind="project")
