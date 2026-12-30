from types import SimpleNamespace

import pytest

from adaos.services.applications.lifecycle import observe_runtime_admission
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
from adaos.services.applications.dashboard import project_application_dashboard


@pytest.mark.parametrize("source", ["stable_installation", "local_trial"])
def test_inventory_admission_observes_the_same_transition_fence_as_detail(tmp_path, monkeypatch, source):
    """A retained Beta lease cannot turn an unfinished Finalize green in inventory."""
    from adaos.services.applications import lifecycle

    selection = SimpleNamespace(application_id="test", source=source)
    selected_fact = {"admission": "admitted", "reason": "InstalledLocalBeta",
                     "admission_kind": "installed_local_beta", "expires_at": None,
                     "trial_expires_at": "2026-10-28T00:00:00+00:00", "remaining_seconds": None}
    monkeypatch.setattr(lifecycle, "_observe_selected_runtime_admission", lambda *a, **k: dict(selected_fact))
    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions", lambda self: ({"running_step": "publish_verify"},))
    observed = observe_runtime_admission(tmp_path, selection)
    assert observed["admission"] == "recovery_required"
    assert observed["reason"] == "RuntimeTransitionPending"
    assert observed["admission_kind"] == selected_fact["admission_kind"]
    assert observed["trial_expires_at"] == selected_fact["trial_expires_at"]


def test_inventory_admission_returns_to_selected_admission_after_fence_is_removed(tmp_path, monkeypatch):
    from adaos.services.applications import lifecycle

    selected = SimpleNamespace(application_id="test")
    fact = {"admission": "expiring", "reason": "TrialExpiring"}
    monkeypatch.setattr(lifecycle, "_observe_selected_runtime_admission", lambda *a, **k: dict(fact))
    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions", lambda self: ())
    assert observe_runtime_admission(tmp_path, selected) == fact


def release(version, digest):
    return {"version": version, "release_digest": digest}


def dashboard_model():
    return {"application": {"application_id": "app", "publisher_ref": "subnet:owner", "visibility": "public"},
            "channels": {"stable": "stable", "prerelease": "public-beta"},
            "active_release": release("0.1.48", "local-beta"),
            "marketplace_release": release("0.1.44", "stable"),
            "prerelease_release": release("0.1.47", "public-beta"),
            "runtime_revisions": {"alpha": {"version": "0.1.48", "status": "mutable_source"}},
            "lifecycle": {"runtime": {"release_digest": "local-beta", "source": "local_trial", "version": "0.1.48"},
                          "candidate": {"candidate_id": "candidate-48"},
                          "actions": {"open": {"eligible": False}, "promote_stable": {"eligible": False}},
                          "transition": {"status": "recovery_required", "operation_id": "application-stable:app:candidate-48"}},
            "local_development": {"trial": {"version": "0.1.38", "evidence_present": True},
                                  "publication": {"version": "0.1.65", "status": "published"},
                                  "source_registry": {"status": "published", "release_digest": "stable",
                                                      "application_catalog_publication": {"release_digest": "stable"}}}}


def test_dashboard_current_installation_result_does_not_change_selected_beta():
    model = dashboard_model()
    model["lifecycle"].pop("transition")
    model["installed_release"] = release("1.2.0", "installed")
    operation = model["lifecycle"]["operation"] = {
        "operation_id": "appop.update", "kind": "update", "status": "succeeded", "release_digest": "installed",
        "source_version": "1.1.0", "target_version": "1.2.0", "phase": "committed_refresh_pending",
    }
    result = project_application_dashboard(model, local_subnet_ref="subnet:owner")

    assert result["runtime"]["selected_release_digest"] == "local-beta"
    assert result["operation"]["release_digest"] == result["runtime"]["installed_release_digest"] == "installed"
    assert result["operation"]["source_version"] == "1.1.0"
    assert result["operation"]["task"]["status"] == "completed"
    assert result["operation"]["phase"] == "committed_refresh_pending"

    operation["release_digest"] = "superseded-installation"
    assert project_application_dashboard(model, local_subnet_ref="subnet:owner")["operation"] is None
    operation["status"] = "planned"
    assert project_application_dashboard(model, local_subnet_ref="subnet:owner")["operation"] is None


def test_paired_dashboard_publishes_review_failure_code_without_internal_details():
    from adaos.services.applications.dashboard_browser import browser_application_dashboard

    model = dashboard_model()
    model["lifecycle"].pop("transition")
    operation = model["lifecycle"]["operation"] = {
        "operation_id": "appop.update", "kind": "update", "status": "failed", "release_digest": "new-installation",
        "target_version": "1.2.0", "error": {"phase": "review", "code": "component_conflicts_review_changed",
                                           "message": "private dependency information"},
    }
    model["dashboard"] = project_application_dashboard(model, local_subnet_ref="subnet:owner")

    result = browser_application_dashboard(model)["dashboard"]["operation"]
    assert result["reason_code"] == "component_conflicts_review_changed"
    assert result["action"] == "update" and result["task"]["status"] == "failed"
    assert "private dependency information" not in str(result)
    assert "operation_id" not in result and "release_digest" not in result

    operation["superseded_by_runtime"] = True
    assert project_application_dashboard(model, local_subnet_ref="subnet:owner")["operation"] is None


