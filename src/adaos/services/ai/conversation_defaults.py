"""User-scoped Builder conversation choices. Execution stays with the selected provider."""

from __future__ import annotations

from collections.abc import Mapping

import requests

from adaos.services.ai.choices import execution_choices, validate_choice
from adaos.services.ai.service import RESOURCE_REF, ai_service
from adaos.services.personalization_runtime import current_user_id, current_user_profile_service
from adaos.services.root.client import RootHttpError


PREFERENCE = "builder.conversation_model"
SYSTEM = "system"

# Public, non-identifying messages for the user's Development settings.
_CHATGPT_MESSAGES = {
    "connected": ("ChatGPT подключён. Его модели отмечены в списке как ChatGPT.",
                  "ChatGPT is connected. Its models are labelled ChatGPT in the list."),
    "disconnected": ("Подключите личный ChatGPT в «Подписках», чтобы выбрать модель своего плана.",
                     "Connect your ChatGPT account in Subscriptions to choose a model from your plan."),
    "session_key_missing": ("В хранилище ОС недоступен ключ сохранённой сессии ChatGPT. Подключите аккаунт повторно в «Подписках».",
                            "The key for your saved ChatGPT session is missing from the OS credential store. Reconnect in Subscriptions."),
    "session_unreadable": ("Не удалось прочитать сохранённую сессию ChatGPT. Подключите аккаунт повторно в «Подписках».",
                           "Your saved ChatGPT session could not be read. Reconnect in Subscriptions."),
    "storage_unavailable": ("Хранилище учётных данных ОС недоступно службе AdaOS. После восстановления доступа обновите список.",
                            "AdaOS cannot access the operating system credential store. Restore access and refresh the list."),
    "reconnect_required": ("Сессия ChatGPT истекла или была отозвана. Подключите аккаунт повторно в «Подписках».",
                           "Your ChatGPT session expired or was revoked. Reconnect your account in Subscriptions."),
    "permission_required": ("ChatGPT подключён. Откройте «Подписки» и разрешите AdaOS использовать ваш план.",
                            "ChatGPT is connected. Open Subscriptions and authorize AdaOS to use your plan."),
    "connecting": ("Завершите вход в ChatGPT в браузере. Если окно закрыто, снова нажмите Continue with ChatGPT в «Подписках».",
                   "ChatGPT sign-in is waiting for you in the browser. If you closed the window, select Continue with ChatGPT again in Subscriptions."),
    "catalog_unavailable": ("Список моделей ChatGPT временно недоступен. Обновите список или проверьте подключение в «Подписках».",
                            "The ChatGPT model list is temporarily unavailable. Refresh it or check the connection in Subscriptions."),
    "no_models": ("ChatGPT подключён, но аккаунт пока не предлагает доступных разговорных моделей. Проверьте план в «Подписках».",
                  "ChatGPT is connected. Your account currently offers no available conversation models. Check your plan in Subscriptions."),
    "unavailable": ("Не удалось проверить подключение ChatGPT. Откройте «Подписки» или обновите список.",
                    "The ChatGPT connection could not be checked. Open Subscriptions or refresh the list."),
    "owner_only": ("Подключением личного ChatGPT управляет владелец рабочего пространства.",
                   "The workspace owner manages their personal ChatGPT connection."),
}


def _profiles(ctx):
    return current_user_profile_service(getattr(ctx, "authority_context", None) or ctx)


def _require_user(actor):
    if actor.kind != "user":
        raise PermissionError("An authenticated user is required for conversation preferences.")


def _saved(preferences):
    value = preferences.get(PREFERENCE)
    if value is None:
        return None
    if not isinstance(value, Mapping) or not value.get("choice_id") or not value.get("model"):
        raise ValueError("Invalid saved conversation model. Choose a model in Development.")
    return value


def _personal_catalog(ctx, actor):
    if actor.id != current_user_id(getattr(ctx, "authority_context", None) or ctx):
        return None, [], "owner_only"
    try:
        personal = ai_service(ctx)
        status = personal.status(actor.ref())
        binding = status.get("binding_ref")
        if not status.get("plan_enabled") or not binding:
            return None, [], status.get("connection_state") or "disconnected"
        try:
            models = personal.provider.models()
        except (ValueError, OSError, requests.RequestException):
            # A provider challenge (HTTP 401) can invalidate the saved binding.
            status = personal.status(actor.ref())
            state = "catalog_unavailable" if status.get("plan_enabled") else status.get("connection_state")
            return None, [], state or "unavailable"
        # A concurrent reconnect can replace the account during catalogue I/O.
        status = personal.status(actor.ref())
        if not status.get("plan_enabled") or status.get("binding_ref") != binding:
            state = status.get("connection_state") if not status.get("plan_enabled") else "catalog_unavailable"
            return None, [], state or "unavailable"
    except (ValueError, OSError, requests.RequestException):
        return None, [], "unavailable"
    return binding, [m for m in models if isinstance(m, Mapping) and not m.get("reason")], "connected"


