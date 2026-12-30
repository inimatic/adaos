from __future__ import annotations

from pathlib import Path

import pytest

from adaos.domain.application import Application
from adaos.domain.artifact_release import ArtifactSourceRef
from adaos.services.applications import (
    ApplicationAccessManagementService,
    ApplicationDistributionError,
    ApplicationDistributionService,
    ApplicationService,
    ApplicationStore,
    DistributionOutcomeUnknown,
)
from adaos.services.applications.distribution import read_candidate_release_projection
from adaos.services.artifact_pipeline.attestation_sets import (
    ArtifactAttestationRef,
    ReleaseAttestationSet,
)
from adaos.services.artifact_pipeline.attestations import (
    PACKAGE_PROVENANCE_PREDICATE,
    RELEASE_PROVENANCE_PREDICATE,
    package_provenance_digest,
    release_provenance_digest,
)
from adaos.services.artifact_pipeline.candidates import (
    CandidateStore,
    begin_trial,
    candidate_from_release,
    complete_trial,
    record_validation,
)
from adaos.services.artifact_pipeline.channels import ReleaseRepository
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore, build_artifact_package
from adaos.services.artifact_pipeline.releases import PackageCatalog, ReleasePlan, build_project_release


NOW = "2026-09-05T12:00:00+00:00"
KEY_ID = "sha256:" + "1" * 64


class _Remote:
    def __init__(self, root: Path) -> None:
        self.repository = ReleaseRepository(root)
        self.archives: dict[str, bytes] = {}
        self.fail_after_upload_once = False
        self.fail_after_channel_once = False
        self.fail_after_clear_once = False
        self.upload_writes = 0
        self.channel_writes = 0

    def put_release(self, plan: ReleasePlan, archives: dict[str, bytes]) -> None:
        self.upload_writes += 1
        self.archives.update(archives)
        self.repository.put_release(plan)
        if self.fail_after_upload_once:
            self.fail_after_upload_once = False
            raise TimeoutError("upload response lost")

    def get_release(self, project_id: str, release_digest: str) -> ReleasePlan:
        return self.repository.get_release(project_id, release_digest)

    def fetch_package(self, package) -> bytes:
        return self.archives[package.digest]

    def get_channel(self, project_id: str, channel: str = "stable"):
        return self.repository.get_channel(project_id, channel)

    def set_channel(self, plan: ReleasePlan, channel: str = "stable", *, expected_release_digest: str | None):
        self.channel_writes += 1
        pointer = self.repository.set_channel(
            plan.release.project_id,
            channel,
            str(plan.release.release_digest),
            expected_release_digest=expected_release_digest,
        )
        if self.fail_after_channel_once:
            self.fail_after_channel_once = False
            raise TimeoutError("channel response lost")
        return pointer

    def clear_channel(self, project_id: str, channel: str, *, expected_release_digest: str):
        self.channel_writes += 1
        pointer = self.repository.clear_channel(
            project_id,
            channel,
            expected_release_digest=expected_release_digest,
        )
        if self.fail_after_clear_once:
            self.fail_after_clear_once = False
            raise TimeoutError("clear response lost")
        return pointer


class _ReleaseSets:
    def __init__(self) -> None:
        self.bindings: dict[str, ReleaseAttestationSet] = {}

    def get_release_attestation_set(self, project_id: str, release_digest: str):
        binding = self.bindings[release_digest]
        assert binding.project_id == project_id
        return binding


class _Admission:
    def __init__(self) -> None:
        self.release_sets = _ReleaseSets()

    def verify_release_plan(self, plan: ReleasePlan):
        digest = str(plan.release.release_digest)
        assert digest in self.release_sets.bindings
        return {"status": "verified", "release_digest": digest}


def _application() -> Application:
    return Application(
        application_id="app_recipes",
        legacy_project_id="recipes",
        publisher_ref="subnet:publisher",
        slug="recipes",
        display={"title": "Recipes", "summary": None},
        visibility="public",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:recipes"},),
        publisher={
            "publisher_ref": "subnet:publisher",
            "display_name": "Publisher",
            "subnet_short_ref": "pub-1234",
            "release_key_ref": "subnet-key:release-1",
            "release_key_fingerprint": "sha256:" + "2" * 64,
            "home_zone": "zone-a",
            "trust_relation": "local",
        },
    )


