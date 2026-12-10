from types import SimpleNamespace
from dataclasses import replace
import json

import pytest

from adaos.services.builder import release_basis
from adaos.domain.application import RuntimeSelection, SelectedRuntimeEdition
from adaos.services.applications.runtime_channel import RuntimeChannelSnapshot

STABLE_DIGEST = "sha256:" + "a" * 64
BETA_DIGEST = "sha256:" + "b" * 64
OTHER_DIGEST = "sha256:" + "c" * 64


@pytest.fixture
def installed(monkeypatch):
    app = SimpleNamespace(application_id="management", legacy_project_id="desktop")
    installation = SimpleNamespace(installed_release_digest=STABLE_DIGEST, status="active", revision=4)
    channels = {"stable": STABLE_DIGEST}
    store = SimpleNamespace(list_applications=lambda: [app], get_installation=lambda _id: installation,
        get_channels=lambda _id: {"channels": channels.copy()},
        list_source_applications=lambda kind, identity: [app] if (kind, identity) == ("project", "desktop") else [],
        read_application_runtime_channel=lambda identity: RuntimeChannelSnapshot.from_legacy(identity, ()))
    monkeypatch.setattr(release_basis, "get_application_service", lambda _: SimpleNamespace(store=store))
    return installation, channels


def test_actual_application_basis_is_independent_of_older_workflow_delivery(tmp_path, installed):
    captured = release_basis.capture(tmp_path, "desktop")
    assert captured["basis"]["installation"]["release_digest"] == STABLE_DIGEST
    change = {"delivery": {"release_digest": "sha256:old"}, "runs": [
        {"activity": "plan_change_set", "input_refs": [captured["ref"]]}]}
    release_basis.require_change_basis(tmp_path, change)


def test_new_work_pins_the_adopted_source_and_existing_work_keeps_its_reviewed_basis(tmp_path, installed):
    from adaos.services.applications.source_alignment import basis_path

    app, = release_basis.get_application_service(tmp_path).store.list_applications()
    app.publisher_ref = "subnet:publisher"
    previous = release_basis.capture(tmp_path, "desktop")
    path = basis_path(tmp_path, app)
    path.parent.mkdir(parents=True)
    record = {"release_digest": "stable", "source_commit": "first", "result_digest": "inventory"}
    path.write_text(json.dumps(record))
    current = release_basis.capture(tmp_path, "desktop")
    assert current["basis"]["development_source_basis"] == record
    release_basis.require_current(tmp_path, previous["ref"])
    path.write_text(json.dumps({**record, "source_commit": "next"}))
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, current["ref"])


def test_installation_or_channel_change_invalidates_retained_basis(tmp_path, installed):
    installation, channels = installed
    before = release_basis.capture(tmp_path, "desktop")
    channels["stable"] = "sha256:successor"
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, before["ref"])
    channels["stable"] = STABLE_DIGEST
    installation.revision += 1
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, before["ref"])


def test_unchanged_basis_reuse_and_tampered_receipt_rejection(tmp_path, installed):
    before = release_basis.capture(tmp_path, "desktop")
    assert release_basis.require_current(tmp_path, before["ref"])["digest"] == before["digest"]
    path = tmp_path / "builder/implementation-bases" / (before["digest"][7:] + ".json")
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["channels"]["stable"] = "sha256:forged"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ValueError, match="integrity"):
        release_basis.require_current(tmp_path, before["ref"])


def test_legacy_workflow_does_not_acquire_an_invented_basis(tmp_path):
    before = set(tmp_path.iterdir())
    release_basis.require_change_basis(tmp_path, {"runs": [{"activity":"plan_change_set", "input_refs":[]}]})
    assert set(tmp_path.iterdir()) == before


@pytest.mark.parametrize("drift", [None, "other_desktop", "second_revision", "different_stable",
                                   "removed_desktop", "changed_channel", "other_candidate", "wrong_package",
                                   "edition_aba", "placement_aba"])