def test_paired_dashboard_shows_stable_preflight_failure_without_runtime_file_details():
    from adaos.services.applications.dashboard_browser import browser_application_dashboard

    model = dashboard_model()
    model["lifecycle"].pop("transition")
    model["lifecycle"]["operation"] = {
        "operation_id": "appop.finalize", "action": "promote_stable", "status": "failed",
        "execution_status": "blocked", "execution_effects_started": False, "preflight_check": "data_inventory",
        "execution_failure": {"stage": "preflight", "code": "StableAdoptionInputsRejected",
                              "component_ref": "skill:private_component", "runtime_side": "previous_stable"},
        "target_version": "0.1.48", "release_digest": "local-beta",
    }
    model["dashboard"] = project_application_dashboard(model, local_subnet_ref="subnet:owner")
    progress = browser_application_dashboard(model)["dashboard"]["operation"]
    assert progress["reason_code"] == "StableAdoptionInputsRejected"
    assert progress["task"]["error"].startswith("Check Stable and Beta data.")
    assert "private_component" not in str(progress) and "appop.finalize" not in str(progress)


def test_paired_dashboard_reports_install_access_review_for_a_completed_update():
    from adaos.services.applications.dashboard_browser import browser_application_dashboard
    from adaos.services.applications.transition_observation import operation_task

    reason = "existing_owner_grant_requires_review"
    model = dashboard_model()
    model["lifecycle"].pop("transition")
    model["installed_release"] = release("1.2.0", "installed")
    operation = model["lifecycle"]["operation"] = {
        "operation_id": "appop.update", "kind": "update", "status": "succeeded", "release_digest": "installed",
        "target_version": "1.2.0", "install_access_reason": reason,
    }
    model["dashboard"] = project_application_dashboard(model, local_subnet_ref="subnet:owner")
    progress = browser_application_dashboard(model)["dashboard"]["operation"]
    assert progress["reason_code"] == reason
    assert progress["task"]["status"] == "completed"
    task = operation_task({"operation_id": "appop.update", "status": "succeeded", "result": {
        "install_access": {"status": "review_required", "reason": reason, "grant": "private metadata"},
    }})
    assert progress["task"]["message"] == task["message"] == "The release was installed with owner access pending review."
    assert "private metadata" not in str(task) and "operation_id" not in progress
    operation["release_digest"] = "older-installation"
    assert project_application_dashboard(model, local_subnet_ref="subnet:owner")["operation"] is None


def test_dashboard_keeps_the_observed_edition_while_operation_index_prepares(monkeypatch):
    from adaos.sdk import applications
    from adaos.services.applications.dashboard_browser import browser_application_dashboard
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable

    model = dashboard_model()
    monkeypatch.setattr(applications, "_local_subnet_ref", lambda: "subnet:consumer")
    monkeypatch.setattr(applications, "get_runtime_revisions", lambda *_args, **_kwargs: {
        "selected_edition": {"application_id": "app", "release_digest": "local-beta", "source": "local_trial"},
        "beta": [release("0.1.48", "local-beta")],
    })

    def pending(*_args, **_kwargs):
        raise NavigationProjectionUnavailable("operation_profile_unprepared")

    monkeypatch.setattr(applications, "get_lifecycle", pending)
    model = applications._with_application_runtime_facts(model, "app", "desktop")
    dashboard = model["dashboard"]
    assert dashboard["runtime"]["selected_release_digest"] == "local-beta"
    assert dashboard["runtime"]["selected_version"] == "0.1.48"
    assert dashboard["runtime"]["admission"] is None
    assert dashboard["busy"] and dashboard["operation"] is None
    assert dashboard["actions"]["review_repair"]["reason"] == "ApplicationRegistryPreparing"
    assert all(not action["eligible"] for position in dashboard["positions"] for action in position["actions"].values())
    paired = browser_application_dashboard(model)
    assert paired["dashboard"]["operation_observation"] == {
        "status": "preparing", "reason": "operation_profile_unprepared",
    }
    assert paired["ready"] is False and paired["state"] == "initializing" and paired["retry_after_ms"] == 800


def test_removal_progress_follows_its_exact_transition_and_current_installation():
    from adaos.services.applications.dashboard_browser import browser_application_dashboard

    model = dashboard_model()
    lifecycle = model["lifecycle"]
    lifecycle["transition"] = {"operation_id": "application-remove:appop.removal", "phase": "remove_packages"}
    operation = lifecycle["operation"] = {"operation_id": "appop.removal", "kind": "remove", "status": "applying"}
    projection = project_application_dashboard(model, local_subnet_ref="subnet:owner")
    assert projection["operation"]["action"] == "remove"
    assert projection["operation"]["phase"] == "remove_packages" and projection["busy"]
    assert projection["operation"]["task"]["status"] == "running"

    lifecycle.pop("transition")
    operation.update(status="succeeded", phase="committed_refresh_pending")
    assert project_application_dashboard(model, local_subnet_ref="subnet:owner")["operation"] is None
    lifecycle["runtime"] = {}
    model["dashboard"] = project_application_dashboard(model, local_subnet_ref="subnet:owner")
    progress = browser_application_dashboard(model)["dashboard"]["operation"]
    assert progress["action"] == "remove" and progress["task"]["status"] == "completed"
    assert progress["phase"] == "desktop_refresh_pending" and "operation_id" not in progress