def _catalog(ctx, actor):
    from adaos.sdk.llm.llm_client import list_llm_models

    try:
        root = list_llm_models(timeout=5, scope="development")
        root_status = "ready"
    except (RootHttpError, requests.RequestException, OSError, ValueError):
        root, root_status = {}, "unavailable"
    # The scoped profiles describe eligible models. /models availability can
    # change independently, for example when Root disables a provider.
    rows = root.get("data") or []
    profiles = root.get("model_profiles") or root.get("dev_model_profiles") or rows
    unavailable = {r.get("id") or r.get("model") for r in rows
                   if isinstance(r, Mapping) and r.get("available") is False}
    eligible = [r for r in profiles if isinstance(r, Mapping)
                and r.get("scope", "development") == "development"
                and r.get("provider") != "openai-codex-cli"]
    binding, models, personal_state = _personal_catalog(ctx, actor)
    options = execution_choices({"data": eligible}, models, binding=binding)
    for row in options:
        if row["transport"] == "root" and row["model"] in unavailable:
            row["available"] = False
    if personal_state == "connected" and not any(o["transport"] == "personal" and o["available"] for o in options):
        personal_state = "no_models"
    if personal_state in ("connected", "no_models"):
        personal_status = "connected"
    elif personal_state in ("owner_only", "storage_unavailable", "catalog_unavailable", "unavailable"):
        personal_status = "unavailable"
    else:
        personal_status = "disconnected"
    return options, {"root": root_status, "personal": personal_status}, personal_state


def _settings(saved, options, providers, personal_state, *, russian):
    selected = saved["choice_id"] if saved else SYSTEM
    unavailable = "недоступна" if russian else "unavailable"
    system_label = "Системная модель" if russian else "System default"
    items = [{"id": SYSTEM, "value": SYSTEM, "label": system_label, "available": True}]
    available = selected == SYSTEM
    subscription_output_accepted = False
    for option in options:
        enabled = option["available"]
        if option["id"] == selected:
            available = enabled and (option["transport"] != "personal"
                                      or option["binding_ref"] == saved.get("binding_ref"))
            subscription_output_accepted = (option["transport"] == "personal"
                                            and option["binding_ref"] == saved.get("binding_ref")
                                            and saved.get("subscription_output_policy") == "provider_default")
        label = option["label"]
        if not enabled:
            label += f" ({unavailable})"
        elif option["id"] == selected and not available:
            label += " (аккаунт изменился)" if russian else " (account changed)"
        items.append({"id": option["id"], "value": option["id"], "label": label,
                      "available": enabled, "funding_source": option["funding_source"]})
    if saved and not any(r["id"] == selected for r in items):
        route = "ChatGPT" if selected.startswith("personal::") else "API"
        items.append({"id": selected, "value": selected, "label": f"{saved['model']} · {route} ({unavailable})",
                      "available": False})
    message = _CHATGPT_MESSAGES.get(personal_state, _CHATGPT_MESSAGES["unavailable"])[0 if russian else 1]
    return {"choice_id": selected, "available": available, "options": items, "providers": providers,
            "subscription_output_accepted": subscription_output_accepted,
            "chatgpt": {"state": personal_state, "message": message, "can_manage": personal_state != "owner_only"}}


def settings(ctx, actor):
    _require_user(actor)
    profile = _profiles(ctx).get_profile(actor.id, actor=actor)
    return _settings(_saved(profile.preferences), *_catalog(ctx, actor), russian=_russian(profile))


def _russian(profile):
    return str(profile.language or profile.locale or "").lower().startswith("ru")


def set_default(ctx, actor, choice_id, *, subscription_output_accepted=False, dry_run=False):
    _require_user(actor)
    options, providers, personal_state = _catalog(ctx, actor)
    saved = None
    if choice_id != SYSTEM:
        choice = validate_choice(options, choice_id, subscription_output_accepted=subscription_output_accepted)
        saved = {"choice_id": choice["id"], "model": choice["model"]}
        if choice["transport"] == "personal":
            saved.update(binding_ref=choice["binding_ref"], subscription_output_policy="provider_default")
    if not dry_run:
        _profiles(ctx).update_preferences({PREFERENCE: saved}, actor.id, actor=actor)
    return _settings(saved, options, providers, personal_state, russian=_russian(_profiles(ctx).get_profile(actor.id, actor=actor)))


def project_selection(state):
    """Resolve at read time. Never copy a user's choice into shared project state."""
    if state.get("builder_llm_model") or state.get("llm_profile_id") or state.get("llm_profile"):
        return {"builder_llm_selection_source": "project"}
    from adaos.services.policy.caller import current_caller

    actor = current_caller()
    if actor is not None and actor.kind == "user":
        from adaos.services.agent_context import get_ctx

        saved = _saved(_profiles(get_ctx()).get_preferences(actor.id, actor=actor))
        if saved:
            model = saved["model"]
            if saved["choice_id"] == f"root::{model}":
                profile = {"id": model, "model": model}
            elif (saved["choice_id"] == f"personal::{model}" and saved.get("binding_ref")
                  and saved.get("subscription_output_policy") == "provider_default"):
                profile = {"id": f"chatgpt/{model}", "model": model, "provider": "openai.chatgpt",
                           "resource_ref": RESOURCE_REF, "binding_ref": saved["binding_ref"],
                           "subscription_output_policy": "provider_default"}
            else:
                raise ValueError("Re-select the conversation model and account in Development.")
            return {"builder_llm_selection_source": "user", "builder_llm_model": model,
                    "llm_profile_id": model, "llm_profile": profile, "llm_provider": profile.get("provider")}
    return {"builder_llm_selection_source": "system"}
