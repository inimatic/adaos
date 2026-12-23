"""Owner-committed current grant references in the existing APREG profile."""
from contextlib import closing
from dataclasses import replace
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from types import SimpleNamespace

import pytest

from adaos.domain.application_access import ApplicationAccessGrant
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications import store as store_module
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.store import ApplicationStoreError
from adaos.services.artifact_pipeline.storage import atomic_write_json
from test_application_access_service import _service
from test_desktop_access_ingress import authority


@pytest.fixture
def grants(tmp_path):
    service, access, release_digest = _service(tmp_path)
    store = service.store
    created = {}
    for subject in ("user:alice", "user:bob"):
        created[subject] = access.grant_access(
            "family_tasks", release_digest=release_digest, subject_ref=subject,
            application_roles=("editor",), issuer_ref="user:owner",
            idempotency_key=subject,
        )
    nav = ApplicationRegistryProjection(store.state_dir).navigation
    nav.rebuild(store)
    return SimpleNamespace(store=store, access=access, release_digest=release_digest,
                           nav=nav, alice=created["user:alice"], bob=created["user:bob"])


def addressed(grants, subject):
    return grants.store.list_application_access_grants(
        "family_tasks", subject_ref=subject, require_addressed=True,
    )


def test_current_addressed_grant_reads_only_matching_authority(grants, monkeypatch):
    baseline = addressed(grants, "user:alice")
    assert baseline == (grants.alice,)
    calls = []
    actual = grants.store.get_application_access_grant

    def read(grant_id):
        calls.append(grant_id)
        return actual(grant_id)

    monkeypatch.setattr(grants.store, "get_application_access_grant", read)
    monkeypatch.setattr(grants.store, "_list_current",
                        lambda *a, **kw: pytest.fail("prepared access must not enumerate all grants"))
    assert addressed(grants, "user:alice") == baseline
    assert addressed(grants, "user:unknown") == ()
    assert calls == [grants.alice.grant_id]


def test_prepared_grant_observation_only_checks_registry_file_identity(grants, monkeypatch):
    root = grants.store.root
    grant_path = grants.store._current_path("application_access_grants", grants.alice.grant_id)
    watched = {root, grant_path, grants.nav.registry.db_path}
    checks = []
    actual_stat = Path.stat
    actual_mkdir = Path.mkdir

    def stat(path, *args, **kwargs):
        if path in watched:
            checks.append(("stat", path.name))
        return actual_stat(path, *args, **kwargs)

    def mkdir(path, *args, **kwargs):
        if path in watched:
            checks.append(("mkdir", path.name))
        return actual_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", stat)
    monkeypatch.setattr(Path, "mkdir", mkdir)
    assert addressed(grants, "user:alice") == (grants.alice,)
    assert checks == [("stat", grants.nav.registry.db_path.name)] * 2


def test_desktop_navigation_reports_each_current_application_grant_read(grants, authority, monkeypatch):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services import desktop_access, desktop_applications
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.policy.caller import CallerAccessDenied

    alice = SubjectRef("user", "alice")
    authority.share(DesktopPrincipal(authority.access.owner), "shared", alice)
    monkeypatch.setattr(desktop_access, "DesktopAccessService", lambda: authority)
    monkeypatch.setattr(desktop_applications, "get_ctx", lambda: SimpleNamespace(authority_state_dir=grants.store.state_dir))

    def observe(timings):
        return desktop_applications.require_desktop_navigation_policy(
            "shared", DesktopPrincipal(alice), application_id="family_tasks", release_digest=grants.release_digest,
            timing_sink=timings,
        )

    def check_timings(timings):
        prefix = "desktop_access.application_grant.application.access_grant_scope"
        for phase in ("indexed_references", "native_grant_verification", "reference_recheck",
                      "apreg.sqlite_open", "thread_cpu.native_grant_verification", "thread_cpu.apreg.sqlite_open"):
            assert timings[f"{prefix}.{phase}"] >= 0
        assert timings["desktop_access.application_grant"] >= 0

    allowed = {}
    assert observe(allowed).subjects == (alice,)
    check_timings(allowed)
    grants.access.revoke_access(grants.alice.grant_id, expected_revision=1, issuer_ref="user:owner")
    denied = {}
    with pytest.raises(CallerAccessDenied, match="desktop_application_unavailable"):
        observe(denied)
    check_timings(denied)


