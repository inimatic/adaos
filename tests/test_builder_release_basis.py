from types import SimpleNamespace
import json

import pytest

from adaos.services.builder import release_basis


@pytest.fixture
def installed(monkeypatch):
    app = SimpleNamespace(application_id="management", legacy_project_id="desktop")
    installation = SimpleNamespace(installed_release_digest="sha256:current", status="active", revision=4)
    channels = {"stable": "sha256:current"}
    store = SimpleNamespace(list_applications=lambda: [app], get_installation=lambda _id: installation,
        get_channels=lambda _id: {"channels": channels.copy()}, list_runtime_selections=lambda: [])
    monkeypatch.setattr(release_basis, "get_application_service", lambda _: SimpleNamespace(store=store))
    return installation, channels


def test_actual_application_basis_is_independent_of_older_workflow_delivery(tmp_path, installed):
    captured = release_basis.capture(tmp_path, "desktop")
    assert captured["basis"]["installation"]["release_digest"] == "sha256:current"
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
    channels["stable"] = "sha256:current"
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
                                   "removed_desktop", "changed_channel", "other_candidate", "wrong_package"])
def test_reviewed_trial_only_carries_its_own_selection_rollback_into_the_successor(tmp_path, installed, monkeypatch, drift):
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    _, channels = installed
    store = release_basis.get_application_service(tmp_path).store
    first = {"application_id": "management", "webspace_id": "desktop", "revision": 7, "updated_at": "t1",
             "source": "local_trial", "release_digest": "beta", "runtime_root_ref": "trial:candidate17"}
    other = {**first, "webspace_id": "dev1", "source": "stable_installation",
             "release_digest": "sha256:current", "runtime_root_ref": "workspace"}
    rows = [first, other]
    monkeypatch.setattr(store, "list_runtime_selections", lambda: [
        SimpleNamespace(application_id=r["application_id"], to_dict=r.copy) for r in rows
    ])
    before = release_basis.capture(tmp_path, "desktop")
    subject = {"candidate_id": "candidate17", "package_digest": "pkg"}
    ref = {**subject, "release_digest": "beta"}
    monkeypatch.setattr(TrialActivationStore, "load", lambda *_: {"status": "detached", "rollback": {"status": "rolled_back"},
                        "candidate_ref": ref, "release_ref": {"project_id": "desktop"}})
    rows[0] = {**first, "source": "stable_installation", "runtime_root_ref": "workspace", "release_digest": "sha256:current",
               "revision": 8, "updated_at": "t2"}
    if drift == "other_desktop":
        rows[1] = {**other, "revision": 8}
    elif drift == "second_revision":
        rows[0]["revision"] += 1
    elif drift == "different_stable":
        rows[0]["release_digest"] = "elsewhere"
    elif drift == "removed_desktop":
        rows.pop()
    elif drift == "changed_channel":
        channels["stable"] = "elsewhere"
    elif drift == "other_candidate":
        ref["candidate_id"] = "candidate18"
    elif drift == "wrong_package":
        ref["package_digest"] = "other"
    successor = release_basis.reviewed_trial_successor(tmp_path, before["ref"], subject)
    if drift is None:
        expected = release_basis.capture(tmp_path, "desktop")
        assert successor == {"ref": expected["ref"], "digest": expected["digest"]}
        assert successor["ref"] != before["ref"]
    else:
        assert successor is None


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
