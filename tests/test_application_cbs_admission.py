from __future__ import annotations

import copy
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.domain.application import Application, ApplicationRelease
from adaos.domain.artifact_release import (
    ArtifactSourceRef,
    ProjectCompositionLock,
    ProjectMemberLock,
    WorkspaceLock,
    canonical_payload_digest,
    sha256_digest,
)
from adaos.domain.capability_binding_state import (
    ApplicationRequirement,
    CapabilityContract,
)
from adaos.services.applications.cbs import ApplicationCBSService
from adaos.services.applications.cbs_admission import (
    NativeApplicationCBSAdmissionService,
)
from adaos.services.applications.cbs_activation import (
    CurrentCBSBindingUnavailable,
    NativeApplicationCBSActivationError,
    NativeApplicationCBSActivationService,
)
from adaos.services.applications.deployment_executor import (
    ApplicationDeploymentExecutor,
)
from adaos.services.capability_binding_state import (
    LocalIdentityStore,
    PortableContractCatalog,
)
from adaos.domain.capability_binding_state import BindingInstance
from adaos.services.capability_binding_state.registry_projection import (
    SemanticRegistryProjection,
)
from adaos.services.artifact_pipeline import (
    ContentAddressedPackageStore,
    PackageCatalog,
    build_artifact_package,
    build_project_release,
)
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.service import ApplicationService
from adaos.services.root.service import RootDeveloperService


FIXED_NOW = datetime(2026, 9, 24, 6, 0, tzinfo=UTC)


def _source(scope: str) -> ArtifactSourceRef:
    return ArtifactSourceRef(
        forge="local",
        repository="inimatic/application-cbs-admission-test",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=(scope,),
    )


def _scenario_named(root: Path, name: str):
    source = root / name
    source.mkdir(parents=True)
    (source / "scenario.yaml").write_text(
        f"id: {name}\nversion: 1.0.0\n", encoding="utf-8"
    )
    (source / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "title": "Mail"}),
        encoding="utf-8",
    )
    return build_artifact_package(
        source, kind="scenario", source_ref=_source(f"scenarios/{name}/")
    )


def _scenario(root: Path):
    return _scenario_named(root, "mail_client")


