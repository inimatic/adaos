import json
from types import SimpleNamespace

import pytest

from adaos.services.applications import source_alignment
from adaos.services.applications.edition_facts import edition_facts
from adaos.services.artifact_pipeline.source_snapshots import SourceSnapshot


def test_catalog_stable_and_root_beta_absence_are_observed_independently():
    from adaos.services.applications.public_editions import observe_public_channels
    from adaos.services.root.client import RootHttpError

    application = {"application_id": "project", "visibility": "public"}
    stable = {"version": "1.2.3", "release_digest": "approved"}
    def get_channel(project, name, *, timeout):
        assert project == "project" and 0 < timeout < 10
        assert name == "prerelease"
        raise RootHttpError("errors.channel_not_found", status_code=404, error_code="errors.channel_not_found")
    registry = SimpleNamespace(get_channel=get_channel)
    result = observe_public_channels(application, registry, read_stable=lambda: stable)
    assert result["stable"]["release"]["release_digest"] == "approved"
    assert result["stable"]["release"]["version"] == "1.2.3"
    assert result["prerelease"] == {"state": "absent"}
    for error in (TimeoutError(), RootHttpError("other endpoint", status_code=404),
                  RootHttpError("permission denied", status_code=403)):
        def unavailable(*_args, **_kwargs):
            raise error
        failed_beta = observe_public_channels(application, SimpleNamespace(get_channel=unavailable),
                                              read_stable=lambda: stable)
        assert failed_beta["stable"] == result["stable"]
        assert failed_beta["prerelease"] == {"state": "unavailable"}
    def unavailable_catalog():
        raise TimeoutError
    failed_catalog = observe_public_channels(application, registry, read_stable=unavailable_catalog)
    assert all(value == {"state": "unavailable"} for value in failed_catalog.values())
    assert observe_public_channels(application, registry, read_stable=lambda: None) == {
        "stable": {"state": "absent"}, "prerelease": {"state": "absent"},
    }


def test_mcp_keeps_explicit_absent_editions_and_nullable_history_cursor():
    from adaos.services.root_mcp.model import RootMcpResponseEnvelope, RootMcpSurface

    result = {"channels": {"stable": None, "beta": None}, "next_offset": None,
              "observations": [None, {"parent": None}, []]}
    response = RootMcpResponseEnvelope("q", "q", "applications.development.get_edition_facts",
                                       RootMcpSurface.DEVELOPMENT, True, "ok", result=result).to_dict()
    assert response["result"] == result
    assert "error" not in response


def test_adjacent_views_reuse_a_verified_observation_and_refresh_can_clear_it():
    from adaos.services.applications.public_editions import observe_public_channels
    from adaos.services.root.client import RootHttpError

    calls = []
    def missing(project, channel, *, timeout):
        calls.append(channel)
        raise RootHttpError("errors.channel_not_found", status_code=404, error_code="channel_not_found")
    registry = SimpleNamespace(client=SimpleNamespace(base_url="https://registry.test"), source_branch="main", get_channel=missing)
    scope = ("state", "subnet:publisher")
    application = {"application_id": "forecast", "visibility": "public"}
    def stable():
        calls.append("stable")
        return {"release_digest": "published"}
    first = observe_public_channels(application, registry, read_stable=stable, scope=scope)
    assert observe_public_channels(application, registry, read_stable=stable, scope=scope, reuse_recent=True) == first
    assert calls == ["stable", "prerelease"]
    def offline(*args, **kwargs):
        raise TimeoutError
    assert observe_public_channels(application, registry, read_stable=offline, scope=scope)["stable"]["state"] == "unavailable"
    assert observe_public_channels(application, registry, read_stable=offline, scope=scope,
                                   reuse_recent=True)["stable"]["state"] == "unavailable"