def _accepted_candidate(
    tmp_path: Path,
    *,
    version: str,
    base: ReleasePlan | None,
    candidates: CandidateStore,
    releases: ReleaseRepository,
    packages: ContentAddressedPackageStore,
    admission: _Admission,
    access_aware: bool = False,
):
    source_dir = tmp_path / "sources" / version
    source_dir.mkdir(parents=True)
    (source_dir / "scenario.yaml").write_text(
        f"id: recipes\nversion: {version}\n", encoding="utf-8"
    )
    source_ref = ArtifactSourceRef(
        forge="adaos-root",
        repository="publisher/applications",
        revision=(version.replace(".", "") * 40)[:40],
    )
    built = build_artifact_package(source_dir, kind="scenario", source_ref=source_ref)
    plan = build_project_release(
        project_id="recipes",
        version=version,
        source_ref=source_ref,
        components=(built.ref,),
        catalog=PackageCatalog(),
        validation_evidence=({"status": "passed", "suite": "distribution"},),
        project_definition=(
            {
                "schema": "adaos.project.v1",
                "id": "recipes",
                "version": version,
                "profiles": ["adaos.application.v1"],
                "components": {
                    "owned": [
                        {
                            "ref": "scenario:recipes",
                            "role": "primary",
                            "exposure": "application",
                            "lifecycle": "bound",
                            "relations": ["realizes"],
                        }
                    ],
                    "dependencies": [],
                },
                "entrypoints": [],
                "compatibility": {},
                "lifecycle": {},
                "permission_profile": {
                    "schema": "adaos.application.permission_profile.v1",
                    "required": [
                        {"id": "workspace.read", "purpose": "Read recipes."}
                    ],
                    "optional": [],
                },
                "application_roles": [
                    {
                        "id": "viewer",
                        "title": "Viewer",
                        "grants": ["application.use"],
                        "assignable_to": ["owner", "member", "child", "guest"],
                        "requires_permissions": ["workspace.read"],
                    }
                ],
            }
            if access_aware
            else None
        ),
    )
    candidate = candidate_from_release(
        candidate_id=f"recipes-{version.replace('.', '-')}",
        release=plan.release,
        base_release=base.release if base else None,
        package_digest=built.ref.digest,
        change_ids=(f"change-{version}",),
        now=NOW,
    )
    candidate = record_validation(candidate, {"status": "passed"}, now=NOW)
    candidate = begin_trial(
        candidate,
        trial_id=f"trial-{version}",
        audience="publisher",
        data_mode="empty",
        lock_digest="sha256:" + "3" * 64,
        now=NOW,
        health_receipt={"status": "passed"},
    )
    candidate = complete_trial(
        candidate,
        trial_id=f"trial-{version}",
        accepted=True,
        now="2026-09-05T12:01:00+00:00",
        rollback_receipt={"status": "not_required"},
    )
    candidates.save(candidate)
    releases.put_release(plan)
    packages.put(built.archive_bytes, expected_digest=built.ref.digest)
    refs = [
        ArtifactAttestationRef(
            subject_kind="release",
            subject_digest=str(plan.release.release_digest),
            project_id="recipes",
            attestation_digest="sha256:" + "4" * 64,
            issuer="publisher",
            key_id=KEY_ID,
            predicate_type=RELEASE_PROVENANCE_PREDICATE,
            predicate_digest=release_provenance_digest(plan.release),
        ),
        ArtifactAttestationRef(
            subject_kind="package",
            subject_digest=built.ref.digest,
            project_id="recipes",
            attestation_digest="sha256:" + "5" * 64,
            issuer="publisher",
            key_id=KEY_ID,
            predicate_type=PACKAGE_PROVENANCE_PREDICATE,
            predicate_digest=package_provenance_digest(built.ref),
        ),
    ]
    admission.release_sets.bindings[str(plan.release.release_digest)] = ReleaseAttestationSet.from_references(
        plan, refs
    )
    return candidate, plan


def _qualified_candidate_tests(candidate):
    """The distribution unit fixture supplies its trusted test-owner adapter."""
    from adaos.domain.artifact_release import canonical_payload_digest
    receipt = {"schema": "adaos.application.test_acceptance.v1", "status": "passed",
        "published_release_digest": candidate.release_digest,
        **{key: getattr(candidate, key) for key in
           ("candidate_id", "project_id", "package_digest", "release_digest")}}
    return {**receipt, "receipt_digest": canonical_payload_digest(receipt)}


def _sealed_catalog(application_id, release_digest, **kwargs):
    from adaos.domain.artifact_release import canonical_payload_digest
    descriptor = {"schema": "adaos.semantic_registry.default_distribution.v1",
        "project_id": "recipes", "project_release_digest": release_digest,
        "bundle_digest": "sha256:" + "b" * 64}
    descriptor["descriptor_digest"] = canonical_payload_digest(descriptor)
    return {"application_id": application_id, "release_digest": release_digest,
        "semantic_publication": {"status": "prepared"},
        "application_catalog_publication": {"status": "prepared", "application_id": application_id,
            "release_digest": release_digest}, "default_distribution": descriptor}


