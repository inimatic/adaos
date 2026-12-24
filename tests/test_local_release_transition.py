from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import shutil
import sqlite3
from types import SimpleNamespace

import pytest
import yaml

from adaos.domain.application import Application, ApplicationInstallation, ApplicationRelease, SelectedRuntimeEdition
from adaos.domain.artifact_release import ArtifactSourceRef, ProjectRelease, ProjectCompositionLock, ProjectMemberLock, WorkspaceLock, WorkspaceSlot
from adaos.services.applications.data_lifecycle import declared_databases
from adaos.services.applications.local_release_transition import (
    _invoke_trial_lifecycle,
    _retained_retired_components,
    bind_local_data_lifecycle,
    promote_with_local_data,
    reconcile_rejected_local_trial,
)
from adaos.services.applications.service import ApplicationService
from adaos.services.applications.runtime_channel import RuntimeChannelSnapshot
from adaos.services.applications.store import ApplicationStore
from adaos.services.applications.trial_runtime import NativeTrialRuntime, TrialRuntimeUnavailable
from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition
from adaos.services.applications.runtime_channel import RuntimeChannelConflict
from adaos.services.artifact_pipeline.packages import build_artifact_package, ContentAddressedPackageStore
from adaos.services.artifact_pipeline.storage import atomic_write_json
from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore, trial_workspace_root


def rows(path):
    with closing(sqlite3.connect(path)) as connection:
        return connection.execute("SELECT id, label FROM entries ORDER BY id").fetchall()


def test_lifecycle_hook_prepares_legacy_trial_runtime_once() -> None:
    calls = []

    class Manager:
        def invoke_active_runtime_lifecycle_hook(self, skill, **kwargs):
            calls.append((skill, kwargs["hook_key"]))
            return {"ok": True, "hook_result": {"ok": True}}

    class Runtime:
        prepared = False

        def ready_manager(self, _skill):
            if not self.prepared:
                raise RuntimeError("no versions installed")
            return Manager()

        def manager(self, *, prepare=False):
            assert prepare is True
            calls.append(("runtime", "prepare"))
            self.prepared = True
            return Manager()

    lifecycle = SimpleNamespace(
        components=(
            SimpleNamespace(
                component_ref="skill:first",
                target_manifest={"lifecycle": {"drain": "dispose"}},
            ),
            SimpleNamespace(
                component_ref="skill:second",
                target_manifest={"lifecycle": {"drain": "dispose"}},
            ),
        )
    )

    result = _invoke_trial_lifecycle(
        Runtime(), lifecycle, "drain", reason="stable_cutover"
    )

    assert calls == [
        ("runtime", "prepare"),
        ("first", "drain"),
        ("second", "drain"),
    ]
    assert result == {
        "ok": True,
        "hook": "drain",
        "components": [
            {"component_ref": "skill:first", "tool": "dispose", "ok": True},
            {"component_ref": "skill:second", "tool": "dispose", "ok": True},
        ],
    }


def test_lifecycle_hook_does_not_repair_integrity_failure() -> None:
    class Runtime:
        def ready_manager(self, _skill):
            raise TrialRuntimeUnavailable("Trial package identity mismatch")

        def manager(self, *, prepare=False):
            raise AssertionError("integrity failure must not prepare a runtime")

    lifecycle = SimpleNamespace(
        components=(
            SimpleNamespace(
                component_ref="skill:worker",
                target_manifest={"lifecycle": {"drain": "dispose"}},
            ),
        )
    )

    with pytest.raises(TrialRuntimeUnavailable, match="identity mismatch"):
        _invoke_trial_lifecycle(
            Runtime(), lifecycle, "drain", reason="stable_cutover"
        )


def test_project_upgrade_can_explicitly_retain_retired_owned_skill_data() -> None:
    release = SimpleNamespace(
        composition_lock=SimpleNamespace(
            lifecycle={
                "upgrade": {
                    "retired_components": [
                        {
                            "ref": "skill:legacy_prompt",
                            "data": "retain",
                            "reason": "Retain legacy project history after UI retirement.",
                        }
                    ]
                }
            }
        )
    )

    assert _retained_retired_components(release) == {"skill:legacy_prompt"}
    assert _retained_retired_components(
        SimpleNamespace(composition_lock=SimpleNamespace(lifecycle={}))
    ) == set()


def test_retained_retirement_does_not_reopen_unavailable_predecessor_package(
    setup,
) -> None:
    owner, _service, old, _new, _activations, _lock = setup
    packages = ContentAddressedPackageStore(
        owner.paths.state_dir() / "artifact_pipeline/packages"
    )
    predecessor = old.components[0]
    packages.package_path(predecessor.digest).unlink()
    scenario_root = owner.paths.workspace_dir().parent / "retired-scenario"
    scenario_root.mkdir()
    (scenario_root / "scenario.yaml").write_text(
        "schema: adaos.scenario.v1\nid: sample\nname: sample\nversion: 0.3.0\n",
        encoding="utf-8",
    )
    scenario = packages.put(
        build_artifact_package(
            scenario_root,
            kind="scenario",
            source_ref=old.source_ref,
        ).archive_bytes
    ).ref

    composition = ProjectCompositionLock(
        project_definition_digest="sha256:" + "c" * 64,
        profiles=(),
        members=(
            ProjectMemberLock(
                ref=scenario.key,
                package_digest=scenario.digest,
                role="primary",
                exposure="application",
                lifecycle="bound",
                relations=("presents",),
            ),
        ),
        project_dependencies=(),
        entrypoints=(),
        compatibility={},
        lifecycle={
            "upgrade": {
                "retired_components": [
                    {
                        "ref": predecessor.key,
                        "data": "retain",
                        "reason": "Retain private legacy state without executing retired code.",
                    }
                ]
            }
        },
    )
    target = ProjectRelease(
        project_id="sample",
        version="0.3.0",
        source_ref=old.source_ref,
        components=(scenario,),
        composition_lock=composition,
    ).seal()
    runtime = SimpleNamespace(
        root=owner.paths.workspace_dir().parent / "retired-trial",
        candidate_id="candidate-retired",
        release_digest=target.release_digest,
    )

    lifecycle = bind_local_data_lifecycle(owner, runtime, target)

    assert lifecycle.components == ()
    binding = json.loads(
        (runtime.root / ".adaos/data-transition.json").read_text(encoding="utf-8")
    )
    assert binding["retained_retired_components"] == [predecessor.key]
    retained_data = (
        owner.paths.workspace_dir()
        / "skills/.runtime/worker/v0.1/data/entries.sqlite"
    )
    assert retained_data.is_file()


