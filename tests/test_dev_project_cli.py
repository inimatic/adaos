from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from types import SimpleNamespace

import pytest
from click import unstyle
from typer.testing import CliRunner

from adaos.apps.cli.commands import dev_project


def test_registry_rebuild_reports_superseded_source_scan_as_incomplete(monkeypatch):
    outcome = {"status": "superseded", "reason": "project_registry_sources_changed", "indexed": 0}
    monkeypatch.setattr(dev_project.compositions, "rebuild_registry_projection", lambda: outcome)
    result = CliRunner().invoke(dev_project.app, ["registry-rebuild", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output) == outcome


def test_application_registry_cli_repairs_observations_without_reexecuting_owner_effects(tmp_path, monkeypatch):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore
    from adaos.services import runtime_identity
    from test_application_registry_navigation import application

    state = tmp_path / "state"
    store = ApplicationStore(state)
    app = application()
    store.save_application(app, expected_revision=0)
    monkeypatch.setattr(dev_project, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state)))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    runner = CliRunner()
    result = runner.invoke(dev_project.app, ["registry-rebuild", "--application-profile", "--json"])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    assert receipt["navigation"]["status"] == "ready"
    assert receipt["operations"]["status"] == "ready"
    nav = ApplicationRegistryProjection(state).navigation
    nav.begin_definition(app.application_id, replace(app, revision=2))
    result = runner.invoke(dev_project.app, ["registry-recover", "--limit", "1", "--json"])
    assert result.exit_code == 0, result.output
    receipt = json.loads(result.output)
    assert receipt["recovery"]["recovered"] == 1
    assert receipt["navigation"]["pending_intents"] == 0
    assert store.get_application(app.application_id) == app


def test_candidate_runtime_cannot_repair_shared_application_registry(monkeypatch):
    from adaos.services import runtime_identity

    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    result = CliRunner().invoke(dev_project.app, ["registry-recover", "--json"])
    assert result.exit_code != 0
    assert "Shared Application repair denied" in result.output
    result = CliRunner().invoke(dev_project.app, ["registry-discard-snapshot", "--epoch-id", "apreg.epoch.test", "--json"])
    assert result.exit_code != 0 and "Shared Application repair denied" in result.output
    result = CliRunner().invoke(dev_project.app, ["registry-recover", "--project-id", "target", "--json"])
    assert result.exit_code != 0 and "Shared Application repair denied" in result.output
    result = CliRunner().invoke(dev_project.app, ["registry-recover", "--application-id", "target",
                                                "--application-fact", "installation", "--json"])
    assert result.exit_code != 0 and "Shared Application repair denied" in result.output