def _provider(
    root: Path, *, presentation_ref: str | None = None,
    operation_id: str = "list_messages", stateful: bool = False,
):
    source = root / "mail_provider"
    (source / "contracts").mkdir(parents=True)
    (source / "handlers").mkdir()
    (source / "handlers" / "main.py").write_text(
        "def invoke(payload):\n    return payload\n", encoding="utf-8"
    )
    (source / "skill.yaml").write_text(
        """\
name: mail_provider
version: 1.0.0
capabilities: [providers.google.gmail]
tools:
  - name: list_messages
    input_schema:
      type: object
      additionalProperties: false
    output_schema:
      type: object
      required: [items]
      properties:
        items: {type: array}
      additionalProperties: false
""",
        encoding="utf-8",
    )
    (source / "contracts" / "provider.cbs.yaml").write_text(
        """\
schema: adaos.cbs.provider_authoring.v1
authorship:
  origin: builder_inferred
capability:
  ref: capability:mail.messages.manage
  version: 1.0.0
  title: Manage mail messages
  operations:
    - operation_id: list_messages
      tool: list_messages
      errors: [permission_denied]
  authority_requirements: [providers.google.gmail]
binding:
  ref: binding-definition:mail.messages.google-gmail
  version: 1.0.0
  entry_protocol: adaos.skill.tools.v1
  logical_entrypoint: mail.messages.google
  physical_member: handlers/main.py
  modes: [production]
  profile_classes: [local]
  provider_features: [oauth_pkce]
  conformance_obligations: [capability_conformance]
""".replace("operation_id: list_messages", f"operation_id: {operation_id}"),
        encoding="utf-8",
    )
    if presentation_ref:
        (source / "webui.json").write_text(
            json.dumps(
                {
                    "schema": "adaos.webui.v1",
                    "apps": [{"id": presentation_ref, "title": "Mail"}],
                    "contributions": [
                        {
                            "extensionPoint": "desktop.apps",
                            "type": "app",
                            "id": presentation_ref,
                            "autoInstall": True,
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
    if stateful:
        from test_cbs_provider_authoring import _declare_state_contract

        _declare_state_contract(source)
    return build_artifact_package(
        source, kind="skill", source_ref=_source("skills/mail_provider/")
    )


def _compilation() -> dict:
    target = {
        "profile_ref": "profile:local/default",
        "allowed_modes": ["simulation", "production"],
    }
    requirements = [
        ApplicationRequirement.create(
            requirement_ref="requirement:scenario.mail_client.ui",
            capability_ref="capability:application.ui.render",
            contract_range="^1.0.0",
            environment_target=target,
            policy_constraints={
                "locality": "local",
                "privacy": "application-declared",
                "required_authorities": [],
            },
            evidence_threshold={
                "required_claim_kinds": ["capability_conformance"],
                "allow_stale": False,
            },
        ).to_dict(),
        ApplicationRequirement.create(
            requirement_ref="requirement:scenario.mail_client.mail",
            capability_ref="capability:mail.messages.manage",
            contract_range="^1.0.0",
            environment_target=target,
            policy_constraints={
                "locality": "remote_allowed",
                "privacy": "application-declared",
                "required_authorities": [],
            },
            evidence_threshold={
                "required_claim_kinds": ["capability_conformance"],
                "allow_stale": False,
            },
        ).to_dict(),
    ]
    value = {
        "schema": "adaos.builder.cbs_compilation.v1",
        "compiler_version": "1.1.0",
        "application_ref": "scenario:mail_client",
        "source_acceptance_digest": canonical_payload_digest(
            {"acceptance": "mail-client"}
        ),
        "semantic_revision_digest": canonical_payload_digest(requirements),
        "environment_target": target,
        "requirements": requirements,
        "simulation_attachments": [],
        "automation_obligations": [],
        "authoring_telemetry": {
            "human_authored_requirements": 1,
            "builder_inferred_requirements": 0,
            "compiler_generated_requirements": 1,
        },
        "viability": {
            "semantic": "compiled",
            "simulation": "accepted",
            "production": "unresolved",
            "unresolved_requirement_refs": [
                item["requirement_ref"] for item in requirements
            ],
        },
    }
    value["compilation_digest"] = canonical_payload_digest(value)
    return value


def _release(
    tmp_path: Path,
    *,
    include_provider: bool = True,
    include_supporting_scenario: bool = False,
    provider_operation_id: str = "list_messages",
    stateful_provider: bool = False,
):
    scenario = _scenario(tmp_path / "source")
    packages = [scenario]
    if include_supporting_scenario:
        packages.append(_scenario_named(tmp_path / "source", "mail_settings"))
    if include_provider:
        packages.append(_provider(tmp_path / "source", operation_id=provider_operation_id, stateful=stateful_provider))
    store = ContentAddressedPackageStore(tmp_path / "packages")
    for package in packages:
        store.put(package.archive_bytes, expected_digest=package.ref.digest)
    plan = build_project_release(
        project_id="mail_client",
        version="1.0.0",
        source_ref=_source("projects/mail_client/"),
        components=tuple(item.ref for item in packages),
        catalog=PackageCatalog(),
        permissions=("providers.google.gmail",) if include_provider else (),
        validation_evidence=({"validator": "pytest", "status": "passed"},),
    )
    return plan, store


def test_trial_preflight_checks_immutable_provider_without_importing_it(tmp_path):
    from adaos.services.capability_binding_state.catalog import PortableContractConflict

    plan, store = _release(tmp_path)
    owner = NativeApplicationCBSAdmissionService(tmp_path / "state")
    owner.preflight_portable_contracts(plan, store)
    assert not owner.portable_catalog.root.exists()

    installed = CapabilityContract.create(
        capability_ref="capability:mail.messages.manage", version="1.0.0", title="Other implementation",
        operations=[{"operation_id": "read_headers", "input_schema": {"type": "object"},
                     "output_schema": {"type": "object"}, "errors": []}],
    )
    owner.portable_catalog.put(installed)
    index = owner.portable_catalog.index_path.read_bytes()
    with pytest.raises(PortableContractConflict) as error:
        owner.preflight_portable_contracts(plan, store)
    assert error.value.details["existing_digest"] == installed.digest
    assert owner.portable_catalog.index_path.read_bytes() == index


def test_dev_source_preflight_detects_contract_drift_from_an_optional_tool_input(tmp_path):
    import yaml

    from adaos.services.artifact_pipeline import verify_artifact_package
    from adaos.services.capability_binding_state.catalog import PortableContractConflict

    package = _provider(tmp_path)
    contracts = verify_artifact_package(package.archive_bytes).cbs_provider_contracts
    owner = NativeApplicationCBSAdmissionService(tmp_path / "state")
    owner.portable_catalog.put_many(contracts)
    source = tmp_path / "mail_provider"
    owner.preflight_portable_skill_source(source)
    index = owner.portable_catalog.index_path.read_bytes()

    manifest_path = source / "skill.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["tools"][0]["input_schema"]["properties"] = {"query": {"type": "string"}}
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")

    with pytest.raises(PortableContractConflict) as error:
        owner.preflight_portable_skill_source(source)

    assert error.value.details["existing_digest"] == contracts[0].digest
    assert error.value.details["existing_operations"] == error.value.details["incoming_operations"]
    assert error.value.details["different_fields"] == ["operations"]
    assert owner.portable_catalog.index_path.read_bytes() == index


def test_native_cbs_reuses_verified_package_provider_contracts(tmp_path, monkeypatch):
    from adaos.services.applications import cbs_admission
    from adaos.services.artifact_pipeline.cbs_authoring import BINDING_OUTPUT_PATH, CAPABILITY_OUTPUT_PATH

    plan, store = _release(tmp_path)
    owner = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    read_json_member = cbs_admission._read_json_member
    duplicate_reads = []

    def observe_archive_read(archive, name):
        if name in {BINDING_OUTPUT_PATH, CAPABILITY_OUTPUT_PATH}:
            duplicate_reads.append(name)
        return read_json_member(archive, name)

    monkeypatch.setattr(cbs_admission, "_read_json_member", observe_archive_read)
    owner.preflight_portable_contracts(plan, store)
    assert not owner.portable_catalog.root.exists()
    result = owner.admit(
        application_ref="scenario:mail_client",
        compilation=_compilation(),
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:mail-client",
    )

    assert result["status"] == "admitted"
    assert result["requirements_resolved"] == result["requirements_total"] == 2
    assert duplicate_reads == []


def test_legacy_cbs_http_projects_an_exact_native_admission(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from adaos.apps.api import application_cbs
    from adaos.services.agent_context import get_ctx

    state = tmp_path / "state"
    plan, packages = _release(tmp_path)
    compilation = ApplicationCBSService(state).register(_compilation())
    application_ref = compilation["application_ref"]
    private_workspace = "trial:fixture-private-release-workspace"
    native = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW).admit(
        application_ref=application_ref, compilation=compilation, release_plan=plan, package_store=packages,
        workspace_ref=private_workspace,
    )
    assert native["status"] == "admitted" and native["workspace_ref"] == private_workspace

    app = FastAPI()
    app.include_router(application_cbs.router, prefix="/api")
    app.dependency_overrides[get_ctx] = lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state))
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-cbs-inspection-token")
    monkeypatch.setattr("adaos.services.personalization_runtime.current_user_id", lambda: "fixture-owner")
    with TestClient(app) as client:
        route = f"/api/v1/applications/{application_ref}/cbs"
        assert client.get(route).status_code == 401
        response = client.get(route, headers={"X-AdaOS-Token": "fixture-cbs-inspection-token"})
    assert response.status_code == 200 and private_workspace not in response.text
    result = response.json()
    assert result["requirement_source"] == result["compilation"]
    assert result["compilation"]["requirements"] == [
        {"requirement_digest": item["requirement_digest"], "capability_ref": item["capability_ref"]}
        for item in compilation["requirements"]
    ]
    assert result["admission"] == {
        "admission_digest": native["admission_digest"], "project_release_digest": native["project_release_digest"],
        "compilation_digest": compilation["compilation_digest"], "status": "admitted",
        "requirements_total": 2, "requirements_resolved": 2,
    }
    assert ApplicationCBSService(state).inspect_admission(application_ref) == native


def test_current_evidence_review_reassesses_and_revokes_the_exact_committed_claim(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from jsonschema import validate

    from adaos.apps.api import application_cbs
    from adaos.services.agent_context import get_ctx
    from adaos.services.applications.cbs_browser import browser_cbs_summary, cbs_browser_summary_schema
    from adaos.services.artifact_pipeline.channels import ReleaseRepository
    from adaos.services.capability_binding_state.evidence_reviews import EvidenceReviewStore

    state, workspace = tmp_path / "state", tmp_path / "workspace"
    plan, packages = _release(tmp_path)
    ReleaseRepository(state / "artifact_pipeline" / "release-cache").put_release(plan)
    application_ref = "application:mail_client"
    compilation = _compilation()
    compilation["application_ref"] = application_ref
    compilation["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in compilation.items() if key != "compilation_digest"}
    )
    cbs = ApplicationCBSService(state)
    cbs.register(compilation)
    now = [FIXED_NOW]
    admissions = NativeApplicationCBSAdmissionService(state, now=lambda: now[0])
    admission = admissions.admit(
        application_ref=application_ref, compilation=compilation, release_plan=plan,
        package_store=packages, workspace_ref="workspace:home",
    )
    activation = NativeApplicationCBSActivationService(state, workspace, packages, now=lambda: now[0])
    activation_arguments = dict(
        admission=admission, release_plan=plan, application_id="mail_client",
        idempotency_key="exact-claim-review", actor_ref="user:fixture-owner",
    )
    installed = activation.activate(**activation_arguments)
    lock_path = workspace / ".adaos" / "workspace.lock.json"
    original_lock = lock_path.read_bytes()
    binding = dict(application_ref=application_ref, project_release_digest=plan.release.release_digest,
                   capability_ref="capability:mail.messages.manage", operation_id="list_messages")
    resolved = activation.observe_current_binding(**binding)
    link, = resolved.resolution.to_dict()["evidence"]
    route = f"/api/v1/applications/{application_ref}/cbs/admissions/{admission['admission_digest']}/evidence"

    app = FastAPI()
    app.include_router(application_cbs.router, prefix="/api")
    app.dependency_overrides[get_ctx] = lambda: SimpleNamespace(paths=SimpleNamespace(
        state_dir=lambda: state, workspace_dir=lambda: workspace,
    ))
    monkeypatch.setattr(application_cbs, "NativeApplicationCBSAdmissionService", lambda _: admissions)
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-cbs-review-token")
    monkeypatch.setattr("adaos.services.personalization_runtime.current_user_id", lambda: "fixture-owner")
    headers = {"X-AdaOS-Token": "fixture-cbs-review-token"}
    request = {"source_assessment_digest": link["assessment_digest"], "action": "reassess"}
    now[0] += timedelta(hours=2)
    with TestClient(app) as client:
        assert client.post(route, json=request).status_code == 401
        initial = client.get(route, headers=headers).json()
        assert initial["total"] == 2 and all(row["current_review_digest"] is None for row in initial["items"])
        assert client.post(route, headers=headers, json={
            **request, "source_assessment_digest": sha256_digest(b"unrelated"),
        }).status_code == 404
        with monkeypatch.context() as missing_cache:
            def unavailable_release_cache(*_args):
                raise FileNotFoundError("qualification release cache unavailable")

            missing_cache.setattr(ReleaseRepository, "get_release", unavailable_release_cache)
            first = client.post(route, headers=headers, json=request)
        assert first.status_code == 200 and first.json()["status"] == "admissible", first.text
        assert client.post(route, headers=headers, json=request).json() == first.json()
        assert client.post(route, headers=headers, json={
            **request, "action": "revoke", "reason": "Private review reason",
        }).status_code == 409
        revoked = client.post(route, headers=headers, json={
            **request, "action": "revoke", "reason": "Private review reason",
            "expected_review_digest": first.json()["review_digest"],
        })
        assert revoked.status_code == 200 and revoked.json()["status"] == "revoked", revoked.text
        assert client.post(route, headers=headers, json={
            **request, "expected_review_digest": revoked.json()["review_digest"],
        }).status_code == 409
        rows = client.get(route, headers=headers).json()["items"]

    current = {row["claim_digest"]: row for row in rows}
    assert current[link["claim_digest"]]["current_review_digest"] == revoked.json()["review_digest"]
    assert {row["status"] for row in rows} == {"admissible", "revoked"}
    reviews = EvidenceReviewStore(state)
    assert reviews.read_exact(first.json()["review_digest"])["assessment"]["status"] == "admissible"
    assert admissions.get_exact(application_ref, admission["admission_digest"]) == admission
    assert activation.activate(**activation_arguments).activation.idempotent_replay
    with pytest.raises(CurrentCBSBindingUnavailable, match="committed_resolution_evidence_changed"):
        activation.observe_current_binding(**binding)
    fresh_workspace = tmp_path / "another-workspace"
    fresh = NativeApplicationCBSActivationService(state, fresh_workspace, packages, now=lambda: now[0])
    with pytest.raises(NativeApplicationCBSActivationError, match="Current CBS evidence"):
        fresh.activate(**activation_arguments)
    assert not (fresh_workspace / ".adaos" / "workspace.lock.json").exists()
    assert lock_path.read_bytes() == original_lock

    lifecycle = cbs.lifecycle_projection(
        application_ref, runtime_selection={"source": "stable_installation", "release_digest": plan.release.release_digest},
        workspace_lock=installed.activation.workspace_lock, observed_at=now[0],
    )
    public = browser_cbs_summary(lifecycle)
    validate(public, cbs_browser_summary_schema())
    assert public["stages"]["resolution"]["evidence"] == {
        "status": "revoked", "count": 2, "stale_count": 0,
        "review": {"count": 1, "latest_reviewed_at": now[0].isoformat()},
    }
    assert "Private review reason" not in json.dumps(public)
    assert link["claim_digest"] not in json.dumps(public)


def test_native_cbs_admits_the_portable_state_contract_without_provisioning_a_space(tmp_path):
    from adaos.domain.capability_binding_state import StateContract
    from test_capability_binding_state_contracts import _state_contract

    plan, store = _release(tmp_path, stateful_provider=True)
    owner = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    state = _state_contract()
    owner.preflight_portable_contracts(plan, store)
    assert not owner.portable_catalog.root.exists()

    admission = owner.admit(
        application_ref="scenario:mail_client",
        compilation=_compilation(),
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:mail-client",
    )

    assert owner.portable_catalog.load(state.digest, StateContract) == state
    assert admission["status"] == "unresolved"
    assert admission["requirements_resolved"] == 1
    unbound, = admission["unresolved"]
    assert unbound["requirement_ref"] == "requirement:scenario.mail_client.mail"
    assert any(item["code"] == "insufficient_guarantee" and "no compatible StateSpace" in item["message"]
               for item in unbound["rejections"])


@pytest.mark.parametrize("changed_source", [False, True])
def test_registry_backfills_legacy_cbs_from_exact_published_project(tmp_path, changed_source):
    import hashlib
    import yaml
    from adaos.services.builder.cbs import compile_project_cbs
    from adaos.services.root.service import RootServiceError

    plan, packages = _release(tmp_path)
    project = {"id": "mail_client", "version": "1.0.0",
        "entrypoints": [{"id": "main", "presentation": "scenario:mail_client", "default": True}],
        "compatibility": {"required_contracts": ["capability:mail.messages.manage@^1.0.0"]}}
    path = tmp_path / "workspace/projects/mail_client/project.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(yaml.safe_dump(project), encoding="utf-8")
    proof = {"candidate_id": "accepted", "status": "passed", "release_digest": plan.release.release_digest,
        "project_manifest_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    state = tmp_path / "state"
    service = RootDeveloperService(ctx=SimpleNamespace(paths=SimpleNamespace(
        state_dir=lambda: state, workspace_dir=lambda: tmp_path / "workspace")))
    cbs = ApplicationCBSService(state)
    newer = cbs.register(compile_project_cbs({**project, "version": "2.0.0"}))
    if changed_source:
        path.write_text(yaml.safe_dump({**project, "version": "2.0.0"}), encoding="utf-8")
        with pytest.raises(RootServiceError, match="source changed"):
            service._ensure_published_project_cbs(plan=plan, publication=SimpleNamespace(package_store=packages),
                candidate_id="accepted", source_verification=proof)
        assert NativeApplicationCBSAdmissionService(state).find_by_project_release(plan.release.release_digest) is None
        return

    kwargs = dict(plan=plan, publication=SimpleNamespace(package_store=packages),
        candidate_id="accepted", source_verification=proof)
    admitted = service._ensure_published_project_cbs(**kwargs)
    assert admitted["status"] == "admitted"
    assert admitted["requirements_total"] == admitted["requirements_resolved"] == 2
    assert cbs.inspect("application:mail_client") == newer
    assert service._ensure_published_project_cbs(**kwargs)["admission_digest"] == admitted["admission_digest"]
    projection = SemanticRegistryProjection(registry_root=tmp_path / "registry", state_dir=state)
    assert projection.prepare_release(plan, package_store=packages)["status"] == "prepared"
    assert not (tmp_path / "workspace/.adaos/workspace.lock.json").exists()


def test_listed_project_publication_materializes_application_catalog_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plan, _packages = _release(tmp_path)
    primary = plan.release.components[0]
    composition = ProjectCompositionLock(
        project_definition_digest="sha256:" + "1" * 64,
        profiles=("adaos.default_install.v1",),
        members=tuple(
            ProjectMemberLock(
                ref=component.key,
                package_digest=component.digest,
                role="primary" if component.key == primary.key else "implementation",
                exposure="application" if component.key == primary.key else "project_only",
                lifecycle="bound",
                relations=("presents",) if component.kind == "scenario" else ("realizes",),
            )
            for component in plan.release.components
        ),
        project_dependencies=(),
        entrypoints=(
            {"id": "main", "presentation": "mail_client", "default": True},
        ),
        compatibility={},
        lifecycle={},
    )
    project_release = replace(
        plan.release,
        composition_lock=composition,
        release_digest=None,
    ).seal()
    workspace = tmp_path / "workspace"
    project_root = workspace / "projects" / "mail_client"
    project_root.mkdir(parents=True)
    (project_root / "project.yaml").write_text(
        """\
schema: adaos.project.v1
kind: project
id: mail_client
version: 1.0.0
catalog:
  title: Mail Client
  description: Portable mail client
  categories: [mail]
publication:
  visibility: listed
""",
        encoding="utf-8",
    )
    state = tmp_path / "state"
    applications = ApplicationService(ApplicationStore(state))
    monkeypatch.setattr(
        "adaos.services.applications.get_application_service",
        lambda _state: applications,
    )
    monkeypatch.setattr(
        "adaos.sdk.builder.applications.publisher_context",
        lambda: {
            "publisher_ref": "subnet:publisher",
            "display_name": "Publisher",
            "subnet_short_ref": "publisher",
            "release_key_ref": "key:publisher/releases",
            "release_key_fingerprint": "sha256:" + "2" * 64,
            "home_zone": "global",
            "trust_relation": "local",
        },
    )
    paths = SimpleNamespace(
        workspace_dir=lambda: workspace,
        state_dir=lambda: state,
    )
    service = RootDeveloperService(ctx=SimpleNamespace(paths=paths))

    application, release = service._public_application_for_candidate(
        "candidate-mail",
        project_id="mail_client",
        release_digest=str(project_release.release_digest),
        project_release=project_release,
    )

    assert application.application_id == "mail_client"
    assert application.visibility == "public"
    assert release.project_release == project_release
    assert applications.store.get_channels("mail_client")["channels"] == {
        "stable": project_release.release_digest
    }


def test_ui_admission_selects_application_entrypoint_from_multiple_scenarios(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path, include_supporting_scenario=True)
    compilation = _compilation()

    admitted = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    ).admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"candidate_id": "candidate-mail"},
    )

    assert admitted["status"] == "admitted"
    assert admitted["requirements_total"] == admitted["requirements_resolved"] == 2


def test_ui_admission_uses_physical_presentation_for_application_aggregate(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path, include_supporting_scenario=True)
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation["presentation_ref"] = "scenario:mail_client"
    compilation["compilation_digest"] = canonical_payload_digest(
        {
            key: value
            for key, value in compilation.items()
            if key != "compilation_digest"
        }
    )

    admitted = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    ).admit(
        application_ref="application:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"candidate_id": "candidate-mail"},
    )

    assert admitted["status"] == "admitted"
    ui_resolution = next(
        item
        for item in admitted["resolutions"]
        if item["requirement_ref"] == "requirement:scenario.mail_client.ui"
    )
    main_package = next(
        item
        for item in plan.packages
        if item.kind == "scenario" and item.artifact_id == "mail_client"
    )
    assert ui_resolution["delivery"]["package_digest"] == main_package.digest


def test_native_application_commits_all_requirement_resolutions_in_one_workspace_lock(
    tmp_path: Path, monkeypatch,
) -> None:
    plan, package_store = _release(tmp_path)
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation["compilation_digest"] = canonical_payload_digest(
        {
            key: value
            for key, value in compilation.items()
            if key != "compilation_digest"
        }
    )
    state_dir = tmp_path / "state"
    workspace_root = tmp_path / "workspace"
    admitted = NativeApplicationCBSAdmissionService(
        state_dir, now=lambda: FIXED_NOW
    ).admit(
        application_ref="application:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=package_store,
        workspace_ref="workspace:home",
        evidence_context={"application_id": "mail_client"},
    )

    activated = NativeApplicationCBSActivationService(
        state_dir=state_dir,
        workspace_root=workspace_root,
        package_store=package_store,
        now=lambda: FIXED_NOW,
    ).activate(
        admission=admitted,
        release_plan=plan,
        application_id="mail_client",
        idempotency_key="mail-client-install",
        actor_ref="user:owner",
    )

    lock = activated.activation.workspace_lock
    assert lock.to_dict()["slots"]["mail_client"]["release_digest"] == (
        plan.release.release_digest
    )
    assert lock.cbs is not None
    assert len(lock.cbs["binding_instances"]) == 2
    assert lock.cbs["application_resolution_ref"].startswith(
        "application-resolution:workspace-set/"
    )
    assert lock.cbs["application_resolution_digest"] == (
        activated.resolution_set_digest
    )
    assert lock.cbs["resolution_plan_digest"] == activated.plan_set_digest
    plan_record = (
        state_dir
        / "applications"
        / "cbs-activation-sets"
        / "plans"
        / f"{activated.plan_set_digest.removeprefix('sha256:')}.json"
    )
    assert json.loads(plan_record.read_text(encoding="utf-8"))["plans"]
    assert (workspace_root / "scenarios" / "mail_client").is_dir()
    assert (workspace_root / "skills" / "mail_provider").is_dir()

    identities = LocalIdentityStore(
        state_dir / "capability-binding-state" / "local"
    )
    for item in lock.cbs["binding_instances"]:
        observed = identities.by_digest(
            str(item["ref"]), str(item["revision_digest"]), BindingInstance
        )
        assert observed.authority_epoch == item["authority_epoch"]

    from jsonschema import Draft202012Validator
    from adaos.services.applications import cbs_browser
    from adaos.services.applications.cbs_browser import (
        cbs_browser_summary_schema, cbs_requirement_schema, observe_cbs_browser_requirements, observe_cbs_browser_summary,
        observe_cbs_requirement_contracts,
    )
    from test_application_registry_navigation import application, installation

    store = ApplicationStore(state_dir)
    app = store.save_application(application("mail_client", "mail_client"), expected_revision=0)
    release = ApplicationRelease(application_id=app.application_id, publisher_ref=app.publisher_ref,
        project_release=plan.release, accepted_candidate_id="candidate-mail", lifecycle="stable",
        acceptance_evidence=({"status": "passed", "validator": "test"},), provenance_refs=(plan.release.release_digest,))
    store.put_release(release)
    installed = store.save_installation(installation(release), expected_revision=0)
    owner = SimpleNamespace(paths=SimpleNamespace(workspace_dir=lambda: workspace_root))
    observe = lambda: observe_cbs_browser_summary(owner, store, app.application_id)
    summary = observe()
    Draft202012Validator(cbs_browser_summary_schema()).validate(summary)
    assert summary["state"] == "observed" and summary["selected_release_digest"] == release.release_digest
    assert summary["stages"]["requirement"] == {"status": "compiled", "count": 2}
    assert summary["stages"]["resolution"]["status"] == "admitted"
    assert summary["stages"]["resolution"]["evidence"]["count"] == 2
    assert summary["stages"]["plan"] == {"status": "ready", "count": 2}
    assert summary["stages"]["activation"] == {"status": "active"}
    assert summary["stages"]["lock"] == {"status": "committed"}
    requirements = observe_cbs_browser_requirements(owner, store, app.application_id,
                                                   release_digest=release.release_digest, offset=0, limit=1)
    assert requirements["state"] == "observed" and requirements["has_more"]
    requirement, = requirements["requirements"]
    Draft202012Validator(cbs_requirement_schema()).validate(requirement)
    assert requirement["basis"] == "workspace_lock"
    selected_resolution = next(item for item in admitted["resolutions"]
                               if item["resolution_digest"] == requirement["provenance"]["resolution_digest"])
    selected_contract, = [item for item in selected_resolution["selected_contracts"]
                          if item["kind"] == "capability" and item["ref"] == requirement["capability_ref"]]
    assert requirement["selected_capability_contract"] == {
        "capability_ref": selected_contract["ref"], "version": selected_contract["version"],
        "digest": selected_contract["digest"],
    }

    def observe_contracts():
        return observe_cbs_requirement_contracts(
            owner, store, app.application_id, release_digest=release.release_digest,
            requirement_digest=requirement["requirement_digest"], offset=0, limit=20,
        )

    contracts = observe_contracts()
    assert contracts["state"] == "observed" and not contracts["has_more"]
    addresses = {}
    for row in contracts["contracts"]:
        Draft202012Validator(cbs_browser.cbs_requirement_contract_schema()).validate(row)
        assert row["basis"] == "workspace_lock"
        assert row["resolution_digest"] == selected_resolution["resolution_digest"]
        addresses[row["kind"]] = row["digest"]
    assert addresses == {
        "capability_contract": selected_contract["digest"],
        "binding_definition": selected_resolution["binding_definition"]["digest"],
    }

    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import registry_cbs_dependencies
    from adaos.services.applications.registry_cbs_dependencies import observe_installed_cbs_impact

    ApplicationRegistryProjection(state_dir).navigation.rebuild(store)
    with monkeypatch.context() as prepared:
        prepared.setattr(cbs_browser, "load_workspace_lock",
                         lambda *_: pytest.fail("CBS detail reopened the legacy WorkspaceLock reader"))
        prepared.setattr(WorkspaceLock, "from_mapping",
                         staticmethod(lambda *_: pytest.fail("CBS detail decoded an unchanged WorkspaceLock")))
        assert observe() == summary
        assert observe_cbs_browser_requirements(owner, store, app.application_id,
            release_digest=release.release_digest, offset=0, limit=1) == requirements
        assert observe_contracts() == contracts

    lock_path = workspace_root / ".adaos" / "workspace.lock.json"
    original_lock = lock_path.read_bytes()
    observe_lock = cbs_browser._read_lifecycle_workspace_lock
    changed_lock = replace(lock, lock_revision=lock.lock_revision + 1, previous_lock_revision=lock.lock_revision)

    def replace_after_observation(path):
        current = observe_lock(path)
        if current.revision == lock.lock_revision:
            path.write_text(json.dumps(changed_lock.to_dict()), encoding="utf-8")
        return current

    try:
        with monkeypatch.context() as changing:
            changing.setattr(cbs_browser, "_read_lifecycle_workspace_lock", replace_after_observation)
            assert observe()["state"] == "changing"
        assert observe_contracts() == contracts

        legacy = json.loads(original_lock)
        legacy["lock_digest"] = None
        lock_path.write_text(json.dumps(legacy), encoding="utf-8")
        assert observe() == summary
        legacy["lock_digest"] = "sha256:" + lock.to_dict()["lock_digest"].split(":", 1)[1].upper()
        lock_path.write_text(json.dumps(legacy), encoding="utf-8")
        assert observe() == summary
        assert observe_cbs_browser_requirements(owner, store, app.application_id,
            release_digest=release.release_digest, offset=0, limit=1) == requirements

        lock_path.write_text("{", encoding="utf-8")
        assert observe()["state"] == "unavailable"
    finally:
        lock_path.write_bytes(original_lock)

    binding_digest = lock.cbs["binding_instances"][0]["revision_digest"]
    row = {"application_id": app.application_id, "release_digest": release.release_digest,
           "installation_revision": installed.revision, "admission_digest": admitted["admission_digest"]}
    basis, impact = observe_installed_cbs_impact(state_dir, workspace_root, "binding_instance", binding_digest, offset=0, limit=2)
    assert basis == lock.to_dict()["lock_digest"] and impact.applications == (row,)

    from adaos.services import application_launcher_events
    from adaos.services.capability_binding_state.evidence import ExternalChangeMonitorStore

    monitor = ExternalChangeMonitorStore.for_node(state_dir)
    binding_ref = lock.cbs["binding_instances"][0]["ref"]
    reported_at = FIXED_NOW + timedelta(minutes=3)
    provider = monitor.observe(dependency_ref=binding_ref, observed_at=reported_at.isoformat(),
        trust_domain="test-provider", observed_version="fixture-next", source={"kind": "test", "ref": "fixture:provider"},
        provenance={"observer": "fixture-monitor"})
    notify = []
    with monkeypatch.context() as scoped:
        scoped.setattr(application_launcher_events, "publish_application_dashboard_changed", lambda _, key: notify.append(key))
        registry_cbs_dependencies.notify_local_cbs_identity_changes(
            state_dir, workspace_root, set(), provider_addresses={sha256_digest(binding_ref.encode("utf-8"))},
            cancelled=lambda: False,
        )
    assert notify == [app.application_id]
    provider_view = observe()
    Draft202012Validator(cbs_browser_summary_schema()).validate(provider_view)
    assert provider_view["stages"]["activation"] == {"status": "active", "provider_observations": {
        "status": "observed", "count": 1, "latest_observed_at": reported_at.isoformat(),
    }}
    assert provider_view["stages"]["resolution"] == summary["stages"]["resolution"]
    assert provider_view["stages"]["lock"] == summary["stages"]["lock"]
    assert "fixture:provider" not in json.dumps(provider_view)
    assert observe_installed_cbs_impact(state_dir, workspace_root, "provider_observation", provider.digest,
                                        offset=0, limit=2)[1].applications == (row,)
    assessment = admitted["resolutions"][0]["evidence"][0]["assessment_digest"]
    assert observe_installed_cbs_impact(state_dir, workspace_root, "evidence_assessment", assessment,
                                        offset=0, limit=2)[1].applications == (row,)

    contract = addresses["capability_contract"]
    definition = addresses["binding_definition"]
    child_resolution = selected_resolution["resolution_digest"]
    with monkeypatch.context() as current:
        current.setattr(NativeApplicationCBSAdmissionService, "get_exact", lambda *_: pytest.fail("prepared member opened admission"))
        current.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                        staticmethod(lambda *_: pytest.fail("prepared reverse read parsed the resolution set")))
        current.setattr(registry_cbs_dependencies, "_decode_workspace_lock",
                        lambda *_: pytest.fail("prepared reverse read decoded the WorkspaceLock"))
        for kind, digest in (("capability_contract", contract), ("binding_definition", definition),
                             ("application_resolution", child_resolution)):
            assert observe_installed_cbs_impact(state_dir, workspace_root, kind, digest, offset=0, limit=2)[1].applications == (row,)
        assert observe_installed_cbs_impact(state_dir, workspace_root, "state_contract", contract, offset=0, limit=2)[1].applications == ()

    assert observe_installed_cbs_impact(state_dir, workspace_root, "state_space", assessment,
                                        offset=0, limit=2)[1].applications == ()
    recompiled = {**compilation, "compiler_version": "1.2.0"}
    recompiled["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in recompiled.items() if key != "compilation_digest"}
    )
    requalified = NativeApplicationCBSAdmissionService(state_dir, now=lambda: FIXED_NOW + timedelta(minutes=5)).admit(
        application_ref=admitted["application_ref"], compilation=recompiled, release_plan=plan,
        package_store=package_store, workspace_ref="workspace:home", evidence_context={"application_id": "mail_client"},
    )
    next_assessment = requalified["resolutions"][0]["evidence"][0]["assessment_digest"]
    assert next_assessment != assessment
    assert observe_installed_cbs_impact(state_dir, workspace_root, "evidence_assessment", next_assessment,
                                        offset=0, limit=2)[1].applications == ()
    assert observe_installed_cbs_impact(state_dir, workspace_root, "evidence_assessment", assessment,
                                        offset=0, limit=2)[1].applications == (row,)

    # A prior Workspace set still names the admitted resolution by its exact
    # digest, even after the latest admission has moved to another revision.
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    resolution_dir = plan_record.parent.parent / "resolutions"
    committed_source = resolution_dir / f"{activated.resolution_set_digest.removeprefix('sha256:')}.json"
    committed_bytes = committed_source.read_bytes()
    legacy = json.loads(committed_bytes)
    reordered = replace(lock, components=tuple(reversed(lock.components)))
    assert reordered.to_dict()["lock_digest"] == lock.to_dict()["lock_digest"]
    registry_cbs_dependencies.publish_committed_cbs_dependencies(
        state_dir, workspace_root, previous_lock=None, lock=reordered, resolution_set=legacy,
        source_bytes_digest=sha256_digest(committed_bytes),
        changed_application_ref=None,
    )
    committed_source.write_text(json.dumps({**legacy, "members": []}), encoding="utf-8")
    with pytest.raises(NavigationProjectionUnavailable, match="cbs_resolution_source_changed"):
        observe_installed_cbs_impact(state_dir, workspace_root, "binding_instance", binding_digest, offset=0, limit=2)
    committed_source.write_bytes(committed_bytes)
    legacy.pop("resolution_set_digest")
    legacy.pop("resolution_set_ref")
    for member in legacy["members"]:
        member.pop("contract_dependencies")
    legacy["resolution_set_ref"] = "application-resolution:workspace-set/" + canonical_payload_digest(legacy)[7:31]
    legacy_digest = canonical_payload_digest(legacy)
    atomic_write_json(resolution_dir / f"{legacy_digest.removeprefix('sha256:')}.json",
                      {**legacy, "resolution_set_digest": legacy_digest})
    legacy_lock = replace(lock, cbs={**lock.cbs, "application_resolution_ref": legacy["resolution_set_ref"],
                                  "application_resolution_digest": legacy_digest})
    atomic_write_json(workspace_root / ".adaos/workspace.lock.json", legacy_lock.to_dict())
    with monkeypatch.context() as unprepared:
        unprepared.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                           staticmethod(lambda *_: pytest.fail("ordinary impact read enumerated Workspace members")))
        for kind, digest in (("capability_contract", contract), ("binding_definition", definition)):
            assert observe_installed_cbs_impact(
                state_dir, workspace_root, kind, digest, offset=0, limit=2,
            ) == (None, None)
    assert registry_cbs_dependencies.rebuild_current_cbs_dependencies(state_dir, workspace_root)["status"] == "ready"
    for kind, digest in (("capability_contract", contract), ("binding_definition", definition)):
        basis, prepared_impact = observe_installed_cbs_impact(state_dir, workspace_root, kind, digest, offset=0, limit=2)
        assert basis == legacy_lock.to_dict()["lock_digest"] and prepared_impact.applications == (row,)

    omitted_slot = replace(lock, slots=tuple(slot for slot in lock.slots if slot.slot_id != "mail_client"))
    atomic_write_json(workspace_root / ".adaos/workspace.lock.json", omitted_slot.to_dict())
    assert observe_installed_cbs_impact(state_dir, workspace_root, "binding_instance", binding_digest,
                                        offset=0, limit=2) == (None, None)
    assert registry_cbs_dependencies.rebuild_current_cbs_dependencies(state_dir, workspace_root)["status"] == "ready"
    assert observe_installed_cbs_impact(state_dir, workspace_root, "binding_instance", binding_digest,
                                        offset=0, limit=2)[1].applications == ()

    atomic_write_json(workspace_root / ".adaos/workspace.lock.json", lock.to_dict())

    updated = NativeApplicationCBSActivationService(
        state_dir=state_dir, workspace_root=workspace_root, package_store=package_store,
        now=lambda: FIXED_NOW + timedelta(minutes=5),
    ).activate(admission=requalified, release_plan=plan, application_id="mail_client",
               idempotency_key="mail-client-requalified", actor_ref="user:owner")
    assert updated.activation.status == "completed" and updated.resolution_set_digest != activated.resolution_set_digest
    with monkeypatch.context() as current:
        current.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                        staticmethod(lambda *_: pytest.fail("requalified reverse read parsed the resolution set")))
        assert observe_installed_cbs_impact(state_dir, workspace_root, "evidence_assessment", next_assessment,
            offset=0, limit=2)[1].applications == ({**row, "admission_digest": requalified["admission_digest"]},)
        assert observe_installed_cbs_impact(state_dir, workspace_root, "evidence_assessment", assessment,
            offset=0, limit=2)[1].applications == ()

    build = ApplicationCBSService.lifecycle_projection

    def remove_after_observation(*args, **kwargs):
        value = build(*args, **kwargs)
        store.save_installation(replace(installed, revision=2, status="removed"), expected_revision=1)
        return value

    monkeypatch.setattr(ApplicationCBSService, "lifecycle_projection", remove_after_observation)
    changed = observe()
    assert changed["state"] == "changing" and changed["selected_release_digest"] is None
    assert all(stage["status"] == "not_available" for stage in changed["stages"].values())
    assert observe_installed_cbs_impact(state_dir, workspace_root, "binding_instance", binding_digest,
                                        offset=0, limit=2)[1].applications == ()