def test_facts_keep_exact_channels_selection_and_revision_bound_history_without_ui():
    entries = [
        {"candidate_id": key, "release_digest": key, "version": "1.2", **facts}
        for key, facts in (("fix", {"track": "maintenance", "base_release_digest": "S"}),
                           ("next", {"track": "development"}), ("older", {"track": "development"}),
                           ("old-fix", {"track": "maintenance", "base_release_digest": "previous"}), ("legacy", {}))]
    positions = {"alpha": "1.1", "stable": "1.2", "digest": "S", "private_betas": entries,
                 "tracks": {}, "public_beta": {"version": "1.2", "release_digest": "B"}}
    def read(**kwargs):
        return edition_facts("example", "desktop", positions, {"release_digest": "B"}, history_limit=2, **kwargs)
    page = read()
    assert page["tracks"]["maintenance"]["private_beta"]["candidate_id"] == "fix"
    assert page["tracks"]["development"]["private_beta"]["candidate_id"] == "next"
    assert page["channels"]["beta"]["release_digest"] == page["selected"]["release_digest"] == "B"
    assert page["channels"]["stable"]["release_digest"] == "S"
    assert [r["reason"] for r in page["history"]] == ["superseded", "previous_stable_basis"]
    other = read(history_offset=page["next_offset"], expected_revision=page["revision"])
    assert [r["reason"] for r in other["history"]] == ["track_unrecorded"] and other["next_offset"] is None
    positions["private_betas"] = []
    with pytest.raises(ValueError, match="changed"):
        read(history_offset=2, expected_revision=page["revision"])
    assert "children" not in repr(page) and "title" not in repr(page)


def test_other_publisher_cannot_read_private_edition_or_adopt_source(monkeypatch):
    from adaos.sdk import applications
    app = SimpleNamespace(publisher_ref="other")
    store = SimpleNamespace(get_application=lambda _: app)
    monkeypatch.setattr(applications, "_service", lambda: SimpleNamespace(store=store))
    monkeypatch.setattr(applications, "_admit_active_skill_capability", lambda cap: None)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "owner")
    for method, args in [(applications.get_edition_facts, ()), (applications.plan_source_alignment, ("S",)),
                         (applications.apply_source_alignment, ("S", "P"))]:
        with pytest.raises(ValueError, match="publisher"):
            method("example", *args)


def make_source(tmp_path, monkeypatch):
    from functools import partial
    from adaos.sdk.developer import compositions
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    manifest = json.dumps({
        "schema": "adaos.project.v1", "kind": "project", "id": "project1", "version": "1.0.0",
        "profiles": [], "components": {"owned": [], "dependencies": []}, "entrypoints": [],
        "catalog": {"title": "Project 1", "description": "Development", "categories": [], "tags": []},
        "lifecycle": {"uninstall": {"components": "retain", "runtime_data": "retain", "source_artifacts": "retain"}},
    }).encode()
    prefix = "projects/project1/"
    def snapshot(version, **files):
        return SourceSnapshot(tuple(sorted([(prefix + "project.yaml", manifest.replace(b"1.0.0", version.encode())),
                    *((prefix + path, value.encode()) for path, value in files.items())])))
    old = snapshot("1.0.0", feature="original", local="original")
    pub = snapshot("1.0.1", feature="stable", local="original")
    dev = snapshot("1.0.0", feature="original", local="unreleased")
    workspace = tmp_path / "dev"
    dev.materialize(workspace)
    def ref(version):
        return {"repository": "forge", "revision": version}
    parent_ref = SimpleNamespace(to_dict=lambda: ref("old"))
    source_ref = SimpleNamespace(to_dict=lambda: ref("new"))
    parent = SimpleNamespace(source_ref=parent_ref, release_digest="old")
    release = SimpleNamespace(source_ref=source_ref, version="1.0.1")
    candidate = SimpleNamespace(base_release_digest="old", base_source_ref=parent_ref)
    editions = {"old": (parent, None, old), "new": (release, candidate, pub)}
    monkeypatch.setattr(source_alignment, "confirmed_edition", lambda store, app, key, sync: editions[key])
    saved = []
    def checkpoint(project, change, *, snapshot, operation_id):
        saved.append(snapshot)
        return {"confirmed": {"snapshot_digest": snapshot.digest, "change_id": change, "operation_id": operation_id,
                    "commit": "commit", "branch": "refs/heads/development"}}
    sync = SimpleNamespace(workspace=workspace, root=tmp_path / "private", checkpoint_frozen=checkpoint)
    app = SimpleNamespace(application_id="app", legacy_project_id="project1", publisher_ref="owner")
    state = tmp_path / "state"
    registry = ApplicationRegistryProjection(state)
    refresh = partial(registry.refresh_development_manifest, parser=compositions._parse_project,
                      schema_bytes=compositions._schema_path().read_bytes())
    refresh(workspace / prefix / "project.yaml")
    service = source_alignment.SourceAlignment(SimpleNamespace(state_dir=state), app, sync, lambda: "new",
                                                refresh_catalog=refresh)
    return service, workspace / prefix, saved