def test_registry_recovers_only_the_addressed_native_release_projection(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection, NavigationProjectionUnavailable
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application, release

    state = tmp_path / "state"
    store = ApplicationStore(state)
    registry = ApplicationRegistryProjection(state)
    nav = registry.navigation
    nav.rebuild(store)
    target = store.save_application(application("target"), expected_revision=0)
    other = store.save_application(application("other"), expected_revision=0)
    wanted = store.put_release(release(target))
    untouched = store.put_release(release(other))
    target_ref = (wanted.application_id, wanted.release_digest)
    other_ref = (untouched.application_id, untouched.release_digest)
    native = store._release_path(*target_ref)
    original = native.read_bytes()
    expected = nav.release_interface(*target_ref, current_source=True)
    neighboring = nav.release_interface(*other_ref, current_source=True)
    with registry._connect() as con:
        con.execute("""UPDATE application_release_interface SET payload_json='{}'
                       WHERE application_id=? AND release_digest=?""", target_ref)
    with pytest.raises(NavigationProjectionUnavailable, match="invalid_prepared_interface"):
        nav.release_interface(*target_ref, current_source=True)

    monkeypatch.setattr(dev_project, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state)))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(ApplicationNavigationProjection, "rebuild",
                        lambda *_, **__: pytest.fail("addressed recovery entered the global rebuild"))
    monkeypatch.setattr(ApplicationStore, "list_releases",
                        lambda *_, **__: pytest.fail("addressed recovery opened release history"))
    runner = CliRunner()
    arguments = ["registry-recover", "--application-id", wanted.application_id,
                 "--release-digest", wanted.release_digest, "--json"]
    repaired = runner.invoke(dev_project.app, arguments)
    assert repaired.exit_code == 0, repaired.output
    assert json.loads(repaired.output) == {"status": "recovered", "application_id": wanted.application_id,
                                         "release_digest": wanted.release_digest, "changed": True}
    assert nav.release_interface(*target_ref, current_source=True) == expected
    assert nav.release_interface(*other_ref, current_source=True) == neighboring
    assert native.read_bytes() == original

    again = runner.invoke(dev_project.app, arguments)
    assert again.exit_code == 0 and json.loads(again.output)["changed"] is False
    diagnostics = ["registry-diagnostics", *arguments[1:]]
    current = runner.invoke(dev_project.app, diagnostics)
    assert current.exit_code == 0, current.output
    observed = json.loads(current.output)
    binding = {"source_bytes_digest": "sha256:" + hashlib.sha256(original).hexdigest(),
               "source_record_digest": expected["source_record_digest"],
               "descriptor_digest": expected["descriptor_digest"],
               "permission_profile_digest": wanted.permission_profile_digest}
    assert observed["projection"]["last_known_good_binding"] == {"status": "current", **binding}
    assert observed["source"]["permission_profile_digest"] == binding["permission_profile_digest"]

    source_id = nav.release_validation_source(*target_ref).source_id
    with registry._connect() as con:
        con.execute("DELETE FROM validation_report WHERE source_id=?", (source_id,))
        con.execute("DELETE FROM projection_source WHERE source_id=?", (source_id,))
    legacy = runner.invoke(dev_project.app, arguments)
    assert legacy.exit_code == 0 and json.loads(legacy.output)["changed"] is True
    assert nav.release_interface(*target_ref, current_source=True) == expected

    invalid_payload = json.loads(original)
    invalid_payload["permission_profile_digest"] = "sha256:" + "f" * 64
    invalid_payload["acceptance_evidence"][0]["note"] = "private release source text"
    invalid_bytes = json.dumps(invalid_payload).encode()
    native.write_bytes(invalid_bytes)
    stale = runner.invoke(dev_project.app, diagnostics)
    assert stale.exit_code == 0, stale.output
    assert "private release source text" not in stale.output
    observed = json.loads(stale.output)
    assert observed["source"]["status"] == "invalid"
    assert observed["projection"]["validation_status"] == "valid"
    assert observed["projection"]["last_known_good_binding"] == {"status": "stale", **binding}
    assert nav.release_interface(*target_ref, current_source=True) is None
    with pytest.raises(ValueError, match="permission_profile_digest mismatch"):
        store.get_release_access_declarations(*target_ref, verify_release_record=True)

    refused = runner.invoke(dev_project.app, arguments)
    assert refused.exit_code == 1 and json.loads(refused.output)["reason"] == "application_release_source_invalid"
    assert native.read_bytes() == invalid_bytes
    rejected = runner.invoke(dev_project.app, diagnostics)
    observed = json.loads(rejected.output)
    assert observed["projection"]["validation_status"] == "invalid"
    assert observed["projection"]["checked_digest"] == "sha256:" + hashlib.sha256(invalid_bytes).hexdigest()
    assert observed["projection"]["last_known_good_binding"] == {"status": "stale", **binding}
    refused = runner.invoke(dev_project.app, arguments)
    assert refused.exit_code == 1 and json.loads(refused.output)["reason"] == "application_release_source_invalid"
    with registry._connect() as con:
        assert con.execute("SELECT count(*) FROM validation_report WHERE source_id=? AND status='invalid'",
                           (source_id,)).fetchone()[0] == 1

    native.unlink()
    missing = runner.invoke(dev_project.app, arguments)
    assert missing.exit_code == 1 and json.loads(missing.output)["reason"] == "application_release_source_unavailable"
    observed = json.loads(runner.invoke(dev_project.app, diagnostics).output)
    assert observed["source"]["status"] == observed["projection"]["validation_status"] == "missing"
    assert observed["projection"]["last_known_good_binding"] == {"status": "stale", **binding}
    native.write_bytes(original)
    restored = runner.invoke(dev_project.app, arguments)
    assert restored.exit_code == 0 and json.loads(restored.output)["changed"] is True
    observed = json.loads(runner.invoke(dev_project.app, diagnostics).output)
    assert observed["source"]["status"] == "valid"
    assert observed["projection"]["last_known_good_binding"] == {"status": "current", **binding}
    assert nav.release_interface(*target_ref, current_source=True) == expected
    assert nav.release_interface(*other_ref, current_source=True) == neighboring


