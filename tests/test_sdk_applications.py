from __future__ import annotations

import inspect
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.sdk import applications
from adaos.sdk.core.exporter import export
from adaos.services.applications import (
    ApplicationDevelopmentCoordinator,
    compile_setup_contract,
    register_development_report_service,
)
from adaos.services.builder import workbench as builder_workbench


class _StubService:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []

    def plan_operation(self, *args, **kwargs):
        self.calls.append(("plan_operation", args, kwargs))
        return _Record({"operation_id": "appop.1", "plan_digest": "sha256:" + "a" * 64})

    def apply_operation(self, *args, **kwargs):
        self.calls.append(("apply_operation", args, kwargs))
        return _Record({"operation_id": args[0], "status": "succeeded"})


class _Record:
    def __init__(self, payload):
        self.payload = payload

    def to_dict(self):
        return dict(self.payload)


def test_release_summary_keeps_exact_notes_and_dates_without_package_closure(monkeypatch):
    from types import SimpleNamespace
    records = [{'application_id': 'one', 'version': version, 'release_digest': version,
                'release_notes': 'Notes ' + version, 'created_at': '2026-11-04',
                'project_release': {'components': [{'component_ref': 'private:source'}]}}
               for version in ['0.1.9', '0.1.10']]
    monkeypatch.setattr(applications, '_service', lambda: SimpleNamespace(list_releases=lambda _: records))
    result = applications.list_releases('one', view='summary')
    assert [row['version'] for row in result] == ['0.1.10', '0.1.9']
    assert result[0]['release_notes'] == 'Notes 0.1.10'
    assert result[0]['created_at'] == '2026-11-04'
    assert all('project_release' not in row for row in result)
    records[0]['published_at'] = '2026-11-05T12:00:00Z'
    assert applications.list_releases('one', view='summary')[0]['version'] == '0.1.9'


def test_dashboard_projection_does_not_expand_development_history_and_keeps_target_scope(monkeypatch):
    calls=[]
    base={'application':{'application_id':'one','metadata':{},'publisher_ref':'subnet:home'},'channels':{}}
    monkeypatch.setattr(applications,'_local_subnet_ref',lambda:'subnet:home')
    def models(**kwargs):
        calls.append(('models',kwargs));return [base]
    def enrich(rows,**kwargs):
        calls.append(('enrich',kwargs));return rows
    def runtime(model,application_id,webspace_id):
        calls.append(('runtime',webspace_id))
        return {**model,'runtime_revisions':{'alpha':{'readme':'# Application help','primary_ref':'scenario:one'}}}
    def forbidden():
        raise AssertionError('Versions must not read the global development journal')
    monkeypatch.setattr(applications,'_application_models',models)
    monkeypatch.setattr(applications,'_enrich_application_models',enrich)
    monkeypatch.setattr(applications,'_with_application_runtime_facts',runtime)
    monkeypatch.setattr(applications,'_local_development_index',forbidden)
    result=applications.get_application('one',webspace_id='family-desktop',view='dashboard')
    assert result['view']=='dashboard' and result['readme']=='# Application help'
    assert calls[0][1]['summary'] is True
    assert calls[1][1]['compact'] is True and calls[1][1]['development']=={}
    assert calls[2]==('runtime','family-desktop')
    assert result['local_development']['builder'] == {'selected_object_type':'scenario','selected_object_id':'one'}


def test_dashboard_uses_the_publishers_public_catalog_and_does_not_resurrect_a_cleared_release(monkeypatch):
    digest = "sha256:" + "a" * 64
    release = {"release_digest": digest, "version": "1.0.0"}
    model = {"application": {"application_id": "one", "legacy_project_id": "project-one", "publisher_ref": "subnet:home"},
        "channels": {"stable": digest}, "installed_release": release,
        "local_development": {"source_registry": {"status": "published", "release_digest": digest,
                            "application_catalog_publication": {"application_id": "one", "release_digest": digest}}}}
    lifecycle = {"installation": {"stable_release_digest": digest, "stable_baseline_present": True}}
    monkeypatch.setattr(applications, "get_runtime_revisions", lambda *a, **k: {})
    monkeypatch.setattr(applications, "get_lifecycle", lambda *a, **k: lifecycle)
    monkeypatch.setattr(applications, "enrich_application_conditions", lambda m: m)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    observed = {"stable": {"state": "published", "release": {**release, "published_at": "2026-11-04"}},
                "prerelease": {"state": "absent"}}
    def public_channels(application):
        assert application["legacy_project_id"] == "project-one"
        return observed
    monkeypatch.setattr(applications, "_publisher_channels", public_channels)
    result = applications._with_application_runtime_facts(dict(model), "one", "desktop")
    rows = result["dashboard"]["positions"]
    assert [row["id"] for row in rows] == ["public_stable"]
    assert rows[0]["available_at"] == "2026-11-04"
    observed["stable"] = {"state": "absent"}
    result = applications._with_application_runtime_facts(dict(model), "one", "desktop")
    assert [row["id"] for row in result["dashboard"]["positions"]] == ["private_stable"]


def test_installation_summary_projects_local_beta_without_stable_installation() -> None:
    release_digest = "sha256:" + "a" * 64
    summary = applications._installation_summary(
        {
            "installed": True,
            "installation": None,
            "subscription": None,
            "installed_release": None,
            "active_release": {
                "version": "1.3.0-beta.1",
                "release_digest": release_digest,
            },
            "local_beta_active": True,
            "auto_update_enabled": False,
            "runtime_selections": [
                {
                    "webspace_id": "desktop",
                    "source": "local_trial",
                    "release_digest": release_digest,
                    "runtime_root_ref": "trial:desktop-beta",
                    "updated_at": "2026-09-20T18:42:32+00:00",
                }
            ],
        },
        webspace_id="desktop",
    )

    assert summary == {
        "schema": "adaos.application.installation_summary.v1",
        "installed": True,
        "status": "beta_active",
        "source": "local_trial",
        "version": "1.3.0-beta.1",
        "release_digest": release_digest,
        "updated_at": "2026-09-20T18:42:32+00:00",
        "webspace_id": "desktop",
        "runtime_root_ref": "trial:desktop-beta",
        "update_track": None,
        "update_policy": None,
        "auto_update_enabled": False,
        "local_beta_active": True,
    }


def test_installation_summary_prefers_selected_webspace_runtime() -> None:
    summary = applications._installation_summary(
        {
            "installed": True,
            "installation": {"status": "active", "updated_at": "stable-time"},
            "subscription": {
                "update_track": "stable",
                "update_policy": "auto_compatible",
            },
            "installed_release": {"version": "1.2.3", "release_digest": "stable"},
            "auto_update_enabled": True,
            "runtime_selections": [
                {
                    "webspace_id": "other",
                    "source": "local_trial",
                    "release_digest": "other-beta",
                },
                {
                    "webspace_id": "desktop",
                    "source": "installed",
                    "release_digest": "desktop-stable",
                },
            ],
        },
        webspace_id="desktop",
    )

    assert summary["status"] == "active"
    assert summary["source"] == "installation"
    assert summary["version"] == "1.2.3"
    assert summary["update_track"] == "stable"
    assert summary["auto_update_enabled"] is True


def test_effective_navigation_projects_installed_primary_scenario() -> None:
    release_digest = "sha256:" + "c" * 64

    navigation = applications._effective_navigation(
        {
            "application": {
                "application_id": "recipes",
                "entrypoints": [
                    {
                        "entrypoint_id": "secondary",
                        "presentation_ref": "scenario:recipes_admin",
                    },
                    {
                        "entrypoint_id": "main",
                        "presentation_ref": "scenario:recipes",
                    },
                ],
            },
            "effective_release": {"release_digest": release_digest},
        },
        webspace_id="family",
        home={"status": "ready", "installed": True},
    )

    assert navigation == {
        "schema": "adaos.application.effective_navigation.v1",
        "status": "ready",
        "reason": "installed_scenario_entrypoint",
        "target": {
            "intent": "webspace.open",
            "expected_scenario_id": "recipes",
            "webspace_id": "family",
            "space_kind": "workspace",
            "application_id": "recipes",
            "release_digest": release_digest,
        },
    }


def test_effective_navigation_uses_the_selected_beta_instead_of_the_available_stable():
    model = {'application': {'application_id': 'recipes', 'entrypoints': [
        {'entrypoint_id': 'main', 'presentation_ref': 'scenario:recipes'}]},
        'effective_release': {'release_digest': 'stable'}, 'installed_release': {'release_digest': 'stable'},
        'runtime_selections': [{'webspace_id': 'desktop', 'source': 'local_trial', 'release_digest': 'beta'}],
        'local_beta_releases': [{'release_digest': 'beta'}]}
    value = applications._effective_navigation(model, webspace_id='desktop', home={'status': 'ready', 'installed': True})
    assert value['target']['release_digest'] == 'beta'
    assert value['target']['expected_scenario_id'] == 'recipes'


def test_effective_navigation_projects_installed_modal_application(monkeypatch) -> None:
    release_digest = "sha256:" + "d" * 64
    monkeypatch.setattr(
        applications,
        "_application_launcher",
        lambda _model, presentation_ref: {
            "id": presentation_ref,
            "launchModal": "subscription_status_modal",
        },
    )

    navigation = applications._effective_navigation(
        {
            "application": {
                "application_id": "subscription_status",
                "entrypoints": [
                    {
                        "entrypoint_id": "subscriptions",
                        "presentation_ref": "subscription_status_app",
                    }
                ],
            },
            "effective_release": {"release_digest": release_digest},
        },
        webspace_id="desktop",
        home={"status": "ready", "installed": True},
    )

    assert navigation == {
        "schema": "adaos.application.effective_navigation.v1",
        "status": "ready",
        "reason": "installed_modal_entrypoint",
        "target": {
            "intent": "desktop.open_modal",
            "modal_id": "subscription_status_modal",
            "application_ref": "subscription_status_app",
            "webspace_id": "desktop",
            "application_id": "subscription_status",
            "release_digest": release_digest,
        },
    }


@pytest.mark.parametrize(
    ("webspace_id", "home", "entrypoints", "reason"),
    [
        (None, {"status": "ready", "installed": True}, [], "webspace_not_selected"),
        (
            "family",
            {"status": "unavailable", "installed": True},
            [],
            "webspace_projection_unavailable",
        ),
        (
            "family",
            {"status": "ready", "installed": False},
            [],
            "not_installed_in_webspace",
        ),
        (
            "family",
            {"status": "ready", "installed": True},
            [{"entrypoint_id": "main", "presentation_ref": "widget:recipes"}],
            "scenario_entrypoint_unavailable",
        ),
    ],
)
def test_effective_navigation_has_explicit_unavailable_semantics(
    webspace_id,
    home,
    entrypoints,
    reason,
) -> None:
    navigation = applications._effective_navigation(
        {
            "application": {
                "application_id": "recipes",
                "entrypoints": entrypoints,
            }
        },
        webspace_id=webspace_id,
        home=home,
    )

    assert navigation == {
        "schema": "adaos.application.effective_navigation.v1",
        "status": "unavailable",
        "reason": reason,
        "target": None,
    }


def test_active_release_follows_the_selected_webspace_beta() -> None:
    beta_a = "sha256:" + "a" * 64
    beta_b = "sha256:" + "b" * 64
    model = {
        "installed_release": {"version": "1.0.0", "release_digest": "stable"},
        "active_release": None,
        "local_beta_releases": [
            {"version": "1.1.0-beta.1", "release_digest": beta_a},
            {"version": "1.2.0-beta.1", "release_digest": beta_b},
        ],
        "runtime_selections": [
            {
                "webspace_id": "desktop",
                "source": "local_trial",
                "release_digest": beta_a,
            },
            {
                "webspace_id": "office",
                "source": "local_trial",
                "release_digest": beta_b,
            },
        ],
    }

    selected = applications._active_release_for_webspace(model, webspace_id="office")

    assert selected["version"] == "1.2.0-beta.1"
    assert selected["release_digest"] == beta_b