@pytest.mark.parametrize(("application_id", "older_writer"), [("mail_client", False), ("mail_focus", False), ("mail_focus", True)])
def test_native_cbs_retirement_commits_the_member_removal_and_reverse_cut(tmp_path, monkeypatch, application_id, older_writer):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import registry_cbs_dependencies
    from adaos.services.applications.cbs_activation import read_committed_cbs_resolution_set
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.capability_binding_state.evidence import ExternalChangeMonitorStore
    from test_application_registry_navigation import application, installation

    plan, packages = _release(tmp_path)
    state, workspace = tmp_path / "state", tmp_path / "workspace"
    owner = NativeApplicationCBSActivationService(state, workspace, packages, now=lambda: FIXED_NOW)
    manager = owner.activation_manager
    neighbour = _scenario_named(tmp_path / "source", "other_app")
    packages.put(neighbour.archive_bytes, expected_digest=neighbour.ref.digest)
    other_plan = build_project_release(project_id="other_app", version=neighbour.ref.version,
        source_ref=_source("projects/other_app/"), components=(neighbour.ref,), catalog=PackageCatalog())
    policy = {"mode": "skip", "approved_by": "pytest", "reason": "no runtime in this fixture"}
    manager.activate(other_plan, slot_id="other_app", idempotency_key="neighbour", reload_policy=policy, health_policy=policy)
    project_id = plan.release.project_id
    compilation = {**_compilation(), "application_ref": f"application:{application_id}"}
    compilation["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in compilation.items() if key != "compilation_digest"},
    )
    admitted = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW).admit(
        application_ref=compilation["application_ref"], compilation=compilation,
        release_plan=plan, package_store=packages, workspace_ref="workspace:home",
    )
    applications = ApplicationStore(state)
    app = applications.save_application(
        replace(application(application_id, project_id), legacy_project_id=project_id), expected_revision=0,
    )
    release = applications.put_release(ApplicationRelease(application_id=app.application_id, publisher_ref=app.publisher_ref,
        project_release=plan.release, accepted_candidate_id="candidate-mail", lifecycle="stable",
        acceptance_evidence=({"status": "passed", "validator": "test"},), provenance_refs=(plan.release.release_digest,)))
    applications.save_installation(installation(release), expected_revision=0)
    ApplicationRegistryProjection(state).navigation.rebuild(applications)
    with monkeypatch.context() as legacy_member:
        if older_writer:
            build_member = NativeApplicationCBSActivationService._application_member

            def without_assessment_refs(service, **inputs):
                result = build_member(service, **inputs)
                result.pop("assessment_refs")
                return result

            legacy_member.setattr(NativeApplicationCBSActivationService, "_application_member", without_assessment_refs)
        activation = owner.activate(admission=admitted, release_plan=plan, application_id=application_id,
            idempotency_key="activate-cbs", actor_ref="user:owner")
    previous = activation.activation.workspace_lock
    binding_digest = previous.cbs["binding_instances"][0]["revision_digest"]
    _, before = registry_cbs_dependencies.observe_installed_cbs_impact(
        state, workspace, "binding_instance", binding_digest, offset=0, limit=2,
    )
    assert [row["application_id"] for row in before.applications] == [app.application_id]
    assessment = admitted["evidence_assessments"][0]
    with monkeypatch.context() as addressed_assessment:
        addressed_assessment.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                                     staticmethod(lambda *_: pytest.fail("assessment lookup scanned admission history")))
        basis, exact_assessment = registry_cbs_dependencies.observe_installed_cbs_impact(
            state, workspace, "evidence_assessment", assessment["assessment_digest"],
            offset=0, limit=2, assessment_ref=assessment["assessment_ref"],
        )
        assert basis == previous.to_dict()["lock_digest"] and exact_assessment.applications == before.applications
        _, different_assessment = registry_cbs_dependencies.observe_installed_cbs_impact(
            state, workspace, "evidence_assessment", assessment["assessment_digest"],
            offset=0, limit=2, assessment_ref="evidence-assessment:other",
        )
        assert different_assessment.applications == ()
    monitor = ExternalChangeMonitorStore.for_node(state)
    instance_ref = previous.cbs["binding_instances"][0]["ref"]
    lock_at_activation = (workspace / ".adaos/workspace.lock.json").read_bytes()

    def observe_provider(ref, version, *, minutes=0):
        return monitor.observe(
            dependency_ref=ref, observed_at=(FIXED_NOW + timedelta(minutes=minutes)).isoformat(),
            observed_version=version, trust_domain="local",
            source={"kind": "provider", "ref": "fixture:local-binding"}, provenance={"observer": "node:fixture"},
        )

    first = observe_provider(instance_ref, "1")
    latest = observe_provider(instance_ref, "2", minutes=1)
    unrelated = observe_provider("binding-instance:unrelated", "1")
    assert latest.digest != first.digest
    assert (workspace / ".adaos/workspace.lock.json").read_bytes() == lock_at_activation
    monkeypatch.setattr(ExternalChangeMonitorStore, "history", lambda *_: pytest.fail("provider history traversed"))

    def provider_page(value):
        return registry_cbs_dependencies.observe_installed_cbs_impact(
            state, workspace, "provider_observation", value.digest, offset=0, limit=2,
        )

    with monkeypatch.context() as current:
        current.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                        staticmethod(lambda *_: pytest.fail("provider queried the Workspace member inventory")))
        for observed in (first, latest):
            provider_cut, provider_results = provider_page(observed)
            assert provider_cut == previous.to_dict()["lock_digest"]
            assert provider_results.applications == before.applications
        assert provider_page(unrelated)[1].applications == ()
        with pytest.raises(NavigationProjectionUnavailable, match="cbs_provider_observation_unavailable"):
            provider_page(SimpleNamespace(digest=sha256_digest(b"absent observation")))

    if application_id != project_id:
        navigation = ApplicationRegistryProjection(state).navigation
        scope = registry_cbs_dependencies._indexed_scope(workspace)
        legacy_scope = registry_cbs_dependencies._indexed_scope(workspace, canonical_project_slots=False)
        with navigation._write() as connection:
            connection.execute("UPDATE application_cbs_dependency_edge SET scope=?,slot_current=0 WHERE scope=?",
                               (legacy_scope, scope))
            connection.execute("UPDATE application_cbs_dependency_cut SET scope=? WHERE scope=?", (legacy_scope, scope))
        with monkeypatch.context() as legacy:
            legacy.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                           staticmethod(lambda *_: pytest.fail("legacy prepared cut scanned the resolution set")))
            assert registry_cbs_dependencies.observe_installed_cbs_impact(
                state, workspace, "binding_instance", binding_digest, offset=0, limit=2,
            ) == (None, None)
        assert provider_page(latest) == (None, None)
        assert registry_cbs_dependencies.rebuild_current_cbs_dependencies(
            state, workspace, only_if_unprepared=True,
        )["status"] == "ready"
        assert provider_page(latest)[1].applications == before.applications
        with monkeypatch.context() as native_cut:
            native_cut.setattr(registry_cbs_dependencies, "_decode_workspace_lock",
                               lambda *_: pytest.fail("reparsed the verified WorkspaceLock"))
            assert registry_cbs_dependencies.rebuild_current_cbs_dependencies(
                state, workspace, only_if_unprepared=True,
            )["reused"] is True

    watch = registry_cbs_dependencies.WorkspaceCBSDependencyWatch()
    assert watch.observe(state, workspace)["reused"] is True
    with monkeypatch.context() as writer:
        if older_writer:
            writer.setattr(registry_cbs_dependencies, "publish_committed_cbs_dependencies", lambda *_args, **_kwargs: None)
        proof = owner.retire_workspace_slot(application_id=application_id, project_id=project_id,
            release_digest=plan.release.release_digest, removable_packages={item.key: item.digest for item in plan.packages})
    assert proof["status"] == "retired"
    current = manager.load_lock()
    assert current.slots == tuple(slot for slot in previous.slots if slot.project_id == "other_app")
    assert current.components == (neighbour.ref,)
    assert current.cbs["binding_instances"] == []
    assert current.cbs["application_resolution_digest"] != previous.cbs["application_resolution_digest"]
    retained, _ = read_committed_cbs_resolution_set(state, activation.resolution_set_ref, activation.resolution_set_digest)
    assert retained["members"][0]["admission_digest"] == admitted["admission_digest"]
    if older_writer:
        assert provider_page(latest) == (None, None)
        assert watch.observe(state, workspace) == {
            "status": "ready", "resolution_set_digest": current.cbs["application_resolution_digest"], "members": 0,
        }
        with monkeypatch.context() as steady:
            steady.setattr(registry_cbs_dependencies, "rebuild_current_cbs_dependencies",
                           lambda *_args, **_kwargs: pytest.fail("repeated unchanged Workspace reconciliation"))
            assert watch.observe(state, workspace) == {"status": "unchanged"}
    with monkeypatch.context() as guard:
        guard.setattr(registry_cbs_dependencies, "_decode_workspace_lock",
                      lambda *_: pytest.fail("retirement did not publish the addressed reverse cut"))
        basis, impacts = registry_cbs_dependencies.observe_installed_cbs_impact(
            state, workspace, "binding_instance", binding_digest, offset=0, limit=2,
        )
    assert basis == proof["workspace_lock_digest"] and impacts.applications == ()
    assert provider_page(latest)[1].applications == ()


