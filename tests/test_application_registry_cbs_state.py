"""Verify prepared Application relations with independently provisioned state."""

from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace

from adaos.domain.application import ApplicationRelease
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import (
    ApplicationRequirement,
    CapabilityContract,
    EvidenceAssessment,
    EvidenceClaim,
    StateAccessRelation,
    StateSpace,
)
from adaos.sdk import applications as sdk
from adaos.services import application_launcher_events
from adaos.services.applications.cbs_activation import NativeApplicationCBSActivationService
from adaos.services.applications.cbs_admission import CBS_ADMISSION_SCHEMA, NativeApplicationCBSAdmissionService
from adaos.services.applications.registry_cbs_dependencies import notify_local_cbs_identity_changes
from adaos.services.artifact_pipeline import PackageCatalog, build_project_release
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
from adaos.services.capability_binding_state import LocalIdentityStore, ResolutionPlanner, SemanticResolver
from adaos.services.capability_binding_state.reference_crud import conformance_evidence
from adaos.services.root_mcp import service as mcp
from test_application_registry_navigation import application, installation
from test_application_registry_read_port import _mcp_fixture, catalog
from test_capability_binding_state_resolver import SEMANTIC_REVISION, _fixture, _package, _resolve, _source


NOW = datetime(2026, 9, 22, tzinfo=timezone.utc)


def _record_fields(record):
    return {key: value for key, value in record.to_dict().items() if key not in ("schema", record.DIGEST_FIELD)}


