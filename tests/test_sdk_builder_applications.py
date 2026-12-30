from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.sdk.builder import applications
from adaos.sdk.builder import automation
from adaos.sdk.core.exporter import export
from adaos.sdk.developer import compositions, projects
from adaos.domain.application import Application, SelectedRuntimeEdition
from adaos.domain.application_access import ApplicationPermissionProfile, PermissionDeclaration
from adaos.domain.artifact_release import WorkspaceLock, WorkspaceSlot
from adaos.services.applications import (
    ApplicationDevelopmentCoordinator,
    ApplicationService,
    ApplicationServiceError,
    ApplicationStore,
)
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelSnapshot


def _edition_cut(application_id, digest, *, revision=1, rooms=("desktop",),
                 source="stable_installation", root="workspace"):
    edition = SelectedRuntimeEdition(application_id, source, digest, root, revision)
    return RuntimeChannelSnapshot(application_id, revision, edition,
        tuple(edition.place(room, revision=revision) for room in rooms), max(1, revision))


def test_desktop_refresh_keeps_the_owner_retry_receipt(monkeypatch):
    from requests import Session, Response
    from adaos.apps.cli import active_control

    receipt = {"ok": False, "error": "stale_rebuild_superseded", "request_id": "room-2",
               "materialization": {"ready": False}}
    response = Response()
    response.status_code = 200
    response._content = json.dumps(receipt).encode()
    monkeypatch.setattr(active_control, "resolve_control_base_url", lambda **_: "http://localhost")
    monkeypatch.setattr(active_control, "resolve_control_token", lambda **_: "test")
    monkeypatch.setattr(Session, "post", lambda *_a, **_kw: response)
    assert applications.refresh_placement("desktop") == receipt


def test_desktop_refresh_timeout_reports_only_the_unobserved_projection(monkeypatch):
    from requests import Session, ReadTimeout
    from adaos.apps.cli import active_control

    def timeout(*args, **kwargs):
        raise ReadTimeout("no owner receipt")

    monkeypatch.setattr(active_control, "resolve_control_base_url", lambda **_: "http://localhost")
    monkeypatch.setattr(active_control, "resolve_control_token", lambda **_: "test")
    monkeypatch.setattr(Session, "post", timeout)
    assert applications.refresh_placement("desktop") == {
        "ok": False, "error": "webspace_rebuild_timeout", "materialization": {"ready": False},
    }


def test_development_request_observation_recovers_lost_response_by_exact_key(tmp_path, monkeypatch):
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    operation = coordinator.execute("create_trial", "app_test", actor_ref="user:owner", subnet_ref="subnet:home",
        capability="applications.develop", expected_revision=1, idempotency_key="request-1",
        intent={}, callback=lambda: {"ok": True})
    assert applications.get_development_operation(application_id="app_test", idempotency_key="request-1") == operation
    assert applications.get_development_operation(application_id="app_test", idempotency_key="not-dispatched") is None
    with pytest.raises(ValueError, match="another Application"):
        applications.get_development_operation(application_id="foreign", idempotency_key="request-1")
    with pytest.raises(ValueError, match="application_id"):
        applications.get_development_operation(idempotency_key="request-1")
    with pytest.raises(ValueError, match="operation id or"):
        applications.get_development_operation(operation["operation_id"], idempotency_key="request-1")


@pytest.mark.parametrize("stage", ["stable", "trial"])
def test_old_beta_publication_recovery_does_not_republish_a_later_accepted_stable(tmp_path, monkeypatch, stage):
    from adaos.services.artifact_pipeline.candidates import CandidateStore
    candidate = SimpleNamespace(candidate_id="reviewed-beta", project_id="project", release_digest="same-release")
    store = SimpleNamespace(
        get_application=lambda _: SimpleNamespace(publisher_ref="subnet:home", legacy_project_id="project"),
        get_installation=lambda _: SimpleNamespace(status="active", installed_release_digest="same-release"),
        get_release=lambda *args: SimpleNamespace(lifecycle="trial", accepted_candidate_id="reviewed-beta"),
        get_channels=lambda _: {"channels": {"stable": "same-release" if stage == "stable" else "previous-release"}})
    monkeypatch.setattr(applications, "_application_service", lambda: SimpleNamespace(store=store))
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(CandidateStore, "load", lambda *args: candidate)
    def normal_path(*args):
        raise AssertionError("normal publication path")
    monkeypatch.setattr(applications, "_application", normal_path)
    operation = {"action": "publish_prerelease", "application_id": "app", "subnet_ref": "subnet:home",
                 "intent": {"candidate_id": "reviewed-beta"}}
    if stage == "stable":
        assert applications._replay_development_operation(operation)["status"] == "superseded"
    else:
        with pytest.raises(AssertionError, match="normal publication path"):
            applications._replay_development_operation(operation)


def test_legacy_workspace_adoption_honors_removed_installation_tombstone(
    monkeypatch,
) -> None:
    application = SimpleNamespace(
        application_id="cv_descriptor_lab",
        legacy_project_id="cv_descriptor_lab",
    )
    service = SimpleNamespace(
        store=SimpleNamespace(
            get_installation=lambda _application_id: SimpleNamespace(
                status="removed"
            )
        )
    )
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: (_ for _ in ()).throw(
            AssertionError("removed installation must not inspect WorkspaceLock")
        ),
    )
    assert applications._adopt_legacy_workspace_installation(application) is application


def test_legacy_workspace_adoption_skips_stale_preaggregate_closure(
    monkeypatch, tmp_path: Path
) -> None:
    digest = "sha256:" + "a" * 64
    application = SimpleNamespace(
        application_id="web_desktop",
        legacy_project_id="web_desktop",
        publisher_ref="subnet:home",
    )
    lock = WorkspaceLock(
        lock_revision=7,
        updated_at="2026-09-26T00:00:00Z",
        slots=(
            WorkspaceSlot(
                slot_id="desktop",
                project_id="web_desktop",
                release="web_desktop@0.3.52",
                release_digest=digest,
            ),
        ),
    )
    metadata = tmp_path / ".adaos"
    metadata.mkdir()
    (metadata / "workspace.lock.json").write_text(
        __import__("json").dumps(lock.to_dict()), encoding="utf-8"
    )

    def missing_installation(_application_id):
        raise FileNotFoundError

    def stale_closure(*_args):
        raise ApplicationServiceError(
            "Workspace Application dependency closure differs from the release"
        )

    store = SimpleNamespace(
        get_installation=missing_installation,
        get_release=lambda *_args: SimpleNamespace(
            project_release=SimpleNamespace(project_id="web_desktop")
        ),
        get_channels=lambda *_args: (_ for _ in ()).throw(
            AssertionError("stale adoption must not inspect or move channels")
        ),
    )
    service = SimpleNamespace(
        store=store,
        reconcile_workspace_installation=stale_closure,
        move_channel=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("stale adoption must not move channels")
        ),
        select_runtime=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("stale adoption must not select a runtime")
        ),
    )
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(
            paths=SimpleNamespace(workspace_dir=lambda: str(tmp_path))
        ),
    )

    assert applications._adopt_legacy_workspace_installation(application) is application


@pytest.mark.parametrize("unplaced", [False, True])
def test_legacy_workspace_adoption_reuses_matching_active_installation(
    monkeypatch, tmp_path: Path, unplaced: bool,
) -> None:
    digest = "sha256:" + "b" * 64
    application = SimpleNamespace(
        application_id="web_desktop",
        legacy_project_id="web_desktop",
        publisher_ref="subnet:home",
    )
    lock = WorkspaceLock(
        lock_revision=8,
        updated_at="2026-09-26T00:00:00Z",
        slots=(
            WorkspaceSlot(
                slot_id="desktop",
                project_id="web_desktop",
                release="web_desktop@0.3.52",
                release_digest=digest,
            ),
        ),
    )
    metadata = tmp_path / ".adaos"
    metadata.mkdir()
    (metadata / "workspace.lock.json").write_text(
        __import__("json").dumps(lock.to_dict()), encoding="utf-8"
    )
    service = SimpleNamespace(
        store=SimpleNamespace(
            get_installation=lambda _application_id: SimpleNamespace(
                status="active", installed_release_digest=digest
            ),
            get_release=lambda *_args: (_ for _ in ()).throw(
                AssertionError("established adoption must not be repeated")
            ),
            get_channels=lambda *_args: {"channels": {"stable": digest}},
            read_application_runtime_channel=lambda identity: _edition_cut(identity, digest,
                revision=3, rooms=() if unplaced else ("desktop",)),
        ),
        select_runtime=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("matching runtime selection must not be rewritten")
        ),
    )
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(
            paths=SimpleNamespace(workspace_dir=lambda: str(tmp_path))
        ),
    )

    assert applications._adopt_legacy_workspace_installation(application) is application