@pytest.mark.parametrize("published_version,behind", [
    ("0.3.51", True), ("0.3.49", False), ("0.3.9", False), ("unknown", False),
])
def test_alpha_working_version_is_compared_to_the_confirmed_public_stable(published_version, behind):
    model = dashboard_model()
    model["runtime_revisions"]["alpha"]["version"] = "0.3.49"
    published = release(published_version, "published-digest")
    positions = project_application_dashboard(model, local_subnet_ref="subnet:owner", public_stable=published)["positions"]
    alpha = next(row for row in positions if row["id"] == "private_alpha")
    assert alpha["version"] == "0.3.49"
    if behind:
        assert alpha["development_notice"] == {"code": "DevelopmentVersionBehindPublicStable",
            "public_stable_version": published_version, "public_stable_digest": "published-digest", "action": "builder"}
    else:
        assert "development_notice" not in alpha
    assert all("development_notice" not in row for row in positions if row["id"] != "private_alpha")


def test_dashboard_publication_takes_precedence_without_using_builder_history():
    value = project_application_dashboard(dashboard_model(), local_subnet_ref="subnet:owner")
    assert [p["id"] for p in value["positions"]] == ["private_alpha", "private_beta", "public_beta", "public_stable"]
    assert value["active_position_id"] == "private_beta"
    assert len([p for p in value["positions"] if p["active"]]) == 1
    assert value["positions"][1]["version"] == "0.1.48"
    assert not value["positions"][1]["actions"]["finalize"]["eligible"]
    assert value["operation"]["stable_version"] == "0.1.44"
    assert "0.1.65" not in str(value) and "0.1.38" not in str(value)


@pytest.mark.parametrize("state", ["absent", "unavailable", "published"])
def test_publisher_dashboard_uses_distributor_channels_even_with_older_local_receipts(state):
    observed = {"stable": {"state": state}, "prerelease": {"state": "absent"}}
    if state == "published":
        observed["stable"]["release"] = release("0.1.53", "distributed")
    result = project_application_dashboard(dashboard_model(), local_subnet_ref="subnet:owner", public_channels=observed)
    positions = {p["id"]: p for p in result["positions"]}
    assert "public_beta" not in positions
    assert result["public_channel_status"]["stable"] == state
    assert ("public_stable" in positions) == (state == "published")
    if state == "published":
        assert positions["public_stable"]["release_digest"] == "distributed"
    else:
        assert not positions["private_beta"]["actions"]["publish_beta"]["eligible"]


@pytest.mark.parametrize(("stage", "task_status"), [("applying", "running"), ("recovery_required", "unknown")])
def test_dashboard_uses_the_active_transition_instead_of_an_unrelated_publication(stage, task_status):
    model = dashboard_model()
    model["lifecycle"]["transition"].update(
        status=stage, phase="adopt_configuration", steps=["protect_and_adopt_data", "adopt_configuration"],
        completed_steps=["protect_and_adopt_data"], total_steps=2, review_operation_id="current-review",
        target_release_digest="local-beta",
    )
    model["lifecycle"]["operation"] = {
        "operation_id": "historical-review", "action": "promote_stable", "status": "failed",
        "candidate_id": "candidate-48", "release_digest": "local-beta",
    }
    operation = project_application_dashboard(model, local_subnet_ref="subnet:owner")["operation"]
    assert operation["operation_id"] == "application-stable:app:candidate-48"
    assert operation["phase"] == "adopt_configuration"
    assert operation["task"]["status"] == task_status
    assert operation["task"]["progress"] == {"completed": 1, "total": 2}
    assert operation["task"]["can_cancel"] is False


def test_recipient_without_dev_has_only_public_positions():
    model = dashboard_model()
    model["runtime_revisions"] = {"alpha": None}
    model["lifecycle"]["runtime"] = {"release_digest": "public-beta", "source": "stable_installation"}
    value = project_application_dashboard(model, local_subnet_ref="subnet:recipient")
    assert [p["id"] for p in value["positions"]] == ["public_beta", "public_stable"]
    assert value["active_position_id"] == "public_beta"


def recipient_with_installed_stable():
    model = dashboard_model()
    model['installed'] = True
    model['installed_release'] = release('0.3.32', 'installed-32')
    model['active_release'] = model['installed_release']
    model['channels'] = {'stable': 'public-42'}
    model['marketplace_release'] = release('0.3.42', 'public-42')
    model['subscription'] = {'update_track': 'prerelease'}
    model['lifecycle'] = {
        'runtime': {'release_digest': 'installed-32', 'version': '0.3.32',
                    'source': 'stable_installation', 'admission_kind': 'installed_stable'},
        'installation': {'stable_release_digest': 'installed-32'},
        'actions': {'open': {'eligible': True}},
    }
    return model


