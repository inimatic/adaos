"""Synthetic lifecycle observations never touch live runtimes or accounts."""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from adaos.domain.application import RuntimeSelection
from adaos.services.applications.lifecycle import ApplicationLifecycleService
from adaos.services.applications.runtime_channel import RuntimeChannelObservation, RuntimeChannelSnapshot


DIGEST = "sha256:" + "a" * 64


@pytest.mark.parametrize('status, selected_digest, selected_at, expected', [
    ('failed', 'other', '2026-11-16T12:00:00Z', True),
    ('failed', DIGEST, '2026-11-16T12:00:00Z', False),
    ('failed', 'other', '2026-11-16T10:00:00Z', False),
    ('unknown', 'other', '2026-11-16T12:00:00Z', False),
    ('failed', 'other', None, False),
])
def test_failure_supersession_requires_a_later_committed_different_edition(status, selected_digest, selected_at, expected):
    from adaos.services.applications.lifecycle import _operation_superseded_by_selection
    operation = SimpleNamespace(status=status,plan={'release_digest':DIGEST},updated_at='2026-11-16T11:00:00Z')
    selected = SimpleNamespace(release_digest=selected_digest,updated_at=selected_at)
    assert _operation_superseded_by_selection(operation,selected) is expected


@pytest.mark.parametrize('source,target,expected_revision,purpose', [
    ('1.0.0','1.1.0',1,'update'), ('1.1.0','1.1.0',2,'restore_runtime'),
    ('1.1.0','1.1.0',1,'update'), (None,None,None,'update')])
def test_review_uses_captured_source_not_the_current_installation(source, target, expected_revision, purpose):
    from adaos.services.applications.lifecycle import _operation_review
    operation = SimpleNamespace(kind='update', expected_revision=expected_revision,
        plan={'release_digest':DIGEST,'source_version':source,'target_version':target})
    baseline = SimpleNamespace(installed_release_digest=DIGEST, revision=2)
    assert _operation_review(operation, baseline)['purpose'] == purpose


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    from adaos.services.applications import lifecycle as module
    app = SimpleNamespace(application_id="sample", legacy_project_id="sample", protection={})
    selected = RuntimeSelection(application_id="sample", webspace_id="desktop", source="local_trial",
                                runtime_root_ref="trial:sample-trial", release_digest=DIGEST, revision=2)
    candidate = SimpleNamespace(project_id="sample", release_digest=DIGEST, status="accepted",
                                digest=DIGEST, package_digest=DIGEST)
    activation = {"status": "completed", "expires_at": "2026-10-28T21:00:00+00:00",
                  "candidate_ref": {"candidate_id": "sample-trial", "release_digest": DIGEST}}
    store = SimpleNamespace(get_application=lambda _: app, list_runtime_selections=lambda: (selected,),
        list_application_runtime_selections=lambda _: (selected,),
        read_application_runtime_channel=lambda app_id: RuntimeChannelSnapshot.from_legacy(app_id, (selected,)),
        list_installations=lambda: (),
        get_installation=lambda _: (_ for _ in ()).throw(FileNotFoundError()),
        get_release=lambda *_: SimpleNamespace(project_release=SimpleNamespace(version="1.0.0")),
        list_operations=lambda *args, **kwargs: (),
        latest_application_operation=lambda *args, **kwargs: None)
    store.observe_application_runtime_channel = lambda app_id: RuntimeChannelObservation(
        store.read_application_runtime_channel(app_id))
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(module.CandidateStore, "load", lambda *_: candidate)
    monkeypatch.setattr(module.TrialActivationStore, "load", lambda *_: activation)
    return ApplicationLifecycleService(owner, store=store), activation, candidate, store


def test_beta_only_is_installed_and_observed_without_builder_workflow(lifecycle, tmp_path):
    service, _, _, _ = lifecycle
    before = set(tmp_path.rglob("*"))
    model = service.snapshot("sample", now=datetime(2026, 10, 26, tzinfo=timezone.utc))
    assert model["installation"] == {"present": True, "beta_only": True,
        "stable_baseline_present": False, "stable_release_digest": None, "stable_version": None,
        "workspace_baseline_present": False, "workspace_release_digest": None}
    assert model["candidate"]["accepted"] and model["actions"]["uninstall"]["eligible"]
    assert model["runtime"]["admission"] == "admitted"
    assert set(tmp_path.rglob("*")) == before


