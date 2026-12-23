"""P0 owner-driven navigation profile: actual file/channel authorities."""
import asyncio
from contextlib import closing
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from threading import Event
from types import SimpleNamespace

import pytest

from adaos.domain.application import (
    Application, ApplicationInstallation, ApplicationRelease, ApplicationReleaseExpectation, RuntimeSelection,
)
from adaos.domain.artifact_release import (
    ArtifactPackageRef, ArtifactSourceRef, ProjectCompositionLock,
    ProjectMemberLock, ProjectRelease, ResolvedDependency,
)
from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND, ApplicationRegistryProjection
from adaos.services.applications import registry_navigation, runtime_selection, store as store_module
from adaos.services.applications.registry_source_validation import ApplicationRecordFact
from adaos.services.applications.registry_navigation import (
    ApplicationNavigationProjection, NavigationProjectionUnavailable,
)
from adaos.services.applications.release_interface import (
    prepare_release_interface, release_summary_payload, valid_prepared_interface,
)
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
from adaos.services.applications.store import ApplicationStore, ApplicationStoreError


def digest(text):
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def application(app_id="sample", presentation="editor"):
    return Application(
        application_id=app_id, legacy_project_id=app_id, publisher_ref="subnet:publisher",
        slug=app_id, display={"title": app_id.title()}, visibility="private",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": f"scenario:{presentation}"},),
        publisher={"publisher_ref": "subnet:publisher", "display_name": "Publisher",
                   "subnet_short_ref": "publisher", "release_key_ref": "key:publisher",
                   "release_key_fingerprint": digest("publisher"), "home_zone": "lo",
                   "trust_relation": "local"},
    )


def release(app, presentation="editor", *, supporting=(), version="1.0.0", declared=True,
            declared_ref=None, dependencies=()):
    source = ArtifactSourceRef(
        forge="github", repository=f"example/{app.application_id}", revision="a" * 40,
        path_scope=(f"scenarios/{presentation}/",),
    )
    refs = (f"scenario:{presentation}", *supporting)
    packages = tuple(ArtifactPackageRef(
        kind=ref.split(":", 1)[0], artifact_id=ref.split(":", 1)[1],
        version=version, digest=digest(f"{ref}:{version}"), manifest_digest=digest(ref),
        source_ref=source,
    ) for ref in refs)
    lock = ProjectCompositionLock(
        project_definition_digest=digest(f"{app.application_id}:{presentation}:{version}"),
        profiles=("adaos.demo.v1",),
        members=tuple(ProjectMemberLock(
            ref=item.key, package_digest=item.digest,
            role="primary" if index == 0 else "supporting", exposure="application",
            lifecycle="bound", relations=("presents",) if index == 0 else ("uses",),
        ) for index, item in enumerate(packages)),
        project_dependencies=(),
        entrypoints=({"id": "main", "presentation": declared_ref or refs[0], "default": True},),
        compatibility={}, lifecycle={},
    ) if declared else None
    project = ProjectRelease(
        project_id=app.legacy_project_id, version=version, source_ref=source,
        components=packages, composition_lock=lock, resolved_dependencies=dependencies,
    ).seal()
    return ApplicationRelease(
        application_id=app.application_id, publisher_ref=app.publisher_ref,
        project_release=project, accepted_candidate_id=f"candidate-{presentation}",
        acceptance_evidence=({"status": "passed"},), provenance_refs=(project.release_digest,),
    )


def tool_package(path, *, version="1.0.0", read_only=True, operation_id=None):
    from adaos.services.artifact_pipeline.packages import build_artifact_package

    path.mkdir()
    schema_type = "integer" if read_only else "string"
    (path / "skill.yaml").write_text(json.dumps({
        "name": "prepared_worker", "version": version,
        "tools": [{"name": "inspect", "entry": "handler:inspect",
                   "side_effects": "read_only" if read_only else "local_write",
                   "input_schema": {"type": "object", "properties": {"value": {"type": schema_type}}},
                   "output_schema": {"type": schema_type}}],
    }), encoding="utf-8")
    (path / "handler.py").write_text("def inspect(value):\n    return value\n", encoding="utf-8")
    if operation_id:
        contracts = path / "contracts"
        contracts.mkdir()
        (contracts / "provider.cbs.yaml").write_text(json.dumps({
            "schema": "adaos.cbs.provider_authoring.v1", "authorship": {"origin": "human_authored"},
            "capability": {
                "ref": "capability:metrics.manage", "version": version, "title": "Manage metrics",
                "operations": [{"operation_id": operation_id, "tool": "inspect", "errors": ["permission_denied"]}],
            },
            "binding": {
                "ref": "binding-definition:metrics.worker", "version": version,
                "entry_protocol": "adaos.skill.tools.v1", "logical_entrypoint": "metrics.worker",
                "physical_member": "handler.py", "modes": ["production"], "profile_classes": ["local"],
            },
        }), encoding="utf-8")
    source = ArtifactSourceRef(forge="github", repository="example/worker", revision="a" * 40,
                               path_scope=("skills/prepared_worker/",))
    return build_artifact_package(path, kind="skill", source_ref=source)


def release_with_tool(app, package, *, dependency=False):
    presentation = app.entrypoints[0]["presentation_ref"].split(":", 1)[1]
    base = release(app, presentation, version=package.version, declared=False)
    project = base.project_release
    if dependency:
        exact = ResolvedDependency(package.kind, package.artifact_id, package.version, package.digest)
        project = replace(project, resolved_dependencies=(exact,), release_digest=None)
    else:
        project = replace(project, components=(*project.components, package), release_digest=None)
    project = project.seal()
    return replace(base, project_release=project, provenance_refs=(project.release_digest,))


def selection(value, *, room="desktop", revision=1, trial=True):
    return RuntimeSelection(
        webspace_id=room, application_id=value.application_id,
        release_digest=value.release_digest, source="local_trial" if trial else "stable_installation",
        runtime_root_ref=f"trial:{value.accepted_candidate_id}" if trial else "workspace",
        revision=revision,
    )


def installation(value, *, revision=1, status="active"):
    return ApplicationInstallation(
        installation_id=f"install:{value.application_id}", application_id=value.application_id,
        installed_release_digest=value.release_digest, revision=revision,
        status=status, data_policy="retain", component_refs=tuple(
            {"component_ref": item.key, "package_digest": item.digest, "lifecycle": "bound"}
            for item in value.project_release.components
        ),
    )


def test_release_access_declarations_use_only_byte_bound_exact_index_rows(tmp_path, monkeypatch):
    from collections import OrderedDict
    from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND

    store = ApplicationStore(tmp_path)
    app = store.save_application(application(), expected_revision=0)
    fixture = release(app, supporting=tuple(f"skill:worker{i}" for i in range(24)))
    project = replace(fixture.project_release, release_digest=None, permissions=("workspace.read",)).seal()
    value = replace(fixture, project_release=project, provenance_refs=(project.release_digest,),
        permission_profile={"schema": "adaos.application.permission_profile.v1",
                            "required": [{"id": "workspace.read", "purpose": "Чтение данных"}], "optional": []},
        application_roles=({"id": "reader", "title": "Читатель", "grants": ["app.view"],
                            "requires_permissions": ["workspace.read"], "assignable_to": ["owner"]},))
    store.put_release(value)
    projection = ApplicationRegistryProjection(tmp_path)
    projection.navigation.rebuild(store)
    projection.rebuild_application_store(store, operation_id="exact-permission-projection-repair")
    path = store._release_path(app.application_id, value.release_digest)
    raw = path.read_bytes()
    address = (APPLICATION_STORE_SOURCE_KIND, app.application_id, value.release_digest)
    with projection._connect() as con:
        indexed = con.execute("""SELECT payload_digest FROM application_permission_profile_index
                                 WHERE source_kind=? AND application_id=? AND release_key=?""", address).fetchone()
    assert indexed["payload_digest"] == "sha256:" + hashlib.sha256(raw).hexdigest()

    parsed = []
    parse = ApplicationStore._parse_release_record

    def observe_parse(application_id, release_digest, *args):
        parsed.append(release_digest)
        return parse(application_id, release_digest, *args)

    monkeypatch.setattr(ApplicationStore, "_parse_release_record", staticmethod(observe_parse))
    monkeypatch.setattr(store_module, "_VERIFIED_RELEASE_CACHE", OrderedDict())
    actual = store.get_release_access_declarations(app.application_id, value.release_digest)
    assert actual.permission_profile == value.permission_profile and actual.application_roles == value.application_roles
    assert parsed == []
    repeated = store.get_release_access_declarations(app.application_id, value.release_digest)
    assert repeated == actual and repeated is not actual and parsed == []
    with pytest.raises(ApplicationStoreError, match="path identity mismatch"):
        store.get_release_access_declarations(app.application_id, value.release_digest.replace("sha256:", "md5:"))
    assert store.get_release(app.application_id, value.release_digest).to_dict() == json.loads(raw)
    assert parsed == [value.release_digest]

    path.write_bytes(b"!" + raw[1:])
    with pytest.raises(ApplicationStoreError, match="cannot read Application record"):
        store.get_release_access_declarations(app.application_id, value.release_digest)
    assert parsed == [value.release_digest] * 2
    path.write_bytes(raw)
    store_module._VERIFIED_RELEASE_CACHE.clear()
    with projection._connect() as con:
        con.execute("DELETE FROM application_role_index WHERE source_kind=? AND application_id=? AND release_key=?", address)
    repaired_from_source = store.get_release_access_declarations(app.application_id, value.release_digest)
    assert repaired_from_source == actual and parsed == [value.release_digest] * 3
    store.put_release(value)
    store_module._VERIFIED_RELEASE_CACHE.clear()
    assert store.get_release_access_declarations(app.application_id, value.release_digest) == actual
    assert parsed == [value.release_digest] * 3

    (path.parent / "legacy-alias.json").write_bytes(raw)
    source_digests = {}
    assert len(store.list_releases(app.application_id, source_digests=source_digests)) == 2
    assert value.release_digest not in source_digests


@pytest.fixture
def registry(tmp_path):
    store = ApplicationStore(tmp_path)
    projection = ApplicationRegistryProjection(tmp_path)
    app = application()
    beta = release(app, supporting=("scenario:helper", "skill:worker"))
    store.save_application(app, expected_revision=0)
    store.put_release(beta)
    store.save_runtime_selection(selection(beta), expected_revision=0)
    projection.navigation.rebuild(store)
    return SimpleNamespace(store=store, projection=projection, nav=projection.navigation,
                           app=app, beta=beta, state=tmp_path)


def test_release_tool_interfaces_use_exact_package_and_support_a_late_install(registry, tmp_path, monkeypatch):
    from adaos.services.applications import release_tool_interfaces
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore

    store = registry.store
    packages = ContentAddressedPackageStore(store.state_dir / "artifact_pipeline" / "packages")
    app = store.get_application("sample")
    stable_package = tool_package(tmp_path / "stable_skill", operation_id="metric.inspect")
    beta_package = tool_package(tmp_path / "beta_skill", version="1.1.0", read_only=False, operation_id="metric.refresh")
    packages.put(stable_package.archive_bytes)
    prepared = []
    compile_package = release_tool_interfaces.prepare_skill_package_interface

    def observe_prepare(verified):
        prepared.append(verified.ref.digest)
        return compile_package(verified)

    monkeypatch.setattr(release_tool_interfaces, "prepare_skill_package_interface", observe_prepare)
    stable = store.put_release(release_with_tool(app, stable_package.ref))
    beta = store.put_release(release_with_tool(app, beta_package.ref))
    store.set_channel(app.application_id, "stable", stable.release_digest, expected_release_digest=None)
    store.set_channel(app.application_id, "prerelease", beta.release_digest, expected_release_digest=None)
    other = store.save_application(application("other"), expected_revision=0)
    shared = store.put_release(release_with_tool(other, stable_package.ref, dependency=True))

    def read(release, name="inspect"):
        target = ApplicationReleaseExpectation(release.application_id, release.release_digest)
        return store.get_release_tool_interface(target, component_ref="skill:prepared_worker", tool_name=name)

    assert prepared == [stable_package.ref.digest]
    stable_fact = read(stable)
    assert stable_fact["input_schema"]["properties"]["value"]["type"] == "integer"
    assert stable_fact["policy"]["side_effects"] == "read_only"
    assert stable_fact["logical_operation"]["operation_id"] == "metric.inspect"
    assert read(shared)["tool_interface_digest"] == stable_fact["tool_interface_digest"]
    assert read(shared)["logical_operation"] == stable_fact["logical_operation"]
    ambiguous_project = replace(stable.project_release, release_digest=None,
                                resolved_dependencies=shared.project_release.resolved_dependencies).seal()
    ambiguous = store.put_release(replace(stable, project_release=ambiguous_project))
    with pytest.raises(NavigationProjectionUnavailable, match="release_component_ambiguous"):
        read(ambiguous)
    with pytest.raises(NavigationProjectionUnavailable, match="skill_package_interface_unprepared"):
        read(beta)
    with pytest.raises(FileNotFoundError, match="exact Skill package"):
        read(stable, "no_such_tool")

    packages.put(beta_package.archive_bytes)
    store.save_installation(installation(beta), expected_revision=0)
    beta_before_promotion = read(beta)
    store.set_channel(app.application_id, "stable", beta.release_digest, expected_release_digest=stable.release_digest)
    store.set_channel(app.application_id, "prerelease", None, expected_release_digest=beta.release_digest)
    (tmp_path / "stable_skill" / "skill.yaml").write_text("tools: []\n", encoding="utf-8")
    registry.nav.rebuild(store)
    monkeypatch.setattr(ContentAddressedPackageStore, "package_path",
                        lambda *_: pytest.fail("addressed interface reopened a package"))
    monkeypatch.setattr(store, "list_applications", lambda: pytest.fail("addressed interface listed applications"))
    assert read(stable) == stable_fact
    beta_fact = read(beta)
    assert beta_fact == beta_before_promotion
    assert beta_fact["output_schema"] == {"type": "string"}
    assert beta_fact["policy"]["side_effects"] == "local_write"
    assert beta_fact["tool_interface_digest"] != stable_fact["tool_interface_digest"]
    assert beta_fact["logical_operation"]["operation_id"] == "metric.refresh"
    assert beta_fact["logical_operation"]["capability_contract_digest"] != stable_fact["logical_operation"]["capability_contract_digest"]
    assert prepared == [stable_package.ref.digest, beta_package.ref.digest]


def test_logical_tool_declaration_prepares_existing_exact_abi_rows_at_owner_write(registry, tmp_path):
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore

    r = registry
    package = tool_package(tmp_path / "logical_tool", operation_id="metric.inspect")
    ContentAddressedPackageStore(r.state / "artifact_pipeline" / "packages").put(package.archive_bytes)
    stable = r.store.put_release(release_with_tool(r.app, package.ref))
    target = ApplicationReleaseExpectation(stable.application_id, stable.release_digest)

    def read():
        return r.store.get_release_tool_interface(target, component_ref=package.ref.key, tool_name="inspect")

    original = read()
    with closing(sqlite3.connect(r.projection.db_path)) as con, con:
        con.execute("ALTER TABLE application_skill_tool_interface DROP COLUMN logical_operation_json")
    legacy = read()
    assert legacy == {key: value for key, value in original.items() if key != "logical_operation"}
    r.store.save_installation(installation(stable), expected_revision=0)
    assert read() == original
    with closing(sqlite3.connect(r.projection.db_path)) as con, con:
        con.execute("""UPDATE application_skill_tool_interface SET logical_operation_json='{}'
                       WHERE package_digest=?""", (package.ref.digest,))
    with pytest.raises(NavigationProjectionUnavailable, match="invalid_skill_logical_operation"):
        read()


def test_interrupted_release_recovers_its_interface_and_access_declarations(registry, monkeypatch):
    r = registry
    fixture = release(r.app, "new_editor", version="2.0.0")
    project = replace(fixture.project_release, release_digest=None, permissions=("workspace.read",)).seal()
    value = replace(fixture, project_release=project, provenance_refs=(project.release_digest,),
        permission_profile={"schema": "adaos.application.permission_profile.v1",
                            "required": [{"id": "workspace.read", "purpose": "Read the Workspace"}], "optional": []},
        application_roles=({"id": "reader", "title": "Reader", "grants": ["app.view"],
                            "requires_permissions": ["workspace.read"], "assignable_to": ["owner"]},))
    address = (r.app.application_id, value.release_digest)

    def interrupt(*args, **kwargs):
        raise NavigationProjectionUnavailable("fixture_interrupted_release")

    with monkeypatch.context() as held:
        held.setattr(ApplicationNavigationProjection, "finish_release", interrupt)
        with pytest.raises(NavigationProjectionUnavailable, match="fixture_interrupted_release"):
            r.store.put_release(value)
    native = r.store._release_path(*address).read_bytes()
    assert r.store.get_release(*address) == value

    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}
    source = r.store.observe_release_interface_source(*address)
    descriptor = r.nav.release_interface(*address, current_source=True, require_ready=True)
    declarations = r.nav.prepared_release_access_declarations(
        *address, source_bytes_digest="sha256:" + hashlib.sha256(native).hexdigest(),
        source_record_digest=source.record_digest,
    )
    assert descriptor["source_record_digest"] == source.record_digest
    assert declarations is not None
    assert declarations.permission_profile == value.permission_profile
    assert declarations.application_roles == value.application_roles
    assert r.store._release_path(*address).read_bytes() == native


@pytest.mark.parametrize("entrypoint", ["local", "public_import"])
def test_prepared_project_uniqueness_uses_only_the_addressed_definition(registry, monkeypatch, entrypoint):
    r = registry
    new = application("new_application", "new_screen")
    duplicate = replace(new, legacy_project_id=r.app.legacy_project_id)
    observed = []
    original = r.store.get_application

    def get_application(application_id):
        observed.append(application_id)
        return original(application_id)

    def reject_scan():
        pytest.fail("A prepared definition mutation must not scan unrelated Applications")

    monkeypatch.setattr(r.store, "get_application", get_application)
    monkeypatch.setattr(r.store, "list_applications", reject_scan)

    def write(value):
        if entrypoint == "local":
            return r.store.save_application(value, expected_revision=0)
        public = replace(value, visibility="public")
        stable = release(public, "new_screen")
        return r.store.import_public_registry_release(public, stable, stable_release_digest=stable.release_digest)

    with pytest.raises(ApplicationStoreError, match="Project is already mapped to another Application"):
        write(duplicate)
    assert [identity for identity in observed if identity != new.application_id] == [r.app.application_id]

    observed.clear()
    write(new)
    assert set(observed) == {new.application_id}
    assert r.nav.definition_ids(legacy_project_id=new.legacy_project_id) == (new.application_id,)


def test_private_release_registration_uses_the_prepared_project_owner(registry, monkeypatch):
    from adaos.services.applications.release_links import ApplicationReleaseLinks, ReleaseLinkError
    from adaos.services.applications.service import ApplicationService

    r = registry
    links = ApplicationReleaseLinks(
        ApplicationService(r.store), state_dir=r.state, release_provider=None,
        root=SimpleNamespace(verify=True, cert=None), source_branch="dev2027",
    )
    archive = SimpleNamespace(read=lambda *_: pytest.fail("the fixture has no downloaded packages"))
    plan = SimpleNamespace(release=r.beta.project_release)
    persisted = []
    monkeypatch.setattr(links.releases, "put_release", lambda value: persisted.append(value))
    monkeypatch.setattr(r.store, "list_applications",
                        lambda: pytest.fail("private release registration scanned unrelated definitions"))

    conflict = replace(r.app, application_id="another_app")
    with pytest.raises(ReleaseLinkError, match="already uses this Project identity"):
        links._register(conflict, r.beta, plan, archive, {}, None)
    assert not persisted
    links._register(r.app, r.beta, plan, archive, {}, None)
    assert persisted == [plan]


