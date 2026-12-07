import json
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from adaos.domain.artifact_release import ArtifactSourceRef
from adaos.services.agent_context import get_ctx
from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore, build_artifact_package
from adaos.services.builder import trial_review_actions, trial_reviews
from adaos.services.builder.trial_presentation import sealed_skill_modal
from adaos.services.component_updates import ComponentUpdateService, _notice_id


VIEW = "provider.status"
MODAL = "provider_status_modal"


def ui():
    return {"apps": [{"action": {"navigate": VIEW}, "launchModal": MODAL}],
            "interface": {"defaultView": VIEW, "views": {VIEW: {"surfaces": ["modal"]}}},
            "registry": {"modals": {MODAL: {"schema": {"interface": {"defaultRoute": "status",
                          "routes": {"status": {"view": VIEW}}}}}}}}


def bundle(tmp_path, webui):
    source = tmp_path / "source"
    source.mkdir()
    (source / "skill.yaml").write_text("name: provider\nversion: 0.1.38\n", encoding="utf-8")
    (source / "webui.json").write_text(json.dumps(webui), encoding="utf-8")
    built = build_artifact_package(source, kind="skill", source_ref=ArtifactSourceRef(
        forge="github", repository="org/repo", revision="a"*40, path_scope=("skills/provider/",)))
    ContentAddressedPackageStore(tmp_path / "artifact_pipeline/packages").put(built.archive_bytes)
    return {"candidate_ref": {"candidate_id": "candidate-me", "package_digest": built.ref.digest,
                              "release_digest": "sha256:" + "b"*64},
            "status": "active", "audience": "owner", "package_refs": [built.ref.to_dict()],
            "expires_at": (datetime.now(timezone.utc) + timedelta(days=2)).isoformat(),
            "project_ref": {"kind": "skill", "id": "test-subscriptions"},
            "target": {"scenario_id": "test-subscriptions", "webspace_id": "desk", "subnet_id": "sn_01", "zone": "lo"}}


@pytest.mark.parametrize("invalid", ["two_modals", "old_registry", "missing_route", "wrong_view", "different_skill", "external_url"])
def test_unproven_skill_review_is_withheld(tmp_path, invalid):
    doc = ui()
    if invalid == "two_modals":
        doc["registry"]["modals"]["also"] = deepcopy(doc["registry"]["modals"][MODAL])
        doc["apps"].append({"action": {"navigate": VIEW}, "launchModal": "also"})
    elif invalid == "old_registry":
        doc["registry"]["modals"] = [MODAL]
    elif invalid == "missing_route":
        doc["registry"]["modals"][MODAL]["schema"]["interface"]["routes"] = [VIEW]
    elif invalid == "wrong_view":
        doc["apps"][0]["action"]["navigate"] = "other.view"
    elif invalid == "external_url":
        doc["apps"][0]["action"] = {"url": "https://example.com", "openModal": MODAL}
    activation = bundle(tmp_path, doc)
    if invalid == "different_skill":
        activation["package_refs"][0]["artifact_id"] = "other"
    assert sealed_skill_modal(tmp_path, activation) is None


@pytest.mark.parametrize("action", ["openModal", "launchModal", "navigate"])
def test_native_registry_entrypoints_accept_colons_and_opaque_ids(tmp_path, action):
    view = "skill:résumé." + "a" * 170
    modal = "provider:stats"
    route = "route:details"
    doc = {"interface": {"defaultView": view, "views": {view: {}}},
           "registry": {"modals": {modal: {"interface": {"routes": {route: {"view": view}}, "defaultRoute": route}}}},
           "apps": [{"launchModal": modal} if action == "launchModal" else
                    {"action": {action: view if action == "navigate" else modal}}]}
    activation = bundle(tmp_path, doc)
    result = sealed_skill_modal(tmp_path, activation)
    assert result["modal_id"] == modal and result["view_id"] == view