def test_unmanaged_project_source_is_not_an_installed_migration_base(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.services.applications import local_release_transition

    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    (workspace / "projects/sample").mkdir(parents=True)
    (workspace / "projects/sample/project.yaml").write_text(
        "schema: adaos.project.v1\nid: sample\n", encoding="utf-8"
    )
    lock = WorkspaceLock(
        lock_revision=1,
        updated_at="2026-09-19T00:00:00Z",
        components=(),
        slots=(),
    )
    atomic_write_json(workspace / ".adaos/workspace.lock.json", lock.to_dict())
    owner = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: state,
            workspace_dir=lambda: workspace,
        )
    )
    runtime = SimpleNamespace(
        root=tmp_path / "trial",
        candidate_id="candidate-sample",
        release_digest="sha256:" + "a" * 64,
    )
    runtime.root.mkdir()
    release = SimpleNamespace(
        project_id="sample",
        release_digest=runtime.release_digest,
        composition_lock=SimpleNamespace(members=()),
        components=(),
    )

    class Store:
        def get_installation(self, _application_id):
            raise FileNotFoundError

        def list_installations(self):
            return []

        def read_application_runtime_channel(self, application_id):
            return RuntimeChannelSnapshot.from_legacy(application_id, ())

    monkeypatch.setattr(local_release_transition, "ApplicationStore", lambda _state: Store())
    monkeypatch.setattr(
        local_release_transition,
        "ApplicationRuntimeChannel",
        lambda *_args: SimpleNamespace(read_snapshot=lambda: RuntimeChannelSnapshot.from_legacy("sample", ())),
    )

    lifecycle = bind_local_data_lifecycle(owner, runtime, release)

    assert lifecycle.stable_digest is None
    binding = json.loads(
        (runtime.root / ".adaos/data-transition.json").read_text(encoding="utf-8")
    )
    assert binding["stable_release_digest"] is None


def test_rejecting_superseded_trial_does_not_replace_newer_runtime_selection(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.services.applications import local_release_transition
    from adaos.services.artifact_pipeline import trial_activation

    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    owner = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: state,
            workspace_dir=lambda: workspace,
        )
    )
    old_candidate = "candidate-old"
    old_digest = "sha256:" + "a" * 64
    newer_selection = SelectedRuntimeEdition(
        application_id="sample", source="local_trial", revision=2,
        runtime_root_ref="trial:candidate-new",
        release_digest="sha256:" + "b" * 64,
    )

    class Store:
        def list_selected_runtime_editions(self):
            return (newer_selection,)

    class Activations:
        def __init__(self, _root):
            pass

        def load(self, candidate_id):
            assert candidate_id == old_candidate
            return {
                "status": "detached",
                "rollback": {
                    "archive": str(
                        state
                        / "artifact_pipeline/trial-rollbacks"
                        / old_candidate
                        / "trial-old/workspace"
                    )
                },
            }

    monkeypatch.setattr(local_release_transition, "ApplicationStore", lambda _state: Store())
    monkeypatch.setattr(trial_activation, "TrialActivationStore", Activations)

    result = reconcile_rejected_local_trial(owner, old_candidate, old_digest)

    assert result == {
        "ok": True,
        "status": "superseded_runtime_selection",
        "candidate_id": old_candidate,
        "release_digest": old_digest,
    }
    assert newer_selection.runtime_root_ref == "trial:candidate-new"


def test_workspace_slot_without_installation_requires_reconciliation(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.services.applications import local_release_transition

    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    slot = WorkspaceSlot(
        slot_id="sample",
        project_id="sample",
        release="sample@0.1.0",
        release_digest="sha256:" + "b" * 64,
    )
    atomic_write_json(
        workspace / ".adaos/workspace.lock.json",
        WorkspaceLock(
            lock_revision=1,
            updated_at="2026-09-19T00:00:00Z",
            components=(),
            slots=(slot,),
        ).to_dict(),
    )
    owner = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: state,
            workspace_dir=lambda: workspace,
        )
    )
    runtime = SimpleNamespace(
        root=tmp_path / "trial",
        candidate_id="candidate-sample",
        release_digest="sha256:" + "a" * 64,
    )
    runtime.root.mkdir()
    release = SimpleNamespace(
        project_id="sample",
        release_digest=runtime.release_digest,
    )

    class Store:
        def get_installation(self, _application_id):
            raise FileNotFoundError

    monkeypatch.setattr(local_release_transition, "ApplicationStore", lambda _state: Store())

    with pytest.raises(ValueError, match="Reconcile the existing Workspace installation"):
        bind_local_data_lifecycle(owner, runtime, release)


def test_removed_installation_tombstone_overrides_historical_workspace_slot(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.services.applications import local_release_transition

    state = tmp_path / "state"
    workspace = tmp_path / "workspace"
    atomic_write_json(
        workspace / ".adaos/workspace.lock.json",
        WorkspaceLock(
            lock_revision=1,
            updated_at="2026-09-19T00:00:00Z",
            components=(),
            slots=(
                WorkspaceSlot(
                    slot_id="sample",
                    project_id="sample",
                    release="sample@0.1.0",
                    release_digest="sha256:" + "b" * 64,
                ),
            ),
        ).to_dict(),
    )
    owner = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: state,
            workspace_dir=lambda: workspace,
        )
    )
    runtime = SimpleNamespace(
        root=tmp_path / "trial",
        candidate_id="candidate-sample",
        release_digest="sha256:" + "a" * 64,
    )
    runtime.root.mkdir()
    release = SimpleNamespace(
        project_id="sample",
        release_digest=runtime.release_digest,
        composition_lock=SimpleNamespace(members=()),
        components=(),
    )

    class Store:
        def get_installation(self, _application_id):
            return SimpleNamespace(status="removed")

        def list_installations(self):
            return []

        def read_application_runtime_channel(self, application_id):
            return RuntimeChannelSnapshot.from_legacy(application_id, ())

    monkeypatch.setattr(local_release_transition, "ApplicationStore", lambda _state: Store())
    monkeypatch.setattr(
        local_release_transition,
        "ApplicationRuntimeChannel",
        lambda *_args: SimpleNamespace(read_snapshot=lambda: RuntimeChannelSnapshot.from_legacy("sample", ())),
    )

    lifecycle = bind_local_data_lifecycle(owner, runtime, release)

    assert lifecycle.stable_digest is None
    binding = json.loads(
        (runtime.root / ".adaos/data-transition.json").read_text(encoding="utf-8")
    )
    assert binding["stable_release_digest"] is None