def test_new_public_stable_is_an_update_even_when_receiving_beta_is_enabled():
    import jsonschema
    from adaos.services.applications.dashboard_contract import dashboard_schema

    model = recipient_with_installed_stable()
    result = project_application_dashboard(model, local_subnet_ref='subnet:recipient',
                                         public_stable=model['marketplace_release'])
    row, = result['positions']
    assert not row['active']  # The offered 0.3.42 itself is not running yet.
    assert row['actions']['open']['eligible'] is False
    assert 'mode' not in row['actions']['open']
    assert row['actions']['update']['eligible'] is True
    assert row['actions']['update']['tool_id'] == 'applications.plan'
    assert row['actions']['update']['arguments'] == {
        'kind': 'update', 'release_digest': 'public-42', 'update_track': 'stable'}
    assert result['runtime']['selected_version'] == '0.3.32'
    jsonschema.validate(result, dashboard_schema())


@pytest.mark.parametrize('offered_version', ['0.3.31', '0.3.32'])
def test_public_edition_cannot_offer_an_update_to_an_older_or_equal_version(offered_version):
    model = recipient_with_installed_stable()
    public = release(offered_version, 'other-artifact')
    row, = project_application_dashboard(model, local_subnet_ref='subnet:recipient',
                                        public_stable=public)['positions']
    assert not row['actions']['open']['eligible']
    assert not row['actions'].get('update', {}).get('eligible')
    assert row['actions']['select_release']['eligible']


def test_switching_an_actually_selected_beta_to_stable_keeps_explicit_selection():
    model = recipient_with_installed_stable()
    model['lifecycle']['runtime'].update(release_digest='beta-43', version='0.3.43',
                                        admission_kind='installed_prerelease')
    model['active_release'] = release('0.3.43', 'beta-43')
    model['channels']['prerelease'] = 'beta-43'
    model['prerelease_release'] = model['active_release']
    rows = {r['id']: r for r in project_application_dashboard(model,
        local_subnet_ref='subnet:recipient', public_stable=model['marketplace_release'])['positions']}
    stable = rows['public_stable']
    assert stable['actions']['open']['mode'] == 'switch_and_open'
    assert 'update' not in stable['actions']
    assert rows['public_beta']['active']


def test_busy_transition_disables_selected_edition_update():
    model = recipient_with_installed_stable()
    model['lifecycle']['operation'] = {'operation_id': 'installing', 'status': 'applying'}
    row, = project_application_dashboard(model, local_subnet_ref='subnet:recipient',
        public_stable=model['marketplace_release'])['positions']
    assert row['actions']['update']['eligible'] is False
    assert row['actions']['update']['reason'] == 'RuntimeOperationPending'


def test_installed_beta_survives_removed_public_channel_and_can_upgrade_to_newer_stable():
    model = recipient_with_installed_stable()
    model['installed_release']['lifecycle'] = 'trial'
    model['lifecycle']['runtime']['admission_kind'] = 'installed_prerelease'
    model['lifecycle']['installation'] = {'workspace_release_digest': 'installed-32',
                                        'stable_baseline_present': False}
    result = project_application_dashboard(model, local_subnet_ref='subnet:recipient',
                                         public_stable=model['marketplace_release'])
    rows = {r['id']: r for r in result['positions']}
    assert rows['public_beta']['active']
    assert rows['public_beta']['source'] == 'installed_prerelease'
    assert rows['public_beta']['version'] == '0.3.32'
    assert rows['public_beta']['distribution_status'] == 'installed_only'
    assert not rows['public_beta']['actions']['select_release']['eligible']
    assert result['runtime']['selected_stage'] == 'beta'
    assert rows['public_stable']['actions']['update']['eligible']
    assert rows['public_stable']['actions']['update']['arguments']['update_track'] == 'stable'
    assert 'mode' not in rows['public_stable']['actions']['open']
    assert model['channels'] == {'stable': 'public-42'}


def test_installed_workspace_prerelease_is_visible_as_beta_without_a_trial_source():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['runtime'].update(source='stable_installation', admission_kind='installed_prerelease')
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    beta = next(p for p in value['positions'] if p['id'] == 'private_beta')
    assert beta['version'] == '0.1.48' and beta['active']
    assert value['active_position_id'] == 'private_beta'


def test_old_failed_finalize_does_not_label_a_new_beta_as_stopped():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['operation'] = {'operation_id': 'old', 'action': 'promote_stable',
        'status': 'failed', 'release_digest': 'older-beta', 'execution_status': 'blocked'}
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    assert value['operation'] is None and not value['busy']
    assert value['active_position_id'] == 'private_beta'


def test_finalize_replaces_the_accepted_private_beta_position():
    model = dashboard_model()
    model["channels"] = {"stable": "local-beta"}
    model["lifecycle"]["runtime"]["source"] = "stable_installation"
    model["lifecycle"].pop("transition")
    published = model["marketplace_release"]
    value = project_application_dashboard(model, local_subnet_ref="subnet:owner", public_stable=published)
    positions = {p["id"]: p for p in value["positions"]}
    assert "private_beta" not in positions and "public_beta" not in positions
    assert positions["private_stable"]["version"] == "0.1.48"
    assert positions["public_stable"]["version"] == "0.1.44"
    assert value["active_position_id"] == "private_stable"


