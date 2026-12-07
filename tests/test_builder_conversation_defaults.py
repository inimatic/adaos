from types import SimpleNamespace

import pytest

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.developer import prompt_context
from adaos.sdk.llm import llm_client
from adaos.services import agent_context
from adaos.services.ai import conversation_defaults as defaults
from adaos.services.policy.caller import verified_caller
from adaos.services.root_mcp import users_access_plane as plane


@pytest.fixture
def context(monkeypatch):
    class Profiles:
        def __init__(self):
            self.values = {}

        def get_preferences(self, uid, *, actor):
            assert uid == actor.id
            return self.values.get(uid, {}).copy()

        def update_preferences(self, patch, uid, *, actor):
            assert uid == actor.id
            self.values.setdefault(uid, {}).update(patch)

        def get_profile(self, uid, *, actor):
            assert uid == actor.id
            return SimpleNamespace(language="ru", locale="ru-RU", preferences=self.get_preferences(uid, actor=actor))

    ctx = SimpleNamespace()
    profiles = Profiles()
    connection = {"plan_enabled": True, "binding_ref": "account-a"}
    personal = SimpleNamespace(owner_ref="user:one", status=lambda _: connection,
                               provider=SimpleNamespace(models=lambda: [{"id": "shared"}]))
    def catalog(*, scope, timeout):
        assert scope == "development"
        return {"data": [{"id": "disabled", "available": False}],
                "model_profiles": [{"id": "disabled"}, {"id": "codex", "scope": "automation"},
                                   {"id": "shared"}]}
    monkeypatch.setattr(llm_client, "list_llm_models", catalog)
    monkeypatch.setattr(defaults, "current_user_profile_service", lambda _: profiles)
    monkeypatch.setattr(defaults, "ai_service", lambda _: personal)
    monkeypatch.setattr(defaults, "current_user_id", lambda _: "one")
    monkeypatch.setattr(agent_context, "get_ctx", lambda: ctx)
    monkeypatch.setattr(plane, "get_ctx", lambda: ctx)
    return ctx, profiles, connection


def test_desktop_contract_user_isolation_and_funding(context):
    ctx, profiles, connection = context
    read = plane.handlers()["users_access.builder_conversation_defaults"]
    write = plane.handlers()["users_access.set_builder_conversation_default"]
    args = {"_mcp_context": {"actor": "user:one", "scope": {"subnet_id": "test"}}}
    settings = read(args, dry_run=True)["settings"]
    assert settings["choice_id"] == "system"
    assert settings["options"][0]["label"] == "Системная модель"
    assert {r["id"] for r in settings["options"] if r["available"]} == {"system", "root::shared", "personal::shared"}
    with pytest.raises(ValueError):
        write({**args, "choice_id": "personal::shared"}, dry_run=False)
    with pytest.raises(ValueError):
        write({**args, "choice_id": "root::disabled"}, dry_run=False)
    args.update(choice_id="personal::shared", subscription_output_accepted=True)
    assert write(args, dry_run=True)["settings"]["choice_id"] == "personal::shared"
    assert not profiles.values
    write(args, dry_run=False)
    other = defaults.settings(ctx, SubjectRef("user", "two"))
    assert other["choice_id"] == "system" and all(r["id"] != "personal::shared" for r in other["options"])
    connection["binding_ref"] = "another-account"
    assert read(args, dry_run=True)["settings"]["available"] is False
    connection["plan_enabled"] = False
    stale = read(args, dry_run=True)["settings"]
    assert stale["choice_id"] == "personal::shared" and not stale["options"][-1]["available"]
    assert "недоступна" in stale["options"][-1]["label"]
    assert write({**args, "choice_id": "system"}, dry_run=False)["settings"]["choice_id"] == "system"


def test_project_inheritance_is_read_only_scoped_and_can_be_restored(context, monkeypatch):
    ctx, profiles, _ = context
    one = SubjectRef("user", "one")
    defaults.set_default(ctx, one, "personal::shared", subscription_output_accepted=True)
    state = {"builder_codex_profile": {"model": "implementation"}, "archived": True}
    monkeypatch.setattr(prompt_context, "_read", lambda *_: dict(state))
    monkeypatch.setattr(prompt_context, "_write", lambda kind, project, value: state.update(value))
    with verified_caller(one):
        selection = prompt_context.get("scenario", "demo")
        assert selection["builder_llm_selection_source"] == "user"
        assert selection["llm_profile"]["binding_ref"] == "account-a"
        assert selection["llm_profile"]["id"] == "chatgpt/shared"
        assert "builder_llm_model" not in state
        prompt_context.set_preferences("scenario", "demo", llm_model="legacy-model")
        assert prompt_context.get("scenario", "demo")["builder_llm_selection_source"] == "project"
        prompt_context.set_preferences("scenario", "demo", inherit_llm_model=True)
        assert prompt_context.get("scenario", "demo")["llm_profile"]["resource_ref"] == defaults.RESOURCE_REF
        assert state["archived"] and state["builder_codex_profile"]["model"] == "implementation"
    for actor in (None, SubjectRef("agent", "worker"), SubjectRef("user", "two")):
        with verified_caller(actor):
            assert prompt_context.get("scenario", "demo")["builder_llm_selection_source"] == "system"
