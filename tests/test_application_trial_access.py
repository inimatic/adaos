from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from adaos.domain.application import Application, ApplicationRelease
from adaos.domain.artifact_release import ArtifactPackageRef, ArtifactSourceRef, ProjectRelease
from adaos.services.applications import (
    ApplicationService,
    ApplicationServiceError,
    ApplicationStore,
    TrialAccessError,
    TrialAccessService,
)


PROVENANCE = "sha256:" + "b" * 64


def _core(tmp_path: Path) -> tuple[ApplicationService, TrialAccessService, str]:
    service = ApplicationService(ApplicationStore(tmp_path / "state"))
    application = Application(
        application_id="app_recipes",
        legacy_project_id="recipes",
        publisher_ref="subnet:publisher",
        slug="recipes",
        display={"title": "Recipes", "summary": None},
        visibility="link",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:recipes"},),
        publisher={
            "publisher_ref": "subnet:publisher",
            "display_name": "Publisher",
            "subnet_short_ref": "pub-1234",
            "release_key_ref": "subnet-key:release-1",
            "release_key_fingerprint": "sha256:" + "c" * 64,
            "home_zone": "zone-a",
            "trust_relation": "local",
        },
    )
    service.register(application)
    package = ArtifactPackageRef(
        kind="scenario",
        artifact_id="recipes",
        version="1.0.0",
        digest="sha256:" + "d" * 64,
        source_ref=ArtifactSourceRef(
            forge="adaos-root",
            repository="publisher/applications",
            revision="1" * 40,
        ),
        manifest_digest="sha256:" + "e" * 64,
    )
    project_release = ProjectRelease(
        project_id="recipes",
        version="1.0.0",
        source_ref=package.source_ref,
        components=(package,),
        resolved_dependencies=(),
        permissions=(),
        migrations=(),
        validation_evidence=({"status": "passed"},),
    ).seal()
    release_digest = str(project_release.release_digest)
    service.register_release(
        ApplicationRelease(
            application_id="app_recipes",
            publisher_ref="subnet:publisher",
            project_release=project_release,
            accepted_candidate_id="candidate-1",
            acceptance_evidence=({"status": "accepted"},),
            provenance_refs=(PROVENANCE,),
            lifecycle="trial",
        )
    )
    return service, TrialAccessService(service), release_digest


def _expiry(hours: int = 1) -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat()


def test_exact_trial_link_is_targeted_bounded_and_idempotent(tmp_path: Path) -> None:
    _, access, release_digest = _core(tmp_path)
    issued = access.issue(
        "app_recipes",
        publisher_ref="subnet:publisher",
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        scope="exact_release",
        release_digest=release_digest,
        expires_at=_expiry(),
        allowed_zones=("zone-a",),
        max_uses=1,
        idempotency_key=" invite-1 ",
    )
    repeated = access.issue(
        "app_recipes",
        publisher_ref="subnet:publisher",
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        scope="exact_release",
        release_digest=release_digest,
        expires_at=issued["grant"]["expires_at"],
        allowed_zones=("zone-a",),
        max_uses=1,
        idempotency_key="invite-1",
    )
    assert repeated["link"] == issued["link"]
    receipt = access.resolve(
        issued["link"],
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        zone="zone-a",
        redemption_id="install-attempt-1",
    )
    replay = access.resolve(
        issued["link"],
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        zone="zone-a",
        redemption_id="install-attempt-1",
    )
    assert receipt["release_digest"] == release_digest
    assert replay["idempotent_replay"] is True
    assert access.store.get_grant(issued["grant"]["grant_id"]).status == "consumed"


@pytest.mark.parametrize("interrupted_at", ["grant", "receipt"])
def test_restart_completes_the_original_addressed_redemption_before_another_use(tmp_path, monkeypatch, interrupted_at):
    import adaos.services.applications.access as module

    service, access, release_digest = _core(tmp_path)
    spec = dict(publisher_ref="subnet:publisher", recipient_subnet_ref="subnet:guest",
                recipient_key_ref="subnet-key:guest", scope="exact_release", release_digest=release_digest,
                expires_at=_expiry(), allowed_zones=("zone-a",), max_uses=1, idempotency_key="review-patch")
    issued = access.issue("app_recipes", **spec)
    recipient = dict(recipient_subnet_ref=spec["recipient_subnet_ref"], recipient_key_ref=spec["recipient_key_ref"], zone="zone-a")
    receipt_path = access._redemption_path("first")
    if interrupted_at == "grant":
        def stop_before_count(*args, **kwargs):
            raise OSError("worker stopped")
        monkeypatch.setattr(access.store, "save_grant", stop_before_count)
    else:
        write = module.atomic_write_json
        def stop_before_receipt(path, value):
            if path == receipt_path:
                raise OSError("worker stopped")
            return write(path, value)
        monkeypatch.setattr(module, "atomic_write_json", stop_before_receipt)
    with pytest.raises(OSError, match="worker stopped"):
        access.resolve(issued["link"], **recipient, redemption_id="first")
    monkeypatch.undo()

    restarted = TrialAccessService(service)
    with pytest.raises(TrialAccessError, match="consumed"):
        restarted.resolve(issued["link"], **recipient, redemption_id="second")
    original = restarted.resolve(issued["link"], **recipient, redemption_id="first")
    assert original["idempotent_replay"] and original["release_digest"] == release_digest
    replay = restarted.issue("app_recipes", **spec)
    assert replay["link"] == issued["link"]
    assert (replay["grant"]["status"], replay["grant"]["uses"], replay["grant"]["revision"]) == ("consumed", 1, 2)