@pytest.fixture
def setup(tmp_path):
    state, workspace = tmp_path / "state", tmp_path / "workspace"
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state, workspace_dir=lambda: workspace),
                            config=SimpleNamespace(subnet_id="home"), skill_ctx=SimpleNamespace(get=lambda: None))
    service = ApplicationService(ApplicationStore(state))
    service.register(Application(application_id="sample", legacy_project_id="sample", slug="sample",
        publisher_ref="subnet:home", display={"title": "Sample", "summary": None}, visibility="private",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:sample"},),
        publisher={"publisher_ref": "subnet:home", "display_name": "Home", "subnet_short_ref": "home",
                   "release_key_ref": "key:home", "release_key_fingerprint": "sha256:" + "a" * 64,
                   "home_zone": "local", "trust_relation": "local"}))
    packages = ContentAddressedPackageStore(state / "artifact_pipeline/packages")
    source = ArtifactSourceRef(forge="github", repository="test/sample", revision="a" * 40, path_scope=("skills/worker/",))
    releases = []
    for version in ("0.1.0", "0.2.0"):
        root = tmp_path / "sources" / version
        root.mkdir(parents=True)
        manifest = {"name": "worker", "version": version, "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1", "execution": "native_tools", "databases": [{"path": "entries.sqlite",
            "migrations": [{"version": 1, "name": "initial", "statements": ["CREATE TABLE IF NOT EXISTS entries(id INTEGER PRIMARY KEY, label TEXT)"]}]}]}}
        (root / "skill.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
        built = build_artifact_package(root, kind="skill", source_ref=source)
        package = packages.put(built.archive_bytes, expected_digest=built.ref.digest).ref
        composition = ProjectCompositionLock(project_definition_digest="sha256:" + "b" * 64, profiles=(),
            members=(ProjectMemberLock(ref=package.key, package_digest=package.digest, role="primary",
                exposure="application", lifecycle="bound", relations=("realizes",)),),
            project_dependencies=(), entrypoints=(), compatibility={}, lifecycle={})
        release = ProjectRelease(project_id="sample", version=version, source_ref=source, components=(package,), composition_lock=composition).seal()
        if version == "0.1.0":
            service.register_release(ApplicationRelease(application_id="sample", publisher_ref="subnet:home", project_release=release,
                accepted_candidate_id="candidate-sample", acceptance_evidence=({"status": "passed"},), provenance_refs=(release.release_digest,), lifecycle="trial"))
        releases.append(release)
    old, new = releases

    def lock(release):
        return WorkspaceLock(lock_revision=1, updated_at="2026-09-15T00:00:00Z", components=release.components,
            slots=(WorkspaceSlot(slot_id="sample", project_id="sample", release="sample@" + release.version, release_digest=release.release_digest),))

    atomic_write_json(workspace / ".adaos/workspace.lock.json", lock(old).to_dict())
    service.reconcile_workspace_installation("sample", old.release_digest, lock(old))
    service.select_runtime(webspace_id="desktop", application_id="sample", source="stable_installation",
        release_digest=old.release_digest, runtime_root_ref="workspace", expected_revision=0,
        actor_ref="test", subnet_ref="subnet:home", capability="applications.apply")
    data = workspace / "skills/.runtime/worker/v0.1/data/entries.sqlite"
    data.parent.mkdir(parents=True)
    with closing(sqlite3.connect(data)) as connection:
        connection.execute("CREATE TABLE entries(id INTEGER PRIMARY KEY, label TEXT)")
        connection.execute("INSERT INTO entries VALUES(1, 'private stable')")
        connection.commit()
    trial = trial_workspace_root(workspace, "candidate-sample").resolve()
    atomic_write_json(trial / ".adaos/workspace.lock.json", lock(new).to_dict())
    atomic_write_json(trial / ".adaos/releases" / (new.release_digest.split(":")[1] + ".json"), new.to_dict())
    packages.materialize(new.components[0].digest, trial / "skills/worker")
    activations = TrialActivationStore(state / "artifact_pipeline/trial-activations")
    activations.save({"schema": "adaos.trial.activation.v1", "status": "active", "data_mode": "empty",
        "candidate_ref": {"candidate_id": "candidate-sample", "release_digest": new.release_digest,
                          "package_digest": new.components[0].digest},
        "release_ref": {"project_id": "sample", "digest": new.release_digest},
        "target": {"webspace_id": "desktop", "space_kind": "workspace"},
        "runtime_binding": {"authority": "immutable_candidate", "kind": "isolated_trial_workspace",
            "path": str(trial), "workspace_lock_digest": lock(new).to_dict()["lock_digest"]},
        "package_refs": [item.to_dict() for item in new.components]})
    from adaos.services.artifact_pipeline.candidates import CandidateRecord, CandidateStore
    CandidateStore(state / "artifact_pipeline/candidates").save(CandidateRecord(
        candidate_id="candidate-sample", project_id="sample", version=new.version,
        source_ref=source, base_release=f"sample@{old.version}", base_release_digest=old.release_digest,
        base_source_ref=source, package_digest=new.components[0].digest, release_digest=new.release_digest,
        change_ids=("synthetic-runtime-transition",), created_at="2026-09-19T00:00:00+00:00",
        updated_at="2026-09-19T00:00:00+00:00", status="trial", validation_evidence=({"status": "passed"},)))
    return owner, service, old, new, activations, lock


@pytest.mark.parametrize("expired_source", [False, True])
def test_upgrade_binding_pins_current_beta_without_reinterpreting_stable(setup, expired_source):
    owner, service, old, new, _activations, _lock = setup
    first_runtime = NativeTrialRuntime._resolve_immutable(owner, "candidate-sample", new.release_digest)
    first = bind_local_data_lifecycle(owner, first_runtime, new)
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    source = first.components[0].beta_root
    with closing(sqlite3.connect(source / "entries.sqlite")) as db:
        db.execute("INSERT INTO entries VALUES(2,'new uploaded photo and held run')")
        db.commit()
    if expired_source:
        _activations.update("candidate-sample", expires_at="2000-01-01T00:00:00+00:00")
    second_runtime = SimpleNamespace(root=first_runtime.root.parent / "candidate-upgrade",
        candidate_id="candidate-upgrade", release_digest=new.release_digest)
    second = bind_local_data_lifecycle(owner, second_runtime, new, preserve_selected_beta=True)
    assert second.stable_digest == old.release_digest
    assert second.beta_source_ref == ("trial:candidate-sample", new.release_digest)
    assert second.components[0].beta_source_root == source
    assert second.beta_source_runtime_root == first_runtime.root
    rebound = bind_local_data_lifecycle(owner, second_runtime, new)
    assert rebound.beta_source_ref == second.beta_source_ref
    rebound.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    assert rows(rebound.components[0].beta_root / "entries.sqlite") == [
        (1, "private stable"), (2, "new uploaded photo and held run")]
    assert rows(first.components[0].stable_root / "entries.sqlite") == [(1, "private stable")]


def test_explicit_stable_snapshot_reseeds_beta_only_after_loss_acknowledgement(setup):
    owner, _service, _old, new, _activations, _lock = setup
    first_runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )
    first = bind_local_data_lifecycle(owner, first_runtime, new)
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    with closing(sqlite3.connect(first.components[0].beta_root / "entries.sqlite")) as db:
        db.execute("INSERT INTO entries VALUES(2,'beta-only')")
        db.commit()

    second_runtime = SimpleNamespace(
        root=first_runtime.root.parent / "candidate-reseed",
        candidate_id="candidate-reseed",
        release_digest=new.release_digest,
    )
    second = bind_local_data_lifecycle(
        owner,
        second_runtime,
        new,
        beta_data_source="stable_snapshot",
    )
    assert second.beta_source_ref is None
    assert second.beta_data_transition == {
        "schema": "adaos.application.beta_data_source.v1",
        "requested_source": "stable_snapshot",
        "resolved_source": "stable_snapshot_forward",
        "copy_mode": "isolated_snapshot",
    }
    with pytest.raises(RuntimeChannelConflict, match="data-loss acknowledgement"):
        second.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    second.prepare_beta(
        webspace_id="desktop",
        activate=lambda _: {"ok": True},
        allow_beta_data_reset=True,
    )
    assert rows(second.components[0].beta_root / "entries.sqlite") == [
        (1, "private stable")
    ]
    assert rows(first.components[0].beta_root / "entries.sqlite") == [
        (1, "private stable"),
        (2, "beta-only"),
    ]