def test_legacy_workspace_adoption_recovers_stale_stable_selection(
    monkeypatch, tmp_path: Path
) -> None:
    old_digest = "sha256:" + "a" * 64
    digest = "sha256:" + "b" * 64
    application = SimpleNamespace(
        application_id="adaos_builder",
        legacy_project_id="adaos_builder",
        publisher_ref="subnet:home",
    )
    lock = WorkspaceLock(
        lock_revision=9,
        updated_at="2026-09-26T00:00:00Z",
        slots=(
            WorkspaceSlot(
                slot_id="builder",
                project_id="adaos_builder",
                release="adaos_builder@0.3.11",
                release_digest=digest,
            ),
        ),
    )
    metadata = tmp_path / ".adaos"
    metadata.mkdir()
    (metadata / "workspace.lock.json").write_text(
        __import__("json").dumps(lock.to_dict()), encoding="utf-8"
    )
    selected = []
    cut = _edition_cut(application.application_id, old_digest, revision=4)
    service = SimpleNamespace(
        store=SimpleNamespace(
            get_installation=lambda _application_id: SimpleNamespace(
                status="active", installed_release_digest=digest
            ),
            get_channels=lambda *_args: {"channels": {"stable": old_digest}},
            read_application_runtime_channel=lambda _: cut,
        ),
        reconcile_installed_runtime_edition=lambda app, release, **kwargs:
            selected.append({"application_id": app, "release_digest": release, **kwargs}),
    )
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(
            paths=SimpleNamespace(workspace_dir=lambda: str(tmp_path))
        ),
    )

    assert applications._adopt_legacy_workspace_installation(application) is application
    assert selected == [
        {
            "application_id": "adaos_builder",
            "release_digest": digest,
            "expected_channel": cut.review_payload(),
            "actor_ref": "system:legacy-workspace-adoption",
            "subnet_ref": "subnet:home",
        }
    ]


def test_builder_application_create_uses_bounded_composition_and_core(monkeypatch, tmp_path: Path) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    created = []
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        applications,
        "publisher_context",
        lambda: {
            "publisher_ref": "subnet:home",
            "display_name": "Home Lab",
            "subnet_short_ref": "home",
            "home_zone": "local",
            "release_key_ref": "artifact-signing:home:key",
            "release_key_fingerprint": "sha256:" + "f" * 64,
            "release_key_algorithm": "ed25519",
            "release_key_issuer": "home",
            "trust_relation": "local",
        },
    )
    monkeypatch.setattr(
        compositions,
        "get",
        lambda _project_id: (_ for _ in ()).throw(
            compositions.ProjectCompositionNotFound("missing")
        ),
    )

    def create(project_id, **kwargs):
        created.append((project_id, kwargs))
        return {"ok": True, "project": {"id": project_id}}

    monkeypatch.setattr(compositions, "create_with_primary_component", create)

    operation = applications.create_application(
        "applications", title="Applications", summary="Application manager",
        protection={
            "system_application": True,
            "bootstrap_capable": True,
            "active_installation_removable": False,
            "recovery_surfaces": ["cli", "mcp"],
        },
        actor_ref="user:owner", subnet_ref="subnet:home",
        capability="applications.develop", expected_revision=0,
        idempotency_key="create-applications-1",
    )

    assert operation["status"] == "succeeded"
    assert operation["decision_receipt"] == {"status": "succeeded", "receipt_ref": operation["operation_id"],
                                              "selected_project_ref": "project:applications"}
    assert service.store.get_application("applications").legacy_project_id == "applications"
    assert service.store.get_application("applications").protection["system_application"] is True
    assert created[0][1]["kind"] == "scenario"
    assert created[0][1]["entrypoints"][0]["presentation"] == "scenario:applications"


def test_register_project_draft_reuses_exact_source_and_publisher(monkeypatch, tmp_path: Path) -> None:
    from adaos.sdk import access

    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(access, "require", lambda capability: capability == "applications.develop")
    monkeypatch.setattr(access, "caller", lambda: {"kind": "user", "id": "owner"})
    monkeypatch.setattr(access, "invocation", lambda: {"idempotency_key": "draft-request"})
    monkeypatch.setattr(applications, "publisher_context", lambda: {
        "publisher_ref": "subnet:home", "display_name": "Home Lab", "subnet_short_ref": "home",
        "home_zone": "local", "trust_relation": "local", "release_key_ref": "artifact-signing:home:key",
        "release_key_fingerprint": "sha256:" + "f" * 64,
    })
    source = {
        "id": "product", "manifest_digest": "sha256:" + "e" * 64,
        "components": {"owned": [{"ref": "scenario:presenter", "role": "primary"}]},
        "entrypoints": [{"id": "main", "presentation": "scenario:presenter"}],
        "catalog": {"title": "Product", "description": ""},
    }
    monkeypatch.setattr(compositions, "get", lambda project: source)
    monkeypatch.setattr(compositions, "project_for_component", lambda ref: {
        "id": "product", "primary_ref": "scenario:presenter",
    })
    monkeypatch.setattr(compositions, "create_with_primary_component", lambda *a, **k: pytest.fail("must reuse source"))

    with pytest.raises(ValueError, match="selected primary component"):
        applications.register_project_draft("product", primary_ref="scenario:other", source_webspace_id="dev1")
    result = applications.register_project_draft("product", primary_ref="scenario:presenter", source_webspace_id="dev1")
    assert result["status"] == "succeeded"
    app = service.store.get_application("product")
    assert app.visibility == "private" and app.entrypoints[0]["presentation_ref"] == "scenario:presenter"
    operation = coordinator.get(result["operation_id"])
    assert operation["intent"]["existing_project_digest"] == source["manifest_digest"]
    assert applications._replay_development_operation(operation)["duplicate"] is True
    assert applications.register_project_draft("product", primary_ref="scenario:presenter", source_webspace_id="dev1") == {
        "status": "succeeded", "application_id": "product",
    }
    assert len(coordinator.list("product")) == 1
    source["manifest_digest"] = "sha256:" + "a" * 64
    with pytest.raises(ValueError, match="Project changed"):
        applications._replay_development_operation(operation)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:other")
    with pytest.raises(PermissionError, match="local publisher"):
        applications.register_project_draft("product", primary_ref="scenario:presenter", source_webspace_id="dev1")


def test_create_trial_derives_and_persists_sealed_automation_evidence(
    monkeypatch,
) -> None:
    application = SimpleNamespace(
        legacy_project_id="mail_reader",
        entrypoints=(
            {"presentation_ref": "scenario:mail_reader"},
        ),
    )
    evidence = {
        "ok": True,
        "status": "ready",
        "source_commit": "a" * 40,
    }
    captured: dict[str, object] = {}
    monkeypatch.setattr(applications, '_admit_builder_mutation', lambda *a, **k: None)
    monkeypatch.setattr(applications, '_coordinator', lambda: SimpleNamespace(find_idempotency=lambda key: None))
    monkeypatch.setattr(applications, "_application", lambda *_args: application)
    from adaos.sdk.builder import workflow
    monkeypatch.setattr(workflow, 'get_state', lambda *a: {
        'change': {'change_id': 'accepted-change'}, 'delivery': {'source_revision': 'a' * 40},
        'automation': {'status': 'completed'}})
    monkeypatch.setattr(
        automation,
        "trial_verification_evidence",
        lambda **kwargs: ({**evidence, "projection": kwargs}),
    )

    def execute(action, application_id, **arguments):
        captured.update(
            action=action,
            application_id=application_id,
            arguments=arguments,
        )
        return {"status": "succeeded"}

    monkeypatch.setattr(applications, "_execute_development", execute)

    result = applications.create_trial(
        "mail_reader",
        source_webspace_id="desktop-dev",
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.develop",
        expected_revision=2,
        idempotency_key="trial-mail-reader-1",
        permission_decision={"approved": True},
    )

    assert result["status"] == "succeeded"
    arguments = captured["arguments"]
    assert arguments['intent']['workflow_basis']['change']['change_id'] == 'accepted-change'
    assert arguments["intent"]["verification_evidence"] == {
        **evidence,
        "projection": {
            "object_type": "scenario",
            "object_id": "mail_reader",
            "webspace_id": "desktop-dev",
        },
    }


