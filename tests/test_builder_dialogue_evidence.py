from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.builder import dialogue_application, dialogue_research


def _webui():
    return {"ui": {"application": {"desktop": {"pageSchema": {
        "id": "recipes", "title": "Recipes", "initialState": {"private_note": "do-not-export"},
        "widgets": [
            {"id": "sections", "type": "ui.actions", "config": {"actions": [{"label": "Week"}, {"label": "Recipes"}]}},
            {"id": "inventory", "type": "ui.form", "title": "Stock", "config": {"fields": [{"label": "Quantity"}]}},
        ]}}}}}


def test_ui_outline_has_scoped_static_controls_not_private_state():
    evidence = dialogue_application.outline(_webui(), project_ref="scenario:recipes", revision="0.3.1",
        source_ref="release:sha256:" + "a"*64, edition="Selected package")
    text = " ".join(row["summary"] for row in evidence)
    assert "Week" in text and "Stock" in text and "Quantity" in text
    assert "do-not-export" not in text
    assert all(row["revision"] == "0.3.1" and row["source_ref"].startswith("release:") for row in evidence)


def test_installed_app_version_is_not_current_workflow_or_component_version(tmp_path, monkeypatch):
    import json
    from adaos.sdk import applications, navigation
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.services.builder.workbench import BuilderWorkbenchService
    digest = "sha256:" + "a"*64
    package_digest = "sha256:" + "b"*64
    application = SimpleNamespace(application_id="app_recipes", legacy_project_id="home_recipes")
    release = SimpleNamespace(project_release=SimpleNamespace(components=[
        SimpleNamespace(kind="scenario", artifact_id="recipes", version="0.3.1", digest=package_digest)]))
    store = SimpleNamespace(get_release=lambda app, ref: release if ref == digest else pytest.fail("wrong edition"))
    plans = SimpleNamespace(state_dir=tmp_path, applications=store)
    package_path = ContentAddressedPackageStore(tmp_path / "artifact_pipeline/packages").package_path(package_digest)
    package_path.parent.mkdir(parents=True)
    package_path.write_bytes(b"test fixture")
    monkeypatch.setattr(dialogue_application, "_verified_webui", lambda *args: _webui())
    monkeypatch.setattr(applications, "get_lifecycle", lambda *_args, **kw: {
        "runtime": {"selected": True, "version": "0.1.1", "release_digest": digest,
                    "source": "stable_installation", "admission": "admitted"},
        "installation": {"stable_version": "0.1.1", "stable_release_digest": digest},
        "actions": {"open": {"eligible": True}}})
    monkeypatch.setattr(navigation, "runtime_scope", lambda: {"zone": "ru", "subnet_id": "sn_recipes"})
    alpha = tmp_path / "alpha"
    alpha.mkdir()
    new_ui = _webui()
    new_ui["ui"]["application"]["desktop"]["pageSchema"]["title"] = "New Alpha"
    (alpha / "scenario.yaml").write_text("version: 0.3.2\n", encoding="utf-8")
    (alpha / "webui.json").write_text(json.dumps(new_ui), encoding="utf-8")
    (alpha / "project.yaml").write_text("id: home_recipes\nversion: 0.1.1\n", encoding="utf-8")
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(
        project_root=lambda *_: alpha, current_prototype_revision=lambda *_: "004",
        lifecycle_state=lambda *_: {"publication": {"current_version": "0.2.3",
            "release_record": {"project_id": "recipes"}, "published_at": "2026-09-01T20:13:19Z"}}))
    monkeypatch.setattr(PrototypeHistoryService, "read", lambda *_: {"after_webui": _webui()})
    monkeypatch.setattr(BuilderWorkbenchService, "observed_prototype_preview",
                        lambda *_: {"status": "not_selected"})
    result, evidence = dialogue_application.observe_application(plans, application, "scenario:recipes",
        {"last_published_version": "0.2.3", "prototype_revision": "003"}, webspace_id="desktop")
    assert result["selected_version"] == "0.1.1"
    assert result["selected_component_version"] == "0.3.1"
    assert result["selected_ui_evidence"] == "package_declaration"
    assert "expected_scenario_id=recipes" in result["selected_open_url"]
    assert result["alpha_revision"] == "004" and result["workflow_prototype_revision"] == "003"
    assert result["alpha_source_version"] == "0.3.2" and result["alpha_matches_retained_prototype"] is False
    assert result["alpha_application_version"] == "0.1.1"
    assert result["history_publication_version"] == "0.2.3"
    assert result["history_publication_kind"] == "legacy_component"
    assert any(digest in row["source_ref"] for row in evidence)
    assert any("New Alpha" in row["summary"] and row["source_ref"].startswith("alpha:") for row in evidence)