def test_beta_data_source_decision_is_immutable_for_candidate(setup):
    owner, _service, _old, new, _activations, _lock = setup
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )
    selected = bind_local_data_lifecycle(
        owner,
        runtime,
        new,
        beta_data_source="continue_beta",
    )
    assert selected.beta_data_transition["requested_source"] == "continue_beta"
    with pytest.raises(ValueError, match="decision changed"):
        bind_local_data_lifecycle(
            owner,
            runtime,
            new,
            beta_data_source="stable_snapshot",
        )


def test_empty_beta_source_is_rejected_when_stable_exists(setup):
    owner, _service, _old, new, _activations, _lock = setup
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )
    with pytest.raises(ValueError, match="only before the first Stable"):
        bind_local_data_lifecycle(
            owner,
            runtime,
            new,
            beta_data_source="empty",
        )


@pytest.fixture
def completed_beta_upgrade(setup):
    owner, service, old, new, activations, lock = setup
    first_runtime = NativeTrialRuntime.resolve(owner, "candidate-sample", new.release_digest)
    first = bind_local_data_lifecycle(owner, first_runtime, new)
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    service.register_release(ApplicationRelease(application_id="sample", publisher_ref="subnet:home",
        project_release=new, accepted_candidate_id="candidate-sample",
        acceptance_evidence=({"status": "passed"},), provenance_refs=(new.release_digest,), lifecycle="trial"))
    with closing(sqlite3.connect(first.components[0].beta_root / "entries.sqlite")) as db:
        db.execute("INSERT INTO entries VALUES(2, 'previous beta')")
        db.commit()
    root = trial_workspace_root(owner.paths.workspace_dir(), "candidate-upgrade").resolve()
    atomic_write_json(root / ".adaos/workspace.lock.json", lock(new).to_dict())
    atomic_write_json(root / ".adaos/releases" / (new.release_digest.split(":")[1] + ".json"), new.to_dict())
    source_activation = activations.load("candidate-sample")
    activations.save({**source_activation, "status": "completed",
        "candidate_ref": {**source_activation["candidate_ref"], "candidate_id": "candidate-upgrade"},
        "runtime_binding": {**source_activation["runtime_binding"], "path": str(root)}})
    runtime = NativeTrialRuntime.resolve(owner, "candidate-upgrade", new.release_digest)
    lifecycle = bind_local_data_lifecycle(owner, runtime, new, preserve_selected_beta=True)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    # Retire the superseded workspace while preserving its files for inspection.
    first_runtime.root.rename(first_runtime.root.with_name("retired-source"))
    return owner, service, new, lock, runtime, lifecycle