def test_private_beta_remains_visible_until_the_exact_acceptance_finishes():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['channels']['prerelease'] = 'local-beta'
    model['prerelease_release'] = model['active_release']
    runtime = model['lifecycle']['runtime']
    runtime.update(source='stable_installation', admission_kind='installed_prerelease')
    operation = model['lifecycle']['operation'] = {'operation_id': 'acceptance', 'action': 'promote_stable',
        'status': 'reconciling', 'candidate_id': 'candidate-48', 'release_digest': 'local-beta'}
    published = model['marketplace_release']
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner', public_stable=published)
    rows = {row['id']: row for row in value['positions']}
    beta = rows['private_beta']
    assert beta['release_digest'] == rows['public_beta']['release_digest'] == 'local-beta'
    assert beta['candidate_id'] == operation['candidate_id']
    assert not beta['active']
    assert all(not button['eligible'] for button in beta['actions'].values())
    assert beta['finalization_blocker'] == 'RuntimeOperationPending'

    model['channels'] = {'stable': 'local-beta'}
    runtime['admission_kind'] = 'stable'
    operation['status'] = 'succeeded'
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner', public_stable=published)
    rows = {row['id']: row for row in value['positions']}
    assert 'private_beta' not in rows and 'public_beta' not in rows
    assert rows['private_stable']['release_digest'] == 'local-beta'
    assert value['active_position_id'] == 'private_stable'


def test_unpublished_private_stable_does_not_manufacture_publication():
    model = dashboard_model()
    model["channels"].pop("prerelease")
    model["local_development"]["source_registry"]["application_catalog_publication"]["release_digest"] = "another-release"
    value = project_application_dashboard(model, local_subnet_ref="subnet:owner")
    assert not any(p["scope"] == "public" for p in value["positions"])


def test_publication_actions_follow_the_private_release_stage():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['candidate']['accepted'] = True
    model['lifecycle']['stable_candidate'] = {'candidate_id':'stable-candidate','release_digest':'stable'}
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner',
        public_stable=release('0.1.40', 'older-public-stable'))
    rows = {row['id']:row for row in value['positions']}
    assert rows['private_beta']['actions']['publish_beta']['eligible']
    assert rows['private_beta']['actions']['publish_beta']['arguments']['candidate_id'] == 'candidate-48'
    stable = rows['private_stable']['actions']
    assert 'publish_beta' not in stable
    assert stable['publish_initial_stable']['eligible']
    assert stable['publish_initial_stable']['tool_id'] == 'applications.development.publish_to_registry'
    assert stable['publish_initial_stable']['arguments'] == {'release_digest':'stable'}


def test_queued_finalize_has_visible_indeterminate_progress_and_no_competing_beta_actions():
    model=dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['actions'].update(deactivate_beta={'eligible':True}, restore_stable={'eligible':True})
    model['lifecycle']['operation']={'operation_id':'confirmation-1','action':'promote_stable',
        'status':'applying','execution_status':'queued','revision':1}
    dashboard=project_application_dashboard(model,local_subnet_ref='subnet:owner')
    assert dashboard['busy']
    assert dashboard['operation']['task']['status']=='queued'
    assert 'progress' not in dashboard['operation']['task']
    beta=next(row for row in dashboard['positions'] if row['id']=='private_beta')
    assert not beta['actions']['remove_beta']['eligible'] and not beta['actions']['restore_stable']['eligible']
    model['lifecycle']['operation']['execution_status']='running'
    model['lifecycle']['transition']={'status':'applying','phase':'adopt_configuration',
        'completed_steps':['protect_and_adopt_data'],'total_steps':3,
        'steps':['protect_and_adopt_data','adopt_configuration','publish_verify']}
    task=project_application_dashboard(model,local_subnet_ref='subnet:owner')['operation']['task']
    assert task['progress']=={'completed':1,'total':3}
    assert [stage['status'] for stage in task['stages']]==['completed','running','pending']


def test_public_beta_can_be_the_same_release_as_private_stable_before_marketplace_promotion():
    model = dashboard_model()
    model['channels'] = {'stable': 'local-beta', 'prerelease': 'local-beta'}
    model['lifecycle']['runtime']['source'] = 'stable_installation'
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner',
                                         public_stable=model['marketplace_release'])
    positions = {p['id']: p for p in value['positions']}
    assert positions['private_stable']['version'] == positions['public_beta']['version'] == '0.1.48'
    assert positions['public_stable']['version'] == '0.1.44'
    assert value['active_position_id'] == 'private_stable'