def test_application_service_uses_authority_state_in_trial(
    monkeypatch, tmp_path: Path
) -> None:
    authority = tmp_path / "authority"
    trial = tmp_path / "trial"
    observed: list[Path] = []
    service = object()
    monkeypatch.setattr(
        applications,
        "require_ctx",
        lambda _label: SimpleNamespace(
            authority_state_dir=authority,
            paths=SimpleNamespace(state_dir=lambda: trial),
        ),
    )
    monkeypatch.setattr(
        applications,
        "get_application_service",
        lambda state_dir: observed.append(state_dir) or service,
    )

    assert applications._service() is service
    assert observed == [authority.resolve()]


def test_identity_read_is_bounded_and_does_not_scan_or_create(monkeypatch):
    record = SimpleNamespace(
        application_id="example",
        publisher_ref="subnet:other",
        publisher={"display_name": "Registered publisher", "private": "not exported"},
    )
    calls = []

    def get(application_id):
        calls.append(application_id)
        if application_id == "missing":
            raise FileNotFoundError(application_id)
        return record

    monkeypatch.setattr(
        applications,
        "_service",
        lambda: SimpleNamespace(store=SimpleNamespace(get_application=get)),
    )
    monkeypatch.setattr(
        applications,
        "list_applications",
        lambda: pytest.fail("No catalog/runtime scan"),
    )
    assert applications.get_identity("example") == {
        "application_id": "example",
        "publisher_ref": "subnet:other",
        "display_name": "Registered publisher",
        "source": "application_registry",
    }
    with pytest.raises(FileNotFoundError):
        applications.get_identity("missing")
    assert calls == ["example", "missing"]


def test_development_projects_use_authority_projection_and_hide_paths(
    monkeypatch, tmp_path: Path
) -> None:
    authority = tmp_path / "authority"
    observed: dict[str, object] = {}

    class Projection:
        def __init__(self, state_dir: Path) -> None:
            observed["state_dir"] = state_dir

        def list_development_projects(self, **kwargs):
            observed["kwargs"] = kwargs
            return [
                {
                    "id": "builder",
                    "title": "Builder",
                    "description": "Development workbench",
                    "version": "0.2.171",
                    "updated_at": "2026-09-19T05:39:56Z",
                    "stage": "alpha",
                    "visibility": "unlisted",
                    "primary_ref": "scenario:builder",
                    "source_kind": "dev_project",
                    "validation_status": "valid",
                    "source_path": "D:/private/dev/projects/builder",
                    "components": {"owned": [{"ref": "scenario:builder"}]},
                }
            ]

    monkeypatch.setattr(
        applications,
        "require_ctx",
        lambda _label: SimpleNamespace(
            authority_state_dir=authority,
            paths=SimpleNamespace(state_dir=lambda: tmp_path / "trial"),
        ),
    )
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )
    monkeypatch.setattr(applications, "ApplicationRegistryProjection", Projection)

    result = applications.list_development_projects(
        profile="desktop", query="build", limit=7000
    )

    assert observed == {
        "state_dir": authority,
        "kwargs": {"profile": "desktop", "query": "build", "limit": 5000},
    }
    assert result == [
        {
            "id": "builder",
            "title": "Builder",
            "description": "Development workbench",
            "version": "0.2.171",
            "updated_at": "2026-09-19T05:39:56Z",
            "stage": "alpha",
            "visibility": "unlisted",
            "primary_ref": "scenario:builder",
            "source_kind": "dev_project",
            "validation_status": "valid",
            "status": "development",
        }
    ]


def test_current_builder_application_returns_selected_work_and_preview(
    monkeypatch, tmp_path: Path
) -> None:
    required = []

    class Workbench:
        def __init__(self, state_dir: Path) -> None:
            assert state_dir == tmp_path

        def list_builder_hosts(self):
            return [
                {
                    "builder_webspace_id": "desktop-builder",
                    "builder_title": "Builder",
                    "preview_webspace_id": "desktop-builder-preview",
                    "status": "ready",
                    "selectable": True,
                }
            ]

        def get_workspace_binding(self, source_webspace_id: str):
            assert source_webspace_id == "desktop-builder"
            return {
                "updated_at": "2026-10-02T12:00:00Z",
                "selection": {
                    "object_type": "scenario",
                    "object_id": "notebook",
                    "ref": "scenario:notebook",
                    "title": "Notebook",
                    "description": "Notes",
                },
                "preview_webspace_id": "desktop-builder-preview",
                "preview_target": {
                    "object_type": "scenario",
                    "object_id": "notebook",
                    "stage": "automation",
                    "revision": "017",
                    "follow_active": True,
                },
            }

    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", required.append
    )
    monkeypatch.setattr(builder_workbench, "BuilderWorkbenchService", Workbench)
    monkeypatch.setattr(
        applications,
        "_development_workflow_summary",
        lambda object_type, object_id: {
            "phase": "automation",
            "status": "in_progress",
            "revision": "017",
            "updated_at": "2026-10-02T12:01:00Z",
        },
    )

    result = applications.get_current_builder_application()

    assert required == ["workspace.read"]
    assert result["status"] == "ready"
    assert result["application"] == {
        "ref": "scenario:notebook",
        "object_type": "scenario",
        "object_id": "notebook",
        "title": "Notebook",
        "description": "Notes",
        "phase": "automation",
        "status": "in_progress",
        "revision": "017",
        "updated_at": "2026-10-02T12:01:00Z",
    }
    assert result["builder"]["webspace_id"] == "desktop-builder"
    assert result["preview"] == {
        "available": True,
        "reason": None,
        "intent": "webspace.open",
        "source_webspace_id": "desktop-builder",
        "webspace_id": "desktop-builder-preview",
        "object_type": "scenario",
        "object_id": "notebook",
        "stage": "automation",
        "revision": "017",
        "follow_active": True,
    }


def test_current_builder_application_refuses_to_guess_between_hosts(
    monkeypatch, tmp_path: Path
) -> None:
    class Workbench:
        def __init__(self, state_dir: Path) -> None:
            assert state_dir == tmp_path

        def list_builder_hosts(self):
            return [
                {
                    "builder_webspace_id": identifier,
                    "builder_title": identifier,
                    "status": "ready",
                    "selectable": True,
                }
                for identifier in ("builder-a", "builder-b")
            ]

    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )
    monkeypatch.setattr(builder_workbench, "BuilderWorkbenchService", Workbench)

    result = applications.get_current_builder_application()

    assert result["status"] == "ambiguous"
    assert result["reason"] == "multiple_builder_hosts"
    assert result["application"] is None
    assert [item["builder_webspace_id"] for item in result["candidates"]] == [
        "builder-a",
        "builder-b",
    ]


def test_sdk_application_mutations_forward_complete_review_context(monkeypatch) -> None:
    stub = _StubService()
    monkeypatch.setattr(applications, "_service", lambda: stub)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )

    plan = applications.plan_install(
        "app_recipes",
        release_digest="sha256:" + "b" * 64,
        expected_revision=3,
        actor_ref="skill:applications",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-4",
    )
    result = applications.apply_operation(
        "appop.1",
        plan_digest=plan["plan_digest"],
        actor_ref="skill:applications",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
        idempotency_key="install-4",
    )

    assert result["status"] == "succeeded"
    assert stub.calls[0] == (
        "plan_operation",
        ("app_recipes", "install"),
        {
            "release_digest": "sha256:" + "b" * 64,
            "expected_revision": 3,
            "actor_ref": "skill:applications",
            "subnet_ref": "subnet:sn_home",
            "capability": "applications.plan",
            "idempotency_key": "install-4",
            "data_policy": "retain",
            "access_redemption_id": None,
            "webspace_id": "desktop",
        },
    )
    assert stub.calls[1] == (
        "apply_operation",
        ("appop.1",),
        {
            "plan_digest": "sha256:" + "a" * 64,
            "idempotency_key": "install-4",
            "actor_ref": "skill:applications",
            "subnet_ref": "subnet:sn_home",
            "capability": "applications.apply",
        },
    )


def test_component_inventory_uses_the_unplaced_edition_without_dashboard_reads(tmp_path, monkeypatch):
    from adaos.services.applications import ApplicationService, ApplicationStore
    from test_application_invocation_authority import add_selected
    from test_application_registry_navigation import release, selection

    store = ApplicationStore(tmp_path)
    application, stable = add_selected(store, "recipes", presentation="recipes", supporting=("skill:timer",))
    store.set_channel(application.application_id, "stable", stable.release_digest, expected_release_digest=None)
    beta = release(application, "beta_recipes", supporting=("skill:trial_timer",), version="2.0.0-beta.1")
    store.put_release(beta)
    placed = store.save_runtime_selection(selection(beta, revision=2), expected_revision=1)
    assert store.detach_runtime_placement(placed) == "detached"
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(applications, "_service", lambda: ApplicationService(store))
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:consumer")
    model = applications.get_application("recipes", webspace_id="new-desktop")
    assert model["component_inventory"]
    assert {row["component_ref"] for row in model["component_inventory"]} == {"scenario:beta_recipes", "skill:trial_timer"}

    def forbid(*args, **kwargs):
        pytest.fail("the addressed component read expanded unrelated detail")

    monkeypatch.setattr(applications, "get_application", forbid)
    monkeypatch.setattr(applications, "_enrich_application_models", forbid)
    monkeypatch.setattr(applications, "_with_application_runtime_facts", forbid)
    monkeypatch.setattr(ApplicationStore, "list_operations", forbid)
    monkeypatch.setattr(ApplicationStore, "list_managed_applications", forbid)
    assert applications.list_application_components(" recipes ", webspace_id="new-desktop") == model["component_inventory"]


def test_component_application_owners_use_bounded_reference_index(monkeypatch) -> None:
    calls = {"references": 0}
    class Store:
        @staticmethod
        def get_application(application_id: str):
            if application_id == "missing":
                raise FileNotFoundError(application_id)
            return SimpleNamespace(
                application_id=application_id,
                display={"title": {"mail": "Mail", "triage": "Inbox Triage"}[application_id]},
            )

    class Service:
        store = Store()

        @staticmethod
        def component_references(*, component_refs):
            assert component_refs <= {"skill:gmail", "skill:unknown"}
            calls["references"] += 1
            return {
                "components": {
                    "skill:gmail": [
                        {"application_id": "triage"},
                        {"application_id": "mail"},
                        {"application_id": "triage"},
                        {"application_id": "missing"},
                    ]
                }
            }

    monkeypatch.setattr(applications, "_service", lambda: Service())

    assert applications.get_component_application_owners("skill:gmail") == [
        {"application_id": "triage", "title": "Inbox Triage"},
        {"application_id": "mail", "title": "Mail"},
    ]
    assert applications.get_component_application_owners("skill:unknown") == []
    assert applications.get_component_application_owner_index(
        ("skill:gmail", "skill:unknown")
    ) == {
        "skill:gmail": [
            {"application_id": "triage", "title": "Inbox Triage"},
            {"application_id": "mail", "title": "Mail"},
        ],
        "skill:unknown": [],
    }
    assert calls["references"] == 3


def test_prepared_component_owner_query_reads_only_matching_installations(tmp_path, monkeypatch) -> None:
    from dataclasses import replace

    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.service import ApplicationService
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application, installation, release

    store = ApplicationStore(tmp_path)
    values = {}
    for app_id, skill in (("mail_reader", "mail"), ("other_app", "push"), ("removed_app", "mail")):
        definition = application(app_id, app_id)
        store.save_application(definition, expected_revision=0)
        exact = release(definition, app_id, supporting=(f"skill:{skill}",))
        store.put_release(exact)
        value = installation(exact, status="removed" if app_id == "removed_app" else "active")
        values[app_id] = store.save_installation(value, expected_revision=0)
    navigation = ApplicationRegistryProjection(tmp_path).navigation
    navigation.rebuild(store)
    monkeypatch.setattr(applications, "_service", lambda: ApplicationService(store))
    native_installation = store.get_installation
    hydrated = []

    def observe_installation(application_id):
        hydrated.append(application_id)
        return native_installation(application_id)

    monkeypatch.setattr(store, "get_installation", observe_installation)
    monkeypatch.setattr(store, "list_installations", lambda: pytest.fail("addressed owner lookup scanned every installation"))
    navigation.begin_installation(replace(values["other_app"], revision=2, status="removed"))

    assert applications.get_component_application_owner_index(("skill:mail", "skill:unknown")) == {
        "skill:mail": [{"application_id": "mail_reader", "title": "Mail_Reader"}], "skill:unknown": [],
    }
    assert hydrated == ["mail_reader"]
    with pytest.raises(NavigationProjectionUnavailable, match="addressed_projection_pending"):
        applications.get_component_application_owners("skill:push")