def test_stable_adoption_uses_completed_beta_snapshot_after_source_trial_retirement(completed_beta_upgrade):
    owner, service, new, lock, runtime, original = completed_beta_upgrade
    with closing(sqlite3.connect(original.components[0].beta_root / "entries.sqlite")) as db:
        db.execute("INSERT INTO entries VALUES(3, 'current beta work')")
        db.commit()
    rebound = bind_local_data_lifecycle(owner, runtime, new)
    assert rebound._contract() == original._contract()
    calls = []

    def publish():
        calls.append(True)
        atomic_write_json(owner.paths.workspace_dir() / ".adaos/workspace.lock.json", lock(new).to_dict())
        return {"ok": True, "release_digest": new.release_digest}

    result = promote_with_local_data(owner, "candidate-upgrade", publish)
    assert result["data_transition"]["completed"]
    assert calls == [True]
    assert rows(rebound.components[0].target_root / "entries.sqlite") == [
        (1, "private stable"), (2, "previous beta"), (3, "current beta work")]
    assert service.store.get_runtime_selection("desktop", "sample").runtime_root_ref == "workspace"


@pytest.mark.parametrize("changed", ["completed", "contract_digest", "release_digest", "snapshot_receipt"])
def test_retired_beta_source_requires_exact_completed_migration(completed_beta_upgrade, monkeypatch, changed):
    owner, _, new, _, runtime, _ = completed_beta_upgrade
    get = ApplicationRuntimeTransition.get

    def changed_transition(self, operation_id):
        record = get(self, operation_id)
        if record and operation_id == "application-beta:sample:candidate-upgrade":
            if changed == "completed":
                record["completed"] = False
            elif changed == "snapshot_receipt":
                record["receipts"].pop("snapshot_migrate_data")
            elif changed == "contract_digest":
                record["intent"]["contract_digest"] = "sha256:" + "f" * 64
            else:
                record["intent"]["target"]["release_digest"] = "sha256:" + "f" * 64
        return record

    monkeypatch.setattr(ApplicationRuntimeTransition, "get", changed_transition)
    with pytest.raises(ValueError, match="WorkspaceLock|Completed Beta migration"):
        bind_local_data_lifecycle(owner, runtime, new)


def _register_component_consumer(
    service: ApplicationService,
    *,
    package_digest: str,
    lifecycle: str,
) -> None:
    service.register(
        Application(
            application_id="consumer",
            legacy_project_id="consumer",
            slug="consumer",
            publisher_ref="subnet:home",
            display={"title": "Consumer", "summary": None},
            visibility="private",
            entrypoints=(
                {"entrypoint_id": "main", "presentation_ref": "scenario:consumer"},
            ),
            publisher={
                "publisher_ref": "subnet:home",
                "display_name": "Home",
                "subnet_short_ref": "home",
                "release_key_ref": "key:home",
                "release_key_fingerprint": "sha256:" + "c" * 64,
                "home_zone": "local",
                "trust_relation": "local",
            },
        )
    )
    service.store.save_installation(
        ApplicationInstallation(
            installation_id="installation:consumer",
            application_id="consumer",
            installed_release_digest="sha256:" + "d" * 64,
            component_refs=(
                {
                    "component_ref": "skill:worker",
                    "package_digest": package_digest,
                    "lifecycle": lifecycle,
                },
            ),
            data_policy="retain",
            status="active",
            revision=1,
        ),
        expected_revision=0,
    )


@pytest.mark.parametrize("preserve_selected_beta", [False, True])
def test_bound_owner_rejects_a_second_application_owner(setup, preserve_selected_beta) -> None:
    owner, service, _old, new, _activations, _lock = setup
    _register_component_consumer(
        service,
        package_digest=new.components[0].digest,
        lifecycle="bound",
    )
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )

    with pytest.raises(ValueError, match="referenced by another installation"):
        bind_local_data_lifecycle(owner, runtime, new, preserve_selected_beta=preserve_selected_beta)


@pytest.mark.parametrize('preserve_selected_beta', [False, True])
def test_existing_owner_does_not_adopt_historical_consumer_data(setup, preserve_selected_beta) -> None:
    owner, service, old, new, _activations, _lock = setup
    # The other installation retains a historical shared pin absent from the
    # current Workspace lock. It is not an owner and must not redirect data.
    _register_component_consumer(service, package_digest="sha256:" + "e" * 64, lifecycle="shared")
    runtime = NativeTrialRuntime._resolve_immutable(owner, "candidate-sample", new.release_digest)
    lifecycle = bind_local_data_lifecycle(owner, runtime, new, preserve_selected_beta=preserve_selected_beta)
    assert lifecycle.stable_digest == old.release_digest
    assert lifecycle.components[0].stable_root == (
        owner.paths.workspace_dir() / "skills/.runtime/worker/v0.1/data")
    assert rows(lifecycle.components[0].stable_root / "entries.sqlite") == [(1, "private stable")]


def test_new_owner_cannot_adopt_a_historical_consumer_pin(setup):
    owner, service, _old, new, _activations, _lock = setup
    current = service.store.get_installation('sample')
    service.store.save_installation(replace(current, status='removed', revision=current.revision + 1),
                                    expected_revision=current.revision)
    _register_component_consumer(service, package_digest='sha256:' + 'e' * 64, lifecycle='shared')
    runtime = NativeTrialRuntime._resolve_immutable(owner, 'candidate-sample', new.release_digest)
    with pytest.raises(ValueError, match='absent from the active Workspace lock'):
        bind_local_data_lifecycle(owner, runtime, new)


def test_exact_shared_consumer_allows_owner_adoption_with_state_continuity(setup) -> None:
    owner, service, _old, new, _activations, lock = setup
    current = service.store.get_installation("sample")
    service.store.save_installation(
        replace(
            current,
            status="removed",
            revision=current.revision + 1,
        ),
        expected_revision=current.revision,
    )
    _register_component_consumer(
        service,
        package_digest=new.components[0].digest,
        lifecycle="shared",
    )
    atomic_write_json(
        owner.paths.workspace_dir() / ".adaos/workspace.lock.json",
        lock(new).to_dict(),
    )
    adopted = (
        owner.paths.workspace_dir()
        / "skills/.runtime/worker/v0.2/data/entries.sqlite"
    )
    adopted.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(adopted)) as connection:
        connection.execute("CREATE TABLE entries(id INTEGER PRIMARY KEY, label TEXT)")
        connection.execute("INSERT INTO entries VALUES(7, 'shared state')")
        connection.commit()
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )

    lifecycle = bind_local_data_lifecycle(owner, runtime, new)

    assert lifecycle.stable_digest is None
    assert lifecycle.components[0].stable_root == adopted.parent
    assert rows(lifecycle.components[0].stable_root / "entries.sqlite") == [
        (7, "shared state")
    ]