@pytest.mark.parametrize("fact", ["definition", "installation"])
def test_registry_retains_validation_for_a_single_interrupted_current_record(tmp_path, monkeypatch, fact):
    from adaos.services import runtime_identity
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection
    from adaos.services.applications.registry_source_validation import ApplicationRecordFact
    from adaos.services.applications.store import ApplicationStore, ApplicationStoreError
    from test_application_registry_navigation import application, installation, release

    state = tmp_path / "state"
    store = ApplicationStore(state)
    registry = ApplicationRegistryProjection(state)
    nav = registry.navigation
    nav.rebuild(store)
    app = store.save_application(application("target"), expected_revision=0)
    neighbor = store.save_application(application("neighbor"), expected_revision=0)
    stable = store.put_release(release(app))
    update = store.put_release(release(app, version="1.1.0"))
    store.save_installation(installation(stable), expected_revision=0)
    neighboring = store.put_release(release(neighbor, presentation="neighbor_screen"))
    store.save_installation(installation(neighboring), expected_revision=0)
    kind = ApplicationRecordFact(fact)
    source = nav.current_record_validation_source(app.application_id, kind)
    neighbor_source = nav.current_record_validation_source(neighbor.application_id, kind)
    neighbor_bytes = neighbor_source.path.read_bytes()
    neighbor_report = nav.observe_source_validation(neighbor_source, "sha256:" + hashlib.sha256(neighbor_bytes).hexdigest())
    monkeypatch.setattr(dev_project, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state)))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    runner = CliRunner()
    identity = ["--application-id", app.application_id, "--application-fact", fact, "--json"]

    initial = runner.invoke(dev_project.app, ["registry-diagnostics", *identity])
    assert initial.exit_code == 0, initial.output
    first = json.loads(initial.output)["projection"]["last_known_good_binding"]
    assert first["status"] == "current" and first["revision"] == 1
    if kind == ApplicationRecordFact.INSTALLATION:
        assert first["installed_release_digest"] == stable.release_digest

    with monkeypatch.context() as interrupted:
        interrupted.setattr(ApplicationNavigationProjection, f"finish_{fact}", lambda *_: False)
        if kind == ApplicationRecordFact.DEFINITION:
            store.save_application(replace(app, revision=2, display={"title": "Updated"}), expected_revision=1)
        else:
            store.save_installation(installation(update, revision=2), expected_revision=1)
    committed = source.path.read_bytes()
    invalid = json.loads(committed)
    invalid["application_id"] = "wrong-owner"
    invalid_bytes = json.dumps(invalid).encode()
    source.path.write_bytes(invalid_bytes)
    read_native = store.get_application if kind == ApplicationRecordFact.DEFINITION else store.get_installation
    with pytest.raises(ApplicationStoreError, match="path identity mismatch"):
        read_native(app.application_id)
    with monkeypatch.context() as addressed:
        addressed.setattr(ApplicationNavigationProjection, "rebuild",
                          lambda *_, **__: pytest.fail("addressed recovery entered the global rebuild"))
        refused = runner.invoke(dev_project.app, ["registry-recover", *identity])
    assert refused.exit_code == 1 and json.loads(refused.output)["reason"] == f"application_{fact}_source_invalid"
    assert nav.recover_pending(store, older_than_seconds=0)["pending"] == 1
    stale = runner.invoke(dev_project.app, ["registry-diagnostics", *identity])
    assert stale.exit_code == 0 and "wrong-owner" not in stale.output
    rejected = json.loads(stale.output)
    assert rejected["projection"]["validation_status"] == rejected["source"]["status"] == "invalid"
    assert rejected["projection"]["checked_digest"] == "sha256:" + hashlib.sha256(invalid_bytes).hexdigest()
    assert rejected["projection"]["last_known_good_binding"] == {**first, "status": "stale"}
    assert source.path.read_bytes() == invalid_bytes

    source.path.write_bytes(committed)
    if kind == ApplicationRecordFact.DEFINITION:
        assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    else:
        registry.start_epoch(runtime_instance_id="after-interrupted-installation")
        assert nav.rebuild(store)["status"] == "ready"
        assert nav.diagnostics()["pending_intents"] == 0
    restored = runner.invoke(dev_project.app, ["registry-diagnostics", *identity])
    second = json.loads(restored.output)["projection"]["last_known_good_binding"]
    assert second["status"] == "current" and second["revision"] == 2
    assert second["source_bytes_digest"] == "sha256:" + hashlib.sha256(committed).hexdigest()
    if kind == ApplicationRecordFact.INSTALLATION:
        assert second["installed_release_digest"] == update.release_digest
    assert read_native(app.application_id).revision == 2
    with registry._connect() as con:
        con.execute("DELETE FROM validation_report WHERE source_id=?", (source.source_id,))
        con.execute("DELETE FROM projection_source WHERE source_id=?", (source.source_id,))
    with monkeypatch.context() as addressed:
        addressed.setattr(ApplicationNavigationProjection, "rebuild",
                          lambda *_, **__: pytest.fail("addressed recovery entered the global rebuild"))
        backfilled = runner.invoke(dev_project.app, ["registry-recover", *identity])
    assert backfilled.exit_code == 0 and json.loads(backfilled.output)["status"] == "recovered"
    assert nav.observe_source_validation(source, second["source_bytes_digest"])["last_known_good_binding"] == second
    assert source.path.read_bytes() == committed
    assert neighbor_source.path.read_bytes() == neighbor_bytes
    assert nav.observe_source_validation(neighbor_source, neighbor_report["checked_digest"]) == neighbor_report


def test_registry_recover_clears_quarantine_for_only_the_corrected_dev_source(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from test_application_registry_projection import _project, _rebuild, _write_project

    state, projects = tmp_path / "state", tmp_path / "projects"
    registry = ApplicationRegistryProjection(state)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state))
    target = _project("target", "scenario:target")
    _write_project(projects, target)
    _write_project(projects, _project("unrelated", "scenario:unrelated"))
    manifest = projects / "target" / "project.yaml"
    manifest.write_text("id: [unterminated\n", encoding="utf-8")
    assert _rebuild(registry, projects)["invalid"] == 1
    unrelated = registry.get_development_project("unrelated")
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(dev_project.compositions, "require_ctx", lambda _: ctx)
    monkeypatch.setattr(dev_project.compositions, "_root_parent", lambda: projects)
    monkeypatch.setattr(ApplicationRegistryProjection, "rebuild_development_projects",
                        lambda *_, **__: pytest.fail("addressed recovery entered the global rebuild"))

    arguments = ["registry-recover", "--project-id", "target", "--json"]
    runner = CliRunner()
    rejected = runner.invoke(dev_project.app, arguments)
    assert rejected.exit_code == 1 and json.loads(rejected.output)["status"] == "rejected"
    assert registry.get_development_project("target") is None

    _write_project(projects, target)
    recovered = runner.invoke(dev_project.app, arguments)
    assert recovered.exit_code == 0, recovered.output
    outcome = json.loads(recovered.output)
    assert outcome["status"] == "recovered" and outcome["project_ref"] == "project:target"
    assert outcome["observation"]["source"]["status"] == "valid"
    assert outcome["observation"]["projection"]["status"] == "current"
    assert registry.get_development_project("target")["primary_ref"] == "scenario:target"
    assert registry.get_development_project("unrelated") == unrelated


