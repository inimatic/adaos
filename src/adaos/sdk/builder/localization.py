"""Builder settings and owner-reviewed application localization deltas."""

from __future__ import annotations

from adaos.sdk import access
from adaos.sdk.core.authoring import _authoring_context, _require_authoring_access
from adaos.sdk.developer import prompt_context
from adaos.services.builder.interface_locales import INTERFACE_LOCALES, current_interface_locales
from adaos.services.builder.localization import BuilderLocalization
from adaos.services.builder.workflow import BuilderWorkflowService


def settings(scenario_id, *, user_locale="en"):
    with _authoring_context("builder.localization.settings", effect="observe"):
        _require_authoring_access(effect="observe")
        access.require("workspace.read")
        state = prompt_context.get("scenario", scenario_id)
        preferences = state.get("builder_interface_locales") or []
        workflow = BuilderWorkflowService.from_context()
        publication = workflow._committed_prototype_publication("scenario", scenario_id)
        if publication is not None:
            current = publication["compiled"].get("locale_dictionaries", {})
        else:
            from adaos.services.builder.semantic_locale_projection import read_semantic_locale_dictionaries

            current = read_semantic_locale_dictionaries(workflow.project_root("scenario", scenario_id))
        return {"scenario_id": scenario_id, "options": list(INTERFACE_LOCALES), "configured": preferences,
                "dictionary_locales": [locale for locale in INTERFACE_LOCALES if current.get(locale)],
                "new_interface_locales": preferences or list(current_interface_locales(user_locale))}


def configure(scenario_id, *, languages, user_locale="en"):
    with _authoring_context("builder.localization.configure", effect="mutate"):
        _require_authoring_access(effect="mutate")
        access.require("workspace.write")
        prompt_context.set_preferences("scenario", scenario_id, interface_locales=languages)
    return settings(scenario_id, user_locale=user_locale)


def plan(scenario_id, *, locale):
    with _authoring_context("builder.localization.plan", effect="observe"):
        _require_authoring_access(effect="observe")
        access.require("workspace.read")
        return BuilderLocalization(BuilderWorkflowService.from_context()).plan(scenario_id, locale)


def apply(scenario_id, *, change_id, locale, expected_delta_digest, translations):
    with _authoring_context("builder.localization.apply", effect="mutate"):
        _require_authoring_access(effect="mutate")
        access.require("workspace.write")
        return BuilderLocalization(BuilderWorkflowService.from_context()).apply(
            scenario_id, change_id=change_id, locale=locale,
            expected_delta_digest=expected_delta_digest, translations=translations,
        )


__all__ = ["apply", "configure", "plan", "settings"]