def test_explicit_legacy_cbs_bridge_allows_shared_owner_adoption(
    setup, monkeypatch
) -> None:
    from adaos.services.applications import local_release_transition

    owner, service, old, new, _activations, lock = setup
    current = service.store.get_installation("sample")
    service.store.save_installation(
        replace(current, status="removed", revision=current.revision + 1),
        expected_revision=current.revision,
    )
    _register_component_consumer(
        service,
        package_digest=old.components[0].digest,
        lifecycle="shared",
    )
    atomic_write_json(
        owner.paths.workspace_dir() / ".adaos/workspace.lock.json",
        lock(old).to_dict(),
    )
    monkeypatch.setattr(
        local_release_transition,
        "legacy_cbs_shared_skill_rebindings",
        lambda *_args: [
            {
                "skill_ref": "skill:worker",
                "active_package_digest": old.components[0].digest,
                "candidate_package_digest": new.components[0].digest,
            }
        ],
    )
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )

    lifecycle = bind_local_data_lifecycle(owner, runtime, new)

    assert lifecycle.components[0].stable_root == (
        owner.paths.workspace_dir() / "skills/.runtime/worker/v0.1/data"
    )
    assert rows(lifecycle.components[0].stable_root / "entries.sqlite") == [
        (1, "private stable")
    ]


def test_installed_builder_beta_switches_and_root_publication_adopts_data(setup, monkeypatch):
    from adaos.sdk.builder import applications, workflow
    from adaos.sdk.developer import projects
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

    owner, service, old, new, activations, lock = setup
    monkeypatch.setattr(applications, "_ctx", lambda: owner)
    monkeypatch.setattr(applications, "publisher_context", lambda: {"publisher_ref": "subnet:home"})
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(workflow, "get_state", lambda *_: {"delivery": {
        "candidate_id": "candidate-sample", "package_digest": new.components[0].digest,
        "release_digest": new.release_digest, "status": "trial"}})
    monkeypatch.setattr(projects, "get_candidate", lambda _: {"candidate": {"release_digest": new.release_digest, "validation_evidence": [{"status": "passed"}]}})
    monkeypatch.setattr(WebspaceRelationshipRegistry, "from_context", lambda: SimpleNamespace(resolve_production_host=lambda value: value))
    monkeypatch.setattr(NativeTrialRuntime, "ready_manager", lambda *_: object())
    home_projections = []
    monkeypatch.setattr(
        applications,
        "_sync_local_trial_home",
        lambda application_id, **kwargs: home_projections.append(
            (application_id, kwargs)
        )
        or {
            "application_id": application_id,
            "webspace_id": kwargs["webspace_id"],
            "installed": True,
            "pinned": True,
        },
    )
    updates = ComponentUpdateService(owner.paths.state_dir())
    updates.record_aprobation(component_type="scenario", component_id="sample", aprobation={
        "source_kind": "builder_local_trial", "trial": {"candidate_id": "previous-candidate",
        "candidate_digest": old.components[0].digest, "release_digest": old.release_digest,
        "version": old.version, "status": "published"}})
    refreshes = []
    def refresh(value):
        notices = ComponentUpdateService(owner.paths.state_dir()).list_notices(
            component_type="scenario", component_id="sample", status="active"
        )
        notice = next(
            item
            for item in notices
            if item.get("candidate", {}).get("id") == "candidate-sample"
        )
        assert notice["stage"] == "beta"
        assert notice["candidate"]["id"] == "candidate-sample"
        assert notice["candidate"]["release_digest"] == new.release_digest
        refreshes.append(value)
        raise AssertionError('Committed placement must enqueue Core materialization, not call nested HTTP')
    monkeypatch.setattr(applications, "refresh_placement", refresh)
    result = applications.place_local_trial("candidate-sample", webspace_id="desktop", actor_ref="user:owner")
    assert result["ok"] and result["data_transition"]["completed"]
    assert result["runtime_refresh"]["pending"] is True
    assert result["runtime_refresh"]["ok"] is False
    assert "private transport details" not in str(result["runtime_refresh"])
    assert result["home"]["pinned"] is True
    assert service.store.get_installation("sample").installed_release_digest == old.release_digest
    assert service.list_models()[0]["use_prerelease"]
    assert not service.list_models()[0]["prerelease_following"]
    notices = updates._read()
    applications.place_local_trial("candidate-sample", webspace_id="desktop", actor_ref="user:owner")
    assert updates._read() == notices
    runtime = NativeTrialRuntime.resolve(owner, "candidate-sample", new.release_digest)
    binding = bind_local_data_lifecycle(owner, runtime, new)
    assert rows(binding.components[0].beta_root / "entries.sqlite") == [(1, "private stable")]
    with closing(sqlite3.connect(binding.components[0].beta_root / "entries.sqlite")) as connection:
        connection.execute("INSERT INTO entries VALUES(2, 'private beta')")
        connection.commit()
    activations.update("candidate-sample", status="completed")
    calls = []

    def prepare():
        assert not binding.channel.pending_transitions()
        with binding.channel.execution("trial:candidate-sample", new.release_digest):
            with closing(sqlite3.connect(binding.components[0].beta_root / "entries.sqlite")) as connection:
                connection.execute("INSERT INTO entries VALUES(3, 'written during preparation')")
                connection.commit()
        calls.append("prepare")

    def publish():
        assert binding.channel.pending_transitions()
        calls.append("publish")
        atomic_write_json(owner.paths.workspace_dir() / ".adaos/workspace.lock.json", lock(new).to_dict())
        return {"ok": True, "status": "published", "release_digest": new.release_digest}

    assert promote_with_local_data(owner, "candidate-sample", publish, prepare=prepare)["data_transition"]["completed"]
    assert rows(binding.components[0].target_root / "entries.sqlite") == [
        (1, "private stable"), (2, "private beta"), (3, "written during preparation")]
    assert service.store.get_runtime_selection("desktop", "sample").runtime_root_ref == "workspace"
    assert not service.list_models()[0]["use_prerelease"]
    assert bind_local_data_lifecycle(owner, runtime, new).stable_digest == old.release_digest
    assert promote_with_local_data(owner, "candidate-sample", publish, prepare=prepare)["ok"]
    assert calls == ["prepare", "publish"] and refreshes == []
    assert home_projections == [
        ("sample", {"webspace_id": "desktop"}),
        ("sample", {"webspace_id": "desktop"}),
    ]
    private_metadata = (runtime.root / ".adaos/data-transition.json").read_text(encoding="utf-8")
    assert "private stable" not in private_metadata and "private beta" not in private_metadata