def test_project_uniqueness_uses_actual_definition_while_its_projection_is_pending(registry, monkeypatch):
    r = registry
    committed = application("pending", "pending_screen")
    with monkeypatch.context() as scoped:
        scoped.setattr(ApplicationNavigationProjection, "finish_definition", lambda *_args: None)
        r.store.save_application(committed, expected_revision=0)
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.nav.definition_ids(legacy_project_id=committed.legacy_project_id)

    duplicate = replace(application("another"), legacy_project_id=committed.legacy_project_id)
    with pytest.raises(ApplicationStoreError, match="Project is already mapped to another Application"):
        r.store.save_application(duplicate, expected_revision=0)

    updated = replace(committed, display={"title": "Updated"}, revision=2)
    assert r.store.save_application(updated, expected_revision=1) == updated
    assert r.nav.definition_ids(legacy_project_id=committed.legacy_project_id) == (committed.application_id,)


def test_shared_render_cut_tracks_launcher_and_access_owner_not_unpublished_history(registry):
    from adaos.domain.application_access import ApplicationAccessGrant

    r = registry
    initial = r.nav.shared_render_cut()
    assert initial
    unrelated = application("unrelated", "unrelated")
    r.store.save_application(unrelated, expected_revision=0)
    r.store.put_release(release(unrelated, "unrelated"))
    assert r.nav.shared_render_cut() == initial
    r.nav.begin_operation(SimpleNamespace(application_id=r.app.application_id, operation_id="fixture"))
    assert r.nav.shared_render_cut() == initial

    grant = ApplicationAccessGrant(
        grant_id="appgrant.fixture", subject_ref="user:fixture", application_id=r.app.application_id,
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    )
    r.nav.begin_access_grant(grant)
    assert r.nav.shared_render_cut() is None
    r.store.save_application_access_grant(grant, expected_revision=0)
    after_grant = r.nav.shared_render_cut()
    assert after_grant and after_grant != initial
    r.store.save_application(replace(r.app, display={"title": "Revised"}, revision=2), expected_revision=1)
    assert r.nav.shared_render_cut() not in (None, after_grant)


def test_grouped_grant_read_rechecks_changed_application_without_losing_other_scopes(registry, monkeypatch):
    from adaos.domain.application_access import ApplicationAccessGrant

    store = registry.store
    requested = (registry.app.application_id, "another", "empty")
    subject = "user:member"
    first, second = [ApplicationAccessGrant(
        grant_id=f"appgrant.{application_id}", subject_ref=subject, application_id=application_id,
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    ) for application_id in requested[:2]]
    store.save_application(application("another"), expected_revision=0)
    store.save_application_access_grant(first, expected_revision=0)
    store.save_application_access_grant(second, expected_revision=0)
    registry.nav.begin_access_grant(replace(first, grant_id="appgrant.unrelated", subject_ref="user:other"))
    assert store.addressed_application_access_grants_by_application(requested, (subject,)) == {
        first.application_id: (first,), second.application_id: (second,), "empty": (),
    }

    read_grant = store.get_application_access_grant
    pending = False

    def read_while_revoke_begins(grant_id):
        nonlocal pending
        if grant_id == first.grant_id and not pending:
            registry.nav.begin_access_grant(replace(first, revision=2, status="revoked"))
            pending = True
        return read_grant(grant_id)

    monkeypatch.setattr(store, "get_application_access_grant", read_while_revoke_begins)
    assert store.addressed_application_access_grants_by_application(requested, (subject,)) == {
        second.application_id: (second,), "empty": (),
    }
    assert pending


def test_grant_recheck_reuses_only_the_current_epoch_and_scope(registry, monkeypatch):
    from adaos.domain.application_access import ApplicationAccessGrant

    r = registry
    app_id, subject = r.app.application_id, "user:member"
    grant = ApplicationAccessGrant(
        grant_id="appgrant.member", subject_ref=subject, application_id=app_id,
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    )
    r.store.save_application_access_grant(grant, expected_revision=0)
    read_references = registry_navigation.grant_references
    calls = []

    def observe(*args):
        calls.append(args[2])
        return read_references(*args)

    monkeypatch.setattr(registry_navigation, "grant_references", observe)
    before = r.nav.access_grant_reference_cut(app_id, subject)
    assert before.epoch_id and len(before.references) == 1
    assert r.nav.access_grant_reference_cut(app_id, subject, previous=before) is before
    assert r.store.addressed_application_access_grants(app_id, subject) == (grant,)
    assert calls == [(subject,), (subject,)]

    another_subject = "user:another"
    assert r.nav.access_grant_reference_cut(app_id, another_subject, previous=before).references == ()
    r.nav.begin_access_grant(replace(grant, grant_id="appgrant.another", subject_ref=another_subject))
    unrelated = r.nav.access_grant_reference_cut(app_id, subject, previous=before)
    assert unrelated.references == before.references and unrelated.generation != before.generation

    r.nav.begin_access_grant(replace(grant, revision=2, status="revoked"))
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_grant_projection_pending"):
        r.nav.access_grant_reference_cut(app_id, subject, previous=unrelated)


def test_bounded_menu_component_candidates_share_the_exact_cut(registry, monkeypatch):
    from contextlib import contextmanager
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    r = registry
    other = application("other_app", "other_screen")
    value = release(other, "other_screen")
    r.store.save_application(other, expected_revision=0)
    r.store.put_release(value)
    r.store.save_installation(installation(value), expected_revision=0)
    unpublished = application("unpublished", "pending_screen")
    r.nav.begin_definition(unpublished.application_id, unpublished)
    cut = r.nav.materialization_cut(space="workspace", webspace_id="desktop")
    refs = ("scenario:editor", "scenario:other_screen", "scenario:absent", "scenario:pending_screen")
    expected = tuple(r.nav.component_candidates(ref, webspace_id="desktop", include_runtime_entrypoints=True)
                     for ref in refs[:3])
    reads = []
    original = ApplicationNavigationProjection._read
    @contextmanager
    def counted(owner):
        reads.append(True)
        with original(owner) as con:
            yield con
    with monkeypatch.context() as guard:
        guard.setattr(ApplicationNavigationProjection, "_read", counted)
        result = r.nav.scenario_open_candidates(refs, webspace_id="desktop", expected_cut=cut)
    assert reads == [True]
    assert result.records == expected and result.unavailable_refs == (refs[-1],)
    assert expected[0].selections and expected[1].installations and not expected[2].selections

    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: r.state))
    # Candidate reuse is a private observation, bound to the exact scope
    # and query shape; the selected native/release authority is still read.
    with pytest.raises(TrialRuntimeUnavailable, match="observation scope changed"):
        runtime_selection.selected_application(ctx, "other-room", "scenario", "editor",
            workspace_is_dev=False, require_addressed=True, candidate_observation=expected[0],
            component_observation=[], authority_observation=[])
    with pytest.raises(TrialRuntimeUnavailable, match="observation scope changed"):
        runtime_selection.selected_application(ctx, "desktop", "scenario", "other_screen",
            workspace_is_dev=False, require_addressed=True, candidate_observation=expected[0],
            component_observation=[], authority_observation=[])
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    with pytest.raises(NavigationProjectionUnavailable, match="component_projection_changed"):
        r.nav.scenario_open_candidates(refs, webspace_id="desktop", expected_cut=cut)


def test_addressed_identities_separate_target_from_shared_desktop_context(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import time
    from adaos.services.applications import lifecycle
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.scenario.webspace_components.container import WebspaceRuntimeContainer
    from adaos.services.workspaces import index
    from adaos.services.yjs.scenario_projection import projection_scope

    store = ApplicationStore(tmp_path)
    for name in ("first", "second"):
        app = application(name, name)
        item = release(app, name)
        store.save_application(app, expected_revision=0)
        store.put_release(item)
        store.set_channel(name, "stable", item.release_digest, expected_release_digest=None)
        store.save_installation(installation(item), expected_revision=0)
    registry = ApplicationRegistryProjection(tmp_path)
    registry.navigation.rebuild(store)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, scenarios_dir=lambda: tmp_path/"scenarios"))
    monkeypatch.setattr(runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime, "_RUNTIME", WebspaceRuntimeContainer.create_default())
    monkeypatch.setattr(runtime, "_skill_sources_fingerprint_for_materialization", lambda _: "shared-skills")
    monkeypatch.setattr(runtime, "_scenario_source_fingerprint_for_materialization", lambda name, **_: "source:"+name)
    row = index.WebspaceManifest("desktop", str(tmp_path / "desktop.yjs"), 0,
                                 kind="workspace", source_mode="workspace")
    monkeypatch.setattr(index, "observe_workspace_manifest", lambda _: row)
    contexts: list[dict] = [{}, {}]
    identities = [
        runtime._scenario_switch_materialization_identity(
            webspace_id="desktop", scenario_id=name, source_mode="workspace",
            retention_sink=context, require_addressed=True,
        ) for name, context in zip(("first", "second"), contexts)
    ]
    assert all(identities) and all(contexts)
    left, right = identities
    assert left["application_id"] == "first" and right["application_id"] == "second"
    assert left["dependencies_fingerprint"] != right["dependencies_fingerprint"]
    assert left["key"] != right["key"]
    assert "shared_projection_context" not in left and "shared_projection_context" not in right
    assert contexts[0]["fingerprint"] == contexts[1]["fingerprint"]
    assert contexts[0]["identity_key_hash"] == left["key_hash"]
    assert contexts[1]["identity_key_hash"] == right["key_hash"]
    cut = registry.navigation.shared_render_cut()
    assert projection_scope(left, "workspace", shared_context=contexts[0], current_shared_cut=cut) == projection_scope(
        right, "workspace", shared_context=contexts[1], current_shared_cut=cut,
    )
    assert projection_scope(left, "workspace") != projection_scope(right, "workspace")
    assert projection_scope(left, "workspace", shared_context=contexts[1], current_shared_cut=cut) == projection_scope(left, "workspace")

    # A new access observation cuts document retention but cannot evict an
    # otherwise identical immutable memory/disk materialization identity.
    from adaos.domain.application_access import ApplicationAccessGrant
    grant = ApplicationAccessGrant(
        grant_id="appgrant.fixture", subject_ref="user:fixture", application_id="first",
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    )
    store.save_application_access_grant(grant, expected_revision=0)
    fresh = {}
    assert runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="first", source_mode="workspace",
        retention_sink=fresh, require_addressed=True,
    ) == left
    assert fresh["cut"] != contexts[0]["cut"]

    # A trial's wall-clock admission is a shared render dependency even if
    # the registry owner does not change at its deadline.
    trial = application("trial", "trial")
    trial_release = release(trial, "trial")
    store.save_application(trial, expected_revision=0)
    store.put_release(trial_release)
    store.save_runtime_selection(selection(trial_release), expected_revision=0)
    now = time.time()
    expiry = now + 60
    admission = {
        "admission": "admitted", "reason": "TrialActive", "admission_kind": "temporary_trial",
        "expires_at": datetime.fromtimestamp(expiry, timezone.utc).isoformat(), "remaining_seconds": 60,
    }
    monkeypatch.setattr(lifecycle, "observe_runtime_admission", lambda *_a, **_kw: dict(admission))
    with_trial = {}
    assert runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="first", source_mode="workspace",
        retention_sink=with_trial, require_addressed=True,
    )
    assert with_trial["valid_until"] == pytest.approx(expiry)
    trial_cut = registry.navigation.shared_render_cut()
    admission.update(admission="expired", reason="TrialExpired", remaining_seconds=0)
    monkeypatch.setattr(time, "time", lambda: expiry + 2)
    expired = {}
    assert runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="first", source_mode="workspace",
        retention_sink=expired, require_addressed=True,
    )
    assert registry.navigation.shared_render_cut() == trial_cut
    assert expired["fingerprint"] != with_trial["fingerprint"]
    assert expired["valid_until"] is None


def test_prepared_release_identity_and_selected_entrypoints_are_not_dev(registry, monkeypatch):
    r = registry
    prepared = r.nav.release_interface(r.app.application_id, r.beta.release_digest)
    assert prepared == prepare_release_interface(r.beta)
    assert valid_prepared_interface(prepared)
    assert prepared["entrypoint_status"] == "exact"
    assert prepared["entrypoints"] == [
        {"entrypoint_id": "main", "presentation_ref": "scenario:editor", "default": True}
    ]
    prepared["entrypoints"].clear()
    with monkeypatch.context() as repeated:
        repeated.setattr(registry_navigation, "valid_prepared_interface",
                         lambda *_: pytest.fail("revalidated the identical interface payload"))
        assert r.nav.release_interface(r.app.application_id, r.beta.release_digest)["entrypoints"]
    r.store.save_application(replace(r.app, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:dev_new"},
    )), expected_revision=1)

    def explode(*args, **kwargs):
        pytest.fail("addressed lookup enumerated unrelated authority")

    monkeypatch.setattr(ApplicationStore, "list_applications", explode)
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", explode)
    monkeypatch.setattr(ApplicationStore, "list_installations", explode)
    monkeypatch.setattr(ApplicationStore, "_entrypoint_index_for_paths", explode)
    monkeypatch.setattr(runtime_selection, "_trial_selection_fingerprint", explode)
    assert r.store.application_ids_for_entrypoint("scenario:dev_new") == ("sample",)
    assert r.store.application_ids_for_entrypoint("scenario:editor") == ()
    assert r.store.runtime_application_ids_for_entrypoint("scenario:editor") == ("sample",)
    assert r.store.runtime_application_ids_for_entrypoint("scenario:dev_new") == ()
    assert r.store.runtime_application_ids_for_entrypoint("scenario:helper") == ()
    assert r.store.release_has_runtime_entrypoint("sample", r.beta.release_digest, "scenario:editor")
    assert not r.store.release_has_runtime_entrypoint("sample", r.beta.release_digest, "scenario:helper")

    # Supporting components can be materialized, but are not launch entrypoints.
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: r.state))
    selected = runtime_selection.selected_application(ctx, "desktop", "scenario", "helper", workspace_is_dev=False)
    assert selected.release_digest == r.beta.release_digest
    assert runtime_selection.selected_application(ctx, "other", "scenario", "helper", workspace_is_dev=False) is None


def test_bound_trial_source_reobserves_only_the_current_prepared_owner(registry, monkeypatch):
    from adaos.services.scenario import webspace_runtime

    r = registry
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: r.state))
    room, scenario = "desktop", "editor"
    observe = lambda: runtime_selection.addressed_scenario_release_observation(
        ctx, room, scenario, workspace_is_dev=False, open_destination=False,
    )
    bound = observe()
    assert bound is not None and bound.component_cut is not None

    other = r.store.save_application(application("neighbor", "elsewhere"), expected_revision=0)
    other_release = r.store.put_release(release(other, "elsewhere"))
    r.store.save_runtime_selection(selection(other_release, room=room), expected_revision=0)
    current = observe()
    assert current.component_cut != bound.component_cut and current.digest == bound.digest

    exact_sources = []
    runtime = SimpleNamespace(component=lambda kind, identity: (kind, identity), verified_source=exact_sources.append)
    resolved = []

    def resolve(context, candidate, release_digest, *, application_id):
        assert context is ctx
        resolved.append((candidate, release_digest, application_id))
        return runtime

    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_selection.NativeTrialRuntime, "resolve", resolve)
    monkeypatch.setattr(runtime_selection, "selected_trial", lambda *_: pytest.fail("opened the native Trial inventory"))
    assert webspace_runtime._scenario_exists_in_webspace(scenario, space="workspace", webspace_id=room,
        workspace_is_dev=False, require_admission=True, bound_trial=bound)
    assert resolved == [(r.beta.accepted_candidate_id, r.beta.release_digest, r.app.application_id)]
    assert exact_sources == [("scenario", "editor")]


def test_catalog_candidate_read_logs_sqlite_open_and_read_phases(registry, monkeypatch):
    from adaos.services.applications import read_observation

    messages = []

    def capture(message, *args):
        messages.append(message % args)

    monkeypatch.setattr(read_observation._log, "debug", capture)
    monkeypatch.setattr(read_observation._log, "info", capture)

    page = registry.nav.catalog_candidates(
        installed_only=False,
        catalog_only=False,
        available_only=False,
        include_projects=False,
        owner_application_id="",
        query="",
        offset=0,
        limit=10,
        local_publisher_ref="subnet:publisher",
    )

    assert page is not None
    assert len(messages) == 1
    assert "operation=application_registry.catalog_candidates" in messages[0]
    assert "apreg.sqlite_open" in messages[0]
    assert "apreg.sqlite_read" in messages[0]
    cpu_timings = messages[0].partition("phase_thread_cpu_ms=")[2].partition(" phases_ms=")[0]
    assert "'apreg.sqlite_open':" in cpu_timings
    assert "'apreg.sqlite_read':" in cpu_timings
    assert "subnet:publisher" not in messages[0]


@pytest.mark.parametrize(
    ("lookup", "source"),
    [
        ("application_ids_for_entrypoint", "definition_candidates"),
        ("runtime_application_ids_for_entrypoint", "runtime_candidates"),
    ],
)
def test_unprepared_entrypoint_compatibility_scan_reports_slow_source(registry, monkeypatch, lookup, source):
    r = registry
    warnings = []
    clock_values = iter((1.0, 1.3))
    monkeypatch.setattr(r.store, "_navigation_projection", lambda: SimpleNamespace(
        lookup=lambda *_args, **_kwargs: None,
    ))
    monkeypatch.setattr(r.store, "_entrypoint_index_for_paths", lambda *_args: ("sample",))
    monkeypatch.setattr(store_module._log, "warning", lambda message, *args: warnings.append(message % args))

    key = f"{source}.unprepared_fallback"
    before = r.nav.diagnostics()["process_lookup_counts"].get(key, 0)
    if lookup == "runtime_application_ids_for_entrypoint":
        with pytest.raises(RuntimeChannelConflict, match="projection is not prepared"):
            r.store.runtime_application_ids_for_entrypoint("scenario:editor", require_addressed=True)
        assert r.nav.diagnostics()["process_lookup_counts"].get(key, 0) == before
    with monkeypatch.context() as clock:
        clock.setattr(store_module.time, "perf_counter", lambda: next(clock_values))
        assert getattr(r.store, lookup)("scenario:editor") == ("sample",)
    assert r.nav.diagnostics()["process_lookup_counts"][key] == before + 1
    assert len(warnings) == 1
    assert f"source={source}" in warnings[0]
    assert "candidate_paths=1" in warnings[0]


def test_selected_release_and_installation_edges_follow_owner_changes(registry):
    r = registry
    stable = release(r.app, "stable_screen", version="0.9.0")
    r.store.put_release(stable)
    baseline = installation(stable)
    r.store.save_installation(baseline, expected_revision=0)
    before = r.nav.component_candidates("scenario:stable_screen", webspace_id="other")
    assert [item.release_digest for item in before.installations] == [stable.release_digest]
    r.store.save_runtime_selection(selection(r.beta, room="other"), expected_revision=0, join_existing=True)
    assert r.nav.component_candidates("scenario:editor", webspace_id="other").selections[0].release_digest == r.beta.release_digest
    # One channel change replaces all selected placements, not another app.
    r.store.save_runtime_selection(selection(stable, revision=2, trial=False), expected_revision=1)
    assert r.nav.lookup("scenario:editor", runtime=True) == ()
    assert r.nav.lookup("scenario:stable_screen", runtime=True) == ("sample",)
    assert r.nav.component_candidates("scenario:stable_screen", webspace_id="other").selections[0].revision == 2
    ApplicationRuntimeChannel(r.state, "sample").retire()
    assert not r.nav.lookup("scenario:stable_screen", runtime=True)
    assert r.nav.component_candidates("scenario:stable_screen", webspace_id="desktop").installations
    r.store.save_installation(replace(baseline, revision=2, status="removed"), expected_revision=1)
    assert not r.nav.component_candidates("scenario:stable_screen", webspace_id="desktop").installations
    assert r.nav.diagnostics()["pending_intents"] == 0