@pytest.mark.parametrize("recovery", [False, True])
@pytest.mark.parametrize("unplaced", [False, True])
def test_promote_stable_publishes_attested_project_before_local_stabilization(
    monkeypatch, tmp_path: Path, recovery: bool, unplaced: bool,
) -> None:
    from adaos.services.artifact_pipeline import trial_activation

    application = SimpleNamespace(publisher_ref="subnet:home", visibility="private")
    calls: list[tuple[str, object]] = []
    verification_webspaces: list[str | None] = []
    candidate_id = "mail-reader-0-1-0-candidate"
    channel = ApplicationRuntimeChannel(tmp_path, "mail_reader")
    cut_fixture = _edition_cut("mail_reader", "sha256:" + "c" * 64, rooms=("desktop", "desktop-dev"),
        source="local_trial", root="trial:" + candidate_id)
    for placement in cut_fixture.placements:
        channel.select(placement, expected_revision=0)
    if unplaced:
        for placement in channel.read_snapshot().placements:
            cut = channel.read_snapshot()
            assert channel.detach_placement(placement, expected_channel=cut.review_payload()) == "detached"

    class _Store:
        @staticmethod
        def get_channels(_application_id):
            return {"channels": {}}

        @staticmethod
        def read_application_runtime_channel(_):
            return channel.read_snapshot()

    class _Distribution:
        applications = SimpleNamespace(store=_Store())
        candidates = SimpleNamespace(
            load=lambda _candidate_id: SimpleNamespace(
                release_digest="sha256:" + "c" * 64,
                package_digest="sha256:" + "d" * 64,
            )
        )

        @staticmethod
        def project_release_is_current(candidate_id):
            calls.append(("project_observation", candidate_id))
            return False

        @staticmethod
        def publish_trial(application_id, candidate_id, **kwargs):
            calls.append(("trial", (application_id, candidate_id, kwargs)))
            return {"mode": kwargs["mode"]}

        @staticmethod
        def promote_stable(application_id, candidate_id, **kwargs):
            calls.append(("stable", (application_id, candidate_id, kwargs)))
            return {"channel": {"release_digest": "sha256:" + "a" * 64}}

        @staticmethod
        def reconcile(candidate_id):
            calls.append(("reconcile", candidate_id))
            # Finalize may fail before creating any distribution operation.
            raise FileNotFoundError(candidate_id)

    monkeypatch.setattr(applications, "_application", lambda *_args: application)
    monkeypatch.setattr(applications, "_distribution_service", _Distribution)
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        trial_activation,
        "TrialActivationStore",
        lambda _root: SimpleNamespace(
            load=lambda _candidate_id: {
                "target": {"webspace_id": "desktop-dev"},
            }
        ),
    )
    monkeypatch.setattr(
        applications,
        "_promote_local_trial_final_verification",
        lambda *_args, **kwargs: (
            verification_webspaces.append(kwargs["webspace_id"])
            or {"publication_allowed": True}
        ),
    )
    monkeypatch.setattr(
        projects,
        "promote_candidate",
        lambda candidate_id, **kwargs: (
            calls.append(("project", (candidate_id, kwargs)))
            or {"ok": True, "status": "promoted"}
        ),
    )

    def execute(_action, _application_id, **arguments):
        from adaos.services.applications.publication_attempts import reviewed_publication
        cut = channel.read_snapshot()
        reviewed = {"action": _action, "operation_id": "test-promotion", "application_id": _application_id,
            "actor_ref": arguments["actor_ref"], "intent": {**arguments["intent"],
                "expected_channel": cut.review_payload(), "expected_selections": [x.to_dict() for x in cut.placements]}}
        with reviewed_publication(reviewed):
            return arguments["callback"]()

    monkeypatch.setattr(applications, "_execute_development", execute)

    if recovery:
        coordinator = ApplicationDevelopmentCoordinator(tmp_path)
        with pytest.raises(ValueError, match="Trial WorkspaceLock"):
            coordinator.execute(
                "promote_stable", "mail_reader",
                actor_ref="user:owner", subnet_ref="subnet:home", capability="applications.publish",
                expected_revision=3, idempotency_key="promote-mail-reader-1",
                intent={"candidate_id": "mail-reader-0-1-0-candidate", "expected_stable_digest": None},
                callback=lambda: (_ for _ in ()).throw(ValueError("Trial WorkspaceLock is missing or changed")),
            )
        monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
        monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *_args, **_kwargs: None)
        operation = applications.reconcile_development_operation(
            coordinator.list()[0]["operation_id"], actor_ref="user:owner",
            subnet_ref="subnet:home", capability="applications.recover",
        )
        assert operation["status"] == "succeeded"
        result = operation["result"]
        assert calls.pop(0) == ("reconcile", "mail-reader-0-1-0-candidate")
    else:
        result = applications.promote_stable(
            "mail_reader",
            "mail-reader-0-1-0-candidate",
            expected_stable_digest=None,
            actor_ref="user:owner",
            subnet_ref="subnet:home",
            capability="applications.publish",
            expected_revision=3,
            idempotency_key="promote-mail-reader-1",
        )

    assert [item[0] for item in calls] == [
        "project_observation",
        "project",
        "stable",
    ]
    assert calls[2][1] == ("mail_reader", candidate_id, {
        "publisher_ref": "subnet:home",
        "expected_stable_digest": None,
        "local_stabilization": True,
    })
    assert result["project_publication"]["status"] == "promoted"
    assert result["trial_publication"] is None
    assert result["publication_verification"]["publication_allowed"] is True
    assert verification_webspaces == [None]


@pytest.mark.parametrize("unplaced", [False, True])
def test_promote_reconciles_exact_completed_project_activation(
    monkeypatch, tmp_path: Path, unplaced: bool,
) -> None:
    from adaos.services.artifact_pipeline import trial_activation

    digest = "sha256:" + "c" * 64
    package_digest = "sha256:" + "d" * 64
    lock_digest = "sha256:" + "e" * 64
    candidate_id = "mail-reader-0-2-0-candidate"
    workspace = tmp_path / "workspace"
    metadata = workspace / ".adaos"
    metadata.mkdir(parents=True)
    (metadata / "workspace.lock.json").write_text("{}\n", encoding="utf-8")
    lock = SimpleNamespace(to_dict=lambda: {"lock_digest": lock_digest})
    monkeypatch.setattr(
        WorkspaceLock, "from_mapping", staticmethod(lambda _value: lock)
    )
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(
            paths=SimpleNamespace(
                state_dir=lambda: tmp_path / "state",
                workspace_dir=lambda: workspace,
            )
        ),
    )
    monkeypatch.setattr(
        applications, "production_webspace_id", lambda value: value
    )
    monkeypatch.setattr(
        trial_activation,
        "TrialActivationStore",
        lambda _root: SimpleNamespace(
            load=lambda _candidate_id: {
                "status": "completed",
                "candidate_ref": {
                    "candidate_id": candidate_id,
                    "release_digest": digest,
                    "package_digest": package_digest,
                },
                "target": {"webspace_id": "desktop"},
                "health_evidence": {"status": "passed"},
                "runtime_binding": {
                    "authority": "immutable_candidate",
                    "workspace_lock_digest": lock_digest,
                },
            }
        ),
    )
    selected = _edition_cut("mail_reader", "sha256:" + "a" * 64, revision=4,
                            rooms=() if unplaced else ("desktop",))
    current = [selected]
    calls = []

    class _Applications:
        store = SimpleNamespace(
            get_release=lambda _application_id, _release_digest: SimpleNamespace(
                accepted_candidate_id=candidate_id,
                publisher_ref="subnet:home",
            ),
            read_application_runtime_channel=lambda _: current[0],
        )

        @staticmethod
        def reconcile_workspace_installation(application_id, release_digest, observed):
            calls.append(("installation", application_id, release_digest, observed))
            return SimpleNamespace(revision=8)

        @staticmethod
        def reconcile_installed_runtime_edition(application_id, release_digest, **kwargs):
            calls.append(("edition", {"application_id": application_id, "release_digest": release_digest, **kwargs}))
            target = SelectedRuntimeEdition(application_id, "stable_installation", release_digest, "workspace",
                                            selected.edition_revision + 1)
            current[0] = selected.with_edition(target, tuple(target.place(item.webspace_id,
                revision=item.revision + 1) for item in selected.placements))
            return current[0].selected_edition

    distribution = SimpleNamespace(
        applications=_Applications(),
        project_release_is_current=lambda _candidate_id: True,
    )
    candidate = SimpleNamespace(
        release_digest=digest,
        package_digest=package_digest,
    )

    result = applications._reconcile_promoted_project_runtime(
        distribution,
        application_id="mail_reader",
        candidate_id=candidate_id,
        candidate=candidate,
        actor_ref="user:owner",
    )

    assert result == {
        "status": "reconciled",
        "candidate_id": candidate_id,
        "release_digest": digest,
        "workspace_lock_digest": lock_digest,
        "installation_revision": 8,
        "runtime_selection_revision": None if unplaced else 5,
        "webspace_id": None if unplaced else "desktop",
        "selected_edition": current[0].selected_edition.to_dict(),
        "runtime_channel_cut": current[0].review_payload(),
        "native_cbs_activation": None,
        "admission_digest": None,
    }
    assert calls[1][1]["expected_channel"] == selected.review_payload()
    assert calls[1][1]["release_digest"] == digest