def test_missing_current_grant_differs_from_an_empty_subject_cut(grants):
    path = grants.store._current_path("application_access_grants", grants.alice.grant_id)
    path.unlink()
    with pytest.raises(FileNotFoundError, match="ApplicationAccessGrant not found"):
        grants.store.get_application_access_grant(grants.alice.grant_id)
    with pytest.raises(NavigationProjectionUnavailable, match="access_grant_source_unavailable"):
        addressed(grants, "user:alice")
    assert addressed(grants, "user:unknown") == ()


@pytest.mark.parametrize(
    "previous_cut", ["sealed", "unsealed", "damaged_reference", "explicit_rebuild", "pre_witness"],
)
def test_grant_rebuild_reuses_only_verified_current_sources(grants, monkeypatch, previous_cut):
    store = grants.store
    nav = grants.nav
    previous = nav.registry.start_epoch(runtime_instance_id="previous")
    withdrawn = replace(grants.bob, grant_id="appgrant.withdrawn", subject_ref="user:withdrawn")
    store.save_application_access_grant(withdrawn, expected_revision=0)
    nav.rebuild(store)
    if previous_cut == "damaged_reference":
        with nav._write() as con:
            con.execute("UPDATE application_access_grant_ref SET subject_ref=? WHERE grant_id=?",
                        ("user:invalid", grants.bob.grant_id))
    if previous_cut != "unsealed":
        nav.registry.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    if previous_cut == "pre_witness":
        with closing(sqlite3.connect(nav.registry.db_path)) as con, con:
            con.execute("DROP TABLE application_access_grant_source")
    revoked = replace(grants.alice, status="revoked", revision=2)
    atomic_write_json(store._current_path("application_access_grants", revoked.grant_id), revoked.to_dict())
    store._current_path("application_access_grants", withdrawn.grant_id).unlink()
    nav.registry.start_epoch(runtime_instance_id="new")

    validations = []
    validate = ApplicationAccessGrant.from_mapping

    def observe_validation(cls, payload):
        validations.append(payload["grant_id"])
        return validate(payload)

    monkeypatch.setattr(ApplicationAccessGrant, "from_mapping", classmethod(observe_validation))
    result = nav.rebuild(store, only_if_unprepared=previous_cut != "explicit_rebuild")
    expected = {revoked.grant_id}
    if previous_cut != "sealed":
        expected.add(grants.bob.grant_id)
    assert set(validations) == expected
    assert len(validations) == result["grants_validated"] == len(expected)
    assert result["grants_reused"] == 2 - len(expected)
    assert addressed(grants, "user:alice") == (revoked,)
    assert addressed(grants, "user:bob") == (grants.bob,)
    assert addressed(grants, "user:withdrawn") == addressed(grants, "user:invalid") == ()
    with nav._read() as con:
        assert con.execute("SELECT COUNT(*) FROM application_access_grant_source").fetchone()[0] == 2


def test_current_application_grant_set_stays_with_its_owner(grants, monkeypatch):
    from test_application_registry_navigation import application

    store = grants.store
    store.save_application(application("other"), expected_revision=0)
    other = replace(grants.alice, application_id="other", grant_id="appgrant.other-fixture")
    store.save_application_access_grant(other, expected_revision=0)
    expected = store.list_application_access_grants("family_tasks")
    reads = []
    native = store.get_application_access_grant

    def read(grant_id):
        reads.append(grant_id)
        return native(grant_id)

    monkeypatch.setattr(store, "get_application_access_grant", read)
    monkeypatch.setattr(store, "_list_current",
                        lambda *a, **kw: pytest.fail("a prepared Application review must not scan unrelated grants"))
    grants.nav.begin_access_grant(replace(other, revision=2, status="revoked"))
    assert store.list_application_access_grants("family_tasks", require_addressed=True) == expected
    assert sorted(reads) == sorted((grants.alice.grant_id, grants.bob.grant_id))
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_grant_projection_pending"):
        store.list_application_access_grants("other", require_addressed=True)


def test_access_change_does_not_invalidate_catalog_or_other_subject(grants):
    nav = grants.nav
    before = nav.diagnostics()
    desktop_before = nav.desktop_catalog_cut(space="workspace")
    grants.access.revoke_access(grants.alice.grant_id, expected_revision=1, issuer_ref="user:owner")
    after = nav.diagnostics()
    assert after["access_generation"] > before["access_generation"]
    assert after["generation"] == before["generation"]
    assert after["change_sequence"] == before["change_sequence"]
    assert nav.desktop_catalog_cut(space="workspace") == desktop_before
    assert addressed(grants, "user:alice")[0].status == "revoked"
    assert addressed(grants, "user:bob") == (grants.bob,)