def test_exact_skill_review_survives_restart_on_host_outside_the_project(tmp_path, monkeypatch):
    a = bundle(tmp_path, ui())
    ctx = get_ctx()
    subnet = trial_review_actions.current_subnet_id(ctx)
    a["target"]["subnet_id"] = subnet
    ref = a["candidate_ref"]
    app = SimpleNamespace(publisher_ref="subnet:" + subnet, entrypoints=[
        {"presentation_ref": "skill:secondary"}, {"presentation_ref": "skill:provider"}])
    selected = SimpleNamespace(source="local_trial", release_digest=ref["release_digest"], runtime_root_ref="trial:provider")
    release = SimpleNamespace(accepted_candidate_id=ref["candidate_id"])
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_application", lambda *_: app)
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_runtime_selection", lambda *_: selected)
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_release", lambda *_: release)
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_verified_release_projection",
                        lambda *_: {"accepted_candidate_id": ref["candidate_id"], "version": "0.1.22"})
    monkeypatch.setattr(trial_reviews.CandidateStore, "load", lambda *_: SimpleNamespace(**ref, status="accepted"))
    monkeypatch.setattr(trial_reviews.TrialActivationStore, "load", lambda *_: a)
    t = {"candidate_id": ref["candidate_id"], "candidate_digest": ref["package_digest"], "release_digest": ref["release_digest"],
         "version": "0.1.22", "status": "trial"}
    ready = {"ok": True, "mode": "immutable_candidate_trial_workspace", "trial": t, "activation": a,
             "source_kind": "builder_local_trial", "runtime_selection": {"application_id": "subscription-app",
                 "source": "local_trial", "runtime_root_ref": selected.runtime_root_ref}}
    session = {"object_type": "skill", "object_id": "provider", "change_set_id": "change-provider"}
    before = ComponentUpdateService(tmp_path)
    def record():
        return before.record_aprobation(component_type="skill", component_id="provider", webspace_id="desk",
            aprobation=ready, ticket_ids=["ticket"], builder_session=session)
    nid = record()["notice_id"]
    service = ComponentUpdateService(tmp_path)
    # Older Core retained an immutable skill Trial as a scenario-only source.
    # Startup replays its own journal and recreates exactly one addressed PA.
    state = service._read()
    state["review_sources"][ref["candidate_id"]].pop("presentation")
    service._write(state)
    old_session = tmp_path / "builder/automation/skill.provider.json"
    old_session.parent.mkdir(parents=True)
    old_session.write_text(json.dumps({**session, "completion_readiness": {"aprobation": ready}}), encoding="utf-8")
    assert service.trial_review(nid) is None
    notices = service.reconcile_trial_reviews(ctx, recover=True)
    assert len(notices) == 1 and ComponentUpdateService(tmp_path).reconcile_trial_reviews(ctx, recover=True) == notices
    assert service.has_owner_review(nid, ref["candidate_id"])
    page = service.trial_review_page(nid, subnet_id=subnet, actor="user:" + subnet)
    assert page["review"]["candidate_ref"] == ref and page["review"]["target"]["scenario_id"] == "web_desktop"
    assert page["review"]["presentation"] == {"kind": "skill_modal", "component": {"type": "skill", "id": "provider"},
                                             "modal_id": MODAL, "view_id": VIEW}
    assert page["notice"]["review_source"]["ticket_ids"] == ["ticket"]
    assert not service.has_owner_review(_notice_id("scenario", "test-subscriptions", ref["candidate_id"]), ref["candidate_id"])
    assert not service.trial_review_page(nid, actor="another", subnet_id="sn_other")
    app.entrypoints.append({"presentation_ref": "skill:provider"})
    assert not service.trial_review(nid)
    app.entrypoints.pop()
    t.update(status="reviewed", decision="accept_result")
    record()
    old_session.write_text(json.dumps({**session, "completion_readiness": {"aprobation": ready}}), encoding="utf-8")
    assert service.reconcile_trial_reviews(ctx, recover=True) == []
    outcome = service.trial_review_page(nid, actor="user:" + subnet, subnet_id=subnet, include_outcome=True)["outcome"]
    assert outcome["state"] == "reviewed" and outcome["presentation"] == page["review"]["presentation"]
    assert outcome["target"] == page["review"]["target"] and "stable_destination" not in outcome
    selected.source = "stable_installation"
    monkeypatch.setattr(trial_reviews.ApplicationStore, "get_installation", lambda *_: SimpleNamespace(
        status="active", installed_release_digest=ref["release_digest"]))
    stable = service.trial_review_page(nid, actor="user:" + subnet, subnet_id=subnet, include_outcome=True)["outcome"]
    assert stable["state"] == "stable" and stable["presentation"] == page["review"]["presentation"]
    assert stable["stable_destination"]["expected_scenario_id"] == "web_desktop"
    assert stable["stable_destination"]["trial_review_id"] == nid