def test_completed_project_promotion_is_exact_restart_evidence(
    monkeypatch, tmp_path: Path
) -> None:
    candidate_id = "mail-reader-0-2-0-candidate"
    digest = "sha256:" + "c" * 64
    root = tmp_path / "state"
    path = root / "artifact_pipeline/promotions" / f"{candidate_id}.json"
    path.parent.mkdir(parents=True)
    path.write_text(
        json.dumps(
            {
                "schema": "adaos.artifact.promotion_operation.v1",
                "candidate_id": candidate_id,
                "project_id": "mail_reader",
                "release_digest": digest,
                "status": "completed",
                "phase": "completed",
                "receipts": {
                    "channel_moved": {
                        "pointer": {
                            "project_id": "mail_reader",
                            "channel": "stable",
                            "release_digest": digest,
                        }
                    },
                    "workspace_activated": {
                        "lock_digest": "sha256:" + "e" * 64
                    },
                },
                "attestation_binding": {
                    "status": "completed",
                    "attestation_set": {
                        "project_id": "mail_reader",
                        "release_digest": digest,
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: root)),
    )
    candidate = SimpleNamespace(project_id="mail_reader", release_digest=digest)

    assert applications._completed_project_promotion_is_current(
        candidate_id, candidate
    )

    value = json.loads(path.read_text(encoding="utf-8"))
    value["receipts"]["channel_moved"]["pointer"]["release_digest"] = (
        "sha256:" + "f" * 64
    )
    path.write_text(json.dumps(value), encoding="utf-8")
    assert not applications._completed_project_promotion_is_current(
        candidate_id, candidate
    )


def test_access_verification_carry_forward_requires_unchanged_profile() -> None:
    profile = SimpleNamespace(
        digest="sha256:" + "1" * 64,
        flat_permissions=("applications.read", "applications.apply"),
    )
    captured = {}

    class _Management:
        @staticmethod
        def list_verification_reports(_application_id):
            return [
                {
                    "release_digest": "sha256:" + "a" * 64,
                    "overall": "passed",
                    "permission_profile_digest": profile.digest,
                    "release_scope": "publication",
                    "created_at": "2026-09-26T00:00:00+00:00",
                    "report_digest": "sha256:" + "b" * 64,
                }
            ]

        @staticmethod
        def final_verification(application_id, **kwargs):
            captured.update({"application_id": application_id, **kwargs})
            return {
                "publication_allowed": True,
                "report": {"report_digest": "sha256:" + "c" * 64},
            }

    distribution = SimpleNamespace(
        applications=SimpleNamespace(
            store=SimpleNamespace(
                get_release=lambda _application_id, _release_digest: SimpleNamespace(
                    permission_profile=profile
                )
            )
        )
    )
    candidate = SimpleNamespace(
        base_release_digest="sha256:" + "a" * 64,
        release_digest="sha256:" + "d" * 64,
        source_ref=SimpleNamespace(revision="sha256:" + "e" * 64),
        validation_evidence=(
            {"status": "passed", "refs": ["pytest:applications:65-pass"]},
        ),
    )

    result = applications._carry_forward_unchanged_access_verification(
        _Management(),
        distribution,
        application_id="applications",
        candidate=candidate,
        candidate_release=SimpleNamespace(permission_profile=profile),
        actor_ref="user:owner",
    )

    assert result["status"] == "carried_forward"
    assert captured["release_scope"] == "trial"
    assert captured["observed_capabilities"] == profile.flat_permissions
    assert captured["regression_evidence"] == ("pytest:applications:65-pass",)


def test_verify_candidate_access_reuses_exact_stored_trial_report(
    monkeypatch,
) -> None:
    release_digest = "sha256:" + "a" * 64
    profile_digest = "sha256:" + "b" * 64
    report_digest = "sha256:" + "c" * 64
    profile = SimpleNamespace(
        digest=profile_digest,
        flat_permissions=("workspace.read",),
    )
    release = SimpleNamespace(
        release_digest=release_digest,
        project_release=SimpleNamespace(
            composition_lock=SimpleNamespace(permission_profile=profile)
        ),
    )
    local_applications = object()
    application = SimpleNamespace(
        application_id="media_center", publisher_ref="subnet:home"
    )
    report = {
        "application_id": application.application_id,
        "release_digest": release_digest,
        "permission_profile_digest": profile_digest,
        "observed_capabilities_digest": "sha256:" + "d" * 64,
        "release_scope": "trial",
        "overall": "passed",
        "report_digest": report_digest,
    }
    calls: list[tuple[str, object]] = []

    class _Management:
        def __init__(self, store) -> None:
            calls.append(("init", store))

        def admit_release_stage(self, application_id, **kwargs):
            calls.append(("admit", (application_id, kwargs)))
            return {
                "required": True,
                "admitted": True,
                "stage": "trial",
                "report_digest": report_digest,
            }

        def list_verification_reports(self, application_id):
            calls.append(("reports", application_id))
            return [report]

        def permission_profiler(self, application_id, **kwargs):
            calls.append(("profiler", (application_id, kwargs)))
            return {
                "application_id": application_id,
                "release_digest": kwargs["release_digest"],
                "permission_profile_digest": profile_digest,
            }

        def final_verification(self, *_args, **_kwargs):
            raise AssertionError("stored exact verification must be reused")

    monkeypatch.setattr(
        applications, "_ensure_application_for_project", lambda *_args, **_kwargs: application
    )
    monkeypatch.setattr(applications, "_distribution_service", lambda: pytest.fail("verification opened remote distribution"))
    monkeypatch.setattr(applications, "_application_service", lambda: local_applications)
    monkeypatch.setattr(applications, "read_candidate_release_projection", lambda *_args, **_kwargs: release)
    monkeypatch.setattr(applications, "ApplicationAccessManagementService", _Management)

    result = applications.verify_candidate_access(
        "media_center",
        "candidate-reviewed",
        evidence=None,
        actor_ref="user:owner",
    )

    assert result["status"] == "passed"
    assert result["reused"] is True
    assert result["verification"]["report"] == report
    assert calls[0] == ("init", local_applications)
    assert result["permission_profile"]["verification_report_digest"] == report_digest
    admit = next(value for name, value in calls if name == "admit")
    assert admit[1]["release_digest"] == release_digest
    assert admit[1]["candidate_release"] is release


def test_verify_candidate_access_without_exact_stored_report_still_fails(
    monkeypatch,
) -> None:
    profile = SimpleNamespace(digest="sha256:" + "b" * 64)
    release = SimpleNamespace(
        release_digest="sha256:" + "a" * 64,
        project_release=SimpleNamespace(
            composition_lock=SimpleNamespace(permission_profile=profile)
        ),
    )

    class _Management:
        def __init__(self, _store) -> None:
            pass

        def admit_release_stage(self, *_args, **_kwargs):
            raise applications.ApplicationAccessError("exact report is absent")

    monkeypatch.setattr(
        applications,
        "_ensure_application_for_project",
        lambda *_args, **_kwargs: SimpleNamespace(
            application_id="media_center", publisher_ref="subnet:home"
        ),
    )
    monkeypatch.setattr(applications, "_application_service", object)
    monkeypatch.setattr(applications, "read_candidate_release_projection", lambda *_args, **_kwargs: release)
    monkeypatch.setattr(applications, "ApplicationAccessManagementService", _Management)

    with pytest.raises(
        ValueError,
        match="Access-aware Trial requires Builder Final Verification evidence",
    ):
        applications.verify_candidate_access(
            "media_center",
            "candidate-unverified",
            evidence=None,
            actor_ref="user:owner",
        )


def test_verify_candidate_access_promotes_exact_trial_for_publication(
    monkeypatch,
    tmp_path: Path,
) -> None:
    release_digest = "sha256:" + "a" * 64
    package_digest = "sha256:" + "b" * 64
    profile = SimpleNamespace(digest="sha256:" + "c" * 64)
    release = SimpleNamespace(
        release_digest=release_digest,
        project_release=SimpleNamespace(
            composition_lock=SimpleNamespace(permission_profile=profile)
        ),
    )
    application = SimpleNamespace(
        application_id="media_center", publisher_ref="subnet:home"
    )
    activation_root = tmp_path / "artifact_pipeline" / "trial-activations"
    activation_root.mkdir(parents=True)
    (activation_root / "candidate-reviewed.json").write_text(
        json.dumps(
            {
                "schema": "adaos.trial.activation.v1",
                "target": {"webspace_id": "desktop"},
                "candidate_ref": {"package_digest": package_digest},
            }
        ),
        encoding="utf-8",
    )
    class _Management:
        @staticmethod
        def permission_profiler(*_args, **_kwargs):
            return {"permission_profile_digest": profile.digest}

    management = _Management()
    captured = {}

    monkeypatch.setattr(
        applications, "_ensure_application_for_project", lambda *_args, **_kwargs: application
    )
    monkeypatch.setattr(applications, "_application_service", object)
    monkeypatch.setattr(applications, "read_candidate_release_projection", lambda *_args, **_kwargs: release)
    monkeypatch.setattr(
        applications, "ApplicationAccessManagementService", lambda _store: management
    )
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        applications,
        "_promote_local_trial_final_verification",
        lambda selected, **kwargs: captured.update(
            {"management": selected, **kwargs}
        )
        or {"publication_allowed": True, "report": {"overall": "passed"}},
    )
    result = applications.verify_candidate_access(
        "media_center",
        "candidate-reviewed",
        evidence={"release_scope": "publication"},
        actor_ref="user:owner",
    )

    assert result["status"] == "passed"
    assert captured["application_id"] == "media_center"
    assert captured["webspace_id"] is None
    assert captured["candidate_digest"] == package_digest
    assert captured["release_digest"] == release_digest
    assert captured["allow_completed"] is True
    assert captured["candidate_release"] is release


def test_promote_existing_private_stable_preserves_visibility(
    monkeypatch,
) -> None:
    application = Application(
        application_id="mail_reader",
        legacy_project_id="mail_reader",
        publisher_ref="subnet:home",
        slug="mail_reader",
        display={"title": "Mail Reader", "summary": "Mail"},
        visibility="private",
        entrypoints=(
            {"entrypoint_id": "main", "presentation_ref": "scenario:mail_reader"},
        ),
        publisher={
            "publisher_ref": "subnet:home",
            "display_name": "Home",
            "subnet_short_ref": "home",
            "release_key_ref": "artifact-signing:home:key",
            "release_key_fingerprint": "sha256:" + "f" * 64,
            "home_zone": "local",
            "trust_relation": "local",
        },
        revision=4,
        updated_at="2026-09-26T00:00:00+00:00",
    )
    registered = []
    published = []
    promoted = []

    class _Applications:
        store = SimpleNamespace(
            get_channels=lambda _application_id: {
                "channels": {"stable": "sha256:" + "a" * 64}
            },
            read_application_runtime_channel=lambda identity: _edition_cut(identity, "sha256:" + "c" * 64),
        )

        @staticmethod
        def register(value, *, expected_revision):
            registered.append((value, expected_revision))
            return value

    class _Distribution:
        applications = _Applications()
        candidates = SimpleNamespace(
            load=lambda _candidate_id: SimpleNamespace(
                release_digest="sha256:" + "c" * 64,
                package_digest="sha256:" + "d" * 64,
            )
        )
        project_release_is_current = staticmethod(lambda _candidate_id: True)

        @staticmethod
        def publish_trial(_application_id, _candidate_id, **kwargs):
            published.append(kwargs)
            return {"mode": kwargs["mode"]}

        @staticmethod
        def promote_stable(application_id, candidate_id, **kwargs):
            promoted.append((application_id, candidate_id, kwargs))
            return {"channel": {"release_digest": "sha256:" + "c" * 64}}

    monkeypatch.setattr(applications, "_application", lambda *_args: application)
    monkeypatch.setattr(applications, "_distribution_service", _Distribution)
    monkeypatch.setattr(
        applications,
        "_promote_local_trial_final_verification",
        lambda *_args, **_kwargs: {"publication_allowed": True},
    )
    monkeypatch.setattr(
        applications,
        "_execute_development",
        lambda _action, _application_id, **arguments: arguments["callback"](),
    )

    result = applications.promote_stable(
        "mail_reader",
        "mail-reader-0-2-0-candidate",
        expected_stable_digest="sha256:" + "a" * 64,
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.publish",
        expected_revision=4,
        idempotency_key="promote-mail-reader-existing-private",
    )

    assert registered == []
    assert application.visibility == "private"
    assert application.revision == 4
    assert published == []
    assert promoted == [("mail_reader", "mail-reader-0-2-0-candidate", {
        "publisher_ref": "subnet:home",
        "expected_stable_digest": "sha256:" + "a" * 64,
        "local_stabilization": True,
    })]
    assert result["trial_publication"] is None
    assert result["visibility_transition"] is None


def test_publish_to_registry_makes_stable_application_public_and_records_receipt(
    monkeypatch, tmp_path: Path
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(
        Application(
            application_id="mail_reader",
            legacy_project_id="mail_reader",
            publisher_ref="subnet:home",
            slug="mail_reader",
            display={"title": "Mail Reader", "summary": "Read mail"},
            visibility="private",
            entrypoints=(
                {
                    "entrypoint_id": "main",
                    "presentation_ref": "scenario:mail_reader",
                },
                {
                    "entrypoint_id": "prompt-ide",
                    "presentation_ref": "scenario:prompt_ide",
                },
            ),
            publisher={
                "publisher_ref": "subnet:home",
                "display_name": "Home",
                "subnet_short_ref": "home",
                "release_key_ref": "artifact-signing:home:key",
                "release_key_fingerprint": "sha256:" + "f" * 64,
                "home_zone": "local",
                "trust_relation": "local",
            },
        )
    )
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    projected: list[dict[str, object]] = []
    release = SimpleNamespace(
        project_release=SimpleNamespace(
            project_id="mail_reader",
            composition_lock=SimpleNamespace(
                entrypoints=(
                    {"id": "main", "presentation": "scenario:mail_reader"},
                )
            ),
        )
    )
    monkeypatch.setattr(service.store, "get_release", lambda *_args: release)
    monkeypatch.setattr(service.store, "get_channels", lambda *_args: {"channels": {"stable": "sha256:" + "a" * 64}})

    class _Projection:
        def __init__(self, observed_service, *, publisher) -> None:
            assert observed_service is service
            assert publisher == "publisher-port"

        def publish(self, application_id, release_digest, **kwargs):
            projected.append(
                {
                    "application_id": application_id,
                    "release_digest": release_digest,
                    **kwargs,
                }
            )
            return {"schema": "adaos.application.stable_source_projection.v1"}

    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)
    monkeypatch.setattr(applications, "get_stable_source_publisher", lambda: "publisher-port")
    monkeypatch.setattr(applications, "StableSourceProjectionService", _Projection)

    operation = applications.publish_to_registry(
        "mail_reader",
        "sha256:" + "a" * 64,
        release_notes="First public beta",
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.publish",
        expected_revision=1,
        idempotency_key="publish-mail-reader-1",
    )

    assert operation["status"] == "succeeded"
    assert operation["result"]["application"]["visibility"] == "public"
    assert service.store.get_application("mail_reader").revision == 2
    assert service.store.get_application("mail_reader").entrypoints == (
        {
            "entrypoint_id": "main",
            "presentation_ref": "scenario:mail_reader",
        },
    )
    assert projected == [
        {
            "application_id": "mail_reader",
            "release_digest": "sha256:" + "a" * 64,
            "publisher_ref": "subnet:home",
            "release_notes": "First public beta",
                "require_application_catalog": True,
        }
    ]


def test_publish_to_registry_fails_closed_without_exact_release_entrypoint(
    monkeypatch, tmp_path: Path
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(
        Application(
            application_id="mail_reader",
            legacy_project_id="mail_reader",
            publisher_ref="subnet:home",
            slug="mail_reader",
            display={"title": "Mail Reader", "summary": "Read mail"},
            visibility="private",
            entrypoints=(
                {
                    "entrypoint_id": "main",
                    "presentation_ref": "scenario:mail_reader",
                },
            ),
            publisher={
                "publisher_ref": "subnet:home",
                "display_name": "Home",
                "subnet_short_ref": "home",
                "release_key_ref": "artifact-signing:home:key",
                "release_key_fingerprint": "sha256:" + "f" * 64,
                "home_zone": "local",
                "trust_relation": "local",
            },
        )
    )
    release = SimpleNamespace(
        project_release=SimpleNamespace(
            project_id="mail_reader",
            composition_lock=SimpleNamespace(entrypoints=()),
        )
    )
    monkeypatch.setattr(service.store, "get_release", lambda *_args: release)
    monkeypatch.setattr(service.store, "get_channels", lambda *_args: {"channels": {"stable": "sha256:" + "a" * 64}})
    monkeypatch.setattr(applications, "_application_service", lambda: service)

    with pytest.raises(ValueError, match="no public entrypoints"):
        applications._publish_to_registry_effect(
            "mail_reader",
            "sha256:" + "a" * 64,
            release_notes="Invalid release",
            subnet_ref="subnet:home",
            expected_revision=1,
        )

    application = service.store.get_application("mail_reader")
    assert application.visibility == "private"
    assert application.revision == 1


def test_candidate_verification_adopts_project_before_release_gate(monkeypatch) -> None:
    application = Application(
        application_id="desktop",
        legacy_project_id="desktop",
        publisher_ref="subnet:home",
        slug="desktop",
        display={"title": "Desktop", "summary": None},
        visibility="private",
        entrypoints=(
            {"entrypoint_id": "main", "presentation_ref": "scenario:desktop"},
        ),
        publisher={
            "publisher_ref": "subnet:home",
            "display_name": "Home",
            "subnet_short_ref": "home",
            "release_key_ref": "artifact-signing:home:key",
            "release_key_fingerprint": "sha256:" + "f" * 64,
            "home_zone": "local",
            "trust_relation": "local",
        },
    )
    observed = {"application": None}
    calls = []
    monkeypatch.setattr(
        applications,
        "_application_for_project",
        lambda _project_id: observed["application"],
    )
    monkeypatch.setattr(
        applications,
        "publisher_context",
        lambda: {"publisher_ref": "subnet:home"},
    )
    monkeypatch.setattr(
        compositions,
        "get",
        lambda _project_id: {
            "version": "1.2.3",
            "entrypoints": [{"id": "desktop", "presentation": "scenario:desktop"}],
            "catalog": {"title": "Desktop", "description": "Home desktop"}
        },
    )

    def create(project_id, **kwargs):
        calls.append((project_id, kwargs))
        observed["application"] = application
        return {"ok": True, "application": application.to_dict()}

    monkeypatch.setattr(applications, "create_application", create)

    assert applications._ensure_application_for_project(
        "desktop", actor_ref="builder.user"
    ) is application
    assert calls == [
        (
            "desktop",
            {
                "title": "Desktop",
                "summary": "Home desktop",
                "visibility": "private",
                "actor_ref": "builder.user",
                "subnet_ref": "subnet:home",
                "capability": "applications.develop",
                "expected_revision": 0,
                "idempotency_key": "trial-adopt:desktop:1.2.3",
            },
        )
    ]


def test_adoption_accepts_skill_owned_application_entrypoint(monkeypatch, tmp_path: Path) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        applications,
        "publisher_context",
        lambda: {
            "publisher_ref": "subnet:home",
            "display_name": "Home Lab",
            "subnet_short_ref": "home",
            "home_zone": "local",
            "release_key_ref": "artifact-signing:home:key",
            "release_key_fingerprint": "sha256:" + "f" * 64,
            "release_key_algorithm": "ed25519",
            "release_key_issuer": "home",
            "trust_relation": "local",
        },
    )
    project = {
        "id": "notebook",
        "version": "1.0.0",
        "catalog": {"title": "Notebook", "description": "Notes"},
        "entrypoints": [{"id": "notes", "presentation": "skill:notebook_skill"}],
        "components": {
            "owned": [
                {
                    "ref": "skill:notebook_skill",
                    "role": "primary",
                    "exposure": "application",
                }
            ]
        },
    }
    monkeypatch.setattr(compositions, "get", lambda _project_id: project)

    created = applications._ensure_application_for_project(
        "notebook", actor_ref="builder.user"
    )

    assert created.entrypoints == (
        {"entrypoint_id": "notes", "presentation_ref": "skill:notebook_skill"},
    )


def test_adoption_accepts_package_independent_application_presentation(
    monkeypatch, tmp_path: Path
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        applications,
        "publisher_context",
        lambda: {
            "publisher_ref": "subnet:home",
            "display_name": "Home Lab",
            "subnet_short_ref": "home",
            "home_zone": "local",
            "release_key_ref": "artifact-signing:home:key",
            "release_key_fingerprint": "sha256:" + "f" * 64,
            "release_key_algorithm": "ed25519",
            "release_key_issuer": "home",
            "trust_relation": "local",
        },
    )
    project = {
        "id": "notebook",
        "version": "1.0.0",
        "catalog": {"title": "Notebook", "description": "Notes"},
        "entrypoints": [{"id": "notes", "presentation": "notebook_skill_app"}],
        "components": {
            "owned": [
                {
                    "ref": "skill:notebook_skill",
                    "role": "primary",
                    "exposure": "application",
                }
            ]
        },
    }
    monkeypatch.setattr(compositions, "get", lambda _project_id: project)

    created = applications._ensure_application_for_project(
        "notebook", actor_ref="builder.user"
    )

    assert created.entrypoints == (
        {"entrypoint_id": "notes", "presentation_ref": "notebook_skill_app"},
    )


def test_builder_application_sdk_has_no_raw_authority_parameters() -> None:
    forbidden = {
        "path", "filesystem_path", "command", "process", "git_credentials",
        "registry_path", "private_key", "repository_token",
    }
    for name in applications.__all__:
        function = getattr(applications, name)
        assert forbidden.isdisjoint(inspect.signature(function).parameters), name


def test_delete_application_development_requires_exact_snapshot_and_confirmation(
    monkeypatch, tmp_path: Path
) -> None:
    application = Application(
        application_id="notes",
        legacy_project_id="notes",
        publisher_ref="subnet:home",
        slug="notes",
        display={"title": "Notes", "summary": "Local notes"},
        visibility="private",
        entrypoints=(
            {"entrypoint_id": "main", "presentation_ref": "scenario:notes"},
        ),
        publisher={
            "publisher_ref": "subnet:home",
            "display_name": "Home",
            "subnet_short_ref": "home",
            "release_key_ref": "artifact-signing:home:key",
            "release_key_fingerprint": "sha256:" + "f" * 64,
            "home_zone": "local",
            "trust_relation": "local",
        },
    )
    service = ApplicationService(ApplicationStore(tmp_path))
    service.register(application, expected_revision=0)
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    snapshot = {
        "project_id": "notes",
        "manifest_digest": "sha256:" + "a" * 64,
        "primary_ref": "scenario:notes",
        "owned_refs": ["scenario:notes", "skill:notes_skill"],
    }
    effect_calls = []
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)
    monkeypatch.setattr(applications, "_development_project_snapshot", lambda _app: snapshot)
    monkeypatch.setattr(
        applications,
        "_delete_application_development_effect",
        lambda *args, **kwargs: effect_calls.append((args, kwargs)) or {"ok": True},
    )

    with pytest.raises(ValueError, match="confirmation"):
        applications.delete_application_development(
            "notes",
            expected_manifest_digest=snapshot["manifest_digest"],
            expected_primary_ref=snapshot["primary_ref"],
            confirmed=False,
            actor_ref="user:owner",
            subnet_ref="subnet:home",
            capability="applications.develop",
            expected_revision=1,
            idempotency_key="delete-notes-no",
        )

    operation = applications.delete_application_development(
        "notes",
        expected_manifest_digest=snapshot["manifest_digest"],
        expected_primary_ref=snapshot["primary_ref"],
        confirmed=True,
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.develop",
        expected_revision=1,
        idempotency_key="delete-notes-yes",
    )

    assert operation["status"] == "succeeded"
    assert effect_calls[0][1]["owned_refs"] == (
        "scenario:notes",
        "skill:notes_skill",
    )