def _service(tmp_path: Path):
    applications = ApplicationService(ApplicationStore(tmp_path / "state"))
    applications.register(_application())
    candidates = CandidateStore(tmp_path / "candidates")
    releases = ReleaseRepository(tmp_path / "release-cache")
    packages = ContentAddressedPackageStore(tmp_path / "packages")
    remote = _Remote(tmp_path / "remote")
    admission = _Admission()
    distribution = ApplicationDistributionService(
        applications=applications,
        candidates=candidates,
        releases=releases,
        packages=packages,
        remote=remote,
        admission=admission,
        verify_candidate_tests=_qualified_candidate_tests,
        prepare_prerelease_catalog=_sealed_catalog,
    )
    return distribution, candidates, releases, packages, remote, admission


def test_local_release_projection_uses_the_retained_candidate_and_publisher(tmp_path):
    distribution, _, _, packages, _, admission = _service(tmp_path)
    applications = distribution.applications
    state = applications.store.state_dir / "artifact_pipeline"
    candidates = CandidateStore(state / "candidates")
    releases = ReleaseRepository(state / "release-cache")
    candidate, plan = _accepted_candidate(tmp_path, version="1.0.0", base=None,
        candidates=candidates, releases=releases, packages=packages, admission=admission)

    projected = read_candidate_release_projection(
        applications, "app_recipes", candidate.candidate_id, publisher_ref="subnet:publisher",
    )
    assert projected.project_release == plan.release
    assert projected.accepted_candidate_id == candidate.candidate_id
    assert projected.acceptance_evidence == candidate.validation_evidence
    assert projected.lifecycle == "candidate"
    with pytest.raises(ApplicationDistributionError, match="only the Application publisher"):
        read_candidate_release_projection(
            applications, "app_recipes", candidate.candidate_id, publisher_ref="subnet:other",
        )


@pytest.mark.parametrize('fault', ['missing_verifier', 'test_failure', 'different_candidate', 'tampered_receipt'])
def test_publication_cannot_bypass_exact_candidate_test_acceptance(tmp_path, fault):
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    candidate, _ = _accepted_candidate(tmp_path, version='1.0.0', base=None,
        candidates=candidates, releases=releases, packages=packages, admission=admission)
    if fault == 'missing_verifier':
        distribution.verify_candidate_tests = None
    elif fault == 'test_failure':
        def failed(_):
            raise ValueError('Complete user-environment test plan failed')
        distribution.verify_candidate_tests = failed
    else:
        receipt = _qualified_candidate_tests(candidate)
        if fault == 'different_candidate':
            from adaos.domain.artifact_release import canonical_payload_digest
            receipt['candidate_id'] = 'another-candidate'
            receipt['receipt_digest'] = canonical_payload_digest({k:v for k,v in receipt.items() if k != 'receipt_digest'})
        else:
            receipt['receipt_digest'] = 'sha256:' + '0' * 64
        distribution.verify_candidate_tests = lambda _: receipt
    with pytest.raises(ValueError if fault == 'test_failure' else ApplicationDistributionError):
        distribution.publish_trial('app_recipes', candidate.candidate_id,
            publisher_ref='subnet:publisher', mode='link_only')
    assert remote.upload_writes == 1
    assert remote.channel_writes == 0


def _verify_access_release(
    distribution: ApplicationDistributionService,
    candidate,
    *,
    scope: str,
) -> dict:
    projected = distribution.candidate_release_projection(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
    )
    return ApplicationAccessManagementService(distribution.applications).final_verification(
        "app_recipes",
        release_digest=candidate.release_digest,
        source_commit="0123456789abcdef0123456789abcdef01234567",
        observed_capabilities=("workspace.read",),
        inferred_capabilities=("workspace.read",),
        regression_evidence=(
            "suite:release:application-access"
            if scope == "publication"
            else "pytest:tests/test_application_distribution.py",
        ),
        access_matrix_evidence=("test:owner-member-child-guest",),
        pending_action_evidence=("test:pending-action-handoff",),
        audit_evidence=("test:application-access-audit",),
        disclosure_evidence=("test:install-update-disclosure",),
        redaction_evidence=("test:secret-redaction",),
        release_scope=scope,
        candidate_release=projected,
    )


def test_link_trial_bootstraps_first_stable_without_rebuild(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    prepared = []
    distribution.prepare_candidate_distribution = prepared.append
    candidate, plan = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )

    tests = []

    def verify_after_upload(reviewed):
        assert remote.get_release(plan.release.project_id, reviewed.release_digest) == plan
        assert remote.channel_writes == 0
        tests.append(reviewed.candidate_id)
        return _qualified_candidate_tests(reviewed)

    distribution.verify_candidate_tests = verify_after_upload
    trial = distribution.publish_trial(
        "app_recipes", candidate.candidate_id, publisher_ref="subnet:publisher", mode="link_only"
    )
    promoted = distribution.promote_stable(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=None,
    )

    assert "channel" not in trial
    assert promoted["channel"]["pointer"]["release_digest"] == candidate.release_digest
    assert remote.get_channel("recipes", "stable").release_digest == candidate.release_digest
    assert remote.upload_writes == 1
    assert tests == [candidate.candidate_id, candidate.candidate_id]
    assert releases.get_release("recipes", candidate.release_digest) == plan
    assert prepared == [candidate.candidate_id]