def test_revocation_recovers_an_admitted_trial_use_and_checks_the_new_revision(tmp_path, monkeypatch):
    import adaos.services.applications.access as module
    from adaos.services.applications.store import ApplicationRevisionConflict

    service, access, release_digest = _core(tmp_path)
    recipient = dict(recipient_subnet_ref="subnet:guest", recipient_key_ref="subnet-key:guest")
    issued = access.issue("app_recipes", publisher_ref="subnet:publisher", **recipient, scope="exact_release",
                          release_digest=release_digest, expires_at=_expiry(), allowed_zones=("zone-a",),
                          max_uses=2, idempotency_key="issue-for-review")
    write = module.atomic_write_json
    def interrupt(path, value):
        if path == access._redemption_path("admitted-use"):
            raise OSError("worker stopped")
        return write(path, value)
    monkeypatch.setattr(module, "atomic_write_json", interrupt)
    with pytest.raises(OSError):
        access.resolve(issued["link"], **recipient, zone="zone-a", redemption_id="admitted-use")
    monkeypatch.undo()
    restarted = TrialAccessService(service)
    grant_id = issued["grant"]["grant_id"]
    with pytest.raises(ApplicationRevisionConflict):
        restarted.revoke(grant_id, publisher_ref="subnet:publisher", expected_revision=1)
    revoked = restarted.revoke(grant_id, publisher_ref="subnet:publisher", expected_revision=2)
    assert (revoked.status, revoked.uses) == ("revoked", 1)
    assert restarted.resolve(issued["link"], **recipient, zone="zone-a", redemption_id="admitted-use")["idempotent_replay"]
    with pytest.raises(TrialAccessError, match="revoked"):
        restarted.resolve(issued["link"], **recipient, zone="zone-a", redemption_id="another-use")


def test_reissue_recovers_a_grant_interrupted_before_credential_delivery(tmp_path, monkeypatch):
    import adaos.services.applications.access as module

    service, access, release_digest = _core(tmp_path)
    spec = dict(publisher_ref="subnet:publisher", recipient_subnet_ref="subnet:guest",
                recipient_key_ref="subnet-key:guest", scope="exact_release", release_digest=release_digest,
                expires_at=_expiry(), allowed_zones=("zone-a",), idempotency_key="issue-patch")
    write = module.atomic_write_json
    def stop_before_credential(path, value):
        if path.parent.name == "trial_access_credentials":
            raise OSError("worker stopped")
        return write(path, value)
    monkeypatch.setattr(module, "atomic_write_json", stop_before_credential)
    with pytest.raises(OSError, match="worker stopped"):
        access.issue("app_recipes", **spec)
    monkeypatch.undo()
    restarted = TrialAccessService(service)
    with pytest.raises(TrialAccessError, match="different Trial access"):
        restarted.issue("app_recipes", **{**spec, "recipient_key_ref": "subnet-key:other"})
    recovered = restarted.issue("app_recipes", **spec)
    assert recovered["grant"]["revision"] == 1
    assert restarted.resolve(recovered["link"], recipient_subnet_ref="subnet:guest",
                             recipient_key_ref="subnet-key:guest", zone="zone-a", redemption_id="accepted-invite")["grant_revision"] == 2