def test_project_access_contract_uses_context_bound_dev_roots(monkeypatch, tmp_path: Path) -> None:
    from adaos.services.builder import application_permissions

    calls = []
    paths = SimpleNamespace(
        dev_dir=lambda: tmp_path / "dev",
        dev_projects_dir=lambda: tmp_path / "dev" / "projects",
        dev_skills_dir=lambda: tmp_path / "dev" / "skills",
    )
    monkeypatch.setattr(applications, "_ctx", lambda: SimpleNamespace(paths=paths))
    monkeypatch.setattr(
        application_permissions,
        "application_permissions_context",
        lambda **kwargs: calls.append(kwargs) or {"status": "present"},
    )

    result = applications.project_access_contract(
        "scenario:roster", project_ref="project:roster"
    )

    assert result == {"status": "present"}
    assert calls == [
        {
            "component_ref": "scenario:roster",
            "requested_project_ref": "project:roster",
            "dev_projects_root": (tmp_path / "dev" / "projects").resolve(),
            "dev_skills_root": (tmp_path / "dev" / "skills").resolve(),
        }
    ]


def test_publisher_owner_role_prefers_declared_default_and_has_bounded_legacy_fallback() -> None:
    viewer = SimpleNamespace(
        role_id="viewer",
        grants=("workspace.read",),
        assignable_to=("owner", "member"),
        default_for={"owner": "viewer"},
    )
    coordinator = SimpleNamespace(
        role_id="coordinator",
        grants=("workspace.read", "workspace.write"),
        assignable_to=("owner", "member"),
        default_for={},
    )

    assert applications._publisher_owner_role_ids(
        SimpleNamespace(application_roles=(viewer, coordinator))
    ) == (("viewer",), "declared_default")
    viewer.default_for = {}
    assert applications._publisher_owner_role_ids(
        SimpleNamespace(application_roles=(viewer, coordinator))
    ) == (("coordinator",), "unique_maximal_compatibility")

    auditor = SimpleNamespace(
        role_id="auditor",
        grants=("audit.read",),
        assignable_to=("owner",),
        default_for={},
    )
    with pytest.raises(ValueError, match="default_for.owner"):
        applications._publisher_owner_role_ids(
            SimpleNamespace(application_roles=(coordinator, auditor))
        )