def test_export_federated_catalog_keeps_the_public_stable_after_local_stabilization(tmp_path: Path, monkeypatch):
    from dataclasses import replace
    import json
    from types import SimpleNamespace

    from typer.testing import CliRunner
    from adaos.apps.cli.commands import applications as cli
    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import public_editions, runtime
    from adaos.services.applications.federated_catalog_publisher import export_federated_catalog
    from adaos.services.applications.trusted_metadata import TrustedMetadataError

    publisher = "subnet:publisher"
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    stable, stable_plan = _accepted_candidate(tmp_path, version="1.0.0", base=None,
        candidates=candidates, releases=releases, packages=packages, admission=admission)
    distribution.publish_trial("app_recipes", stable.candidate_id, publisher_ref=publisher, mode="link_only")
    distribution.promote_stable("app_recipes", stable.candidate_id, publisher_ref=publisher, expected_stable_digest=None)
    beta, _ = _accepted_candidate(tmp_path, version="1.1.0", base=stable_plan,
        candidates=candidates, releases=releases, packages=packages, admission=admission, access_aware=True)
    _verify_access_release(distribution, beta, scope="publication")
    distribution.publish_trial("app_recipes", beta.candidate_id, publisher_ref=publisher, mode="prerelease")
    public_stable_pointer = remote.get_channel("recipes", "stable").to_dict()
    distribution.promote_stable("app_recipes", beta.candidate_id, publisher_ref=publisher,
        expected_stable_digest=stable.release_digest, local_stabilization=True)
    assert remote.get_channel("recipes", "stable").release_digest == beta.release_digest
    store = distribution.applications.store
    assert store.get_channels("app_recipes")["channels"]["prerelease"] == beta.release_digest
    private = replace(_application(), application_id="private_recipes", slug="private-recipes",
                      legacy_project_id="private_recipes", visibility="private")
    store.save_application(private, expected_revision=0)
    ApplicationRegistryProjection(store.state_dir).navigation.rebuild(store)
    monkeypatch.setattr(cli, "_owner", lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="publisher")))
    monkeypatch.setattr(cli, "_authority", lambda _capability: {"subnet_ref": publisher})
    monkeypatch.setattr(runtime, "resolve_application_distribution_service", lambda _ctx: distribution)
    public_stable = {"release_digest": stable.release_digest, "source_commit": stable_plan.release.source_ref.revision}
    monkeypatch.setattr(public_editions, "public_catalog_reader", lambda *_args: None)
    monkeypatch.setattr(public_editions, "read_public_stable", lambda *_args, **_kwargs: public_stable)
    bundle_path = tmp_path / "catalog.json"
    writes_before = (remote.upload_writes, remote.channel_writes)
    installs_before = store.list_installations()
    result = CliRunner().invoke(cli.app, ["export-federated-catalog", "--bundle", str(bundle_path)])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    bundle = json.loads(bundle_path.read_bytes())
    pin = receipt["metadata_root_key_id"]
    assert receipt["public_release_count"] == 2 and bundle["root"]["signed"]["publisher_ref"] == publisher
    targets = {target["release_digest"]: target for target in bundle["targets"]["signed"]["targets"]}
    assert {digest: target["channels"] for digest, target in targets.items()} == {
        stable.release_digest: ["stable"], beta.release_digest: ["prerelease"],
    }
    native_beta_pointer = remote.get_channel("recipes", "prerelease").to_dict()
    assert targets[beta.release_digest]["channel_pointers"] == [native_beta_pointer]
    assert targets[stable.release_digest]["channel_pointers"] == [public_stable_pointer]
    beta_release = store.get_release("app_recipes", beta.release_digest)
    disclosure = {
        "profile_digest": beta_release.permission_profile.digest,
        "role_set_digest": canonical_payload_digest([role.to_dict() for role in beta_release.application_roles]),
        "required_permissions": {"ids": ["workspace.read"], "count": 1},
        "optional_permissions": {"ids": [], "count": 0},
        "application_roles": {"ids": ["viewer"], "count": 1},
        "sensitive_role_count": 0,
        "privacy_labels": {"collected": False, "linked_to_user": False, "sent_off_device": False, "tracking": False},
    }
    assert targets[beta.release_digest]["permission_profile_summary"] == disclosure
    assert "permission_profile_summary" not in targets[stable.release_digest]
    viewer, = beta_release.application_roles
    role_impact = {"role_set_digest": disclosure["role_set_digest"], "count": 1, "items": [{
        "role_id": "viewer", "assignable_to": sorted(viewer.assignable_to),
        "sensitive": False, "grant_count": len(viewer.grants),
        "required_permission_count": len(viewer.requires_permissions), "optional_permission_count": 0,
    }]}
    assert targets[beta.release_digest]["role_impact_summary"] == role_impact
    assert "role_impact_summary" not in targets[stable.release_digest]
    component = beta_release.project_release.components[0]
    declared_components = {"items": [{
        "component_ref": component.key, "package_digest": component.digest,
        "exposure": "application", "lifecycle": "bound",
    }], "count": 1}
    assert targets[beta.release_digest]["component_summary"] == declared_components
    assert "component_summary" not in targets[stable.release_digest]
    assert all(target["application_id"] == "app_recipes" and target["addressed_report_ids"] == []
               and target["provenance_refs"] == [target["attestation_set_digest"]] for target in targets.values())
    assert (remote.upload_writes, remote.channel_writes) == writes_before and store.list_installations() == installs_before
    receiver = ApplicationRegistryProjection(tmp_path / "receiver").federation
    with pytest.raises(TrustedMetadataError, match="pinned publisher scope"):
        receiver.import_catalog(pin, bundle, publisher_ref="subnet:other")
    assert receiver.import_catalog(pin, bundle, publisher_ref=publisher) == 2
    beta_observation = receiver.observe_release(pin, "app_recipes", beta.release_digest)["release"]
    assert beta_observation["declared_channels"] == ["prerelease"]
    assert beta_observation["channel_pointers"] == [{"channel": "prerelease",
        "pointer_digest": canonical_payload_digest(native_beta_pointer), "published_at": native_beta_pointer["updated_at"]}]
    assert beta_observation["permission_profile_summary"] == disclosure
    assert beta_observation["role_impact_summary"] == role_impact
    assert beta_observation["component_summary"] == declared_components

    previous_channel = remote.get_channel
    with monkeypatch.context() as mismatch:
        mismatch.setattr(remote, "get_channel", lambda project_id, channel: replace(previous_channel(project_id, channel),
            source_revision="f" * 40))
        with pytest.raises(ApplicationDistributionError, match="publisher receipt differs"):
            export_federated_catalog(distribution, publisher_ref=publisher, bundle_path=bundle_path,
                                     read_stable=lambda _app: public_stable)
    assert json.loads(bundle_path.read_bytes()) == bundle

    remote.clear_channel(stable_plan.release.project_id, "prerelease", expected_release_digest=beta.release_digest)
    result = CliRunner().invoke(cli.app, ["export-federated-catalog", "--bundle", str(bundle_path),
                                          "--delta-from-generation", str(receipt["generation"])])
    assert result.exit_code == 0, result.output
    replacement = json.loads(result.output)
    assert replacement["generation"] == receipt["generation"] + 1 and replacement["public_release_count"] == 1
    assert replacement["exchange_format"] == "delta"
    assert receiver.import_catalog_exchange(pin, json.loads(bundle_path.read_bytes()), publisher_ref=publisher) == (
        replacement["bundle_digest"], 1,
    )
    assert receiver.observe_release(pin, "app_recipes", beta.release_digest) == {"state": "not_observed"}
    with pytest.raises(TrustedMetadataError, match="rollback"):
        receiver.import_catalog(pin, bundle, publisher_ref=publisher)