def test_failed_before_effect_has_addressed_dirty_intent_and_recovers(registry, monkeypatch):
    r = registry
    other = application("unrelated", "other_screen")
    r.store.save_application(other, expected_revision=0)
    updated = replace(r.app, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:next_editor"},
    ))
    with monkeypatch.context() as patch:
        patch.setattr(store_module, "atomic_write_json",
                      lambda *args, **kwargs: (_ for _ in ()).throw(OSError("simulated before-effect failure")))
        with pytest.raises(OSError, match="before-effect"):
            r.store.save_application(updated, expected_revision=1)
    assert r.store.get_application("sample").revision == 1
    for ref in ("scenario:editor", "scenario:next_editor"):
        with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
            r.nav.lookup(ref, runtime=False)
    assert r.nav.lookup("scenario:other_screen", runtime=False) == ("unrelated",)
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.nav.lookup("scenario:editor", runtime=False) == ("sample",)
    assert r.nav.lookup("scenario:next_editor", runtime=False) == ()


def test_committed_definition_does_not_report_failure_when_projection_is_pending(registry, monkeypatch):
    r = registry
    updated = replace(r.app, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:new_dev"},
    ))
    with monkeypatch.context() as patch:
        patch.setattr(ApplicationNavigationProjection, "_apply_definition",
                      lambda *args, **kwargs: (_ for _ in ()).throw(sqlite3.OperationalError("projection unavailable")))
        assert r.store.save_application(updated, expected_revision=1) == updated
    assert r.store.get_application("sample") == updated
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.store.application_ids_for_entrypoint("scenario:new_dev")
    assert r.nav.diagnostics()["pending_intents"] == 1
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.store.application_ids_for_entrypoint("scenario:new_dev") == ("sample",)
    assert r.store.runtime_application_ids_for_entrypoint("scenario:editor") == ("sample",)


def test_committed_channel_has_recoverable_projection_witness(registry, monkeypatch):
    r = registry
    new_release = release(r.app, "next_editor", version="1.1.0")
    r.store.put_release(new_release)
    target = selection(new_release, revision=2)
    with monkeypatch.context() as patch:
        patch.setattr(ApplicationNavigationProjection, "_apply_selection",
                      lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
        assert r.store.save_runtime_selection(target, expected_revision=1) == target
    assert r.store.get_runtime_selection("desktop", "sample") == target
    with pytest.raises(RuntimeChannelConflict, match="addressed_projection_pending"):
        r.store.runtime_application_ids_for_entrypoint("scenario:next_editor")
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.nav.component_candidates("scenario:editor", webspace_id="desktop")
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.nav.lookup("scenario:editor", runtime=True) == ()
    assert r.nav.lookup("scenario:next_editor", runtime=True) == ("sample",)


def test_release_projection_recovers_exact_immutable_witness(registry, monkeypatch):
    r = registry
    new_release = release(r.app, "new_release", version="2.0.0")
    with monkeypatch.context() as patch:
        patch.setattr(ApplicationNavigationProjection, "_put_interface",
                      lambda *args: (_ for _ in ()).throw(sqlite3.OperationalError("projection failed")))
        assert r.store.put_release(new_release) == new_release
    assert r.store.get_release("sample", new_release.release_digest) == new_release
    with pytest.raises(NavigationProjectionUnavailable, match="release_projection_pending"):
        r.nav.release_interface("sample", new_release.release_digest)
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.nav.release_interface("sample", new_release.release_digest) == prepare_release_interface(new_release)


def test_prepared_release_summary_is_detached_and_does_not_parse_release_again(registry, monkeypatch):
    from contextlib import contextmanager

    r = registry
    expected = release_summary_payload(r.beta.to_dict())
    original = store_module._read
    path = r.store._release_path("sample", r.beta.release_digest)

    def read(candidate):
        if candidate == path:
            pytest.fail("prepared current release summary reparsed immutable JSON")
        return original(candidate)

    monkeypatch.setattr(store_module, "_read", read)
    reader = r.nav._read
    queries = []

    @contextmanager
    def trace_read(*args, **kwargs):
        with reader(*args, **kwargs) as con:
            if con is not None:
                con.set_trace_callback(lambda sql: queries.append(sql) if "FROM application_release_interface" in sql else None)
            yield con

    monkeypatch.setattr(r.nav, "_read", trace_read)
    monkeypatch.setattr(r.store, "_navigation_projection", lambda: r.nav)
    summary = r.store.get_release_summary("sample", r.beta.release_digest)
    assert summary == expected
    summary["project_release"]["catalog"]["icon"] = "caller-change"
    assert r.store.get_release_summary("sample", r.beta.release_digest) == expected
    assert len(queries) == 2


def test_missing_release_source_does_not_look_like_current_prepared_summary(registry):
    r = registry
    r.store._release_path("sample", r.beta.release_digest).unlink()
    assert r.nav.prepared_release_summary("sample", r.beta.release_digest) is None
    with pytest.raises(FileNotFoundError):
        r.store.get_release_summary("sample", r.beta.release_digest)


def test_rebuild_prepares_only_exact_referenced_releases(registry, monkeypatch):
    r = registry
    stable = release(r.app, "stable", version="0.9.0")
    historic = release(r.app, "historical", version="0.1.0")
    for value in (stable, historic):
        r.store.put_release(value)
    r.store.save_installation(installation(stable), expected_revision=0)
    r.store.set_channel("sample", "stable", stable.release_digest, expected_release_digest=None)
    # Simulate a pre-compiler store. Only active/installed/channel refs need
    # to be prepared by the explicit recovery, not the release history.
    with sqlite3.connect(r.projection.db_path) as con:
        con.execute("DELETE FROM application_release_interface")
    monkeypatch.setattr(r.store, "list_releases", lambda *args: pytest.fail("rebuild opened release history"))
    receipt = r.nav.rebuild(r.store)
    assert receipt["prepared_referenced_releases"] == 2
    assert r.nav.release_interface("sample", stable.release_digest)
    assert r.nav.release_interface("sample", r.beta.release_digest)
    assert r.nav.release_interface("sample", historic.release_digest) is None


def test_unsealed_epoch_requires_authority_rebuild(registry):
    r = registry
    assert r.nav.interactive_navigation_readiness() == "ready"
    r.projection.start_epoch(runtime_instance_id="first")
    assert r.nav.interactive_navigation_readiness() == "preparing"
    r.nav.rebuild(r.store)
    assert r.nav.interactive_navigation_readiness() == "ready"
    assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)
    # The prior open epoch is deliberately not a reusable current view.
    r.projection.start_epoch(runtime_instance_id="crash-recovery")
    assert not r.projection.runtime_start_snapshot_trust_state()["trusted_snapshot"]
    assert r.nav.lookup("scenario:editor", runtime=True) is None
    assert r.nav.interactive_navigation_readiness() == "preparing"
    assert not r.nav.rebuild(r.store, only_if_unprepared=True).get("reused")
    assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)
    assert r.nav.interactive_navigation_readiness() == "ready"


@pytest.mark.parametrize("changed", [False, True])
def test_clean_restart_reuses_navigation_only_for_exact_native_sources(registry, monkeypatch, changed):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    neighbor = r.store.save_application(application("neighbor", "neighbor_screen"), expected_revision=0)
    r.nav.rebuild(r.store)
    stopped = r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    assert stopped["seal_status"] == "verification_deferred"
    if changed:
        # A restore while Core was offline can update the native authority
        # independently of the projection journal.
        updated = replace(application(presentation="new"), revision=2)
        r.store._current_path("definitions", "sample").write_text(json.dumps(updated.to_dict()), encoding="utf-8")
    else:
        monkeypatch.setattr(r.store, "read_navigation_definitions", lambda: pytest.fail("recompiled an unchanged navigation cut"))
    monkeypatch.setattr(r.store, "read_navigation_installations_and_grants",
                        lambda: pytest.fail("reconciled other owners for a definition-only change"))

    neighbor_path = r.store._current_path("definitions", neighbor.application_id)
    native_open = Path.open
    reads = []

    def observe_open(path, mode="r", *args, **kwargs):
        if path == neighbor_path and mode in {"rb", "r"}:
            reads.append(path)
        return native_open(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe_open)
    r.projection.start_epoch(runtime_instance_id="new")
    native_stat = Path.stat

    def observe_stat(path, *args, **kwargs):
        if path == neighbor_path:
            pytest.fail("the current definition must be opened directly during startup verification")
        return native_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", observe_stat)
    assert r.nav.interactive_navigation_readiness() == "preparing"
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert bool(result.get("reused")) is (not changed)
    assert reads == [neighbor_path]
    assert r.nav.lookup("scenario:new" if changed else "scenario:editor", runtime=False) == ("sample",)
    expected_mode = "definition_edits_reconciled" if changed else "source_witness_reused"
    assert r.nav.diagnostics()["last_preparation"]["mode"] == expected_mode
    assert r.nav.work_state() == "operations_unprepared"


@pytest.mark.parametrize("installation_changed", (False, True))
def test_closed_navigation_reuses_current_owner_definitions_when_other_sources_match(
    registry, monkeypatch, installation_changed,
):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    retired = r.store.save_application(application("retired", "retired_screen"), expected_revision=0)
    r.nav.rebuild(r.store)

    current = r.store.get_application("sample")
    r.store.save_application(replace(
        current, revision=current.revision + 1,
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:edited_screen"},),
    ), expected_revision=current.revision)
    r.store.save_application(application("new_app", "new_screen"), expected_revision=0)
    r.store.delete_unpublished_application(retired.application_id, expected_revision=retired.revision)
    if installation_changed:
        r.store.save_installation(installation(r.beta), expected_revision=0)
    r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)

    if not installation_changed:
        monkeypatch.setattr(r.store, "read_navigation_definitions",
                            lambda **_: pytest.fail("reconciled a complete owner-committed definition cut"))
    r.projection.start_epoch(runtime_instance_id="restarted")
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert bool(result.get("reused")) is (not installation_changed)
    assert result["definitions_reused"] == 2 and result["definitions_validated"] == 0
    assert r.nav.lookup("scenario:edited_screen", runtime=False) == ("sample",)
    assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)
    assert r.nav.lookup("scenario:new_screen", runtime=False) == ("new_app",)
    assert r.nav.lookup("scenario:retired_screen", runtime=False) == ()


def test_navigation_diagnostics_keep_the_preparation_cut_and_measured_phases(registry):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    rebuilt = r.nav.rebuild(r.store)
    last = r.nav.diagnostics()["last_preparation"]
    assert last["mode"] == "full_rebuild"
    assert last["epoch_id"] == previous["epoch_id"]
    assert last["generation"] == rebuilt["generation"]
    assert last["catalog_headers_written"] == rebuilt["definitions"]
    timings = last["phases_ms"]
    native_phases = ("definition_reads", "installation_and_grant_reads", "channel_reads",
                     "release_and_interface_reads", "source_digest_verification")
    assert all(timings[phase] >= 0 for phase in native_phases)
    assert sum(timings[phase] for phase in native_phases) == pytest.approx(timings["native_sources"], abs=.01)
    assert timings["projection_materialization"] >= 0

    r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    current = r.projection.start_epoch(runtime_instance_id="restarted")
    preparing = r.nav.diagnostics()
    assert preparing["status"] == "unprepared" and preparing["epoch_id"] == current["epoch_id"]
    assert preparing["last_preparation"] == last
    with pytest.raises(NavigationProjectionUnavailable, match="rebuild_cancelled"):
        r.nav.rebuild(r.store, only_if_unprepared=True, cancelled=lambda: True)
    assert r.nav.diagnostics()["last_preparation"] == last
    prepared = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert prepared["reused"] is True
    receipt = r.nav.diagnostics()["last_preparation"]
    assert receipt["mode"] == "source_witness_reused"
    assert receipt["epoch_id"] == current["epoch_id"]
    assert receipt["generation"] == prepared["generation"]
    assert receipt["catalog_headers_written"] == 0
    assert receipt["phases_ms"]["source_witness_verification"] >= 0


def test_restart_reconciles_a_committed_placement_without_a_second_source_scan(registry, monkeypatch):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    r.nav.rebuild(r.store)
    r.store.save_runtime_selection(selection(r.beta, room="another-desktop"), expected_revision=0)
    expected = {value.webspace_id: value for value in r.store.read_application_runtime_channel(r.app.application_id).placements}
    r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    r.projection.start_epoch(runtime_instance_id="restarted")

    source_digest = r.store.navigation_source_digest
    scans = []

    def observe_sources(*args, **kwargs):
        scans.append(kwargs.get("definition_digests"))
        return source_digest(*args, **kwargs)

    monkeypatch.setattr(r.store, "navigation_source_digest", observe_sources)
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert len(scans) == 1 and scans[0]
    assert result["definitions_reused"] == 1 and result["definitions_validated"] == 0
    assert {value.webspace_id: value for value in r.nav.selections_for_application(r.app.application_id)} == expected


@pytest.mark.parametrize("change", ["installation", "channel", "grant", "older_witness"])
def test_restart_reconciles_known_native_non_definition_changes(registry, monkeypatch, change):
    from adaos.domain.application_access import ApplicationAccessGrant

    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    r.nav.rebuild(r.store)
    if change == "older_witness":
        # A release before these source generations leaves the original
        # native verification path available on its first upgrade.
        with r.nav._write() as con:
            key = registry_navigation._NAVIGATION_WITNESS_META_KEY
            data = r.projection._get_meta(con, key)
            data.pop("non_definition_generation")
            data.pop("access_generation")
            r.projection._set_meta(con, key, data)

    if change in {"installation", "older_witness"}:
        r.store.save_installation(installation(r.beta), expected_revision=0)
    elif change == "channel":
        r.store.set_channel(r.app.application_id, "prerelease", r.beta.release_digest, expected_release_digest=None)
    else:
        r.store.save_application_access_grant(ApplicationAccessGrant(
            grant_id="appgrant.restart.fixture", subject_ref="user:fixture", application_id=r.app.application_id,
            application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
            issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
        ), expected_revision=0)

    r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    r.projection.start_epoch(runtime_instance_id="restarted")
    source_digest = r.store.navigation_source_digest
    scans = []

    def observe_sources(*args, **kwargs):
        scans.append(kwargs.get("definition_digests"))
        return source_digest(*args, **kwargs)

    monkeypatch.setattr(r.store, "navigation_source_digest", observe_sources)
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert len(scans) == (2 if change == "older_witness" else 1)
    assert scans[-1] and result["definitions_reused"] == 1 and result["definitions_validated"] == 0
    with r.nav._read() as con:
        row = con.execute("""SELECT installed, json_extract(payload_json,'$.channels.prerelease')
                             FROM application_index WHERE source_kind='application_store' AND application_id=?""",
                          (r.app.application_id,)).fetchone()
        if change in {"installation", "older_witness"}:
            assert row["installed"] == 1
        elif change == "channel":
            assert row[1] == r.beta.release_digest
    if change == "grant":
        references = r.nav.access_grant_references(r.app.application_id, "user:fixture")
        assert [ref.grant_id for ref in references] == ["appgrant.restart.fixture"]


@pytest.mark.parametrize("graceful", [True, False])
def test_startup_upgrades_navigation_database_missing_the_source_generation(registry, graceful):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    r.nav.rebuild(r.store)
    with r.nav._write() as con:
        key = registry_navigation._NAVIGATION_WITNESS_META_KEY
        witness = r.projection._get_meta(con, key)
        witness.pop("non_definition_generation")
        witness.pop("access_generation")
        r.projection._set_meta(con, key, witness)
    if graceful:
        r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    # This database has the current profile and indexes but predates the
    # additive source generation column.
    with closing(sqlite3.connect(r.projection.db_path)) as con, con:
        con.execute("ALTER TABLE application_navigation_state DROP COLUMN non_definition_generation")

    restarted = ApplicationRegistryProjection(r.state)
    restarted.start_epoch(runtime_instance_id="restarted")
    assert restarted.navigation.interactive_navigation_readiness() == "preparing"
    prepared = restarted.navigation.rebuild(r.store, only_if_unprepared=True)
    assert prepared["status"] == "ready"
    assert bool(prepared.get("reused")) is graceful
    assert restarted.navigation.lookup("scenario:editor", runtime=True) == (r.app.application_id,)
    with restarted.navigation._read() as con:
        witness = restarted._get_meta(con, key)
        assert witness["non_definition_generation"] == 0

    r.store.save_installation(installation(r.beta), expected_revision=0)
    with restarted.navigation._read() as con:
        assert restarted.navigation._state(con)["non_definition_generation"] == 1


def test_restart_keeps_source_reuse_for_a_new_unreferenced_release(registry, monkeypatch):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    r.nav.rebuild(r.store)
    r.store.put_release(release(r.app, "editor", version="3.0.0"))
    r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    r.projection.start_epoch(runtime_instance_id="restarted")
    monkeypatch.setattr(r.store, "read_navigation_installations_and_grants",
                        lambda: pytest.fail("reconciled unrelated owners for a release outside the navigation sources"))
    assert r.nav.rebuild(r.store, only_if_unprepared=True)["reused"] is True


def test_full_rebuild_keeps_empty_channel_revisions_and_pending_fence(registry):
    r = registry
    former = r.store.save_application(application("former", "former_screen"), expected_revision=0)
    prior_release = release(former, "former_screen")
    r.store.put_release(prior_release)
    prior_placement = selection(prior_release)
    r.store.save_runtime_selection(prior_placement, expected_revision=0)
    channel = ApplicationRuntimeChannel(r.state, former.application_id)
    channel.retire()
    retired = channel.read_snapshot()
    identity = r.store._selection_identity(prior_placement.webspace_id, former.application_id)
    store_module.atomic_write_json(r.store._current_path("runtime_selections", identity), prior_placement.to_dict())
    with sqlite3.connect(channel.path) as con:
        con.execute("CREATE TABLE transitions (completed INTEGER, document TEXT)")
        con.execute("INSERT INTO transitions VALUES (0, ?)", (json.dumps({"operation_id": "pending-retirement"}),))

    result = r.nav.rebuild(r.store)
    assert result["pending_runtime_fences"] == 1
    assert prior_placement not in r.store.list_runtime_selections()
    with r.nav._read() as con:
        entry = con.execute("""SELECT edition_revision,placements_revision,payload_json,transition_pending
                               FROM application_selected_edition_index WHERE application_id=?""",
                            (former.application_id,)).fetchone()
        assert tuple(entry) == (retired.edition_revision, retired.placements_revision, None, 1)
        assert not con.execute("SELECT 1 FROM application_selected_placement_index WHERE application_id=?",
                               (former.application_id,)).fetchone()


