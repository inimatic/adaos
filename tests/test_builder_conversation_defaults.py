from types import SimpleNamespace

import pytest

from adaos.domain.personalization_access import SubjectRef
from adaos.sdk.developer import prompt_context
from adaos.sdk.llm import llm_client
from adaos.services import agent_context
from adaos.services.ai import conversation_defaults as defaults
from adaos.services.ai.models import descriptor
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
    assert settings["subscription_output_accepted"] is False
    assert settings["chatgpt"]["state"] == "connected" and settings["chatgpt"]["can_manage"]
    assert settings["options"][0]["label"] == "Системная модель"
    assert {r["id"] for r in settings["options"] if r["available"]} == {"system", "root::shared", "personal::shared"}
    with pytest.raises(ValueError):
        write({**args, "choice_id": "personal::shared"}, dry_run=False)
    with pytest.raises(ValueError):
        write({**args, "choice_id": "root::disabled"}, dry_run=False)
    args.update(choice_id="personal::shared", subscription_output_accepted=True)
    assert write(args, dry_run=True)["settings"]["choice_id"] == "personal::shared"
    assert not profiles.values
    assert write(args, dry_run=False)["settings"]["subscription_output_accepted"] is True
    assert read(args, dry_run=True)["settings"]["subscription_output_accepted"] is True
    other = defaults.settings(ctx, SubjectRef("user", "two"))
    assert other["choice_id"] == "system" and all(r["id"] != "personal::shared" for r in other["options"])
    assert other["chatgpt"]["state"] == "owner_only" and not other["chatgpt"]["can_manage"]
    assert other["subscription_output_accepted"] is False
    assert "account-a" not in repr(other)
    connection["binding_ref"] = "another-account"
    assert read(args, dry_run=True)["settings"]["available"] is False
    assert read(args, dry_run=True)["settings"]["subscription_output_accepted"] is False
    connection["plan_enabled"] = False
    stale = read(args, dry_run=True)["settings"]
    assert stale["choice_id"] == "personal::shared" and not stale["options"][-1]["available"]
    assert "недоступна" in stale["options"][-1]["label"]
    assert stale["subscription_output_accepted"] is False
    assert write({**args, "choice_id": "root::shared"}, dry_run=False)["settings"]["subscription_output_accepted"] is False
    assert write({**args, "choice_id": "system"}, dry_run=False)["settings"]["choice_id"] == "system"


@pytest.mark.parametrize(("state", "hint"), [
    ("disconnected", "Подключите личный"), ("session_key_missing", "ключ"),
    ("session_unreadable", "сохранённую сессию"), ("storage_unavailable", "Хранилище"),
    ("reconnect_required", "повторно"), ("permission_required", "разрешите"), ("connecting", "Завершите вход"),
])
def test_offline_personal_route_remains_visible_without_offering_a_paid_substitute(context, state, hint):
    ctx, profiles, connection = context
    connection.update(plan_enabled=False, binding_ref=None, connection_state=state,
                      email="private@example.invalid", error="PRIVATE-DETAIL")
    owner = SubjectRef("user", "one")
    view = defaults.settings(ctx, owner)
    assert view["chatgpt"]["state"] == state and view["chatgpt"]["can_manage"]
    assert hint in view["chatgpt"]["message"]
    assert "private@example" not in repr(view) and "PRIVATE-DETAIL" not in repr(view)
    assert [r["id"] for r in view["options"] if r["available"]] == ["system", "root::shared"]
    with pytest.raises(ValueError):
        defaults.set_default(ctx, owner, "personal::shared", subscription_output_accepted=True)
    assert not profiles.values


def test_catalog_failure_and_account_change_are_distinct_from_disconnection(context, monkeypatch):
    ctx, _, connection = context
    owner = SubjectRef("user", "one")
    provider = defaults.ai_service(ctx).provider
    def unavailable():
        raise OSError("private provider details")
    monkeypatch.setattr(provider, "models", unavailable)
    assert defaults.settings(ctx, owner)["chatgpt"]["state"] == "catalog_unavailable"
    def rejected():
        connection.update(plan_enabled=False, binding_ref=None, connection_state="reconnect_required")
        raise ValueError("provider challenge")
    monkeypatch.setattr(provider, "models", rejected)
    assert defaults.settings(ctx, owner)["chatgpt"]["state"] == "reconnect_required"
    connection.update(plan_enabled=True, binding_ref="account-a", connection_state="connected")
    def switched():
        connection["binding_ref"] = "account-b"
        return [{"id": "owned-by-a"}]
    monkeypatch.setattr(provider, "models", switched)
    changed = defaults.settings(ctx, owner)
    assert changed["chatgpt"]["state"] == "catalog_unavailable" and "owned-by-a" not in repr(changed)
    monkeypatch.setattr(provider, "models", lambda: [{"id": "gpt-image-2"}, {"id": "disabled", "available": False}])
    assert defaults.settings(ctx, owner)["chatgpt"]["state"] == "no_models"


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


def test_reasoning_defaults_and_changes_follow_model_and_account(context, monkeypatch):
    ctx, profiles, connection = context
    owner = SubjectRef("user", "one")
    provider = defaults.ai_service(ctx).provider
    provider_model = descriptor({"slug": "shared", "default_reasoning_level": "low",
                                 "supported_reasoning_levels": [{"effort": level} for level in ("low", "high", "xhigh", "max")]})
    assert provider_model["capabilities"]["source"] == "provider.models"
    assert provider_model["capabilities"]["default"] == "low"
    monkeypatch.setattr(provider, "models", lambda: [provider_model,
        {"id": "another", "capabilities": {"efforts": ["medium", "high"]}}])
    settings = defaults.set_default(ctx, owner, "personal::shared", subscription_output_accepted=True)
    assert settings["reasoning_effort"] == "auto" and settings["effective_reasoning_effort"] == "max"
    model = next(row for row in settings["options"] if row["id"] == "personal::shared")
    assert {row["value"] for row in model["reasoning_options"]} == {"auto", "default", "low", "high", "xhigh", "max"}
    with pytest.raises(ValueError, match="does not advertise"):
        defaults.set_default(ctx, owner, "personal::another", reasoning_effort="max", subscription_output_accepted=True)
    defaults.set_default(ctx, owner, "personal::shared", reasoning_effort="low", subscription_output_accepted=True)
    with verified_caller(owner):
        selection = defaults.project_selection({})
        assert selection["builder_llm_selected_reasoning_effort"] == "low"
        project = {"builder_llm_model": "shared", "llm_profile": selection["llm_profile"]}
        assert defaults.project_selection(project)["builder_llm_selected_reasoning_effort"] == "low"
        other = {"builder_llm_model": "another", "llm_profile": {**selection["llm_profile"], "model": "another"}}
        assert defaults.project_selection(other)["builder_llm_selected_reasoning_effort"] == "high"
        assert defaults.project_selection({"builder_llm_model": "shared"})["builder_llm_selected_reasoning_effort"] is None
        del profiles.values[owner.id][defaults.PREFERENCE]["reasoning_effort"]
        assert defaults.project_selection({})["builder_llm_selected_reasoning_effort"] == "max"
        connection["binding_ref"] = "account-b"
        assert defaults.project_selection({})["builder_llm_selected_reasoning_effort"] == "default"