def test_full_detail_observes_logical_beta_before_the_first_workspace_placement(tmp_path, monkeypatch) -> None:
    from adaos.services.applications.cbs import ApplicationCBSService

    beta = {"source": "local_trial", "release_digest": "sha256:" + "a" * 64, "revision": 4}
    model = {
        "application": {"application_id": "notes"},
        "selected_edition": beta,
        "installation": {"status": "active", "installed_release_digest": "sha256:" + "b" * 64},
        "runtime_selections": [],
    }
    monkeypatch.setattr(applications, "_application_models", lambda **_: [model])
    monkeypatch.setattr(applications, "_local_development_index", lambda **_: {})
    monkeypatch.setattr(applications, "_enrich_application_models", lambda models, **_: [dict(models[0])])
    monkeypatch.setattr(applications, "_with_application_runtime_facts", lambda value, *_: value)
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(applications, "require_ctx", lambda *_: SimpleNamespace(paths=SimpleNamespace(workspace_dir=lambda: tmp_path)))
    monkeypatch.setattr(applications, "_service", lambda: pytest.fail("the logical edition is already observed"))
    monkeypatch.setattr(
        ApplicationCBSService, "lifecycle_projection",
        lambda _service, _ref, *, runtime_selection, **_: dict(runtime_selection),
    )
    projection = applications.get_application("notes", webspace_id="new-home")
    assert projection["cbs_lifecycle"] == beta


@pytest.mark.parametrize(('admission', 'same_release', 'status'), [
    ('admitted', True, 'trial_active'), ('expiring', True, 'trial_expiring'),
    ('expired', True, 'expired'), ('recovery_required', True, 'blocked'),
    ('unavailable', True, 'not_available'), ('admitted', False, 'stale'),
])
def test_application_cbs_detail_reports_the_current_runtime_admission(tmp_path, monkeypatch, admission,
                                                              same_release, status) -> None:
    beta = {"source": "local_trial", "release_digest": "sha256:" + "a" * 64, "revision": 4}
    model = {"application": {"application_id": "notes"}, "selected_edition": beta, "runtime_selections": []}
    current = {**beta, "admission": admission, "reason": "ObservedAdmission", "selected": True}
    if not same_release:
        current["release_digest"] = "sha256:" + "b" * 64
    monkeypatch.setattr(applications, "_application_models", lambda **_: [model])
    monkeypatch.setattr(applications, "_local_development_index", lambda **_: {})
    monkeypatch.setattr(applications, "_enrich_application_models", lambda models, **_: [dict(models[0])])
    monkeypatch.setattr(applications, "_with_application_runtime_facts",
                        lambda value, *_: {**value, "lifecycle": {"runtime": current}})
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(applications, "require_ctx", lambda *_: SimpleNamespace(paths=SimpleNamespace(workspace_dir=lambda: tmp_path)))
    projection = applications.get_application("notes", webspace_id="new-home")
    activation = projection["cbs_lifecycle"]["activation"]
    assert activation["status"] == status
    assert activation["release_digest"] == beta["release_digest"]
    assert activation["reason"] == ("ObservedAdmission" if same_release else "RuntimeSelectionChanged")


def test_sdk_component_placement_plans_forward_exact_cas_context(monkeypatch) -> None:
    stub = _StubService()
    monkeypatch.setattr(applications, "_service", lambda: stub)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )

    applications.plan_relocate_component(
        "app_recipes",
        component_ref="scenario:recipes",
        target_node_id="node-office",
        expected_revision=7,
        actor_ref="skill:applications",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="relocate-7",
    )
    applications.plan_install_component(
        "app_recipes",
        component_ref="skill:recipes-worker",
        target_node_id="node-office",
        expected_revision=8,
        actor_ref="skill:applications",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="install-component-8",
    )
    applications.plan_remove_component(
        "app_recipes",
        component_ref="skill:recipes-worker",
        expected_revision=8,
        actor_ref="skill:applications",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="remove-component-8",
    )

    assert stub.calls == [
        (
            "plan_operation",
            ("app_recipes", "relocate_component"),
            {
                "component_ref": "scenario:recipes",
                "target_node_id": "node-office",
                "expected_revision": 7,
                "actor_ref": "skill:applications",
                "subnet_ref": "subnet:sn_home",
                "capability": "applications.plan",
                "idempotency_key": "relocate-7",
            },
        ),
        (
            "plan_operation",
            ("app_recipes", "install_component"),
            {
                "component_ref": "skill:recipes-worker",
                "target_node_id": "node-office",
                "expected_revision": 8,
                "actor_ref": "skill:applications",
                "subnet_ref": "subnet:sn_home",
                "capability": "applications.plan",
                "idempotency_key": "install-component-8",
            },
        ),
        (
            "plan_operation",
            ("app_recipes", "remove_component"),
            {
                "component_ref": "skill:recipes-worker",
                "expected_revision": 8,
                "actor_ref": "skill:applications",
                "subnet_ref": "subnet:sn_home",
                "capability": "applications.plan",
                "idempotency_key": "remove-component-8",
            },
        ),
    ]


def test_reviewed_update_batch_is_durable_and_resumable(
    monkeypatch, tmp_path: Path
) -> None:
    release_digest = "sha256:" + "b" * 64
    models = [
        {
            "application": {
                "application_id": "app_notes",
                "aggregate_backed": True,
                "display": {"title": "Notes"},
            },
            "installed": True,
            "installation": {"revision": 4},
            "active_release": {"version": "1.0.0"},
            "effective_release": {
                "release_digest": release_digest,
                "release": {"version": "1.1.0"},
            },
            "update_available": True,
            "attention": {"status": "update_available"},
        }
    ]
    planned = []
    applied = []
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )
    monkeypatch.setattr(
        applications,
        "list_applications",
        lambda **_kwargs: models,
    )
    monkeypatch.setattr(
        applications,
        "plan_update",
        lambda application_id, **kwargs: planned.append((application_id, kwargs))
        or {
            "operation_id": "appop.update-notes",
            "plan_digest": "sha256:" + "c" * 64,
        },
    )
    monkeypatch.setattr(
        applications,
        "apply_operation",
        lambda operation_id, **kwargs: applied.append((operation_id, kwargs))
        or {"operation_id": operation_id, "status": "succeeded"},
    )

    batch = applications.plan_available_updates(
        application_ids=None,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-all-1",
    )
    repeated = applications.plan_available_updates(
        application_ids=None,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="update-all-1",
    )

    assert repeated == batch
    assert len(planned) == 1
    assert batch["status"] == "planned"
    assert batch["operations"][0]["application_id"] == "app_notes"

    receipt = applications.apply_update_batch(
        batch["batch_id"],
        plan_digest=batch["plan_digest"],
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
        idempotency_key="apply-update-all-1",
    )
    replay = applications.apply_update_batch(
        batch["batch_id"],
        plan_digest=batch["plan_digest"],
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
        idempotency_key="apply-update-all-1",
    )

    assert receipt["status"] == "succeeded"
    assert receipt["summary"] == {
        "total": 1,
        "succeeded": 1,
        "failed": 0,
        "skipped": 0,
    }
    assert replay == receipt
    assert len(applied) == 1


def test_update_batch_derives_continuation_after_shared_dependency_rebinding(
    monkeypatch, tmp_path: Path
) -> None:
    releases = {
        "app_a": "sha256:" + "a" * 64,
        "app_b": "sha256:" + "b" * 64,
    }
    models = [
        {
            "application": {
                "application_id": application_id,
                "aggregate_backed": True,
                "display": {"title": application_id},
            },
            "installed": True,
            "installation": {"revision": 1},
            "active_release": {"version": "1.0.0"},
            "effective_release": {
                "release_digest": release_digest,
                "release": {"version": "1.1.0"},
            },
            "update_available": True,
            "attention": {},
        }
        for application_id, release_digest in releases.items()
    ]
    planned = []
    applied = []
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )
    monkeypatch.setattr(applications, "list_applications", lambda **_kwargs: models)

    def plan_update(application_id, **kwargs):
        planned.append((application_id, dict(kwargs)))
        revision = kwargs["expected_revision"]
        return {
            "operation_id": f"appop.{application_id}.r{revision}",
            "plan_digest": "sha256:" + str(revision) * 64,
        }

    def apply_operation(operation_id, **kwargs):
        applied.append((operation_id, dict(kwargs)))
        result = {}
        if operation_id == "appop.app_a.r1":
            result["shared_dependency_rebindings"] = [
                {
                    "application_id": "app_b",
                    "installed_release_digest": "sha256:" + "c" * 64,
                    "revision": 2,
                }
            ]
        return {
            "operation_id": operation_id,
            "status": "succeeded",
            "result": result,
        }

    monkeypatch.setattr(applications, "plan_update", plan_update)
    monkeypatch.setattr(applications, "apply_operation", apply_operation)
    batch = applications.plan_available_updates(
        application_ids=None,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="shared-batch-1",
    )

    receipt = applications.apply_update_batch(
        batch["batch_id"],
        plan_digest=batch["plan_digest"],
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
        idempotency_key="apply-shared-batch-1",
    )

    assert receipt["status"] == "succeeded"
    assert [item[0] for item in applied] == ["appop.app_a.r1", "appop.app_b.r2"]
    assert planned[-1][0] == "app_b"
    assert planned[-1][1]["expected_revision"] == 2
    continued = receipt["operations"][1]
    assert continued["superseded_operation_id"] == "appop.app_b.r1"
    assert continued["continuation"]["reason"] == "shared_dependency_rebinding"
    assert continued["continuation"]["authority_digest"].startswith("sha256:")


def test_update_assessment_exposes_blocked_legacy_projection(monkeypatch) -> None:
    monkeypatch.setattr(
        applications,
        "list_applications",
        lambda **_kwargs: [
            {
                "application": {
                    "application_id": "legacy_tool",
                    "aggregate_backed": False,
                    "display": {"title": "Legacy tool"},
                },
                "installed": True,
                "installation": {"revision": 1},
                "update_available": True,
                "effective_release": {"release_digest": "sha256:" + "d" * 64},
            }
        ],
    )

    assessment = applications.assess_updates()

    assert assessment["update_count"] == 1
    assert assessment["eligible_count"] == 0
    assert assessment["blocked_count"] == 1
    assert assessment["items"][0]["blocked_reason"] == "aggregate_lifecycle_required"


def test_successful_install_projects_application_to_home(monkeypatch) -> None:
    class Service:
        def apply_operation(self, *_args, **_kwargs):
            return _Record(
                {
                    "operation_id": "appop.install",
                    "application_id": "reading_list",
                    "kind": "install",
                    "status": "succeeded",
                }
            )

    projected = []
    monkeypatch.setattr(applications, "_service", Service)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )
    monkeypatch.setattr(
        applications,
        "_sync_home_installation",
        lambda application_id, **kwargs: projected.append((application_id, kwargs))
        or {"pinned": True, "webspace_id": kwargs["webspace_id"]},
    )

    result = applications.apply_operation(
        "appop.install",
        plan_digest="sha256:" + "a" * 64,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
        idempotency_key="install-reading-list",
        webspace_id="family",
    )

    assert result["home"] == {"pinned": True, "webspace_id": "family"}
    assert projected == [("reading_list", {"installed": True, "webspace_id": "family"})]