@pytest.mark.parametrize("cut", ["sealed", "unsealed", "damaged_fence"])
def test_runtime_channel_rebuild_checks_native_bytes_and_preserves_a_retired_fence(registry, monkeypatch, cut):
    r = registry
    before = r.projection.start_epoch(runtime_instance_id="previous-native-channels")
    former = r.store.save_application(application("former", "former_screen"), expected_revision=0)
    prior_release = r.store.put_release(release(former, "former_screen"))
    prior_placement = selection(prior_release)
    r.store.save_runtime_selection(prior_placement, expected_revision=0)
    retired = ApplicationRuntimeChannel(r.state, former.application_id)
    retired.retire()
    identity = r.store._selection_identity(prior_placement.webspace_id, former.application_id)
    store_module.atomic_write_json(r.store._current_path("runtime_selections", identity), prior_placement.to_dict())
    with closing(sqlite3.connect(retired.path)) as con, con:
        con.execute("CREATE TABLE transitions (completed INTEGER, document TEXT)")
        con.execute("INSERT INTO transitions VALUES (0, ?)", (json.dumps({"operation_id": "pending-retirement"}),))
    expected_retired = retired.read_snapshot()
    assert r.nav.rebuild(r.store)["runtime_channels_validated"] == 2
    if cut == "damaged_fence":
        with r.nav._write() as con:
            con.execute("""UPDATE application_selected_edition_index SET transition_pending=0
                           WHERE application_id=?""", (former.application_id,))
    if cut != "unsealed":
        r.projection.seal_epoch(before["epoch_id"], verify_snapshot=False)

    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    first = channel.read_snapshot()
    moved = replace(first.placements[0], webspace_id="new-native-room")
    newer = replace(first, placements=(moved,), placements_revision=first.placements_revision + 1,
                    placement_generations=((moved.webspace_id, first.placements_revision + 1),))
    with closing(sqlite3.connect(channel.path)) as con, con:
        con.execute("UPDATE channel SET document=? WHERE id=1", (channel._encode_snapshot(newer),))
    r.projection.start_epoch(runtime_instance_id="restart-native-channels")

    native_connect = sqlite3.connect
    opened = []

    def observe_connect(database, *args, **kwargs):
        if "/runtime_channels/" in str(database).replace("\\", "/"):
            opened.append(database)
        return native_connect(database, *args, **kwargs)

    with monkeypatch.context() as native:
        native.setattr(sqlite3, "connect", observe_connect)
        result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert len(opened) == result["runtime_channels_validated"] == (1 if cut == "sealed" else 2)
    assert any(channel.path.name in str(address) for address in opened)
    assert result["runtime_channel_rows_retained"] == result["runtime_channels_reused"] == int(cut == "sealed")
    assert result["pending_runtime_fences"] == 1
    assert r.nav.selections_for_application(r.app.application_id) == (moved,)
    assert r.nav.selections_for_application(former.application_id) == ()
    with r.nav._read() as con:
        row = con.execute("""SELECT edition_revision,placements_revision,payload_json,transition_pending
                             FROM application_selected_edition_index WHERE application_id=?""",
                          (former.application_id,)).fetchone()
    assert tuple(row) == (expected_retired.edition_revision, expected_retired.placements_revision, None, 1)


def test_runtime_channel_rebuild_observes_wal_state_instead_of_reusing_the_main_file(registry):
    r = registry
    before = r.projection.start_epoch(runtime_instance_id="rollback-channel")
    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    original = channel.read_snapshot()
    moved = replace(original.placements[0], webspace_id="wal-room")
    newer = replace(original, placements=(moved,), placements_revision=original.placements_revision + 1,
                    placement_generations=((moved.webspace_id, original.placements_revision + 1),))
    assert r.nav.rebuild(r.store)["runtime_channels_validated"] == 1
    r.projection.seal_epoch(before["epoch_id"], verify_snapshot=False)

    with closing(sqlite3.connect(channel.path)) as owner:
        assert owner.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        owner.execute("UPDATE channel SET document=? WHERE id=1", (channel._encode_snapshot(newer),))
        owner.commit()
        assert channel.path.with_suffix(".sqlite3-wal").is_file()
        r.projection.start_epoch(runtime_instance_id="wal-channel")
        observed = r.nav.rebuild(r.store, only_if_unprepared=True)
        assert observed["runtime_channels_reused"] == 0
        assert observed["runtime_channels_validated"] == 1
        assert r.nav.selections_for_application(r.app.application_id) == (moved,)
        with r.nav._read() as con:
            assert con.execute("SELECT COUNT(*) FROM application_runtime_channel_source").fetchone()[0] == 0


@pytest.mark.parametrize("new_file", ["another.sqlite3", "journal"], ids=["new-channel", "new-sidecar"])
def test_navigation_source_digest_rejects_a_moving_channel_directory(registry, monkeypatch, new_file):
    r = registry
    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    if new_file == "journal":
        changed_path = channel.path.with_suffix(".sqlite3-journal")
    else:
        changed_path = channel.path.parent / new_file
    native_open = Path.open

    def open_with_directory_change(path, *args, **kwargs):
        if path == channel.path and not changed_path.exists():
            changed_path.write_bytes(b"new channel directory member")
        return native_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_with_directory_change)
    assert r.store.navigation_source_digest(((r.app.application_id, r.beta.release_digest),)) is None
    assert changed_path.is_file()


@pytest.mark.parametrize("cut", ["external", "native_commit", "unsealed"])
def test_catalog_rebuild_reuses_validated_native_channel_pointers(registry, monkeypatch, cut):
    r = registry
    store = r.store
    prior = r.projection.start_epoch(runtime_instance_id="previous-channel-pointers")
    upcoming = store.put_release(release(r.app, "editor", version="8.0.0"))
    former = store.set_channel(r.app.application_id, "stable", r.beta.release_digest, expected_release_digest=None)
    sibling = store.save_application(application("neighbor", "neighbor_screen"), expected_revision=0)
    other_release = store.put_release(release(sibling, "neighbor_screen"))
    store.set_channel(sibling.application_id, "stable", other_release.release_digest, expected_release_digest=None)
    assert r.nav.rebuild(store)["channel_sets_validated"] == 2
    if cut == "native_commit":
        store.set_channel(r.app.application_id, "stable", upcoming.release_digest,
                          expected_release_digest=r.beta.release_digest)
    if cut != "unsealed":
        r.projection.seal_epoch(prior["epoch_id"], verify_snapshot=False)
    if cut != "native_commit":
        store_module.atomic_write_json(store._channel_path(r.app.application_id), {
            **former, "revision": former["revision"] + 1, "channels": {"stable": upcoming.release_digest},
        })

    r.projection.start_epoch(runtime_instance_id="restarted-channel-pointers")
    validated = []
    validate = ApplicationStore._validate_channel_set

    def observe_validation(payload, **options):
        validated.append(payload["application_id"])
        return validate(payload, **options)

    monkeypatch.setattr(ApplicationStore, "_validate_channel_set", staticmethod(observe_validation))
    result = r.nav.rebuild(store, only_if_unprepared=True)
    expected = {"external": {r.app.application_id}, "native_commit": set(),
                "unsealed": {r.app.application_id, sibling.application_id}}[cut]
    assert set(validated) == expected
    assert len(validated) == result["channel_sets_validated"] == len(expected)
    assert result["channel_sets_reused"] == 2 - len(expected)
    with r.nav._read() as con:
        rows = con.execute("""SELECT application_id,stable_release_digest FROM application_index
                             WHERE source_kind=? ORDER BY application_id""", (APPLICATION_STORE_SOURCE_KIND,)).fetchall()
    assert dict(rows) == {sibling.application_id: other_release.release_digest, r.app.application_id: upcoming.release_digest}


def test_native_channel_preparation_checks_installed_applications_first(registry, monkeypatch):
    r = registry
    store = r.store
    store.save_installation(installation(r.beta), expected_revision=0)
    store.set_channel(r.app.application_id, "stable", r.beta.release_digest, expected_release_digest=None)
    former = store.save_application(application("former", "former_screen"), expected_revision=0)
    former_release = store.put_release(release(former, "former_screen"))
    store.set_channel(former.application_id, "stable", former_release.release_digest, expected_release_digest=None)
    store.save_runtime_selection(selection(former_release), expected_revision=0)
    ApplicationRuntimeChannel(r.state, former.application_id).retire()
    runtime = ApplicationRuntimeChannel(r.state, r.app.application_id).path
    publisher = store._channel_path(r.app.application_id)
    preferred = {runtime, publisher}
    native_glob = Path.glob
    native_connect = sqlite3.connect
    native_validate = ApplicationStore._validate_channel_set
    runtime_opens = []
    publisher_reads = []

    def directory_order(path, pattern):
        entries = native_glob(path, pattern)
        if path in {runtime.parent, publisher.parent}:
            return iter(sorted(entries, key=lambda record: record in preferred))
        return entries

    def observe_connect(database, *args, **kwargs):
        if "/runtime_channels/" in str(database).replace("\\", "/"):
            runtime_opens.append(str(database))
        return native_connect(database, *args, **kwargs)

    def observe_validation(payload, **options):
        publisher_reads.append(payload["application_id"])
        return native_validate(payload, **options)

    monkeypatch.setattr(Path, "glob", directory_order)
    monkeypatch.setattr(sqlite3, "connect", observe_connect)
    monkeypatch.setattr(ApplicationStore, "_validate_channel_set", staticmethod(observe_validation))
    result = r.nav.rebuild(store)
    assert result["runtime_channels_validated"] == result["channel_sets_validated"] == 2
    assert runtime.name in runtime_opens[0]
    assert publisher_reads == [r.app.application_id, former.application_id]


def test_catalog_card_checkpoint_schema_upgrades_an_existing_navigation_projection(registry):
    r = registry
    native_channel = r.store.read_application_runtime_channel(r.app.application_id)
    r.projection.start_epoch(runtime_instance_id="upgraded-core")
    with sqlite3.connect(r.projection.db_path) as con:
        con.execute("ALTER TABLE application_navigation_state DROP COLUMN card_change_sequence")
        con.execute("DROP TABLE application_catalog_card_change")
        con.execute("UPDATE application_navigation_state SET profile_version=20 WHERE singleton=1")

    assert r.nav.rebuild(r.store, only_if_unprepared=True)["status"] == "ready"
    assert r.nav.lookup("scenario:editor", runtime=True) == (r.app.application_id,)
    assert r.store.read_application_runtime_channel(r.app.application_id) == native_channel
    with r.nav._read() as con:
        assert con.execute("SELECT card_change_sequence FROM application_navigation_state").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM application_catalog_card_change").fetchone()[0] == 0


@pytest.mark.parametrize("restart", ["graceful", "graceful_new_bytes", "graceful_corrupt_interface", "unsealed", "discarded"])
def test_restart_reconciles_catalog_headers_only_from_a_closed_profile(registry, monkeypatch, restart):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    unchanged = r.store.save_application(application("unchanged", "other"), expected_revision=0)
    removed = r.store.save_application(application("removed", "obsolete"), expected_revision=0)
    r.nav.rebuild(r.store)

    edited = replace(unchanged, revision=2, display={"title": "Saved before shutdown"})
    r.store.save_application(edited, expected_revision=unchanged.revision)
    with r.projection._connect() as con:
        # A distinct row ID detects a delete-and-reinsert of the unchanged entrypoint.
        con.execute("""UPDATE application_entrypoint_index SET rowid=10000
                       WHERE source_kind='application_store' AND application_id=?""", (unchanged.application_id,))
    if restart != "unsealed":
        sealed = r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
        assert sealed["seal_status"] == "verification_deferred"
    if restart == "discarded":
        assert r.projection.discard_snapshot(previous["epoch_id"])["status"] == "discarded"
    # The native cut must also discover a restore and deletion made while Core was stopped.
    sample = replace(r.app, revision=2, display={"title": "Restored offline"})
    r.store._current_path("definitions", sample.application_id).write_text(json.dumps(sample.to_dict()), encoding="utf-8")
    r.store._current_path("definitions", removed.application_id).unlink()
    if restart == "graceful_new_bytes":
        native = r.store._release_path(r.beta.application_id, r.beta.release_digest)
        native.write_bytes(native.read_bytes() + b"\r\n")
    if restart == "graceful_corrupt_interface":
        with r.projection._connect() as con:
            con.execute("""UPDATE application_release_interface SET payload_json='{}'
                           WHERE application_id=? AND release_digest=?""", (r.beta.application_id, r.beta.release_digest))
            con.execute("""UPDATE application_entrypoint_index SET presentation_ref='scenario:wrong'
                           WHERE source_kind='application_store' AND application_id=?""", (unchanged.application_id,))

    rebuilt = []
    insert = r.projection._insert_application_store_summary

    def observe_insert(con, payload, **kwargs):
        rebuilt.append(payload["application_id"])
        return insert(con, payload, **kwargs)

    monkeypatch.setattr(r.projection, "_insert_application_store_summary", observe_insert)
    compiled = []

    def observe_compile(release):
        compiled.append(release.release_digest)
        return prepare_release_interface(release)

    monkeypatch.setattr(registry_navigation, "prepare_release_interface", observe_compile)
    validated = []
    validate = Application.from_mapping

    def observe_validation(cls, payload):
        validated.append(payload["application_id"])
        return validate(payload)

    monkeypatch.setattr(Application, "from_mapping", classmethod(observe_validation))
    r.projection.start_epoch(runtime_instance_id="restarted")
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert result["status"] == "ready"
    assert sorted(validated) == ([sample.application_id] if restart.startswith("graceful")
                                 else [sample.application_id, unchanged.application_id])
    assert result["definitions_validated"] == len(validated)
    assert result["definitions_reused"] == 2 - len(validated)
    assert result["catalog_headers_written"] == len(rebuilt)
    assert rebuilt == ([sample.application_id] if restart.startswith("graceful")
                       else [sample.application_id, unchanged.application_id])
    assert result["reused_release_interfaces"] == (1 if restart == "graceful" else 0)
    assert compiled == ([] if restart == "graceful" else [r.beta.release_digest])
    assert r.nav.release_interface(r.beta.application_id, r.beta.release_digest, current_source=True) == prepare_release_interface(r.beta)
    with r.nav._read() as con:
        rows = con.execute("""SELECT application_id,title FROM application_index
            WHERE source_kind='application_store' ORDER BY application_id""").fetchall()
        assert dict(map(tuple, rows)) == {sample.application_id: "Restored offline",
                                         unchanged.application_id: "Saved before shutdown"}
        if restart in {"graceful", "graceful_new_bytes"}:
            retained = con.execute("""SELECT rowid FROM application_entrypoint_index
                WHERE source_kind='application_store' AND application_id=?""", (unchanged.application_id,)).fetchone()
            assert retained[0] == 10000
    assert r.nav.lookup("scenario:obsolete", runtime=False) == ()
    assert r.nav.lookup("scenario:other", runtime=False) == (unchanged.application_id,)
    assert r.nav.lookup("scenario:wrong", runtime=False) == ()


@pytest.mark.parametrize("stale", ("validator", "catalog"))
def test_closed_definition_reconciliation_revalidates_stale_evidence(registry, stale):
    r = registry
    previous = r.projection.start_epoch(runtime_instance_id="previous")
    r.nav.rebuild(r.store)
    # Advance a different source after preparation to exercise the per-record cut.
    r.store.save_application(application("neighbor"), expected_revision=0)
    r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    validation = r.nav.current_record_validation_source("sample", ApplicationRecordFact.DEFINITION)
    with r.projection._connect() as con:
        if stale == "validator":
            con.execute("UPDATE validation_report SET validator_version='previous' WHERE source_id=?",
                        (validation.source_id,))
        else:
            con.execute("""UPDATE application_index SET payload_json=json_set(
                          payload_json,'$.application.display.title','Damaged')
                          WHERE source_kind='application_store' AND application_id='sample'""")
    r.projection.start_epoch(runtime_instance_id="restarted")
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert result["definitions_validated"] == 1
    assert result["definitions_reused"] == 1
    current = "sha256:" + hashlib.sha256(validation.path.read_bytes()).hexdigest()
    assert r.nav.observe_source_validation(validation, current)["status"] == "current"
    with r.nav._read() as con:
        payload = con.execute("""SELECT json_extract(payload_json,'$.application.display.title')
                              FROM application_index WHERE source_kind='application_store' AND application_id='sample'""").fetchone()[0]
    assert payload == r.app.display["title"]


def test_definition_preparation_validates_selected_and_installed_applications_first(registry, monkeypatch):
    r = registry
    r.store.save_application(application("unbound"), expected_revision=0)
    installed = r.store.save_application(application("installed"), expected_revision=0)
    installed_release = r.store.put_release(release(installed))
    r.store.save_installation(installation(installed_release), expected_revision=0)

    validated = []
    validate = Application.from_mapping

    def observe_validation(cls, payload):
        validated.append(payload["application_id"])
        return validate(payload)

    monkeypatch.setattr(Application, "from_mapping", classmethod(observe_validation))
    assert r.nav.rebuild(r.store)["definitions_validated"] == 3
    assert set(validated[:2]) == {r.app.application_id, installed.application_id}
    assert validated[2:] == ["unbound"]


def test_navigation_rebuild_reuses_verified_native_source_bytes(registry, monkeypatch):
    from adaos.domain.application_access import ApplicationAccessGrant

    r = registry
    native_installation = r.store.save_installation(installation(r.beta), expected_revision=0)
    native_grant = r.store.save_application_access_grant(ApplicationAccessGrant(
        grant_id="appgrant.fixture", subject_ref="user:fixture", application_id=r.app.application_id,
        application_roles=(), permission_ceiling=(), explicit_denies=(), constraints={},
        issuer_ref="user:owner", reviewed_permission_profile_digest=digest("profile"),
    ), expected_revision=0)
    current = r.store._current_path("definitions", "sample")
    current.write_bytes(current.read_bytes() + b"\r\n")
    release = r.store._release_path("sample", r.beta.release_digest)
    release.write_bytes(release.read_bytes() + b"\r\n")
    installed = r.store._current_path("installations", native_installation.application_id)
    installed.write_bytes(installed.read_bytes() + b"\r\n")
    grant_path = r.store._current_path("application_access_grants", native_grant.grant_id)
    grant_path.write_bytes(grant_path.read_bytes() + b"\r\n")
    retained = r.store._current_path("definitions", "retained").with_name("previous.json")
    retained.parent.mkdir()
    retained.write_text("{}", encoding="utf-8")
    expected = r.store.navigation_source_digest([("sample", r.beta.release_digest)])
    assert expected is not None
    native_open = Path.open
    native_stat = Path.stat
    reads = []
    metadata_probes = []

    def observe_open(path, mode="r", *args, **kwargs):
        if path in (current, release, installed, grant_path) and mode in {"r", "rb"}:
            reads.append(path)
        return native_open(path, mode, *args, **kwargs)

    def observe_stat(path, *args, **kwargs):
        if path in (current, release):
            metadata_probes.append(path)
        return native_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe_open)
    monkeypatch.setattr(Path, "stat", observe_stat)
    rebuilt = r.nav.rebuild(r.store)
    assert rebuilt["definitions"] == 1
    assert rebuilt["installations"] == rebuilt["access_grants"] == 1
    assert all(reads.count(path) == 1 for path in (current, release, installed, grant_path))
    assert current not in metadata_probes
    with r.nav._read() as con:
        assert r.projection._get_meta(con, registry_navigation._NAVIGATION_WITNESS_META_KEY)["source_digest"] == expected
    assert r.nav.lookup("scenario:editor", runtime=False) == ("sample",)
    assert r.store.addressed_application_access_grants(r.app.application_id, native_grant.subject_ref) == (native_grant,)
    metadata_probes.clear()
    assert r.store._verified_release_record("sample", r.beta.release_digest)[0] == r.beta
    assert metadata_probes == []