def test_selected_local_trial_keeps_finalize_when_the_same_beta_is_public():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['revision'] = 'reviewed-lifecycle'
    model['lifecycle']['actions']['promote_stable'] = {'eligible': True}
    model['channels']['prerelease'] = 'local-beta'
    model['prerelease_release'] = model['active_release']

    value = project_application_dashboard(model, local_subnet_ref='subnet:owner')

    positions = {row['id']: row for row in value['positions']}
    assert value['active_position_id'] == 'private_beta'
    assert not positions['public_beta']['active']
    finalize = positions['private_beta']['actions']['finalize']
    assert finalize['eligible']
    assert finalize['tool_id'] == 'applications.lifecycle.finalize'
    assert finalize['arguments'] == {
        'application_id': 'app', 'candidate_id': 'candidate-48',
        'release_digest': 'local-beta', 'expected_revision': 'reviewed-lifecycle',
    }


def test_finalize_reports_root_outage_and_failed_stage_without_resetting_progress():
    model = dashboard_model()
    model['lifecycle']['operation'] = {'operation_id': 'original-finalize', 'action': 'promote_stable',
        'status': 'unknown', 'execution_status': 'blocked',
        'execution_failure': {'code': 'ReleaseServiceUnavailable', 'status_code': 0}}
    model['lifecycle']['transition'] = {'status': 'recovery_required', 'phase': 'publish_verify',
        'completed_steps': ['protect_and_adopt_data', 'adopt_configuration'], 'total_steps': 3,
        'steps': ['protect_and_adopt_data', 'adopt_configuration', 'publish_verify']}
    dashboard = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    task = dashboard['operation']['task']
    assert task['progress'] == {'completed': 2, 'total': 3}
    assert [stage['status'] for stage in task['stages']] == ['completed', 'completed', 'failed']
    assert 'release service is unavailable' in task['error']
    assert dashboard['busy']
    model['lifecycle']['operation']['execution_status'] = 'retrying'
    task = project_application_dashboard(model, local_subnet_ref='subnet:owner')['operation']['task']
    assert task['status'] == 'queued'
    assert 'Retrying automatically' in task['message']
    assert 'error' not in task


def test_exact_public_stable_promotion_retires_its_prerelease_position():
    model = dashboard_model()
    model['channels']['prerelease'] = 'stable'
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner',
                                         public_stable=model['marketplace_release'])
    assert not any(p['id'] == 'public_beta' for p in value['positions'])


def test_retained_beta_remains_visible_while_stable_is_selected():
    model=dashboard_model()
    model['lifecycle']['runtime']={'source':'stable_installation','release_digest':'stable'}
    model['lifecycle']['installation']={'stable_release_digest':'stable','stable_baseline_present':True}
    model['lifecycle']['retained_betas']=[{'candidate_id':'candidate-48','release_digest':'local-beta',
        'version':'0.1.48','availability':'ready','available_at':'2026-11-01T00:00:00+00:00'}]
    model['lifecycle'].pop('transition')
    projected=project_application_dashboard(model,local_subnet_ref='subnet:owner')
    positions={item['id']:item for item in projected['positions']}
    beta=positions['private_beta']
    assert beta['version']=='0.1.48' and beta['active'] is False
    assert beta['available_at']=='2026-11-01T00:00:00+00:00'
    assert beta['actions']['open']['tool_id']=='applications.lifecycle.plan'
    assert beta['actions']['open']['arguments']=={'action':'select_runtime','target_position_id':'private_beta',
        'release_digest':'local-beta','candidate_id':'candidate-48'}
    assert beta['actions']['open']['mode']=='switch_and_open'
    assert projected['active_position_id']=='public_stable'


def test_distinct_private_stable_is_retained_even_if_its_version_matches_public():
    model=dashboard_model()
    model['channels']['stable']='private-digest'
    model['installed_release']=release('0.1.44','private-digest')
    value=project_application_dashboard(model,local_subnet_ref='subnet:owner',public_stable=model['marketplace_release'])
    assert len(value['positions'])==5
    assert next(row for row in value['positions'] if row['id']=='private_stable')['release_digest']=='private-digest'


def test_cached_foreign_development_never_manufactures_private_alpha():
    model=dashboard_model()
    projected=project_application_dashboard(model,local_subnet_ref='subnet:recipient')
    assert all(item['scope']=='public' for item in projected['positions'])


def test_selected_beta_commands_are_reviewable_exact_core_operations():
    from jsonschema import Draft202012Validator, ValidationError
    from adaos.services.applications.dashboard_contract import dashboard_schema
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['actions']['promote_stable'] = {'eligible': True, 'required_capability': 'applications.publish'}
    model['lifecycle']['revision'] = 'exact-lifecycle-revision'
    dashboard = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    Draft202012Validator(dashboard_schema()).validate(dashboard)
    beta = dashboard['positions'][1]
    command = beta['actions']['finalize']
    assert command['eligible'] and command['requires_review']
    assert command['required_capability'] == 'applications.publish'
    assert command['tool_id'] == 'applications.lifecycle.finalize'
    assert command['arguments'] == {'application_id': 'app', 'candidate_id': 'candidate-48',
        'release_digest': 'local-beta', 'expected_revision': 'exact-lifecycle-revision'}
    command['tool_id'] = 'applications.lifecycle.plan'
    with pytest.raises(ValidationError):
        Draft202012Validator(dashboard_schema()).validate(dashboard)
    command['tool_id'] = 'applications.lifecycle.finalize'
    command['arguments'] = {}
    with pytest.raises(ValidationError):
        Draft202012Validator(dashboard_schema()).validate(dashboard)