def test_selected_private_beta_links_to_its_exact_owner_review(tmp_path, monkeypatch):
    from adaos.sdk import access, applications, navigation
    from adaos.services.agent_context import get_ctx
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.workbench import BuilderWorkbenchService
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.trial_permission_actions import owner_ref

    digest = "sha256:" + "c" * 64
    selected = {"source": "local_trial", "selected": True, "version": "1.3", "release_digest": digest, "admission": "admitted"}
    app = SimpleNamespace(application_id="recipes", legacy_project_id="recipes")
    def missing(*_):
        raise FileNotFoundError
    plans = SimpleNamespace(state_dir=tmp_path, applications=SimpleNamespace(get_release=missing))
    monkeypatch.setattr(applications, "get_lifecycle", lambda *_args, **kw: {
        "runtime": selected, "installation": {"stable_version": "1.1"},
        "candidate": {"candidate_id": "c1"}, "actions": {"open": {"eligible": True}}})
    monkeypatch.setattr(BuilderWorkflowService, "from_context", missing)
    monkeypatch.setattr(BuilderWorkbenchService, "observed_prototype_preview", lambda *_: {"status": "not_selected"})
    monkeypatch.setattr(navigation, "runtime_scope", lambda: {"zone": "ru", "subnet_id": "sn_recipe"})
    principal = owner_ref(get_ctx())
    caller = {"kind": "user", "id": principal.removeprefix("user:")}
    monkeypatch.setattr(access, "caller", lambda: caller)
    notice = "cupdate." + "e" * 26
    review = {"notice_id": notice, "application_id": "recipes", "reviewer_ref": principal,
              "candidate_ref": {"release_digest": digest}, "target": {"webspace_id": "desktop", "scenario_id": "recipe",
              "zone": "ru", "subnet_id": "sn_recipe"}}
    monkeypatch.setattr(ComponentUpdateService, "trial_review_for_candidate", lambda _, candidate: review if candidate == "c1" else None)
    def observe():
        return dialogue_application.observe_application(plans, app, "scenario:recipe", {}, webspace_id="desktop")[0]
    result = observe()
    assert result["selected_edition"] == "private_beta"
    assert result["selected_review_notice_id"] == notice
    assert "trial_review_id=" + notice in result["selected_open_url"]
    review["candidate_ref"]["release_digest"] = "different"
    assert "selected_review_notice_id" not in observe()
    review["candidate_ref"]["release_digest"] = digest
    caller["id"] = "unrelated"
    assert "trial_review_id=" not in observe()["selected_open_url"]


@pytest.mark.parametrize("personal", [True, False])
def test_external_research_reuses_the_selected_funding_and_only_provider_citations(monkeypatch, personal):
    from adaos.sdk import ai
    from adaos.sdk.llm import llm_client
    calls = []
    citation = {"url": "https://example.org/recipe-design", "title": "Recipe design"}
    def personal_search(**kwargs):
        calls.append(kwargs)
        assert kwargs["web_search"] and kwargs["expected_binding"] == "personal"
        kwargs["on_citations"]([citation, {"url": "file:///private", "title": "private"}])
        return iter(["A cited comparison"])
    def root_search(*args, **kwargs):
        calls.append(kwargs)
        assert kwargs["tools"] == [{"type": "web_search"}]
        return {"output_text": "A cited comparison", "response": {"output": [
            {"type": "message", "content": [{"type":"output_text", "text":"A cited comparison",
                "annotations": [{"type": "url_citation", "start_index":0, "end_index":6, **citation}]}]}]}}
    monkeypatch.setattr(ai, "stream", personal_search if personal else lambda **_: pytest.fail("Unexpected personal spend"))
    monkeypatch.setattr(llm_client, "send_response", root_search if not personal else lambda *a, **k: pytest.fail("Paid fallback"))
    result = dialogue_research.research("recipe planning public UX", request_id="author.turn",
        model="selected", profile={"resource_ref": "chatgpt", "binding_ref": "personal"} if personal else {}, locale="ru")
    assert len(calls) == 1 and calls[0]["model"] == "selected"
    assert result["research_receipt"]["status"] == "observed"
    assert result["research_receipt"]["sources"] == [citation]
    assert "https://example.org/recipe-design" in result["message"] and "file://" not in result["message"]


def test_no_provider_citations_never_claims_web_evidence(monkeypatch):
    from adaos.sdk import ai
    monkeypatch.setattr(ai, "stream", lambda **_: iter(["Unverified claim"]))
    result = dialogue_research.research("topic", request_id="author.turn", model="personal",
        profile={"resource_ref": "chatgpt", "binding_ref": "personal"}, locale="en")
    assert result["research_receipt"]["status"] == "unverified"
    assert "Unverified claim" not in result["message"]