def test_builder_provisions_and_rebinds_publisher_owner_access(monkeypatch) -> None:
    role = SimpleNamespace(
        role_id="coordinator",
        grants=("workspace.read", "workspace.write"),
        assignable_to=("owner",),
        default_for={"owner": "coordinator"},
    )
    read = PermissionDeclaration("workspace.read", "Read the roster")
    write = PermissionDeclaration("workspace.write", "Update the roster")
    release = SimpleNamespace(
        application_roles=(role,),
        permission_profile=ApplicationPermissionProfile(required=(read, write)),
        accepted_candidate_id="candidate.roster",
    )
    grants = []

    def make_grant(**values):
        return SimpleNamespace(
            grant_id="appgrant.owner",
            status="active",
            application_roles=tuple(values["application_roles"]),
            permission_ceiling=tuple(values["permission_ceiling"]),
            explicit_denies=tuple(values.get("explicit_denies") or ()),
            constraints=dict(values["constraints"]),
            runtime_root_ref=values["constraints"]["runtime_root_ref"],
            reviewed_permission_profile_digest=release.permission_profile.digest,
            expires_at=values.get("expires_at"),
            revision=(grants[0].revision + 1 if grants else 1),
        )

    class Access:
        def grant_access(self, _application_id, **values):
            grant = make_grant(**values)
            grants[:] = [grant]
            return grant

        def change_access(self, _grant_id, **values):
            grant = make_grant(**values)
            grants[:] = [grant]
            return grant

    store = SimpleNamespace(
        get_release=lambda *_args: release,
        list_application_access_grants=lambda *_args, **_kwargs: tuple(grants),
    )
    service = SimpleNamespace(store=store)
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(settings=SimpleNamespace(owner_id="owner")),
    )
    monkeypatch.setattr(
        applications,
        "ApplicationAccessManagementService",
        lambda _service: SimpleNamespace(access=Access()),
    )

    first = applications._ensure_publisher_owner_access(
        "roster", release_digest="sha256:" + "1" * 64
    )
    assert first["subject_ref"] == "user:owner"
    assert first["application_roles"] == ["coordinator"]
    assert first["runtime_root_ref"] == "workspace"
    assert grants[0].permission_ceiling == ("workspace.read", "workspace.write")
    assert first["revision"] == 1

    role.grants = ("workspace.read",)
    release.permission_profile = ApplicationPermissionProfile(required=(read,))
    second = applications._ensure_publisher_owner_access(
        "roster", release_digest="sha256:" + "2" * 64
    )
    assert second["permission_profile_digest"] == release.permission_profile.digest
    assert grants[0].permission_ceiling == ("workspace.read",)
    assert second["revision"] == 2