def test_new_admitted_beta_is_an_update_without_changing_the_observed_selection():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['retained_betas'] = [
        {'candidate_id': 'broken-51', 'release_digest': 'broken', 'version': '0.1.51', 'availability': 'unavailable'},
        {'candidate_id': 'candidate-50', 'release_digest': 'new-beta', 'version': '0.1.50', 'availability': 'ready',
         'available_at': '2026-11-03T10:00:00+00:00'},
        {'candidate_id': 'candidate-48', 'release_digest': 'local-beta', 'version': '0.1.48', 'availability': 'ready'}]
    projection = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    beta = next(row for row in projection['positions'] if row['id'] == 'private_beta')
    assert beta['active'] and beta['version'] == '0.1.48'
    assert beta['update_version'] == '0.1.50'
    assert beta['actions']['update']['arguments'] == {'action': 'select_runtime', 'target_position_id': 'private_beta',
        'release_digest': 'new-beta', 'candidate_id': 'candidate-50'}
    assert projection['active_position_id'] == 'private_beta'
    model['lifecycle']['transition'] = {'status': 'applying'}
    busy = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    assert not next(row for row in busy['positions'] if row['id'] == 'private_beta')['actions']['update']['eligible']


@pytest.mark.parametrize('version', ['0.1.9', '0.1.48', 'unknown'])
def test_older_or_unknown_beta_does_not_offer_an_update(version):
    model = dashboard_model()
    model['lifecycle']['retained_betas'] = [{'candidate_id': 'other', 'release_digest': 'other',
        'version': version, 'availability': 'ready'}]
    beta = project_application_dashboard(model, local_subnet_ref='subnet:owner')['positions'][1]
    assert 'update' not in beta['actions']


def test_dashboard_is_a_declared_contract_with_its_own_freshness_revision():
    from jsonschema import Draft202012Validator
    from adaos.services.applications.dashboard_contract import dashboard_schema
    model=dashboard_model()
    first=project_application_dashboard(model,local_subnet_ref='subnet:owner')
    Draft202012Validator(dashboard_schema()).validate(first)
    model['channels']['prerelease']='new-public-beta'
    model['prerelease_release']=release('0.1.49','new-public-beta')
    second=project_application_dashboard(model,local_subnet_ref='subnet:owner')
    assert second['lifecycle_revision']==first['lifecycle_revision']
    assert second['revision']!=first['revision']


def test_finalize_does_not_replace_the_retired_beta_row_with_an_older_retained_beta():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['channels']['stable'] = 'accepted-49'
    model['active_release'] = model['installed_release'] = release('0.1.49', 'accepted-49')
    model['lifecycle']['runtime'] = {'source': 'stable_installation', 'release_digest': 'accepted-49'}
    model['lifecycle']['retained_betas'] = [{'version': '0.1.48', 'candidate_id': 'old-48',
        'release_digest': 'local-beta', 'availability': 'ready'}]
    projected = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    assert not any(row['id'] == 'private_beta' for row in projected['positions'])
    # An explicit selection of the older retained release must still be factual.
    model['active_release'] = release('0.1.48', 'local-beta')
    model['lifecycle']['runtime'] = {'source': 'local_trial', 'release_digest': 'local-beta'}
    selected = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    assert next(row for row in selected['positions'] if row['id'] == 'private_beta')['active']


def test_stabilized_public_beta_can_only_be_published_from_private_stable():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['stable_candidate'] = {'release_digest': 'stable'}
    model['channels']['prerelease'] = 'stable'
    model['prerelease_release'] = model['marketplace_release']
    projection = project_application_dashboard(model, local_subnet_ref='subnet:owner',
                                               public_stable=release('0.1.40', 'older-public'))
    rows = {row["id"]: row for row in projection["positions"]}
    assert rows["public_stable"]["release_digest"] == "older-public"
    assert rows["public_beta"]["release_digest"] == rows["private_stable"]["release_digest"]
    assert rows["private_stable"]["actions"]["publish_initial_stable"]["eligible"]
    assert "promote_public_stable" not in rows["public_beta"]["actions"]


def test_root_management_stable_stays_private():
    model = dashboard_model()
    model["application"].update(application_id="root_mgmnt", visibility="private")
    model["lifecycle"].pop("transition")
    model["lifecycle"]["stable_candidate"] = {"release_digest": "stable"}
    model["lifecycle"]["runtime"].update(source="stable_installation", release_digest="stable")
    projected = project_application_dashboard(model, local_subnet_ref="subnet:owner", public_channels={
        "stable": {"state": "published", "release": model["marketplace_release"]},
        "prerelease": {"state": "absent"},
    })
    rows = {row["id"]: row for row in projected["positions"]}
    assert projected["active_position_id"] == "private_stable"
    assert "public_stable" not in rows
    assert "publish_initial_stable" not in rows["private_stable"]["actions"]