def test_alignment_recovers_mid_write_and_keeps_unreleased_work(tmp_path, monkeypatch):
    service, files, saved = make_source(tmp_path, monkeypatch)
    plan = service.plan("new")
    assert plan["state"] == "ready" and plan["changed_count"] == 2
    original = source_alignment.atomic_write_bytes
    def interrupt(path, data):
        if path == files / "project.yaml":
            raise OSError("power failure")
        return original(path, data)
    monkeypatch.setattr(source_alignment, "atomic_write_bytes", interrupt)
    with pytest.raises(OSError, match="power failure"):
        service.apply("new", plan["plan_digest"])
    assert service.plan("new")["state"] == "resume_required" and not saved
    assert (files / "feature").read_bytes() == b"stable"
    monkeypatch.setattr(source_alignment, "atomic_write_bytes", original)
    result = service.apply("new", plan["plan_digest"])
    assert result["source_commit"] == "commit" and "1.0.1" in (files / "project.yaml").read_text()
    assert result["result_digest"] == saved[0].digest and (files / "local").read_bytes() == b"unreleased"
    assert service.apply("new", plan["plan_digest"]) == result and len(saved) == 1


def test_catalog_recovers_after_file_alignment_before_forge_checkpoint(tmp_path, monkeypatch):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    service, files, saved = make_source(tmp_path, monkeypatch)
    catalog = ApplicationRegistryProjection(service.store.state_dir)
    plan = service.plan("new")
    refresh = service.refresh_catalog

    def interrupted(path):
        raise OSError("catalog interrupted")

    monkeypatch.setattr(service, "refresh_catalog", interrupted)
    with pytest.raises(OSError, match="catalog interrupted"):
        service.apply("new", plan["plan_digest"])
    assert not saved and "1.0.1" in (files / "project.yaml").read_text()
    assert catalog.get_development_project("project1")["version"] == "1.0.0"
    monkeypatch.setattr(service, "refresh_catalog", refresh)
    receipt = service.apply("new", plan["plan_digest"])
    assert catalog.list_development_projects()[0]["version"] == receipt["version"] == "1.0.1"
    assert service.apply("new", plan["plan_digest"]) == receipt and len(saved) == 1


def test_conflicting_changes_or_stale_preconditions_never_overwrite_dev(tmp_path, monkeypatch):
    service, files, saved = make_source(tmp_path, monkeypatch)
    plan = service.plan("new")
    (files / "local").write_bytes(b"edited later")
    with pytest.raises(ValueError, match="Review"):
        service.apply("new", plan["plan_digest"])
    (files / "feature").write_bytes(b"independent implementation")
    conflicted = service.plan("new")
    assert conflicted["state"] == "conflict" and conflicted["conflicts"] == ["projects/project1/feature"]
    with pytest.raises(ValueError, match="conflicting"):
        service.apply("new", conflicted["plan_digest"])
    assert not saved and (files / "feature").read_bytes() == b"independent implementation"
    service.public_digest = lambda: "superseded"
    with pytest.raises(ValueError, match="Public Stable changed"):
        service.plan("new")


def test_observation_only_uses_integration_for_the_exact_development_checkpoint(tmp_path, monkeypatch):
    service, _, _ = make_source(tmp_path, monkeypatch)
    plan = service.plan("new")
    receipt = service.apply("new", plan["plan_digest"])
    head = tmp_path / "state/artifact_pipeline/checkpoint-intents/projects/project1/confirmed.json"
    head.parent.mkdir(parents=True)
    observation = {"operation_id": "align-" + plan["plan_digest"][7:], "commit": receipt["source_commit"],
                   "snapshot_digest": receipt["result_digest"], "integration": {"state": "integrated"}}
    head.write_text(json.dumps(observation))
    assert source_alignment.read_basis(service.store.state_dir, service.app)["integration"] == {"state": "integrated"}
    head.write_text(json.dumps({**observation, "commit": "newer-unrelated"}))
    assert source_alignment.read_basis(service.store.state_dir, service.app)["integration"] is None