def test_navigation_rebuild_refuses_a_misplaced_current_definition(registry):
    from adaos.services.applications.store import ApplicationStoreError

    r = registry
    current = r.store._current_path("definitions", "sample")
    misplaced = r.store._current_path("definitions", "other")
    misplaced.parent.mkdir()
    misplaced.write_bytes(current.read_bytes())
    with pytest.raises(ApplicationStoreError, match="Application path identity mismatch"):
        r.nav.rebuild(r.store)
    assert r.nav.interactive_navigation_readiness(require_prepared=True) == "preparing"


@pytest.mark.parametrize("cut", ["sealed", "unsealed", "explicit_rebuild", "damaged_installation"])
def test_installation_reconciliation_reuses_only_bound_native_records(registry, monkeypatch, cut):
    r = registry
    store = r.store
    previous = r.projection.start_epoch(runtime_instance_id="previous-installations")
    current = store.save_installation(installation(r.beta), expected_revision=0)
    retained = {}
    for app_id, status in (("current_neighbor", "active"), ("old_neighbor", "removed")):
        definition = store.save_application(application(app_id, app_id), expected_revision=0)
        accepted = store.put_release(release(definition, app_id))
        value = installation(accepted, status=status)
        retained[app_id] = store.save_installation(value, expected_revision=0)
    r.nav.rebuild(store)
    if cut == "damaged_installation":
        with r.nav._write() as con:
            con.execute("UPDATE application_installation_index SET status='active' WHERE application_id='old_neighbor'")
    if cut != "unsealed":
        r.projection.seal_epoch(previous["epoch_id"], verify_snapshot=False)
    changed = replace(current, revision=2, status="degraded")
    store_module.atomic_write_json(store._current_path("installations", changed.application_id), changed.to_dict())
    r.projection.start_epoch(runtime_instance_id="restart-installations")

    validations = []
    validate = ApplicationInstallation.from_mapping

    def observe_validation(cls, payload):
        validations.append(payload["application_id"])
        return validate(payload)

    monkeypatch.setattr(ApplicationInstallation, "from_mapping", classmethod(observe_validation))
    result = r.nav.rebuild(store, only_if_unprepared=cut != "explicit_rebuild")
    expected = {changed.application_id}
    if cut != "sealed":
        expected.add("old_neighbor")
    if cut in {"unsealed", "explicit_rebuild"}:
        expected.add("current_neighbor")
    assert set(validations) == expected
    assert len(validations) == result["installations_validated"] == len(expected)
    assert result["installations_reused"] == 3 - len(expected)
    assert result["installation_rows_retained"] == int(cut == "sealed")
    assert store.addressed_component_installations(frozenset({"scenario:editor"})) == (changed,)
    assert store.addressed_component_installations(frozenset({"scenario:current_neighbor"})) == (retained["current_neighbor"],)
    assert store.addressed_component_installations(frozenset({"scenario:old_neighbor"})) == ()


def test_current_catalog_and_explicit_repair_use_the_same_application_source(tmp_path):
    store = ApplicationStore(tmp_path)
    projection = ApplicationRegistryProjection(tmp_path)
    store.save_application(application(), expected_revision=0)

    def source():
        with projection.navigation._read() as con:
            return tuple(con.execute("""
                SELECT s.source_id,s.source_path FROM application_index a
                JOIN projection_source s ON s.source_id=a.source_id
                WHERE a.source_kind='application_store' AND a.application_id='sample'
                """).fetchone())

    source_id, source_path = source()
    assert Path(source_path) == store._current_path("definitions", "sample")
    # Explicit repair of an unprepared profile expands the same authority
    # into the catalog, with its own diagnostic path and validation report.
    projection.rebuild_application_store(store)
    assert source()[0] == source_id
    projection.navigation.rebuild(store)
    assert source() == (source_id, source_path)


def test_standalone_unprepared_navigation_retains_explicit_compatibility(tmp_path):
    store = ApplicationStore(tmp_path)
    projection = ApplicationRegistryProjection(tmp_path)
    assert projection.navigation.interactive_navigation_readiness() == "compatibility"
    assert projection.navigation.interactive_navigation_readiness(require_prepared=True) == "preparing"
    store.save_application(application(), expected_revision=0)
    assert projection.navigation.interactive_navigation_readiness() == "compatibility"
    assert projection.navigation.interactive_navigation_readiness(require_prepared=True) == "preparing"
    with sqlite3.connect(projection.db_path) as con:
        con.execute("UPDATE application_navigation_state SET ready=-1 WHERE singleton=1")
    assert projection.navigation.interactive_navigation_readiness() == "preparing"


def test_workspace_selection_read_does_not_open_unrelated_channels(registry, monkeypatch):
    import sqlite3

    r = registry
    other = application("other", "other_editor")
    other_release = release(other, "other_editor")
    r.store.save_application(other, expected_revision=0)
    r.store.put_release(other_release)
    r.store.save_runtime_selection(selection(other_release, room="other-room"), expected_revision=0)
    expected = r.store.get_runtime_selection("desktop", r.app.application_id)
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", lambda *_: pytest.fail("global selection enumeration"))
    original = ApplicationStore.get_runtime_selection
    reads = []
    def addressed(store, room, application_id):
        reads.append((room, application_id))
        return original(store, room, application_id)
    monkeypatch.setattr(ApplicationStore, "get_runtime_selection", addressed)
    with sqlite3.connect(ApplicationRuntimeChannel(r.state, other.application_id).path) as busy:
        busy.execute("BEGIN EXCLUSIVE")
        assert r.store.list_webspace_runtime_selections("desktop") == (expected,)
        assert r.store.list_webspace_runtime_selections("empty-room") == ()
    assert reads == [("desktop", r.app.application_id)]
    assert r.nav.diagnostics()["process_lookup_counts"]["workspace_selections.indexed"] >= 4


def test_placement_payloads_are_addressed_without_decoding_other_rooms(registry):
    r = registry
    first = r.store.get_runtime_selection("desktop", r.app.application_id)
    second = r.store.save_runtime_selection(selection(r.beta, room="other-room"), expected_revision=0)
    with r.nav._read() as con:
        rows = con.execute("""SELECT webspace_id,payload_json FROM application_selected_placement_index
            WHERE application_id=? ORDER BY webspace_id""", (r.app.application_id,)).fetchall()
        assert [(row["webspace_id"], json.loads(row["payload_json"])) for row in rows] == [
            (first.webspace_id, first.to_dict()), (second.webspace_id, second.to_dict())]
        assert con.execute("SELECT selections_json FROM application_selected_release_index WHERE application_id=?",
                           (r.app.application_id,)).fetchone()[0] == "[]"
    assert r.nav.selections_for_application(r.app.application_id) == (first, second)
    assert r.nav.component_candidates("skill:worker").selections == (first, second)
    # Even an invalid historical array is not a current input. Deliberately
    # damage a different room's derived row: this room can still be observed
    # exactly, but a read requesting that damaged row must fail closed.
    with r.nav._write() as con:
        con.execute("UPDATE application_selected_release_index SET selections_json='obsolete' WHERE application_id=?",
                    (r.app.application_id,))
        con.execute("UPDATE application_selected_placement_index SET payload_json='invalid' WHERE webspace_id='other-room'")
    assert r.nav.selections_for_webspace("desktop") == (first,)
    scoped = r.nav.component_candidates("skill:worker", webspace_id="desktop")
    assert scoped.selections == (first,)
    assert len(scoped.selected_editions) == 1
    assert r.nav.desktop_inventory(space="workspace", webspace_id="desktop").selections == (first,)
    logical = r.nav.component_candidates("skill:worker", include_placements=False)
    assert logical.selected_editions == scoped.selected_editions and not logical.selections
    for read in (
        lambda: r.nav.selections_for_webspace("other-room"),
        lambda: r.nav.component_candidates("skill:worker", webspace_id="other-room"),
        lambda: r.nav.component_candidates("skill:worker"),
        lambda: r.nav.selections_for_application(r.app.application_id),
    ):
        with pytest.raises(NavigationProjectionUnavailable, match="selected_placement_projection_invalid"):
            read()
    with r.nav._write() as con:
        con.execute("DELETE FROM application_selected_placement_index WHERE webspace_id='other-room'")
    with pytest.raises(NavigationProjectionUnavailable, match="application_selection_projection_inconsistent"):
        r.nav.selections_for_application(r.app.application_id)
    r.nav.rebuild(r.store)
    assert r.nav.selections_for_application(r.app.application_id) == (first, second)


def test_placement_payload_profile_upgrade_rebuilds_from_native_owner(registry):
    r = registry
    snapshot = r.store.read_application_runtime_channel(r.app.application_id)
    # Emulate the actual previous derived table layout/profile. No native
    # channel bytes change. The old projection cannot be used as current.
    with r.nav._write() as con:
        con.execute("ALTER TABLE application_selected_placement_index DROP COLUMN payload_json")
        con.execute("UPDATE application_selected_release_index SET selections_json=? WHERE application_id=?",
                    (json.dumps([item.to_dict() for item in snapshot.placements]), r.app.application_id))
        con.execute("UPDATE application_navigation_state SET profile_version=17 WHERE singleton=1")
    assert r.nav.selections_for_webspace("desktop") is None
    assert r.nav.selections_for_application(r.app.application_id) is None
    assert r.nav.component_candidates("skill:worker", webspace_id="desktop") is None
    with pytest.raises(NavigationProjectionUnavailable, match="workspace_selection_projection_unprepared"):
        r.store.list_webspace_runtime_selections("desktop", require_addressed=True)
    r.nav.rebuild(r.store)
    assert r.store.read_application_runtime_channel(r.app.application_id) == snapshot
    assert r.nav.selections_for_application(r.app.application_id) == snapshot.placements
    assert r.nav.selections_for_webspace("desktop") == snapshot.placements
    with r.nav._read() as con:
        assert con.execute("SELECT profile_version FROM application_navigation_state").fetchone()[0] == registry_navigation.NAVIGATION_PROFILE_VERSION
        assert con.execute("SELECT selections_json FROM application_selected_release_index").fetchone()[0] == "[]"


def test_placement_owner_commit_only_writes_changed_placement_rows(registry, monkeypatch):
    r = registry
    stable = release(r.app, "stable_screen", version="1.1.0")
    r.store.put_release(stable)
    original = ApplicationNavigationProjection._finish
    changes = []

    def traced(owner, intent, apply):
        def trace_rows(con):
            con.create_function("trace_placement_change", 2, lambda action, room: changes.append((action, room)))
            for action, ref in (("INSERT", "new"), ("UPDATE", "new"), ("DELETE", "old")):
                con.execute(f"""CREATE TEMP TRIGGER trace_placement_{action}
                    AFTER {action} ON application_selected_placement_index
                    BEGIN SELECT trace_placement_change('{action}', {ref}.webspace_id); END""")
            apply(con)
        return original(owner, intent, trace_rows)

    monkeypatch.setattr(ApplicationNavigationProjection, "_finish", traced)
    r.store.save_runtime_selection(selection(r.beta, room="other-room"), expected_revision=0)
    assert changes == [("INSERT", "other-room")]
    changes.clear()
    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placement("desktop"), expected_channel=snapshot.review_payload()) == "detached"
    assert changes == [("DELETE", "desktop")]
    changes.clear()
    # An actual edition change updates the remaining real placement.
    snapshot = channel.read_snapshot()
    channel.select(selection(stable, room="other-room", revision=2, trial=False),
                   expected_revision=1, expected_channel=snapshot.review_payload())
    assert changes == [("UPDATE", "other-room")]
    assert r.nav.selections_for_application(r.app.application_id) == channel.read_snapshot().placements


def test_workspace_selection_intent_covers_old_and_proposed_placements_without_blocking_others(registry):
    r = registry
    old = r.store.get_runtime_selection("desktop", r.app.application_id)
    proposed = replace(old, webspace_id="new-room")
    snapshot = r.store.read_application_runtime_channel(r.app.application_id).with_edition(proposed, (proposed,))
    descriptor = r.nav.prepare_selection_interface(snapshot)
    r.nav.begin_selection(snapshot, descriptor)
    for room in ("desktop", "new-room"):
        with pytest.raises(NavigationProjectionUnavailable, match="workspace_selection_projection_pending"):
            r.store.list_webspace_runtime_selections(room)
    assert r.store.list_webspace_runtime_selections("unrelated-room") == ()
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.store.list_webspace_runtime_selections("desktop") == (old,)
    assert r.store.list_webspace_runtime_selections("new-room") == ()


def test_workspace_selection_rechecks_actual_authority_and_legacy_unscoped_intents(registry, monkeypatch):
    r = registry
    original = r.store.get_runtime_selection
    old = original("desktop", r.app.application_id)
    def changing(room, application_id):
        value = original(room, application_id)
        # The read crossed a pending owner obligation. Returning the old
        # placement as current (or scanning all channels) would be incorrect.
        snapshot = r.store.read_application_runtime_channel(application_id)
        r.nav.begin_selection(snapshot, r.nav.prepare_selection_interface(snapshot))
        return value
    monkeypatch.setattr(r.store, "get_runtime_selection", changing)
    with pytest.raises(NavigationProjectionUnavailable, match="workspace_selection_projection_pending"):
        r.store.list_webspace_runtime_selections("desktop")
    monkeypatch.setattr(r.store, "get_runtime_selection", original)
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    # An interrupted pre-upgrade writer did not record placement refs.
    r.nav._begin(r.app.application_id, "selection")
    with pytest.raises(NavigationProjectionUnavailable, match="workspace_selection_projection_pending"):
        r.store.list_webspace_runtime_selections("unrelated-room")
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.store.list_webspace_runtime_selections("desktop") == (old,)


def test_unplaced_selected_edition_rebuild_and_interrupted_owner_obligation(registry, monkeypatch):
    r = registry
    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    current = channel.read_snapshot()
    unplaced = current.with_edition(current.selected_edition, ())
    # Lose the projection acknowledgement in the ordinary native last
    # detachment path, after the owner commit. No raw authority seeding.
    with monkeypatch.context() as scoped:
        scoped.setattr(type(r.nav), "finish_selection",
            lambda *_args, **_kw: (_ for _ in ()).throw(OSError("lost projection acknowledgement")))
        with pytest.raises(OSError, match="lost projection acknowledgement"):
            channel.detach_placement(current.placements[0], expected_channel=current.review_payload())
    # Lost projection acknowledgement: only the old placement's room is
    # dirty. A subsequent recovery reads the exact native edition.
    with pytest.raises(NavigationProjectionUnavailable, match="workspace_selection_projection_pending"):
        r.nav.selections_for_webspace("desktop")
    assert r.nav.selections_for_webspace("unrelated-room") == ()
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert r.store.read_application_runtime_channel(r.app.application_id) == unplaced
    for rebuild in (False, True):
        if rebuild:
            assert r.nav.rebuild(r.store)["selected_applications"] == 1
        assert r.nav.lookup("scenario:editor", runtime=True) == (r.app.application_id,)
        assert r.nav.selections_for_application(r.app.application_id) == ()
        assert r.nav.selections_for_webspace("desktop") == ()
        candidates = r.nav.component_candidates("skill:worker", installed_compatibility=True, include_placements=False)
        assert candidates.selected_editions == (unplaced.selected_edition,)
        assert candidates.selections == () and candidates.installations == ()
        assert r.nav.delivery_candidates("skill:worker").application_ids == (r.app.application_id,)
        assert r.store.list_source_applications("skill", "worker", require_addressed=True) == (r.app,)
        inventory = r.nav.desktop_inventory(space="workspace", webspace_id="unbound-room")
        assert inventory.selected_editions == (unplaced.selected_edition,)
        assert inventory.selections == ()
        assert (r.app.application_id, r.beta.release_digest) in inventory.releases
        # Both consumers use the same committed launcher basis. The pin
        # profile must not hydrate unrelated materialization catalog data.
        basis = r.nav.desktop_launcher_basis(space="workspace", webspace_id="unbound-room")
        assert (basis.installations, basis.selections, basis.selected_editions,
                basis.channel_application_ids, basis.pending_application_ids, basis.cut) == (
            inventory.installations, inventory.selections, inventory.selected_editions,
            inventory.channel_application_ids, inventory.pending_application_ids, inventory.cut)
        assert not hasattr(basis, "workspace_projects") and not hasattr(basis, "releases")
        with r.nav._read() as con:
            row = con.execute("SELECT payload_json,local_beta FROM application_index WHERE application_id=?",
                              (r.app.application_id,)).fetchone()
            header = json.loads(row["payload_json"])
            assert row["local_beta"] == 1 and header["runtime_selections"] == []
            assert header["selected_edition"] == unplaced.selected_edition.to_dict()
            assert header["edition_revision"] == unplaced.edition_revision
            assert header["placements_revision"] == unplaced.placements_revision
    # Explicit zero -> zero owner intent is scoped, not an old writer's
    # unknown membership change.
    r.nav.begin_selection(unplaced, r.nav.prepare_selection_interface(unplaced))
    assert r.nav.selections_for_webspace("desktop") == ()
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_projection_pending"):
        r.nav.desktop_launcher_basis(space="workspace", webspace_id="unbound-room")
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1


def test_cutover_final_commit_updates_index_without_releasing_pending_fence(registry):
    r = registry
    target_release = release(r.app, "promoted", version="1.1.0")
    r.store.put_release(target_release)
    channel = ApplicationRuntimeChannel(r.state, "sample")
    expected = channel.read()
    target = selection(target_release, revision=2, trial=False)
    def effect(_key):
        assert channel.pending_transitions()
        assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)
        assert r.nav.lookup("scenario:promoted", runtime=True) == ()
        return {"ok": True}
    result = ApplicationRuntimeTransition(channel).run(
        "test-cutover", contract_digest=digest("contract"), expected=expected,
        target=target, steps=(TransitionStep("verify", effect),),
    )
    assert result["completed"]
    assert not channel.pending_transitions()
    assert r.nav.lookup("scenario:editor", runtime=True) == ()
    assert r.nav.lookup("scenario:promoted", runtime=True) == ("sample",)