def test_ineligible_open_has_no_executable_mode_for_adaptive_controls():
    dashboard = project_application_dashboard(dashboard_model(), local_subnet_ref='subnet:owner')
    assert all('mode' not in row['actions']['open'] for row in dashboard['positions']
               if 'open' in row['actions'] and not row['actions']['open']['eligible'])


def test_recipient_keeps_installed_and_selected_identity_when_public_channel_advances():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['installed_release'] = release('0.3.32', 'installed-32')
    model['active_release'] = model['installed_release']
    model['marketplace_release'] = release('0.3.42', 'offered-42')
    model['channels'] = {'stable': 'offered-42'}
    model['lifecycle']['runtime'] = {'version': '0.3.32', 'release_digest': 'installed-32', 'source': 'stable_installation'}
    model['update_available'] = True
    value = project_application_dashboard(model, local_subnet_ref='subnet:recipient')
    assert value['runtime']['installed_version'] == value['runtime']['selected_version'] == '0.3.32'
    assert value['runtime']['update_available']
    assert value['positions'][0]['version'] == '0.3.42'
    assert value['active_position_id'] is None
    assert not value['positions'][0]['actions']['open']['eligible']
    assert value['positions'][0]['actions']['update']['arguments']['release_digest'] == 'offered-42'


def test_dashboard_retains_specific_runtime_and_blocked_plan_causes():
    model = dashboard_model()
    model['runtime_revisions']['selected_components'] = [{'component_ref':'skill:shared', 'status':'drift',
        'reasons':['version_mismatch'], 'expected':{'version':'0.1.7'}, 'observed':{'version':'0.1.8'}}]
    model['lifecycle']['operation'] = {'operation_id':'op', 'status':'planned',
        'review':{'purpose':'restore_runtime', 'can_apply':False, 'conflicts':[{'component_ref':'skill:shared'}]}}
    value = project_application_dashboard(model, local_subnet_ref='subnet:recipient')
    assert value['runtime_issues'][0]['observed_version'] == '0.1.8'
    assert not value['plan_review']['can_apply']
    assert value['plan_review']['conflicts'][0]['component_ref'] == 'skill:shared'
    assert value['diagnostic'] == 'shared_component_changed'
    assert not value['actions']['review_repair']['eligible']


def test_missing_runtime_offers_review_of_exact_installed_release_without_activating_it():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['installed_release'] = release('0.10.28', 'stable')
    model['lifecycle']['runtime'] = {'version':'0.10.28', 'release_digest':'stable', 'source':'stable_installation'}
    model['runtime_revisions']['selected_components'] = [{'component_ref':'skill:required', 'status':'drift',
        'reasons':['runtime_not_ready'], 'expected':{'version':'1.0.0'}, 'observed':{}}]
    value = project_application_dashboard(model, local_subnet_ref='subnet:recipient')
    assert value['diagnostic'] == 'component_not_running'
    assert value['actions']['review_repair']['eligible']
    assert value['actions']['review_repair']['arguments'] == {'kind':'update', 'release_digest':'stable'}
    assert value['actions']['review_repair']['requires_review']


def test_installed_release_repair_survives_healthy_selected_beta_in_another_webspace():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['installed_release'] = release('0.1.44', 'stable')
    model['runtime_revisions']['stable'] = {'components': [{'component_ref': 'skill:shared',
        'status': 'drift', 'reasons': ['package_digest_mismatch']}]}
    model['runtime_revisions']['selected_components'] = [{'component_ref': 'skill:shared', 'status': 'aligned'}]
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    assert value['runtime_issues'] == []
    assert value['actions']['review_repair']['eligible']
    assert value['actions']['review_repair']['arguments']['release_digest'] == 'stable'


def test_beta_row_names_the_stable_acceptance_blocker():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['lifecycle']['actions']['promote_stable'] = {'eligible': False, 'reason': 'TrialPackageUnavailable'}
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    beta = next(row for row in value['positions'] if row['id'] == 'private_beta')
    assert not beta['actions']['finalize']['eligible']
    assert beta['finalization_blocker'] == 'TrialPackageUnavailable'


def test_expired_beta_offers_exact_stable_repair_when_the_fallback_has_drift():
    model = dashboard_model()
    model['lifecycle'].pop('transition')
    model['installed_release'] = release('0.1.44', 'stable')
    model['lifecycle']['runtime'].update(admission='expired', reason='TrialExpired')
    model['runtime_revisions']['stable'] = {
        'release_digest': 'stable', 'status': 'drift',
        'components': [{'component_ref': 'skill:shared', 'status': 'drift', 'reasons': ['package_digest_mismatch']}],
    }
    value = project_application_dashboard(model, local_subnet_ref='subnet:owner')
    positions = {row['id']: row for row in value['positions']}
    assert positions['private_beta']['availability'] == 'expired'
    stable = next(row for row in positions.values() if row['stage'] == 'stable' and row['release_digest'] == 'stable')
    assert stable['availability'] == 'unavailable'
    assert stable['actions']['open']['reason'] == 'StableSourceChanged'
    assert value['actions']['review_repair']['arguments']['release_digest'] == 'stable'