def test_home_projection_commits_pin_after_live_installed_sync_failure(monkeypatch) -> None:
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(
            apps=["scenario:applications"],
            widgets=[],
            removed_apps=[],
            removed_widgets=[],
        ),
        pinned_applications=["scenario:applications"],
        icon_order=["scenario:applications"],
    )
    writes: list[tuple[str, object]] = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            assert webspace_id == "desktop"
            return snapshot

        def set_installed_with_live_room(self, value, webspace_id):
            writes.append(("installed", list(value.apps)))
            raise RuntimeError("live room unavailable after durable overlay write")

        def set_pinned_applications_with_live_room(self, value, webspace_id):
            writes.append(("pinned", list(value)))

        def get_icon_order(self, webspace_id):
            return list(snapshot.icon_order)

        def set_icon_order_with_live_room(self, value, webspace_id):
            writes.append(("order", list(value)))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda *_args, **_kwargs: {
            "application": {
                "entrypoints": [
                    {"entrypoint_id": "main", "presentation_ref": "scenario:notebook"}
                ]
            }
        },
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications._sync_home_installation(
        "notebook", installed=True, webspace_id="desktop"
    )

    assert result["status"] == "ready_live_sync_degraded"
    assert result["warnings"] == [
        {"projection": "installed", "error": "RuntimeError"}
    ]
    assert writes == [
        ("installed", ["scenario:applications", "scenario:notebook"]),
        ("pinned", ["scenario:applications", "scenario:notebook"]),
        ("order", ["scenario:notebook", "scenario:applications"]),
    ]


def test_home_pin_changes_only_presentation_overlay(monkeypatch) -> None:
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(
            apps=["scenario:reading_list"],
            widgets=[],
            removed_apps=[],
            removed_widgets=[],
        ),
        pinned_applications=["scenario:reading_list", "scenario:notes"],
        icon_order=["scenario:notes", "scenario:reading_list"],
    )
    writes = []
    order_writes = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            assert webspace_id == "family"
            return snapshot

        def set_pinned_applications_with_live_room(self, values, webspace_id):
            writes.append((values, webspace_id))

        def get_icon_order(self, webspace_id):
            assert webspace_id == "family"
            return list(snapshot.icon_order)

        def set_icon_order_with_live_room(self, values, webspace_id):
            order_writes.append((values, webspace_id))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda application_id, **_kwargs: {
            "application": {
                "application_id": application_id,
                "entrypoints": [
                    {
                        "entrypoint_id": "main",
                        "presentation_ref": "scenario:reading_list",
                    }
                ],
            },
            "installed": True,
        },
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications.set_home_pinned(
        "reading_list", pinned=False, webspace_id="family"
    )

    assert result["pinned"] is False
    assert result["projection_reconciled"] is False
    assert writes == [(["scenario:notes"], "family")]
    assert order_writes == [(["scenario:notes"], "family")]


def test_home_pin_places_new_application_first_in_explicit_order(monkeypatch) -> None:
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(apps=["subscription_status_app"]),
        pinned_applications=["scenario:applications"],
    )
    writes = []
    order_writes = []

    class Desktop:
        def get_installed(self, webspace_id):
            assert webspace_id == "desktop"
            return snapshot.installed

        def get_pinned_applications(self, webspace_id):
            assert webspace_id == "desktop"
            return list(snapshot.pinned_applications)

        def get_icon_order(self, webspace_id):
            assert webspace_id == "desktop"
            return ["scenario:applications", "scenario:web_desktop"]

        def set_pinned_applications_with_live_room(self, values, webspace_id):
            writes.append((values, webspace_id))

        def set_icon_order_with_live_room(self, values, webspace_id):
            order_writes.append((values, webspace_id))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda application_id, **_kwargs: {
            "application": {
                "application_id": application_id,
                "entrypoints": [
                    {
                        "entrypoint_id": "subscriptions",
                        "presentation_ref": "subscription_status_app",
                    }
                ],
            },
            "installed": True,
        },
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications.set_home_pinned(
        "subscription_status", pinned=True, webspace_id="desktop"
    )

    assert result["pinned"] is True
    assert writes == [
        (["scenario:applications", "subscription_status_app"], "desktop")
    ]
    assert order_writes == [
        (
            [
                "subscription_status_app",
                "scenario:applications",
                "scenario:web_desktop",
            ],
            "desktop",
        )
    ]


def test_home_pin_materializes_missing_desktop_projection_for_subnet_install(
    monkeypatch,
) -> None:
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(
            apps=["scenario:notes"],
            widgets=["notes-summary"],
            removed_apps=["scenario:reading_list"],
            removed_widgets=["retired-widget"],
        ),
        pinned_applications=["scenario:notes"],
    )
    toggle_writes = []
    pinned_writes = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            assert webspace_id == "family"
            return snapshot

        def toggle_install_with_live_room(self, item_type, target_id, webspace_id):
            toggle_writes.append((item_type, target_id, webspace_id))

        def set_pinned_applications_with_live_room(self, values, webspace_id):
            pinned_writes.append((values, webspace_id))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda application_id, **_kwargs: {
            "application": {
                "application_id": application_id,
                "entrypoints": [
                    {
                        "entrypoint_id": "main",
                        "presentation_ref": "scenario:reading_list",
                    }
                ],
            },
            "installed": True,
        },
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications.set_home_pinned(
        "reading_list", pinned=True, webspace_id="family"
    )

    assert result["pinned"] is True
    assert result["projection_reconciled"] is True
    assert toggle_writes == [("app", "scenario:reading_list", "family")]
    assert pinned_writes == []


def test_home_targets_exclude_development_desktops_and_report_current_pins(
    monkeypatch,
) -> None:
    rows = [
        SimpleNamespace(
            workspace_id="desktop",
            title="Personal",
            effective_kind="workspace",
            is_dev=False,
            has_installed_overlay=True,
            installed_overlay={"apps": ["scenario:reading_list"]},
            has_pinned_applications_overlay=True,
            pinned_applications_overlay=["scenario:reading_list"],
        ),
        SimpleNamespace(
            workspace_id="builder-dev",
            title="Builder",
            effective_kind="workspace",
            is_dev=True,
            has_installed_overlay=False,
            has_pinned_applications_overlay=False,
        ),
        SimpleNamespace(
            workspace_id="$runtime.webspace_id",
            title="$runtime.webspace_id",
            effective_kind="workspace",
            is_dev=False,
            has_installed_overlay=False,
            has_pinned_applications_overlay=False,
        ),
    ]

    class Desktop:
        def get_snapshot(self, webspace_id):
            raise AssertionError("Home target reads must not materialize desktop YDocs")

    monkeypatch.setattr(applications.workspace_index, "list_workspaces", lambda: rows)
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)
    monkeypatch.setattr(
        applications,
        "get_application",
        lambda application_id, **_kwargs: {
            "application": {
                "application_id": application_id,
                "entrypoints": [
                    {
                        "entrypoint_id": "main",
                        "presentation_ref": "scenario:reading_list",
                    }
                ],
            },
            "installed": True,
        },
    )

    result = applications.list_home_targets("reading_list")

    assert result["pinned_webspace_ids"] == ["desktop"]
    assert result["targets"] == [
        {
            "id": "desktop",
            "webspace_id": "desktop",
            "title": "Personal",
            "kind": "workspace",
            "installed": True,
            "pinned": True,
        }
    ]


def test_home_pin_batch_replaces_complete_desktop_selection(monkeypatch) -> None:
    targets = {
        "schema": "adaos.application.home_targets.v1",
        "application_id": "reading_list",
        "pinned_webspace_ids": ["desktop"],
        "targets": [
            {"webspace_id": "desktop", "pinned": True, "installed": True},
            {"webspace_id": "family", "pinned": False, "installed": True},
            {"webspace_id": "untouched", "pinned": False, "installed": True},
        ],
    }
    snapshots = {
        key: SimpleNamespace(
            installed=SimpleNamespace(apps=["scenario:reading_list"]),
            pinned_applications=["scenario:reading_list"] if key == "desktop" else [],
        )
        for key in ("desktop", "family")
    }
    writes = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            return snapshots[webspace_id]

    monkeypatch.setattr(applications, "list_home_targets", lambda _application_id: targets)
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)
    monkeypatch.setattr(
        applications,
        "set_home_pinned",
        lambda application_id, *, pinned, webspace_id: writes.append(
            (application_id, pinned, webspace_id)
        )
        or {"webspace_id": webspace_id, "pinned": pinned},
    )

    result = applications.set_home_pinned_many(
        "reading_list", webspace_ids=["family"]
    )

    assert writes == [
        ("reading_list", False, "desktop"),
        ("reading_list", True, "family"),
    ]
    assert result["pinned_webspace_ids"] == ["family"]
    assert result["status"] == "ready"


def test_home_reorder_preserves_complete_authoritative_projection(monkeypatch) -> None:
    snapshot = SimpleNamespace(
        pinned_applications=[
            "scenario:applications",
            "scenario:reading_list",
            "scenario:chat",
        ],
        icon_order=[
            "scenario:applications",
            "scenario:reading_list",
            "scenario:chat",
        ],
    )
    writes = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            assert webspace_id == "family"
            return snapshot

        def set_icon_order_with_live_room(self, values, webspace_id):
            writes.append((values, webspace_id))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda application_id, **_kwargs: {
            "application": {
                "application_id": application_id,
                "entrypoints": [
                    {
                        "entrypoint_id": "main",
                        "presentation_ref": "scenario:reading_list",
                    }
                ],
            },
            "installed": True,
        },
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications.reorder_home_application(
        "reading_list", to_index=0, webspace_id="family"
    )

    assert result["home_order"] == 0
    assert result["pinned_applications"] == [
        "scenario:applications",
        "scenario:reading_list",
        "scenario:chat",
    ]
    assert result["icon_order"] == [
        "scenario:reading_list",
        "scenario:applications",
        "scenario:chat",
    ]
    assert writes == [
        (
            [
                "scenario:reading_list",
                "scenario:applications",
                "scenario:chat",
            ],
            "family",
        )
    ]


def test_home_reorder_accepts_installed_legacy_presentation_ref(monkeypatch) -> None:
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(apps=["legacy_metrics_app"]),
        pinned_applications=["notes_app", "legacy_metrics_app", "chat_app"],
        icon_order=["notes_app", "legacy_metrics_app", "chat_app"],
    )
    writes = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            return snapshot

        def set_icon_order_with_live_room(self, values, webspace_id):
            writes.append((values, webspace_id))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            FileNotFoundError("legacy launcher")
        ),
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications.reorder_home_application(
        "legacy_metrics_app", to_index=0, webspace_id="desktop"
    )

    assert result["application_ref"] == "legacy_metrics_app"
    assert writes == [(["legacy_metrics_app", "notes_app", "chat_app"], "desktop")]


def test_home_pin_accepts_installed_legacy_presentation_ref(monkeypatch) -> None:
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(apps=["legacy_metrics_app", "notes_app"]),
        pinned_applications=["notes_app", "legacy_metrics_app"],
    )
    writes = []

    class Desktop:
        def get_snapshot(self, webspace_id):
            return snapshot

        def set_pinned_applications_with_live_room(self, values, webspace_id):
            writes.append((values, webspace_id))

    monkeypatch.setattr(
        applications,
        "get_application",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            FileNotFoundError("legacy launcher")
        ),
    )
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    result = applications.set_home_pinned(
        "legacy_metrics_app", pinned=False, webspace_id="desktop"
    )

    assert result["application_ref"] == "legacy_metrics_app"
    assert result["pinned"] is False
    assert writes == [(["notes_app"], "desktop")]


def test_application_list_reads_durable_home_and_placement_inventory_once(
    monkeypatch,
) -> None:
    models = [
        {
            "application": {
                "application_id": application_id,
                "visibility": "private",
                "entrypoints": [
                    {
                        "entrypoint_id": "main",
                        "presentation_ref": f"scenario:{application_id}",
                    }
                ],
            },
            "installed": True,
            "channels": {},
        }
        for application_id in ("notes", "reading_list")
    ]
    models[0]["active_release"] = {
        "project_release": {"catalog": {"icon": "document-text-outline"}}
    }
    snapshot = SimpleNamespace(
        installed=SimpleNamespace(apps=["scenario:notes", "scenario:reading_list"]),
        pinned_applications=["scenario:notes"],
    )
    home_reads: list[str] = []
    placement_reads: list[tuple[str, ...]] = []

    class Desktop:
        def get_installed(self, webspace_id):
            home_reads.append(f"installed:{webspace_id}")
            return snapshot.installed

        def get_pinned_applications(self, webspace_id):
            home_reads.append(f"pinned:{webspace_id}")
            return snapshot.pinned_applications

        def get_snapshot(self, _webspace_id):
            raise AssertionError("Application reads must not materialize the live YDoc")

    monkeypatch.setattr(applications, "_application_models", lambda **_kwargs: models)
    monkeypatch.setattr(applications, "_local_development_index", dict)
    monkeypatch.setattr(applications, "WebDesktopService", Desktop)
    monkeypatch.setattr(
        applications,
        "_execution_placement_index",
        lambda application_ids: placement_reads.append(tuple(application_ids)) or {},
    )

    listed = applications.list_applications(webspace_id="desktop")

    assert home_reads == ["installed:desktop", "pinned:desktop"]
    assert placement_reads == [("notes", "reading_list")]
    assert [item["home"]["pinned"] for item in listed] == [True, False]
    assert [item["icon"] for item in listed] == [
        "document-text-outline",
        "apps-outline",
    ]