def test_prepared_cbs_impact_pages_current_installs_and_checks_pending_off_page(tmp_path, monkeypatch):
    from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import registry_cbs_dependencies as impact
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from test_application_registry_navigation import application, installation, release

    state, workspace = tmp_path / "state", tmp_path / "workspace"
    store = ApplicationStore(state)
    installed = {}
    members, slots = [], []
    target = sha256_digest(b"shared contract")
    state_ref = "state-space:shared-fixture"
    for application_id in ("a_no_slot", "b_other_release", "c_removed", "d_first", "e_second"):
        value = store.save_application(application(application_id, application_id), expected_revision=0)
        committed = store.put_release(release(value, application_id))
        selected = (store.put_release(release(value, application_id, version="2.0.0"))
                    if application_id == "b_other_release" else committed)
        status = "removed" if application_id == "c_removed" else "active"
        installed[application_id] = store.save_installation(installation(selected, status=status), expected_revision=0)
        if application_id != "a_no_slot":
            slots.append(WorkspaceSlot(application_id, application_id, "1.0.0", committed.release_digest))
        members.append({
            "application_ref": f"application:{application_id}", "project_release_digest": committed.release_digest,
            "admission_digest": sha256_digest(application_id.encode()), "resolutions": [],
            "binding_instances": [], "evidence": [],
            "state_attachments": [{"state_space_ref": state_ref, "revision_digest": sha256_digest(b"state revision")}],
            "contract_dependencies": {"capability_contract": [], "binding_definition": [], "state_contract": [target]},
        })
    workspace_set = {"schema": "adaos.application.cbs_resolution_set.v1", "workspace_ref": "workspace:home", "members": members}
    workspace_set["resolution_set_ref"] = "application-resolution:workspace-set/" + canonical_payload_digest(workspace_set)[7:31]
    digest = canonical_payload_digest(workspace_set)
    workspace_set["resolution_set_digest"] = digest
    source_path = state / "applications/cbs-activation-sets/resolutions" / f"{digest[7:]}.json"
    source_digest = atomic_write_json(source_path, workspace_set, content_digest=True)
    lock = WorkspaceLock(1, FIXED_NOW.isoformat(), slots=tuple(slots), cbs={
        "application_resolution_ref": workspace_set["resolution_set_ref"], "application_resolution_digest": digest,
        "resolution_plan_ref": "resolution-plan:application-set/test", "resolution_plan_digest": sha256_digest(b"plan"),
        "writer_protocol": "cbs-single-writer-v1", "binding_instances": [], "state_spaces": [],
        "state_attachments": [], "evidence_set_digest": sha256_digest(b"evidence"),
    })
    atomic_write_json(workspace / ".adaos/workspace.lock.json", lock.to_dict())
    navigation = ApplicationRegistryProjection(state).navigation
    navigation.rebuild(store)
    impact.publish_committed_cbs_dependencies(state, workspace, previous_lock=None, lock=lock,
        resolution_set=workspace_set, source_bytes_digest=source_digest, changed_application_ref=None)
    assert impact.observe_committed_cbs_member(state, workspace, lock, "application:d_first") == members[3]
    assert impact.observe_committed_cbs_member(state, workspace, lock, "application:a_no_slot") is None
    native_source = source_path.read_bytes()
    source_path.write_bytes(native_source + b"\n")
    assert impact.observe_committed_cbs_member(state, workspace, lock, "application:d_first") is None
    source_path.write_bytes(native_source)
    monkeypatch.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                        staticmethod(lambda *_: pytest.fail("current cut opened Workspace member inventory")))

    def page(offset=0):
        basis, result = impact.observe_installed_cbs_impact(state, workspace, "state_contract", target, offset=offset, limit=1)
        assert basis == lock.to_dict()["lock_digest"]
        return result.applications

    for offset, application_id in enumerate(("d_first", "e_second")):
        assert page(offset) == ({"application_id": application_id,
            "release_digest": installed[application_id].installed_release_digest, "installation_revision": 1,
            "admission_digest": sha256_digest(application_id.encode())},)
    assert page(2) == ()
    from adaos.services import application_launcher_events
    from adaos.services.capability_binding_state.local_state import STATE_SPACE_DIRECTORY

    published = []
    monkeypatch.setattr(application_launcher_events, "publish_application_dashboard_changed",
                        lambda target_state, app_id: published.append((target_state, app_id)))
    addresses = {(STATE_SPACE_DIRECTORY, sha256_digest(state_ref.encode("utf-8"))),
                 (STATE_SPACE_DIRECTORY, sha256_digest(b"unrelated state"))}
    assert impact.notify_local_cbs_identity_changes(state, workspace, addresses, cancelled=lambda: False) == (
        "d_first", "e_second",
    )
    assert published == [(state, "d_first"), (state, "e_second")]
    # A previous cut cannot wake consumers once the native WorkspaceLock moves.
    atomic_write_json(workspace / ".adaos/workspace.lock.json", replace(lock, lock_revision=2).to_dict())
    assert impact.notify_local_cbs_identity_changes(state, workspace, addresses, cancelled=lambda: False) == ()
    assert impact.observe_committed_cbs_member(state, workspace, lock, "application:d_first") is None
    atomic_write_json(workspace / ".adaos/workspace.lock.json", lock.to_dict())
    assert len(published) == 2

    navigation.begin_installation(installed["a_no_slot"])
    assert page()[0]["application_id"] == "d_first"
    navigation.begin_installation(installed["e_second"])
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        page()
    store.save_installation(replace(installed["e_second"], revision=2), expected_revision=1)
    assert page()[0]["application_id"] == "d_first"
    assert page(1)[0]["installation_revision"] == 2


def test_browser_cbs_summary_excludes_private_source_fields() -> None:
    from jsonschema import Draft202012Validator
    from adaos.services.applications.cbs_browser import browser_cbs_summary, cbs_browser_summary_schema

    private = "secret-credential:https://private.provider.invalid:C:/private/evidence:account"
    value = browser_cbs_summary({
        "application_ref": private, "compilation_digest": private,
        "requirement": {"status": "compiled", "count": 12, "requirements": [{"endpoint": private}]},
        "resolution": {"status": "rejected", "summary": private, "reason": private, "admission_digest": private,
                       "evidence": {"status": "stale", "count": 1, "stale_count": 1, "private_evidence": private}},
        "plan": {"status": "not_created", "plan_digests": [private]},
        "activation": {"status": "blocked", "release_digest": private, "account": private},
        "lock": {"status": private, "path": private},
    })
    Draft202012Validator(cbs_browser_summary_schema()).validate(value)
    assert "private" not in json.dumps(value, sort_keys=True)
    assert value["selected_release_digest"] is None
    assert value["stages"]["resolution"]["status"] == "rejected"
    assert value["stages"]["resolution"]["evidence"] == {"status": "stale", "count": 1, "stale_count": 1}
    assert value["stages"]["activation"]["status"] == "blocked"
    assert value["stages"]["lock"]["status"] == "not_available"


@pytest.mark.parametrize("application_id", ["mail_client", "mail_focus"])
def test_current_capability_binding_reads_committed_member_not_latest_admission(tmp_path, monkeypatch, application_id):
    plan, packages = _release(tmp_path)
    state, workspace = tmp_path / "state", tmp_path / "workspace"
    application_ref = f"application:{application_id}"
    compilation = _compilation()
    compilation["application_ref"] = application_ref
    compilation["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in compilation.items() if key != "compilation_digest"}
    )
    admissions = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW)
    common = dict(application_ref=application_ref, compilation=compilation,
                  release_plan=plan, package_store=packages)
    admitted = admissions.admit(**common, workspace_ref="workspace:home")
    service = NativeApplicationCBSActivationService(state, workspace, packages, now=lambda: FIXED_NOW)
    address = dict(application_ref=application_ref, project_release_digest=plan.release.release_digest,
                   capability_ref="capability:mail.messages.manage", operation_id="list_messages")
    with pytest.raises(CurrentCBSBindingUnavailable, match="workspace_cbs_not_active"):
        service.observe_current_binding(**address)
    activation = service.activate(admission=admitted, release_plan=plan, application_id=application_id,
        idempotency_key="logical-observation", actor_ref="user:owner")
    assert service.current_status(application_ref=application_ref, project_release_digest=plan.release.release_digest,
                                  admission_digest=admitted["admission_digest"])["current"]
    repeated = service.activate(admission=admitted, release_plan=plan, application_id=application_id,
                                idempotency_key="same-admission", actor_ref="user:owner")
    assert repeated.activation.idempotent_replay
    assert repeated.activation.workspace_lock == activation.activation.workspace_lock
    initial = service.observe_current_binding(**address)
    with monkeypatch.context() as prepared:
        prepared.setattr(NativeApplicationCBSActivationService, "_load_current_members",
                         lambda *_: pytest.fail("bound invocation expanded the full Workspace resolution set"))
        assert service.observe_current_binding(**address) == initial
    with pytest.raises(CurrentCBSBindingUnavailable):
        service.observe_current_binding(**(address | {"application_ref": "application:unrelated"}))
    committed = activation.activation.workspace_lock
    active_slot, = committed.slots
    ambiguous = replace(committed, slots=(active_slot, replace(active_slot, slot_id="other", project_id="other")))
    with pytest.raises(CurrentCBSBindingUnavailable, match="application_slot_changed"):
        service.observe_workspace_admission(admissions, ambiguous, application_ref=application_ref,
                                            project_release_digest=plan.release.release_digest)
    provider = next(item for item in plan.packages if item.kind == "skill")
    assert initial.package == provider
    assert initial.operation_entry_point == "mail_provider.list_messages"
    assert initial.capability.capability_ref == address["capability_ref"]
    assert initial.instance.to_dict()["workspace_ref"] == "workspace:home"
    assert initial.admission_digest == admitted["admission_digest"]
    assert initial.resolution_set_digest == activation.resolution_set_digest
    # A later candidate/admission is not activation, even with the same
    # immutable release and provider package.
    later = admissions.admit(**common, workspace_ref="trial:future")
    assert later["admission_digest"] != admitted["admission_digest"]
    assert admissions.inspect(address["application_ref"]) == later
    monkeypatch.setattr(NativeApplicationCBSAdmissionService, "inspect",
        lambda *_: pytest.fail("current binding consulted latest admission"))
    monkeypatch.setattr(NativeApplicationCBSAdmissionService, "find_by_project_release",
        lambda *_, **__: pytest.fail("current binding scanned admission history"))
    monkeypatch.setattr(PortableContractCatalog, "_read_index",
        lambda *_: pytest.fail("current binding loaded the whole portable inventory"))
    monkeypatch.setattr(LocalIdentityStore, "by_digest",
        lambda *_, **__: pytest.fail("current binding searched identity history"))
    assert service.observe_current_binding(**address) == initial
    cbs = ApplicationCBSService(state)
    cbs.register(compilation)
    selected = {"source": "stable_installation", "release_digest": plan.release.release_digest, "revision": 1}
    with monkeypatch.context() as guard:
        guard.setattr(ApplicationCBSService, "_inspect_requirement_source",
                      lambda *args: pytest.fail("the exact admission already retains verified requirements"))
        lifecycle = cbs.lifecycle_projection(
            address["application_ref"], runtime_selection=selected, workspace_lock=activation.activation.workspace_lock,
        )
    assert lifecycle["requirement"]["count"] == admitted["requirements_total"]
    assert lifecycle["semantic_revision_digest"] == admitted["semantic_revision_digest"]
    assert lifecycle["resolution"]["admission_digest"] == admitted["admission_digest"]
    assert lifecycle["resolution"]["basis"] == "workspace_lock"
    assert lifecycle["lock"]["status"] == "committed"
    assert lifecycle["activation"]["dependency_freshness"] == {"binding_instances": "current", "state_spaces": "not_required"}

    def unavailable_member(*_):
        raise OSError("fixture resolution set unavailable")

    with monkeypatch.context() as guard:
        guard.setattr(NativeApplicationCBSActivationService, "_load_current_members", staticmethod(unavailable_member))
        unavailable = cbs.lifecycle_projection(
            address["application_ref"], runtime_selection=selected, workspace_lock=activation.activation.workspace_lock,
        )
    assert unavailable["resolution"]["status"] == "not_available"
    assert unavailable["resolution"]["reason"] == "workspace_admission_unavailable"
    assert unavailable["admission_digest"] is None
    with pytest.raises(CurrentCBSBindingUnavailable, match="capability_operation_absent"):
        service.observe_current_binding(**(address | {"operation_id": "unknown"}))
    with pytest.raises(CurrentCBSBindingUnavailable, match="logical_binding_absent"):
        service.observe_current_binding(**(address | {"capability_ref": "capability:unrelated"}))
    with pytest.raises(CurrentCBSBindingUnavailable, match="application_slot_changed"):
        service.observe_current_binding(**(address | {"project_release_digest": "sha256:" + "a"*64}))
    assert service.observe_current_binding(**(address | {
        "requirement_ref": "requirement:scenario.mail_client.mail"})).binding_digest == initial.binding_digest
    with pytest.raises(CurrentCBSBindingUnavailable, match="logical_binding_absent"):
        service.observe_current_binding(**(address | {"requirement_ref": "requirement:unrelated"}))

    # A real unrelated owner activation during the read invalidates the
    # observation cut. A new current read retains the same logical binding.
    other = _scenario_named(tmp_path / "separate-logical", "notes")
    packages.put(other.archive_bytes, expected_digest=other.ref.digest)
    notes = build_project_release(project_id="notes", version="1.0.0", source_ref=_source("projects/notes/"),
                                  components=(other.ref,), catalog=PackageCatalog())
    original_load = PortableContractCatalog.load_committed_reference
    changed = False
    def change_workspace(catalog, digest, model):
        nonlocal changed
        result = original_load(catalog, digest, model)
        if not changed:
            changed = True
            service.activation_manager.activate(notes, idempotency_key="unrelated-logical", slot_id="notes",
                permission_decision=True, reload_runtime=lambda _: True, health_check=lambda _: True,
                cbs_lock=activation.activation.workspace_lock.cbs,
                application_resolution_digest=activation.resolution_set_digest,
                resolution_plan_digest=activation.plan_set_digest,
                expected_lock_digest=initial.workspace_lock_digest)
        return result
    with monkeypatch.context() as guard:
        guard.setattr(PortableContractCatalog, "load_committed_reference", change_workspace)
        with pytest.raises(CurrentCBSBindingUnavailable, match="binding_owner_changed_during_observation"):
            service.observe_current_binding(**address)
    observed = service.observe_current_binding(**address)
    assert observed.binding_digest == initial.binding_digest
    assert observed.workspace_lock_digest != initial.workspace_lock_digest

    # A current binding owner revision/authority change cannot be satisfied
    # by still-retained historical content or a matching package digest.
    values = initial.instance.to_dict()
    values.pop("schema")
    values.pop("revision_digest")
    values.update(revision=2, predecessor_digest=initial.instance.digest,
                  authority_epoch=initial.instance.authority_epoch + 1)
    values.setdefault("tenant_ref", None)
    replacement = BindingInstance.create(**values)
    native_latest = LocalIdentityStore.latest
    observed_refs = []

    def replace_during_observation(identity_store, stable_ref, model):
        value = native_latest(identity_store, stable_ref, model)
        observed_refs.append(stable_ref)
        if stable_ref == initial.instance.stable_ref and value == initial.instance:
            identity_store.append(replacement)
        return value

    with monkeypatch.context() as guard:
        guard.setattr(LocalIdentityStore, "latest", replace_during_observation)
        changing = cbs.lifecycle_projection(
            address["application_ref"], runtime_selection=selected, workspace_lock=service.activation_manager.load_lock(),
        )
    assert changing["activation"]["status"] == "not_available"
    assert changing["activation"]["reason"] == "LocalDependencyRevisionUnavailable"
    assert set(observed_refs) == {item["ref"] for resolution in admitted["resolutions"]
                                 for item in resolution["binding_instances"]}
    stale = cbs.lifecycle_projection(
        address["application_ref"], runtime_selection=selected, workspace_lock=service.activation_manager.load_lock(),
    )
    from adaos.services.applications.cbs_browser import browser_cbs_summary

    assert stale["resolution"]["admission_digest"] == admitted["admission_digest"]
    assert stale["lock"]["status"] == "committed"
    assert stale["activation"]["reason"] == "LocalDependencyRevisionChanged"
    assert browser_cbs_summary(stale)["stages"]["activation"] == {"status": "stale"}
    with pytest.raises(CurrentCBSBindingUnavailable, match="binding_instance_changed"):
        service.observe_current_binding(**address)


