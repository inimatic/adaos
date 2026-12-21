"""Catalog presentation fallbacks; never infer product artwork from identity."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any


HOME_INSTALLATION_STATUSES = ("active", "updating", "degraded")


def browser_application_card(model: Mapping[str, Any], *, include_development: bool = False) -> dict[str, Any]:
    """Return the catalog fields needed by the Desktop list renderer."""
    def fields(source: Mapping[str, Any] | None, *names: str) -> dict[str, Any]:
        return {name: source[name] for name in names if source and name in source}

    application = model["application"]
    card = {
        "application": {
            "application_id": application["application_id"],
            "display": fields(application.get("display"), "title", "summary", "categories"),
            "publisher": fields(application.get("publisher"), "display_name"),
            **fields(application, "updated_at", "icon"),
        },
        "installed": bool(model.get("installed")),
        "active_release": fields(model.get("active_release"), "version"),
        "marketplace_release": fields(model.get("marketplace_release"), "version", "published_at"),
        "attention": fields(model.get("attention"), "status", "icon", "color"),
        "release_cycle": fields(model.get("release_cycle"), "label"),
        "home": {"pinned": bool((model.get("home") or {}).get("pinned"))},
        "update_available": bool(model.get("update_available")),
    }
    if include_development:
        card["local_development"] = fields(model.get("local_development"), "phase", "status", "updated_at")
    return card


def effective_release_entrypoints(
    definition_entrypoints: Iterable[Mapping[str, Any]],
    *, status: str, release_entrypoints: Iterable[Mapping[str, Any]] = (),
) -> tuple[Mapping[str, Any], ...]:
    """Do not use mutable DEV presentations for an exact frozen release."""
    if status == "exact":
        return tuple(release_entrypoints)
    # Explicit historical compatibility (or an older caller without the
    # prepared declaration fields): admission still checks release membership.
    if status == "legacy":
        return tuple(definition_entrypoints)
    return ()


def primary_scenario_entrypoint(entrypoints: Iterable[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """Choose one Application launcher; supporting scenarios stay internal."""
    scenarios = [entry for entry in entrypoints
                 if str(entry.get('presentation_ref') or '').startswith('scenario:')]
    return next((entry for entry in scenarios
                 if entry.get('default') is True
                 or entry.get('entrypoint_id') in {'main', 'default', 'primary'}),
                scenarios[0] if scenarios else None)


def installed_home_entry(
    application_id: str, display_title: str, definition_entrypoints: Iterable[Mapping[str, Any]],
    release: Mapping[str, Any],
) -> dict[str, str] | None:
    """Describe the primary Home scenario of the exact installed edition."""
    entries = effective_release_entrypoints(
        definition_entrypoints, status=release.get("entrypoint_status", "legacy"),
        release_entrypoints=release.get("entrypoints", ()),
    )
    primary = primary_scenario_entrypoint(entries)
    if primary is None:
        return None
    scenario_id = primary["presentation_ref"].removeprefix("scenario:")
    if ("scenario", scenario_id) not in release["component_keys"]:
        return None
    return {
        "application_id": application_id,
        "title": str((release.get("catalog") or {}).get("title") or display_title),
        "scenario_id": scenario_id,
    }


def home_pin_entrypoint(entrypoints: tuple[Mapping[str, Any], ...]) -> Mapping[str, Any] | None:
    """Use the primary scenario or the declared modal launcher."""
    return primary_scenario_entrypoint(entrypoints) or next((
        entry for entry in entrypoints if ':' not in str(entry.get('presentation_ref') or '')
    ), None)


def scenario_launcher_target(item: Mapping[str, Any]) -> str:
    """Read the scenario navigation used by desktop catalog contributions."""
    scenario = str(item.get('scenario_id') or item.get('scenarioId') or '').strip()
    if scenario:
        return scenario
    identity = str(item.get('id') or '')
    if identity.startswith('scenario:'):
        return identity.removeprefix('scenario:')
    if ':scenario:' in identity:
        return identity.split(':scenario:', 1)[1]
    action = item.get('action')
    if isinstance(action, Mapping) and (action.get('target') or action.get('callHost')) == 'desktop.scenario.set':
        params = action.get('params') or action.get('arguments') or {}
        if isinstance(params, Mapping):
            return str(params.get('scenario_id') or '').strip()
    return ''


def is_local_release_launcher(item: Mapping[str, Any]) -> bool:
    """Recognize a local release launcher even under a retained Layout alias."""
    selection = item.get("runtime_selection")
    release = item.get("application_release_digest") or (
        selection.get("release_digest") if isinstance(selection, Mapping) else None
    )
    if not item.get("application_id") or not release:
        return False
    identity = str(item.get("id") or "")
    return not identity.startswith("node:") and bool(scenario_launcher_target(item))


def shared_workspace_launcher_catalog(catalog: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the shared projection independent of the current Application grants."""
    result = dict(catalog)
    apps = result.get("apps")
    if isinstance(apps, list):
        result["apps"] = [item for item in apps
                          if not isinstance(item, Mapping) or not is_local_release_launcher(item)]
        result["applicationLaunchers"] = "principal"
    return result


def icon_fallback(title: str) -> dict[str, str]:
    words = str(title or "").split()
    text = "".join(word[0] for word in words[:2]).upper()
    return {"iconText": text or "?"}


def catalog_icon(title: str, *declared_icons: str | None) -> dict[str, str]:
    icon = next((value.strip() for value in declared_icons if isinstance(value, str) and value.strip()), '')
    return {'icon': icon or 'apps-outline', **({} if icon else icon_fallback(title))}
