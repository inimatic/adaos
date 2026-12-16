from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import jsonschema
import pytest

from adaos.domain.application import (
    Application,
    ApplicationContractError,
    ApplicationInstallation,
    ApplicationOperation,
    ApplicationRelease,
    ApplicationSubscription,
    RuntimeSelection,
    SelectedRuntimeEdition,
    TrialAccessGrant,
)
from adaos.domain.artifact_release import (
    ArtifactPackageRef,
    ArtifactSourceRef,
    ProjectRelease,
    StableSubscription,
    canonical_payload_digest,
)
from adaos.services.applications.setup import compile_setup_contract


ABI_ROOT = Path(__file__).parents[1] / "src" / "adaos" / "abi"
DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64


def _source() -> ArtifactSourceRef:
    return ArtifactSourceRef(
        forge="github",
        repository="inimatic/recipes",
        revision="0123456789abcdef0123456789abcdef01234567",
        path_scope=("scenarios/recipes/",),
    )


def _project_release() -> ProjectRelease:
    package = ArtifactPackageRef(
        kind="scenario",
        artifact_id="recipes",
        version="1.0.0",
        digest=DIGEST_A,
        manifest_digest=DIGEST_B,
        source_ref=_source(),
    )
    return ProjectRelease(
        project_id="recipes",
        version="1.0.0",
        source_ref=_source(),
        components=(package,),
        validation_evidence=({"status": "passed", "suite": "trial"},),
    ).seal()


def _application() -> Application:
    return Application(
        application_id="app_recipes",
        legacy_project_id="recipes",
        publisher_ref="subnet:sn_home",
        slug="recipes",
        display={
            "title": "Recipes",
            "summary": "Shared recipes",
            "categories": ["Productivity", "Collaboration"],
        },
        visibility="public",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:recipes"},),
        publisher={
            "publisher_ref": "subnet:sn_home",
            "display_name": "Home subnet",
            "subnet_short_ref": "sn_home",
            "release_key_ref": "subnet-key:release-signing:1",
            "release_key_fingerprint": DIGEST_C,
            "home_zone": "local-dev",
            "trust_relation": "local",
        },
    )


def test_application_accepts_package_independent_presentation_identity() -> None:
    application = _application()

    logical = replace(
        application,
        entrypoints=(
            {
                "entrypoint_id": "main",
                "presentation_ref": "recipes_desktop_app",
            },
        ),
    )

    assert logical.entrypoints == (
        {
            "entrypoint_id": "main",
            "presentation_ref": "recipes_desktop_app",
        },
    )


def test_application_rejects_ambiguous_presentation_identity() -> None:
    application = _application()

    with pytest.raises(ApplicationContractError, match="logical presentation id"):
        replace(
            application,
            entrypoints=(
                {
                    "entrypoint_id": "main",
                    "presentation_ref": "modal:recipes",
                },
            ),
        )