def test_execution_placement_ignores_disabled_components_for_readiness() -> None:
    desired = SimpleNamespace(
        deployment_id="application-deployment:builder",
        project_ref="project:builder",
        status="planned",
        revision=1,
        updated_at="2026-09-26T10:00:00+00:00",
        placements=(
            SimpleNamespace(
                component_ref="scenario:builder",
                mode="singleton",
                selected_node_ids=(),
                min_instances=1,
                max_instances=1,
            ),
            SimpleNamespace(
                component_ref="skill:voice",
                mode="disabled",
                selected_node_ids=(),
                min_instances=0,
                max_instances=None,
            ),
        ),
    )
    activations = (
        SimpleNamespace(
            component_ref="scenario:builder",
            node_id="node-1",
            status="active",
            generation=1,
            updated_at="2026-09-26T10:00:01+00:00",
        ),
    )

    placement = applications._execution_placement_payload(
        desired, activations, partial=False
    )

    assert placement["declared_component_count"] == 2
    assert placement["desired_component_count"] == 1
    assert placement["observed_ready_component_count"] == 1
    assert placement["observed_active_count"] == 1


def test_execution_placement_readiness_counts_components_not_raw_instances() -> None:
    desired = SimpleNamespace(
        deployment_id="application-deployment:replicated",
        project_ref="project:replicated",
        status="planned",
        revision=1,
        updated_at="2026-09-26T10:00:00+00:00",
        placements=(
            SimpleNamespace(
                component_ref="skill:replicated",
                mode="per_endpoint",
                selected_node_ids=(),
                min_instances=2,
                max_instances=3,
            ),
            SimpleNamespace(
                component_ref="skill:missing",
                mode="singleton",
                selected_node_ids=(),
                min_instances=1,
                max_instances=1,
            ),
        ),
    )
    activations = tuple(
        SimpleNamespace(
            component_ref="skill:replicated",
            node_id=f"node-{index}",
            status="active",
            generation=1,
            updated_at="2026-09-26T10:00:01+00:00",
        )
        for index in (1, 2)
    )

    placement = applications._execution_placement_payload(
        desired, activations, partial=False
    )

    assert placement["desired_component_count"] == 2
    assert placement["observed_active_count"] == 2
    assert placement["observed_ready_component_count"] == 1


def test_execution_placement_readiness_requires_a_selected_node():
    from adaos.domain.project_deployment import ComponentActivation, ComponentPlacementPolicy, ProjectDeployment

    release_digest = "sha256:" + "a" * 64
    package_digest = "sha256:" + "b" * 64
    desired = ProjectDeployment("application-deployment:mail", "project:mail", release_digest, "home", 2,
        (ComponentPlacementPolicy("skill:mail", "selected_nodes", selected_node_ids=("node-next",)),))
    old_node = ComponentActivation("previous-mail", desired.deployment_id, "skill:mail", "node-old",
                                   release_digest, package_digest, 1, "active")
    placement = applications._execution_placement_payload(desired, (old_node,), partial=False)
    assert placement["observed_active_count"] == 1
    assert placement["observed_ready_component_count"] == 0


def test_execution_placement_withholds_mixed_desired_and_activation_revisions(tmp_path, monkeypatch):
    from dataclasses import replace

    from adaos.domain.project_deployment import ComponentActivation, ComponentPlacementPolicy, ProjectDeployment
    from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
    from adaos.services.project_deployment.store import ProjectDeploymentStore

    release_digest = "sha256:" + "a" * 64
    package_digest = "sha256:" + "b" * 64
    target = ComponentPlacementPolicy("skill:mail", "selected_nodes", selected_node_ids=("node-old",))
    initial = ProjectDeployment("application-deployment:mail", "project:mail", release_digest, "home", 1, (target,))
    updated = replace(initial, revision=2, placements=(replace(target, selected_node_ids=("node-next",)),))
    store = ProjectDeploymentStore(state_dir=tmp_path)
    store.save_deployment(initial, expected_revision=0, actor_ref="user:owner", reason="initial placement")
    old = ComponentActivation("previous-mail", initial.deployment_id, "skill:mail", "node-old",
                              release_digest, package_digest, 1, "active")
    store.put_activation(old)
    ActivationObservationIndex(store).rebuild(only_if_needed=True)
    observe = ProjectDeploymentStore.observe_activations

    def update_before_observation(native, *args, **kwargs):
        native.save_deployment(updated, expected_revision=1, actor_ref="user:owner", reason="placement owner changed")
        native.put_activation(replace(old, activation_id="next-mail", node_id="node-next", generation=2))
        return observe(native, *args, **kwargs)

    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    with monkeypatch.context() as held:
        held.setattr(ProjectDeploymentStore, "observe_activations", update_before_observation)
        partial = applications._execution_placement_index(["mail"])["mail"]
    assert partial["revision"] == 2 and partial["status"] == "unavailable" and partial["partial"]
    assert partial["desired"][0]["selected_node_ids"] == ["node-next"]
    assert partial["observed"] == []

    current = applications._execution_placement_index(["mail"])["mail"]
    assert current["revision"] == 2 and not current["partial"]
    assert {row["node_id"] for row in current["observed"]} == {"node-old", "node-next"}
    assert current["observed_ready_component_count"] == 1


def test_application_show_enriches_only_the_requested_model(monkeypatch) -> None:
    models = [
        {
            "application": {"application_id": application_id},
            "installed": True,
            "channels": {},
        }
        for application_id in ("notes", "reading_list", "builder")
    ]
    enriched: list[list[str]] = []

    def enrich(selected, **_kwargs):
        enriched.append([item["application"]["application_id"] for item in selected])
        return selected

    monkeypatch.setattr(applications, "_application_models", lambda **_kwargs: models)
    monkeypatch.setattr(applications, "_local_development_index", dict)
    monkeypatch.setattr(applications, "_enrich_application_models", enrich)

    shown = applications.get_application("reading_list", webspace_id="desktop")

    assert shown["application"]["application_id"] == "reading_list"
    assert enriched == [["reading_list"]]


def test_sdk_application_access_helpers_forward_review_context(monkeypatch) -> None:
    calls = []

    class Access:
        def grant_access(self, *args, **kwargs):
            calls.append(("grant_access", args, kwargs))
            return _Record({"grant_id": "appgrant.1"})

        def revoke_access(self, *args, **kwargs):
            calls.append(("revoke_access", args, kwargs))
            return _Record({"grant_id": args[0], "status": "revoked"})

        def decide(self, *args, **kwargs):
            calls.append(("decide", args, kwargs))
            return _Record({"decision": "allow"})

    access = Access()
    monkeypatch.setattr(
        applications, "_service", lambda: SimpleNamespace(store=SimpleNamespace())
    )
    monkeypatch.setattr(
        applications, "ApplicationAccessService", lambda _service: access
    )
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )

    assert applications.grant_application_access(
        "app_demo",
        release_digest="sha256:" + "a" * 64,
        subject_ref="user:masha",
        application_roles=("editor",),
        issuer_ref="",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
        idempotency_key="grant-masha-editor",
        permission_ceiling=("workspace.read",),
    ) == {"grant_id": "appgrant.1"}
    assert applications.decide_application_access(
        "app_demo",
        release_digest="sha256:" + "a" * 64,
        subject_ref="user:masha",
        permission_id="workspace.read",
        app_capability="app.view",
        component_capabilities=("workspace.read",),
        actor_chain={"component_ref": "scenario:demo"},
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.plan",
        idempotency_key="decide-masha-read",
    ) == {"decision": "allow"}
    assert applications.revoke_application_access(
        "appgrant.1",
        issuer_ref="",
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.apply",
    ) == {"grant_id": "appgrant.1", "status": "revoked"}

    assert calls[0] == (
        "grant_access",
        ("app_demo",),
        {
            "release_digest": "sha256:" + "a" * 64,
            "subject_ref": "user:masha",
            "application_roles": ("editor",),
            "permission_ceiling": ("workspace.read",),
            "explicit_denies": (),
            "constraints": None,
            "expires_at": None,
            "issuer_ref": "user:owner",
            "idempotency_key": "grant-masha-editor",
        },
    )
    assert calls[1][0] == "decide"
    assert calls[1][2]["actor_chain"] == {
        "actor_ref": "user:owner",
        "subnet_ref": "subnet:sn_home",
        "capability": "applications.plan",
        "component_ref": "scenario:demo",
    }
    assert calls[2] == (
        "revoke_access",
        ("appgrant.1",),
        {"issuer_ref": "user:owner", "expected_revision": 1},
    )


def test_sdk_application_surface_has_no_raw_path_or_process_parameters() -> None:
    forbidden = {
        "path",
        "filesystem_path",
        "command",
        "process",
        "git_credentials",
        "registry_path",
    }
    for name in applications.__all__:
        function = getattr(applications, name)
        assert forbidden.isdisjoint(inspect.signature(function).parameters), name


def test_application_sdk_is_discoverable_for_builder_context() -> None:
    metadata = export(level="std", query="application install prerelease", limit=40)
    names = {item["name"] for item in metadata["tools"]}

    assert "adaos.sdk.applications.plan_install" in names
    assert "adaos.sdk.applications.plan_update_track" in names
    assert "adaos.sdk.applications.resolve_trial_link" in names


def test_application_reads_project_only_existing_local_developments(
    monkeypatch, tmp_path: Path
) -> None:
    context = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: tmp_path,
            dev_dir=lambda: tmp_path / "dev",
        ),
        config=SimpleNamespace(subnet_id_value="sn_home"),
    )
    monkeypatch.setattr(applications, "require_ctx", lambda _reason: context)

    coordinator = ApplicationDevelopmentCoordinator(tmp_path)
    coordinator.execute(
        "create",
        "applications",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.develop",
        expected_revision=0,
        idempotency_key="create-applications",
        intent={"template": "empty", "source_webspace_id": "desktop"},
        callback=lambda: {"ok": True},
    )
    coordinator.execute(
        "create",
        "foreign",
        actor_ref="user:guest",
        subnet_ref="subnet:foreign",
        capability="applications.develop",
        expected_revision=0,
        idempotency_key="create-foreign",
        intent={"template": "empty"},
        callback=lambda: {"ok": True},
    )

    class Service:
        def list_models(self, **_kwargs):
            return [
                {
                    "application": {
                        "application_id": "applications",
                        "visibility": "private",
                        "entrypoints": [
                            {
                                "entrypoint_id": "main",
                                "presentation_ref": "scenario:applications",
                            }
                        ],
                    },
                    "installed": True,
                    "channels": {},
                },
                {
                    "application": {
                        "application_id": "foreign",
                        "visibility": "public",
                        "entrypoints": [
                            {
                                "entrypoint_id": "main",
                                "presentation_ref": "scenario:foreign",
                            }
                        ],
                    },
                    "installed": False,
                    "channels": {"stable": "sha256:" + "a" * 64},
                },
                {
                    "application": {
                        "application_id": "local-beta",
                        "visibility": "private",
                        "entrypoints": [
                            {
                                "entrypoint_id": "main",
                                "presentation_ref": "scenario:local-beta",
                            }
                        ],
                    },
                    "installed": False,
                    "local_beta_active": True,
                    "channels": {},
                },
            ]

    monkeypatch.setattr(applications, "_service", lambda: Service())
    monkeypatch.setattr(
        applications,
        "_development_workflow_summary",
        lambda object_type, object_id: {
            "phase": "prototype",
            "status": "working",
            "revision": "010",
            "stable": False,
            "accepted": False,
            "publication_status": "not_started",
            "prototype_evidence": None,
            "automation_evidence": {"status": "working"},
            "trial": {
                "status": "idle",
                "accepted": False,
                "navigation_target": None,
                "evidence_present": False,
            },
            "publication": {
                "status": "not_started",
                "evidence_present": False,
            },
            "updated_at": None,
        }
        if (object_type, object_id) == ("scenario", "applications")
        else None,
    )

    developed = applications.list_applications(developed_only=True)
    catalog = applications.list_applications(catalog_only=True)
    available = applications.list_applications(available_only=True)

    assert [item["application"]["application_id"] for item in developed] == [
        "applications"
    ]
    assert developed[0]["local_development"] == {
        "exists": True,
        "status": "working",
        "latest_action": "create",
        "updated_at": developed[0]["local_development"]["updated_at"],
        "operation_count": 1,
        "transport_status": "succeeded",
        "phase": "prototype",
        "revision": "010",
        "stable": False,
        "accepted": False,
        "builder": {
            "selected_object_type": "scenario",
            "selected_object_id": "applications",
            "source_webspace_id": "desktop",
            "preview_webspace_id": "desktop-dev",
        },
        "publication_status": "not_started",
        "prototype_evidence": None,
        "automation_evidence": {"status": "working"},
        "trial": {
            "status": "idle",
            "accepted": False,
            "navigation_target": None,
            "evidence_present": False,
        },
        "publication": {
            "status": "not_started",
            "evidence_present": False,
        },
    }
    assert [item["application"]["application_id"] for item in catalog] == ["foreign"]
    assert catalog[0]["local_development"] is None
    assert [item["application"]["application_id"] for item in available] == [
        "applications",
        "foreign",
        "local-beta",
    ]
    assert applications.list_applications(
        developed_only=True,
        view="summary",
        query="APPLICA",
        offset=0,
        limit=1,
    )[0]["application"]["application_id"] == "applications"


