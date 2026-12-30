"""Qualified migration witness for the existing, WebUI-authoritative Builder.

This recipe is deliberately source-bound, not a product-specific Client
renderer and not a replacement workflow. It prepares an isolated source
candidate from the exact existing Builder package. It never edits that source
or selects/publishes an edition; those are separate owner operations.
"""
from __future__ import annotations

import copy
import hashlib
import json
from typing import Any, Mapping

from adaos.services.builder.semantic_activity import compile_bound_activity_navigation
from adaos.services.ui_widget_inputs import flatten_widgets


def tr(en: str, ru: str) -> dict[str, str]:
    return {"en": en, "ru": ru}


# These are the human questions in the frozen UX reference, not lifecycle
# status values. All current/eligible/completion facts come from get_workbench.
BUILDER_ACTIVITY_DESIGN = [
    {"id": "idea", "label": tr("Idea", "Идея"), "caption": tr("What to make", "Что создаём"),
     "purpose": tr("What should your application do?", "Что должно делать приложение?"),
     "guidance": tr("Agree on the result first. Review the intended outcome before creating the interface.",
                    "Сначала договоритесь о результате. Уточните замысел до согласования интерфейса."),
     "decision": tr("Is the idea clear?", "Замысел понятен?")},
    {"id": "prototype", "label": tr("Prototype", "Прототип"), "caption": tr("Your solution", "Ваше решение"),
     "purpose": tr("Try your application", "Попробуйте ваше приложение"),
     "guidance": tr("Review the exact selected Preview. Before implementation, confirm that the design suits you.",
                    "Посмотрите выбранный Preview. Перед созданием убедитесь, что дизайн вам подходит."),
     "decision": tr("Does this design work for you?", "Такой дизайн вам подходит?")},
    {"id": "build", "label": tr("Build", "Создание"), "caption": tr("How it works", "Как это работает"),
     "purpose": tr("Create the working application", "Создайте работающее приложение"),
     "guidance": tr("Builder implements the agreed behavior. An execution result is not acceptance.",
                    "Builder реализует согласованное поведение. Результат выполнения ещё не означает согласование."),
     "decision": tr("What should be done next?", "Что сделать дальше?")},
    {"id": "try", "label": tr("Try", "Проверка"), "caption": tr("Try it out", "Попробовать в деле"),
     "purpose": tr("Try the private Beta", "Попробуйте приложение в деле"),
     "guidance": tr("Check the exact implementation and prepare a separate private Beta on your desktop.",
                    "Проверьте реализацию. Следующий отдельный шаг — приватная Beta на вашем рабочем столе."),
     "decision": tr("Is the result ready for your trial?", "Результат готов к вашей проверке?")},
    {"id": "release", "label": tr("Release", "Выпуск"), "caption": tr("Start using", "Начать пользоваться"),
     "purpose": tr("Start using your application", "Начните пользоваться приложением"),
     "guidance": tr("Private Stable, public Beta and public Stable are separate owner decisions.",
                    "Приватная Stable, публичная Beta и публичная Stable — отдельные решения."),
     "decision": tr("Which version should be available?", "Какую версию сделать доступной?")},
]


def _local(value, field):
    return {field: value["en"], field + "_i18n": {"translations": value}}


def _and(*parts):
    if "false" in parts:
        return "false"
    values = list(dict.fromkeys(part for part in parts if part and part != "true"))
    return values[0] if len(values) == 1 else " && ".join("(" + part + ")" for part in values) or "true"


def _or(*parts):
    if "true" in parts:
        return "true"
    values = list(dict.fromkeys(part for part in parts if part and part != "false"))
    return values[0] if len(values) == 1 else " || ".join("(" + part + ")" for part in values) or "false"


def _group(identifier, area, *, title=None, description=None, surface="card", heading="section",
           level=2, children=(), visible=None):
    node = {"id": identifier, "type": "layout.group", "area": area,
            "inputs": {"layout": "stack", "gap": "md", "surface": surface, "headingSize": heading, "headingLevel": level},
            "children": [copy.deepcopy(row) for row in children]}
    if title is not None:
        node.update(_local(title, "title"))
    if description is not None:
        node["inputs"].update(_local(description, "description"))
    if visible:
        node["visibleIf"] = visible
    return node