def _contracts() -> list[tuple[str, object]]:
    project_release = _project_release()
    setup_contract = compile_setup_contract(
        application_id="app_recipes",
        release_digest=project_release.release_digest,
        component_manifests={
            "scenario:recipes": {
                "configuration": {
                    "schema": {
                        "type": "object",
                        "properties": {"servings": {"type": "integer", "minimum": 1}},
                        "required": ["servings"],
                        "additionalProperties": False,
                    },
                    "defaults": {"servings": 4},
                    "credentials": {},
                }
            }
        },
        verification=({"id": "runtime_probe", "title": "Runtime probe"},),
    )
    release = ApplicationRelease(
        application_id="app_recipes",
        publisher_ref="subnet:sn_home",
        project_release=project_release,
        accepted_candidate_id="candidate.recipes.1",
        acceptance_evidence=({"decision": "accepted", "actor": "owner"},),
        provenance_refs=(DIGEST_C,),
        setup_contract=setup_contract,
        lifecycle="stable",
        published_at="2026-09-05T12:00:00+00:00",
    )
    installation = ApplicationInstallation(
        installation_id="installation:recipes",
        application_id="app_recipes",
        installed_release_digest=release.release_digest,
        component_refs=({"component_ref": "scenario:recipes", "package_digest": DIGEST_A, "lifecycle": "bound"},),
        data_policy="retain",
        status="active",
        revision=1,
    )
    subscription = ApplicationSubscription(
        application_id="app_recipes",
        update_track="prerelease",
        update_policy="notify",
        observed_release_digest=release.release_digest,
        revision=1,
    )
    selection = RuntimeSelection(
        webspace_id="desktop",
        application_id="app_recipes",
        source="stable_installation",
        release_digest=release.release_digest,
        runtime_root_ref="workspace",
        revision=1,
    )
    grant = TrialAccessGrant(
        grant_id="grant:recipes:guest",
        application_id="app_recipes",
        publisher_ref="subnet:sn_home",
        scope="exact_release",
        release_digest=release.release_digest,
        recipient_subnet_ref="subnet:sn_guest",
        recipient_key_ref="subnet-key:trial-delivery:1",
        expires_at="2026-10-05T12:00:00+00:00",
        max_uses=2,
        uses=0,
        nonce="nonce-recipes-guest-1",
        allowed_zones=("local-dev",),
        status="active",
        revision=1,
    )
    plan = {"kind": "install", "release_digest": release.release_digest}
    operation = ApplicationOperation(
        operation_id="operation:install:recipes",
        application_id="app_recipes",
        kind="install",
        status="planned",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        plan_digest=canonical_payload_digest(plan),
        idempotency_key="install-recipes-1",
        expected_revision=0,
        revision=1,
        plan=plan,
    )
    return [
        ("application.v1.schema.json", _application()),
        ("application.release.v1.schema.json", release),
        ("application.installation.v1.schema.json", installation),
        ("application.subscription.v1.schema.json", subscription),
        ("application.runtime-selection.v1.schema.json", selection),
        ("application.selected-runtime-edition.v1.schema.json",
         SelectedRuntimeEdition.from_selection(selection, revision=1)),
        ("application.trial-access-grant.v1.schema.json", grant),
        ("application.operation.v1.schema.json", operation),
    ]


def test_application_contracts_round_trip_and_validate_against_abi() -> None:
    for schema_name, contract in _contracts():
        payload = contract.to_dict()
        schema = json.loads((ABI_ROOT / schema_name).read_text(encoding="utf-8"))
        jsonschema.Draft202012Validator(schema).validate(payload)
        assert type(contract).from_mapping(payload) == contract


def test_reviewed_channel_cut_binds_independent_edition_and_placement_revision():
    from referencing import Registry, Resource
    from adaos.services.applications.runtime_channel import RuntimeChannelSnapshot, RuntimeChannelConflict
    placement = dict(_contracts())["application.runtime-selection.v1.schema.json"]
    selected = RuntimeChannelSnapshot.from_legacy(placement.application_id, (placement,))
    unplaced = selected.with_edition(selected.selected_edition, ())
    schema = json.loads((ABI_ROOT / "application.runtime-channel-cut.v1.schema.json").read_text(encoding="utf8"))
    edition_schema = json.loads((ABI_ROOT / "application.selected-runtime-edition.v1.schema.json").read_text(encoding="utf8"))
    registry = Registry().with_resource(edition_schema["$id"], Resource.from_contents(edition_schema))
    jsonschema.Draft202012Validator(schema, registry=registry).validate(unplaced.review_payload())
    assert RuntimeChannelSnapshot.from_review(placement.application_id, (), unplaced.review_payload()) == unplaced
    with pytest.raises(RuntimeChannelConflict):
        RuntimeChannelSnapshot.from_review(placement.application_id, (placement,), unplaced.review_payload())


def test_application_release_preserves_legacy_project_release_digest() -> None:
    project_release = _project_release()
    application_release = ApplicationRelease(
        application_id="app_recipes",
        publisher_ref="subnet:sn_home",
        project_release=project_release,
        accepted_candidate_id="candidate.recipes.1",
        acceptance_evidence=({"decision": "accepted"},),
        provenance_refs=(DIGEST_C,),
    )

    assert application_release.release_digest == project_release.release_digest
    assert application_release.to_dict()["project_release"] == project_release.to_dict()