def test_trial_redemption_replay_reauthenticates_bearer_and_binding(tmp_path: Path) -> None:
    _, access, release_digest = _core(tmp_path)
    issued = access.issue(
        "app_recipes",
        publisher_ref="subnet:publisher",
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        scope="exact_release",
        release_digest=release_digest,
        expires_at=_expiry(),
        allowed_zones=("zone-a",),
        max_uses=1,
        idempotency_key="invite-replay-auth",
    )
    access.resolve(
        issued["link"],
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        zone="zone-a",
        redemption_id="replay-auth",
    )
    forged_link = issued["link"].split("?", 1)[0] + "?token=tal_" + "0" * 64

    with pytest.raises(TrialAccessError, match="token is invalid"):
        access.resolve(
            forged_link,
            recipient_subnet_ref="subnet:guest",
            recipient_key_ref="subnet-key:guest-encryption-1",
            zone="zone-a",
            redemption_id="replay-auth",
        )
    with pytest.raises(TrialAccessError, match="another recipient key"):
        access.resolve(
            issued["link"],
            recipient_subnet_ref="subnet:guest",
            recipient_key_ref="subnet-key:attacker",
            zone="zone-a",
            redemption_id="replay-auth",
        )
    with pytest.raises(TrialAccessError, match="not valid in this zone"):
        access.resolve(
            issued["link"],
            recipient_subnet_ref="subnet:guest",
            recipient_key_ref="subnet-key:guest-encryption-1",
            zone="zone-b",
            redemption_id="replay-auth",
        )


def test_trial_link_rejects_wrong_recipient_replay_and_revocation(tmp_path: Path) -> None:
    _, access, release_digest = _core(tmp_path)
    issued = access.issue(
        "app_recipes",
        publisher_ref="subnet:publisher",
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        scope="exact_release",
        release_digest=release_digest,
        expires_at=_expiry(),
        allowed_zones=("zone-a",),
        max_uses=2,
        idempotency_key="invite-2",
    )
    with pytest.raises(TrialAccessError, match="another subnet"):
        access.resolve(
            issued["link"],
            recipient_subnet_ref="subnet:attacker",
            recipient_key_ref="subnet-key:guest-encryption-1",
            zone="zone-a",
            redemption_id="attack-1",
        )
    access.resolve(
        issued["link"],
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        zone="zone-a",
        redemption_id="install-1",
    )
    grant = access.store.get_grant(issued["grant"]["grant_id"])
    access.revoke(grant.grant_id, publisher_ref="subnet:publisher", expected_revision=grant.revision)
    with pytest.raises(TrialAccessError, match="revoked"):
        access.resolve(
            issued["link"],
            recipient_subnet_ref="subnet:guest",
            recipient_key_ref="subnet-key:guest-encryption-1",
            zone="zone-a",
            redemption_id="install-2",
        )


def test_follow_prerelease_resolves_current_pointer_without_changing_grant(tmp_path: Path) -> None:
    service, access, release_digest = _core(tmp_path)
    service.store.set_channel("app_recipes", "prerelease", release_digest, expected_release_digest=None)
    issued = access.issue(
        "app_recipes",
        publisher_ref="subnet:publisher",
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        scope="follow_prerelease",
        expires_at=_expiry(),
        allowed_zones=("zone-a",),
        max_uses=2,
        idempotency_key="follow-1",
    )
    receipt = access.resolve(
        issued["link"],
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        zone="zone-a",
        redemption_id="follow-install-1",
    )
    assert receipt["release_digest"] == release_digest
    assert issued["grant"]["release_digest"] is None


def test_unpublished_release_install_requires_exact_redemption(tmp_path: Path) -> None:
    service, access, release_digest = _core(tmp_path)
    with pytest.raises(ApplicationServiceError, match="redemption"):
        service.plan_operation(
            "app_recipes",
            "install",
            actor_ref="user:guest",
            subnet_ref="subnet:guest",
            capability="applications.plan",
            idempotency_key="install-without-link",
            expected_revision=0,
            release_digest=release_digest,
        )
    issued = access.issue(
        "app_recipes",
        publisher_ref="subnet:publisher",
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        scope="exact_release",
        release_digest=release_digest,
        expires_at=_expiry(),
        allowed_zones=("zone-a",),
        idempotency_key="install-grant",
    )
    receipt = access.resolve(
        issued["link"],
        recipient_subnet_ref="subnet:guest",
        recipient_key_ref="subnet-key:guest-encryption-1",
        zone="zone-a",
        redemption_id="install-redemption",
    )
    operation = service.plan_operation(
        "app_recipes",
        "install",
        actor_ref="user:guest",
        subnet_ref="subnet:guest",
        capability="applications.plan",
        idempotency_key="install-with-link",
        expected_revision=0,
        release_digest=release_digest,
        access_redemption_id=receipt["redemption_id"],
    )
    assert operation.plan["access"] == {
        "mode": "trial_redemption",
        "redemption_id": "install-redemption",
    }