def test_dependency_observation_uses_the_current_state_space_revision(tmp_path):
    from adaos.domain.capability_binding_state import StateSpace
    from test_capability_binding_state_local import _projection

    _, _, _, source, *_ = _projection(tmp_path)
    state = tmp_path / "state"
    store = LocalIdentityStore(state / "capability-binding-state" / "local")
    space = source.state_space
    store.append(space)
    retained = {"resolutions": [{"binding_instances": [], "state_attachments": [{
        "state_space_ref": space.stable_ref, "revision_digest": space.digest, "authority_epoch": space.authority_epoch,
    }]}]}
    observe = NativeApplicationCBSActivationService.observe_workspace_dependency_revisions
    assert observe(state, retained) == {"binding_instances": "not_required", "state_spaces": "current"}
    next_value = {key: value for key, value in space.to_dict().items() if key not in {"schema", "revision_digest"}}
    next_value.update(revision=space.revision + 1, generation=space.generation + 1, predecessor_digest=space.digest)
    store.append(StateSpace.create(**next_value))
    assert observe(state, retained) == {"binding_instances": "not_required", "state_spaces": "stale"}


def test_lifecycle_distinguishes_unreadable_native_admission_from_unresolved(tmp_path):
    import hashlib

    plan, packages = _release(tmp_path)
    state = tmp_path / "state"
    compilation = _compilation()
    app_ref = compilation["application_ref"]
    cbs = ApplicationCBSService(state)
    cbs.register(compilation)
    selected = {"source": "local_trial", "release_digest": plan.release.release_digest, "revision": 1}
    before = cbs.lifecycle_projection(app_ref, runtime_selection=selected)
    assert before["resolution"]["status"] == "unresolved"
    service = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW)
    native = service.admit(application_ref=app_ref, compilation=compilation, release_plan=plan,
                           package_store=packages, workspace_ref="trial:observed")
    assert cbs.lifecycle_projection(app_ref, runtime_selection=selected)["resolution"]["status"] == "admitted"
    key = hashlib.sha256(app_ref.encode()).hexdigest()
    name = native["admission_digest"].removeprefix("sha256:") + ".json"
    (service.root / key / "records" / name).write_text("{}", encoding="utf-8")

    after = cbs.lifecycle_projection(app_ref, runtime_selection=selected)
    assert after["requirement"]["status"] == "compiled"
    assert after["resolution"]["status"] == "not_available"
    assert after["resolution"]["reason"] == "native_admission_unavailable"
    assert after["resolution"]["admission_digest"] is None


def test_selected_beta_detail_keeps_its_candidate_and_frozen_presentation(tmp_path, monkeypatch):
    from adaos.domain.artifact_release import ProjectCompositionLock, ProjectMemberLock
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.cbs_browser import observe_cbs_browser_requirements
    from test_application_registry_navigation import application, selection

    plan, packages = _release(tmp_path)
    state = tmp_path / "state"
    store = ApplicationStore(state)
    app = store.save_application(application("mail_client", "mail_client"), expected_revision=0)
    composition = ProjectCompositionLock(
        project_definition_digest=canonical_payload_digest(app.to_dict()), profiles=(),
        members=tuple(ProjectMemberLock(ref=package.key, package_digest=package.digest,
                                       role="primary" if package.key == "scenario:mail_client" else "supporting",
                                       exposure="application", lifecycle="bound", relations=("uses",))
                      for package in plan.release.components),
        project_dependencies=(), entrypoints=({"id": "main", "presentation": "scenario:mail_client"},),
        compatibility={}, lifecycle={},
    )
    project = replace(plan.release, composition_lock=composition, release_digest=None).seal()
    plan = replace(plan, release=project)
    frozen = store.put_release(ApplicationRelease(
        application_id=app.application_id, publisher_ref=app.publisher_ref, project_release=project,
        accepted_candidate_id="first-mail", acceptance_evidence=({"status": "passed"},),
        provenance_refs=(project.release_digest,),
    ))
    store.save_runtime_selection(selection(frozen), expected_revision=0)
    ApplicationRegistryProjection(state).navigation.rebuild(store)
    owner = SimpleNamespace(application_registry_profile_required=True,
                            paths=SimpleNamespace(workspace_dir=lambda: tmp_path / "workspace"))
    admission_service = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW)
    compilation = _compilation()
    common = dict(application_ref=compilation["application_ref"], compilation=compilation,
                  release_plan=plan, package_store=packages)
    first = admission_service.admit(**common, workspace_ref="trial:first-mail")
    second = admission_service.admit(**common, workspace_ref="trial:another-mail")
    assert first["admission_digest"] != second["admission_digest"]
    store.save_application(replace(app, revision=app.revision + 1,
                                   entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:next_ui"},)),
                           expected_revision=app.revision)
    store.save_application(application("neighbor"), expected_revision=0)

    def forbid_release_history(*args, **kwargs):
        pytest.fail("selected Beta used unscoped admission history")

    monkeypatch.setattr(NativeApplicationCBSAdmissionService, "find_by_project_release", forbid_release_history)
    cbs = ApplicationCBSService(state)
    selected = selection(frozen).to_dict()
    sources = cbs.observe_lifecycle_sources(f"application:{app.application_id}", runtime_selection=selected,
                                            compatibility_application_ref="scenario:mail_client", release_only=True)
    assert sources.admission["admission_digest"] == first["admission_digest"]

    def detail():
        return observe_cbs_browser_requirements(owner, store, app.application_id,
                                                release_digest=frozen.release_digest, offset=0, limit=20)

    observed = detail()
    assert observed["state"] == "observed"
    assert {row["basis"] for row in observed["requirements"]} == {"release_admission"}
    assert {row["provenance"]["resolution_digest"] for row in observed["requirements"]} == {
        row["resolution_digest"] for row in first["resolutions"]
    }
    admission_service._trial_pointer_path("trial:first-mail").unlink()
    cbs.import_semantic_requirement_set(application_id=app.application_id, semantic_release=
        _imported_requirement_projection("scenario:mail_client", frozen.release_digest))
    available = detail()
    assert available["state"] == "observed"
    assert {row["basis"] for row in available["requirements"]} == {"requirements_only"}


def test_exact_cbs_admission_address_rejects_different_self_verified_record(tmp_path):
    plan, packages = _release(tmp_path)
    service = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    common = dict(application_ref="scenario:mail_client", compilation=_compilation(),
                  release_plan=plan, package_store=packages)
    first = service.admit(**common, workspace_ref="trial:first")
    later = service.admit(**common, workspace_ref="trial:later")
    assert service.get_exact(first["application_ref"], first["admission_digest"]) == first
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionError, _key
    path = service.root / _key(first["application_ref"]) / "records" / (
        first["admission_digest"].removeprefix("sha256:") + ".json")
    path.write_text(json.dumps(later), encoding="utf8")
    with pytest.raises(NativeApplicationCBSAdmissionError, match="address mismatch"):
        service.get_exact(first["application_ref"], first["admission_digest"])


def test_legacy_active_binding_has_no_remote_policy_without_exact_requirement(tmp_path):
    plan, packages = _release(tmp_path)
    state, workspace = tmp_path / "state", tmp_path / "workspace"
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in compilation.items() if key != "compilation_digest"})
    admissions = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW)
    admitted = admissions.admit(application_ref="application:mail_client", compilation=compilation,
        release_plan=plan, package_store=packages, workspace_ref="workspace:home")
    # Actual previously supported immutable admission format, with only
    # the selected requirement/policy digest, not its retained payload.
    legacy = {key: value for key, value in admitted.items() if key not in {
        "requirements", "skill_operation_deliveries", "admission_digest",
    }}
    legacy["admission_digest"] = canonical_payload_digest(legacy)
    admissions._put(legacy)
    owner = NativeApplicationCBSActivationService(state, workspace, packages, now=lambda: FIXED_NOW)
    owner.activate(admission=legacy, release_plan=plan, application_id="mail_client",
        idempotency_key="legacy-binding-policy", actor_ref="user:owner")
    address = dict(application_ref="application:mail_client", project_release_digest=plan.release.release_digest,
        capability_ref="capability:mail.messages.manage", operation_id="list_messages")
    before = owner.observe_current_binding(**address)
    assert before.requirement is None
    assert before.operation_entry_point is None
    # Exact source already belonging to the committed admission, not a
    # new current compilation or an inferred remote locality.
    ApplicationCBSService(state).register(compilation, make_current=False)
    current = owner.observe_current_binding(**address)
    assert current.requirement.to_dict()["policy_constraints"]["locality"] == "remote_allowed"
    assert current.operation_entry_point is None
    assert current.binding_digest == before.binding_digest


def test_admitted_requirement_policy_cannot_change_its_realized_resolution(tmp_path):
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionError

    plan, packages = _release(tmp_path)
    admission = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW).admit(
        application_ref="scenario:mail_client", compilation=_compilation(), release_plan=plan,
        package_store=packages, workspace_ref="workspace:home")
    tampered = copy.deepcopy(admission)
    raw = tampered["requirements"][0]
    values = {key: value for key, value in raw.items() if key not in {"schema", "requirement_digest"}}
    values["policy_constraints"] = {**values["policy_constraints"], "locality": "remote_allowed"}
    tampered["requirements"][0] = ApplicationRequirement.create(**values).to_dict()
    tampered.pop("admission_digest")
    tampered["admission_digest"] = canonical_payload_digest(tampered)
    with pytest.raises(NativeApplicationCBSAdmissionError, match="requirement policy mismatch"):
        NativeApplicationCBSAdmissionService._validate_record(tampered, application_ref="scenario:mail_client")