def test_publisher_stable_candidate_is_available_without_local_installation(lifecycle):
    service, _, candidate, store = lifecycle
    store.read_application_runtime_channel = lambda app_id: RuntimeChannelSnapshot.from_legacy(app_id, ())
    store.get_channels = lambda _: {'channels': {'stable': DIGEST}}
    release = SimpleNamespace(release_digest=DIGEST, accepted_candidate_id='exact-stable',
                              project_release=SimpleNamespace(version='1.0.0'))
    store.get_release = lambda *_: release
    candidate.candidate_id = 'exact-stable'
    observed = service.snapshot('sample')
    assert observed['stable_candidate']['release_digest'] == DIGEST
    assert observed['stable_candidate']['candidate_id'] == 'exact-stable'
    assert not observed['installation']['present']


@pytest.mark.parametrize("day, admission, reason", [(27, "expiring", "TrialExpiring"),
                                                  (29, "expired", "TrialExpired")])
def test_acceptance_does_not_waive_trial_expiry(lifecycle, day, admission, reason):
    service, _, _, _ = lifecycle
    model = service.snapshot("sample", now=datetime(2026, 10, day, tzinfo=timezone.utc))
    assert model["candidate"]["accepted"]
    assert model["runtime"]["admission"] == admission
    assert model["runtime"]["reason"] == reason
    assert model["actions"]["open"]["eligible"] is (admission == "expiring")


def test_unplaced_selected_beta_observes_expiry_and_edition_review_revision(lifecycle):
    service, _, _, store = lifecycle
    original = store.read_application_runtime_channel("sample")
    unplaced = original.with_edition(original.selected_edition, ())
    store.read_application_runtime_channel = lambda _: unplaced
    observed = datetime(2026, 10, 29, tzinfo=timezone.utc)
    model = service.snapshot("sample", now=observed)
    assert model["runtime"]["selected"] is True
    assert model["runtime"]["selected_edition"] == unplaced.selected_edition.to_dict()
    assert model["runtime"]["channel_cut"] == unplaced.review_payload()
    assert model["runtime"]["webspace_ids"] == [] and model["runtime"]["selections"] == []
    assert model["runtime"]["placed_here"] is False
    assert model["runtime"]["admission"] == "expired" and not model["actions"]["open"]["eligible"]
    reselected = unplaced.with_edition(None, ()).with_edition(unplaced.selected_edition, ())
    store.read_application_runtime_channel = lambda _: reselected
    assert reselected.placements == unplaced.placements
    assert service.snapshot("sample", now=observed)["revision"] != model["revision"]


def test_mismatched_candidate_is_not_claimed_as_selected_acceptance(lifecycle):
    service, _, candidate, _ = lifecycle
    candidate.project_id = "unrelated"
    model = service.snapshot("sample")
    assert model["candidate"]["reason"] == "CandidateUnavailable"
    assert not model["candidate"]["accepted"]
    assert not model["actions"]["retain_local_beta"]["eligible"]


def test_authorization_is_not_granted_by_action_eligibility(lifecycle):
    model = lifecycle[0].snapshot("sample", now=datetime(2026, 10, 26, tzinfo=timezone.utc))
    assert all(a["requires_authorization"] for a in model["actions"].values())
    assert model["actions"]["uninstall"]["required_capability"] == "applications.apply"


def test_snapshot_matches_versioned_browser_contract(lifecycle):
    import json
    from pathlib import Path
    import jsonschema

    schema = json.loads((Path(__file__).parents[1] / "src/adaos/abi/application.lifecycle.v1.schema.json").read_text())
    current = lifecycle[0].snapshot("sample")
    jsonschema.validate(current, schema)
    # Older v1 snapshots lack the optional transition and test recovery observations.
    current.pop('transition')
    current.pop('test_recovery')
    jsonschema.validate(current, schema)


def test_unknown_integrity_does_not_invent_verified_package_health(lifecycle):
    model = lifecycle[0].snapshot("sample", now=datetime(2026, 10, 26, tzinfo=timezone.utc))
    assert model["runtime"]["integrity"] == "not_checked"
    model = lifecycle[0].snapshot("sample", runtime_revisions={"status": "drift"},
                                  now=datetime(2026, 10, 26, tzinfo=timezone.utc))
    assert not model["actions"]["open"]["eligible"]
