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


def _authority(tmp_path: Path) -> TrustedMetadataAuthority:
    return TrustedMetadataAuthority(
        tmp_path / "metadata",
        signers={role: MetadataSigner.generate(role) for role in ("root", "targets", "snapshot", "freshness")},
    )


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
    assert registry.federation.import_catalog(root, bundle, now=NOW + timedelta(minutes=5)) == 1
    assert registry.federation.observe_release(
        root, public["application_id"], public["release_digest"], now=NOW + timedelta(minutes=5),
    ) == value
    with pytest.raises(FileNotFoundError):
        ApplicationStore(state).get_application(public["application_id"])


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
        "state": "not_observed",
    }
    with pytest.raises(TrustedMetadataError, match="rollback"):
        federation.import_catalog(root, first, now=later)
    with closing(registry._connect()) as con, con:
        con.execute("""CREATE TRIGGER reject_refresh BEFORE INSERT ON federated_application_fact
                       BEGIN SELECT RAISE(ABORT, 'fixture projection write failure'); END""")
    with pytest.raises(NavigationProjectionUnavailable, match="registry_write_failed"):
        federation.import_catalog(root, removed, now=later)
    assert federation.observe_release(root, public["application_id"], public["release_digest"], now=later) == {
        "state": "not_observed",
    }
    with closing(registry._connect()) as con, con:
        con.execute("DROP TRIGGER reject_refresh")
    assert federation.import_catalog(root, removed, now=later) == 1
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
    with pytest.raises(TrustedMetadataError, match="ambiguous"):
        federation.import_catalog(root, authority.publish((public, {**public, "visibility": "private"}), now=NOW), now=NOW)
    assert federation.observe_release(root, public["application_id"], public["release_digest"], now=NOW) == {
        "state": "not_observed",
    }