def test_builder_provisions_roleless_publisher_permission_grant(monkeypatch) -> None:
    profile = ApplicationPermissionProfile(
        required=(PermissionDeclaration("workspace.read", "Browse files"),),
        optional=(PermissionDeclaration("workspace.write", "Modify files", approval_policy="ask_in_context"),),
    )
    release = SimpleNamespace(
        application_roles=(), permission_profile=profile, accepted_candidate_id="candidate.adaos_drive"
    )
    grants = []

    class Access:
        def grant_access(self, _application_id, **values):
            grant = SimpleNamespace(
                grant_id="appgrant.roleless-owner",
                status="active",
                application_roles=tuple(values["application_roles"]),
                permission_ceiling=tuple(values["permission_ceiling"]),
                explicit_denies=tuple(values.get("explicit_denies") or ()),
                constraints=dict(values["constraints"]),
                reviewed_permission_profile_digest=profile.digest,
                expires_at=values.get("expires_at"),
                revision=1,
            )
            grants.append(grant)
            return grant

    store = SimpleNamespace(
        get_release=lambda *_args: release,
        list_application_access_grants=lambda *_args, **_kwargs: tuple(grants),
    )
    service = SimpleNamespace(store=store)
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(settings=SimpleNamespace(owner_id="owner")),
    )
    monkeypatch.setattr(
        applications,
        "ApplicationAccessManagementService",
        lambda _service: SimpleNamespace(access=Access()),
    )

    result = applications._ensure_publisher_owner_access(
        "adaos_drive", release_digest="sha256:" + "3" * 64
    )

    assert result["required"] is True
    assert result["application_roles"] == []
    assert result["role_resolution"] == "permission_profile_only"
    assert result["permission_profile_digest"] == profile.digest
    assert grants[0].permission_ceiling == ("workspace.read",)






def test_local_stable_receipt_cannot_replace_a_different_selected_release(monkeypatch):
    from adaos.sdk.builder import workflow

    store = SimpleNamespace(
        get_application=lambda _application_id: SimpleNamespace(
            entrypoints=({"presentation_ref": "scenario:test"},)
        ),
        get_runtime_selection=lambda *_args: SimpleNamespace(
            release_digest="sha256:selected-release"
        ),
    )
    monkeypatch.setattr(
        applications,
        "_application_service",
        lambda: SimpleNamespace(store=store),
    )
    monkeypatch.setattr(applications, "production_webspace_id", lambda value: value)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:test")
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(workflow, "get_state", lambda *_args: {})

    with pytest.raises(
        ValueError,
        match="exact Candidate has not been accepted into Workspace",
    ):
        applications.place_local_stable(
            "test",
            webspace_id="desktop",
            candidate_id="selected-candidate",
            candidate_digest="sha256:selected-package",
            actor_ref="user:test",
            publication_result={
                "ok": True,
                "candidate_id": "selected-candidate",
                "release_digest": "sha256:different-release",
                "package_digest": "sha256:selected-package",
            },
        )