@pytest.mark.parametrize("interrupted_at", ["before_begin", "after_begin", "after_completion", "after_abort"])
def test_channel_fence_obligation_recovers_exact_native_outcome(registry, monkeypatch, interrupted_at):
    r = registry
    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    runner = ApplicationRuntimeTransition(channel)
    source = channel.read_snapshot()
    stable = release(r.app, "stable_screen", version="1.1.0")
    r.store.put_release(stable)
    contract = digest("fenced-transition")
    calls = []
    original_begin = ApplicationNavigationProjection.begin_selection
    original_finish = ApplicationNavigationProjection.finish_selection

    def begin(owner, snapshot, descriptor):
        intent = original_begin(owner, snapshot, descriptor)
        if interrupted_at == "before_begin":
            raise OSError("fixture interrupted before native commit")
        return intent

    def finish(owner, intent, snapshot, descriptor, *, transition_pending):
        if (interrupted_at == "after_begin" and transition_pending
                or interrupted_at in ("after_completion", "after_abort") and not transition_pending):
            raise OSError("fixture interrupted after native commit")
        return original_finish(owner, intent, snapshot, descriptor, transition_pending=transition_pending)

    def effect(key):
        calls.append(key)
        if interrupted_at == "after_abort":
            raise RuntimeError("fixture requests abort")
        return {"ok": True}

    kwargs = dict(contract_digest=contract, expected=source.placements,
                  expected_channel=source.review_payload(), target=selection(stable, revision=2, trial=False),
                  steps=(TransitionStep("apply", effect),))
    before_cut = r.nav.desktop_catalog_cut(space="workspace")
    with monkeypatch.context() as guard:
        guard.setattr(ApplicationNavigationProjection, "begin_selection", begin)
        guard.setattr(ApplicationNavigationProjection, "finish_selection", finish)
        if interrupted_at == "after_abort":
            with pytest.raises(RuntimeError, match="fixture requests abort"):
                runner.run("recover-fence", **kwargs)
            with pytest.raises(OSError, match="after native commit"):
                runner.abort("recover-fence", contract_digest=contract,
                            steps=(TransitionStep("verify-source", lambda _: {"ok": True}),))
        else:
            with pytest.raises(OSError, match="fixture interrupted"):
                runner.run("recover-fence", **kwargs)

    actual = channel.observe_snapshot()
    assert actual.transition_pending == (interrupted_at == "after_begin")
    assert actual.snapshot.selected_edition.release_digest == (
        stable.release_digest if interrupted_at == "after_completion" else r.beta.release_digest)
    with pytest.raises(NavigationProjectionUnavailable, match="desktop_catalog_projection_pending"):
        r.nav.desktop_catalog_cut(space="workspace")
    # Recover a projection fact, not the lifecycle effect.
    calls_before = tuple(calls)
    assert r.nav.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    assert tuple(calls) == calls_before
    inventory = r.nav.desktop_inventory(space="workspace", webspace_id="desktop")
    assert inventory.pending_application_ids == ({r.app.application_id} if actual.transition_pending else set())
    assert inventory.selections == actual.snapshot.placements
    # Losing an obligation before its native effect must not fabricate a
    # fence or invalidate the unchanged launcher content checkpoint.
    if interrupted_at == "before_begin":
        assert r.nav.desktop_catalog_cut(space="workspace") == before_cut
    else:
        assert r.nav.desktop_catalog_cut(space="workspace") != before_cut
    if interrupted_at in ("before_begin", "after_begin", "after_completion"):
        result = runner.run("recover-fence", **kwargs)
        assert result["completed"]
        assert len(calls) == 1
    else:
        assert runner.get("recover-fence")["aborted"]
        assert len(calls) == 1
    assert not channel.pending_transitions()
    assert r.nav.diagnostics()["pending_runtime_fences"] == 0


def test_pre_fence_projection_is_unprepared_until_native_rebuild(registry):
    r = registry
    channel = ApplicationRuntimeChannel(r.state, r.app.application_id)
    source = channel.read_snapshot()
    stable = release(r.app, "stable_screen", version="1.1.0")
    r.store.put_release(stable)
    def fail(_):
        raise RuntimeError("fixture interrupted")
    with pytest.raises(RuntimeError, match="fixture interrupted"):
        ApplicationRuntimeTransition(channel).run(
            "retained-fence", contract_digest=digest("retained"), expected=source.placements,
            expected_channel=source.review_payload(), target=selection(stable, revision=2, trial=False),
            steps=(TransitionStep("verify", fail),))
    # Simulate an earlier derived schema/profile, not an invented runtime
    # channel. A rebuild must read the independently retained native fence.
    with sqlite3.connect(r.projection.db_path) as con:
        con.execute("UPDATE application_navigation_state SET profile_version=18")
        con.execute("ALTER TABLE application_selected_edition_index DROP COLUMN transition_pending")
    assert r.nav.desktop_inventory(space="workspace", webspace_id="desktop") is None
    assert r.nav.desktop_catalog_cut(space="workspace") is None
    assert r.nav.rebuild(r.store)["pending_runtime_fences"] == 1
    assert r.nav.desktop_inventory(space="workspace", webspace_id="desktop").pending_application_ids == {r.app.application_id}
    assert channel.read_snapshot() == source


def test_missing_release_is_not_empty_component_authority(registry):
    r = registry
    other = application("missing", "other_screen")
    r.store.save_application(other, expected_revision=0)
    r.store.save_runtime_selection(RuntimeSelection(
        webspace_id="isolated", application_id=other.application_id, source="local_trial",
        release_digest=digest("absent"), runtime_root_ref="trial:missing", revision=1,
    ), expected_revision=0)
    assert r.nav.component_candidates("scenario:editor", webspace_id="desktop").selections
    with pytest.raises(NavigationProjectionUnavailable, match="selected_release_unresolved"):
        r.nav.component_candidates("skill:unknown", webspace_id="isolated")
    with pytest.raises(NavigationProjectionUnavailable, match="selected_release_unresolved"):
        r.nav.lookup("scenario:other_screen", runtime=True)
    assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)


def test_legacy_declaration_is_explicit_and_invalid_one_cannot_broaden(registry):
    r = registry
    legacy = release(r.app, "editor", version="0.8.0", declared=False)
    r.store.put_release(legacy)
    assert r.nav.release_interface("sample", legacy.release_digest)["entrypoint_status"] == "legacy"
    r.store.save_runtime_selection(selection(legacy, revision=2), expected_revision=1)
    assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)
    invalid = release(r.app, "editor", version="0.8.1", declared_ref="scenario:not_delivered")
    r.store.put_release(invalid)
    assert r.nav.release_interface("sample", invalid.release_digest)["entrypoint_status"] == "invalid"
    r.store.save_runtime_selection(selection(invalid, revision=3), expected_revision=2)
    with pytest.raises(NavigationProjectionUnavailable, match="invalid_release_entrypoint"):
        r.nav.lookup("scenario:editor", runtime=True)


def test_current_reverse_lookup_uses_wal_snapshot_and_ignores_unrelated_channel_lock(registry):
    r = registry
    other = application("unrelated", "other_screen")
    other_release = release(other, "other_screen")
    r.store.save_application(other, expected_revision=0)
    r.store.put_release(other_release)
    r.store.save_runtime_selection(selection(other_release), expected_revision=0)
    with sqlite3.connect(ApplicationRuntimeChannel(r.state, "unrelated").path) as channel_lock:
        channel_lock.execute("BEGIN EXCLUSIVE")
        with sqlite3.connect(r.projection.db_path) as writer:
            writer.execute("BEGIN IMMEDIATE")
            assert r.nav.lookup("scenario:editor", runtime=True) == ("sample",)
            assert r.nav.component_candidates("skill:worker", webspace_id="desktop").selections[0].application_id == "sample"


@pytest.mark.parametrize("after_effect", [False, True], ids=("before-commit", "after-commit"))
def test_interrupted_placement_recovers_only_the_addressed_workspace(registry, monkeypatch, after_effect):
    r = registry
    original_cut = r.nav.materialization_cut(space="workspace", webspace_id="desktop")
    assert original_cut is not None
    before = r.nav.diagnostics()
    code = """
from dataclasses import replace
from pathlib import Path
import os, sys
from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
from adaos.services.applications import registry_navigation
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

assert Path(registry_navigation.__file__).resolve() == Path(sys.argv[3])
channel = ApplicationRuntimeChannel(Path(sys.argv[1]), "sample")
prior = channel.read_snapshot()
if sys.argv[2] == "after":
    ApplicationNavigationProjection.finish_selection = lambda *args, **kwargs: os._exit(73)
else:
    ApplicationRuntimeChannel._encode_snapshot = staticmethod(lambda *args: os._exit(73))
channel.select(replace(prior.placements[0], webspace_id="neighbor"), expected_revision=0,
               join_existing=True, expected_edition_revision=prior.edition_revision)
raise AssertionError("crash point not reached")
"""
    loaded_module = Path(registry_navigation.__file__).resolve()
    env = dict(os.environ, PYTHONPATH=str(loaded_module.parents[3]),
               PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.run(
        [sys.executable, "-B", "-c", code, str(r.state), "after" if after_effect else "before", str(loaded_module)],
        env=env, capture_output=True, timeout=30,
    )
    assert child.returncode == 73, child.stderr.decode(errors="replace")
    with pytest.raises(NavigationProjectionUnavailable, match="workspace_selection_projection_pending"):
        r.nav.selections_for_webspace("neighbor")
    assert r.nav.materialization_cut_current(original_cut, space="workspace", webspace_id="desktop")

    def unexpected_release_read(*args):
        pytest.fail("recovering a placement read the unchanged release")

    monkeypatch.setattr(r.store, "get_release", unexpected_release_read)
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 0, "recovered": 0, "pending": 0}
    target = r.nav.selections_for_webspace("neighbor")
    assert bool(target) is after_effect
    assert target == tuple(item for item in r.store.read_application_runtime_channel("sample").placements
                           if item.webspace_id == "neighbor")
    assert r.nav.materialization_cut_current(original_cut, space="workspace", webspace_id="desktop")
    after = r.nav.diagnostics()
    assert after["change_sequence"] == before["change_sequence"] + int(after_effect)
    assert after["card_change_sequence"] == before["card_change_sequence"]


@pytest.mark.parametrize("after_effect", [False, True])
def test_abrupt_writer_exit_preserves_dirty_obligation(registry, after_effect):
    r = registry
    # The child owns only this synthetic fixture state. os._exit models a
    # process crash without Python cleanup or a graceful projection seal.
    code = """
from pathlib import Path
from dataclasses import replace
import os, sys
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications import store as module
from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
assert Path(module.__file__).resolve() == Path(sys.argv[3])
s = ApplicationStore(Path(sys.argv[1]))
a = s.get_application("sample")
if sys.argv[2] == "after":
    ApplicationNavigationProjection.finish_definition = lambda *args: os._exit(73)
else:
    module.atomic_write_json = lambda *args, **kwargs: os._exit(73)
s.save_application(replace(a, revision=2, entrypoints=(
    {"entrypoint_id": "main", "presentation_ref": "scenario:after_crash"},
)), expected_revision=1)
raise AssertionError("crash point not reached")
"""
    loaded_module = Path(store_module.__file__).resolve()
    env = dict(os.environ, PYTHONPATH=str(loaded_module.parents[3]),
               PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run(
        [sys.executable, "-B", "-c", code, str(r.state), "after" if after_effect else "before", str(loaded_module)],
        env=env, capture_output=True, timeout=30,
    )
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    assert r.store.get_application("sample").revision == (2 if after_effect else 1)
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.nav.lookup("scenario:after_crash", runtime=False)
    # A new runtime must not serve the interrupted snapshot as current.
    r.projection.start_epoch(runtime_instance_id="after-abrupt-exit")
    assert r.nav.lookup("scenario:editor", runtime=False) is None
    r.nav.rebuild(r.store)
    assert r.nav.lookup("scenario:editor", runtime=False) == (() if after_effect else ("sample",))
    assert r.nav.lookup("scenario:after_crash", runtime=False) == (("sample",) if after_effect else ())
    assert r.nav.diagnostics()["pending_intents"] == 0
    validation = r.nav.current_record_validation_source("sample", ApplicationRecordFact.DEFINITION)
    digest = "sha256:" + hashlib.sha256(validation.path.read_bytes()).hexdigest()
    binding = r.nav.observe_source_validation(validation, digest)["last_known_good_binding"]
    assert binding["status"] == "current" and binding["revision"] == (2 if after_effect else 1)


@pytest.mark.parametrize("fact", ["release", "channels"])
@pytest.mark.parametrize("after_effect", [False, True], ids=("before-commit", "after-commit"))
@pytest.mark.parametrize("restart", [False, True], ids=("addressed-replay", "new-epoch"))
def test_native_release_and_channel_writer_exit_settles_original_address(registry, fact, after_effect, restart):
    r = registry
    current = r.store.set_channel("sample", "stable", r.beta.release_digest, expected_release_digest=None)
    sibling = r.store.save_application(application("sibling", "sibling_screen"), expected_revision=0)
    sibling_release = r.store.put_release(release(sibling, "sibling_screen"))
    sibling_cut = r.nav.release_interface(sibling.application_id, sibling_release.release_digest, current_source=True)
    original_selection = r.nav.selections_for_webspace("desktop")
    candidate = release(r.app, "candidate_screen", version="1.1.0")
    payload = r.state / "child-release.json"
    payload.write_text(json.dumps(candidate.to_dict()), encoding="utf-8")
    if fact == "channels":
        r.store.put_release(candidate)

    program = """
from pathlib import Path
import json, os, sys
from adaos.domain.application import ApplicationRelease
from adaos.services.applications import store as native
from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

state, expected_module, fact, phase = sys.argv[1:]
assert Path(native.__file__).resolve() == Path(expected_module)
state = Path(state)
store = native.ApplicationStore(state)
value = ApplicationRelease.from_mapping(json.loads((state/'child-release.json').read_text(encoding='utf-8')))
if phase == 'after':
    def exit_after(*_args, **_kwargs):
        os._exit(73)
    target = 'finish_release' if fact == 'release' else 'finish_channels'
    setattr(ApplicationNavigationProjection, target, exit_after)
else:
    address = (store._release_path('sample', value.release_digest) if fact == 'release'
               else store._channel_path('sample'))
    original = native.atomic_write_json
    def exit_before(path, *args, **kwargs):
        if path == address:
            os._exit(73)
        return original(path, *args, **kwargs)
    native.atomic_write_json = exit_before
if fact == 'release':
    store.put_release(value)
else:
    previous = store.get_channels('sample')['channels']['stable']
    store.set_channel('sample', 'stable', value.release_digest, expected_release_digest=previous)
raise AssertionError('the interruption point was not reached')
"""
    module = Path(store_module.__file__).resolve()
    env = dict(os.environ, PYTHONPATH=str(module.parents[3]), PYTHONDONTWRITEBYTECODE="1")
    result = subprocess.run([sys.executable, "-B", "-c", program, str(r.state), str(module), fact,
                             "after" if after_effect else "before"], env=env, capture_output=True, timeout=30)
    assert result.returncode == 73, result.stderr.decode(errors="replace")
    assert r.nav.diagnostics()["pending_intents"] == 1
    assert r.nav.release_interface(sibling.application_id, sibling_release.release_digest, current_source=True) == sibling_cut

    if restart:
        r.projection.start_epoch(runtime_instance_id="native-catalog-recovery")
        assert r.nav.rebuild(r.store, only_if_unprepared=True)["status"] == "ready"
    else:
        assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}

    expected_release = candidate if after_effect or fact == "channels" else None
    observed_release = r.nav.release_interface("sample", candidate.release_digest, current_source=True, require_ready=True)
    assert observed_release == (prepare_release_interface(expected_release) if expected_release else None)
    expected_channel = candidate.release_digest if fact == "channels" and after_effect else r.beta.release_digest
    assert r.store.get_channels("sample")["channels"]["stable"] == expected_channel
    assert r.store.get_channels("sample")["revision"] == current["revision"] + int(fact == "channels" and after_effect)
    with r.nav._read() as con:
        projected = con.execute("""SELECT stable_release_digest FROM application_index
            WHERE application_id='sample' AND source_kind=?""", (APPLICATION_STORE_SOURCE_KIND,)).fetchone()
    assert projected is not None and projected[0] == expected_channel
    assert r.nav.selections_for_webspace("desktop") == original_selection
    assert r.nav.release_interface(sibling.application_id, sibling_release.release_digest, current_source=True) == sibling_cut
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 0, "recovered": 0, "pending": 0}


def test_delayed_older_channel_projection_cannot_overwrite_newer_commit(registry, monkeypatch):
    r = registry
    second = release(r.app, "second", version="2.0.0")
    third = release(r.app, "third", version="3.0.0")
    for value in (second, third):
        r.store.put_release(value)
    committed = Event()
    resume = Event()
    original = ApplicationNavigationProjection.finish_selection

    def delayed(self, intent, snapshot, descriptor, **kwargs):
        if snapshot.selected_edition and snapshot.selected_edition.release_digest == second.release_digest:
            committed.set()
            assert resume.wait(10)
        return original(self, intent, snapshot, descriptor, **kwargs)

    monkeypatch.setattr(ApplicationNavigationProjection, "finish_selection", delayed)
    with ThreadPoolExecutor(max_workers=2) as pool:
        future = pool.submit(ApplicationRuntimeChannel(r.state, "sample").select,
                             selection(second, revision=2), expected_revision=1)
        try:
            assert committed.wait(10)
            assert r.store.get_runtime_selection("desktop", "sample").release_digest == second.release_digest
            with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
                r.nav.lookup("scenario:second", runtime=True)
            ApplicationRuntimeChannel(r.state, "sample").select(selection(third, revision=3), expected_revision=2)
            assert r.nav.lookup("scenario:third", runtime=True) == ("sample",)
        finally:
            resume.set()
        future.result(timeout=10)
    assert r.nav.lookup("scenario:second", runtime=True) == ()
    assert r.nav.lookup("scenario:third", runtime=True) == ("sample",)
    assert r.store.get_runtime_selection("desktop", "sample").release_digest == third.release_digest


def test_delivery_relations_cover_shared_dependencies_without_promoting_them_to_owned_components(registry):
    r = registry
    shared = ResolvedDependency(kind="skill", artifact_id="shared_reader", version="1.0.0",
                                package_digest=digest("shared_reader"), version_spec="^1.0.0")
    stable = release(r.app, "stable_screen", version="0.9.0", dependencies=(shared,))
    r.store.put_release(stable)
    installed = installation(stable)
    r.store.save_installation(installed, expected_revision=0)
    other = application("other_provider", "other_screen")
    other_release = release(other, "other_screen", dependencies=(shared,))
    r.store.save_application(other, expected_revision=0)
    r.store.put_release(other_release)
    r.store.save_runtime_selection(selection(other_release, room="other"), expected_revision=0)

    # The relation describes declared delivery, not policy or selected-channel
    # precedence. The installed Stable is a candidate even next to its Beta.
    first = r.nav.delivery_candidates("skill:shared_reader", webspace_id="desktop")
    assert first.application_ids == ("sample",)
    assert r.nav.delivery_candidates("skill:shared_reader", webspace_id="other").application_ids == (
        "other_provider", "sample",
    )
    assert r.nav.delivery_candidates("skill:shared_reader", application_id="other_provider").application_ids == (
        "other_provider",
    )
    assert not r.nav.component_candidates("skill:shared_reader", installed_compatibility=False).selections
    assert not r.nav.lookup("skill:shared_reader", runtime=True)
    assert r.nav.delivery_candidates("skill:worker", webspace_id="desktop").application_ids == ("sample",)
    assert not r.nav.delivery_candidates("skill:absent").application_ids

    r.nav.begin_installation(replace(installed, revision=2, status="removed"))
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.nav.delivery_candidates("skill:shared_reader")
    assert not r.nav.delivery_candidates("skill:absent").application_ids
    r.nav.recover_pending(r.store, older_than_seconds=0)
    assert r.nav.delivery_candidates("skill:shared_reader", webspace_id="desktop") == first
    r.store.save_installation(replace(installed, revision=2, status="removed"), expected_revision=1)
    assert not r.nav.delivery_candidates("skill:shared_reader", webspace_id="desktop").application_ids
    assert r.nav.delivery_candidates("skill:shared_reader").application_ids == ("other_provider",)


def test_frozen_launcher_uses_the_sealed_canonical_order_and_explicit_default(registry):
    from adaos.services.applications.presentation import primary_scenario_entrypoint

    value = registry.beta
    project = value.project_release
    lock = replace(project.composition_lock, entrypoints=(
        {"id": "z-first", "presentation": "scenario:editor"},
        {"id": "a-second", "presentation": "scenario:helper"},
    ))
    frozen = replace(value, project_release=replace(project, composition_lock=lock, release_digest=None).seal())
    prepared = prepare_release_interface(frozen)
    # ProjectCompositionLock already canonicalizes by declaration id; the
    # interface preserves that sealed order, not the original DEV ordering.
    assert [entry["entrypoint_id"] for entry in prepared["entrypoints"]] == ["a-second", "z-first"]
    assert primary_scenario_entrypoint(prepared["entrypoints"])["presentation_ref"] == "scenario:helper"
    lock = replace(lock, entrypoints=(
        {"id": "z-first", "presentation": "scenario:editor", "default": True},
        {"id": "a-second", "presentation": "scenario:helper"},
    ))
    frozen = replace(value, project_release=replace(project, composition_lock=lock, release_digest=None).seal())
    prepared = prepare_release_interface(frozen)
    assert primary_scenario_entrypoint(prepared["entrypoints"])["presentation_ref"] == "scenario:editor"