def _command(identifier, area, text, params, *, button_id="return"):
    return {"id": identifier, "area": area, "type": "ui.actions",
            "inputs": {"buttons": [{"id": button_id, **_local(text, "label"), "kind": "secondary"}]},
            "actions": [{"on": "click:" + button_id, "type": "updateState", "params": params}]}


def migrate_builder_webui(value: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Preserve every existing action/data owner while realizing the experience."""
    result = copy.deepcopy(dict(value))
    app = result["ui"]["application"]
    page = app["desktop"]["pageSchema"]
    original = copy.deepcopy(page["widgets"])
    by_id = {row["id"]: row for row in page["widgets"]}
    before_ids = {row["id"] for row in flatten_widgets(original)}
    required = {
        "design-workbench-header", "design-current-work", "design-workbench-views",
        "design-preview-inline", "design-preview-commands", "design-revision-identity",
        "design-primary-actions", "design-result-automation", "design-task-brief",
        "design-scope-requirements", "design-checks", "builder-core-application-lifecycle",
        "builder-core-lifecycle-actions", "design-conversation-controls-side",
        "design-conversation-side-task", "design-conversation-side-informal",
        "design-composer-side-informal", "model-clarification-actions",
    }
    if not required <= by_id.keys() or any(row["type"] == "layout.group" for row in original):
        raise ValueError("Builder source no longer matches the reviewed legacy migration basis")
    if page["layout"]["pattern"] != "workbench" or page["initialState"].get("activityInspectedMoment") is not None:
        raise ValueError("Builder source already has a different activity presentation")
    owner = by_id["design-current-work"]
    if (owner["dataSource"].get("name") != "builder_sdk_control_skill.get_workbench"
            or owner.get("inputs", {}).get("stateBindings", {}).get("workbench") != "view"
            or owner["inputs"]["stateBindings"].get("workflowGeneration") != "workflow_generation"):
        raise ValueError("Exact get_workbench owner binding is absent")

    page["initialState"]["activityInspectedMoment"] = None
    binding = compile_bound_activity_navigation(
        BUILDER_ACTIVITY_DESIGN, identifier="activity-builder-steps", region="toolbar", owner_state="workbench.activity",
        inspected_key="activityInspectedMoment", subject_key="workbench.project_ref", generation_key="workflowGeneration",
        scope_bindings={"workbench.object_type": "selectedProjectKind", "workbench.object_id": "selectedProjectId"})
    authority, guards, decisions = binding["authority_guard"], binding["moment_guards"], binding["decision_guards"]
    pro = "$state.viewProfile === 'detailed'"
    basic = "$state.viewProfile !== 'detailed'"
    full = "$state.workbenchView === 'conversation'"
    auxiliary_views = ("inputs", "readme")
    auxiliary = _or(*[f"$state.workbenchView === '{view}'" for view in auxiliary_views])
    normal = _and(basic, "$state.workbenchView !== 'conversation'", f"!({auxiliary})")
    viewed = {identity: _and(normal, guard) for identity, guard in guards.items()}
    current = {identity: _and(normal, guard) for identity, guard in decisions.items()}
    any_current = _or(*current.values())
    raw_visibility = {row["id"]: row.get("visibleIf") or "true" for row in original}

    def pro_or(identifier, *basic_conditions):
        node = by_id[identifier]
        node["visibleIf"] = _or(_and(pro, raw_visibility[identifier]), *basic_conditions)
        return node

    # Keep the old expert surfaces, exact controls and auxiliary views. In the
    # Basic work experience only the purpose-specific realization is shown.
    for identifier, node in by_id.items():
        if identifier in {"design-workbench-header", "design-current-work"} or node["area"] == "conversation" or identifier.startswith("design-conversation-full") or identifier in {"design-conversation-controls-full", "design-composer-full-informal", "design-conversation-request-provenance"}:
            continue
        if identifier in {"technical-spec-editor", "technical-spec-actions", "technical-spec-addenda", "design-readme", "design-readme-actions"}:
            pro_or(identifier, _and(basic, raw_visibility[identifier]))
        else:
            pro_or(identifier)

    header = by_id["design-workbench-header"]
    header["inputs"].pop("statusDataSource", None)  # explicit project heading below owns this presentation
    for button in header["inputs"]["buttons"]:
        if button["id"] in {"history", "specimens", "deliveries", "settings", "inspect-section", "view-profile"}:
            button["visibleIf"] = pro
        elif button["id"] == "data-profile":
            button["visibleIf"] = _or(pro, current["prototype"])
            button.update(_local(tr("Data for review", "Данные для проверки"), "label"))
        elif button["id"] == "applications":
            button.update(_local(tr("My applications", "Мои приложения"), "label"))
    # Existing profile selector remains reachable in Pro. A simple two-state
    # control also makes the experience choice visible to nontechnical users.
    modes = {"id": "activity-builder-mode", "area": "toolbar", "type": "ui.actions",
             "inputs": {"variant": "tabs", "selectedStateKey": "viewProfile", "buttons": [
                 {"id": "basic", **_local(tr("Basic", "Основной"), "label")},
                 {"id": "detailed", **_local(tr("Pro", "Pro"), "label")}]},
             "actions": [{"on": "click:basic", "type": "updateState", "params": {"viewProfile": "basic", "workbenchView": "result"}},
                         {"on": "click:detailed", "type": "updateState", "params": {"viewProfile": "detailed"}}]}
    more = {"id": "activity-builder-materials", "area": "toolbar", "type": "ui.actions", "visibleIf": basic,
            "inputs": {"buttons": [{"id": "materials", **_local(tr("Materials", "Материалы"), "label")},
                                  {"id": "about", **_local(tr("About project", "О проекте"), "label")}]},
            "actions": [{"on": "click:materials", "type": "updateState", "params": {"workbenchView": "inputs"}},
                        {"on": "click:about", "type": "updateState", "params": {"workbenchView": "readme"}}]}
    goal = _group("activity-builder-goal", "toolbar", surface="plain", heading="page", level=1)
    goal["title"] = "$state.applicationTitle"
    goal["children"] = [{**header, "slot": "header"}, {**more, "slot": "header"}, {**modes, "slot": "header"}]

    nav = binding["navigation"]
    nav["visibleIf"] = _and(normal, binding["authority_guard"])
    nav["inputs"]["hideTitle"] = True
    owner["inputs"]["fields"] = [
        {"key": "current.summary", "valueI18nPrefix": "builder.workbench.state.",
         **_local(tr("Current work", "Текущая работа"), "label")},
        {"key": "prototype_revision", **_local(tr("Prototype revision", "Редакция прототипа"), "label")},
        {"key": "data_profile.label", **_local(tr("Preview data", "Данные Preview"), "label")},
    ]
    owner["inputs"]["statusStrip"] = True
    owner["inputs"]["showReadState"] = True
    pro_identity = {"id": "activity-builder-pro-identity", "area": "toolbar", "type": "item.details", "visibleIf": pro,
                    "dataSource": {"kind": "static", "value": "$state.workbench"},
                    "inputs": {"presentation": "header", "statusStrip": True,
                               "fields": [{"key": "revision_label", **_local(tr("Revision and Change", "Редакция и изменение"), "label")}]}}

    # A view of an earlier moment is a local read, never a command to inspect
    # a different release or to advance the owner.
    context = _group("activity-builder-history-context", "main", surface="emphasized",
        title=tr("You are viewing another moment", "Вы просматриваете другой этап"),
        description=tr("Current work continues independently. Edition selection is unchanged.",
                       "Текущая работа продолжается независимо. Выбранная редакция не меняется."),
        visible=_and(normal, binding["historical_guard"]),
        children=[_command("activity-builder-return-current", "main", tr("Return to current work", "К текущей работе"),
                           {"activityInspectedMoment": None})])
    unavailable = _group("activity-builder-unavailable", "main", surface="outlined",
        title=tr("Current work is not observed", "Текущая работа пока не наблюдается"),
        description=tr("Wait for the selected Project owner. Pro contains the existing read diagnostics.",
                       "Дождитесь чтения выбранного проекта. В Pro доступна прежняя диагностика."),
        visible=_and(normal, f"!({authority})"))
    unavailable_selection = _group("activity-builder-unreachable", "main", surface="emphasized",
        title=tr("Inspected moment is unavailable", "Просматриваемый этап недоступен"),
        description=tr("The existing work changed. Return explicitly to current work.",
                       "Состояние работы изменилось. Явно вернитесь к текущей работе."),
        visible=_and(normal, binding["unreachable_guard"]))
    aux_return = _command("activity-builder-aux-return", "toolbar", tr("Back to work", "К работе"), {"workbenchView": "result"})
    aux_return["visibleIf"] = _and(basic, _or(auxiliary, full))

    # Idea: read-only purpose and human-facing requirements, not trace IDs.
    idea = _group("activity-builder-idea-card", "main", visible=viewed["idea"],
        title=tr("Your idea", "Ваш замысел"), children=[
            {"id": "activity-builder-idea-facts", "area": "main", "type": "item.details",
             "dataSource": {"kind": "static", "value": "$state.workbench"},
             "inputs": {"presentation": "section", "fields": [
                 {"key": "title", **_local(tr("Application", "Название приложения"), "label")},
                 {"key": "request", "markdown": True, **_local(tr("What should it do?", "Чем оно поможет"), "label")}],
                 **_local(tr("No agreed idea is available yet.", "Замысел ещё не зафиксирован."), "emptyText")}},
        ])
    requirements = _group("activity-builder-first-result", "main", visible=viewed["idea"],
        title=tr("First result", "Первый результат"),
        description=tr("Review the tasks recorded by Builder.", "Проверьте задачи, зафиксированные Builder."),
        children=[{"id": "activity-builder-idea-requirements", "area": "main", "type": "ui.list",
                   "dataSource": {"kind": "static", "value": "$state.workbench.issues"},
                   "inputs": {"variant": "list", "itemIdKey": "id", "titleKey": "title", "subtitleKey": "status",
                              **_local(tr("No tasks have been recorded.", "Задачи ещё не зафиксированы."), "emptyText")}}])

    # Prototype: the original exact Preview and its original navigation
    # actions. No mock iframe, new owner port, or automatic revision selection.
    preview = by_id["design-preview-inline"]
    preview_commands = by_id["design-preview-commands"]
    revision = by_id["design-revision-identity"]
    pro_or(preview["id"], viewed["prototype"])
    pro_or(preview_commands["id"], viewed["prototype"])
    preview_group = _group("activity-builder-preview-card", "main",
        visible=_or(viewed["prototype"], _and(pro, "$state.workbenchView === 'result'")),
        children=[{**preview_commands, "slot": "header"}, revision, preview])

    # Build: one presentation read of the same existing read-only owner.
    original_automation = by_id["design-result-automation"]
    automation = {**copy.deepcopy(original_automation), "id": "activity-builder-build-observation", "visibleIf": viewed["build"]}
    automation["inputs"]["fields"] = [row for row in automation["inputs"]["fields"]
        if row.get("key") in {"status", "progress_message", "failure_message", "diagnostic_hint"}]
    build = _group("activity-builder-build-card", "main", visible=viewed["build"],
        title=tr("Implementation progress", "Ход создания"), children=[automation])
    pro_or("model-clarification-questions", _and(current["build"], "$state.workbench.clarification.pending"))

    # Try/release: read-only projections of the same Application lifecycle.
    lifecycle = by_id["builder-core-application-lifecycle"]
    edition = {**copy.deepcopy(lifecycle), "id": "activity-builder-edition-observation",
               "visibleIf": _or(viewed["try"], viewed["release"])}
    edition["inputs"]["fields"] = [row for row in edition["inputs"]["fields"]
        if row.get("path") in {"summary", "candidate.status", "materialization.status"}]
    edition.update(_local(tr("Your edition", "Ваша версия приложения"), "title"))
    edition_card = _group("activity-builder-edition-card", "main", title=tr("Your application and access", "Ваше приложение и доступ"),
        visible=_or(viewed["try"], viewed["release"]), children=[edition])
    pro_or("design-checks", viewed["try"])

    # The primary existing actions stay single-owner and exact. Basic only
    # exposes the currently observed moment's decision. Advanced operations
    # remain in Pro; no action body or guard is reconstructed.
    primary = by_id["design-primary-actions"]
    primary["area"] = "main"
    primary["visibleIf"] = _or(pro, any_current)
    button_moments = {"accept": ("prototype",), "implement": ("build", "try", "release"), "checkpoint": ("try",),
                      "publication": ("try", "release"), "return": ("build", "try", "release")}
    for button in primary["inputs"]["buttons"]:
        if button["id"] in button_moments:
            button["visibleIf"] = _and(button.get("visibleIf") or "true",
                                       _or(pro, *[current[identity] for identity in button_moments[button["id"]]]))
    for identifier, label in {"accept": tr("Confirm design", "Подтвердить дизайн"),
                              "implement": tr("Create or refine", "Создать или доработать"),
                              "publication": tr("Continue with delivery", "Продолжить выпуск")}.items():
        next(row for row in primary["inputs"]["buttons"] if row["id"] == identifier).update(_local(label, "label"))
    lifecycle_actions = pro_or("builder-core-lifecycle-actions", current["try"], current["release"])
    clarification = pro_or("model-clarification-actions", _and(current["build"], "$state.workbench.clarification.pending"))
    clarification["area"] = "main"
    decision_guide = {
        "idea": tr("Clarify the intended result before agreeing to its design.", "Уточните ожидаемый результат, прежде чем согласовывать дизайн."),
        "prototype": tr("If the design suits you, confirm the exact reviewed revision. This is not installation or publication.",
                        "Если дизайн подходит, подтвердите точную редакцию. Это не установка и не публикация."),
        "build": tr("Review the observed implementation result and any question before continuing.",
                    "Проверьте результат создания и ответьте на необходимые вопросы перед продолжением."),
        "try": tr("Review the actual verification and the separate private Beta before accepting its trial.",
                  "Проверьте результат и отдельную приватную Beta перед принятием пробной версии."),
        "release": tr("Choose the intended access and edition explicitly; another release channel does not follow automatically.",
                      "Явно выберите доступ и версию. Другой канал выпуска не включается автоматически."),
    }
    decision_children = [
        _group("activity-builder-question-" + row["id"], "main", surface="plain",
               title=row["decision"], description=decision_guide[row["id"]],
               visible=current[row["id"]])
        for row in BUILDER_ACTIVITY_DESIGN
    ]
    decision_card = _group("activity-builder-decision", "main", surface="emphasized",
        visible=_or(pro, any_current), children=[*decision_children, primary, lifecycle_actions, clarification])
    companion_ids = ["design-conversation-controls-side", "design-conversation-side-task",
                     "design-conversation-side-informal", "design-composer-side-informal"]
    # In Basic the companion supports the work instead of presenting model
    # configuration first. The old draft/route identity and owner model
    # selection are unchanged, including in detached conversation surfaces.
    for node in by_id.values():
        conversation = node.get("inputs", {}).get("conversation")
        if node["type"] == "ui.chat" and isinstance(conversation, dict):
            conversation["displayLabel"] = "$state.applicationTitle"
            if conversation.get("model"):
                conversation["model"]["visibleIf"] = pro
    companion = _group("activity-builder-companion", "conversation", visible="$state.workbenchView !== 'conversation'",
        children=[by_id[identity] for identity in companion_ids])
    headings = [_group("activity-builder-moment-" + row["id"], "main", surface="plain", heading="page",
                       title=row["purpose"], description=row["guidance"], visible=viewed[row["id"]])
                for row in BUILDER_ACTIVITY_DESIGN]
    # A reusable interface message, not domain-specific prose or a new data
    # service. The parameters use exact existing workbench stateBindings.
    prototype_heading = next(row for row in headings if row["id"] == "activity-builder-moment-prototype")
    prototype_heading["inputs"]["description_i18n"] = {
        "translations": tr("Review the Prototype of “{application}”, revision {revision}, using the selected data. Check whether the design suits you.",
                           "Проверьте прототип «{application}», редакция {revision}, на выбранных данных. Убедитесь, что дизайн вам подходит."),
        "dataParams": {
            "application": {"source": "state", "path": "applicationTitle",
                            "fallback": {"translations": tr("application", "приложение")}},
            "revision": {"source": "state", "path": "workbench.prototype_revision",
                         "fallback": "—"},
        },
    }
    moved = {"design-workbench-header", "design-revision-identity", "design-preview-commands", "design-preview-inline",
             "design-primary-actions", "builder-core-lifecycle-actions", "model-clarification-actions", *companion_ids}
    remaining = [by_id[row["id"]] for row in original if row["id"] not in moved]
    page["widgets"] = [goal, nav, pro_identity, aux_return, context, unavailable, unavailable_selection, *headings,
                       idea, requirements, preview_group, build, edition_card, *remaining, decision_card, companion]

    # Basic uses the same independent region roles but a different visual
    # placement. Retain the legacy conversation-focus variant and Pro mode.
    layout = page["layout"]
    variant = {key: copy.deepcopy(val) for key, val in layout.items() if key not in {"version", "variants"}}
    variant.update(id="activity-basic", when=_and(basic, "$state.workbenchView !== 'conversation'"),
                   density="comfortable", contentWidth="fluid")
    for region in variant["regions"]:
        if region["id"] == "toolbar":
            region["placement"] = {"band": "top", "order": 0}
        elif region["id"] == "work-status":
            region["placement"] = {"band": "top", "order": 1}
        elif region["id"] == "conversation":
            region["placement"] = {"band": "body", "order": 0}
            region["size"].update(minPx=280, preferredPx=360, maxPx=480)
        elif region["id"] == "main":
            region["placement"] = {"band": "body", "order": 10}
    layout.setdefault("variants", []).append(variant)
    page.setdefault("meta", {})["activity_projection"] = {
        "id": "builder-create-app", "kind": "journey", "observation": "existing_owner_read",
        "owner_tool": "builder_sdk_control_skill.get_workbench", "inspection": "local",
    }
    # Independent conservation check: no original executable action, data
    # source, or modal declaration is replaced by the activity composition.
    after = flatten_widgets(page["widgets"])
    by_after = {row["id"]: row for row in after}
    if len(after) != len(by_after) or not before_ids <= by_after.keys():
        raise ValueError("Activity adoption lost or duplicated an existing widget")
    for row in flatten_widgets(original):
        preserved = by_after[row["id"]]
        if preserved.get("actions") != row.get("actions") or preserved.get("dataSource") != row.get("dataSource"):
            raise ValueError("Existing owner action or read changed: " + row["id"])
    new_ids = by_after.keys() - before_ids
    for identity in new_ids:
        node = by_after[identity]
        if any(action.get("type") != "updateState" or
               not set(action.get("params") or {}) <= {"activityInspectedMoment", "viewProfile", "workbenchView"}
               for action in node.get("actions") or []):
            raise ValueError("Activity projection added a nonlocal command")
        source = node.get("dataSource")
        if source and source.get("kind") != "static" and not any(source == row.get("dataSource") for row in original):
            raise ValueError("Activity projection introduced an unreviewed owner read")
    receipt = {
        "schema": "adaos.e2e.builder_activity_adoption.v1",
        "scope": "isolated_source_candidate",
        "source_digest": "sha256:" + hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest(),
        "projected_digest": "sha256:" + hashlib.sha256(json.dumps(result, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest(),
        "preserved_widgets": len(before_ids),
        "preserved_actions": sum(len(row.get("actions") or []) for row in flatten_widgets(original)),
        "new_widgets": len(new_ids),
        "new_owner_actions": 0,
        "installed": False,
    }
    return result, receipt


def migrate_builder_workbench_handler(source: str) -> str:
    """Extend the exact existing get_workbench read; add no Tool or permission."""
    marker = '    payload["data_profile"] = data_profile\n'
    if source.count(marker) != 1 or 'payload["activity"]' in source:
        raise ValueError("Builder workbench owner source differs from the reviewed migration basis")
    return source.replace(marker, marker +
        '    payload["activity"] = workflow.project_activity(\n'
        '        {**state, "automation": implementation} if ownership["status"] == "resolved" else {},\n'
        '        subject_ref=f"{kind}:{project_id}", clarification_pending=bool(clarification.get("pending"))\n'
        '    )\n', 1)


def refresh_builder_activation_assessment(manifest_source: str, old_handler: bytes, new_handler: bytes) -> str:
    """Re-emit the exact compiler assessment, only if the activation policy is unchanged."""
    import yaml
    from adaos.services.skill.activation_assessment import inspect_handler_activation_source, recommended_activation

    manifest = yaml.safe_load(manifest_source)
    prior = manifest["runtime"]["activation"]
    canonical = lambda source: source.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    old = recommended_activation(manifest, inspect_handler_activation_source(canonical(old_handler)))
    new = recommended_activation(manifest, inspect_handler_activation_source(canonical(new_handler)))
    if prior != old:
        raise ValueError("The existing Builder activation assessment does not match its source")
    old_digest = old["assessment"]["handler_digest"]
    new_digest = new["assessment"]["handler_digest"]
    if ({**old["assessment"], "handler_digest": new_digest} != new["assessment"]
            or any(old[key] != new[key] for key in ("mode", "startup_allowed", "background_refresh"))):
        raise ValueError("The new activity read changes the admitted activation policy")
    if manifest_source.count(old_digest) != 1:
        raise ValueError("Handler assessment digest does not have one exact manifest location")
    updated = manifest_source.replace(old_digest, new_digest, 1)
    expected = copy.deepcopy(manifest)
    expected["runtime"]["activation"] = new
    if yaml.safe_load(updated) != expected:
        raise ValueError("Activation assessment refresh changed unrelated manifest facts")
    return updated


def _replace_tests(source: str, replacements: list[tuple[str, str]]) -> str:
    for prior, updated in replacements:
        if source.count(prior) != 1:
            raise ValueError("Reviewed legacy presentation assertion changed: " + prior[:80])
        source = source.replace(prior, updated, 1)
    return source


def migrate_builder_scenario_tests(source: str) -> str:
    """Update only the assertions deliberately changed by the experience design.

    Exact owner target, modal, command/permission and Preview assertions in
    the existing suite remain unchanged. Browser qualification independently
    exercises the compound local/current/owner guards.
    """
    source = _replace_tests(source, [
        ('''assert feedback_list["visibleIf"] == "$state.workbenchView === 'development-feedback'"''',
         '''assert feedback_list["visibleIf"] == "($state.viewProfile === 'detailed') && ($state.workbenchView === 'development-feedback')"'''),
        ('''assert widgets["publication-workspace-actions"]["visibleIf"] == "$state.workbenchView === 'deliveries'"''',
         '''assert widgets["publication-workspace-actions"]["visibleIf"] == "($state.viewProfile === 'detailed') && ($state.workbenchView === 'deliveries')"'''),
        ('''    header = _by_id(webui)["design-workbench-header"]
    assert header["inputs"]["statusDataSource"]["value"]["target_label"] == "$state.workbench.revision_label"''',
         '''    widgets = _by_id(webui)
    identity = widgets["activity-builder-pro-identity"]
    assert identity["dataSource"]["value"] == "$state.workbench"
    assert identity["inputs"]["fields"][0]["key"] == "revision_label"
    assert "prototype_revision" in {row["key"] for row in widgets["design-current-work"]["inputs"]["fields"]}'''),
        ('''    assert header_buttons[0]["label"] == "$state.applicationTitle"
    status = widgets["design-workbench-header"]["inputs"]["statusDataSource"]
    assert status["value"]["title"] == "$state.applicationTitle"''',
         '''    assert header_buttons[0]["label_i18n"]["translations"]["ru"] == "Мои приложения"
    assert widgets["activity-builder-goal"]["title"] == "$state.applicationTitle"
    assert widgets["activity-builder-goal"]["inputs"]["headingLevel"] == 1'''),
        ('''    for identity in ("design-primary-actions", "model-clarification-actions"):
        assert widgets[identity]["area"] == "commands"
    assert "visibleIf" not in widgets["design-primary-actions"]''',
         '''    decision = widgets["activity-builder-decision"]
    assert decision["inputs"]["surface"] == "emphasized"
    assert {"design-primary-actions", "model-clarification-actions"} <= {row["id"] for row in decision["children"]}
    for identity in ("design-primary-actions", "model-clarification-actions"):
        assert widgets[identity]["area"] == "main"
    assert "$state.viewProfile === 'detailed'" in widgets["design-primary-actions"]["visibleIf"]
    assert "$state.workbench.activity.current_ref" in widgets["design-primary-actions"]["visibleIf"]'''),
        ('''    assert inline["visibleIf"] == "$state.workbenchView === 'result'"''',
         '''    assert "$state.workbenchView === 'result'" in inline["visibleIf"]
    assert "$state.viewProfile === 'detailed'" in inline["visibleIf"]
    assert "$state.activityInspectedMoment === 'prototype'" in inline["visibleIf"]
    assert "$state.workbench.activity.subject_ref === $state.workbench.project_ref" in inline["visibleIf"]
    assert "$state.workbench.object_type === $state.selectedProjectKind" in inline["visibleIf"]
    assert "$state.workbench.object_id === $state.selectedProjectId" in inline["visibleIf"]'''),
    ])
    return source + '''

def test_purposeful_activity_navigation_retains_exact_owner_and_local_inspection():
    webui = _load("webui.json")
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    widgets = _by_id(webui)
    assert page["initialState"]["activityInspectedMoment"] is None
    navigation = widgets["activity-builder-steps"]
    assert navigation["inputs"]["variant"] == "steps"
    assert navigation["inputs"]["defaultCurrent"] is True
    assert navigation["actions"] == [{"id": "inspect", "on": "select", "type": "updateState",
                                     "params": {"activityInspectedMoment": "$event.id"}}]
    assert navigation["dataSource"]["kind"] == "static" and not navigation["dataSource"].get("literal")
    assert [row["id"] for row in navigation["dataSource"]["value"]] == ["idea", "prototype", "build", "try", "release"]
    for row in navigation["dataSource"]["value"]:
        owner = "$state.workbench.activity.moments." + row["id"]
        assert row["current"] == owner + ".current"
        assert row["completed"] == owner + ".completed"
        assert row["disabled"] == owner + ".disabled"
        assert "$state.workbench.activity.current_ref === '" + row["id"] + "'" in widgets["activity-builder-question-" + row["id"]]["visibleIf"]
    assert "$state.workbench.activity.subject_ref === $state.workbench.project_ref" in navigation["visibleIf"]
    assert "$state.workbench.object_type === $state.selectedProjectKind" in navigation["visibleIf"]
    assert "$state.workbench.object_id === $state.selectedProjectId" in navigation["visibleIf"]
    assert "$state.workbench.activity.generation === $state.workflowGeneration" in navigation["visibleIf"]
    variant = next(row for row in page["layout"]["variants"] if row["id"] == "activity-basic")
    regions = {row["id"]: row for row in variant["regions"]}
    assert regions["conversation"]["placement"] == {"band": "body", "order": 0}
    assert regions["main"]["placement"] == {"band": "body", "order": 10}
    assert widgets["design-current-work"]["dataSource"]["name"] == "builder_sdk_control_skill.get_workbench"
    assert widgets["design-current-work"]["inputs"]["stateBindings"]["workbench"] == "view"
    assert widgets["activity-builder-return-current"]["actions"][0]["params"] == {"activityInspectedMoment": None}
    message = widgets["activity-builder-moment-prototype"]["inputs"]["description_i18n"]
    assert set(message["dataParams"]) == {"application", "revision"}
    assert message["dataParams"]["application"]["path"] == "applicationTitle"
    assert message["dataParams"]["revision"]["path"] == "workbench.prototype_revision"
    assert widgets["design-current-work"]["inputs"]["showReadState"] is True
    for identity in ("design-conversation-side-task", "design-conversation-full-task"):
        conversation = widgets[identity]["inputs"]["conversation"]
        assert conversation["label"] == "$state.selectedProjectId"
        assert conversation["displayLabel"] == "$state.applicationTitle"
        assert conversation["model"]["visibleIf"] == "$state.viewProfile === 'detailed'"
'''


def migrate_builder_process_tests(source: str) -> str:
    return _replace_tests(source, [
        ('''    assert widgets["implement"]["visibleIf"] == (
        "$state.commands.start_automation || " + correction
        + " || $state.commands.recover_validated_automation"
    )''',
         '''    original = "$state.commands.start_automation || " + correction + " || $state.commands.recover_validated_automation"
    visibility = widgets["implement"]["visibleIf"]
    assert visibility.startswith("(" + original + ") && ")
    assert "$state.viewProfile === 'detailed'" in visibility
    assert "$state.workbench.activity.current_ref === 'build'" in visibility
    assert "$state.workbench.activity.current_ref === 'try'" in visibility
    assert "$state.workbench.activity.current_ref === 'release'" in visibility'''),
        ('''    assert {clause.strip() for clause in opener["visibleIf"].split("||")} == {
        "$state.canPrepareCandidate", "$state.canAcceptCandidate", "$state.canPublish",
        "$state.commands.reconcile_publication",
    }''',
         '''    original = "$state.canPrepareCandidate || $state.canAcceptCandidate || $state.canPublish || $state.commands.reconcile_publication"
    assert opener["visibleIf"].startswith("(" + original + ") && ")
    assert "$state.viewProfile === 'detailed'" in opener["visibleIf"]
    assert "$state.workbench.activity.current_ref === 'try'" in opener["visibleIf"]
    assert "$state.workbench.activity.current_ref === 'release'" in opener["visibleIf"]'''),
    ])