def test_registry_recovers_only_the_addressed_workspace_manifest(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.project_install import _parse_workspace_project
    from test_application_registry_projection import _project, _rebuild, _write_project

    state, workspace, dev = tmp_path / "state", tmp_path / "workspace", tmp_path / "dev"
    projects = workspace / "projects"
    registry = ApplicationRegistryProjection(state)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state, workspace_dir=lambda: workspace))
    target = _project("target", "scenario:workspace_target")
    _write_project(dev, _project("target", "scenario:dev_target"))
    _rebuild(registry, dev)
    _write_project(projects, target)
    _write_project(projects, _project("unrelated", "scenario:unrelated"))
    manifest = projects / "target" / "project.yaml"
    good_manifest = manifest.read_bytes()
    manifest.write_text("id: [unterminated\n", encoding="utf-8")
    schema = dev_project.compositions._schema_path().read_bytes()
    assert registry.rebuild_workspace_projects(projects, parser=_parse_workspace_project, schema_bytes=schema)["invalid"] == 1
    unrelated = registry.workspace_projects_by_ids(("unrelated",))
    dev_target = registry.get_development_project("target")

    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    monkeypatch.setattr(dev_project.compositions, "require_ctx", lambda _: ctx)
    monkeypatch.setattr(ApplicationRegistryProjection, "rebuild_workspace_projects",
                        lambda *_, **__: pytest.fail("addressed recovery entered the global rebuild"))
    arguments = ["--project-id", "target", "--workspace", "--json"]
    runner = CliRunner()

    initial = runner.invoke(dev_project.app, ["registry-diagnostics", *arguments])
    assert initial.exit_code == 0, initial.output
    assert json.loads(initial.output)["source"]["status"] == "invalid"
    assert json.loads(initial.output)["projection"]["status"] == "current"
    wrong_identity = good_manifest.replace(b"id: target", b"id: unrelated", 1)
    assert wrong_identity != good_manifest
    manifest.write_bytes(wrong_identity)
    diagnosed = runner.invoke(dev_project.app, ["registry-diagnostics", *arguments])
    assert diagnosed.exit_code == 0, diagnosed.output
    assert json.loads(diagnosed.output)["source"]["status"] == "invalid"
    rejected = runner.invoke(dev_project.app, ["registry-recover", *arguments])
    assert rejected.exit_code == 1 and json.loads(rejected.output)["status"] == "rejected"

    manifest.write_bytes(good_manifest)
    (manifest.parent / "README.md").write_text("# Current Workspace source\n", encoding="utf-8")
    recovered = runner.invoke(dev_project.app, ["registry-recover", *arguments])
    assert recovered.exit_code == 0, recovered.output
    observation = json.loads(recovered.output)["observation"]
    assert observation["source"]["status"] == "valid" and observation["projection"]["status"] == "current"
    [indexed] = registry.workspace_projects_by_ids(("target",))
    assert indexed["readme"] == "# Current Workspace source\n"
    assert indexed["primary_ref"] == "scenario:workspace_target"
    assert registry.workspace_projects_by_ids(("unrelated",)) == unrelated
    assert registry.get_development_project("target") == dev_target


@pytest.mark.parametrize("verify_snapshot", (True, False))
def test_registry_cli_discards_only_the_addressed_closed_snapshot(tmp_path, monkeypatch, verify_snapshot):
    from adaos.services import runtime_identity
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    registry = ApplicationRegistryProjection(tmp_path)
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(dev_project, "get_ctx", lambda: ctx)
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    epoch = registry.start_epoch(runtime_instance_id="runtime.previous")
    epoch_id = epoch["epoch_id"]
    runner = CliRunner()

    def discard(target):
        response = runner.invoke(dev_project.app, ["registry-discard-snapshot", "--epoch-id", target, "--json"])
        return response.exit_code, json.loads(response.output)

    code, denied = discard(epoch_id)
    assert code == 1 and denied["reason"] == "projection_epoch_open"
    seal = registry.seal_epoch(epoch_id, verify_snapshot=verify_snapshot)
    prior = registry.snapshot_trust_state(for_startup=True)
    code, denied = discard("apreg.epoch.other")
    assert code == 1 and denied["reason"] == "projection_epoch_changed"
    assert registry.latest_epoch() == seal

    code, discarded = discard(epoch_id)
    assert code == 0 and discarded["status"] == "discarded" and discarded["changed"] is True
    assert registry.latest_epoch()["projection_digest"] == seal["projection_digest"]
    assert registry.snapshot_trust_state(for_startup=True)["reason"] == "discarded_by_operator"
    code, retried = discard(epoch_id)
    assert code == 0 and retried == {**discarded, "changed": False}

    committed = {}
    registry.start_epoch(runtime_instance_id="runtime.next", previous_snapshot_trust=prior, startup_trust_sink=committed)
    assert committed["trusted_snapshot"] is False and committed["reason"] == "discarded_by_operator"
    assert registry.runtime_start_snapshot_trust_state()["projection_status"] == "untrusted_rebuild"
    assert registry.navigation.interactive_navigation_readiness(require_prepared=True) == "preparing"