@pytest.mark.parametrize("after_effect", [False, True])
def test_process_crash_preserves_addressed_grant_obligation(grants, after_effect):
    # Actual owner process crash at either side of its file commit. This
    # subprocess owns only the synthetic fixture's grant record.
    code = """
from dataclasses import replace
from pathlib import Path
import os, sys
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications import store as store_module
from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
assert Path(store_module.__file__).resolve() == Path(sys.argv[4])
store = ApplicationStore(Path(sys.argv[1]))
grant = store.get_application_access_grant(sys.argv[2])
if sys.argv[3] == "after":
    ApplicationNavigationProjection.finish_access_grant = lambda *args: os._exit(37)
else:
    write = store_module.atomic_write_json
    def before(path, data, **kwargs):
        if "application_access_grants" in path.parts and path.name == "current.json":
            os._exit(37)
        return write(path, data, **kwargs)
    store_module.atomic_write_json = before
store.save_application_access_grant(replace(grant,status="revoked",revision=grant.revision+1),
                                    expected_revision=grant.revision)
"""
    loaded_module = Path(store_module.__file__).resolve()
    env = dict(os.environ, PYTHONPATH=str(loaded_module.parents[3]), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(grants.store.state_dir), grants.alice.grant_id,
         "after" if after_effect else "before", str(loaded_module)], env=env, capture_output=True, timeout=30,
    )
    assert result.returncode == 37, result.stderr.decode(errors="replace")
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_grant_projection_pending"):
        addressed(grants, "user:alice")
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_grant_projection_pending"):
        grants.store.list_application_access_grants("family_tasks", require_addressed=True)
    assert addressed(grants, "user:bob") == (grants.bob,)
    assert grants.nav.desktop_catalog_cut(space="workspace")
    raw = grants.store.get_application_access_grant(grants.alice.grant_id)
    assert raw.status == ("revoked" if after_effect else "active")
    recovery = grants.nav.recover_pending(grants.store, older_than_seconds=0)
    assert recovery["recovered"] == 1
    assert addressed(grants, "user:alice") == (raw,)
    assert {item.grant_id: item.status for item in grants.store.list_application_access_grants("family_tasks")} == {
        raw.grant_id: raw.status, grants.bob.grant_id: grants.bob.status,
    }


def test_membership_change_between_owner_reads_cannot_deliver_old_cut(grants, monkeypatch):
    actual = grants.store.get_application_access_grant
    inserted = False
    extra = replace(grants.alice, grant_id="appgrant.additional-fixture", revision=1)

    def read(grant_id):
        nonlocal inserted
        value = actual(grant_id)
        if not inserted:
            inserted = True
            grants.store.save_application_access_grant(extra, expected_revision=0)
        return value

    monkeypatch.setattr(grants.store, "get_application_access_grant", read)
    with pytest.raises(NavigationProjectionUnavailable, match="access_grant_membership_changed"):
        addressed(grants, "user:alice")
    assert {item.grant_id for item in addressed(grants, "user:alice")} == {grants.alice.grant_id, extra.grant_id}


@pytest.mark.parametrize("file_replaced", [False, True])
def test_current_grant_read_reuses_only_the_same_registry_file(grants, monkeypatch, file_replaced):
    from adaos.services.applications import registry_navigation

    connect = registry_navigation.sqlite3.connect
    identity = registry_navigation.atomic_json_file_identity
    uri = grants.nav.registry.db_path.absolute().as_uri() + "?mode=ro"
    opens = []
    observations = []

    def observe_connection(target, *args, **kwargs):
        if target == uri:
            opens.append(target)
        return connect(target, *args, **kwargs)

    def observe_file(path):
        observed = identity(path)
        observations.append(observed)
        if file_replaced and len(observations) == 2:
            return (observed[0], observed[1] + 1, *observed[2:])
        return observed

    monkeypatch.setattr(registry_navigation.sqlite3, "connect", observe_connection)
    monkeypatch.setattr(registry_navigation, "atomic_json_file_identity", observe_file)
    assert addressed(grants, "user:alice") == (grants.alice,)
    assert len(observations) == 2
    assert len(opens) == (2 if file_replaced else 1)