def test_current_operation_delivery_uses_exact_verified_authored_alias(tmp_path, monkeypatch):
    from collections import Counter
    from adaos.domain.application import ApplicationRelease, ApplicationReleaseExpectation
    from adaos.domain.artifact_release import WorkspaceLock
    from adaos.domain.capability_binding_state import ApplicationResolution
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionError
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from adaos.services.artifact_pipeline.workspace_observation import observe_workspace_lock
    from test_application_registry_navigation import application

    plan, packages = _release(tmp_path, provider_operation_id="messages.list")
    state, workspace = tmp_path / "state", tmp_path / "workspace"
    store = ApplicationStore(state)
    app = store.save_application(application("mail_client", "mail_client"), expected_revision=0)
    release = store.put_release(ApplicationRelease(
        application_id=app.application_id, publisher_ref=app.publisher_ref, project_release=plan.release,
        accepted_candidate_id="mail-client-tool-interface", acceptance_evidence=({"status": "passed"},),
        provenance_refs=(plan.release.release_digest,),
    ))
    ApplicationRegistryProjection(state).navigation.rebuild(store)
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in compilation.items() if key != "compilation_digest"})
    admissions = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW)
    common = dict(application_ref="application:mail_client", compilation=compilation,
        release_plan=plan, package_store=packages, workspace_ref="workspace:home")
    admitted = admissions.admit(**common)
    maps = admitted["skill_operation_deliveries"]
    assert len(maps) == 1
    assert maps[0]["operations"] == [{"operation_id": "messages.list", "tool": "list_messages"}]
    assert maps[0]["component_ref"] == "skill:mail_provider"
    policy_record = maps[0]["policy_contracts"][0]
    assert policy_record["operation_id"] == "messages.list"
    assert policy_record["contract_digest"] == canonical_payload_digest(policy_record["contract"])
    assert policy_record["contract"]["permissions"] == ["providers.google.gmail"]
    assert policy_record["contract"]["side_effects"] == ""
    from adaos.services.applications.cbs_admission import AdmittedSkillOperationDelivery
    older_map = {key: value for key, value in maps[0].items() if key != "policy_contracts"}
    older_delivery = AdmittedSkillOperationDelivery.from_mapping(older_map)
    assert not older_delivery.policy_contracts and older_delivery.to_dict() == older_map
    assert any(
        resolution["resolution_digest"] == maps[0]["resolution_digest"]
        and resolution["delivery"]["delivery_digest"] == maps[0]["delivery_digest"]
        for resolution in admitted["resolutions"]
    )
    # The same immutable admission is idempotent; current observation need
    # not reopen a package archive or recompile its authoring descriptor.
    owner = NativeApplicationCBSActivationService(state, workspace, packages, now=lambda: FIXED_NOW)
    owner.activate(admission=admitted, release_plan=plan, application_id="mail_client",
        idempotency_key="alias-operation-delivery", actor_ref="user:owner")
    monkeypatch.setattr(ContentAddressedPackageStore, "read_verified",
        lambda *_, **__: pytest.fail("prepared operation consulted a package archive"))
    monkeypatch.setattr(ContentAddressedPackageStore, "read",
        lambda *_, **__: pytest.fail("prepared operation read package bytes"))
    assert admissions.admit(**common) == admitted
    address = dict(application_ref="application:mail_client", project_release_digest=plan.release.release_digest,
        capability_ref="capability:mail.messages.manage", operation_id="messages.list")
    parsed_resolutions, parsed_requirements, parsed_deliveries = Counter(), Counter(), Counter()
    parsed_locks = Counter()
    lock_path = owner.activation_manager.lock_path
    lock = observe_workspace_lock(lock_path)

    def observe_decode(model, field, observed_counts):
        decode = model.from_mapping

        def capture(payload):
            observed_counts[payload[field]] += 1
            return decode(payload)

        return staticmethod(capture)

    with monkeypatch.context() as observed_read:
        observed_read.setattr(ApplicationResolution, "from_mapping",
            observe_decode(ApplicationResolution, "resolution_digest", parsed_resolutions))
        observed_read.setattr(ApplicationRequirement, "from_mapping",
            observe_decode(ApplicationRequirement, "requirement_digest", parsed_requirements))
        observed_read.setattr(AdmittedSkillOperationDelivery, "from_mapping",
            observe_decode(AdmittedSkillOperationDelivery, "resolution_digest", parsed_deliveries))
        observed_read.setattr(WorkspaceLock, "from_mapping", observe_decode(WorkspaceLock, "lock_digest", parsed_locks))
        observed_read.setattr(owner.activation_manager, "load_lock",
            lambda: pytest.fail("a current verified lock was reopened as a native model"))
        observed = owner.observe_current_binding(**address)
    assert parsed_resolutions == Counter(row["resolution_digest"] for row in admitted["resolutions"])
    assert parsed_requirements == Counter(row["requirement_digest"] for row in admitted["requirements"])
    assert parsed_deliveries == Counter(row["resolution_digest"] for row in maps)
    assert not parsed_locks
    assert observed.operation_entry_point == "mail_provider.list_messages"
    assert observed.operation_policy.digest == policy_record["contract_digest"]
    assert observed.operation_policy.to_dict() == policy_record["contract"]
    interface = store.get_release_tool_interface(
        ApplicationReleaseExpectation(release.application_id, release.release_digest),
        component_ref="skill:mail_provider", tool_name="list_messages",
    )
    assert interface["package_digest"] == maps[0]["package_digest"]
    assert canonical_payload_digest(interface["policy"]) == observed.operation_policy.digest
    assert interface["output_schema"]["required"] == ["items"]
    stored_lock = json.loads(lock_path.read_bytes())
    for equivalent_digest in (f" {lock.lock_digest.upper()} ", None):
        atomic_write_json(lock_path, stored_lock | {"lock_digest": equivalent_digest})
        assert owner.observe_current_binding(**address) == observed
    duplicate = copy.deepcopy(stored_lock)
    duplicate["cbs"]["binding_instances"] *= 2
    duplicate["lock_digest"] = None
    atomic_write_json(lock_path, WorkspaceLock.from_mapping(duplicate).to_dict())
    with pytest.raises(CurrentCBSBindingUnavailable, match="binding_instance_not_active"):
        owner.observe_current_binding(**address)
    atomic_write_json(lock_path, stored_lock)
    with pytest.raises(CurrentCBSBindingUnavailable, match="capability_operation_absent"):
        owner.observe_current_binding(**(address | {"operation_id": "list_messages"}))

    for change in (
        {"resolution_digest": "sha256:" + "a" * 64},
        {"delivery_digest": "sha256:" + "a" * 64},
        {"component_ref": "skill:another"},
        {"operations": [{"operation_id": "messages.list", "tool": "list_messages"}] * 2},
        {"policy_contracts": [{**policy_record, "contract_digest": "sha256:" + "c" * 64}]},
        {"policy_contracts": [{**policy_record, "operation_id": "another.operation"}]},
        {"policy_contracts": [policy_record, policy_record]},
    ):
        altered = copy.deepcopy(admitted)
        altered["skill_operation_deliveries"][0].update(change)
        altered.pop("admission_digest")
        altered["admission_digest"] = canonical_payload_digest(altered)
        with pytest.raises(NativeApplicationCBSAdmissionError):
            admissions._validate_record(altered, application_ref=common["application_ref"])


def test_auto_reconciliation_restores_an_admitted_missing_provider_from_the_release_transport(tmp_path):
    plan, upstream = _release(tmp_path)
    state = tmp_path / "state"
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation["compilation_digest"] = canonical_payload_digest({k: v for k, v in compilation.items() if k != "compilation_digest"})
    NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW).admit(
        application_ref="application:mail_client", compilation=compilation, release_plan=plan, package_store=upstream,
        workspace_ref="workspace:home", evidence_context={"application_id": "mail_client"})
    missing = next(p for p in plan.packages if p.kind == "skill")
    fetched = []
    def fetch(package):
        fetched.append(package)
        return upstream.read(package.digest)
    provider = SimpleNamespace(get_release=lambda project, digest: plan, fetch_package=fetch)
    executor = ApplicationDeploymentExecutor(runtime=SimpleNamespace(releases=provider), state_dir=state,
                                             workspace_root=tmp_path / "workspace")
    for package in plan.packages:
        if package != missing:
            executor.package_store.put(upstream.read(package.digest), expected_digest=package.digest)
    request = dict(application_id="mail_client", project_id="mail_client", release_digest=plan.release.release_digest,
                   subnet_ref="subnet:publisher", actor_ref="system:applications",
                   idempotency_key="test-admitted-release")
    assert executor.reconcile_native_cbs_workspace(**request)["status"] == "reconciled"
    assert executor.reconcile_native_cbs_workspace(**request)["status"] == "current"
    assert fetched == [missing]
    assert executor.package_store.verify(missing.digest).ref == missing


@pytest.mark.parametrize("managed_workspace", [False, True])
def test_auto_reconciliation_after_prewrite_failure_preserves_a_later_workspace(tmp_path, managed_workspace):
    from adaos.services.artifact_pipeline.activation import ActivationError, WorkspaceActivationManager

    plan, store = _release(tmp_path)
    state, workspace = tmp_path / "state", tmp_path / "workspace"
    comp = _compilation()
    comp["application_ref"] = "application:mail_client"
    comp["compilation_digest"] = canonical_payload_digest({k:v for k,v in comp.items() if k != "compilation_digest"})
    admitted = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW).admit(
        application_ref="application:mail_client", compilation=comp, release_plan=plan, package_store=store,
        workspace_ref="workspace:home", evidence_context={"application_id":"mail_client"})
    manager = WorkspaceActivationManager(workspace_root=workspace, state_root=state, package_store=store)
    key = "test-workspace-reconcile"
    def interrupt(phase):
        if phase == "verify":
            raise ActivationError("provider temporarily missing")
    with pytest.raises(ActivationError, match="provider temporarily missing"):
        manager.activate(plan, idempotency_key="native-cbs:"+key, slot_id="mail_client", phase_hook=interrupt)
    failed_id = manager.operation_id("native-cbs:"+key)
    assert manager.failed_before_proposed_lock(manager._read_operation(failed_id))
    other = _scenario_named(tmp_path / "separate", "notes")
    store.put(other.archive_bytes, expected_digest=other.ref.digest)
    notes = build_project_release(project_id="notes",version="1.0.0",source_ref=_source("projects/notes/"),
                                  components=(other.ref,),catalog=PackageCatalog())
    service = NativeApplicationCBSActivationService(state, workspace, store, activation_manager=manager)
    authority = {}
    if managed_workspace:
        initial = service.activate(
            admission=admitted, release_plan=plan, application_id="mail_client",
            idempotency_key="working-mail", actor_ref="system:applications",
        )
        authority = dict(cbs_lock=initial.activation.workspace_lock.cbs,
                         application_resolution_digest=initial.resolution_set_digest,
                         resolution_plan_digest=initial.plan_set_digest)
    later = manager.activate(notes, idempotency_key="independent", slot_id="notes", permission_decision=True,
                             reload_runtime=lambda _lock: True, health_check=lambda _lock: True, **authority).workspace_lock
    if managed_workspace:
        with pytest.raises(ActivationError, match="cannot be downgraded"):
            manager.admit_release_candidate(plan, slot_id="mail_client")
        assert manager.load_lock().to_dict() == later.to_dict()
    result = service.reconcile(
        admission=admitted,release_plan=plan,application_id="mail_client",idempotency_key=key,actor_ref="system:applications")
    receipt = manager._read_operation(failed_id)["recovery_receipt"]
    assert receipt["status"] == "verified_no_workspace_mutation"
    assert receipt["observed_lock_digest"] == later.to_dict()["lock_digest"]
    assert {s.project_id for s in result.activation.workspace_lock.slots} == {"mail_client", "notes"}


def test_auto_reconciliation_survives_another_workspace_generation_and_retains_unknown_work(tmp_path):
    from adaos.services.artifact_pipeline.activation import ActivationReplayBlocked

    plan, store = _release(tmp_path)
    state = tmp_path / "state"
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation["compilation_digest"] = canonical_payload_digest({k: v for k, v in compilation.items() if k != "compilation_digest"})
    admitted = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW).admit(
        application_ref="application:mail_client", compilation=compilation, release_plan=plan, package_store=store,
        workspace_ref="workspace:home", evidence_context={"application_id": "mail_client"})
    service = NativeApplicationCBSActivationService(state_dir=state, workspace_root=tmp_path / "workspace",
                                                   package_store=store, now=lambda: FIXED_NOW)
    request = dict(admission=admitted, release_plan=plan, application_id="mail_client",
                   idempotency_key="application-auto-update:workspace-reconcile:mail_client:" + plan.release.release_digest,
                   actor_ref="system:applications")
    legacy = service.activate(**request)
    other = _scenario_named(tmp_path / "second", "notes")
    store.put(other.archive_bytes, expected_digest=other.ref.digest)
    notes = build_project_release(project_id="notes", version="1.0.0", source_ref=_source("projects/notes/"),
                                  components=(other.ref,), catalog=PackageCatalog(), validation_evidence=({"status": "passed"},))
    policy = {"mode": "skip", "approved_by": "system:applications", "reason": "already healthy deployment"}
    manager = service.activation_manager
    manager.activate(notes, idempotency_key="install-notes", slot_id="notes", permission_decision=True,
                     cbs_lock=legacy.activation.workspace_lock.cbs, application_resolution_digest=legacy.resolution_set_digest,
                     resolution_plan_digest=legacy.plan_set_digest, reload_policy=policy, health_policy=policy)
    assert service.reconcile(**request).activation.idempotent_replay
    # The same release now has a refreshed admission on the advanced shared workspace.
    compilation["source_acceptance_digest"] = canonical_payload_digest({"acceptance": "mail-client-requalified"})
    compilation["compilation_digest"] = canonical_payload_digest({k: v for k, v in compilation.items() if k != "compilation_digest"})
    request["admission"] = NativeApplicationCBSAdmissionService(state, now=lambda: FIXED_NOW + timedelta(minutes=5)).admit(
        application_ref="application:mail_client", compilation=compilation, release_plan=plan, package_store=store,
        workspace_ref="workspace:home", evidence_context={"application_id": "mail_client", "operation": "workspace_reconcile"})
    assert request["admission"]["admission_digest"] != admitted["admission_digest"]
    with pytest.raises(ActivationReplayBlocked):
        service.activate(**request)
    fixed = service.reconcile(**request)
    assert fixed.activation.operation_id != legacy.activation.operation_id
    assert {s.project_id for s in fixed.activation.workspace_lock.slots} == {"notes", "mail_client"}
    again = service.reconcile(**request)
    assert again.activation.idempotent_replay and again.activation.workspace_lock == fixed.activation.workspace_lock
    pending = manager._read_operation(fixed.activation.operation_id)
    pending["status"] = "running"
    manager._write_operation(pending)
    with pytest.raises(ActivationReplayBlocked, match=fixed.activation.operation_id):
        service.reconcile(**request)
    assert manager.load_lock() == fixed.activation.workspace_lock


def test_ui_admission_proves_logical_presentation_from_exact_skill_package(
    tmp_path: Path,
) -> None:
    package = _provider(tmp_path / "source", presentation_ref="notebook_skill_app")
    store = ContentAddressedPackageStore(tmp_path / "packages")
    store.put(package.archive_bytes, expected_digest=package.ref.digest)
    plan = build_project_release(
        project_id="notebook",
        version="1.0.0",
        source_ref=_source("projects/notebook/"),
        components=(package.ref,),
        catalog=PackageCatalog(),
        permissions=("providers.google.gmail",),
        validation_evidence=({"validator": "pytest", "status": "passed"},),
    )
    target = {
        "profile_ref": "profile:local/default",
        "allowed_modes": ["production"],
    }
    requirement = ApplicationRequirement.create(
        requirement_ref="requirement:application.notebook.ui",
        capability_ref="capability:application.ui.render",
        contract_range="^1.0.0",
        environment_target=target,
        policy_constraints={
            "locality": "local",
            "privacy": "application-declared",
            "required_authorities": [],
        },
        evidence_threshold={
            "required_claim_kinds": ["capability_conformance"],
            "allow_stale": False,
        },
    ).to_dict()
    compilation = {
        "schema": "adaos.builder.cbs_compilation.v1",
        "compiler_version": "1.3.0",
        "application_ref": "application:notebook",
        "presentation_ref": "notebook_skill_app",
        "source_acceptance_digest": canonical_payload_digest({"project": "notebook"}),
        "semantic_revision_digest": canonical_payload_digest(requirement),
        "environment_target": target,
        "requirements": [requirement],
        "simulation_attachments": [],
        "automation_obligations": [],
        "authoring_telemetry": {
            "human_authored_requirements": 0,
            "builder_inferred_requirements": 0,
            "compiler_generated_requirements": 1,
        },
        "viability": {
            "semantic": "compiled",
            "simulation": "pending",
            "production": "unresolved",
            "unresolved_requirement_refs": [requirement["requirement_ref"]],
        },
    }
    compilation["compilation_digest"] = canonical_payload_digest(compilation)

    admitted = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    ).admit(
        application_ref="application:notebook",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-notebook",
    )

    assert admitted["status"] == "admitted"
    assert admitted["requirements_total"] == admitted["requirements_resolved"] == 1
    assert admitted["resolutions"][0]["package_closure"][0]["kind"] == "skill"