def test_application_read_survives_missing_development_project(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.sdk.developer import compositions

    context = SimpleNamespace(
        paths=SimpleNamespace(
            state_dir=lambda: tmp_path,
            dev_dir=lambda: tmp_path / "dev",
        ),
        config=SimpleNamespace(subnet_id_value="sn_home"),
    )
    monkeypatch.setattr(applications, "require_ctx", lambda _reason: context)
    monkeypatch.setattr(compositions, "require_ctx", lambda _reason: context)

    ApplicationDevelopmentCoordinator(tmp_path).execute(
        "create",
        "stale-app",
        actor_ref="user:owner",
        subnet_ref="subnet:sn_home",
        capability="applications.develop",
        expected_revision=0,
        idempotency_key="create-stale-app",
        intent={"source_webspace_id": "desktop"},
        callback=lambda: {"ok": True},
    )

    class Service:
        def list_models(self, **_kwargs):
            return [
                {
                    "application": {
                        "application_id": "stale-app",
                        "legacy_project_id": "missing-project",
                        "visibility": "private",
                        "entrypoints": [
                            {
                                "entrypoint_id": "main",
                                "presentation_ref": "scenario:stale-app",
                            }
                        ],
                    },
                    "installed": False,
                    "channels": {},
                }
            ]

    monkeypatch.setattr(applications, "_service", lambda: Service())
    monkeypatch.setattr(applications, "_development_workflow_summary", lambda *_: None)

    models = applications.list_applications()

    assert len(models) == 1
    assert models[0]["local_development"]["deletion"] == {
        "project_id": "missing-project",
        "allowed": False,
        "reason": "development_project_unavailable",
    }
    assert models[0]["local_development"]["exists"] is False
    assert models[0]["local_development"]["status"] == "source_unavailable"
    assert applications.list_applications(developed_only=True) == []


def test_application_list_can_skip_development_enrichment(monkeypatch) -> None:
    class Service:
        def list_models(self, **_kwargs):
            return [
                {
                    "application": {
                        "application_id": "notes",
                        "visibility": "private",
                        "entrypoints": [],
                    },
                    "installed": True,
                    "channels": {},
                }
            ]

    monkeypatch.setattr(applications, "_service", lambda: Service())
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(
        applications, "_workspace_project_read_models", lambda models: []
    )
    monkeypatch.setattr(
        applications,
        "_local_development_index",
        lambda: (_ for _ in ()).throw(
            AssertionError("development index must be skipped")
        ),
    )

    models = applications.list_applications(include_development=False)

    assert models[0]["application"]["application_id"] == "notes"
    assert models[0]["local_development"] is None


def test_compact_application_home_snapshot_skips_live_ydoc(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []

    class Desktop:
        def get_installed(self, webspace_id):
            calls.append(("installed", webspace_id))
            return applications.WebDesktopInstalled(
                apps=["scenario:notes"],
                widgets=[],
            )

        def get_pinned_applications(self, webspace_id):
            calls.append(("pinned", webspace_id))
            return ["scenario:notes"]

        def get_snapshot(self, _webspace_id):
            raise AssertionError("compact catalog must not read the live YDoc")

    monkeypatch.setattr(applications, "WebDesktopService", Desktop)

    snapshot = applications._durable_home_snapshot("desktop")

    assert snapshot.installed.apps == ["scenario:notes"]
    assert snapshot.pinned_applications == ["scenario:notes"]
    assert calls == [("installed", "desktop"), ("pinned", "desktop")]


def test_compact_catalog_output_keeps_list_identity_without_detail_closure() -> None:
    digest = "sha256:" + "a" * 64
    compact = applications._compact_catalog_output(
        {
            "application": {
                "schema": "adaos.application.v1",
                "application_id": "notes",
                "revision": 3,
                "display": {
                    "title": "Notes",
                    "summary": "Short summary",
                    "categories": ["productivity"],
                },
                "publisher": {
                    "display_name": "Local publisher",
                    "release_key_ref": "must-not-leak-into-catalog-row",
                },
                "permission_profile": {"required": ["workspace.read"]},
            },
            "icon": "document-outline",
            "active_release": {
                "schema": "adaos.application.release_summary.v1",
                "application_id": "notes",
                "version": "1.0.0",
                "release_digest": digest,
                "project_release": {"components": [{"ref": "skill:notes"}]},
            },
            "installed_release": None,
            "marketplace_release": None,
            "prerelease_release": None,
            "conditions": [{"type": "ready"}],
            "runtime_selections": [{"release_digest": digest}],
            "execution_placement": {"status": "active"},
            "attention": {"status": "current"},
        }
    )

    assert compact["application"] == {
        "schema": "adaos.application.v1",
        "application_id": "notes",
        "revision": 3,
        "display": {
            "title": "Notes",
            "summary": "Short summary",
            "categories": ["productivity"],
        },
        "publisher": {"display_name": "Local publisher"},
        "icon": "document-outline",
    }
    assert compact["active_release"] == {
        "schema": "adaos.application.release_summary.v1",
        "application_id": "notes",
        "version": "1.0.0",
        "release_digest": digest,
    }
    assert "conditions" not in compact
    assert "runtime_selections" not in compact
    assert "execution_placement" not in compact


def test_application_list_hides_projects_unless_requested_or_owner_scoped(
    monkeypatch,
) -> None:
    models = [
        {
            "application": {
                "application_id": "research_workbench",
                "kind": "application",
            }
        },
        {
            "application": {
                "application_id": "research_project_tlp",
                "kind": "project",
                "owner_application_id": "research_workbench",
            }
        },
        {
            "application": {
                "application_id": "other_project",
                "kind": "project",
                "owner_application_id": "other_workbench",
            }
        },
    ]
    monkeypatch.setattr(applications, "_application_models", lambda **_kwargs: models)
    monkeypatch.setattr(applications, "_local_development_index", dict)
    monkeypatch.setattr(
        applications,
        "_enrich_application_models",
        lambda values, **_kwargs: list(values),
    )

    assert [
        item["application"]["application_id"]
        for item in applications.list_applications()
    ] == ["research_workbench"]
    assert {
        item["application"]["application_id"]
        for item in applications.list_applications(include_projects=True)
    } == {"research_workbench", "research_project_tlp", "other_project"}
    assert [
        item["application"]["application_id"]
        for item in applications.list_applications(
            owner_application_id="research_workbench"
        )
    ] == ["research_project_tlp"]


def test_application_list_includes_read_only_workspace_project_projection(
    monkeypatch, tmp_path: Path
) -> None:
    context = SimpleNamespace(
        paths=SimpleNamespace(state_dir=lambda: tmp_path),
        config=SimpleNamespace(subnet_id_value="sn_home"),
    )
    monkeypatch.setattr(applications, "require_ctx", lambda _reason: context)
    monkeypatch.setattr(applications, "_local_development_index", dict)

    class Service:
        def list_models(self, **_kwargs):
            return []

    class Projection:
        def __init__(self, _state_dir):
            self.navigation = SimpleNamespace(catalog_candidates=lambda **_: None)

        def list_workspace_projects(self, **_kwargs):
            return [
                {
                    "id": "legacy_notes",
                    "version": "1.2.3",
                    "title": "Legacy Notes",
                    "description": "Indexed from the Workspace project manifest.",
                    "icon": "book-outline",
                    "visibility": "listed",
                    "categories": ["productivity"],
                    "entrypoints": [
                        {
                            "id": "main",
                            "presentation": "scenario:legacy_notes",
                        }
                    ],
                    "permission_profile": {"required": [{"id": "notes.read"}]},
                    "manifest_digest": "sha256:" + "a" * 64,
                    "components": {
                        "owned": [
                            {
                                "ref": "scenario:legacy_notes",
                                "role": "primary",
                            }
                        ],
                        "dependencies": [{"ref": "skill:notes_store"}],
                    },
                }
            ]

    monkeypatch.setattr(applications, "_service", lambda: Service())
    monkeypatch.setattr(applications, "ApplicationRegistryProjection", Projection)

    listed = applications.list_applications(available_only=True)

    assert len(listed) == 1
    assert listed[0]["application"]["application_id"] == "legacy_notes"
    assert listed[0]["application"]["aggregate_backed"] is False
    assert listed[0]["application"]["kind"] == "application"
    assert listed[0]["installed"] is True
    assert listed[0]["icon"] == "book-outline"
    assert listed[0]["installed_release"]["version"] == "1.2.3"
    assert listed[0]["application"]["distribution"]["visibility"] == "private"
    assert listed[0]["application"]["marketplace_listing"] == {
        "schema": "adaos.application.marketplace_listing.v1",
        "status": "listed",
        "listed": True,
    }
    assert listed[0]["component_inventory"] == [
        {
            "component_ref": "scenario:legacy_notes",
            "kind": "scenario",
            "component_id": "legacy_notes",
            "ownership": "owned",
            "version": None,
            "digest": None,
            "source": "active_release",
            "placement_mode": None,
            "placement_status": "not_placed",
            "installed": True,
            "installable": False,
            "relocatable": False,
            "desired_node_ids": [],
            "observed_node_ids": [],
            "runtime_status": "not_observed",
            "deployment_revision": None,
            "removable": False,
        },
        {
            "component_ref": "skill:notes_store",
            "kind": "skill",
            "component_id": "notes_store",
            "ownership": "dependency",
            "version": None,
            "digest": None,
            "source": "active_release",
            "placement_mode": None,
            "placement_status": "not_placed",
            "installed": True,
            "installable": False,
            "relocatable": False,
            "desired_node_ids": [],
            "observed_node_ids": [],
            "runtime_status": "not_observed",
            "deployment_revision": None,
            "removable": False,
        },
    ]


def test_application_placements_compare_desired_and_observed_nodes(monkeypatch) -> None:
    monkeypatch.setattr(
        applications,
        "_application_placement_target",
        lambda application_id, webspace_id=None: {
            "application": {"application_id": application_id},
            "execution_placement": {
                "deployment_id": "application-deployment:reading-list",
                "revision": 8,
                "desired": [
                    {
                        "component_ref": "scenario:reading-list",
                        "mode": "selected",
                        "selected_node_ids": ["node-home", "node-tablet"],
                    },
                    {
                        "component_ref": "skill:book-store",
                        "mode": "any",
                        "selected_node_ids": [],
                    },
                ],
                "observed": [
                    {
                        "component_ref": "scenario:reading-list",
                        "node_id": "node-home",
                        "status": "active",
                        "generation": 8,
                        "updated_at": "2026-09-22T05:00:00Z",
                    },
                    {
                        "component_ref": "skill:book-store",
                        "node_id": "node-edge",
                        "status": "failed",
                        "generation": 7,
                        "updated_at": "2026-09-22T04:59:00Z",
                    },
                ],
            },
        },
    )

    rows = applications.list_application_placements(
        "reading-list", webspace_id="desktop"
    )

    by_id = {item["placement_id"]: item for item in rows}
    assert by_id["scenario:reading-list@node-home"]["sync_status"] == "synced"
    assert by_id["scenario:reading-list@node-tablet"]["sync_status"] == "missing"
    assert by_id["skill:book-store@node-edge"]["sync_status"] == "degraded"
    assert by_id["skill:book-store@node-edge"]["desired"] is True


def test_application_placements_surface_unmanaged_observed_instance(
    monkeypatch,
) -> None:
    monkeypatch.setattr(
        applications,
        "_application_placement_target",
        lambda application_id, webspace_id=None: {
            "execution_placement": {
                "deployment_id": "application-deployment:notes",
                "revision": 2,
                "desired": [],
                "observed": [
                    {
                        "component_ref": "skill:legacy-worker",
                        "node_id": "node-old",
                        "status": "active",
                    }
                ],
            }
        },
    )

    rows = applications.list_application_placements("notes")

    assert rows[0]["sync_status"] == "unmanaged"
    assert rows[0]["desired"] is False


def test_application_placement_options_bind_component_nodes_and_revision(
    monkeypatch,
) -> None:
    model = {
        "application": {"application_id": "reading-list"},
        "component_inventory": [
            {
                "component_ref": "skill:book-store",
                "placement_status": "disabled",
                "installed": False,
                "installable": True,
            }
        ],
        "execution_placement": {
            "deployment_id": "application-deployment:reading-list",
            "revision": 8,
            "desired": [
                {
                    "component_ref": "skill:book-store",
                    "mode": "disabled",
                    "selected_node_ids": [],
                }
            ],
            "observed": [],
        },
    }

    class Executor:
        def placement_options(self, application_id, component_ref, *, limit):
            assert (application_id, component_ref, limit) == (
                "reading-list",
                "skill:book-store",
                20,
            )
            return {
                "candidates": [
                    {
                        "node_id": "node-office",
                        "score": 42,
                        "already_active": False,
                        "architecture": "x86_64",
                        "runtime_version": "1.2.0",
                        "labels": {"room": "office"},
                        "headroom": {"memory_mb": 512},
                        "reasons": ["eligible"],
                    }
                ],
                "rejected": [{"node_id": "node-old", "reason": "node_offline"}],
                "truncated": False,
            }

    monkeypatch.setattr(
        applications, "_application_placement_target", lambda *_args, **_kwargs: model
    )
    monkeypatch.setattr(
        applications,
        "_service",
        lambda: SimpleNamespace(executor=Executor()),
    )

    result = applications.get_application_placement_options(
        "reading-list",
        component_ref="skill:book-store",
        webspace_id="desktop",
        limit=20,
    )

    assert result["expected_revision"] == 8
    assert result["component_ref"] == "skill:book-store"
    assert result["placements"][0]["sync_status"] == "disabled"
    assert result["eligible_nodes"][0]["node_id"] == "node-office"
    assert result["rejected_nodes"] == [
        {"node_id": "node-old", "reason": "node_offline"}
    ]


def test_release_list_projects_read_only_workspace_project(monkeypatch) -> None:
    digest = "sha256:" + "a" * 64

    class Service:
        def list_releases(self, application_id):
            assert application_id == "legacy_notes"
            raise FileNotFoundError("Application not found: legacy_notes")

    monkeypatch.setattr(applications, "_service", lambda: Service())
    monkeypatch.setattr(
        applications,
        "_workspace_project_read_models",
        lambda _existing, application_id=None: [
            {
                "installed_release": {
                    "schema": "adaos.application.workspace_project_release.v1",
                    "application_id": application_id,
                    "version": "1.2.3",
                    "project_release": {
                        "project_id": application_id,
                        "version": "1.2.3",
                    },
                },
                "workspace_project": {"manifest_digest": digest},
            }
        ],
    )

    releases = applications.list_releases("legacy_notes")

    assert releases == [
        {
            "schema": "adaos.application.workspace_project_release.v1",
            "application_id": "legacy_notes",
            "version": "1.2.3",
            "release_digest": digest,
            "lifecycle": "stable",
            "channels": ["stable"],
            "release_notes": None,
            "notes_status": "missing",
            "project_release": {
                "schema": "adaos.artifact.workspace_project_release.v1",
                "project_id": "legacy_notes",
                "version": "1.2.3",
                "release_digest": digest,
                "components": [],
                "resolved_dependencies": [],
                "composition_lock": {"entrypoint_ids": []},
                "migration": {"required": False, "count": 0},
                "validation_evidence_count": 0,
                "private_source": "redacted",
            },
            "acceptance_evidence_count": 0,
        }
    ]


def test_workspace_project_access_surface_is_read_only(monkeypatch) -> None:
    projected = {
        "application": {
            "application_id": "legacy_notes",
            "aggregate_backed": False,
        },
        "installation": {"application_id": "legacy_notes", "revision": 0},
        "installed_release": {"application_id": "legacy_notes", "version": "1.2.3"},
        "workspace_project": {
            "manifest_digest": "sha256:" + "a" * 64,
            "permission_profile": {"required": [{"id": "notes.read"}]},
            "application_roles": [{"id": "viewer", "title": "Viewer"}],
        },
    }

    class Access:
        def application_detail(self, *_args, **_kwargs):
            raise FileNotFoundError("not migrated")

    monkeypatch.setattr(applications, "_access_management", lambda: Access())
    monkeypatch.setattr(
        applications, "get_application", lambda _application_id: projected
    )

    surface = applications.get_application_access_surface("legacy_notes")

    assert surface["managed"] is False
    assert surface["sections"]["permissions"]["profile"]["required"] == [
        {"id": "notes.read"}
    ]
    assert surface["sections"]["roles"] == [{"id": "viewer", "title": "Viewer"}]


def test_sdk_exposes_development_report_status_without_internal_store_access() -> None:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import verified_caller

    class Reports:
        def reporter_reviews(self, principal_ref):
            assert principal_ref == "user:owner"
            return [{"report_id": "report.1"}]

        def get_report(self, report_id):
            return {"report_id": report_id}

        def public_status(self, report_id):
            return {"report_id": report_id, "status": "accepted"}

        def list_publisher_intakes(self):
            return [{"report_id": "report.1", "status": "quarantined"}]

        def list_local_appeals(self, report_id=None):
            return [{"appeal_id": "appeal.1", "report_id": report_id}]

    register_development_report_service(Reports())
    try:
        with verified_caller(SubjectRef("user", "owner")):
            assert applications.list_development_reports()[0]["report_id"] == "report.1"
        assert (
            applications.get_development_report_status("report.1")["status"]
            == "accepted"
        )
        assert (
            applications.list_development_report_intakes()[0]["status"] == "quarantined"
        )
        assert (
            applications.list_development_report_appeals("report.1")[0]["appeal_id"]
            == "appeal.1"
        )
    finally:
        register_development_report_service(None)


def test_sdk_report_mutations_require_local_narrow_capability(monkeypatch) -> None:
    class Reports:
        def __init__(self):
            self.calls = []

        def create_report(self, **kwargs):
            self.calls.append(("create_report", kwargs))
            return {"report": {"report_id": "report.1"}}

        def triage(self, report_id, **kwargs):
            self.calls.append(("triage", report_id, kwargs))
            return {"event": {"status": kwargs["outcome"]}}

    reports = Reports()
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:sn_home")
    monkeypatch.setattr(
        applications, "_admit_active_skill_capability", lambda _capability: None
    )
    register_development_report_service(reports)
    try:
        submitted = applications.submit_development_report(
            "app_recipes",
            summary="Failure",
            details="Expected A, observed B",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.report",
            idempotency_key="report-1",
        )
        assert submitted["report"]["report_id"] == "report.1"
        triaged = applications.triage_development_report(
            "report.1",
            outcome="declined",
            reason_code="not_reproduced",
            actor_ref="user:owner",
            subnet_ref="subnet:sn_home",
            capability="applications.publisher.triage",
            idempotency_key="triage-1",
        )
        assert triaged["event"]["status"] == "declined"
        with pytest.raises(ValueError, match="applications.report"):
            applications.submit_development_report(
                "app_recipes",
                summary="Failure",
                details="Details",
                actor_ref="user:owner",
                subnet_ref="subnet:sn_home",
                capability="applications.apply",
                idempotency_key="report-2",
            )
        with pytest.raises(ValueError, match="local identity"):
            applications.submit_development_report(
                "app_recipes",
                summary="Failure",
                details="Details",
                actor_ref="user:owner",
                subnet_ref="subnet:foreign",
                capability="applications.report",
                idempotency_key="report-3",
            )
    finally:
        register_development_report_service(None)


def test_application_sdk_admits_active_skill_capability(monkeypatch) -> None:
    decisions = []
    context = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="applications")),
    )
    monkeypatch.setattr(applications, "require_ctx", lambda _reason: context)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(
        applications,
        "require_skill_capability",
        lambda ctx, capability: decisions.append((ctx, capability)),
    )

    identity = applications._mutation_identity(
        "user:owner",
        "subnet:home",
        "applications.apply",
        "apply-1",
        required_capability="applications.apply",
    )

    assert identity == (
        "user:owner",
        "subnet:home",
        "applications.apply",
        "apply-1",
    )
    assert decisions == [(context, "applications.apply")]
    with pytest.raises(ValueError, match="local identity"):
        applications._mutation_identity(
            "user:owner",
            "subnet:foreign",
            "applications.apply",
            "apply-2",
            required_capability="applications.apply",
        )