def test_access_aware_distribution_requires_trial_and_publication_verification(
    tmp_path: Path,
) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    candidate, _ = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
        access_aware=True,
    )

    with pytest.raises(ApplicationDistributionError, match="Final Verification"):
        distribution.publish_trial(
            "app_recipes",
            candidate.candidate_id,
            publisher_ref="subnet:publisher",
            mode="link_only",
        )
    assert remote.upload_writes == 0
    with pytest.raises(FileNotFoundError):
        distribution.applications.store.get_release(
            "app_recipes", candidate.release_digest
        )

    trial_report = _verify_access_release(
        distribution, candidate, scope="trial"
    )
    trial = distribution.publish_trial(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
        mode="link_only",
    )
    assert trial["verification"]["report_digest"] == trial_report["report"]["report_digest"]
    assert remote.upload_writes == 1

    with pytest.raises(ApplicationDistributionError, match="publication"):
        distribution.promote_stable(
            "app_recipes",
            candidate.candidate_id,
            publisher_ref="subnet:publisher",
            expected_stable_digest=None,
        )
    publication_report = _verify_access_release(
        distribution, candidate, scope="publication"
    )
    promoted = distribution.promote_stable(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=None,
    )
    assert promoted["verification"]["report_digest"] == publication_report["report"]["report_digest"]