def test_reviewed_trial_only_carries_its_own_selection_rollback_into_the_successor(tmp_path, installed, monkeypatch, drift):
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    _, channels = installed
    store = release_basis.get_application_service(tmp_path).store
    edition = SelectedRuntimeEdition("management", "local_trial", BETA_DIGEST, "trial:candidate17", 3)
    first = edition.place("desktop", revision=7)
    other = edition.place("dev1", revision=5)
    source = RuntimeChannelSnapshot("management", 3, edition, (first, other), 8)
    current = [source]
    monkeypatch.setattr(store, "read_application_runtime_channel", lambda _: current[0])
    before = release_basis.capture(tmp_path, "desktop")
    subject = {"candidate_id": "candidate17", "package_digest": "pkg"}
    ref = {**subject, "release_digest": BETA_DIGEST}
    monkeypatch.setattr(TrialActivationStore, "load", lambda *_: {"status": "detached", "rollback": {"status": "rolled_back"},
                        "candidate_ref": ref, "release_ref": {"project_id": "desktop"}})
    target = SelectedRuntimeEdition("management", "stable_installation",
        OTHER_DIGEST if drift == "different_stable" else STABLE_DIGEST, "workspace", 4)
    rows = [target.place(item.webspace_id, revision=item.revision + 1) for item in source.placements]
    if drift == "other_desktop":
        rows[1] = replace(rows[1], revision=rows[1].revision + 1)
    elif drift == "second_revision":
        rows[0] = replace(rows[0], revision=rows[0].revision + 1)
    elif drift == "removed_desktop":
        rows.pop()
    elif drift == "changed_channel":
        channels["stable"] = "elsewhere"
    elif drift == "other_candidate":
        ref["candidate_id"] = "candidate18"
    elif drift == "wrong_package":
        ref["package_digest"] = "other"
    target_cut = source.with_edition(target, rows)
    if drift == "edition_aba":
        target_cut = replace(target_cut, edition_revision=target_cut.edition_revision + 1,
                             selected_edition=replace(target_cut.selected_edition, revision=target_cut.edition_revision + 1))
    elif drift == "placement_aba":
        target_cut = replace(target_cut, placements_revision=target_cut.placements_revision + 2)
    current[0] = target_cut
    successor = release_basis.reviewed_trial_successor(tmp_path, before["ref"], subject)
    if drift is None:
        expected = release_basis.capture(tmp_path, "desktop")
        assert successor == {"ref": expected["ref"], "digest": expected["digest"]}
        assert successor["ref"] != before["ref"]
    else:
        assert successor is None


def test_reviewed_unplaced_trial_successor_and_stale_empty_basis(tmp_path, installed, monkeypatch):
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
    store = release_basis.get_application_service(tmp_path).store
    edition = SelectedRuntimeEdition("management", "local_trial", BETA_DIGEST, "trial:candidate17", 6)
    before_cut = RuntimeChannelSnapshot("management", 6, edition, (), 11)
    current = [before_cut]
    monkeypatch.setattr(store, "read_application_runtime_channel", lambda _: current[0])
    before = release_basis.capture(tmp_path, "desktop")
    assert before["basis"]["selections"] == []
    subject = {"candidate_id": "candidate17", "package_digest": "pkg"}
    monkeypatch.setattr(TrialActivationStore, "load", lambda *_: {"status": "detached",
        "rollback": {"status": "rolled_back"}, "candidate_ref": {**subject, "release_digest": BETA_DIGEST},
        "release_ref": {"project_id": "desktop"}})
    current[0] = before_cut.with_edition(
        SelectedRuntimeEdition("management", "stable_installation", STABLE_DIGEST, "workspace", 7), ())
    successor = release_basis.reviewed_trial_successor(tmp_path, before["ref"], subject)
    assert successor is not None
    observed = release_basis.capture(tmp_path, "desktop")
    assert successor["digest"] == observed["digest"]
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, before["ref"])
    current[0] = current[0].with_edition(edition, ())
    assert current[0].placements == before_cut.placements
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, before["ref"])


@pytest.mark.parametrize("has_beta", [False, True])
def test_registered_application_without_installation_can_pin_its_first_release_basis(
    tmp_path, installed, monkeypatch, has_beta,
):
    installation, channels = installed
    channels.clear()
    if has_beta:
        channels["prerelease"] = "sha256:beta"
    store = release_basis.get_application_service(tmp_path).store

    def not_installed(_application_id):
        raise FileNotFoundError("ApplicationInstallation not found")

    monkeypatch.setattr(store, "get_installation", not_installed)
    before = release_basis.capture(tmp_path, "desktop")
    assert before["basis"]["application_id"] == "management"
    assert before["basis"]["installation"] is None
    assert before["basis"]["channels"] == channels
    assert release_basis.require_current(tmp_path, before["ref"])["digest"] == before["digest"]

    channels["prerelease"] = "sha256:new-beta"
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, before["ref"])
    channels.pop("prerelease")
    if has_beta:
        channels["prerelease"] = "sha256:beta"
    monkeypatch.setattr(store, "get_installation", lambda _id: installation)
    with pytest.raises(ValueError, match="rebase"):
        release_basis.require_current(tmp_path, before["ref"])