def test_registry_cli_exposes_separate_placement_observation_repair(tmp_path, monkeypatch):
    from adaos.services import runtime_identity
    from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
    from adaos.services.project_deployment.store import ProjectDeploymentStore

    state = tmp_path / "state"
    monkeypatch.setattr(dev_project, "get_ctx", lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state)))
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: False)
    runner = CliRunner()
    denied = runner.invoke(dev_project.app, ["registry-rebuild", "--placement-profile", "--json"])
    assert denied.exit_code != 0 and "Shared Application repair denied" in denied.output
    index = ActivationObservationIndex(ProjectDeploymentStore(state_dir=state))
    assert not index.path.exists()
    monkeypatch.setattr(runtime_identity, "runtime_shared_state_write_authorized", lambda: True)
    result = runner.invoke(dev_project.app, ["registry-rebuild", "--placement-profile", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["placement_observation"] == {"status": "ready", "activation_refs": 0}
    result = runner.invoke(dev_project.app, ["registry-diagnostics", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["placement_observation"]["status"] == "ready"


def _source() -> dict[str, object]:
    return {
        "source_revision": "sha256:" + "a" * 64,
        "file_count": 3,
        "size_bytes": 42,
        "components": [{"ref": "skill:kanban_skill"}],
    }


def _release() -> dict[str, object]:
    return {
        "project_id": "kanban",
        "version": "0.1.0",
        "release_digest": "sha256:" + "b" * 64,
        "packages": [],
    }


def test_dev_project_list_uses_project_composition_registry(monkeypatch) -> None:
    monkeypatch.setattr(
        dev_project,
        "_list_project_records",
        lambda service, profile=None, limit=500: [
            {"id": "kanban", "version": "0.1.0", "stage": "alpha"}
        ],
    )
    monkeypatch.setattr(dev_project, "_service", lambda: SimpleNamespace())

    result = CliRunner().invoke(dev_project.app, ["list", "--json"])

    assert result.exit_code == 0, result.output
    assert '"id": "kanban"' in result.output


def test_dev_project_registry_diagnostics_outputs_projection_payload(monkeypatch) -> None:
    monkeypatch.setattr(
        dev_project,
        "_registry_diagnostics",
        lambda: {
            "schema": "adaos.application.registry_projection.diagnostics.v1",
            "projection_status": "ready",
            "trusted_snapshot": {"trusted_snapshot": True, "reason": "trusted"},
            "epoch": {"epoch_id": "apreg.epoch.test", "seal_status": "complete"},
            "source_counts": [
                {
                    "source_kind": "dev_project_manifest",
                    "validation_status": "valid",
                    "count": 2,
                }
            ],
            "stale_rows": [],
            "recent_operations": [
                {
                    "action": "rebuild_dev_projects",
                    "status": "completed",
                    "indexed": 2,
                    "invalid": 0,
                }
            ],
            "query_ms": 1.5,
        },
    )

    result = CliRunner().invoke(dev_project.app, ["registry-diagnostics", "--json"])

    assert result.exit_code == 0, result.output
    assert '"projection_status": "ready"' in result.output
    assert '"trusted_snapshot": true' in result.output


def test_dev_project_registry_diagnostics_can_observe_one_project_without_global_diagnostics(monkeypatch) -> None:
    def unexpected():
        pytest.fail("exact source diagnostics enumerated the registry")

    observation = {"project_ref": "project:kanban", "source": {"status": "invalid"}, "projection": {"status": "stale"}}
    monkeypatch.setattr(dev_project, "_registry_diagnostics", unexpected)
    monkeypatch.setattr(dev_project.compositions, "inspect_registry_project_source",
                        lambda target, *, workspace: observation if target == "kanban" and not workspace else pytest.fail(target))
    result = CliRunner().invoke(dev_project.app, ["registry-diagnostics", "--project-id", "kanban", "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == observation


def test_dev_project_create_can_adopt_existing_primary_component(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def create_for_existing_component(project_id, **kwargs):
        calls.append({"project_id": project_id, **kwargs})
        return {
            "ok": True,
            "project": {"id": project_id, "version": "0.1.0"},
            "created_component": False,
        }

    monkeypatch.setattr(
        dev_project.compositions,
        "create_for_existing_component",
        create_for_existing_component,
    )

    result = CliRunner().invoke(
        dev_project.app,
        [
            "create",
            "kanban",
            "--primary-kind",
            "scenario",
            "--primary-id",
            "kanban_ui",
            "--existing",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["project_id"] == "kanban"
    assert calls[0]["component_id"] == "kanban_ui"
    assert calls[0]["entrypoints"][0]["presentation"] == "scenario:kanban_ui"
    assert '"created_component": false' in result.output


def test_dev_project_attach_uses_project_composition_authority(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def ensure_owned_component(project_id, component_ref, **kwargs):
        calls.append(
            {
                "project_id": project_id,
                "component_ref": component_ref,
                **kwargs,
            }
        )
        return {
            "ok": True,
            "idempotent": False,
            "project": {"id": project_id},
        }

    monkeypatch.setattr(
        dev_project.compositions,
        "ensure_owned_component",
        ensure_owned_component,
    )

    result = CliRunner().invoke(
        dev_project.app,
        [
            "attach",
            "builder",
            "skill:builder_skill",
            "--role",
            "implementation",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "project_id": "builder",
            "component_ref": "skill:builder_skill",
            "role": "implementation",
            "exposure": "project_only",
            "lifecycle": "bound",
        }
    ]
    assert '"idempotent": false' in result.output


def test_dev_project_fork_materializes_complete_workspace_project(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class Service:
        def create_project_local_fork(self, project_id: str, **kwargs):
            calls.append({"project_id": project_id, **kwargs})
            return {
                "ok": True,
                "status": "materialized",
                "project_id": project_id,
                "components": [{"kind": "scenario", "name": "kanban"}],
            }

    monkeypatch.setattr(dev_project, "_service", Service)

    result = CliRunner().invoke(
        dev_project.app,
        ["fork", "kanban", "--actor", "codex:e2e", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert calls == [{"project_id": "kanban", "actor": "codex:e2e", "refresh": False}]
    assert '"status": "materialized"' in result.output


def test_dev_project_fork_can_refresh_divergent_source(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class Service:
        def create_project_local_fork(self, project_id: str, **kwargs):
            calls.append({"project_id": project_id, **kwargs})
            return {
                "ok": True,
                "status": "materialized",
                "project_id": project_id,
                "strategy": "refresh_local_fork",
            }

    monkeypatch.setattr(dev_project, "_service", Service)

    result = CliRunner().invoke(
        dev_project.app,
        ["fork", "kanban", "--actor", "codex:e2e", "--refresh", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert calls == [{"project_id": "kanban", "actor": "codex:e2e", "refresh": True}]
    assert '"strategy": "refresh_local_fork"' in result.output


def test_dev_project_depend_declares_shared_dependency(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def ensure_dependency(project_id, dependency_ref, **kwargs):
        calls.append(
            {
                "project_id": project_id,
                "dependency_ref": dependency_ref,
                **kwargs,
            }
        )
        return {
            "ok": True,
            "idempotent": False,
            "project": {"id": project_id},
        }

    monkeypatch.setattr(
        dev_project.compositions,
        "ensure_dependency",
        ensure_dependency,
    )

    result = CliRunner().invoke(
        dev_project.app,
        [
            "depend",
            "builder",
            "skill:voice_chat_skill",
            "--version",
            "^0.1",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "project_id": "builder",
            "dependency_ref": "skill:voice_chat_skill",
            "version": "^0.1",
        }
    ]


def test_dev_project_push_uses_content_revision_and_can_stay_local(
    monkeypatch,
    tmp_path,
) -> None:
    installed_workspace = tmp_path / "installed-workspace"
    service = SimpleNamespace(workspace_root=installed_workspace)
    captured: dict[str, object] = {}
    monkeypatch.setattr(dev_project, "_service", lambda: service)
    monkeypatch.setattr(
        dev_project,
        "_project",
        lambda project_id: {"id": project_id, "stage": "alpha"},
    )
    monkeypatch.setattr(dev_project, "_snapshot", lambda *_: _source())
    monkeypatch.setattr(dev_project, "_dev_workspace_root", lambda *_: tmp_path)
    monkeypatch.setattr(
        dev_project,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                subnet_id="sn_test",
                node_id="node_test",
                node_settings=SimpleNamespace(id="node_test"),
            )
        ),
    )

    def build(project_id, **kwargs):
        captured.update({"project_id": project_id, **kwargs})
        return _release()

    monkeypatch.setattr(dev_project.project_cli, "_build_project_release", build)
    monkeypatch.setattr(
        dev_project.project_cli,
        "_publish_project_release",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("local-only push must not publish")
        ),
    )

    result = CliRunner().invoke(
        dev_project.app,
        ["push", "kanban", "--bump", "none", "--local-only", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert captured["revision"] == _source()["source_revision"]
    assert captured["workspace_root"] == tmp_path
    assert captured["lock_workspace_root"] == installed_workspace
    assert captured["forge"] == "content-addressed-dev"
    assert '"publication_stage": "alpha"' in result.output
    assert '"publication"' not in result.output


def test_dev_project_push_publishes_release_by_default(monkeypatch, tmp_path) -> None:
    service = SimpleNamespace()
    published: list[dict[str, object]] = []
    monkeypatch.setattr(dev_project, "_service", lambda: service)
    monkeypatch.setattr(
        dev_project,
        "_project",
        lambda project_id: {"id": project_id, "stage": "beta"},
    )
    monkeypatch.setattr(dev_project, "_snapshot", lambda *_: _source())
    monkeypatch.setattr(dev_project, "_dev_workspace_root", lambda *_: tmp_path)
    monkeypatch.setattr(
        dev_project,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                subnet_id="sn_test",
                node_settings=SimpleNamespace(id="node_test"),
            )
        ),
    )
    monkeypatch.setattr(
        dev_project.project_cli,
        "_build_project_release",
        lambda *args, **kwargs: _release(),
    )
    monkeypatch.setattr(
        dev_project.project_cli,
        "_publish_project_release",
        lambda payload, **kwargs: published.append(dict(payload))
        or {"published": True},
    )

    result = CliRunner().invoke(
        dev_project.app,
        ["push", "kanban", "--bump", "none", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert published[0]["project_id"] == "kanban"
    assert '"published": true' in result.output


def test_dev_project_push_rolls_back_version_when_build_fails(
    monkeypatch,
    tmp_path,
) -> None:
    project_root = tmp_path / "projects" / "kanban"
    project_root.mkdir(parents=True)
    manifest = project_root / "project.yaml"
    manifest.write_text("version: 1.2.3\n", encoding="utf-8")
    original = manifest.read_bytes()
    project = {
        "id": "kanban",
        "version": "1.2.3",
        "manifest_digest": "sha256:" + "c" * 64,
        "source_path": str(project_root),
        "publication": {"stage": "alpha"},
    }
    monkeypatch.setattr(dev_project, "_service", lambda: SimpleNamespace())
    monkeypatch.setattr(dev_project, "_project", lambda *_: dict(project))
    monkeypatch.setattr(dev_project, "_dev_workspace_root", lambda *_: tmp_path)
    monkeypatch.setattr(dev_project, "_occupied_project_versions", lambda *_: set())

    def replace(_project_id, replacement, **_kwargs):
        assert replacement["version"] == "1.2.4"
        manifest.write_text("version: 1.2.4\n", encoding="utf-8")
        return {**project, **replacement}

    monkeypatch.setattr(dev_project.compositions, "replace", replace)
    monkeypatch.setattr(
        dev_project,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                subnet_id="sn_test",
                node_settings=SimpleNamespace(id="node_test"),
            )
        ),
    )
    monkeypatch.setattr(
        dev_project,
        "_snapshot",
        lambda *_: (_ for _ in ()).throw(RuntimeError("broken source")),
    )

    result = CliRunner().invoke(dev_project.app, ["push", "kanban"])

    assert result.exit_code == 1
    assert manifest.read_bytes() == original


def test_dev_project_push_skips_occupied_patch_version(monkeypatch, tmp_path) -> None:
    project_root = tmp_path / "projects" / "builder"
    project_root.mkdir(parents=True)
    manifest = project_root / "project.yaml"
    manifest.write_text("version: 0.2.69\n", encoding="utf-8")
    project = {
        "id": "builder",
        "version": "0.2.69",
        "manifest_digest": "sha256:" + "c" * 64,
        "source_path": str(project_root),
        "publication": {"stage": "alpha"},
    }
    monkeypatch.setattr(dev_project, "_service", lambda: SimpleNamespace())
    monkeypatch.setattr(dev_project, "_project", lambda *_: dict(project))
    monkeypatch.setattr(dev_project, "_dev_workspace_root", lambda *_: tmp_path)
    monkeypatch.setattr(
        dev_project,
        "_occupied_project_versions",
        lambda *_: {"0.2.70"},
    )

    def replace(_project_id, replacement, **_kwargs):
        assert replacement["version"] == "0.2.71"
        manifest.write_text("version: 0.2.71\n", encoding="utf-8")
        return {**project, **replacement}

    monkeypatch.setattr(dev_project.compositions, "replace", replace)
    monkeypatch.setattr(
        dev_project,
        "get_ctx",
        lambda: SimpleNamespace(
            config=SimpleNamespace(
                subnet_id="sn_test",
                node_settings=SimpleNamespace(id="node_test"),
            )
        ),
    )
    monkeypatch.setattr(dev_project, "_snapshot", lambda *_: _source())
    monkeypatch.setattr(
        dev_project.project_cli,
        "_build_project_release",
        lambda *args, **kwargs: {
            **_release(),
            "project_id": "builder",
            "version": "0.2.71",
        },
    )
    monkeypatch.setattr(
        dev_project.project_cli,
        "_publish_project_release",
        lambda *_args, **_kwargs: {"published": True},
    )

    result = CliRunner().invoke(dev_project.app, ["push", "builder", "--json"])

    assert result.exit_code == 0, result.output
    assert '"skipped_occupied_versions": [' in result.output
    assert '"0.2.70"' in result.output
    assert manifest.read_text(encoding="utf-8") == "version: 0.2.71\n"


def test_dev_project_trial_uses_primary_checkpoint_and_structured_evidence(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class RootService:
        def prepare_project_candidate_from_primary_checkpoint(self, project_id, **kwargs):
            calls.append({"project_id": project_id, **kwargs})
            return {
                "candidate": {
                    "candidate_id": "candidate.kanban",
                    "project_id": project_id,
                    "version": "0.2.0",
                    "status": "trial",
                }
            }

    monkeypatch.setattr(dev_project, "_root_service", RootService)

    result = CliRunner().invoke(
        dev_project.app,
        [
            "trial",
            "kanban",
            "--change-id",
            "change-1",
            "--change-id",
            "change-2",
            "--evidence",
            "test:kanban",
            "--zone",
            "lo",
            "--approve-permissions",
            "--actor",
            "codex:e2e",
            "--approval-id",
            "approval:kanban-trial",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["change_ids"] == ("change-1", "change-2")
    assert calls[0]["validation_evidence"] == {
        "status": "passed",
        "validator": "adaos.dev.project.trial",
        "refs": ["test:kanban"],
    }
    assert calls[0]["target_zone"] == "lo"
    assert calls[0]["permission_decision"] == {
        "approved": True,
        "actor": "codex:e2e",
        "actor_type": "user",
        "approval_id": "approval:kanban-trial",
    }
    assert '"candidate_id": "candidate.kanban"' in result.output
    assert '"lifecycle_phase": "beta"' in result.output


def test_dev_project_trial_does_not_approve_permissions_implicitly(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class RootService:
        def prepare_project_candidate_from_primary_checkpoint(self, project_id, **kwargs):
            calls.append({"project_id": project_id, **kwargs})
            return {
                "candidate": {
                    "candidate_id": "candidate.kanban",
                    "project_id": project_id,
                    "version": "0.2.0",
                    "status": "trial",
                }
            }

    monkeypatch.setattr(dev_project, "_root_service", RootService)

    result = CliRunner().invoke(
        dev_project.app,
        ["trial", "kanban", "--change-id", "change-1", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["permission_decision"] is None


def test_dev_project_checkpoint_covers_all_owned_components(monkeypatch) -> None:
    calls: list[dict[str, object]] = []
    monkeypatch.setattr(
        dev_project,
        "_project",
        lambda _project_id: {
            "components": {
                "owned": [
                    {"ref": "scenario:kanban"},
                    {"ref": "skill:kanban_skill"},
                ]
            }
        },
    )

    class Service:
        def checkpoint_artifact(self, **kwargs):
            calls.append(kwargs)
            return {"ok": True, "kind": kwargs["kind"], "name": kwargs["artifact_id"]}

    monkeypatch.setattr(dev_project, "_service", Service)

    result = CliRunner().invoke(
        dev_project.app,
        [
            "checkpoint",
            "kanban",
            "--change-id",
            "change-1",
            "--message",
            "checkpoint kanban",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert [(item["kind"], item["artifact_id"]) for item in calls] == [
        ("scenario", "kanban"),
        ("skill", "kanban_skill"),
    ]
    assert all(item["metadata"]["change_id"] == "change-1" for item in calls)
    assert '"status": "checkpointed"' in result.output


def test_dev_project_candidate_is_inspectable(monkeypatch) -> None:
    service = SimpleNamespace(
        get_artifact_candidate=lambda candidate_id: {
            "candidate": {
                "candidate_id": candidate_id,
                "project_id": "kanban",
                "version": "0.2.0",
                "status": "trial",
            }
        }
    )
    monkeypatch.setattr(dev_project, "_root_service", lambda: service)

    result = CliRunner().invoke(
        dev_project.app,
        ["candidate", "candidate.kanban", "--json"],
    )

    assert result.exit_code == 0, result.output
    assert '"status": "trial"' in result.output


def test_dev_project_trial_decision_records_actor_and_evidence(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def decide(candidate_id, **kwargs):
        calls.append({"candidate_id": candidate_id, **kwargs})
        return {
            "candidate": {
                "candidate_id": candidate_id,
                "project_id": "kanban",
                "version": "0.2.0",
                "status": "accepted",
            }
        }

    monkeypatch.setattr(
        dev_project,
        "_root_service",
        lambda: SimpleNamespace(decide_artifact_candidate=decide),
    )

    result = CliRunner().invoke(
        dev_project.app,
        [
            "trial-decide",
            "candidate.kanban",
            "accept",
            "--actor",
            "codex:e2e",
            "--evidence",
            "trial:visual-check",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["accepted"] is True
    assert calls[0]["observations"] == (
        {
            "actor": "codex:e2e",
            "decision": "accepted",
            "evidence": ["trial:visual-check"],
        },
    )


def test_dev_project_trial_place_requires_confirmation(monkeypatch) -> None:
    monkeypatch.setattr(
        dev_project,
        "_place_local_trial",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("placement must not run without confirmation")
        ),
    )

    result = CliRunner().invoke(
        dev_project.app,
        ["trial-place", "candidate.kanban"],
    )

    assert result.exit_code == 2
    assert "requires explicit --confirm" in unstyle(result.output)


def test_dev_project_trial_place_uses_exact_candidate_and_target(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def place(candidate_id, **kwargs):
        calls.append({"candidate_id": candidate_id, **kwargs})
        return {
            "ok": True,
            "runtime_selection": {
                "application_id": "kanban",
                "release_digest": "sha256:" + "a" * 64,
                "lifecycle": "local_trial",
            },
        }

    monkeypatch.setattr(dev_project, "_place_local_trial", place)

    result = CliRunner().invoke(
        dev_project.app,
        [
            "trial-place",
            "candidate.kanban",
            "--webspace",
            "desktop",
            "--actor",
            "codex:e2e",
            "--confirm",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "candidate_id": "candidate.kanban",
            "webspace_id": "desktop",
            "actor_ref": "codex:e2e",
        }
    ]
    assert '"lifecycle_phase": "beta"' in result.output


def test_dev_project_promote_requires_confirmation(monkeypatch) -> None:
    service = SimpleNamespace(
        promote_artifact_candidate=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("promotion must not run without confirmation")
        )
    )
    monkeypatch.setattr(dev_project, "_root_service", lambda: service)

    result = CliRunner().invoke(dev_project.app, ["promote", "candidate.kanban"])

    assert result.exit_code == 2
    assert "requires explicit --confirm" in unstyle(result.output)


def test_dev_project_promote_passes_permission_receipt(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def promote_candidate(candidate_id, **kwargs):
        calls.append({"candidate_id": candidate_id, **kwargs})
        return {
            "candidate_id": candidate_id,
            "project_id": "kanban",
            "version": "0.2.0",
            "status": "published",
        }

    monkeypatch.setattr(
        dev_project,
        "_root_service",
        lambda: SimpleNamespace(promote_artifact_candidate=promote_candidate),
    )

    result = CliRunner().invoke(
        dev_project.app,
        [
            "promote",
            "candidate.kanban",
            "--confirm",
            "--actor",
            "codex:e2e",
            "--approval-id",
            "approval-1",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls[0]["permission_decision"] == {
        "approved": True,
        "actor": "codex:e2e",
        "actor_type": "user",
        "approval_id": "approval-1",
    }
    assert '"status": "published"' in result.output


def test_dev_project_publish_requires_confirmation(monkeypatch) -> None:
    service = SimpleNamespace(
        publish_project_candidate_source=lambda *_args, **_kwargs: (
            _ for _ in ()
        ).throw(AssertionError("publication must not run without confirmation"))
    )
    monkeypatch.setattr(dev_project, "_root_service", lambda: service)

    result = CliRunner().invoke(dev_project.app, ["publish", "candidate.kanban"])

    assert result.exit_code == 2
    assert "source registry publication requires explicit" in result.output
    assert "--confirm" in unstyle(result.output)


def test_dev_project_publish_uses_exact_candidate_and_registry_target(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    def publish_source(candidate_id, **kwargs):
        calls.append({"candidate_id": candidate_id, **kwargs})
        return {
            "candidate_id": candidate_id,
            "project_id": "kanban",
            "version": "0.2.0",
            "status": "published",
            "lifecycle_phase": "registry",
        }

    monkeypatch.setattr(
        dev_project,
        "_root_service",
        lambda: SimpleNamespace(publish_project_candidate_source=publish_source),
    )

    result = CliRunner().invoke(
        dev_project.app,
        [
            "publish",
            "candidate.kanban",
            "--confirm",
            "--remote",
            "registry",
            "--branch",
            "main",
            "--message",
            "publish kanban",
            "--json",
        ],
    )

    assert result.exit_code == 0, result.output
    assert calls == [
        {
            "candidate_id": "candidate.kanban",
            "remote": "registry",
            "branch": "main",
            "message": "publish kanban",
            "signoff": False,
        }
    ]
    assert '"lifecycle_phase": "registry"' in result.output