def test_shared_binding_local_state_invalidates_only_the_affected_application(tmp_path, catalog, monkeypatch):
    _mcp_fixture(catalog, monkeypatch)
    applications, _, _ = catalog
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    ctx = SimpleNamespace(
        paths=SimpleNamespace(workspace_dir=lambda: workspace),
        application_registry_profile_required=True,
    )
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: ctx)
    state = applications.state_dir
    package, _ = _package(tmp_path / "provider", package_id="flowboard_local_provider", member="handlers/main.py")
    packages = ContentAddressedPackageStore(state / "artifact_pipeline" / "packages")
    packages.put(package.archive_bytes, expected_digest=package.ref.digest)
    identities = LocalIdentityStore.for_node(state)
    admissions = NativeApplicationCBSAdmissionService(state, now=lambda: NOW)
    activation = NativeApplicationCBSActivationService(state, workspace, packages, now=lambda: NOW)

    fixture = _fixture(tmp_path / "binding")
    contracts = fixture["contracts"]
    primary = _record_fields(contracts.capability)
    supporting = CapabilityContract.create(
        **(primary | {"capability_ref": "capability:flowboard.formatting", "state_ports": [], "dependencies": []})
    )
    primary["dependencies"] = [{
        "capability_ref": supporting.capability_ref, "contract_range": "^1.0.0", "optional": False,
    }]
    capability = CapabilityContract.create(**primary)
    instance, _ = fixture["instances"]
    template_space, _ = fixture["spaces"]
    template_relation, *_ = fixture["relations"]
    identities.append(instance)

    def observe(tool, **arguments):
        response = mcp.invoke_tool(
            tool, arguments=arguments, scope={"subnet_id": "publisher"},
            actor="owner:fixture", auth_method="owner_token",
            auth_context={"actor": "owner:fixture", "method": "owner_token", "owner_id": "fixture"},
        )
        assert response.ok, response.to_dict()
        return response.result

    spaces = {}
    contract_refs = set()
    for application_id in ("flowboard_a", "flowboard_b"):
        app_ref = f"application:{application_id}"
        space = StateSpace.create(**(_record_fields(template_space) | {
            "logical_owner_ref": app_ref, "predecessor_digest": None,
            "state_space_ref": f"state-space:workspace-local/{application_id}/records",
            "locator_ref": f"local-crud:{application_id}/work-items",
        }))
        relation = StateAccessRelation.create(**(_record_fields(template_relation) | {
            "relation_ref": f"state-access:workspace-local/{application_id}/records",
            "state_space_ref": space.stable_ref, "state_space_revision_digest": space.digest,
        }))
        identities.append(space)
        identities.put_fact(relation)
        spaces[application_id] = space

        requirement = ApplicationRequirement.create(**(_record_fields(contracts.requirement) | {
            "requirement_ref": f"requirement:{application_id}/records",
        }))
        scoped = replace(contracts, capability=capability, requirement=requirement)
        reviewed = conformance_evidence(scoped, scoped.production_binding, suffix=application_id)
        (claim, assessment), (state_claim, state_assessment) = reviewed
        claim_fields = _record_fields(claim)
        claim_fields["subjects"].append({
            "kind": "capability_contract", "ref": supporting.capability_ref, "digest": supporting.digest,
        })
        claim = EvidenceClaim.create(**claim_fields)
        assessment = EvidenceAssessment.create(**(_record_fields(assessment) | {"claim_digest": claim.digest}))
        plan = build_project_release(
            project_id=application_id, version="1.0.0", source_ref=_source(),
            components=(package.ref,), catalog=PackageCatalog(),
        )
        resolution = _resolve(
            SemanticResolver(now=lambda: NOW), fixture | {"contracts": scoped}, mode="production",
            capability_contracts=(capability, supporting), state_spaces=(space,), relations=(relation,),
            evidence_claims=(claim, state_claim), evidence_assessments=(assessment, state_assessment),
            package_resolver=lambda _candidate: plan,
        )
        assert resolution.to_dict()["state_attachments"][0]["revision_digest"] == space.digest
        resolution_plan = ResolutionPlanner(now=lambda: NOW).build(resolution, current_lock=None)
        admitted = {
            "schema": CBS_ADMISSION_SCHEMA, "application_ref": app_ref,
            "compilation_digest": canonical_payload_digest({"requirement": requirement.to_dict()}),
            "semantic_revision_digest": SEMANTIC_REVISION, "project_release_digest": plan.release.release_digest,
            "workspace_ref": instance.to_dict()["workspace_ref"], "environment_profile": scoped.profile.to_dict(),
            "requirements_total": 1, "requirements_resolved": 1, "status": "admitted",
            "requirements": [requirement.to_dict()], "resolutions": [resolution.to_dict()],
            "skill_operation_deliveries": [], "plans": [resolution_plan.to_dict()],
            "binding_instance_records": [instance.to_dict()], "unresolved": [],
            "evidence": [claim.to_dict(), state_claim.to_dict()],
            "evidence_assessments": [assessment.to_dict(), state_assessment.to_dict()],
            "activation": {"status": "not_started", "authority_changed": False}, "created_at": NOW.isoformat(),
        }
        admitted["admission_digest"] = canonical_payload_digest(admitted)
        # The fixture supplies independently reviewed state and supporting contracts.
        admissions._put(admissions._validate_record(admitted, application_ref=app_ref))
        app = applications.save_application(application(application_id), expected_revision=0)
        release = applications.put_release(ApplicationRelease(
            application_id=application_id, publisher_ref=app.publisher_ref, project_release=plan.release,
            accepted_candidate_id=f"candidate-{application_id}", lifecycle="stable",
            acceptance_evidence=({"status": "passed", "validator": "state-scope-fixture"},),
            provenance_refs=(plan.release.release_digest,),
        ))
        applications.save_installation(installation(release), expected_revision=0)
        activated = activation.activate(
            admission=admissions.get_exact(app_ref, admitted["admission_digest"]), release_plan=plan,
            application_id=application_id, idempotency_key=f"scope-{application_id}", actor_ref="user:owner",
        )
        assert activated.activation.status == "completed"
        forward = observe(
            "applications.list_cbs_requirement_contracts", application_id=application_id,
            release_digest=release.release_digest, requirement_digest=requirement.digest,
        )
        exact_refs = {(row["kind"], row["digest"]) for row in forward["contracts"]}
        assert ("state_contract", contracts.state.digest) in exact_refs
        assert ("capability_contract", supporting.digest) in exact_refs
        if contract_refs:
            assert exact_refs == contract_refs
        contract_refs = exact_refs

    impact_tool = "applications.list_cbs_dependency_impact"
    assert spaces["flowboard_a"].digest != spaces["flowboard_b"].digest
    for application_id, space in spaces.items():
        impact = observe(impact_tool, dependency_kind="state_space", dependency_digest=space.digest)
        assert [row["application_id"] for row in impact["applications"]] == [application_id]
    for kind, digest in [("state_contract", contracts.state.digest), ("capability_contract", supporting.digest)]:
        impact = observe(impact_tool, dependency_kind=kind, dependency_digest=digest)
        assert sorted(row["application_id"] for row in impact["applications"]) == sorted(spaces)

    def disposition(application_id):
        result = observe("applications.observe_cbs", application_id=application_id)
        return result["summary"]["stages"]["activation"]["status"]

    assert [disposition(application_id) for application_id in spaces] == ["active", "active"]
    changed = spaces["flowboard_a"]
    successor = StateSpace.create(**(_record_fields(changed) | {
        "revision": changed.revision + 1, "generation": changed.generation + 1, "predecessor_digest": changed.digest,
    }))
    identities.append(successor)
    record_path = identities._revision_directory(successor.stable_ref, StateSpace) / f"{successor.revision:020d}.json"
    address = identities.revision_file_address(record_path)
    assert address is not None
    notified = []
    monkeypatch.setattr(
        application_launcher_events, "publish_application_dashboard_changed",
        lambda _state, application_id: notified.append(application_id),
    )
    affected = notify_local_cbs_identity_changes(state, workspace, {address}, cancelled=lambda: False)
    assert list(affected) == notified == ["flowboard_a"]
    assert [disposition(application_id) for application_id in spaces] == ["stale", "active"]