def test_stable_cutover_rejects_unselected_candidate_before_runtime_effects(
    setup, monkeypatch
) -> None:
    owner, _service, _old, new, activations, _lock = setup
    runtime = NativeTrialRuntime.resolve(
        owner, "candidate-sample", new.release_digest
    )
    bind_local_data_lifecycle(owner, runtime, new)
    activations.update("candidate-sample", status="completed")
    effects = []

    def unexpected_ready_manager(*_args, **_kwargs):
        effects.append("runtime")
        raise AssertionError("unselected Candidate must not prepare its runtime")

    monkeypatch.setattr(
        NativeTrialRuntime, "ready_manager", unexpected_ready_manager
    )

    with pytest.raises(RuntimeChannelConflict, match="exact selected Beta"):
        promote_with_local_data(
            owner,
            "candidate-sample",
            lambda: effects.append("publication"),
        )

    assert effects == []


def test_stable_cutover_uses_current_placement_when_the_trial_origin_was_removed(setup):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel

    owner, service, _old, new, activations, lock = setup
    service.register_release(ApplicationRelease(application_id='sample', publisher_ref='subnet:home',
        project_release=new, accepted_candidate_id='candidate-sample', lifecycle='trial',
        acceptance_evidence=({'status': 'passed'},), provenance_refs=(new.release_digest,)))
    runtime = NativeTrialRuntime.resolve(owner, 'candidate-sample', new.release_digest)
    lifecycle = bind_local_data_lifecycle(owner, runtime, new)
    lifecycle.prepare_beta(webspace_id='desktop', activate=lambda _: {'ok': True})
    activations.update('candidate-sample', status='completed', target={'webspace_id': 'desktop'})
    channel = ApplicationRuntimeChannel(owner.paths.state_dir(), 'sample')
    selection = channel.read()[0]
    channel.retire()
    service.store.save_runtime_selection(replace(selection, webspace_id='dev1', revision=1), expected_revision=0)

    def publish():
        atomic_write_json(owner.paths.workspace_dir() / '.adaos/workspace.lock.json', lock(new).to_dict())
        return {'ok': True, 'status': 'published', 'release_digest': new.release_digest}

    assert promote_with_local_data(owner, 'candidate-sample', publish)['data_transition']['completed']
    assert service.store.get_runtime_selection('dev1', 'sample').source == 'stable_installation'
    with pytest.raises(FileNotFoundError):
        service.store.get_runtime_selection('desktop', 'sample')
    assert promote_with_local_data(owner, 'candidate-sample', lambda: pytest.fail('Already published'))['ok']


def test_snapshot_label_without_completed_journal_does_not_admit_runtime(setup):
    owner, _, _, new, activations, _ = setup
    activations.update("candidate-sample", data_mode="snapshot")
    with pytest.raises(TrialRuntimeUnavailable, match="not committed"):
        NativeTrialRuntime.resolve(owner, "candidate-sample", new.release_digest)


def test_binding_uses_package_manifest_not_mutable_source(setup):
    owner, _, _, new, _, _ = setup
    runtime = NativeTrialRuntime.resolve(owner, "candidate-sample", new.release_digest)
    (runtime.root / "skills/worker/skill.yaml").write_text("name: impostor", encoding="utf-8")
    lifecycle = bind_local_data_lifecycle(owner, runtime, new)
    assert set(declared_databases(lifecycle.components[0].target_manifest)) == {"entries.sqlite"}
    with pytest.raises(TrialRuntimeUnavailable, match="differs from its package"):
        runtime.verified_source(new.components[0])


@pytest.mark.parametrize('predecessor', [True, False])
def test_data_binding_requalifies_exact_quarantined_transition_inputs(setup, predecessor):
    owner, _, old, new, _, _ = setup
    packages = ContentAddressedPackageStore(owner.paths.state_dir() / 'artifact_pipeline/packages')
    package = (old if predecessor else new).components[0]
    path = packages.package_path(package.digest)
    quarantine = packages.root / 'quarantine' / (path.stem + '.verification-failed.retained.zip')
    quarantine.parent.mkdir(exist_ok=True)
    path.replace(quarantine)
    runtime = NativeTrialRuntime._resolve_immutable(owner, 'candidate-sample', new.release_digest)
    lifecycle = bind_local_data_lifecycle(owner, runtime, new)
    assert packages.verify(package.digest).ref == package
    assert quarantine.is_file()
    assert lifecycle.stable_digest == old.release_digest
    assert rows(lifecycle.components[0].stable_root / 'entries.sqlite') == [(1, 'private stable')]


def test_foreign_publisher_cannot_place_local_beta(setup, monkeypatch):
    from adaos.sdk.builder import applications
    owner, _, _, _, _, _ = setup
    owner.config.subnet_id = "guest"
    monkeypatch.setattr(applications, "_ctx", lambda: owner)
    with pytest.raises(ValueError, match="local Application publisher"):
        applications._admit_builder_mutation("create_trial", "sample", subnet_ref="subnet:guest", capability="applications.develop")


