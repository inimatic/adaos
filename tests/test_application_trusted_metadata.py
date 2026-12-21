from __future__ import annotations

import json
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from adaos.domain.application import Application, ApplicationRelease
from adaos.domain.artifact_release import ArtifactPackageRef, ArtifactSourceRef, ProjectRelease
from adaos.services.applications import (
    MetadataSigner,
    TrustedMetadataAuthority,
    TrustedMetadataClient,
    TrustedMetadataError,
)
from adaos.services.artifact_pipeline.channels import ChannelPointer


NOW = datetime(2026, 9, 5, 12, 0, tzinfo=timezone.utc)
PACKAGE_DIGEST = "sha256:" + "a" * 64
ATTESTATION_DIGEST = "sha256:" + "b" * 64


def _records() -> tuple[Application, ApplicationRelease]:
    source = ArtifactSourceRef(
        forge="adaos-root",
        repository="publisher/applications",
        revision="1" * 40,
    )
    package = ArtifactPackageRef(
        kind="scenario",
        artifact_id="recipes",
        version="1.0.0",
        digest=PACKAGE_DIGEST,
        manifest_digest="sha256:" + "c" * 64,
        source_ref=source,
    )
    project_release = ProjectRelease(
        project_id="recipes",
        version="1.0.0",
        source_ref=source,
        components=(package,),
        validation_evidence=({"status": "passed"},),
    ).seal()
    application = Application(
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
            "release_key_fingerprint": "sha256:" + "d" * 64,
            "home_zone": "zone-a",
            "trust_relation": "trusted",
        },
    )
    release = ApplicationRelease(
        application_id=application.application_id,
        publisher_ref=application.publisher_ref,
        project_release=project_release,
        accepted_candidate_id="candidate-1",
        acceptance_evidence=({"status": "accepted"},),
        provenance_refs=(ATTESTATION_DIGEST,),
        lifecycle="trial",
    )
    return application, release


def _authority(tmp_path: Path, *, publisher_ref: str | None = None) -> TrustedMetadataAuthority:
    return TrustedMetadataAuthority(
        tmp_path / "metadata",
        signers={role: MetadataSigner.generate(role) for role in ("root", "targets", "snapshot", "freshness")},
        publisher_ref=publisher_ref,
    )