def test_exact_application_release_admits_every_requirement_and_plan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    plan, store = _release(tmp_path)
    compilation = _compilation()
    service = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    )
    ApplicationCBSService(tmp_path / "state").register(compilation)

    admitted = service.admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"candidate_id": "candidate-mail"},
    )

    assert admitted["status"] == "admitted"
    assert admitted["requirements_total"] == admitted["requirements_resolved"] == 2
    assert {item["requirement_ref"] for item in admitted["resolutions"]} == {
        "requirement:scenario.mail_client.ui",
        "requirement:scenario.mail_client.mail",
    }
    assert len(admitted["plans"]) == 2
    assert all(item["base_lock"] == {"revision": 0} for item in admitted["plans"])
    assert service.inspect("scenario:mail_client") == admitted

    catalog = json.loads(
        (
            tmp_path / "state" / "capability-binding-state" / "portable" / "index.json"
        ).read_text(encoding="utf-8")
    )
    assert "capability:mail.messages.manage@1.0.0" in catalog["identities"]
    assert (
        "binding-definition:mail.messages.google-gmail@1.0.0" in catalog["identities"]
    )
    assert all(
        item["schema"] != "adaos.environment.profile.v1"
        for item in catalog["records"].values()
    )

    exact_reads = []
    native_read = NativeApplicationCBSAdmissionService.find_by_project_release

    def observe_admission(owner, release_digest, *, application_ref=None):
        exact_reads.append((application_ref, release_digest))
        return native_read(owner, release_digest, application_ref=application_ref)

    monkeypatch.setattr(NativeApplicationCBSAdmissionService, "find_by_project_release", observe_admission)
    cbs = ApplicationCBSService(tmp_path / "state")
    selection = {"source": "local_trial", "release_digest": plan.release.release_digest, "revision": 1}
    deadline = FIXED_NOW + timedelta(days=30)
    expiries = []
    projection = cbs.lifecycle_projection("scenario:mail_client", runtime_selection=selection, observed_at=deadline,
                                          on_next_evidence_expiry=expiries.append)
    assert projection["resolution"]["status"] == "admitted"
    assert projection["resolution"]["requirements_resolved"] == 2
    assert projection["resolution"]["evidence"] == {
        "status": "assessed", "count": 2, "stale_count": 0, "declared_valid_until": deadline.isoformat(),
    }
    assert expiries == [deadline + timedelta(microseconds=1)]
    assert projection["plan"]["status"] == "ready"
    assert exact_reads == [("scenario:mail_client", plan.release.release_digest)]

    exact_reads.clear()
    assert cbs.lifecycle_projection(
        "application:mail_client", compatibility_application_ref="scenario:mail_client",
        runtime_selection=selection, observed_at=deadline,
    ) == projection
    assert exact_reads == [
        ("application:mail_client", plan.release.release_digest), ("scenario:mail_client", plan.release.release_digest),
    ]

    exact_reads.clear()
    expiries.clear()
    expired = cbs.lifecycle_projection(
        "scenario:mail_client", runtime_selection=selection, observed_at=deadline + timedelta(seconds=1),
        on_next_evidence_expiry=expiries.append,
    )
    assert expired["resolution"]["status"] == "admitted"
    assert expired["resolution"]["evidence"] == {
        "status": "stale", "count": 2, "stale_count": 2, "declared_valid_until": deadline.isoformat(),
    }
    assert "evidence needs revalidation" in expired["resolution"]["summary"]
    assert expired["stages"][1]["evidence"] == expired["resolution"]["evidence"]
    assert expiries == []
    assert exact_reads == [("scenario:mail_client", plan.release.release_digest)]

    # Older retained admissions may lack one of the pinned assessment records.
    incomplete = {key: value for key, value in admitted.items() if key != "admission_digest"}
    incomplete["evidence_assessments"] = []
    incomplete["admission_digest"] = canonical_payload_digest(incomplete)
    service._put(incomplete)
    unavailable = cbs.lifecycle_projection("scenario:mail_client", runtime_selection=selection, observed_at=deadline)
    assert unavailable["resolution"]["status"] == "admitted"
    assert unavailable["resolution"]["evidence"] == {"status": "not_available"}


def test_observed_cbs_expiry_wakes_only_its_application(tmp_path, monkeypatch):
    import asyncio
    from contextlib import suppress

    from adaos.services import application_launcher_events, runtime_identity
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    async def verify():
        received = []
        notified = asyncio.Event()
        owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
        monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
        monkeypatch.setattr(ApplicationNavigationProjection, "catalog_wake_checkpoint", lambda *_: None)

        def publish(state, application_id):
            assert state == tmp_path
            received.append(application_id)
            notified.set()

        monkeypatch.setattr(application_launcher_events, "publish_application_dashboard_changed", publish)
        observer = asyncio.create_task(application_launcher_events.observe_application_catalog_events(owner))
        try:
            await asyncio.sleep(0)
            deadline = datetime.now(UTC) + timedelta(milliseconds=50)
            schedule = application_launcher_events.schedule_application_dashboard_refresh
            schedule(tmp_path, "mail_client", deadline)
            schedule(tmp_path, "settings", deadline + timedelta(minutes=5))
            schedule(tmp_path, "mail_client", deadline + timedelta(minutes=1))
            await asyncio.wait_for(notified.wait(), timeout=3.0)
            assert received == ["mail_client"]
        finally:
            observer.cancel()
            with suppress(asyncio.CancelledError):
                await observer
        assert tmp_path not in application_launcher_events._catalog_wakes

    asyncio.run(verify())


@pytest.mark.parametrize("stateful_provider", [False, True])
def test_exact_release_publishes_and_imports_shared_semantic_registry(tmp_path: Path, monkeypatch, stateful_provider: bool) -> None:
    from adaos.domain.capability_binding_state import StateContract
    from test_capability_binding_state_contracts import _state_contract

    plan, store = _release(tmp_path, stateful_provider=stateful_provider)
    compilation = _compilation()
    if stateful_provider:
        # Release the UI with a portable provider package. No local StateSpace
        # is required by the selected UI requirement or exported with it.
        requirements = compilation["requirements"][:1]
        compilation.update(requirements=requirements, semantic_revision_digest=canonical_payload_digest(requirements))
        compilation["viability"]["unresolved_requirement_refs"] = [requirements[0]["requirement_ref"]]
        compilation.pop("compilation_digest")
        compilation["compilation_digest"] = canonical_payload_digest(compilation)
    state_dir = tmp_path / "publisher-state"
    ApplicationCBSService(state_dir).register(compilation)
    admission_service = NativeApplicationCBSAdmissionService(
        state_dir, now=lambda: FIXED_NOW
    )
    admitted = admission_service.admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"candidate_id": "candidate-mail"},
    )

    registry = tmp_path / "registry"
    projection = SemanticRegistryProjection(registry, state_dir)
    published = projection.prepare_release(plan, package_store=store)

    assert published["status"] == "prepared"
    assert published["record_count"] == (9 if stateful_provider else 8)
    assert published["portable_evidence_count"] == 2
    assert published["omitted_local_evidence_count"] == 0
    assert published == projection.prepare_release(plan, package_store=store)
    assert (
        admission_service.find_by_project_release(plan.release.release_digest)
        == admitted
    )
    assert (
        ApplicationCBSService(state_dir).inspect_digest(
            "scenario:mail_client", compilation["compilation_digest"]
        )
        == compilation
    )

    consumer_state = tmp_path / "consumer-state"
    imported = SemanticRegistryProjection(
        registry, consumer_state
    ).import_to_local_catalog()
    assert imported["record_count"] == published["record_count"]
    catalog = PortableContractCatalog(
        consumer_state / "capability-binding-state" / "portable"
    )
    contracts = catalog.matching_capabilities(
        "capability:mail.messages.manage", "^1.0.0"
    )
    assert len(contracts) == 1
    bindings = catalog.matching_bindings(
        contracts[0].capability_ref, contracts[0].version
    )
    assert len(bindings) == 1
    deliveries = catalog.deliveries_for_binding(bindings[0].digest)
    assert len(deliveries) == 1
    assert deliveries[0].to_dict()["package"]["id"] == "mail_provider"
    assert sum(
        catalog.load_mapping(digest)["schema"] == "adaos.evidence.claim.v1"
        for digest in imported["record_digests"]
    ) == 2
    if stateful_provider:
        state_contract = _state_contract()
        observed = projection.read_application_release(plan.release.project_id, plan.release.release_digest)
        assert observed["portable_artifacts"][state_contract.SCHEMA] == [state_contract.digest]
        assert state_contract.digest in observed["distribution"]["resolved"]["portable_artifact_digests"]
        assert state_contract.digest in imported["record_digests"]
        assert catalog.load(state_contract.digest, StateContract) == state_contract

        legacy = SemanticRegistryProjection(tmp_path / "legacy-registry", state_dir)
        read_verified = store.read_verified

        def verify_legacy_package(digest):
            data, verified = read_verified(digest)
            return data, replace(verified, cbs_state_contracts=())

        with monkeypatch.context() as previous:
            previous.setattr(store, "read_verified", verify_legacy_package)
            legacy_publication = legacy.prepare_release(plan, package_store=store)
        assert legacy_publication["record_count"] == 8
        assert legacy.prepare_release(plan, package_store=store) == legacy_publication
        assert state_contract.SCHEMA not in legacy.read_application_release(
            plan.release.project_id, plan.release.release_digest,
        )["portable_artifacts"]


def test_registry_import_retains_local_identity_conflict_and_imports_rest(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path)
    compilation = _compilation()
    publisher_state = tmp_path / "publisher-state"
    ApplicationCBSService(publisher_state).register(compilation)
    NativeApplicationCBSAdmissionService(
        publisher_state, now=lambda: FIXED_NOW
    ).admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"candidate_id": "candidate-mail"},
    )
    registry = tmp_path / "registry"
    publisher = SemanticRegistryProjection(registry, publisher_state)
    publisher.prepare_release(plan, package_store=store)
    index = publisher.read_index()
    incoming_digest, entry = next(
        (digest, value)
        for digest, value in index["records"].items()
        if value["schema"] == "adaos.capability.contract.v1"
    )
    incoming = json.loads((registry / entry["path"]).read_text(encoding="utf-8"))
    changed = dict(incoming)
    changed["title"] = "Existing node-local meaning"
    changed["contract_digest"] = canonical_payload_digest(
        {key: value for key, value in changed.items() if key != "contract_digest"}
    )

    consumer_state = tmp_path / "consumer-state"
    catalog = PortableContractCatalog(
        consumer_state / "capability-binding-state" / "portable"
    )
    local_contract = CapabilityContract.from_mapping(changed)
    catalog.put(local_contract)

    imported = SemanticRegistryProjection(
        registry, consumer_state
    ).import_to_local_catalog(conflict_policy="retain_local")

    assert imported["status"] == "imported_with_conflicts"
    assert imported["record_count"] == 7
    assert imported["portable_conflict_count"] == 1
    identity = entry["identity"]
    revision = entry["revision"]
    identity_key = f"{identity}@{revision}"
    assert imported["portable_conflicts"] == [
        {
            "identity": identity,
            "revision": revision,
            "incoming_digest": incoming_digest,
            "error": (
                "portable identity already has different content: "
                f"{identity_key}"
            ),
        }
    ]
    assert catalog.load(local_contract.digest, CapabilityContract) == local_contract
    assert incoming_digest not in imported["record_digests"]


def test_exact_release_admissions_are_selected_by_application_identity(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path)
    scenario_compilation = _compilation()
    project_compilation = copy.deepcopy(scenario_compilation)
    project_compilation["application_ref"] = "application:mail_client"
    project_compilation.pop("compilation_digest")
    project_compilation["compilation_digest"] = canonical_payload_digest(
        project_compilation
    )
    service = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    )
    scenario_admission = service.admit(
        application_ref="scenario:mail_client",
        compilation=scenario_compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:scenario-mail",
    )
    project_admission = service.admit(
        application_ref="application:mail_client",
        compilation=project_compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:project-mail",
    )

    assert (
        service.find_by_project_release(
            plan.release.release_digest,
            application_ref="scenario:mail_client",
        )
        == scenario_admission
    )
    assert (
        service.find_by_project_release(
            plan.release.release_digest,
            application_ref="application:mail_client",
        )
        == project_admission
    )
    with pytest.raises(
        ValueError,
        match="more than one CBS admission identity",
    ):
        service.find_by_project_release(plan.release.release_digest)


def test_exact_release_selects_latest_admission_revision_for_one_identity(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path)
    compilation = _compilation()
    service = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    )
    first = service.admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:first",
    )
    latest = service.admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="workspace:current",
    )

    assert first["admission_digest"] != latest["admission_digest"]
    assert (
        service.find_by_project_release(
            plan.release.release_digest,
            application_ref="scenario:mail_client",
        )
        == latest
    )
    assert service.find_by_project_release(plan.release.release_digest) == latest


def test_scoped_historical_admission_survives_an_unrelated_damaged_record(tmp_path: Path) -> None:
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionError, _key

    plan, store = _release(tmp_path)
    application_ref = "scenario:mail_client"
    service = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    admission = service.admit(
        application_ref=application_ref,
        compilation=_compilation(),
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:mail-client",
    )
    (service.root / _key(application_ref) / "latest.json").unlink()
    unrelated = service.root / _key("application:unrelated") / "records" / "damaged.json"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("{", encoding="utf-8")

    assert service.find_by_project_release(
        plan.release.release_digest, application_ref=application_ref,
    ) == admission
    assert service.find_by_project_release(
        plan.release.release_digest, application_ref="application:missing",
    ) is None
    with pytest.raises(NativeApplicationCBSAdmissionError, match="cannot read CBS admission record"):
        service.find_by_project_release(plan.release.release_digest)


def test_scoped_historical_admission_reads_only_its_committed_release_address(tmp_path: Path, monkeypatch) -> None:
    plan, store = _release(tmp_path)
    successor = replace(plan, release=replace(plan.release, version="1.0.1", release_digest=None).seal())
    owner = "scenario:mail_client"
    service = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    first = service.admit(application_ref=owner, compilation=_compilation(), release_plan=plan,
                          package_store=store, workspace_ref="trial:previous")
    service.admit(application_ref=owner, compilation=_compilation(), release_plan=successor,
                  package_store=store, workspace_ref="trial:current")
    read_text = Path.read_text
    reads = []

    def track(path, *args, **kwargs):
        if path.parent.name == "records" and path.is_relative_to(service.root):
            reads.append(path.stem)
        return read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", track)
    assert service.find_by_project_release(plan.release.release_digest, application_ref=owner) == first
    assert reads == [first["admission_digest"].removeprefix("sha256:")]


def test_scoped_historical_admission_awaits_the_owner_pointer_after_an_interrupted_append(tmp_path: Path, monkeypatch) -> None:
    from adaos.services.applications import cbs_admission

    plan, store = _release(tmp_path)
    successor = replace(plan, release=replace(plan.release, version="1.0.1", release_digest=None).seal())
    owner = "scenario:mail_client"
    service = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    first = service.admit(application_ref=owner, compilation=_compilation(), release_plan=plan,
                          package_store=store, workspace_ref="trial:previous")
    write = cbs_admission.atomic_write_json

    def hold_pointer(path, value):
        if path.name == "latest.json":
            raise OSError("fixture interrupted admission publication")
        write(path, value)

    with monkeypatch.context() as interrupted:
        interrupted.setattr(cbs_admission, "atomic_write_json", hold_pointer)
        with pytest.raises(OSError, match="interrupted admission publication"):
            service.admit(application_ref=owner, compilation=_compilation(), release_plan=successor,
                          package_store=store, workspace_ref="trial:current")
    assert service.find_by_project_release(plan.release.release_digest, application_ref=owner) == first
    assert service.find_by_project_release(successor.release.release_digest, application_ref=owner) is None
    current = service.admit(application_ref=owner, compilation=_compilation(), release_plan=successor,
                            package_store=store, workspace_ref="trial:current")
    assert service.find_by_project_release(current["project_release_digest"], application_ref=owner) == current


def test_scoped_historical_admission_keeps_ambiguity_after_the_current_release_moves(tmp_path: Path) -> None:
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionError

    plan, store = _release(tmp_path)
    successor = replace(plan, release=replace(plan.release, version="1.0.1", release_digest=None).seal())
    owner = "scenario:mail_client"
    service = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    for room in ("trial:first", "trial:reassessed"):
        service.admit(application_ref=owner, compilation=_compilation(), release_plan=plan,
                      package_store=store, workspace_ref=room)
    service.admit(application_ref=owner, compilation=_compilation(), release_plan=successor,
                  package_store=store, workspace_ref="trial:current")
    with pytest.raises(NativeApplicationCBSAdmissionError, match="more than one CBS admission revision"):
        service.find_by_project_release(plan.release.release_digest, application_ref=owner)