def test_sdk_recovery_verifies_stable_identity_before_unfencing(setup, monkeypatch):
    from adaos.sdk.builder import applications
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict

    owner, service, old, new, _activations, lock = setup
    runtime = NativeTrialRuntime._resolve_immutable(owner, "candidate-sample", new.release_digest)
    lifecycle = bind_local_data_lifecycle(owner, runtime, new)
    with pytest.raises(RuntimeChannelConflict):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": False})
    monkeypatch.setattr(applications, "_ctx", lambda: owner)
    monkeypatch.setattr(applications, "refresh_placement", lambda _: {"ok": True})
    monkeypatch.setattr(ComponentUpdateService, "reconcile_local_trials", lambda *_, **__: 0)
    atomic_write_json(owner.paths.workspace_dir() / ".adaos/workspace.lock.json", lock(new).to_dict())
    with pytest.raises(ValueError, match="Stable code/installation changed"):
        applications.abort_local_trial_preparation("candidate-sample", release_digest=new.release_digest, actor_ref="user:owner")
    with pytest.raises(RuntimeChannelConflict, match="fenced"):
        with lifecycle.channel.execution("workspace", old.release_digest):
            pass
    atomic_write_json(owner.paths.workspace_dir() / ".adaos/workspace.lock.json", lock(old).to_dict())
    result = applications.abort_local_trial_preparation("candidate-sample", release_digest=new.release_digest, actor_ref="user:owner")
    assert result["status"] == "aborted"
    assert service.store.get_runtime_selection("desktop", "sample").release_digest == old.release_digest
    with lifecycle.channel.execution("workspace", old.release_digest):
        pass
    with pytest.raises(TrialRuntimeUnavailable, match="pending or aborted"):
        NativeTrialRuntime.resolve(owner, "candidate-sample", new.release_digest)


def test_rejected_archived_failed_prepare_aborts_retained_journal(setup):
    owner, service, old, new, activations, _lock = setup
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )
    lifecycle = bind_local_data_lifecycle(owner, runtime, new)
    with pytest.raises(Exception, match="Undeclared runtime data"):
        undeclared = lifecycle.components[0].stable_root / "derived/output.json"
        undeclared.parent.mkdir(parents=True)
        undeclared.write_text("{}", encoding="utf-8")
        lifecycle.prepare_beta(
            webspace_id="desktop", activate=lambda _: {"ok": True}
        )

    archive = (
        owner.paths.state_dir()
        / "artifact_pipeline/trial-rollbacks/candidate-sample/trial-sample/workspace"
    )
    archive.parent.mkdir(parents=True)
    shutil.move(str(runtime.root), str(archive))
    activation = activations.load("candidate-sample")
    activations.update(
        "candidate-sample",
        status="detached",
        rollback={"archive": str(archive)},
    )

    result = reconcile_rejected_local_trial(
        owner, "candidate-sample", new.release_digest
    )

    assert result["status"] == "aborted_failed_preparation"
    assert service.store.get_runtime_selection(
        "desktop", "sample"
    ).release_digest == old.release_digest
    record = ApplicationRuntimeTransition(lifecycle.channel).get(
        "application-beta:sample:candidate-sample"
    )
    assert record is not None and record["aborted"] is True
    with lifecycle.channel.execution("workspace", old.release_digest):
        pass


def test_rejected_archived_completed_beta_restores_predecessor_selection(setup):
    owner, service, old, new, activations, _lock = setup
    runtime = NativeTrialRuntime._resolve_immutable(
        owner, "candidate-sample", new.release_digest
    )
    lifecycle = bind_local_data_lifecycle(owner, runtime, new)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})

    archive = (
        owner.paths.state_dir()
        / "artifact_pipeline/trial-rollbacks/candidate-sample/trial-sample/workspace"
    )
    archive.parent.mkdir(parents=True)
    shutil.move(str(runtime.root), str(archive))
    activations.update(
        "candidate-sample",
        status="detached",
        rollback={"archive": str(archive)},
    )

    result = reconcile_rejected_local_trial(
        owner, "candidate-sample", new.release_digest
    )

    assert result["status"] == "rejected"
    selection = service.store.get_runtime_selection("desktop", "sample")
    assert selection.release_digest == old.release_digest
    assert selection.runtime_root_ref == "workspace"
    with lifecycle.channel.execution("workspace", old.release_digest):
        pass


def test_sdk_aborts_exact_trial_rejected_before_data_transition(setup, monkeypatch):
    from adaos.sdk.builder import applications
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    owner, service, old, new, activations, _lock = setup
    store = service.store
    application = store.get_application("sample")
    other = store.save_application(
        replace(application, application_id="another", legacy_project_id="another", slug="another"),
        expected_revision=0,
    )
    navigation = store._navigation_projection()
    navigation.rebuild(store)
    monkeypatch.setattr(owner, "application_registry_profile_required", True, raising=False)
    monkeypatch.setattr(ApplicationStore, "list_applications",
                        lambda self: pytest.fail("exact recovery scanned all Application definitions"))
    monkeypatch.setattr(ApplicationStore, "list_selected_runtime_editions",
                        lambda self: pytest.fail("exact recovery scanned all runtime channels"))
    monkeypatch.setattr(applications, "_ctx", lambda: owner)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(
        applications,
        "_refresh_application_placements",
        lambda _application_id: {"ok": True, "webspaces": {}},
    )

    def abort():
        return applications.abort_local_trial_preparation(
            "candidate-sample", release_digest=new.release_digest, actor_ref="user:owner",
        )

    pending = navigation.begin_definition(application.application_id, application)
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        abort()
    assert activations.load("candidate-sample")["status"] == "active"
    navigation.finish_definition(pending, application)

    other_pending = navigation.begin_definition(other.application_id, other)
    try:
        result = abort()
    finally:
        navigation.finish_definition(other_pending, other)

    assert result["status"] == "aborted_before_data_transition"
    assert activations.load("candidate-sample")["status"] == "failed"
    assert not (
        trial_workspace_root(owner.paths.workspace_dir(), "candidate-sample")
        / ".adaos/data-transition.json"
    ).exists()
    selection = service.store.get_runtime_selection("desktop", "sample")
    assert selection.release_digest == old.release_digest
    assert selection.runtime_root_ref == "workspace"