def test_later_stable_requires_current_exact_prerelease(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, _, admission = _service(tmp_path)
    first, first_plan = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.publish_trial("app_recipes", first.candidate_id, publisher_ref="subnet:publisher", mode="link_only")
    distribution.promote_stable(
        "app_recipes", first.candidate_id, publisher_ref="subnet:publisher", expected_stable_digest=None
    )
    second, _ = _accepted_candidate(
        tmp_path,
        version="1.1.0",
        base=first_plan,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    with pytest.raises(ApplicationDistributionError, match="Trial publication"):
        distribution.promote_stable(
            "app_recipes",
            second.candidate_id,
            publisher_ref="subnet:publisher",
            expected_stable_digest=first.release_digest,
        )
    distribution.publish_trial(
        "app_recipes", second.candidate_id, publisher_ref="subnet:publisher", mode="prerelease"
    )
    promoted = distribution.promote_stable(
        "app_recipes",
        second.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=first.release_digest,
    )
    assert promoted["release"]["release_digest"] == second.release_digest
    with pytest.raises(FileNotFoundError):
        distribution.remote.get_channel("recipes", "prerelease")
    assert distribution.applications.store.get_channels("app_recipes")["channels"] == {
        "stable": second.release_digest
    }


def test_public_beta_distribution_does_not_adopt_the_desktop_edition(tmp_path: Path) -> None:
    """Publish the exact tested package through the local distribution owner.

    The trusted attestation/test adapters and the remote are this test's
    existing isolated fixtures; the release/cache/channel writes are real.
    """
    from adaos.domain.application import ApplicationInstallation, RuntimeSelection
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    first, base = _accepted_candidate(tmp_path, version="0.0.9", base=None,
        candidates=candidates, releases=releases, packages=packages, admission=admission)
    distribution.publish_trial("app_recipes", first.candidate_id, publisher_ref="subnet:publisher", mode="link_only")
    distribution.promote_stable("app_recipes", first.candidate_id, publisher_ref="subnet:publisher", expected_stable_digest=None)
    store = distribution.applications.store
    installation = store.save_installation(ApplicationInstallation(
        installation_id="installation:recipes", application_id="app_recipes",
        installed_release_digest=first.release_digest, component_refs=({"component_ref":"scenario:recipes",
            "package_digest":first.package_digest,"lifecycle":"bound"},),
        data_policy="retain",status="active",revision=1), expected_revision=0)
    selected = store.save_runtime_selection(RuntimeSelection(webspace_id="desktop",application_id="app_recipes",
        source="stable_installation",release_digest=first.release_digest,runtime_root_ref="workspace",revision=1),
        expected_revision=0)
    channel = ApplicationRuntimeChannel(store.state_dir,"app_recipes")
    before = channel.read_snapshot()
    beta, beta_plan = _accepted_candidate(tmp_path, version="0.1.0", base=base,
        candidates=candidates, releases=releases, packages=packages, admission=admission)
    published = distribution.publish_trial("app_recipes", beta.candidate_id,
        publisher_ref="subnet:publisher", mode="prerelease")
    assert published["channel"]["pointer"]["release_digest"] == beta.release_digest
    assert remote.get_release("recipes", beta.release_digest) == beta_plan
    assert remote.get_channel("recipes","stable").release_digest == first.release_digest
    assert remote.get_channel("recipes","prerelease").release_digest == beta.release_digest
    assert store.get_channels("app_recipes")["channels"] == {
        "stable":first.release_digest, "prerelease":beta.release_digest}
    assert store.get_installation("app_recipes") == installation
    assert store.get_runtime_selection("desktop","app_recipes") == selected
    assert channel.read_snapshot() == before


def test_adopts_compatibility_published_stable_into_application_channel(
    tmp_path: Path,
) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    first, first_plan = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.publish_trial(
        "app_recipes",
        first.candidate_id,
        publisher_ref="subnet:publisher",
        mode="link_only",
    )
    distribution.promote_stable(
        "app_recipes",
        first.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=None,
    )
    second, second_plan = _accepted_candidate(
        tmp_path,
        version="1.1.0",
        base=first_plan,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.applications.store.set_channel(
        "app_recipes",
        "stable",
        None,
        expected_release_digest=first.release_digest,
    )
    distribution.publish_trial(
        "app_recipes",
        second.candidate_id,
        publisher_ref="subnet:publisher",
        mode="link_only",
    )

    # Simulate the legacy/compatibility publisher moving the shared stable
    # channel while the Application aggregate has not observed that move.
    remote.set_channel(
        second_plan,
        "stable",
        expected_release_digest=first.release_digest,
    )

    promoted = distribution.promote_stable(
        "app_recipes",
        second.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=None,
    )

    assert promoted["channel"]["completed_via"] == "observation"
    assert distribution.applications.store.get_channels("app_recipes")["channels"] == {
        "stable": second.release_digest
    }
    assert remote.upload_writes == 2


@pytest.mark.parametrize("candidate_base", ["published", "unpublished"])
def test_adopts_project_stable_across_application_channel_lag(
    tmp_path: Path, candidate_base: str,
) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    first, first_plan = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.publish_trial(
        "app_recipes", first.candidate_id,
        publisher_ref="subnet:publisher", mode="link_only",
    )
    distribution.promote_stable(
        "app_recipes", first.candidate_id,
        publisher_ref="subnet:publisher", expected_stable_digest=None,
    )
    source_only, source_only_plan = _accepted_candidate(
        tmp_path,
        version="1.0.1",
        base=first_plan,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    remote.put_release(
        source_only_plan,
        {
            package.digest: packages.read(package.digest)
            for package in source_only_plan.packages
        },
    )
    remote.set_channel(
        source_only_plan,
        "stable",
        expected_release_digest=first.release_digest,
    )
    candidate, plan = _accepted_candidate(
        tmp_path,
        version="1.0.2",
        base=source_only_plan if candidate_base == "published" else None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    remote.put_release(
        plan,
        {package.digest: packages.read(package.digest) for package in plan.packages},
    )
    remote.set_channel(
        plan,
        "stable",
        expected_release_digest=source_only.release_digest,
    )

    assert distribution.project_release_is_current(candidate.candidate_id)
    distribution.prepare_candidate_distribution = lambda _: pytest.fail('Completed Project must not be readmitted as a new Beta')
    # The exact channel pointer alone must not bypass signed provenance.
    binding = admission.release_sets.bindings.pop(candidate.release_digest)
    with pytest.raises(AssertionError):
        distribution.publish_trial('app_recipes', candidate.candidate_id,
            publisher_ref='subnet:publisher', mode='prerelease')
    admission.release_sets.bindings[candidate.release_digest] = binding
    distribution.publish_trial(
        "app_recipes", candidate.candidate_id,
        publisher_ref="subnet:publisher", mode="prerelease",
    )
    promoted = distribution.promote_stable(
        "app_recipes", candidate.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=first.release_digest,
    )

    assert promoted["channel"]["completed_via"] == "observation"
    assert distribution.applications.store.get_channels("app_recipes")["channels"] == {
        "stable": candidate.release_digest
    }


def test_unknown_upload_is_observed_before_retry(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    candidate, _ = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    remote.fail_after_upload_once = True
    with pytest.raises(DistributionOutcomeUnknown, match="reconcile"):
        distribution.publish_trial(
            "app_recipes", candidate.candidate_id, publisher_ref="subnet:publisher", mode="link_only"
        )
    with pytest.raises(DistributionOutcomeUnknown, match="reconcile"):
        distribution.publish_trial(
            "app_recipes", candidate.candidate_id, publisher_ref="subnet:publisher", mode="link_only"
        )

    reconciled = distribution.reconcile(candidate.candidate_id)
    completed = distribution.publish_trial(
        "app_recipes", candidate.candidate_id, publisher_ref="subnet:publisher", mode="link_only"
    )

    assert reconciled["upload"]["completed_via"] == "reconciliation"
    assert completed["operation"]["trial_publication"]["status"] == "completed"
    assert remote.upload_writes == 1


def test_public_prerelease_is_not_allowed_before_first_stable(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, _, admission = _service(tmp_path)
    candidate, _ = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    with pytest.raises(ApplicationDistributionError, match="first stable"):
        distribution.publish_trial(
            "app_recipes", candidate.candidate_id, publisher_ref="subnet:publisher", mode="prerelease"
        )


def test_unknown_channel_move_and_retirement_reconcile_without_second_write(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    first, first_plan = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.publish_trial("app_recipes", first.candidate_id, publisher_ref="subnet:publisher", mode="link_only")
    remote.fail_after_channel_once = True
    with pytest.raises(DistributionOutcomeUnknown, match="stable channel"):
        distribution.promote_stable(
            "app_recipes", first.candidate_id, publisher_ref="subnet:publisher", expected_stable_digest=None
        )
    writes = remote.channel_writes
    distribution.reconcile(first.candidate_id)
    distribution.promote_stable(
        "app_recipes", first.candidate_id, publisher_ref="subnet:publisher", expected_stable_digest=None
    )
    assert remote.channel_writes == writes

    second, _ = _accepted_candidate(
        tmp_path,
        version="1.1.0",
        base=first_plan,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.publish_trial(
        "app_recipes", second.candidate_id, publisher_ref="subnet:publisher", mode="prerelease"
    )
    remote.fail_after_clear_once = True
    with pytest.raises(DistributionOutcomeUnknown, match="retirement"):
        distribution.promote_stable(
            "app_recipes",
            second.candidate_id,
            publisher_ref="subnet:publisher",
            expected_stable_digest=first.release_digest,
        )
    writes = remote.channel_writes
    distribution.reconcile(second.candidate_id)
    promoted = distribution.promote_stable(
        "app_recipes",
        second.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=first.release_digest,
    )
    replay = distribution.promote_stable(
        "app_recipes",
        second.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=first.release_digest,
    )
    assert promoted["release"]["release_digest"] == second.release_digest
    assert replay["operation"]["stable_promotion"]["status"] == "completed"
    assert remote.channel_writes == writes


def test_addressed_reports_are_validated_before_remote_publication(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    candidate, _ = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    distribution.addressed_report_validator = lambda *_args: (_ for _ in ()).throw(
        ValueError("report is not accepted")
    )
    distribution.release_announcer = lambda *_args: []

    with pytest.raises(ApplicationDistributionError, match="failed preflight"):
        distribution.publish_trial(
            "app_recipes",
            candidate.candidate_id,
            publisher_ref="subnet:publisher",
            mode="link_only",
            addresses_report_ids=("report.unknown",),
        )

    assert remote.upload_writes == 0
    with pytest.raises(FileNotFoundError):
        distribution.applications.store.get_release(
            "app_recipes", candidate.release_digest
        )


def test_addressed_report_announcements_follow_trial_and_stable(tmp_path: Path) -> None:
    distribution, candidates, releases, packages, _, admission = _service(tmp_path)
    candidate, _ = _accepted_candidate(
        tmp_path,
        version="1.0.0",
        base=None,
        candidates=candidates,
        releases=releases,
        packages=packages,
        admission=admission,
    )
    validations: list[tuple[str, str, tuple[str, ...]]] = []
    announcements: list[tuple[str, str]] = []

    def validate(application_id, release_digest, report_ids):
        validations.append((application_id, release_digest, report_ids))
        return {"ok": True, "validated_report_ids": list(report_ids)}

    def announce(application_id, release_digest):
        announcements.append((application_id, release_digest))
        return [{"event": {"status": "published", "release_digest": release_digest}}]

    distribution.addressed_report_validator = validate
    distribution.release_announcer = announce
    trial = distribution.publish_trial(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
        mode="link_only",
        addresses_report_ids=("report.1",),
    )
    stable = distribution.promote_stable(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=None,
    )
    replay = distribution.promote_stable(
        "app_recipes",
        candidate.candidate_id,
        publisher_ref="subnet:publisher",
        expected_stable_digest=None,
    )

    assert trial["report_announcement"]["status"] == "completed"
    assert stable["report_announcement"]["status"] == "completed"
    assert replay["report_announcement"]["status"] == "completed"
    assert len(validations) == 2
    assert announcements == [
        ("app_recipes", candidate.release_digest),
        ("app_recipes", candidate.release_digest),
    ]


@pytest.mark.parametrize('fault', ['unavailable', 'missing_owner', 'wrong_release', 'missing_bundle'])
def test_failed_beta_catalog_cannot_move_channel_or_announce(tmp_path, fault):
    distribution, candidates, releases, packages, remote, admission = _service(tmp_path)
    first, first_plan = _accepted_candidate(tmp_path, version='1.0.0', base=None,
        candidates=candidates, releases=releases, packages=packages, admission=admission)
    distribution.publish_trial('app_recipes', first.candidate_id, publisher_ref='subnet:publisher', mode='link_only')
    distribution.promote_stable('app_recipes', first.candidate_id, publisher_ref='subnet:publisher', expected_stable_digest=None)
    candidate, plan = _accepted_candidate(tmp_path, version='1.1.0', base=first_plan,
        candidates=candidates, releases=releases, packages=packages, admission=admission)
    previous_writes = remote.channel_writes
    announcements = []
    distribution.release_announcer = lambda *args: announcements.append(args)
    def prepare(application_id, release_digest, **kwargs):
        assert remote.get_release('recipes', release_digest) == plan
        assert kwargs['release_notes'] == 'Bound Beta notes'
        if fault == 'unavailable':
            raise TimeoutError('catalog transport interrupted')
        receipt = _sealed_catalog(application_id, release_digest, **kwargs)
        if fault == 'wrong_release':
            receipt['application_catalog_publication']['release_digest'] = first.release_digest
        else:
            receipt.pop('default_distribution')
        return receipt
    distribution.prepare_prerelease_catalog = None if fault == 'missing_owner' else prepare
    with pytest.raises((ApplicationDistributionError, TimeoutError)):
        distribution.publish_trial('app_recipes', candidate.candidate_id, publisher_ref='subnet:publisher',
            mode='prerelease', expected_prerelease_digest=None, release_notes='Bound Beta notes')
    assert remote.channel_writes == previous_writes and not announcements
    assert remote.get_channel('recipes', 'stable').release_digest == first.release_digest
    with pytest.raises(FileNotFoundError):
        remote.get_channel('recipes', 'prerelease')
    assert not distribution.applications.store.get_channels('app_recipes')['channels'].get('prerelease')
    # Reconciliation retries the same immutable Candidate after preparation succeeds.
    distribution.prepare_prerelease_catalog = _sealed_catalog
    distribution.reconcile(candidate.candidate_id)
    result = distribution.publish_trial('app_recipes', candidate.candidate_id, publisher_ref='subnet:publisher',
        mode='prerelease', expected_prerelease_digest=None, release_notes='Bound Beta notes')
    assert result['channel']['pointer']['release_digest'] == candidate.release_digest
    assert result['operation']['prerelease_catalog']['status'] == 'completed'