def test_builder_updates_application_metadata_through_durable_operation(
    monkeypatch, tmp_path: Path
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    publisher = {
        "publisher_ref": "subnet:home",
        "display_name": "Home Lab",
        "subnet_short_ref": "home",
        "home_zone": "local",
        "release_key_ref": "artifact-signing:home:key",
        "release_key_fingerprint": "sha256:" + "f" * 64,
        "trust_relation": "local",
    }
    service.register(
        Application(
            application_id="applications",
            legacy_project_id="applications",
            publisher_ref="subnet:home",
            slug="applications",
            display={"title": "Applications", "summary": "Creation prompt", "icon": "apps-outline"},
            visibility="private",
            entrypoints=(
                {
                    "entrypoint_id": "main",
                    "presentation_ref": "scenario:applications",
                },
            ),
            publisher=publisher,
        )
    )
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(
        applications, "_admit_builder_mutation", lambda *args, **kwargs: None
    )

    operation = applications.update_application_metadata(
        "applications",
        title="Applications",
        summary="Manage installed applications and available releases.",
        categories=("System", "Management"),
        actor_ref="builder.chat",
        subnet_ref="subnet:home",
        capability="applications.develop",
        expected_revision=1,
        idempotency_key="applications-metadata-1",
    )

    assert operation["status"] == "succeeded"
    assert operation["action"] == "update_metadata"
    updated = service.store.get_application("applications")
    assert updated.revision == 2
    assert updated.display == {
        "icon": "apps-outline",
        "title": "Applications",
        "summary": "Manage installed applications and available releases.",
        "categories": ["System", "Management"],
    }


def test_builder_recovers_lost_application_metadata_response(
    monkeypatch, tmp_path: Path
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    publisher = {
        "publisher_ref": "subnet:home",
        "display_name": "Home Lab",
        "subnet_short_ref": "home",
        "home_zone": "local",
        "release_key_ref": "artifact-signing:home:key",
        "release_key_fingerprint": "sha256:" + "f" * 64,
        "trust_relation": "local",
    }
    service.register(
        Application(
            application_id="applications",
            legacy_project_id="applications",
            publisher_ref="subnet:home",
            slug="applications",
            display={"title": "Applications", "summary": "Creation prompt"},
            visibility="private",
            entrypoints=(
                {
                    "entrypoint_id": "main",
                    "presentation_ref": "scenario:applications",
                },
            ),
            publisher=publisher,
        )
    )
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(
        applications, "_admit_builder_mutation", lambda *args, **kwargs: None
    )
    intent = {
        "title": "Applications",
        "summary": "Manage installed applications and available releases.",
        "categories": ["System", "Management"],
    }

    def apply_then_lose_response():
        applications._update_application_metadata_effect(
            "applications",
            title=intent["title"],
            summary=intent["summary"],
            categories=intent["categories"],
            expected_revision=1,
        )
        raise RuntimeError("response lost")

    with pytest.raises(RuntimeError, match="response lost"):
        coordinator.execute(
            "update_metadata",
            "applications",
            actor_ref="builder.lifecycle",
            subnet_ref="subnet:home",
            capability="applications.develop",
            expected_revision=1,
            idempotency_key="applications-metadata-lost-response",
            intent=intent,
            callback=apply_then_lose_response,
        )

    operation = coordinator.list("applications")[0]
    recovered = applications.reconcile_development_operation(
        operation["operation_id"],
        actor_ref="builder.lifecycle",
        subnet_ref="subnet:home",
        capability="applications.recover",
    )

    assert recovered["status"] == "succeeded"
    assert recovered["result"]["duplicate"] is True
    assert service.store.get_application("applications").revision == 2


def test_publisher_context_exposes_only_public_signing_identity(monkeypatch, tmp_path: Path) -> None:
    key = tmp_path / "publisher.ed25519"
    key.write_bytes(b"a" * 32)
    key.chmod(0o600)
    monkeypatch.setenv("ADAOS_ARTIFACT_ATTESTATIONS_MODE", "publish")
    monkeypatch.setenv("ADAOS_ARTIFACT_SIGNING_KEY_FILE", str(key))
    monkeypatch.setenv("ADAOS_ARTIFACT_SIGNING_ISSUER", "subnet-home")
    monkeypatch.setattr(
        applications,
        "_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="home", zone_id="local")),
    )

    context = applications.publisher_context()

    assert context["publisher_ref"] == "subnet:home"
    assert context["release_key_fingerprint"].startswith("sha256:")
    assert "private" not in " ".join(context).lower()


def test_builder_application_facade_is_discoverable() -> None:
    metadata = export(
        level="std",
        query="builder create application trial publish stable",
        limit=64,
    )
    names = {item["name"] for item in metadata["tools"]}

    assert "adaos.sdk.builder.applications.create_application" in names
    assert "adaos.sdk.builder.applications.publish_prerelease" in names
    assert "adaos.sdk.builder.applications.promote_stable" in names


def test_builder_application_mutations_require_local_admitted_capability(
    monkeypatch,
) -> None:
    decisions = []
    context = SimpleNamespace(
        config=SimpleNamespace(subnet_id="home"),
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="builder")),
    )
    monkeypatch.setattr(applications, "_ctx", lambda: context)
    monkeypatch.setattr(
        applications,
        "require_skill_capability",
        lambda ctx, capability: decisions.append((ctx, capability)),
    )

    applications._admit_builder_mutation(
        "create",
        "app_test",
        subnet_ref="subnet:home",
        capability="applications.develop",
    )

    assert decisions == [(context, "applications.develop")]
    monkeypatch.setattr(
        applications,
        "_application_service",
        lambda: SimpleNamespace(
            store=SimpleNamespace(
                get_application=lambda _application_id: SimpleNamespace(
                    publisher_ref="subnet:foreign"
                )
            )
        ),
    )
    with pytest.raises(ValueError, match="local Application publisher"):
        applications._admit_builder_mutation(
            "preview",
            "app_foreign",
            subnet_ref="subnet:home",
            capability="applications.develop",
        )
    with pytest.raises(ValueError, match="local publisher identity"):
        applications._admit_builder_mutation(
            "create",
            "app_test",
            subnet_ref="subnet:foreign",
            capability="applications.develop",
        )


def test_builder_application_reconciles_lost_create_response(
    monkeypatch, tmp_path: Path
) -> None:
    service = ApplicationService(ApplicationStore(tmp_path))
    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    publisher = {
        "publisher_ref": "subnet:home",
        "display_name": "Home Lab",
        "subnet_short_ref": "home",
        "home_zone": "local",
        "release_key_ref": "artifact-signing:home:key",
        "release_key_fingerprint": "sha256:" + "f" * 64,
        "release_key_algorithm": "ed25519",
        "release_key_issuer": "home",
        "trust_relation": "local",
    }
    service.register(
        Application(
            application_id="applications",
            legacy_project_id="applications",
            publisher_ref="subnet:home",
            slug="applications",
            display={"title": "Applications", "summary": "Application manager"},
            visibility="private",
            entrypoints=(
                {
                    "entrypoint_id": "main",
                    "presentation_ref": "scenario:applications",
                },
            ),
            publisher={
                key: publisher[key]
                for key in (
                    "publisher_ref",
                    "display_name",
                    "subnet_short_ref",
                    "release_key_ref",
                    "release_key_fingerprint",
                    "home_zone",
                    "trust_relation",
                )
            },
        )
    )
    intent = {
        "title": "Applications",
        "summary": "Application manager",
        "template": "empty",
        "visibility": "private",
        "publisher_key_fingerprint": publisher["release_key_fingerprint"],
        "publisher": publisher,
    }
    try:
        coordinator.execute(
            "create",
            "applications",
            actor_ref="user:owner",
            subnet_ref="subnet:home",
            capability="applications.develop",
            expected_revision=0,
            idempotency_key="create-applications-lost-response",
            intent=intent,
            callback=lambda: (_ for _ in ()).throw(TimeoutError("response lost")),
        )
    except TimeoutError:
        pass
    monkeypatch.setattr(applications, "_application_service", lambda: service)
    monkeypatch.setattr(applications, "_coordinator", lambda: coordinator)
    monkeypatch.setattr(applications, "publisher_context", lambda: publisher)
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)

    operation = applications.reconcile_development_operation(
        coordinator.list()[0]["operation_id"],
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.recover",
    )

    assert operation["status"] == "succeeded"
    assert operation["result"]["duplicate"] is True

@pytest.mark.parametrize("failed", [False, True])
def test_local_trial_acceptance_delegates_exact_identity_to_core(monkeypatch, failed):
    from adaos.services.applications import candidate_acceptance
    from adaos.sdk.builder import workflow
    owner = object()
    calls = []
    monkeypatch.setattr(applications, "_ctx", lambda: owner)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:test")
    monkeypatch.setattr(applications, "_admit_builder_mutation", lambda *args, **kwargs: None)
    monkeypatch.setattr(workflow, "get_state", lambda *_args, **_kwargs:
        (_ for _ in ()).throw(AssertionError("mutable authoring must not be consulted")))
    def accept(ctx, application_id, **kwargs):
        calls.append((ctx, application_id, kwargs))
        if failed:
            raise ValueError("Exact selected publisher Candidate required")
        return {"ok": True, "release_digest": "sha256:selected-release"}
    monkeypatch.setattr(candidate_acceptance, "accept_selected_candidate", accept)
    if failed:
        with pytest.raises(ValueError, match="Exact selected"):
            applications.accept_local_trial("test", webspace_id="desktop",
                candidate_id="selected", candidate_digest="sha256:selected", actor_ref="user:test")
    else:
        assert applications.accept_local_trial("test", webspace_id="desktop",
            candidate_id="selected", candidate_digest="sha256:selected", actor_ref="user:test")["ok"]
    assert calls == [(owner, "test", {"webspace_id": "desktop", "candidate_id": "selected",
        "candidate_digest": "sha256:selected", "actor_ref": "user:test", "subnet_ref": "subnet:test"})]