def test_existing_reference_checks_actual_record_digest(grants):
    changed = replace(grants.alice, status="revoked")
    # Simulate an out-of-band owner-file inconsistency, not a normal update.
    # The prepared reference must not prove a current grant despite the
    # unchanged revision field.
    path = grants.store._current_path("application_access_grants", grants.alice.grant_id)
    atomic_write_json(path, changed.to_dict())
    with pytest.raises(NavigationProjectionUnavailable, match="access_grant_source_changed"):
        addressed(grants, "user:alice")
    with pytest.raises(NavigationProjectionUnavailable, match="access_grant_source_changed"):
        grants.store.list_application_access_grants("family_tasks", require_addressed=True)
    assert addressed(grants, "user:bob") == (grants.bob,)
    grants.nav.rebuild(grants.store)
    assert addressed(grants, "user:alice") == (changed,)


def test_deletion_still_checks_native_grant_absence(grants):
    from test_application_registry_navigation import application

    store = grants.store
    store.save_application(application("unpublished"), expected_revision=0)
    unindexed = replace(grants.alice, application_id="unpublished", grant_id="appgrant.unindexed-fixture")
    path = store._current_path("application_access_grants", unindexed.grant_id)
    atomic_write_json(path, unindexed.to_dict())

    assert store.list_application_access_grants("unpublished", require_addressed=True) == ()
    with pytest.raises(ApplicationStoreError, match="access-bearing Application cannot be deleted"):
        store.delete_unpublished_application("unpublished", expected_revision=1)


def test_grant_identity_cannot_move_to_another_subject(grants):
    with pytest.raises(ApplicationStoreError, match="identity is immutable"):
        grants.store.save_application_access_grant(
            replace(grants.alice, subject_ref="user:other", revision=2), expected_revision=1,
        )
    assert addressed(grants, "user:alice") == (grants.alice,)
    assert addressed(grants, "user:other") == ()


def test_unprepared_profile_is_not_a_false_empty_grant_set(tmp_path):
    service, access, release_digest = _service(tmp_path)
    store = service.store
    grant = access.grant_access(
        "family_tasks", release_digest=release_digest, subject_ref="user:alice",
        application_roles=("editor",), issuer_ref="user:owner", idempotency_key="first",
    )
    assert store.list_application_access_grants("family_tasks", subject_ref="user:alice") == (grant,)
    with pytest.raises(NavigationProjectionUnavailable, match="access_grant_index_unprepared"):
        store.list_application_access_grants("family_tasks", subject_ref="user:alice", require_addressed=True)
    ApplicationRegistryProjection(store.state_dir).navigation.rebuild(store)
    assert store.list_application_access_grants("family_tasks", subject_ref="user:alice", require_addressed=True) == (grant,)


def test_same_policy_evaluator_uses_fresh_addressed_receipt(grants, monkeypatch):
    monkeypatch.setattr(grants.store, "_list_current",
                        lambda *a, **kw: pytest.fail("policy must hydrate only addressed grants"))
    monkeypatch.setattr(grants.store, "get_release",
                        lambda *a, **kw: pytest.fail("policy must read only the addressed release declarations"))
    reads = []
    original = grants.store._release_record_bytes

    def observe_release(application_id, release_digest):
        reads.append((application_id, release_digest))
        return original(application_id, release_digest)

    monkeypatch.setattr(grants.store, "_release_record_bytes", observe_release)
    args = dict(
        release_digest=grants.release_digest, subject_ref="user:alice",
        permission_id="workspace.write", app_capability="app.write",
        actor_chain={"user_ref": "user:alice", "webspace_id": "desktop", "component_ref": "skill:worker"},
        component_capabilities=("workspace.write",),
    )
    first = grants.access.decide_observed("family_tasks", **args)
    assert first.decision.decision == "allow" and first.grant == grants.alice
    grants.access.revoke_access(grants.alice.grant_id, expected_revision=1, issuer_ref="user:owner")
    second = grants.access.decide_observed("family_tasks", **args)
    assert second.decision.decision == "deny" and second.decision.reason_code == "grant_revoked"
    assert second.grant_set_digest != first.grant_set_digest
    assert reads == [("family_tasks", grants.release_digest)] * 2