def test_identical_immutable_release_reuse_does_not_compile_or_advance_cut(registry, monkeypatch):
    from adaos.services.applications import release_interface

    r = registry
    cut = r.nav.current_generation()
    monkeypatch.setattr(release_interface, "prepare_release_interface",
                        lambda *_: pytest.fail("identical digest was compiled again"))
    assert r.store.put_release(r.beta) == r.beta
    assert r.nav.current_generation() == cut


def test_current_delivery_unknown_is_not_empty_when_active_release_is_missing(registry):
    r = registry
    missing = release(r.app, version="0.9.0")
    # A fixture representing an incomplete imported/migrated local install.
    r.store.save_installation(installation(missing), expected_revision=0)
    with pytest.raises(NavigationProjectionUnavailable, match="active_release_unresolved"):
        r.nav.delivery_candidates("skill:shared_reader")
    r.store.put_release(missing)
    assert not r.nav.delivery_candidates("skill:shared_reader").application_ids
    assert r.nav.delivery_candidates("scenario:editor").application_ids == ("sample",)


def test_pending_owner_obligation_prevents_trusted_seal(registry):
    r = registry
    epoch = r.projection.start_epoch(runtime_instance_id="fixture-runtime")
    r.nav.rebuild(r.store)
    r.nav.begin_definition("sample", replace(r.app, revision=2))
    receipt = r.projection.seal_epoch(epoch["epoch_id"], shutdown_request_id="fixture-shutdown")
    assert receipt["seal_status"] == "navigation_pending"
    assert receipt["pending_navigation_intents"] == 1
    assert not receipt["trusted"]
    assert not r.projection.snapshot_trust_state()["trusted_snapshot"]


def test_committed_owner_mutation_invalidates_previous_graceful_seal(registry):
    r = registry
    epoch = r.projection.start_epoch(runtime_instance_id="fixture-runtime")
    r.nav.rebuild(r.store)
    receipt = r.projection.seal_epoch(epoch["epoch_id"], shutdown_request_id="fixture-shutdown")
    assert receipt["trusted"]
    assert r.projection.snapshot_trust_state()["trusted_snapshot"]
    r.store.save_application(replace(r.app, revision=2), expected_revision=1)
    assert r.projection.latest_epoch()["seal_status"] == "superseded_by_mutation"
    assert not r.projection.snapshot_trust_state()["trusted_snapshot"]


def test_sealed_navigation_checks_current_native_channel_bytes_before_reusing_headers(registry):
    r = registry
    next_release = r.store.put_release(release(r.app, "candidate_screen", version="1.1.0"))
    current = r.store.set_channel("sample", "stable", r.beta.release_digest, expected_release_digest=None)
    epoch = r.projection.start_epoch(runtime_instance_id="before-external-channel-write")
    assert r.nav.rebuild(r.store, only_if_unprepared=True)["status"] == "ready"
    assert r.projection.seal_epoch(epoch["epoch_id"], shutdown_request_id="fixture-shutdown")["trusted"]
    assert r.projection.snapshot_trust_state()["trusted_snapshot"]

    # An older writer advances the authoritative pointer without publishing APREG.
    store_module.atomic_write_json(r.store._channel_path("sample"), {**current, "revision": current["revision"] + 1,
        "channels": {"stable": next_release.release_digest}})
    startup_trust = {}
    r.projection.start_epoch(runtime_instance_id="after-external-channel-write", startup_trust_sink=startup_trust)
    assert startup_trust["trusted_snapshot"]
    assert r.nav.work_state() == "unprepared"
    result = r.nav.rebuild(r.store, only_if_unprepared=True)
    assert result["catalog_headers_written"] == 1
    assert result["definitions_reused"] == 1 and result["definitions_validated"] == 0
    with r.nav._read() as con:
        row = con.execute("""SELECT stable_release_digest FROM application_index
            WHERE application_id='sample' AND source_kind=?""", (APPLICATION_STORE_SOURCE_KIND,)).fetchone()
    assert row is not None and row[0] == next_release.release_digest
    assert r.nav.selections_for_webspace("desktop")[0].release_digest == r.beta.release_digest


def test_profile_upgrade_requires_a_new_current_authority_cut(registry):
    r = registry
    with sqlite3.connect(r.projection.db_path) as con:
        con.execute("UPDATE application_navigation_state SET profile_version=profile_version-1 WHERE singleton=1")
    assert r.nav.lookup("scenario:editor", runtime=False) is None
    assert r.nav.work_state() == "unprepared"
    # An ordinary owner mutation brings the schema forward but cannot mark
    # all other old projection rows current by itself.
    r.store.save_application(replace(r.app, revision=2), expected_revision=1)
    assert r.nav.lookup("scenario:editor", runtime=False) is None
    assert r.nav.diagnostics()["status"] == "unprepared"
    r.nav.rebuild(r.store)
    assert r.nav.lookup("scenario:editor", runtime=False) == ("sample",)


@pytest.mark.parametrize("race", range(4))
def test_two_local_owners_can_initialize_the_same_projection_schema(tmp_path, race):
    start = Event()

    def open_projection():
        start.wait(timeout=5)
        projection = ApplicationRegistryProjection(tmp_path)
        with projection._connect() as con:
            return con.execute("SELECT profile_version FROM application_navigation_state WHERE singleton=1").fetchone()[0]

    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [executor.submit(open_projection) for _ in range(2)]
        start.set()
        assert [future.result(timeout=15) for future in futures] == [registry_navigation.NAVIGATION_PROFILE_VERSION] * 2
    assert ApplicationRegistryProjection(tmp_path).navigation.work_state() == "unprepared"


def test_core_reconciliation_prepares_once_and_ready_tick_does_not_scan(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.lifecycle_runtime import reconcile_navigation_projection

    store = ApplicationStore(tmp_path)
    app = application()
    store.save_application(app, expected_revision=0)
    projection = ApplicationRegistryProjection(tmp_path)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    prepared = reconcile_navigation_projection(owner)
    assert prepared["status"] == "ready" and prepared["operations"]["status"] == "ready"
    assert projection.navigation.work_state() == "ready"
    monkeypatch.setattr(ApplicationStore, "read_navigation_definitions", lambda *_: pytest.fail("ready reconciliation scanned definitions"))
    monkeypatch.setattr(ApplicationStore, "observe_navigation_operation_sources", lambda *_: pytest.fail("ready reconciliation scanned operations"))
    assert reconcile_navigation_projection(owner) == {"status": "ready"}
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    assert reconcile_navigation_projection(owner) == {"status": "deferred"}


def test_definition_watch_reconciles_one_external_record_and_fences_invalid_replay(registry, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.registry_definition_watch import DefinitionSourceWatch

    r = registry
    for identity in ("outside_a", "zz_unrelated"):
        r.store.save_application(application(identity, identity), expected_revision=0)
    sample = r.store.get_application("sample")
    path = r.store._current_path("definitions", sample.application_id)
    observe = r.store.observe_current_record
    observe_definitions = r.store.read_navigation_definitions
    parsed = []

    def observe_one(application_id, *args):
        parsed.append(application_id)
        return observe(application_id, *args)

    monkeypatch.setattr(r.store, "observe_current_record", observe_one)
    monkeypatch.setattr(r.store, "read_navigation_definitions", lambda **_: pytest.fail("definition inventory traversed"))
    watch = DefinitionSourceWatch()
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    assert watch.observe(r.store, limit=1)["examined"] == 0
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    assert watch.observe(r.store, limit=1)["source_reads"] == 1
    assert watch.after_application_id == "outside_a" and parsed == []

    def external(value):
        store_module.atomic_write_json(path, value.to_dict())

    checkpoint = r.nav.catalog_changes(after=0, limit=100).next_sequence
    edited = replace(sample, revision=2, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:external_screen"},
    ))
    external(edited)
    assert r.nav.lookup("scenario:external_screen", runtime=False) == ()
    result = watch.observe(r.store, limit=1)
    assert result == {"examined": 1, "source_reads": 1, "reconciled": 1, "quarantined": 0, "deferred": 0}
    assert parsed == ["sample"]
    assert r.nav.lookup("scenario:external_screen", runtime=False) == ("sample",)
    changes = r.nav.catalog_changes(after=checkpoint, limit=100)
    assert [(change.application_id, change.revision) for change in changes.changes] == [("sample", 2)]

    external(replace(edited, legacy_project_id="moved"))
    result = DefinitionSourceWatch().observe(r.store, budget_s=2)
    assert result["quarantined"] == 1
    assert r.nav.lookup("scenario:outside_a", runtime=False) == ("outside_a",)
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.nav.lookup("scenario:external_screen", runtime=False)
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 0, "pending": 1}
    validation = r.nav.current_record_validation_source("sample", ApplicationRecordFact.DEFINITION)
    rejected = r.nav.observe_source_validation(validation, None)
    assert rejected["validation_status"] == "invalid" and rejected["last_known_good_binding"]["revision"] == 2

    path.unlink()
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 0, "pending": 1}
    external(replace(edited, revision=3, display={"title": "Recovered"}))
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}
    assert r.nav.lookup("scenario:external_screen", runtime=False) == ("sample",)
    changed = r.nav.catalog_changes(after=changes.next_sequence, limit=100)
    assert [(change.application_id, change.revision) for change in changed.changes] == [("sample", 3)]

    replaced = replace(edited, revision=4, display={"title": "Superseded"})
    latest = replace(edited, revision=5, display={"title": "Settled"})
    external(replaced)
    original_begin = ApplicationNavigationProjection.begin_definition

    def replace_before_apply(navigation, application_id, value, **options):
        begun = original_begin(navigation, application_id, value, **options)
        if options.get("external_observation"):
            external(latest)
        return begun

    monkeypatch.setattr(ApplicationNavigationProjection, "begin_definition", replace_before_apply)
    assert DefinitionSourceWatch().observe(r.store, budget_s=2)["deferred"] == 1
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        r.nav.lookup("scenario:external_screen", runtime=False)
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}
    settled = r.nav.catalog_changes(after=changed.next_sequence, limit=100)
    assert [(change.application_id, change.revision) for change in settled.changes] == [("sample", 5)]

    monkeypatch.setattr(ApplicationNavigationProjection, "begin_definition", original_begin)
    managed = replace(application("watch_managed"), kind="project", owner_application_id="sample")
    r.store.save_application(managed, expected_revision=0)
    external(replace(latest, revision=6, lifecycle="retired"))
    assert DefinitionSourceWatch().observe(r.store, budget_s=2)["quarantined"] == 1
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 0, "pending": 1}
    assert r.store.recover_current_record_projection("sample", ApplicationRecordFact.DEFINITION) == {
        "status": "rejected", "reason": "external_definition_requires_owner_repair",
    }

    monkeypatch.setattr(r.store, "read_navigation_definitions", observe_definitions)
    r.projection.start_epoch(runtime_instance_id="external-definition-restart")
    with pytest.raises(NavigationProjectionUnavailable, match="external_definition_requires_owner_repair"):
        r.nav.rebuild(r.store)
    assert r.nav.pending_external_definition("sample")[0] is True
    external(replace(latest, revision=7, display={"title": "Recovered after restart"}))
    assert r.nav.rebuild(r.store)["status"] == "ready"
    assert r.nav.pending_external_definition("sample") == (False, None)
    assert r.nav.lookup("scenario:external_screen", runtime=False) == ("sample",)


def test_definition_watch_discovers_only_unobserved_native_addresses(registry, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.registry_definition_watch import DefinitionSourceWatch

    r = registry
    for index in range(12):
        r.store.save_application(application(f"known_{index}"), expected_revision=0)
    candidate = application("external_app", "external_screen")
    duplicate = replace(application("duplicate_app", "duplicate_screen"), legacy_project_id="sample")
    orphan = replace(application("lost_owner", "orphan_screen"), kind="project", owner_application_id="unknown")
    for value in (candidate, duplicate, orphan):
        store_module.atomic_write_json(r.store._current_path("definitions", value.application_id), value.to_dict())
    store_module.atomic_write_json(r.store._current_path("definitions", "wrong_path"), candidate.to_dict())
    checkpoint = r.nav.catalog_changes(after=0, limit=100).next_sequence
    monkeypatch.setattr(r.store, "read_navigation_definitions", lambda **_: pytest.fail("definition inventory traversed"))
    monkeypatch.setattr(r.store, "list_applications", lambda: pytest.fail("native inventory traversed"))

    with closing(DefinitionSourceWatch()) as watch:
        monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
        assert watch.discover(r.store)["examined"] == 0
        assert r.nav.lookup("scenario:external_screen", runtime=False) == ()
        monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
        receipts = [watch.discover(r.store, entry_limit=3, source_limit=1, budget_s=2) for _ in range(15)]

    assert all(receipt["examined"] <= 3 and receipt["candidates"] <= 1 for receipt in receipts)
    assert sum(receipt["reconciled"] for receipt in receipts) == 1
    assert sum(receipt["rejected"] for receipt in receipts) >= 3
    assert r.nav.lookup("scenario:external_screen", runtime=False) == ("external_app",)
    assert r.nav.lookup("scenario:duplicate_screen", runtime=False) == ()
    assert r.nav.lookup("scenario:orphan_screen", runtime=False) == ()
    changes = r.nav.catalog_changes(after=checkpoint, limit=100)
    assert [(change.application_id, change.revision) for change in changes.changes] == [("external_app", 1)]
    validation = r.nav.current_record_validation_source("external_app", ApplicationRecordFact.DEFINITION)
    digest = "sha256:" + hashlib.sha256(validation.path.read_bytes()).hexdigest()
    assert r.nav.observe_source_validation(validation, digest)["status"] == "current"
    assert r.nav.diagnostics()["pending_intents"] == 0


def test_new_definition_waits_for_current_bytes_and_a_complete_transaction(registry, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications import registry_definition_watch as watcher

    r = registry
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    proposed = application("external_app", "first_screen")
    actual = replace(application("external_app", "current_screen"), revision=2)
    path = r.store._current_path("definitions", proposed.application_id)
    store_module.atomic_write_json(path, proposed.to_dict())
    checkpoint = r.nav.catalog_changes(after=0, limit=100).next_sequence
    original_digest = watcher.native_record_digest

    def replace_before_publication(source_path):
        assert source_path == path
        store_module.atomic_write_json(path, actual.to_dict())
        return original_digest(source_path)

    with closing(watcher.DefinitionSourceWatch()) as watch, monkeypatch.context() as patch:
        patch.setattr(watcher, "native_record_digest", replace_before_publication)
        assert watch.discover(r.store, budget_s=2)["deferred"] == 1
    assert r.nav.lookup("scenario:first_screen", runtime=False) == ()
    assert r.nav.lookup("scenario:current_screen", runtime=False) == ()
    assert r.nav.catalog_changes(after=checkpoint, limit=100).changes == ()

    original_apply = ApplicationNavigationProjection._apply_definition

    def rollback(self, con, application_id, *args, **kwargs):
        assert application_id == actual.application_id
        original_apply(self, con, application_id, *args, **kwargs)
        raise sqlite3.OperationalError("synthetic projection write interruption")

    with closing(watcher.DefinitionSourceWatch()) as watch, monkeypatch.context() as patch:
        patch.setattr(ApplicationNavigationProjection, "_apply_definition", rollback)
        assert watch.discover(r.store, budget_s=2)["deferred"] == 1
    assert r.nav.lookup("scenario:current_screen", runtime=False) == ()
    assert r.nav.catalog_changes(after=checkpoint, limit=100).changes == ()
    assert r.nav.diagnostics()["pending_intents"] == 0

    with closing(watcher.DefinitionSourceWatch()) as watch:
        assert watch.discover(r.store, budget_s=2)["reconciled"] == 1
        assert watch.discover(r.store, budget_s=2)["candidates"] == 0
    assert r.nav.lookup("scenario:current_screen", runtime=False) == ("external_app",)
    changes = r.nav.catalog_changes(after=checkpoint, limit=100)
    assert [(change.application_id, change.revision) for change in changes.changes] == [("external_app", 2)]


@pytest.mark.parametrize("interrupted", [False, True])
def test_installation_observes_its_new_native_definition_before_catalog_publication(registry, monkeypatch, interrupted):
    r = registry
    native = application("external_app", "external_screen")
    value = release(native, "external_screen")
    path = r.store._current_path("definitions", native.application_id)
    store_module.atomic_write_json(path, native.to_dict())
    r.store.put_release(value)
    candidate = installation(value)
    checkpoint = r.nav.catalog_changes(after=0, limit=100, installed_only=True).next_sequence
    monkeypatch.setattr(ApplicationStore, "list_applications", lambda *_: pytest.fail("scanned native definitions"))

    with monkeypatch.context() as held:
        if interrupted:
            held.setattr(ApplicationNavigationProjection, "finish_installation", lambda *_: False)
        assert r.store.save_installation(candidate, expected_revision=0) == candidate

    if interrupted:
        assert r.nav.diagnostics()["pending_intents"] == 1
        assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}

    assert r.nav.diagnostics()["pending_intents"] == 0
    assert r.nav.lookup("scenario:external_screen", runtime=False) == (native.application_id,)
    installed = r.nav.installed_component_candidates(frozenset({"scenario:external_screen"}))
    assert [(ref, item.application_id, item.release_digest) for ref, item in installed] == [
        ("scenario:external_screen", native.application_id, value.release_digest),
    ]
    changes = r.nav.catalog_changes(after=checkpoint, limit=100, installed_only=True)
    assert [(change.application_id, change.kind) for change in changes.changes] == [(native.application_id, "upsert")]


def test_installation_defers_a_native_definition_that_reuses_another_projects_identity(registry):
    r = registry
    native = replace(application("external_app", "external_screen"), legacy_project_id=r.app.legacy_project_id)
    value = release(native, "external_screen")
    path = r.store._current_path("definitions", native.application_id)
    store_module.atomic_write_json(path, native.to_dict())
    r.store.put_release(value)
    r.store.save_installation(installation(value), expected_revision=0)
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 0, "pending": 1}
    assert r.nav.lookup("scenario:external_screen", runtime=False) == ()
    assert r.nav.lookup("scenario:editor", runtime=False) == (r.app.application_id,)


def test_installation_retries_when_new_definition_bytes_change_before_projection_commit(registry, monkeypatch):
    from adaos.services.applications import registry_definition_watch

    r = registry
    native = application("external_app", "external_screen")
    current = replace(application("external_app", "current_screen"), revision=2)
    value = release(native, "external_screen")
    path = r.store._current_path("definitions", native.application_id)
    store_module.atomic_write_json(path, native.to_dict())
    r.store.put_release(value)
    checkpoint = r.nav.catalog_changes(after=0, limit=100, installed_only=True).next_sequence
    digest_at = registry_definition_watch.native_record_digest

    def replace_before_commit(source_path):
        assert source_path == path
        store_module.atomic_write_json(path, current.to_dict())
        return digest_at(source_path)

    with monkeypatch.context() as held:
        held.setattr(registry_definition_watch, "native_record_digest", replace_before_commit)
        assert r.store.save_installation(installation(value), expected_revision=0).installed_release_digest == value.release_digest

    assert r.nav.lookup("scenario:external_screen", runtime=False) == ()
    assert r.nav.lookup("scenario:current_screen", runtime=False) == ()
    assert r.nav.lookup("scenario:editor", runtime=False) == (r.app.application_id,)
    assert r.nav.diagnostics()["pending_intents"] == 1
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}

    assert r.nav.lookup("scenario:external_screen", runtime=False) == ()
    assert r.nav.lookup("scenario:current_screen", runtime=False) == (native.application_id,)
    changes = r.nav.catalog_changes(after=checkpoint, limit=100, installed_only=True)
    assert [(change.application_id, change.kind) for change in changes.changes] == [(native.application_id, "upsert")]