def test_application_release_rejects_setup_for_another_release() -> None:
    setup_contract = compile_setup_contract(
        application_id="app_recipes",
        release_digest=DIGEST_A,
        component_manifests={},
    )
    with pytest.raises(ApplicationContractError, match="setup contract must match"):
        ApplicationRelease(
            application_id="app_recipes",
            publisher_ref="subnet:sn_home",
            project_release=_project_release(),
            accepted_candidate_id="candidate.recipes.1",
            acceptance_evidence=({"decision": "accepted"},),
            provenance_refs=(DIGEST_C,),
            setup_contract=setup_contract,
        )


def test_subscription_compatibility_keeps_track_and_observed_digest() -> None:
    legacy = StableSubscription(
        project_id="recipes",
        channel="prerelease",
        policy="notify",
        installed_digest=DIGEST_A,
    )

    current = ApplicationSubscription.from_legacy("app_recipes", legacy)

    assert current.update_track == "prerelease"
    assert current.to_legacy("recipes") == legacy


def test_runtime_selection_compare_and_swap_is_explicit() -> None:
    selection = dict(_contracts())["application.runtime-selection.v1.schema.json"]

    advanced = selection.advance(
        expected_revision=1,
        source="local_trial",
        runtime_root_ref="trial:candidate.recipes.2",
    )

    assert advanced.revision == 2
    with pytest.raises(ApplicationContractError, match="revision conflict"):
        advanced.advance(expected_revision=1)


def test_application_operation_rejects_unreviewed_plan_content() -> None:
    plan = {"kind": "install", "release_digest": DIGEST_A}
    with pytest.raises(ApplicationContractError, match="plan_digest"):
        ApplicationOperation(
            operation_id="operation:install:recipes",
            application_id="app_recipes",
            kind="install",
            status="planned",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            plan_digest=DIGEST_B,
            idempotency_key="install-recipes-1",
            expected_revision=0,
            revision=1,
            plan=plan,
        )


def test_application_identity_does_not_collapse_into_legacy_project_id() -> None:
    payload = _application().to_dict()
    payload["publisher_ref"] = "project:recipes"

    with pytest.raises(ApplicationContractError, match="publisher_ref"):
        Application.from_mapping(payload)


def test_system_application_protection_is_explicit_and_recoverable() -> None:
    payload = _application().to_dict()
    payload["protection"] = {
        "system_application": True,
        "bootstrap_capable": True,
        "active_installation_removable": False,
        "recovery_surfaces": ["cli", "mcp"],
    }

    application = Application.from_mapping(payload)

    assert application.protection["system_application"] is True
    assert application.protection["active_installation_removable"] is False


def test_non_removable_application_requires_system_identity_and_recovery() -> None:
    payload = _application().to_dict()
    payload["protection"]["active_installation_removable"] = False

    with pytest.raises(ApplicationContractError, match="only a system Application"):
        Application.from_mapping(payload)


def test_managed_project_requires_an_explicit_owner_and_round_trips() -> None:
    payload = _application().to_dict()
    payload.update(
        {
            "application_id": "research_project_tlp",
            "legacy_project_id": "research_project_tlp",
            "slug": "research_project_tlp",
            "kind": "project",
            "owner_application_id": "research_workbench",
        }
    )

    project = Application.from_mapping(payload)

    assert project.kind == "project"
    assert project.owner_application_id == "research_workbench"
    assert Application.from_mapping(project.to_dict()) == project

    payload.pop("owner_application_id")
    with pytest.raises(ApplicationContractError, match="requires owner_application_id"):
        Application.from_mapping(payload)


def test_legacy_application_defaults_to_standalone_kind() -> None:
    payload = _application().to_dict()
    payload.pop("kind")

    application = Application.from_mapping(payload)

    assert application.kind == "application"
    assert application.owner_application_id is None


def test_ordinary_application_cannot_claim_an_owner() -> None:
    payload = _application().to_dict()
    payload["owner_application_id"] = "research_workbench"

    with pytest.raises(ApplicationContractError, match="ordinary Application"):
        Application.from_mapping(payload)

    payload.update(
        {
            "kind": "project",
            "owner_application_id": payload["application_id"],
        }
    )
    with pytest.raises(ApplicationContractError, match="cannot own itself"):
        Application.from_mapping(payload)