def test_root_catalog_subscription_requires_previously_pinned_publisher_and_refreshes_exact_input(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import federated_catalog_sync as delivery
    from adaos.services.applications.trusted_metadata_delta import build_catalog_delta

    publisher_ref = "subnet:publisher"
    publisher = _authority(tmp_path / "producer", publisher_ref=publisher_ref)
    pin = publisher.signers["root"].key_id
    target = _target_with_confirmed_stable(publisher)
    bundle = publisher.publish((target,))
    previous = None
    calls = []

    class Root:
        def get_application_catalog_bundle(self, origin, *, accepted_digest=None, allow_delta=False):
            assert origin == "publisher"
            calls.append((accepted_digest, allow_delta))
            if accepted_digest == canonical_payload_digest(bundle):
                return None
            if allow_delta and previous and accepted_digest == canonical_payload_digest(previous):
                return canonical_json_bytes(build_catalog_delta(previous, bundle))
            return canonical_json_bytes(bundle)

    monkeypatch.setattr(delivery, "_hub_root", lambda _: Root())
    state = tmp_path / "receiver"
    ctx = SimpleNamespace(config=SimpleNamespace(role="hub"), paths=SimpleNamespace(state_dir=lambda: state))
    federation = ApplicationRegistryProjection(state).federation
    wrong = delivery.RootCatalogSource(publisher_ref, "sha256:" + "f" * 64)
    with pytest.raises(TrustedMetadataError, match="pinned root key"):
        delivery.follow_root_catalog(ctx, wrong)
    assert calls[-1] == (None, False)
    source = delivery.RootCatalogSource(publisher_ref, pin)
    diagnostic = delivery.follow_root_catalog(ctx, source)
    assert diagnostic["status"] == "current" and diagnostic["delivery"] == "following"
    initial = canonical_payload_digest(bundle)
    asyncio.run(delivery.refresh_followed_catalogs(ctx))
    assert calls[-1] == (initial, True)
    previous = bundle
    bundle = publisher.publish(())
    asyncio.run(delivery.refresh_followed_catalogs(ctx))
    assert calls[-1] == (initial, True)
    assert federation.catalog_diagnostics(pin)["accepted_bundle_digest"] == canonical_payload_digest(bundle)
    assert federation.observe_release(pin, target["application_id"], target["release_digest"])["state"] == "not_observed"

    # Keep the canonical trust head while simulating loss of its local delta input.
    for path in federation._catalog_input_slots(federation.metadata_client(pin, publisher_ref=publisher_ref)):
        path.unlink(missing_ok=True)
    previous = bundle
    bundle = publisher.publish((target,))
    asyncio.run(delivery.refresh_followed_catalogs(ctx))
    assert calls[-2:] == [(canonical_payload_digest(previous), True), (None, False)]
    assert federation.catalog_diagnostics(pin)["accepted_bundle_digest"] == canonical_payload_digest(bundle)
    assert federation.observe_release(pin, target["application_id"], target["release_digest"])["state"] == "current"

    assert delivery.unfollow_root_catalog(ctx, source)["status"] == "unfollowed"
    received = len(calls)
    asyncio.run(delivery.refresh_followed_catalogs(ctx))
    assert len(calls) == received


def _target(authority: TrustedMetadataAuthority, *, status: str = "active"):
    application, release = _records()
    return authority.release_target(
        application,
        release,
        channels=("stable",),
        package_sizes={PACKAGE_DIGEST: 4096},
        attestation_set_digest=ATTESTATION_DIGEST,
        status=status,
    )


def _target_with_confirmed_stable(authority: TrustedMetadataAuthority):
    target = _target(authority)
    _, release = _records()
    project = release.project_release
    target["channel_pointers"] = [ChannelPointer(
        project_id=project.project_id, channel="stable", release=f"{project.project_id}@{project.version}",
        release_digest=release.release_digest, source_revision=project.source_ref.revision, updated_at=NOW.isoformat(),
    ).to_dict()]
    return target


def _permission_disclosure():
    return {
        "profile_digest": "sha256:" + "2" * 64,
        "role_set_digest": "sha256:" + "3" * 64,
        "required_permissions": {"ids": ["workspace.read"], "count": 1},
        "optional_permissions": {"ids": ["network.connect"], "count": 1},
        "application_roles": {"ids": ["editor", "viewer"], "count": 2},
        "sensitive_role_count": 1,
        "privacy_labels": {"collected": True, "linked_to_user": False, "sent_off_device": True, "tracking": False},
    }


def _component_disclosure():
    return {"items": [{
        "component_ref": "scenario:recipes", "package_digest": PACKAGE_DIGEST,
        "exposure": "application", "lifecycle": "bound",
    }], "count": 1}


def test_public_component_summary_uses_bounded_explicit_application_members():
    from dataclasses import replace

    from adaos.ports.resource_registry import MAX_REGISTRY_PAGE_ITEMS
    from adaos.services.applications.federated_components import public_component_summary, valid_public_component_summary
    from test_application_registry_navigation import application, release

    refs = tuple(f"skill:feature-{index:03}" for index in range(MAX_REGISTRY_PAGE_ITEMS + 1))
    base = release(application(), supporting=(*refs, "skill:private", "skill:advanced"))
    composition = base.project_release.composition_lock
    members = tuple(
        replace(member, exposure="project_only") if member.ref == "skill:private"
        else replace(member, exposure="advanced") if member.ref == "skill:advanced"
        else replace(member, lifecycle="shared")
        for member in composition.members
    )
    project = replace(base.project_release, composition_lock=replace(composition, members=members), release_digest=None)
    summary = public_component_summary(replace(base, project_release=project))
    assert valid_public_component_summary(summary)
    assert summary["count"] == len(refs) + 1
    assert [item["component_ref"] for item in summary["items"]] == [
        "scenario:editor", *refs[:MAX_REGISTRY_PAGE_ITEMS - 1],
    ]
    assert all(item["lifecycle"] == "shared" for item in summary["items"])
    assert all(set(item) == {"component_ref", "package_digest", "exposure", "lifecycle"} for item in summary["items"])
    assert public_component_summary(_records()[1]) is None


def test_signed_public_components_agree_with_the_release_package_addresses(tmp_path, monkeypatch):
    from adaos.services.applications import trusted_metadata

    authority = _authority(tmp_path / "publisher", publisher_ref="subnet:publisher")
    client = _client(tmp_path, authority)
    summary = _component_disclosure()
    target = _target_with_confirmed_stable(authority) | {"component_summary": summary}
    accepted = client.verify_catalog(authority.publish((target,), now=NOW), now=NOW)
    assert accepted.targets[0]["component_summary"] == summary

    private = dict(_target(authority), visibility="private", component_summary=summary)
    wrong_package = dict(target, component_summary={"items": [
        dict(summary["items"][0], package_digest="sha256:" + "f" * 64),
    ], "count": 1})
    for rejected in (private, wrong_package):
        with pytest.raises(TrustedMetadataError, match="public component summary"):
            authority.publish((rejected,), now=NOW)

    with monkeypatch.context() as signer:
        signer.setattr(trusted_metadata, "_validate_public_component_summaries", lambda *_: None)
        bundle = authority.publish((wrong_package,), now=NOW)
    with pytest.raises(TrustedMetadataError, match="public component summary"):
        client.verify_catalog(bundle, now=NOW)
    assert client.accepted_bundle_digest() == accepted.bundle_digest


def test_public_permission_summary_is_bounded_and_exposes_only_fixed_fields() -> None:
    from dataclasses import replace

    from adaos.domain.application_access import ApplicationPermissionProfile, PermissionDeclaration
    from adaos.ports.resource_registry import MAX_REGISTRY_PAGE_ITEMS
    from adaos.services.applications.federated_permission_profile import (
        public_permission_profile_summary, valid_public_permission_profile_summary,
    )
    from test_application_registry_navigation import application, release

    base = release(application())
    profile = ApplicationPermissionProfile(
        required=tuple(PermissionDeclaration(f"feature.read-{index:03}", "Fixture confidential purpose")
                       for index in range(MAX_REGISTRY_PAGE_ITEMS + 1)),
        privacy_labels={"collected": ["fixture-account-name"], "raw_endpoint": "https://private.example/service"},
    )
    composition = replace(base.project_release.composition_lock, permission_profile=profile.to_dict())
    project = replace(base.project_release, composition_lock=composition, permissions=profile.flat_permissions,
                      release_digest=None)
    current = replace(base, project_release=project, permission_profile=None)
    summary = public_permission_profile_summary(current)
    assert valid_public_permission_profile_summary(summary)
    assert summary["profile_digest"] == profile.digest
    assert summary["required_permissions"] == {
        "count": MAX_REGISTRY_PAGE_ITEMS + 1,
        "ids": list(profile.flat_permissions[:MAX_REGISTRY_PAGE_ITEMS]),
    }
    assert summary["privacy_labels"] == {
        "collected": True, "linked_to_user": False, "sent_off_device": False, "tracking": False,
    }
    text = json.dumps(summary)
    assert all(value not in text for value in ("Fixture confidential purpose", "fixture-account-name", "private.example"))
    assert public_permission_profile_summary(base) is None
    assert public_permission_profile_summary(replace(current, permission_profile=replace(profile, privacy_labels={}))) is None
    old_lock = replace(composition, permission_profile={"schema": "unsupported-legacy-declaration"})
    old_project = replace(project, composition_lock=old_lock, release_digest=None)
    assert public_permission_profile_summary(replace(current, project_release=old_project)) is None


def test_signed_permission_summary_is_public_bounded_and_verified_before_trust_head(tmp_path, monkeypatch):
    from adaos.services.applications import trusted_metadata

    authority = _authority(tmp_path / "publisher", publisher_ref="subnet:publisher")
    client = _client(tmp_path, authority)
    summary = _permission_disclosure()
    target = _target_with_confirmed_stable(authority) | {"permission_profile_summary": summary}
    first = authority.publish((target,), now=NOW)
    observed = client.verify_catalog(first, now=NOW)
    assert observed.targets[0]["permission_profile_summary"] == summary

    private = _target(authority) | {"visibility": "private", "permission_profile_summary": summary}
    with pytest.raises(TrustedMetadataError, match="public permission profile summary"):
        authority.publish((private,), now=NOW)
    unscoped = _authority(tmp_path / "unscoped")
    unscoped_target = _target(unscoped) | {"permission_profile_summary": summary}
    with pytest.raises(TrustedMetadataError, match="public permission profile summary"):
        unscoped.publish((unscoped_target,), now=NOW)
    invalid = dict(target, permission_profile_summary={**summary, "privacy_labels": {
        **summary["privacy_labels"], "private_account": "not-for-the-receiver",
    }})
    with pytest.raises(TrustedMetadataError, match="public permission profile summary"):
        authority.publish((invalid,), now=NOW)
    with monkeypatch.context() as signer:
        signer.setattr(trusted_metadata, "_validate_public_permission_summaries", lambda *_: None)
        bundle = authority.publish((invalid,), now=NOW)
    with pytest.raises(TrustedMetadataError, match="public permission profile summary"):
        client.verify_catalog(bundle, now=NOW)
    assert client.accepted_bundle_digest() == observed.bundle_digest


def _client(tmp_path: Path, authority: TrustedMetadataAuthority) -> TrustedMetadataClient:
    return TrustedMetadataClient(
        tmp_path / "client" / "trusted-metadata.json",
        pinned_root_key_id=authority.signers["root"].key_id,
    )


def _verify(client: TrustedMetadataClient, bundle, *, now: datetime = NOW):
    _, release = _records()
    return client.verify_release(
        bundle,
        application_id="app_recipes",
        publisher_ref="subnet:publisher",
        release_digest=release.release_digest,
        observed_packages={PACKAGE_DIGEST: 4096},
        now=now,
    )


def test_publisher_scoped_metadata_keeps_its_identity_across_rotation(tmp_path: Path):
    roles = ("root", "targets", "snapshot", "freshness")
    publisher = "subnet:publisher"
    authority = TrustedMetadataAuthority(tmp_path / "metadata", publisher_ref=publisher,
        signers={role: MetadataSigner.generate(role) for role in roles})
    target = _target(authority)
    first = authority.publish([target], now=NOW)
    pin = authority.signers["root"].key_id
    client = TrustedMetadataClient(tmp_path / "accepted.json", pinned_root_key_id=pin, pinned_publisher_ref=publisher)
    accepted = client.verify_catalog(first, now=NOW)
    assert first["root"]["signed"]["publisher_ref"] == publisher and accepted.targets == (target,)

    other = TrustedMetadataClient(tmp_path / "wrong-publisher.json", pinned_root_key_id=pin, pinned_publisher_ref="subnet:other")
    with pytest.raises(TrustedMetadataError, match="pinned publisher scope"):
        other.verify_catalog(first, now=NOW)
    assert other.accepted_bundle_digest() is None
    with pytest.raises(TrustedMetadataError, match="target belongs to another publisher"):
        authority.publish([{**target, "publisher_ref": "subnet:other"}], now=NOW + timedelta(minutes=1))
    assert authority.current() == first

    rotated_at = NOW + timedelta(minutes=2)
    authority.rotate_keys({role: MetadataSigner.generate(role) for role in roles}, now=rotated_at)
    next_bundle = authority.publish([target], now=rotated_at)
    assert next_bundle["root"]["signed"]["publisher_ref"] == publisher
    assert client.verify_catalog(next_bundle, now=rotated_at).targets == (target,)


def test_signed_metadata_bundle_verifies_and_rejects_rollback_and_mix(tmp_path: Path) -> None:
    authority = _authority(tmp_path)
    client = _client(tmp_path, authority)
    first = authority.publish((_target(authority),), now=NOW)
    second = authority.publish((_target(authority),), now=NOW + timedelta(minutes=1))

    assert _verify(client, first)["status"] == "verified"
    assert _verify(client, second, now=NOW + timedelta(minutes=1))["versions"]["targets"] == 2
    with pytest.raises(TrustedMetadataError, match="rollback"):
        _verify(client, first, now=NOW + timedelta(minutes=2))

    mixed = dict(second)
    mixed["targets"] = first["targets"]
    with pytest.raises(TrustedMetadataError, match="rollback|mix-and-match"):
        _verify(client, mixed, now=NOW + timedelta(minutes=2))


@pytest.mark.parametrize("legacy_state", [False, True])
def test_same_version_cannot_replace_the_committed_roles(tmp_path: Path, legacy_state: bool) -> None:
    authority = _authority(tmp_path)
    client = _client(tmp_path, authority)
    first = authority.publish((_target(authority),), now=NOW)
    _verify(client, first)

    if legacy_state:
        persisted = client._state()
        persisted.pop("role_digests", None)
        client.state_path.write_text(json.dumps(persisted), encoding="utf-8")

    alternate = TrustedMetadataAuthority(tmp_path / "alternate", signers=authority.signers)
    changed = alternate.publish(({**_target(authority), "channels": ["beta"]},), now=NOW)
    previous = client.state_path.read_bytes()
    with pytest.raises(TrustedMetadataError, match="version .*different content|accepted bundle"):
        _verify(client, changed)
    assert client.state_path.read_bytes() == previous

    assert _verify(client, first)["target"]["channels"] == ["stable"]
    assert set(client._state()["role_digests"]) == {"root", "targets", "snapshot", "freshness"}


def test_rejected_release_cannot_hide_a_newer_authoritative_generation(tmp_path: Path) -> None:
    authority = _authority(tmp_path)
    client = _client(tmp_path, authority)
    first = authority.publish((_target(authority),), now=NOW)
    _verify(client, first)

    next_time = NOW + timedelta(minutes=1)
    yanked = authority.publish((_target(authority, status="yanked"),), now=next_time)
    with pytest.raises(TrustedMetadataError, match="yanked"):
        _verify(client, yanked, now=next_time)
    with pytest.raises(TrustedMetadataError, match="rollback"):
        _verify(client, first, now=next_time)


def test_metadata_rejects_wrong_publisher_size_yank_revocation_and_disable(tmp_path: Path) -> None:
    authority = _authority(tmp_path)
    application, release = _records()
    active = authority.publish((_target(authority),), now=NOW)

    with pytest.raises(TrustedMetadataError, match="publisher"):
        TrustedMetadataClient(
            tmp_path / "unknown.json", pinned_root_key_id=authority.signers["root"].key_id
        ).verify_release(
            active,
            application_id=application.application_id,
            publisher_ref="subnet:unknown",
            release_digest=release.release_digest,
            observed_packages={PACKAGE_DIGEST: 4096},
            now=NOW,
        )
    with pytest.raises(TrustedMetadataError, match="size/digest"):
        _client(tmp_path / "size", authority).verify_release(
            active,
            application_id=application.application_id,
            publisher_ref=application.publisher_ref,
            release_digest=release.release_digest,
            observed_packages={PACKAGE_DIGEST: 4095},
            now=NOW,
        )

    yanked = authority.publish((_target(authority, status="yanked"),), now=NOW + timedelta(minutes=1))
    with pytest.raises(TrustedMetadataError, match="yanked"):
        _client(tmp_path / "yanked", authority).verify_release(
            yanked,
            application_id=application.application_id,
            publisher_ref=application.publisher_ref,
            release_digest=release.release_digest,
            observed_packages={PACKAGE_DIGEST: 4096},
            now=NOW + timedelta(minutes=1),
        )
    revoked = authority.publish(
        (_target(authority),),
        now=NOW + timedelta(minutes=2),
        revoked_publisher_keys=(application.publisher["release_key_fingerprint"],),
    )
    with pytest.raises(TrustedMetadataError, match="revoked"):
        _client(tmp_path / "revoked", authority).verify_release(
            revoked,
            application_id=application.application_id,
            publisher_ref=application.publisher_ref,
            release_digest=release.release_digest,
            observed_packages={PACKAGE_DIGEST: 4096},
            now=NOW + timedelta(minutes=2),
        )
    disabled = authority.publish(
        (_target(authority),),
        now=NOW + timedelta(minutes=3),
        emergency_disabled_applications=(application.application_id,),
    )
    with pytest.raises(TrustedMetadataError, match="disabled"):
        _client(tmp_path / "disabled", authority).verify_release(
            disabled,
            application_id=application.application_id,
            publisher_ref=application.publisher_ref,
            release_digest=release.release_digest,
            observed_packages={PACKAGE_DIGEST: 4096},
            now=NOW + timedelta(minutes=3),
        )


def test_stale_metadata_allows_existing_runtime_only(tmp_path: Path) -> None:
    authority = _authority(tmp_path)
    bundle = authority.publish((_target(authority),), now=NOW, freshness_hours=1)
    application, release = _records()
    stale_time = NOW + timedelta(hours=3)
    client = _client(tmp_path, authority)

    with pytest.raises(TrustedMetadataError, match="stale"):
        client.verify_release(
            bundle,
            application_id=application.application_id,
            publisher_ref=application.publisher_ref,
            release_digest=release.release_digest,
            observed_packages={PACKAGE_DIGEST: 4096},
            now=stale_time,
        )
    result = client.verify_release(
        bundle,
        application_id=application.application_id,
        publisher_ref=application.publisher_ref,
        release_digest=release.release_digest,
        observed_packages={PACKAGE_DIGEST: 4096},
        now=stale_time,
        allow_stale_installed=True,
    )
    assert result["status"] == "stale_metadata_installed_only"
    assert "freshness" in result["expired_roles"]


def test_root_and_online_role_rotation_requires_old_and_new_trust(tmp_path: Path) -> None:
    authority = _authority(tmp_path)
    client = _client(tmp_path, authority)
    first = authority.publish((_target(authority),), now=NOW)
    _verify(client, first)
    replacement = {
        role: MetadataSigner.generate(role)
        for role in ("root", "targets", "snapshot", "freshness")
    }
    pending = authority.rotate_keys(replacement, now=NOW + timedelta(minutes=1))
    assert len(pending["signatures"]) == 2
    rotated = authority.publish((_target(authority),), now=NOW + timedelta(minutes=2))

    verified = _verify(client, rotated, now=NOW + timedelta(minutes=2))

    assert verified["versions"]["root"] == 2
    assert client._state()["trusted_root"]["signed"]["roles"]["root"]["key_ids"] == [
        replacement["root"].key_id
    ]


def test_federated_catalog_keeps_only_signed_public_release_facts(tmp_path: Path) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore

    authority = _authority(tmp_path)
    root = authority.signers["root"].key_id
    public = {**_target(authority), "private_detail": "synthetic private endpoint and token"}
    private = {**public, "application_id": "subscriber_recipes", "visibility": "link"}
    bundle = authority.publish((public, private), now=NOW, freshness_hours=1)
    state = tmp_path / "receiving-core"
    registry = ApplicationRegistryProjection(state)

    assert registry.federation.import_catalog(root, bundle, now=NOW) == 1
    value = registry.federation.observe_release(root, public["application_id"], public["release_digest"], now=NOW)
    assert value["state"] == "current" and value["origin_ref"] == public["publisher_ref"]
    assert value["authority_ref"] == f"metadata-root:{root}"
    assert value["release"] == {
        key: public[key] for key in ("application_id", "publisher_ref", "release_digest", "version", "status")
    } | {"declared_channels": ["stable"]}
    assert registry.federation.observe_release(
        root, private["application_id"], private["release_digest"], now=NOW,
    ) == {"state": "not_observed"}
    assert registry.federation.observe_release(
        root, public["application_id"], public["release_digest"], now=NOW + timedelta(hours=1),
    ) == {"state": "stale"}
    assert registry.federation.observe_release(
        root, private["application_id"], private["release_digest"], now=NOW + timedelta(hours=1),
    ) == {"state": "stale", "reason_code": "federated_catalog_expired"}
    assert registry.federation.import_catalog(root, bundle, now=NOW + timedelta(minutes=5)) == 1
    assert registry.federation.observe_release(
        root, public["application_id"], public["release_digest"], now=NOW + timedelta(minutes=5),
    ) == value
    with pytest.raises(FileNotFoundError):
        ApplicationStore(state).get_application(public["application_id"])


def test_signed_role_impacts_use_the_same_trust_cut_and_keep_the_original_release_fact(tmp_path: Path):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    authority = _authority(tmp_path / "publisher", publisher_ref="subnet:publisher")
    root = authority.signers["root"].key_id
    profile = _permission_disclosure()
    impact = {
        "role_set_digest": profile["role_set_digest"], "count": 2, "items": [
            {"role_id": "editor", "sensitive": True, "assignable_to": ["owner"], "grant_count": 2,
             "required_permission_count": 1, "optional_permission_count": 1},
            {"role_id": "viewer", "sensitive": False, "assignable_to": ["guest", "member"], "grant_count": 1,
             "required_permission_count": 1, "optional_permission_count": 0},
        ],
    }
    target = _target_with_confirmed_stable(authority) | {
        "permission_profile_summary": profile, "role_impact_summary": impact,
    }
    with pytest.raises(TrustedMetadataError, match="public role impact summary"):
        authority.publish((target | {"role_impact_summary": impact | {"role_set_digest": ATTESTATION_DIGEST}},), now=NOW)
    with pytest.raises(TrustedMetadataError, match="public role impact summary"):
        authority.publish((target | {"role_impact_summary": impact | {"items": [
            impact["items"][0] | {"optional_permission_count": 2}, impact["items"][1],
        ]}},), now=NOW)
    registry = ApplicationRegistryProjection(tmp_path / "receiver")
    federation = registry.federation
    bundle = authority.publish((target,), now=NOW)
    address = (root, target["application_id"], target["release_digest"])
    assert federation.import_catalog(root, bundle, now=NOW, publisher_ref="subnet:publisher") == 1
    assert federation.observe_release(*address, now=NOW)["release"]["role_impact_summary"] == impact
    with registry.navigation._write() as con:
        rows = con.execute("SELECT fact_family,payload_json FROM federated_application_fact").fetchall()
        stored = {row["fact_family"]: json.loads(row["payload_json"]) for row in rows}
        assert stored["application_role_impact"] == impact
        assert "role_impact_summary" not in stored["application_release"]
        con.execute("DELETE FROM federated_application_fact WHERE fact_family='application_role_impact'")
    assert "role_impact_summary" not in federation.observe_release(*address, now=NOW)["release"]
    assert federation.import_catalog(root, bundle, now=NOW, publisher_ref="subnet:publisher") == 1
    assert federation.observe_release(*address, now=NOW)["release"]["role_impact_summary"] == impact
    assert federation.catalog_diagnostics(root, now=NOW)["projected_public_release_count"] == 1

    later = NOW + timedelta(minutes=5)
    previous_format = authority.publish(({key: value for key, value in target.items() if key != "role_impact_summary"},),
                                        now=later)
    assert federation.import_catalog(root, previous_format, now=later, publisher_ref="subnet:publisher") == 1
    assert "role_impact_summary" not in federation.observe_release(*address, now=later)["release"]


def test_invalid_confirmed_channel_cannot_advance_receiver_trust(tmp_path, monkeypatch):
    from adaos.services.applications import trusted_metadata

    authority = _authority(tmp_path, publisher_ref="subnet:publisher")
    client = _client(tmp_path, authority)
    current = _target_with_confirmed_stable(authority)
    accepted = client.verify_catalog(authority.publish((current,), now=NOW), now=NOW)
    wrong_digest = "sha256:" + "e" * 64
    duplicate = current | {"release_digest": wrong_digest, "channel_pointers": [
        current["channel_pointers"][0] | {"release_digest": wrong_digest},
    ]}
    with pytest.raises(TrustedMetadataError, match="multiple pointers"):
        authority.publish((current, duplicate), now=NOW)
    invalid = current | {"channel_pointers": [
        current["channel_pointers"][0] | {"release_digest": wrong_digest},
    ]}
    with pytest.raises(TrustedMetadataError, match="differs from the signed release"):
        authority.publish((invalid,), now=NOW)
    with monkeypatch.context() as signer:
        signer.setattr(trusted_metadata, "_confirmed_channel_pointers", lambda *_: {})
        inconsistent = authority.publish((invalid,), now=NOW)
    with pytest.raises(TrustedMetadataError, match="differs from the signed release"):
        client.verify_catalog(inconsistent, now=NOW)
    assert client.accepted_bundle_digest() == accepted.bundle_digest


def test_federated_projection_cannot_outlive_the_receiving_cores_trust_cut(tmp_path: Path) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    authority = _authority(tmp_path)
    root = authority.signers["root"].key_id
    registry = ApplicationRegistryProjection(tmp_path / "receiver")
    federation = registry.federation
    public = _target(authority)
    first = authority.publish((public,), now=NOW)
    assert federation.import_catalog(root, first, now=NOW) == 1
    later = NOW + timedelta(minutes=1)
    removed = authority.publish(({**public, "status": "yanked"},), now=later)
    with pytest.raises(TrustedMetadataError, match="yanked"):
        _verify(federation.metadata_client(root), removed, now=later)
    assert federation.observe_release(root, public["application_id"], public["release_digest"], now=later) == {
        "state": "pending",
    }
    with pytest.raises(TrustedMetadataError, match="accepted signed Application catalog input is unavailable"):
        federation.repair_catalog(root, now=later)
    with pytest.raises(TrustedMetadataError, match="rollback"):
        federation.import_catalog(root, first, now=later)
    with closing(registry._connect()) as con, con:
        con.execute("""CREATE TRIGGER reject_refresh BEFORE INSERT ON federated_application_fact
                       BEGIN SELECT RAISE(ABORT, 'fixture projection write failure'); END""")
    with pytest.raises(NavigationProjectionUnavailable, match="registry_write_failed"):
        federation.import_catalog(root, removed, now=later)
    assert federation.observe_release(root, public["application_id"], public["release_digest"], now=later) == {
        "state": "pending",
    }
    with closing(registry._connect()) as con, con:
        con.execute("DROP TRIGGER reject_refresh")
    accepted_digest = federation.metadata_client(root).accepted_bundle_digest()
    assert federation.repair_catalog(root, now=later) == (accepted_digest, 1)
    withdrawn = federation.observe_release(root, public["application_id"], public["release_digest"], now=later)
    assert withdrawn["state"] == "current" and withdrawn["release"]["status"] == "yanked"


def test_federated_public_facts_require_the_pinned_root_and_an_unambiguous_target(tmp_path: Path) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    authority = _authority(tmp_path)
    root = authority.signers["root"].key_id
    foreign = TrustedMetadataAuthority(tmp_path / "foreign")
    public = _target(authority)
    federation = ApplicationRegistryProjection(tmp_path / "receiver").federation
    with pytest.raises(TrustedMetadataError, match="pinned root key"):
        federation.import_catalog(root, foreign.publish((public,), now=NOW), now=NOW)
    assert federation.import_catalog(root, authority.publish((public,), now=NOW), now=NOW) == 1
    accepted = federation.catalog_diagnostics(root, now=NOW)
    with pytest.raises(TrustedMetadataError, match="ambiguous"):
        federation.import_catalog(root, authority.publish((public, {**public, "visibility": "private"}), now=NOW), now=NOW)
    assert federation.catalog_diagnostics(root, now=NOW) == accepted
    observed = federation.observe_release(root, public["application_id"], public["release_digest"], now=NOW)
    assert observed["state"] == "current"
    assert observed["bundle_digest"] == accepted["accepted_bundle_digest"]


def test_catalog_delta_requires_exact_retained_base_and_authentic_reconstruction(tmp_path: Path) -> None:
    from adaos.domain.artifact_release import canonical_json_bytes, canonical_payload_digest
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.trusted_metadata_delta import CatalogDeltaBaseUnavailable, build_catalog_delta, expand_catalog_delta

    authority = _authority(tmp_path)
    origin = authority.signers["root"].key_id
    public = _target(authority)
    targets = [{**public, "application_id": f"app_{number:04d}"} for number in range(256)]
    before = authority.publish(targets, now=NOW)
    later = NOW + timedelta(minutes=1)
    after = authority.publish([{**targets[0], "status": "yanked"}, *targets[2:]], now=later)
    delta = build_catalog_delta(before, after)
    assert canonical_json_bytes(expand_catalog_delta(before, delta)) == canonical_json_bytes(after)
    assert len(canonical_json_bytes(delta)) < len(canonical_json_bytes(after)) // 20
    receiver = ApplicationRegistryProjection(tmp_path / "receiver").federation
    with pytest.raises(CatalogDeltaBaseUnavailable):
        receiver.import_catalog_exchange(origin, delta, now=later)
    assert receiver.import_catalog_exchange(origin, before, now=NOW) == (canonical_payload_digest(before), 256)

    new_freshness = {**after["freshness"], "signed": {**after["freshness"]["signed"], "expires_at": "2099-01-01T00:00:00Z"}}
    tampered = build_catalog_delta(before, {**after, "freshness": new_freshness})
    with pytest.raises(TrustedMetadataError, match="freshness metadata signature"):
        receiver.import_catalog_exchange(origin, tampered, now=later)
    assert receiver.catalog_diagnostics(origin, now=later)["accepted_bundle_digest"] == canonical_payload_digest(before)

    accepted = canonical_payload_digest(after)
    assert receiver.import_catalog_exchange(origin, delta, now=later) == (accepted, 255)
    assert receiver.import_catalog_exchange(origin, delta, now=later) == (accepted, 255)
    release_digest = public["release_digest"]
    assert receiver.observe_release(origin, targets[0]["application_id"], release_digest, now=later)["release"]["status"] == "yanked"
    assert receiver.observe_release(origin, targets[1]["application_id"], release_digest, now=later) == {"state": "not_observed"}
    assert receiver.repair_catalog(origin, now=later) == (accepted, 255)
    latest = authority.publish(targets[2:], now=later)
    assert receiver.import_catalog(origin, latest, now=later) == 254
    with pytest.raises(CatalogDeltaBaseUnavailable):
        receiver.import_catalog_exchange(origin, delta, now=later)
    assert receiver.catalog_diagnostics(origin, now=later)["accepted_bundle_digest"] == canonical_payload_digest(latest)


def test_failed_catalog_trust_write_keeps_the_accepted_repair_input(tmp_path: Path, monkeypatch) -> None:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    authority = _authority(tmp_path)
    root = authority.signers["root"].key_id
    federation = ApplicationRegistryProjection(tmp_path / "receiver").federation
    first = authority.publish((_target(authority),), now=NOW)
    assert federation.import_catalog(root, first, now=NOW) == 1
    accepted = federation.catalog_diagnostics(root, now=NOW)
    newer = authority.publish((_target(authority, status="yanked"),), now=NOW)

    def fail_head(*args):
        raise OSError("fixture trust state write interrupted")

    with monkeypatch.context() as fault:
        fault.setattr(TrustedMetadataClient, "_remember_generation", fail_head)
        with pytest.raises(OSError, match="trust state write interrupted"):
            federation.import_catalog(root, newer, now=NOW)

    assert federation.repair_catalog(root, now=NOW) == (accepted["accepted_bundle_digest"], 1)
    assert federation.catalog_diagnostics(root, now=NOW) == accepted
    assert federation.import_catalog(root, newer, now=NOW) == 1
    assert federation.catalog_diagnostics(root, now=NOW)["accepted_bundle_digest"] != accepted["accepted_bundle_digest"]


def test_local_owner_can_import_and_repair_the_exact_federated_catalog(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from typer.testing import CliRunner

    from adaos.apps.cli.commands import applications as cli
    from adaos.services import runtime_identity
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore

    state = tmp_path / "receiver"
    registry = ApplicationRegistryProjection(state)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state))
    monkeypatch.setattr(cli, "get_ctx", lambda: ctx)
    authority = _authority(tmp_path / "first")
    other = _authority(tmp_path / "other")
    pin, other_pin = (item.signers["root"].key_id for item in (authority, other))
    bundle_path = tmp_path / "signed-bundle.json"
    bundle = authority.publish((_target(authority),))
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    request = ["--metadata-root-key-id", pin, "--bundle", str(bundle_path)]
    runner = CliRunner()

    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    denied = runner.invoke(cli.app, ["import-federated-catalog", *request])
    assert denied.exit_code == 1 and json.loads(denied.output) == {
        "status": "denied", "reason_code": "application_registry_owner_required",
    }
    assert registry.federation.catalog_diagnostics(pin)["status"] == "not_observed"
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    outcome = runner.invoke(cli.app, ["import-federated-catalog", *request])
    assert outcome.exit_code == 0, outcome.output
    initial = json.loads(outcome.output)
    assert initial["status"] == "current" and initial["projected_public_release_count"] == initial["public_release_count"] == 1
    registry.federation.import_catalog(other_pin, other.publish((_target(other),)))
    other_before = registry.federation.catalog_diagnostics(other_pin)

    target = _target(authority)
    with closing(registry._connect()) as con, con:
        [retained] = con.execute("SELECT * FROM federated_application_fact WHERE authority_ref=?", (f"metadata-root:{pin}",)).fetchall()
        con.execute("DELETE FROM federated_application_fact WHERE fact_id=?", (retained["fact_id"],))
    observed = runner.invoke(cli.app, ["federation-diagnostics", "--metadata-root-key-id", pin])
    damaged = json.loads(observed.output)
    assert observed.exit_code == 0 and damaged["status"] == "inconsistent"
    assert damaged["public_release_count"] == 1 and damaged["projected_public_release_count"] == 0
    replay = runner.invoke(cli.app, ["import-federated-catalog", *request])
    assert replay.exit_code == 1 and json.loads(replay.output)["status"] == "inconsistent"

    extra = {**dict(retained), "fact_id": "unexpected", "application_id": "extra"}
    with closing(registry._connect()) as con, con:
        con.execute("""INSERT INTO federated_application_fact(fact_id,fact_family,origin_ref,authority_ref,application_id,release_digest,
                       observed_at,expires_at,trust_status,replay_key,payload_digest,payload_json)
                       VALUES(:fact_id,:fact_family,:origin_ref,:authority_ref,:application_id,:release_digest,
                              :observed_at,:expires_at,:trust_status,:replay_key,:payload_digest,:payload_json)""", extra)
    bundle_path.unlink()
    repaired = runner.invoke(cli.app, ["import-federated-catalog", "--metadata-root-key-id", pin, "--repair"])
    assert repaired.exit_code == 0, repaired.output
    assert json.loads(repaired.output) == initial
    record = registry.federation.observe_release(pin, target["application_id"], target["release_digest"])
    assert record["state"] == "current" and record["release"]["status"] == "active"
    assert registry.federation.catalog_diagnostics(other_pin) == other_before
    with closing(registry._connect()) as con:
        assert con.execute("SELECT count(*) FROM federated_application_fact WHERE fact_id='unexpected'").fetchone()[0] == 0

    newer = authority.publish((_target(authority, status="yanked"),))
    bundle_path.write_text(json.dumps(newer), encoding="utf-8")
    assert runner.invoke(cli.app, ["import-federated-catalog", *request]).exit_code == 0
    bundle_path.write_text(json.dumps(bundle), encoding="utf-8")
    rollback = runner.invoke(cli.app, ["import-federated-catalog", *request, "--repair"])
    assert rollback.exit_code == 1 and "rollback" in json.loads(rollback.output)["detail"]
    assert registry.federation.observe_release(pin, target["application_id"], target["release_digest"])["release"]["status"] == "yanked"
    store = ApplicationStore(state)
    assert store.list_applications() == store.list_installations() == ()