def test_installation_watch_reconciles_exact_local_writes_and_release_without_inventory(registry, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.registry_installation_watch import InstallationSourceWatch

    r = registry
    neighbor = r.store.save_application(application("neighbor", "neighbor_screen"), expected_revision=0)
    neighbor_release = r.store.put_release(release(neighbor, "neighbor_screen"))
    other = r.store.save_installation(installation(neighbor_release), expected_revision=0)
    r.nav.rebuild(r.store)
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(r.store, "list_installations", lambda: pytest.fail("installation inventory traversed"))
    monkeypatch.setattr(r.store, "list_releases", lambda *args: pytest.fail("release history traversed"))
    app_id = r.app.application_id
    refs = frozenset({"scenario:editor"})
    checkpoint = r.nav.catalog_changes(after=0, limit=100, installed_only=True).next_sequence
    path = r.store._current_path("installations", app_id)

    def observe():
        with closing(InstallationSourceWatch()) as watch:
            response = watch.observe(r.store, limit=2, budget_s=2)
        assert response["examined"] <= 2 and response["source_reads"] <= 2 and response["reconciled"] == 1

    initial = installation(r.beta)
    store_module.atomic_write_json(path, initial.to_dict())
    assert r.store.addressed_component_installations(refs) == ()
    observe()
    assert r.store.addressed_component_installations(refs) == (initial,)

    updated_release = release(r.app, "editor", version="9.0.0", supporting=("skill:second",))
    store_module.atomic_write_json(r.store._release_path(app_id, updated_release.release_digest),
                                   updated_release.to_dict())
    assert r.nav.release_interface(app_id, updated_release.release_digest) is None
    updated = installation(updated_release, revision=2)
    store_module.atomic_write_json(path, updated.to_dict())
    observe()
    assert r.store.addressed_component_installations(refs) == (updated,)
    assert r.nav.release_interface(app_id, updated.installed_release_digest, current_source=True)

    removed = replace(updated, status="removed", revision=3)
    store_module.atomic_write_json(path, removed.to_dict())
    observe()
    assert r.store.addressed_component_installations(refs) == ()
    assert r.store.addressed_component_installations(frozenset({"scenario:neighbor_screen"})) == (other,)
    assert {value.release_digest for value in r.nav.selections_for_application(app_id)} == {r.beta.release_digest}
    changes = r.nav.catalog_changes(after=checkpoint, limit=100, installed_only=True)
    assert [(change.application_id, change.kind) for change in changes.changes] == [
        (app_id, "upsert"), (app_id, "upsert"), (app_id, "upsert"),
    ]


def test_installation_watch_rejects_replayed_revision_and_rechecks_native_bytes(registry, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications import registry_definition_watch
    from adaos.services.applications.registry_installation_watch import InstallationSourceWatch

    r = registry
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    installed = r.store.save_installation(installation(r.beta), expected_revision=0)
    path = r.store._current_path("installations", r.app.application_id)
    checkpoint = r.nav.catalog_changes(after=0, limit=100, installed_only=True).next_sequence
    references = frozenset({"scenario:editor"})

    def observe():
        with closing(InstallationSourceWatch()) as watch:
            return watch.observe(r.store, budget_s=2)

    store_module.atomic_write_json(path, replace(installed, status="removed").to_dict())
    assert observe()["rejected"] == 1
    with pytest.raises(NavigationProjectionUnavailable, match="installed_component_source_changed"):
        r.store.addressed_component_installations(references)
    assert r.nav.catalog_changes(after=checkpoint, limit=100, installed_only=True).changes == ()

    store_module.atomic_write_json(path, replace(installed, status="removed", revision=2).to_dict())
    latest = replace(installed, revision=3)
    read_digest = registry_definition_watch.native_record_digest

    def write_during_publication(target):
        if target == path:
            store_module.atomic_write_json(path, latest.to_dict())
        return read_digest(target)

    with monkeypatch.context() as held:
        held.setattr(registry_definition_watch, "native_record_digest", write_during_publication)
        assert observe()["deferred"] == 1
    assert r.nav.catalog_changes(after=checkpoint, limit=100, installed_only=True).changes == ()
    assert observe()["reconciled"] == 1
    assert r.store.addressed_component_installations(references) == (latest,)


@pytest.mark.asyncio
async def test_native_installation_notification_reconciles_the_exact_address(registry, monkeypatch):
    from watchdog.observers import Observer
    from adaos.services import runtime_identity
    from adaos.services.applications import registry_installation_watch

    r = registry
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(registry_installation_watch, "native_record_directory_entries",
                        lambda *_: pytest.fail("addressed notification walked the installation directory"))
    started = asyncio.Event()
    schedule = Observer.schedule

    def record_schedule(observer, handler, path, **options):
        result = schedule(observer, handler, path, **options)
        if Path(path) == r.store.root / "installations":
            started.set()
        return result

    monkeypatch.setattr(Observer, "schedule", record_schedule)
    task = asyncio.create_task(registry_installation_watch.observe_application_source_notifications(r.store))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        installed = installation(r.beta)
        path = r.store._current_path("installations", installed.application_id)
        await asyncio.to_thread(store_module.atomic_write_json, path, installed.to_dict())
        refs = frozenset({"scenario:editor"})

        async def projection():
            while True:
                try:
                    observed = await asyncio.to_thread(r.store.addressed_component_installations, refs)
                except NavigationProjectionUnavailable as exc:
                    # The notification may commit between the reader's two cuts.
                    if exc.reason_code not in {"addressed_projection_pending", "installed_component_membership_changed"}:
                        raise
                else:
                    if observed == (installed,):
                        return
                await asyncio.sleep(.05)

        await asyncio.wait_for(projection(), timeout=8)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_publisher_channel_watch_bounds_missed_notifications_and_rejects_replayed_revision(registry, monkeypatch):
    from adaos.services import application_launcher_events, runtime_identity
    from adaos.services.applications import registry_definition_watch
    from adaos.services.applications.registry_channel_set_watch import ChannelSetSourceWatch

    r = registry
    app_id = r.app.application_id
    sibling = r.store.save_application(application("zz-sibling", "sibling"), expected_revision=0)
    notifications = []

    def observe_committed_revision(state_dir, application_id):
        assert state_dir == r.state
        cut = r.nav.lifecycle_runtime_cut((application_id,), include_publisher_channels=True)
        notifications.append((application_id, cut.publisher_channel_revisions[application_id]))

    monkeypatch.setattr(application_launcher_events, "publish_application_dashboard_changed", observe_committed_revision)
    former = r.store.set_channel(app_id, "stable", r.beta.release_digest, expected_release_digest=None)
    candidate = release(r.app, "editor", version="9.0.0")
    store_module.atomic_write_json(r.store._release_path(app_id, candidate.release_digest), candidate.to_dict())
    path = r.store._channel_path(app_id)
    changed = {**former, "channels": {"stable": candidate.release_digest}}
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(r.store, "list_channel_sets", lambda: pytest.fail("publisher inventory traversed"))

    store_module.atomic_write_json(path, changed)
    watch = ChannelSetSourceWatch()
    assert watch.observe(r.store, limit=1, budget_s=2) == {
        "source_reads": 1, "reconciled": 0, "rejected": 1, "deferred": 0,
    }
    store_module.atomic_write_json(path, {**changed, "revision": former["revision"] + 1})
    assert watch.observe(r.store, limit=1, budget_s=2)["reconciled"] == 0  # sibling
    assert watch.observe(r.store, limit=1, budget_s=2)["source_reads"] == 0  # rotate
    assert watch.observe(r.store, limit=1, budget_s=2)["reconciled"] == 1
    cut = r.nav.lifecycle_runtime_cut((app_id, sibling.application_id), include_publisher_channels=True)
    assert cut.publisher_channel_revisions == {app_id: former["revision"] + 1}
    assert r.nav.release_interface(app_id, candidate.release_digest, current_source=True) == prepare_release_interface(candidate)
    assert {value.release_digest for value in r.nav.selections_for_application(app_id)} == {r.beta.release_digest}

    store_module.atomic_write_json(path, {**changed, "revision": former["revision"] + 2})
    read_digest = registry_definition_watch.native_record_digest

    def advance_before_publication(address):
        if address == path:
            store_module.atomic_write_json(path, {**former, "revision": former["revision"] + 3})
        return read_digest(address)

    with monkeypatch.context() as race:
        race.setattr(registry_definition_watch, "native_record_digest", advance_before_publication)
        assert watch.observe(r.store, notified_paths=(path,), budget_s=2)["deferred"] == 1
    assert r.nav.lifecycle_runtime_cut((app_id,), include_publisher_channels=True).publisher_channel_revisions == {
        app_id: former["revision"] + 1,
    }
    assert watch.observe(r.store, notified_paths=(path,), budget_s=2)["reconciled"] == 1
    assert notifications == [(app_id, former["revision"] + offset) for offset in (0, 1, 3)]


@pytest.mark.asyncio
async def test_native_publisher_file_notification_refreshes_and_retires_the_exact_pointer(registry, monkeypatch):
    from watchdog.observers import Observer
    from adaos.services import runtime_identity
    from adaos.services.applications.registry_installation_watch import observe_application_source_notifications

    r = registry
    app_id = r.app.application_id
    former = r.store.set_channel(app_id, "stable", r.beta.release_digest, expected_release_digest=None)
    candidate = r.store.put_release(release(r.app, "editor", version="9.0.0"))
    path = r.store._channel_path(app_id)
    started = asyncio.Event()
    schedule = Observer.schedule

    def record_schedule(observer, handler, path, **options):
        result = schedule(observer, handler, path, **options)
        if Path(path) == r.store.root / "channels":
            started.set()
        return result

    def publisher_cut():
        with r.nav._read() as con:
            return con.execute("""SELECT stable_release_digest FROM application_index
                                  WHERE application_id=? AND source_kind=?""", (app_id, APPLICATION_STORE_SOURCE_KIND)).fetchone()[0]

    async def current_pointer(expected):
        while await asyncio.to_thread(publisher_cut) != expected:
            await asyncio.sleep(.05)

    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(Observer, "schedule", record_schedule)
    task = asyncio.create_task(observe_application_source_notifications(r.store))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        await asyncio.to_thread(store_module.atomic_write_json, path, {
            **former, "revision": former["revision"] + 1, "channels": {"stable": candidate.release_digest},
        })
        await asyncio.wait_for(current_pointer(candidate.release_digest), timeout=8)
        await asyncio.to_thread(path.unlink)
        await asyncio.wait_for(current_pointer(None), timeout=8)
        cut = r.nav.lifecycle_runtime_cut((app_id,), include_publisher_channels=True)
        assert cut.publisher_channel_revisions == {}
        assert {value.release_digest for value in r.nav.selections_for_application(app_id)} == {r.beta.release_digest}
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_preexisting_navigation_profile_prepares_publisher_sources_before_serving(registry):
    r = registry
    app_id = r.app.application_id
    former = r.store.set_channel(app_id, "stable", r.beta.release_digest, expected_release_digest=None)
    with closing(sqlite3.connect(r.projection.db_path)) as prior:
        prior.execute("DROP INDEX application_channel_set_source_key")
        prior.execute("ALTER TABLE application_channel_set_source DROP COLUMN record_key")
        prior.execute("ALTER TABLE application_navigation_state DROP COLUMN publisher_channels_ready")
        prior.execute("ALTER TABLE application_navigation_state DROP COLUMN publisher_channel_generation")
        prior.commit()
    assert r.nav.work_state() == "unprepared"
    assert r.nav.lifecycle_runtime_cut((app_id,), include_publisher_channels=True).publisher_channel_revisions is None
    assert r.nav.rebuild(r.store, only_if_unprepared=True)["status"] == "ready"
    assert r.nav.lifecycle_runtime_cut((app_id,), include_publisher_channels=True).publisher_channel_revisions == {
        app_id: former["revision"],
    }
    with r.nav._read() as con:
        assert con.execute("SELECT record_key FROM application_channel_set_source").fetchone()[0] == r.store._channel_path(app_id).stem


def _commit_runtime_channel_from_older_owner(channel, snapshot):
    with closing(sqlite3.connect(channel.path)) as con, con:
        con.execute("UPDATE channel SET document=? WHERE id=1", (channel._encode_snapshot(snapshot),))
    return channel.path.read_bytes()


def test_runtime_channel_watch_rejects_replay_and_recovers_an_interrupted_projection(registry, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.registry_runtime_channel_watch import RuntimeChannelSourceWatch

    r = registry
    app_id = r.app.application_id
    channel = ApplicationRuntimeChannel(r.state, app_id)
    original = channel.read_snapshot()
    moved = replace(original.placements[0], webspace_id="legacy-placement-room")
    replay = replace(original, placements=(moved,), placement_generations=((moved.webspace_id, 1),))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    _commit_runtime_channel_from_older_owner(channel, replay)

    status = RuntimeChannelSourceWatch().observe(r.store, limit=1, budget_s=2)
    assert status == {"examined": 1, "native_reads": 1, "reconciled": 0, "rejected": 1, "deferred": 0}
    assert r.nav.selections_for_application(app_id) == original.placements

    current = replace(replay, placements_revision=original.placements_revision + 1)
    bytes_at_commit = _commit_runtime_channel_from_older_owner(channel, current)
    with monkeypatch.context() as interrupted:
        interrupted.setattr(ApplicationNavigationProjection, "finish_selection", lambda *_args, **_kwargs: None)
        status = RuntimeChannelSourceWatch().observe(r.store, limit=1, budget_s=2)
    assert status["deferred"] == 1 and status["reconciled"] == 0
    assert r.nav.diagnostics()["pending_intents"] == 1
    assert r.nav.recover_pending(r.store, older_than_seconds=0) == {"examined": 1, "recovered": 1, "pending": 0}
    assert r.nav.selections_for_application(app_id) == current.placements
    assert channel.path.read_bytes() == bytes_at_commit


@pytest.mark.asyncio
@pytest.mark.parametrize("journal_mode", ["delete", "wal"])
async def test_native_runtime_channel_notification_projects_one_legacy_placement(registry, monkeypatch, journal_mode):
    from watchdog.observers import Observer
    from adaos.services import runtime_identity
    from adaos.services.applications.registry_installation_watch import observe_application_source_notifications

    r = registry
    app_id = r.app.application_id
    channel = ApplicationRuntimeChannel(r.state, app_id)
    previous = channel.read_snapshot()
    moved = replace(previous.placements[0], webspace_id="legacy-placement-room")
    updated = replace(previous, placements=(moved,), placements_revision=previous.placements_revision + 1,
                      placement_generations=((moved.webspace_id, previous.placements_revision + 1),))
    neighbor = r.store.save_application(application("neighbor", "neighbor_screen"), expected_revision=0)
    sibling = r.store.put_release(release(neighbor, "neighbor_screen"))
    neighbor_selection = r.store.save_runtime_selection(selection(sibling), expected_revision=0)
    checkpoint = r.nav.catalog_changes(after=0, limit=100).next_sequence
    started = asyncio.Event()
    schedule = Observer.schedule

    def record_schedule(observer, handler, path, **options):
        result = schedule(observer, handler, path, **options)
        if Path(path) == channel.path.parent:
            started.set()
        return result

    async def current_placement():
        while True:
            try:
                if await asyncio.to_thread(r.nav.selections_for_application, app_id) == updated.placements:
                    return
            except NavigationProjectionUnavailable:
                pass
            await asyncio.sleep(.05)

    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(Observer, "schedule", record_schedule)
    task = asyncio.create_task(observe_application_source_notifications(r.store))
    try:
        await asyncio.wait_for(started.wait(), timeout=10)
        with closing(sqlite3.connect(channel.path)) as writer:
            assert writer.execute(f"PRAGMA journal_mode={journal_mode}").fetchone()[0] == journal_mode
            native_before = channel.path.read_bytes()
            with writer:
                writer.execute("UPDATE channel SET document=? WHERE id=1", (channel._encode_snapshot(updated),))
            bytes_at_commit = channel.path.read_bytes()
            if journal_mode == "wal":
                assert bytes_at_commit == native_before
            await asyncio.wait_for(current_placement(), timeout=8)
            assert channel.path.read_bytes() == bytes_at_commit
        assert r.nav.selections_for_application(neighbor.application_id) == (neighbor_selection,)
        changes = r.nav.catalog_changes(after=checkpoint, limit=100)
        assert [(change.application_id, change.kind) for change in changes.changes] == [(app_id, "upsert")]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task


def test_background_reconciliation_leaves_startup_preparation_with_the_owner(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.lifecycle_runtime import reconcile_navigation_projection
    from adaos.services.mutation_lock import mutation_lock

    store = ApplicationStore(tmp_path)
    store.save_application(application(), expected_revision=0)
    projection = ApplicationRegistryProjection(tmp_path)
    projection.start_epoch(runtime_instance_id="starting")
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)

    with ThreadPoolExecutor(max_workers=1) as helper:
        with mutation_lock(store.lock_path):
            reconciliation = helper.submit(reconcile_navigation_projection, owner)
            assert reconciliation.result(timeout=3) == {"status": "deferred", "reason": "navigation_owner_busy"}
            assert projection.navigation.work_state() == "unprepared"

    assert reconcile_navigation_projection(owner)["status"] == "ready"
    assert projection.navigation.work_state() == "ready"


def test_startup_prepares_interactive_navigation_before_operation_history(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.lifecycle_runtime import prepare_navigation_projection

    store = ApplicationStore(tmp_path)
    store.save_application(application(), expected_revision=0)
    projection = ApplicationRegistryProjection(tmp_path)
    projection.start_epoch(runtime_instance_id="starting")
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(ApplicationStore, "observe_navigation_operation_sources",
                        lambda *_, **__: pytest.fail("first-paint preparation scanned operation history"))

    assert prepare_navigation_projection(owner)["status"] == "ready"
    assert projection.navigation.interactive_navigation_readiness() == "ready"
    assert projection.navigation.work_state() == "operations_unprepared"
    monkeypatch.setattr(ApplicationStore, "read_navigation_definitions", lambda *_: pytest.fail("repeated authority scan"))
    assert projection.navigation.rebuild(store, only_if_unprepared=True)["reused"] is True
    assert prepare_navigation_projection(owner) == {"status": "ready", "reused": True}


@pytest.mark.asyncio
async def test_committed_startup_navigation_wakes_the_operation_owner(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.applications.lifecycle_runtime import prepare_navigation_projection, reconcile_navigation_projection
    from adaos.services.applications.materialization import MaterializationWakeup

    store = ApplicationStore(tmp_path)
    store.save_application(application(), expected_revision=0)
    projection = ApplicationRegistryProjection(tmp_path)
    projection.start_epoch(runtime_instance_id="starting")
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    wakeup = MaterializationWakeup(tmp_path)
    wakeup.register()
    try:
        wakeup.notify("sample")
        result = await asyncio.to_thread(prepare_navigation_projection, owner)
        assert result["status"] == "ready"
        assert projection.navigation.work_state() == "operations_unprepared"
        assert await wakeup.wait(0.5) is None

        result = await asyncio.to_thread(reconcile_navigation_projection, owner)
        assert result["status"] == "ready"
        assert projection.navigation.work_state() == "ready"
        assert await wakeup.wait(0.5) == {"sample"}
    finally:
        wakeup.close()