def test_sdk_release_reads_preserve_identity_and_redact_private_source(
    monkeypatch,
) -> None:
    digest = "sha256:" + "a" * 64
    package_digest = "sha256:" + "b" * 64
    raw_release = {
        "schema": "adaos.application.release.v1",
        "application_id": "app_private",
        "publisher_ref": "subnet:publisher",
        "legacy_project_id": "private",
        "version": "1.0.0",
        "release_digest": digest,
        "accepted_candidate_id": "candidate.private.1",
        "acceptance_evidence": [{"token": "secret", "path": "D:/private/source"}],
        "provenance_refs": [digest],
        "addresses_report_ids": [],
        "lifecycle": "stable",
        "project_release": {
            "schema": "adaos.artifact.project_release.v1",
            "project_id": "private",
            "version": "1.0.0",
            "source_ref": {
                "repository": "private/repository",
                "path_scope": ["secret/"],
            },
            "components": [
                {
                    "kind": "scenario",
                    "artifact_id": "private",
                    "version": "1.0.0",
                    "digest": package_digest,
                    "manifest_digest": digest,
                    "source_ref": {"repository": "private/repository"},
                    "materialization_path": "scenarios/private",
                }
            ],
            "resolved_dependencies": [],
            "permissions": ["network.read"],
            "migrations": [{"command": "private-migration"}],
            "validation_evidence": [{"log_path": "D:/private/log"}],
            "schema_locks": [],
            "migration_locks": [],
            "validation_evidence_refs": [digest],
            "release_digest": digest,
        },
    }

    class Releases:
        def list_releases(self, application_id):
            assert application_id == "app_private"
            return [raw_release]

    monkeypatch.setattr(applications, "_service", lambda: Releases())
    release = applications.list_releases("app_private")[0]
    serialized = str(release)

    assert release["release_digest"] == digest
    assert release["publisher_ref"] == "subnet:publisher"
    assert release["project_release"]["components"][0]["digest"] == package_digest
    assert release["project_release"]["private_source"] == "redacted"
    assert release["project_release"]["migration"] == {"required": True, "count": 1}
    for private_value in (
        "private/repository",
        "D:/private/source",
        "D:/private/log",
        "private-migration",
        "materialization_path",
        "secret",
    ):
        assert private_value not in serialized