def test_native_republication_prepares_and_repairs_legacy_release_addresses(tmp_path: Path) -> None:
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionError, _key

    plan, store = _release(tmp_path)
    successor = replace(plan, release=replace(plan.release, version="1.0.1", release_digest=None).seal())
    owner = "scenario:mail_client"
    service = NativeApplicationCBSAdmissionService(tmp_path / "state", now=lambda: FIXED_NOW)
    first = service.admit(application_ref=owner, compilation=_compilation(), release_plan=plan,
                          package_store=store, workspace_ref="trial:previous")
    current = service.admit(application_ref=owner, compilation=_compilation(), release_plan=successor,
                            package_store=store, workspace_ref="trial:current")
    pointer = service.root / _key(owner) / "latest.json"
    legacy = json.loads(pointer.read_text(encoding="utf-8"))
    legacy.pop("release_addresses")
    legacy.pop("release_addresses_digest")
    pointer.write_text(json.dumps(legacy), encoding="utf-8")
    assert service.find_by_project_release(plan.release.release_digest, application_ref=owner) == first

    service._put(current)
    prepared = json.loads(pointer.read_text(encoding="utf-8"))
    assert prepared["release_addresses"][plan.release.release_digest] == first["admission_digest"]
    prepared["release_addresses"][plan.release.release_digest] = "sha256:" + "0" * 64
    pointer.write_text(json.dumps(prepared), encoding="utf-8")
    with pytest.raises(NativeApplicationCBSAdmissionError, match="release address index is invalid"):
        service.find_by_project_release(plan.release.release_digest, application_ref=owner)
    service._put(current)
    assert service.find_by_project_release(plan.release.release_digest, application_ref=owner) == first


def _imported_requirement_projection(application_ref: str, release_digest: str) -> dict:
    compilation = _compilation()
    projection = {
        "schema": "adaos.semantic_registry.application_release.v1",
        "application_ref": application_ref,
        "project_id": "mail_client",
        "project_release_digest": release_digest,
        "compilation_digest": compilation["compilation_digest"],
        "semantic_revision_digest": canonical_payload_digest({"application_ref": application_ref}),
        "requirements": compilation["requirements"],
    }
    return {**projection, "projection_digest": canonical_payload_digest(projection)}


def test_imported_requirement_source_stays_with_its_release_after_the_alias_moves(tmp_path: Path) -> None:
    service = ApplicationCBSService(tmp_path)
    first_release = "sha256:" + "a" * 64
    next_release = "sha256:" + "b" * 64
    first = service.import_semantic_requirement_set(
        application_id="mail_client", semantic_release=_imported_requirement_projection("scenario:mail_client", first_release),
    )
    other_owner = service.import_semantic_requirement_set(
        application_id="different_app", semantic_release=_imported_requirement_projection("scenario:mail_client", first_release),
    )
    latest = service.import_semantic_requirement_set(
        application_id="mail_client", semantic_release=_imported_requirement_projection("application:mail_client", next_release),
    )
    (service.semantic_sources_root / "records" / "unrelated.json").write_text("{", encoding="utf-8")

    assert service.inspect_requirement_source("application:mail_client") == latest
    assert service.inspect_requirement_source("application:mail_client", project_release_digest=first_release) == first
    assert service.inspect_requirement_source("application:different_app", project_release_digest=first_release) == other_owner
    assert service.resolve_release_application_ref("mail_client", project_release_digest=first_release) == "scenario:mail_client"
    view = service.lifecycle_projection("application:mail_client", runtime_selection={"release_digest": first_release})
    assert view["semantic_revision_digest"] == first["semantic_revision_digest"]
    assert view["requirement"]["status"] == "compiled"
    assert view["resolution"]["status"] == "unresolved"


def test_imported_release_requirement_pointer_is_verified_before_using_its_record(tmp_path: Path) -> None:
    service = ApplicationCBSService(tmp_path)
    release = "sha256:" + "a" * 64
    semantic = _imported_requirement_projection("scenario:mail_client", release)
    service.import_semantic_requirement_set(application_id="mail_client", semantic_release=semantic)
    service.import_semantic_requirement_set(application_id="other", semantic_release=semantic)
    service.import_semantic_requirement_set(
        application_id="mail_client",
        semantic_release=_imported_requirement_projection("application:mail_client", "sha256:" + "b" * 64),
    )
    path = service._imported_release_pointer_path("application:mail_client", release)
    other_path = service._imported_release_pointer_path("application:other", release)
    path.write_bytes(other_path.read_bytes())

    with pytest.raises(ValueError, match="pointer does not match the addressed release"):
        service.inspect_requirement_source("application:mail_client", project_release_digest=release)

    path.write_text("{", encoding="utf-8")
    repaired = service.import_semantic_requirement_set(application_id="mail_client", semantic_release=semantic)
    assert service.inspect_requirement_source("application:mail_client", project_release_digest=release) == repaired


def test_previously_imported_requirement_set_can_still_be_read_without_release_pointer(tmp_path: Path) -> None:
    service = ApplicationCBSService(tmp_path)
    release = "sha256:" + "a" * 64
    first = service.import_semantic_requirement_set(
        application_id="mail_client", semantic_release=_imported_requirement_projection("scenario:mail_client", release),
    )
    service.import_semantic_requirement_set(
        application_id="sibling", semantic_release=_imported_requirement_projection("scenario:mail_client", release),
    )
    service._imported_release_pointer_path("application:mail_client", release).unlink()
    service.import_semantic_requirement_set(
        application_id="mail_client",
        semantic_release=_imported_requirement_projection("application:mail_client", "sha256:" + "b" * 64),
    )

    assert service.inspect_requirement_source("application:mail_client", project_release_digest=release) == first
    assert service.lifecycle_projection("application:mail_client", runtime_selection={"release_digest": release},
        release_only=True)["semantic_revision_digest"] == first["semantic_revision_digest"]
    assert service.lifecycle_projection("application:another", runtime_selection={"release_digest": release},
        compatibility_application_ref="scenario:mail_client", release_only=True)["requirement"]["status"] == "not_compiled"
    service.import_semantic_requirement_set(
        application_id="sibling",
        semantic_release=_imported_requirement_projection("application:another", release),
    )
    assert service.inspect_requirement_source("application:another", project_release_digest=release) is None


def test_current_imported_requirement_alias_must_match_the_local_application(tmp_path: Path) -> None:
    from adaos.services.applications.cbs import ApplicationCBSConflict, _key

    service = ApplicationCBSService(tmp_path)
    release = "sha256:" + "a" * 64
    semantic = _imported_requirement_projection("scenario:mail_client", release)
    service.import_semantic_requirement_set(application_id="mail_client", semantic_release=semantic)
    service.import_semantic_requirement_set(application_id="sibling", semantic_release=semantic)
    aliases = service.semantic_sources_root / "aliases"
    selected = aliases / f"{_key('application:mail_client')}.json"
    sibling = aliases / f"{_key('application:sibling')}.json"
    selected.write_bytes(sibling.read_bytes())
    with pytest.raises(ApplicationCBSConflict, match="alias identity mismatch"):
        service.inspect_requirement_source("application:mail_client", project_release_digest=release)
    repaired = service.import_semantic_requirement_set(application_id="mail_client", semantic_release=semantic)
    assert service.inspect_requirement_source("application:mail_client", project_release_digest=release) == repaired


def test_public_application_catalog_imports_installable_aggregate_without_installing(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path)
    compilation = _compilation()
    publisher_state = tmp_path / "publisher-state"
    ApplicationCBSService(publisher_state).register(compilation)
    NativeApplicationCBSAdmissionService(publisher_state, now=lambda: FIXED_NOW).admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"candidate_id": "candidate-mail"},
    )
    registry = tmp_path / "registry"
    projection = SemanticRegistryProjection(registry, publisher_state)
    semantic = projection.prepare_release(plan, package_store=store)
    application = Application(
        application_id="mail_client",
        legacy_project_id="mail_client",
        publisher_ref="subnet:publisher",
        slug="mail-client",
        display={"title": "Mail Client", "summary": "Portable mail client"},
        visibility="public",
        entrypoints=(
            {
                "entrypoint_id": "main",
                "presentation_ref": "scenario:mail_client",
            },
        ),
        publisher={
            "publisher_ref": "subnet:publisher",
            "display_name": "Publisher",
            "subnet_short_ref": "publisher",
            "release_key_ref": "key:publisher/releases",
            "release_key_fingerprint": "sha256:" + "1" * 64,
            "home_zone": "global",
            "trust_relation": "trusted",
        },
        revision=2,
        created_at=FIXED_NOW.isoformat(),
        updated_at=FIXED_NOW.isoformat(),
    )
    release = ApplicationRelease(
        application_id="mail_client",
        publisher_ref="subnet:publisher",
        project_release=plan.release,
        accepted_candidate_id="candidate-mail",
        acceptance_evidence=({"status": "passed", "validator": "test"},),
        provenance_refs=(str(plan.release.release_digest),),
        lifecycle="stable",
        published_at=FIXED_NOW.isoformat(),
    )
    published = projection.prepare_public_application(application, release)

    assert published["status"] == "prepared"
    assert published["release_digest"] == plan.release.release_digest
    assert semantic["application_projection_digest"]

    consumer_state = tmp_path / "consumer-state"
    imported = SemanticRegistryProjection(
        registry, consumer_state
    ).import_to_local_catalog(local_publisher_ref="subnet:consumer")
    catalog_import = imported["application_catalog"]
    assert catalog_import["application_count"] == 1
    consumer_store = ApplicationStore(consumer_state)
    assert consumer_store.get_application("mail_client") == application
    assert consumer_store.get_release("mail_client", release.release_digest) == release
    assert consumer_store.get_channels("mail_client")["channels"] == {
        "stable": release.release_digest
    }
    assert consumer_store.list_installations() == ()
    assert consumer_store.list_runtime_selections() == ()
    imported_application = catalog_import["applications"][0]
    assert imported_application["local_admission"] == {"status": "not_installed"}
    assert imported_application["semantic_requirement_set"]["application_ref"] == (
        "scenario:mail_client"
    )

    consumer_cbs = ApplicationCBSService(consumer_state)
    requirement_source = consumer_cbs.inspect_requirement_source(
        "application:mail_client",
        project_release_digest=str(plan.release.release_digest),
    )
    assert requirement_source is not None
    assert requirement_source["schema"] == (
        "adaos.application.semantic_requirement_set.v1"
    )
    assert (
        requirement_source["compilation_digest"] == (compilation["compilation_digest"])
    )
    before_admission = consumer_cbs.lifecycle_projection(
        "application:mail_client",
        runtime_selection={
            "source": "stable_installation",
            "release_digest": plan.release.release_digest,
            "revision": 1,
        },
    )
    assert before_admission["requirement"]["status"] == "compiled"
    assert before_admission["resolution"]["status"] == "unresolved"

    executor = ApplicationDeploymentExecutor(
        runtime=SimpleNamespace(
            releases=SimpleNamespace(
                get_release=lambda project_id, release_digest: plan,
                fetch_package=lambda package: store.read(package.digest),
            )
        ),
        state_dir=consumer_state,
    )
    consumer_admission = executor._native_cbs_admission(
        {
            "kind": "install",
            "application_id": "mail_client",
            "legacy_project_id": "mail_client",
            "release_digest": plan.release.release_digest,
            "subnet_ref": "subnet:consumer",
        }
    )
    assert consumer_admission is not None
    assert consumer_admission["status"] == "admitted"
    after_admission = consumer_cbs.lifecycle_projection(
        "application:mail_client",
        runtime_selection={
            "source": "stable_installation",
            "release_digest": plan.release.release_digest,
            "revision": 1,
        },
    )
    assert after_admission["resolution"]["status"] == "admitted"
    assert after_admission["plan"]["status"] == "ready"
    assert after_admission["activation"]["status"] == "active"
    assert after_admission["lock"]["status"] == "not_observed"

    # A cold install must commit workspace authority for the imported legacy
    # semantic identity, rather than silently skip it or reject its own alias.
    executor.workspace_root = tmp_path / "consumer-workspace"
    activation_plan = {
        "application_id": "mail_client",
        "legacy_project_id": "mail_client",
        "release_digest": plan.release.release_digest,
        "idempotency_key": "cold-install-mail",
    }
    activated = executor._activate_native_cbs_workspace(
        plan=activation_plan, admission=consumer_admission
    )
    assert activated is not None
    assert activated["status"] == "completed"
    assert executor.native_cbs_workspace_status(
        "mail_client", str(plan.release.release_digest)
    )["current"] is True
    replay = executor._activate_native_cbs_workspace(
        plan=activation_plan, admission=consumer_admission
    )
    assert replay["idempotent_replay"] is True
    lifecycle = ApplicationService(
        consumer_store,
        executor=lambda _plan: {
            "ok": True,
            "status": "active",
            "cbs_admission": consumer_admission,
            "workspace_activation": activated,
        },
    )
    reviewed = lifecycle.plan_operation(
        "mail_client", "install",
        release_digest=str(plan.release.release_digest),
        expected_revision=0,
        actor_ref="user:owner", subnet_ref="subnet:consumer",
        capability="applications.plan", idempotency_key="cold-install-lifecycle",
        webspace_id="desktop",
    )
    completed = lifecycle.apply_operation(
        reviewed.operation_id, plan_digest=reviewed.plan_digest,
        idempotency_key=reviewed.idempotency_key,
        actor_ref="user:owner", subnet_ref="subnet:consumer",
        capability="applications.apply",
    )
    assert completed.status == "succeeded", completed.recovery_reason
    selection = consumer_store.get_runtime_selection("desktop", "mail_client")
    assert selection.release_digest == plan.release.release_digest
    assert selection.runtime_root_ref == "workspace"
    assert consumer_cbs.resolve_release_application_ref(
        "mail_client", project_release_digest="sha256:" + "f" * 64
    ) == "application:mail_client"
    with pytest.raises(NativeApplicationCBSActivationError, match="another Application"):
        executor._activate_native_cbs_workspace(
            plan={**activation_plan, "application_id": "another_app"},
            admission=consumer_admission,
        )


def test_reissued_evidence_for_a_recompiled_release_has_a_distinct_identity(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path)
    compilation = _compilation()
    clock = [FIXED_NOW]
    service = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: clock[0]
    )

    first = service.admit(
        application_ref="scenario:mail_client",
        compilation=compilation,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"verification": "first"},
    )
    recompiled = copy.deepcopy(compilation)
    recompiled["compiler_version"] = "1.2.0"
    recompiled["compilation_digest"] = canonical_payload_digest(
        {key: value for key, value in recompiled.items() if key != "compilation_digest"}
    )
    clock[0] += timedelta(seconds=1)

    second = service.admit(
        application_ref="scenario:mail_client",
        compilation=recompiled,
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
        evidence_context={"verification": "second"},
    )

    assert first["status"] == second["status"] == "admitted"
    assert {item["claim_ref"] for item in first["evidence"]}.isdisjoint(
        item["claim_ref"] for item in second["evidence"]
    )


def test_exact_application_release_fails_closed_when_provider_is_missing(
    tmp_path: Path,
) -> None:
    plan, store = _release(tmp_path, include_provider=False)
    admitted = NativeApplicationCBSAdmissionService(
        tmp_path / "state", now=lambda: FIXED_NOW
    ).admit(
        application_ref="scenario:mail_client",
        compilation=_compilation(),
        release_plan=plan,
        package_store=store,
        workspace_ref="trial:candidate-mail",
    )

    assert admitted["status"] == "unresolved"
    assert admitted["requirements_total"] == 2
    assert admitted["requirements_resolved"] == 1
    assert admitted["unresolved"][0]["requirement_ref"] == (
        "requirement:scenario.mail_client.mail"
    )