def _setup_release_fixture():
    digest = "sha256:" + "d" * 64
    contract = compile_setup_contract(
        application_id="app_weather",
        release_digest=digest,
        component_manifests={
            "skill:weather": {
                "configuration": {
                    "schema": {
                        "type": "object",
                        "properties": {"units": {"enum": ["metric", "imperial"]}},
                        "required": ["units"],
                        "additionalProperties": False,
                    },
                    "defaults": {"units": "metric"},
                    "credentials": {
                        "api_token": {
                            "title": "Weather token",
                            "purpose": "Read the configured weather provider",
                            "required": False,
                        }
                    },
                }
            }
        },
        placement_required=True,
    )
    release = SimpleNamespace(
        setup_contract=contract,
        release_digest=digest,
        lifecycle="stable",
        acceptance_evidence=({"status": "passed"},),
    )
    model = {
        "installed": True,
        "execution_placement": {"status": "active", "partial": False},
    }
    return digest, release, model


def _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest):
    monkeypatch.setattr(applications, "_state_dir", lambda: tmp_path)
    monkeypatch.setattr(
        applications,
        "_application_setup_target",
        lambda *_args, **_kwargs: (model, release, "stable"),
    )
    monkeypatch.setattr(
        applications,
        "get_application_access_surface",
        lambda *_args, **_kwargs: {"sections": {"connected_accounts": []}},
    )
    monkeypatch.setattr(
        applications,
        "list_releases",
        lambda _application_id: [
            {"release_digest": digest, "acceptance_evidence_count": 1}
        ],
    )


def test_application_setup_target_skips_full_detail_projection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stable_digest = "sha256:" + "a" * 64
    selected_digest = "sha256:" + "b" * 64
    release = SimpleNamespace(
        release_digest=selected_digest,
        lifecycle="trial",
        setup_contract=None,
    )

    class Store:
        def get_release(self, application_id, release_digest):
            assert application_id == "app_weather"
            assert release_digest == selected_digest
            return release

    class Service:
        store = Store()

        def get_management_target(self, application_id, *, webspace_id):
            assert application_id == "app_weather"
            assert webspace_id == "desktop"
            return {
                "application": {"application_id": application_id},
                "installed": True,
                "active_release": {
                    "application_id": application_id,
                    "release_digest": stable_digest,
                    "project_release": {"components": []},
                },
            }

    monkeypatch.setattr(applications, "_service", Service)
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(
        applications,
        "_execution_placement_index",
        lambda application_ids: {
            application_ids[0]: {"status": "active", "partial": False}
        },
    )
    monkeypatch.setattr(
        applications,
        "get_runtime_selection",
        lambda webspace_id, application_id: {
            "webspace_id": webspace_id,
            "application_id": application_id,
            "source": "local_trial",
            "release_digest": selected_digest,
            "runtime_root_ref": "trial:app-weather",
        },
    )
    monkeypatch.setattr(
        applications,
        "get_application",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("setup must not expand the full detail projection")
        ),
    )

    model, selected_release, channel = applications._application_setup_target(
        "app_weather",
        webspace_id="desktop",
    )

    assert model["execution_placement"] == {"status": "active", "partial": False}
    assert selected_release is release
    assert channel == "beta"


def test_application_setup_surface_is_release_owned_and_secret_free(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    digest, release, model = _setup_release_fixture()
    _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest)

    surface = applications.get_application_setup("app_weather", release_digest=digest)

    assert surface["available"] is True
    assert surface["state"]["status"] == "ready"
    assert surface["configuration"] == [
        {
            "component_ref": "skill:weather",
            "revision": 0,
            "channel": "stable",
            "values": {"units": "metric"},
            "credential_presence": [{"slot": "api_token", "present": False}],
        }
    ]
    assert surface["editors"] == {
        "settings": [
            {
                "id": "skill:weather",
                "application_id": "app_weather",
                "release_digest": digest,
                "component_ref": "skill:weather",
                "expected_revision": 0,
                "fields": [
                    {
                        "id": "units",
                        "type": "dropdown",
                        "label": "units",
                        "required": True,
                        "options": [
                            {"value": "metric", "label": "metric"},
                            {"value": "imperial", "label": "imperial"},
                        ],
                    }
                ],
                "values": {"units": "metric"},
                "supported": True,
                "unsupported_fields": [],
            }
        ],
        "credentials": [
            {
                "id": "skill:weather#api_token",
                "application_id": "app_weather",
                "release_digest": digest,
                "component_ref": "skill:weather",
                "slot": "api_token",
                "expected_revision": 0,
                "present": False,
                "required": False,
                "fields": [
                    {
                        "id": "value",
                        "type": "password",
                        "label": "Weather token",
                        "helpText": "Read the configured weather provider",
                        "required": False,
                    }
                ],
                "values": {},
            }
        ],
        "providers": [],
    }
    assert surface["provider_configuration"] == []
    assert "credential_reference" not in str(surface)
    assert "top-secret" not in str(surface)


def test_setup_reads_accounts_without_expanding_access_or_audit(monkeypatch, tmp_path):
    digest, release, model = _setup_release_fixture()
    _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest)
    calls = []

    def accounts(application_id):
        calls.append(application_id)
        return []

    monkeypatch.setattr(applications, "_access_management", lambda: SimpleNamespace(connected_accounts=accounts))
    monkeypatch.setattr(applications, "get_application_access_surface",
                        lambda *a, **k: pytest.fail("setup must not build access, privacy or audit"))
    monkeypatch.setattr(applications, "list_releases",
                        lambda *a, **k: pytest.fail("setup must not enumerate release history"))
    applications.get_application_setup("app_weather", release_digest=digest)
    applications.get_application_setup("app_weather", release_digest=digest)
    assert calls == ["app_weather", "app_weather"]  # statuses are re-observed, never result-cached


def test_placement_options_observe_application_once(monkeypatch):
    calls = []

    def model(application_id, **kwargs):
        calls.append(application_id)
        return {"execution_placement": {"revision": 3, "desired": [], "observed": []}}

    monkeypatch.setattr(applications, "_application_placement_target", model)
    result = applications.get_application_placement_options("app_weather", webspace_id="desktop")
    assert calls == ["app_weather"]
    assert result["expected_revision"] == 3
    assert result["placements"] == []


def test_placement_target_does_not_expand_builder_home_or_full_application(monkeypatch):
    calls = []
    raw = {"application": {"application_id": "app_weather"},
           "installed_release": {"project_release": {"components": [
               {"kind": "skill", "artifact_id": "weather", "version": "1.0.0"}]}}}

    def get_model(application_id, **kwargs):
        calls.append(application_id)
        return raw

    monkeypatch.setattr(applications, "_service", lambda: SimpleNamespace(get_management_target=get_model))
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:home")
    monkeypatch.setattr(applications, "_execution_placement_index", lambda ids: {"app_weather": {"revision": 3}})
    monkeypatch.setattr(applications, "get_application", lambda *a, **k: pytest.fail("full application projection"))
    monkeypatch.setattr(applications, "_local_development_index", lambda *a, **k: pytest.fail("global Builder scan"))
    monkeypatch.setattr(applications, "_release_read_model", lambda value: value)
    model = applications._application_placement_target("app_weather", webspace_id="desktop")
    assert calls == ["app_weather"]
    assert model["execution_placement"]["revision"] == 3
    assert model["component_inventory"][0]["component_ref"] == "skill:weather"


def test_application_setup_accepts_exact_active_runtime_as_placement(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    digest, release, model = _setup_release_fixture()
    model["execution_placement"] = {
        "status": "not_materialized",
        "partial": False,
    }
    model["_setup_runtime_selection"] = {
        "source": "local_trial",
        "release_digest": digest,
        "runtime_root_ref": "trial:app-weather-candidate",
    }
    _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest)

    surface = applications.get_application_setup("app_weather", release_digest=digest)

    assert surface["state"]["status"] == "ready"


def test_application_setup_editor_marks_unsupported_schema_without_guessing() -> None:
    field, reason = applications._setup_form_field(
        "nested",
        {"type": "object", "properties": {"name": {"type": "string"}}},
        required=True,
    )

    assert field is None
    assert reason == "unsupported_type:object"


def test_application_setup_configuration_uses_cas(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    digest, release, model = _setup_release_fixture()
    _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest)
    monkeypatch.setattr(
        applications, "_mutation_identity", lambda *_args, **_kwargs: ()
    )

    updated = applications.update_application_configuration(
        "app_weather",
        "skill:weather",
        {"units": "imperial"},
        release_digest=digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.apply",
    )

    assert updated["configuration"] == {
        "component_ref": "skill:weather",
        "revision": 1,
        "values": {"units": "imperial"},
    }
    with pytest.raises(ValueError, match="Configuration changed"):
        applications.update_application_configuration(
            "app_weather",
            "skill:weather",
            {"units": "metric"},
            release_digest=digest,
            expected_revision=0,
            actor_ref="user:owner",
            subnet_ref="subnet:home",
            capability="applications.apply",
        )


def test_application_setup_credential_uses_vault_and_never_returns_secret(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import adaos.services.personalization_runtime as personalization_runtime

    digest, release, model = _setup_release_fixture()
    _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest)

    class Vault:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def put(self, key: str, value: str) -> None:
            self.values[key] = value

        def delete(self, key: str) -> None:
            self.values.pop(key, None)

    vault = Vault()
    ctx = SimpleNamespace(credential_vault=vault)
    monkeypatch.setattr(applications, "require_ctx", lambda *_args: ctx)
    monkeypatch.setattr(
        applications, "_mutation_identity", lambda *_args, **_kwargs: ()
    )
    monkeypatch.setattr(
        personalization_runtime,
        "personalization_access_service",
        lambda _ctx: SimpleNamespace(owner=SimpleNamespace(ref=lambda: "user:owner")),
    )

    stored = applications.update_application_credential(
        "app_weather",
        "skill:weather",
        "api_token",
        "top-secret",
        release_digest=digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.apply",
    )

    assert stored["credential"]["present"] is True
    assert "top-secret" not in str(stored)
    assert len(vault.values) == 1

    removed = applications.update_application_credential(
        "app_weather",
        "skill:weather",
        "api_token",
        None,
        release_digest=digest,
        expected_revision=1,
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.apply",
    )

    assert removed["credential"]["present"] is False
    assert vault.values == {}


def test_application_setup_configures_release_declared_provider_without_secret_echo(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    digest, release, model = _setup_release_fixture()
    release.setup_contract = compile_setup_contract(
        application_id="app_weather",
        release_digest=digest,
        component_manifests={},
        connected_accounts=[
            {
                "id": "google.gmail",
                "title": "Gmail account",
                "purpose": "Manage mail",
                "required": True,
                "scopes": ["gmail.modify"],
            }
        ],
        placement_required=False,
    )
    _admit_setup_test_surface(monkeypatch, tmp_path, release, model, digest)

    class Vault:
        def __init__(self) -> None:
            self.values: dict[str, str] = {}

        def get(self, key: str, *, default=None):
            return self.values.get(key, default)

        def put(self, key: str, value: str, *, meta=None) -> None:
            self.values[key] = value

        def delete(self, key: str) -> None:
            self.values.pop(key, None)

    vault = Vault()
    monkeypatch.setattr(
        applications,
        "require_ctx",
        lambda *_args: SimpleNamespace(credential_vault=vault),
    )
    monkeypatch.setattr(
        applications, "_mutation_identity", lambda *_args, **_kwargs: ()
    )

    missing = applications.get_application_setup(
        "app_weather", release_digest=digest
    )
    assert missing["provider_configuration"][0]["status"] == "missing"
    assert missing["editors"]["providers"][0]["provider_id"] == "google.gmail"
    assert missing["editors"]["providers"][0]["values"] == {}
    assert next(
        item
        for item in missing["state"]["requirements"]
        if item["kind"] == "provider_configuration"
    )["action"] == "configure_provider"

    updated = applications.update_provider_configuration(
        "app_weather",
        "google.gmail",
        {"client_id": "client-id", "client_secret": "client-secret"},
        release_digest=digest,
        expected_revision=0,
        actor_ref="user:owner",
        subnet_ref="subnet:home",
        capability="applications.apply",
    )

    assert updated["provider_configuration"]["status"] == "ready"
    assert updated["provider_configuration"]["revision"] == 1
    assert "client-secret" not in repr(updated)
    assert vault.values == {
        "provider:google.oauth:client_id": "client-id",
        "provider:google.oauth:client_secret": "client-secret",
    }
