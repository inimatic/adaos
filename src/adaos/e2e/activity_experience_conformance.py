"""Model-free purpose-first reference designs.

The Builder facts come from the frozen recipe/planning UX specimen. The PM
reference retains parallel executor facts. All observations are synthetic:
no service, preview owner, operation, or decision is executed by the fixture.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from adaos.services.builder_intent import capture_intent, compile_prototype_brief


def tr(en: str, ru: str) -> dict[str, str]:
    return {"en": en, "ru": ru}


def summary(identity: str, title: dict, text: dict, region: str = "result") -> dict:
    return {"id": identity, "capability_ref": "static.markdown", "region_role": region, "title": title,
            "binding_mode": "fixture", "binding_contract": "adaos.ui.workspace_summary_fixture.v1",
            "fixture": {"text": text}, "proof": {"kind": "summary_present"}}


def moment(identity, label, caption, purpose, guidance, focal, supporting=(), decision=None):
    return {"id": identity, "label": label, "caption": caption, "purpose": purpose, "guidance": guidance,
            "focal_refs": list(focal), "supporting_refs": list(supporting), "decision": decision}


def decision(question, guidance, *surfaces):
    return {"question": question, "guidance": guidance, "surface_refs": list(surfaces)}


def _reference_source(root: Path, name: str):
    folder = root / "tests/fixtures/composable_workspaces"
    return [json.loads((folder / f"{name}.{kind}.json").read_text(encoding="utf-8")) for kind in ("candidate", "brief")]


def activity_reference(root: Path, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    candidate, prior = _reference_source(root, name)
    candidate["document_id"] = f"activity-{name}-reference"
    interface = copy.deepcopy(prior["interface_context"])
    layout = candidate["layout"]
    workspace = layout["workspace"]
    surfaces = {row["id"]: row for row in candidate["capability_surfaces"]}
    if name == "builder":
        candidate["title"] = tr("Recipes and shopping", "Рецепты и покупки")
        # The project header/goal/stepper explain the person's activity. The
        # familiar chat and exact observation surfaces remain ordinary owners.
        chat = surfaces["builder-dialogue"]
        chat["title"] = tr("Builder · AI companion", "Builder · помощник")
        chat["fixture"]["agent_label"] = tr("Builder", "Builder")
        chat["fixture"]["messages"][0]["text"] = tr(
            "I want to plan meals for a week and get one shopping list, so I don't forget groceries.",
            "Хочу планировать меню на неделю и получать один список покупок, чтобы не забывать продукты.")
        chat["fixture"]["messages"][1]["text"] = tr(
            "I prepared a sample week and shopping list. Review the layout before building. The real interactive Preview is not connected to this reference.",
            "Подготовил пример меню на неделю и списка покупок. Посмотрите дизайн перед созданием. Реальный интерактивный Preview в этом образце не подключён.")
        surfaces["builder-authority"] = summary("builder-authority", tr("Your idea", "Ваш замысел"), tr(
            "Recipes and shopping. For yourself and your family. Plan meals weekly and generate one shopping list.",
            "Рецепты и покупки. Для себя и семьи. Планировать меню на неделю и автоматически получать общий список покупок."))
        surfaces["first-results"] = summary("first-results", tr("First result", "Первый результат"), tr(
            "Plan dishes for the week. See the added dish in your menu. Collect one shopping list that updates when dishes are added. Use it comfortably on a phone.",
            "Планировать блюда на неделю: добавить блюдо и увидеть его в меню. Получать общий список покупок: список обновляется после добавления блюда. Пользоваться на телефоне."))
        menu = copy.deepcopy(surfaces["editions"])
        menu.update(id="sample-menu", title=tr("Week of 14–20 December", "Неделя 14–20 дек."),
                    presentation="cards", details_title=tr("Selected meal · sample", "Выбранное блюдо · пример"))
        recipes = [
            ("omelette", "Omelette with herbs", "Омлет с зеленью", "Mon · breakfast", "Пн · завтрак"),
            ("rice", "Rice with vegetables", "Рис с овощами", "Tue · lunch", "Вт · обед"),
            ("salad", "Tomato salad", "Салат с томатами", "Wed · dinner", "Ср · ужин"),
        ]
        menu["fixture"] = {"initial_selection_ref": "omelette", "items": [
            {"id": identity, "title": tr(en, ru), "subtitle": tr(day_en, day_ru), "status": tr("Meal planned", "В меню"),
             "current": False, "eligible": True, "reference": f"sample:meal:{identity}",
             "evidence": tr("Test data—not a customer record.", "Тестовые данные, не запись пользователя.")}
            for identity, en, ru, day_en, day_ru in recipes]}
        menu["proof"] = {"kind": "inspection_selection", "selected_ref": "omelette", "item_count": len(recipes)}
        surfaces["sample-menu"] = menu
        surfaces.pop("editions")
        surfaces["sample-shopping"] = summary("sample-shopping", tr("Shopping list", "Список покупок"), tr(
            "Eggs · 4, milk · 250 ml, rice · 200 g, tomatoes · 500 g, herbs · 1 bunch. Five sample entries, not an actual computed list.",
            "Яйца · 4 шт., молоко · 250 мл, рис · 200 г, томаты · 500 г, зелень · 1 пучок. Пять позиций примера, не результат вычисления."))
        surfaces["preview-slot"] = {"id": "preview-slot", "capability_ref": "visual.workspacePreview", "region_role": "inspector",
            "title": tr("Live Preview", "Интерактивный Preview"), "binding_mode": "fixture",
            "binding_contract": "adaos.ui.workspace_preview.v1", "min_height_px": 280,
            "fixture": {"status": "not_selected"}, "proof": {"kind": "preview_availability", "status": "not_selected"}}
        surfaces["builder-operation"] = summary("builder-operation", tr("Create the application", "Создать приложение"), tr(
            "Implementation starts only after design approval. No operation is running.",
            "Реализация начинается только после согласования дизайна. Операция не запущена."))
        surfaces["builder-metric"]["title"] = tr("Scenarios to implement", "Сценариев для реализации")
        surfaces["builder-metric"]["fixture"].update(value=3, label=tr("Planned scenarios", "Сценариев в плане"), unit=None)
        surfaces["builder-metric"]["proof"]["value"] = 3
        surfaces["builder-next"] = summary("builder-next", tr("Private Beta", "Приватная Beta"), tr(
            "After implementation, prepare a separate private Beta on your desktop. No Beta exists yet.",
            "После реализации подготовить отдельную приватную Beta на вашем рабочем столе. Beta пока нет."))
        surfaces["release-info"] = summary("release-info", tr("Start using the application", "Начать пользоваться приложением"), tr(
            "Private Stable, public Beta and public Stable are separate decisions after the trial.",
            "Приватная Stable, публичная Beta и публичная Stable — отдельные решения после проверки."))
        surfaces["builder-pro"] = summary("builder-pro", tr("Pro · evidence", "Pro · сведения"), tr(
            "Prototype P02 is sample data. No live source, receipt, desktop installation or user decision is bound.",
            "Прототип P02 — образец. Реальные исходник, отчёт, установка и решение пользователя не подключены."), "inspector")
        # Remove the technical bottom band; decisions belong beside the work.
        layout["regions"] = [row for row in layout["regions"] if row["id"] != "commands"]
        for mode in workspace["mode_switcher"]["modes"]:
            mode["region_refs"].remove("commands")
        next(row for row in layout["regions"] if row["id"] == "dialogue").update(min_px=280, preferred_px=360, max_px=440)
        workspace["groups"] = []
        workspace["compact_peers"]["members"][0]["label"] = tr("Your work", "Ваша работа")
        workspace["compact_peers"]["members"][1]["label"] = tr("With Builder", "С Builder")
        labels = [tr("Idea", "Идея"), tr("Prototype", "Прототип"), tr("Build", "Создание"), tr("Try", "Проверка"), tr("Release", "Выпуск")]
        moments = [
            moment("idea", labels[0], tr("What to make", "Что создаём"), tr("What should your application do?", "Что должно делать приложение?"),
                   tr("Agree on the result first; then review the design.", "Сначала договоримся о результате, затем Builder предложит интерфейс."),
                   ["surface:builder-authority", "surface:first-results"]),
            moment("prototype", labels[1], tr("Your solution", "Ваше решение"), tr("Try your application", "Попробуйте ваше приложение"),
                   tr("Review the menu and shopping list. Prototype P02 is a sample with test data; live preview is not bound.",
                      "Посмотрите, удобно ли пользоваться меню и списком покупок. Прототип P02 — пример на тестовых данных; реальный Preview не подключён."),
                   ["surface:sample-menu", "surface:sample-shopping"], decision=decision(tr("Does this design work for you?", "Такой дизайн вам подходит?"), tr(
                       "Review the menu, shopping list and phone layout. Approval advances real work only with an exact owner decision. This fixture has no such action.",
                       "Проверьте меню, покупки и вид на телефоне. Подтверждение дизайна требует точного решения владельца; в этом образце оно недоступно."))),
            moment("build", labels[2], tr("How it works", "Как это работает"), tr("Create the working application", "Создайте работающее приложение"),
                   tr("The implementation has not started.", "Реализация ещё не началась."), ["surface:builder-operation"], ["surface:builder-metric"]),
            moment("try", labels[3], tr("Try it out", "Попробовать в деле"), tr("Try the private Beta", "Попробуйте приложение в деле"),
                   None, ["surface:builder-next"]),
            moment("release", labels[4], tr("Start using", "Начать пользоваться"), tr("Your application on the desktop", "Ваше приложение на рабочем столе"),
                   None, ["surface:release-info"]),
        ]
        states = [("idea", "completed", True, tr("Done", "Готово")),
                  ("prototype", "ready", True, tr("Review", "Согласование")),
                  *[(identity, "not_started", False, tr("Not started", "Не начато")) for identity in ("build", "try", "release")]]
        layout["activity"] = {"id": "create-app", "kind": "journey",
            "goal": tr("Plan your meals and shop from one list. Prototype P02 · No version on your desktop yet",
                       "Планируйте меню и покупки одним списком. Прототип P02 · На рабочем столе пока нет версии"),
            "header_region_ref": "toolbar", "focus_region_ref": "result", "companion_ref": "surface:builder-dialogue",
            "moments": moments, "observation": {"binding_mode": "fixture", "current_ref": "prototype", "initial_inspected_ref": "prototype",
                "states": [{"moment_ref": identity, "status": status, "eligible": eligible, "status_label": label}
                           for identity, status, eligible, label in states]}}
    elif name == "pm":
        candidate["title"] = tr("Conference interpretation service", "Синхронный перевод конференции")
        # Two independent executor observations remain in the same focus.
        workspace["groups"] = [{
            "id": "parallel-executors", "region_ref": "result", "title": tr("Parallel activities", "Параллельная работа"),
            "layout": "grid", "gap": "md", "columns": 2, "expanded": None,
            "members": [{"ref": "surface:" + identity, "slot": "body"} for identity in ("pm-operation", "pm-site-operation")],
        }]
        companion = next(row["id"] for row in surfaces.values() if row["capability_ref"] == "ui.chat")
        next_decision = next(row["id"] for row in surfaces.values() if row["region_role"] == "commands")
        surfaces[next_decision]["region_role"] = "result"
        layout["regions"] = [row for row in layout["regions"] if row["id"] != "commands"]
        for mode in workspace["mode_switcher"]["modes"]:
            mode["region_refs"].remove("commands")
        layout["activity"] = {"id": "first-user", "kind": "focus",
            "goal": tr("From idea to the first user: service, sales page and evidence", "От идеи до первого пользователя: сервис, страница продаж и результат"),
            "header_region_ref": "toolbar", "focus_region_ref": "result", "companion_ref": "surface:" + companion,
            "moments": [moment("launch", tr("Launch", "Запуск"), None,
                tr("Bring the results together", "Соберите результат для запуска"),
                tr("Builder and Site Studio work in parallel. Review each result against its criteria.",
                   "Builder и Site Studio работают параллельно. Проверьте каждый результат по его критериям."),
                ["group:parallel-executors", "surface:executors"], ["surface:pm-metric"],
                decision(tr("Ready for the first user?", "Готовы к первому пользователю?"), tr(
                    "No publication or acceptance is inferred from these observations.", "Публикация или согласование не следуют автоматически из этих наблюдений."),
                    "surface:" + next_decision))], "observation": None}
    else:
        raise ValueError("Unknown activity reference")
    candidate["capability_surfaces"] = list(surfaces.values())
    activity = layout["activity"]
    candidate["requirement_bindings"][0]["semantic_refs"] = [
        {"kind": "activity", "id": activity["id"]},
        *[{"kind": "moment", "id": row["id"]} for row in activity["moments"] if row["id"] in {"idea", "prototype", "launch"}],
        *[{"kind": "surface", "id": row["id"]} for row in surfaces.values()],
    ]
    interface["layout"] = copy.deepcopy(layout)
    capabilities = sorted({row["capability_ref"] for row in surfaces.values()})
    interface["functional_surface_refs"] = capabilities
    interface["capability_refs"] = capabilities
    brief = compile_prototype_brief(capture_intent(prior["problem"]["value"]), interface_context=interface)
    return candidate, brief


def parameterized_activity_reference(root: Path, name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """Same experience with message templates separated from existing content."""
    candidate, previous = activity_reference(root, name)
    activity = candidate["layout"]["activity"]
    if name == "builder":
        moment = next(row for row in activity["moments"] if row["id"] == "prototype")
        moment["guidance"] = {
            "kind": "message",
            "translations": tr("Review: {result}, {secondary}. This is a Prototype on test data.",
                               "Проверьте: {result}, {secondary}. Это прототип на тестовых данных."),
            "parameters": [
                {"name": "result", "surface_ref": "surface:sample-menu", "field": "title"},
                {"name": "secondary", "surface_ref": "surface:sample-shopping", "field": "title"},
            ],
        }
        # A generic question contains no data dependencies.
        moment["decision"]["question"] = {
            "kind": "message", "translations": tr("Does this design work for you?", "Такой дизайн вам подходит?"),
            "parameters": [],
        }
    elif name == "pm":
        activity["moments"][0]["guidance"] = {
            "kind": "message",
            "translations": tr("Review each result independently: {app}, {site}.",
                               "Проверьте каждый результат независимо: {app}, {site}."),
            "parameters": [
                {"name": "app", "surface_ref": "surface:pm-operation", "field": "title"},
                {"name": "site", "surface_ref": "surface:pm-site-operation", "field": "title"},
            ],
        }
    else:
        raise ValueError("Unknown parameterized reference")
    interface = copy.deepcopy(previous["interface_context"])
    interface["layout"] = copy.deepcopy(candidate["layout"])
    return candidate, compile_prototype_brief(capture_intent(previous["problem"]["value"]), interface_context=interface)


def advisory_activity_reference(root: Path, name: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Reviewed reference slices, not an actual native model output.

    Keep the same essential instruction and existing fixture values while
    adding one explicitly optional contextual tip. The independent witness
    computes the text from the original planned values, not from the DOM.
    """
    candidate, previous = parameterized_activity_reference(root,name)
    activity=candidate["layout"]["activity"]
    for moment in activity["moments"]:moment["advice"]=None
    if name=="builder":
        selected=next(row for row in activity["moments"] if row["id"]=="prototype")
        selected["advice"]={"kind":"message","translations":tr(
            "You can inspect {sample} again without changing the current moment.",
            "Можно снова посмотреть {sample}, не меняя текущий этап."),
            "parameters":[{"name":"sample","surface_ref":"surface:sample-menu","field":"title"}]}
    else:
        selected=activity["moments"][0]
        selected["advice"]={"kind":"message","translations":tr(
            "You can return to {work} evidence without accepting the decision.",
            "Можно вернуться к сведениям о {work}, не принимая решение."),
            "parameters":[{"name":"work","surface_ref":"surface:pm-operation","field":"title"}]}
    # An adjustable independent companion lets a real viewport test vary only
    # the focal group's available width without changing semantic content.
    companion=next(row for row in candidate["capability_surfaces"] if "surface:"+row["id"]==activity["companion_ref"])
    region=next(row for row in candidate["layout"]["regions"] if row["id"]==companion["region_role"])
    region.update(min_px=280,preferred_px=360,max_px=680)
    activity["geometry"]={"region_refs":[region["id"]],"viewport_refs":[]}
    interface=copy.deepcopy(previous["interface_context"]);interface["layout"]=copy.deepcopy(candidate["layout"])
    brief=compile_prototype_brief(capture_intent(previous["problem"]["value"]),interface_context=interface)
    surfaces={"surface:"+row["id"]:row for row in candidate["capability_surfaces"]}
    def render(value,locale):
        if value.get("kind")!="message":return value[locale]
        text=value["translations"][locale]
        for parameter in value["parameters"]:
            assert parameter["field"]=="title"
            text=text.replace("{"+parameter["name"]+"}",surfaces[parameter["surface_ref"]]["title"][locale])
        return text
    proof={"case":name,"activity_id":activity["id"],"moment":selected["id"],
        "heading":"activity-"+activity["id"]+"-"+selected["id"]+"-heading","companion_region":region["id"],
        "companion":companion["id"],"expected":{locale:{field:render(selected[field],locale)
            for field in ("purpose","guidance","advice")} for locale in ("en","ru")},
        "synthetic_reviewed_reference":True,"native_model_called":False,"human_acceptance":False,"external_effects":False}
    return candidate,brief,proof


def structural_advisory_reference(root: Path) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Same independent concurrent observations and optional tip, with geometry-only grouping."""
    candidate, previous, proof = advisory_activity_reference(root, "pm")
    group = next(row for row in candidate["layout"]["workspace"]["groups"] if row["id"] == "parallel-executors")
    assert group["layout"] == "grid" and group["title"] and len(group["members"]) == 2
    expected = {"widget_id": "workspace-group-" + group["id"], "semantic_ref": "group:" + group["id"],
                "previous_title": copy.deepcopy(group["title"]),
                "member_ids": [row["ref"].partition(":")[2] for row in group["members"]], "layout": "grid"}
    group["title"] = None
    interface = copy.deepcopy(previous["interface_context"])
    interface["layout"] = copy.deepcopy(candidate["layout"])
    brief = compile_prototype_brief(capture_intent(previous["problem"]["value"]), interface_context=interface)
    return candidate, brief, {**proof, "structural_group": expected}


def reviewed_activity_native_task(root: Path, name: str, project_ref: str, *, parameterized=False):
    """Only reviewed design and task facts enter the native authoring input.

    Do not supply the retained candidate, its proof objects or compiled WebUI
    to the model. The independently retained source is used by the oracle.
    """
    _, reference = parameterized_activity_reference(root, name) if parameterized else activity_reference(root, name)
    design = copy.deepcopy(reference["interface_context"])
    shared = [
        ("experience", "Preserve the reviewed activity, all moment and surface refs, independent current and inspected state, and companion placement exactly. The selected activity profile permits up to 24 surfaces, superseding the legacy default of 8."),
        ("authority", "All observations are bilingual illustrative fixtures. Do not introduce resource commands, live owner bindings, actual approval, payments, or publication."),
    ]
    if parameterized:
        shared.append(("copy", "Preserve typed localized message templates and their named parameter source refs/fields exactly. Vary contextual values only in the declared surface data. A phrase or sample value creates no new Automation obligation."))
    if name == "builder":
        statement = ("Create an English and Russian fixture-only Builder review workspace for a family recipe planner, "
                     "showing Idea as agreed, Prototype P02 as the current design review, Build, Try and Release as unavailable, "
                     "an example weekly menu and shopping list, and a persistent illustrative conversation with a local unsent draft; "
                     "all interactions inspect local sample data only, no live owner action.")
        if parameterized:
            # Explicitly distinguish the companion's existing local editor
            # from a request to model an independent persisted business state.
            statement = ("Create an English and Russian fixture-only Builder review workspace for a family recipe planner, "
                         "showing Idea as agreed, Prototype P02 as the current design review, Build, Try and Release as unavailable, "
                         "an example weekly menu and shopping list, and an inline companion with illustrative chat history and a local draft editor; "
                         "the unsent draft is presentation-only browser state, not a business record or new storage requirement; "
                         "all interactions inspect local sample data only, no live owner action.")
        facts = [
            ("conversation", "In dialogue use builder-dialogue as ui.chat, two messages: user wants meal planning and one shopping list; Builder offers test data for design review, not a live Preview."),
            ("idea", "In result use builder-authority and first-results as static.markdown: recipes and shopping for the family, three first outcomes (week menu, automatically updated shopping list, comfortable phone use)."),
            ("prototype", "In result use sample-menu as Cards with exact Details: omelette (herb omelette, sample:meal:omelette), rice (vegetable rice, sample:meal:rice), salad (tomato salad, sample:meal:salad); all eligible, none current, inspect omelette initially. Each has sample-only evidence. sample-shopping is a static.markdown summary of five sample grocery entries, not a computed list."),
            ("creation", "In result use builder-operation as static.markdown: implementation not started and awaits design approval; builder-metric shows exactly 3 planned scenarios, not money or completed checks."),
            ("later", "In result use builder-next and release-info as static.markdown: separate private Beta on desktop after implementation, separate private Stable/public Beta/public Stable decisions later, no release asserted."),
            ("professional", "In inspector use builder-pro as static.markdown for illustrative diagnostics only and preview-slot as visual.workspacePreview with exactly not_selected status; no target or owner invented."),
        ]
    elif name == "pm":
        statement = ("Create an English and Russian fixture-only PM workspace for the first-user demonstration of a conference interpretation service, "
                     "with parallel independent Builder and Site Studio result observations, optional unbound video marketing, "
                     "a persistent illustrative conversation with a local unsent draft, exact local result inspection and unavailable external acceptance; "
                     "no live payment or publication.")
        facts = [
            ("conversation", "In dialogue use pm-dialogue as ui.chat, two messages: first-user demonstration requested, Builder and Site Studio work independently, video marketing optional."),
            ("goal", "In goal use pm-goal as static.markdown: first qualified user, demonstration not commercial revenue."),
            ("executors", "In result use executors as Cards with exact Details: executor-site (site:landing/rev-12, eligible, not current, ready for review, criterion offer and contact); executor-app (application:demo/rev-9, eligible, current, running, criterion multilingual workflow); executor-video (video:not-bound, not eligible/current, input required, no evidence). Initially inspect executor-app."),
            ("parallel", "In result use pm-operation and pm-site-operation as independent feedback.taskProgress fixtures, respectively operation-build-9 revision 9 running and operation-site-12 revision 12 completed. No progress counts or stages. pm-metric shows exactly 3 observed executors."),
            ("review", "In result use pm-next as feedback.taskProgress fixture id external-acceptance-unbound revision 0 status unknown, no progress or stages. Message explicitly says external acceptance, payment and publication are unavailable. If a representative state is projected, bind it to this observation, never an active executor."),
        ]
    else:
        raise ValueError("Unknown native activity case")
    design["acceptance"] = [{"id": identity, "kind": "interaction", "statement": text}
                            for identity, text in [*shared, *facts]]
    intent = capture_intent(statement, locale="en", project_ref=project_ref,
                            source={"kind": "chat", "ref": "native-activity-qualification"})
    return intent, compile_prototype_brief(intent, interface_context=design)


def native_activity_oracle(root: Path, name: str, result: dict[str, Any], brief: dict[str, Any]) -> dict[str, Any]:
    """Check identities and evidence independent of model wording/ordering."""
    reference, _ = activity_reference(root, name)
    document = result["semantic_document"]
    if document["layout"] != brief["interface_context"]["layout"]:
        raise ValueError("Actual model changed the reviewed activity design")
    if any(document[key] for key in ("resources", "views", "commands", "relationships")) or document.get("capability_gaps") or document.get("automation_requirements"):
        raise ValueError("Activity witness gained effect authority or unresolved gaps")
    actual = {row["id"]: row for row in document["capability_surfaces"]}
    expected = {row["id"]: row for row in reference["capability_surfaces"]}
    if set(expected) != set(actual):
        raise ValueError("Different activity surface inventory: " + ", ".join(sorted(actual)))
    for identity, row in expected.items():
        real = actual[identity]
        capability = "feedback.taskProgress" if identity == "pm-next" else row["capability_ref"]
        if (real["capability_ref"], real["region_role"], real["binding_mode"]) != (capability, row["region_role"], "fixture"):
            raise ValueError("Different activity surface binding: " + identity)
        value, prior = real["fixture"], row["fixture"]
        if identity == "pm-next":
            if (value["id"], value["revision"], value["status"], value["progress"], value["stages"]) != (
                "external-acceptance-unbound", 0, "unknown", None, []
            ) or value["message"] is None or "unavailable" not in value["message"]["en"].lower():
                raise ValueError("The external decision is not explicitly unbound")
        elif capability == "ui.list":
            keys = ("reference", "current", "eligible")
            def rows(fixture):
                return {item["id"]: tuple(item[key] for key in keys) for item in fixture["items"]}
            if real["presentation"] != row["presentation"] or value["initial_selection_ref"] != prior["initial_selection_ref"] or rows(value) != rows(prior):
                raise ValueError("Different exact collection observation: " + identity)
            if any((item["evidence"] is not None) != item["eligible"] for item in value["items"]):
                raise ValueError("Invalid sample evidence: " + identity)
        elif capability == "feedback.taskProgress":
            if any(value[key] != prior[key] for key in ("id", "revision", "status", "progress", "stages")):
                raise ValueError("Different independent operation observation: " + identity)
        elif capability == "visual.metricTile" and value["value"] != prior["value"]:
            raise ValueError("Different fixture metric: " + identity)
        elif capability == "visual.workspacePreview" and value != {"status": "not_selected"}:
            raise ValueError("Fixture acquired a real Preview")
        elif capability == "ui.chat" and (len(value["messages"]) != 2 or
            [message["sender"] for message in value["messages"]] != ["user", "assistant"]):
            raise ValueError("Fixture conversation changed")
    return {"status": "passed", "activity_kind": document["layout"]["activity"]["kind"],
            "surface_ids": sorted(actual), "no_effects": True, "human_acceptance": False}


def bound_activity_reference(root: Path) -> dict[str, Any]:
    """Independent browser replay of exact synthetic owner snapshots.

    Uses the same trusted navigation lowerer as the legacy Builder source
    migration. The owner's state is supplied explicitly; no real read/write
    is performed by this reference.
    """
    from .builder_activity_adoption import BUILDER_ACTIVITY_DESIGN, _group, _command
    from adaos.services.builder.activity_projection import project_builder_activity
    from adaos.services.builder.semantic_activity import compile_bound_activity_navigation
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate

    candidate, brief = activity_reference(root, "builder")
    compiled = compile_semantic_prototype_candidate(candidate, brief=brief, project_ref="fixture:activity-builder")
    webui = copy.deepcopy(compiled["webui"])
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    page["id"] = "bound-activity-reference"
    page["meta"] = {"fixture": "synthetic exact owner observations, no installed application"}
    page["layout"].pop("variants", None)
    page["layout"]["regions"] = [row for row in page["layout"]["regions"] if row["id"] != "inspector"]
    retained = [row for row in page["widgets"] if row["id"] in {"activity-create-app-goal", "activity-create-app-companion"}]
    subject = "project:activity-bound-fixture"
    initial = {"object_id": "fixture", "generation": 7,
        "change": {"change_id": "c1", "request": "Plan meals", "status": "in_progress"},
        "prototype": {"head_revision": "002", "stable": False, "status": "working", "acceptance_required": True},
        "automation": {}, "delivery": {}, "publication": {}, "workflow_description": {"state": "prototype_editing"}}
    next_state = copy.deepcopy(initial)
    next_state.update(generation=8, workflow_description={"state": "automation_running"})
    next_state["change"]["status"] = "approved"
    next_state["prototype"].update(stable=True, acceptance={"revision": "002"})
    next_state["automation"] = {"source_prototype_revision": "002", "status": "running", "head_task_id": "task:fixture"}
    before, after = [project_builder_activity(row, subject_ref=subject) for row in (initial, next_state)]
    binding = compile_bound_activity_navigation(BUILDER_ACTIVITY_DESIGN, identifier="bound-activity-steps", region="toolbar",
        owner_state="boundActivity", inspected_key="inspectedMoment", subject_key="subject", generation_key="generation")
    page["initialState"] = {"boundActivity": before, "subject": subject, "generation": before["generation"], "inspectedMoment": None}
    moments = [_group("bound-activity-" + row["id"], "result", title=row["purpose"], description=row["guidance"],
                         surface="plain", heading="page", visible=binding["moment_guards"][row["id"]])
               for row in BUILDER_ACTIVITY_DESIGN]
    decisions = [_group("bound-activity-decision-" + row["id"], "result", title=row["decision"],
                          surface="emphasized", visible=binding["decision_guards"][row["id"]])
                 for row in BUILDER_ACTIVITY_DESIGN]
    history = _group("bound-activity-history", "result", title=tr("Viewing an earlier moment", "Просмотр другого этапа"),
        surface="emphasized", visible=binding["historical_guard"], children=[
            _command("bound-activity-return", "result", tr("Return to current work", "К текущей работе"), {"inspectedMoment": None})])
    unavailable = _group("bound-activity-unavailable", "result", title=tr("Owner observation unavailable", "Нет наблюдения владельца"),
        surface="outlined", visible="!(" + binding["authority_guard"] + ")")
    page["widgets"] = [*retained, binding["navigation"], unavailable, history, *moments, *decisions]
    return {"webui": webui, "before": before, "after": after, "locale_dictionaries": compiled["locale_dictionaries"]}


def recipe_preview_reference() -> dict[str, Any]:
    """A deliberately local interactive sample for the real embedded Preview.

    This is test data from the frozen UX design, not a claim that a recipe
    domain backend or aggregation service has been implemented.
    """
    from .builder_activity_adoption import _group, _local

    def row(identity, en, ru, day_en, day_ru):
        return {"id": identity, **_local(tr(en, ru), "title"), **_local(tr(day_en, day_ru), "subtitle")}
    meals = [row("omelette", "Omelette with herbs", "Омлет с зеленью", "Mon · breakfast", "Пн · завтрак"),
             row("rice", "Rice with vegetables", "Рис с овощами", "Tue · lunch", "Вт · обед"),
             row("salad", "Tomato salad", "Салат с томатами", "Wed · dinner", "Ср · ужин")]
    extra = row("extra", "Cucumber salad", "Салат с огурцом", "Thu · lunch", "Чт · обед")
    products = [("eggs", "Eggs · 4", "Яйца · 4 шт."), ("milk", "Milk · 250 ml", "Молоко · 250 мл"),
                ("rice", "Rice · 200 g", "Рис · 200 г"), ("tomato", "Tomatoes · 500 g", "Томаты · 500 г"),
                ("herbs", "Herbs · 1 bunch", "Зелень · 1 пучок"), ("cucumber", "Cucumbers · 2", "Огурцы · 2 шт.")]
    title = tr("Recipes and shopping", "Рецепты и покупки")
    tabs = {"id": "recipe-sections", "type": "ui.actions", "area": "toolbar",
            "inputs": {"variant": "tabs", "selectedStateKey": "recipeSection", "buttons": [
                {"id": "menu", **_local(tr("Menu", "Меню"), "label")},
                {"id": "shopping", **_local(tr("Shopping", "Покупки"), "label")}]},
            "actions": [{"on": "click:menu", "type": "updateState", "params": {"recipeSection": "menu"}},
                        {"on": "click:shopping", "type": "updateState", "params": {"recipeSection": "shopping"}}]}
    add = {"id": "recipe-add", "type": "ui.actions", "area": "main", "slot": "header",
           "inputs": {"buttons": [{"id": "add", **_local(tr("Add dish", "Добавить блюдо"), "label"),
                                  "enabledIf": "$state.extraDish !== true", "kind": "primary"}]},
           "actions": [{"on": "click:add", "type": "updateState", "params": {"extraDish": True, "meals": [*meals, extra]}}]}
    cards = {"id": "recipe-menu-cards", "type": "ui.list", "area": "main",
             "dataSource": {"kind": "static", "value": "$state.meals"},
             "inputs": {"variant": "cards", "itemIdKey": "id", "titleKey": "title", "subtitleKey": "subtitle", "cardMinWidth": 150}}
    menu = _group("recipe-menu", "main", title=tr("Week of 14–20 December", "Неделя 14–20 дек."),
                  description=tr("Try adding a dish, then open Shopping.", "Попробуйте добавить блюдо, затем откройте покупки."),
                  surface="card", visible="$state.recipeSection === 'menu'", children=[add, cards])
    toggles = []
    for identity, en, ru in products:
        key = "bought_" + identity
        item = {"id": "recipe-product-" + identity, "type": "input.toggle", "area": "main",
                "inputs": {**_local(tr(en, ru), "label"), "value": "$state." + key},
                "actions": [{"on": "change", "type": "updateState", "params": {key: "$event.value"}}]}
        if identity == "cucumber":
            item["visibleIf"] = "$state.extraDish === true"
        toggles.append(item)
    shopping = _group("recipe-shopping", "main", title=tr("Shopping list", "Список покупок"),
        description=tr("Mark the products you have bought. The extra sample dish adds cucumbers.", "Отметьте купленные продукты. Дополнительное блюдо добавляет огурцы."),
        surface="card", visible="$state.recipeSection === 'shopping'", children=toggles)
    return {"schema": "adaos.webui.v1", "ui": {"application": {"desktop": {"pageSchema": {
        "id": "recipe-preview-fixture", **_local(title, "title"),
        "layout": {"version": 2, "pattern": "document", "density": "comfortable", "contentWidth": "fluid",
            "scroll": "page", "regions": [
                {"id": "toolbar", "role": "toolbar", "presentation": {"wide": "pane", "compact": "stack"}},
                {"id": "main", "role": "main", "priority": 100, "size": {"grow": 1}, "presentation": {"wide": "pane", "compact": "stack"}}]},
        "initialState": {"recipeSection": "menu", "extraDish": False, "meals": meals,
                         **{"bought_" + product[0]: False for product in products}},
        "meta": {"fixture": "test data; local UI interaction only"},
        "widgets": [_group("recipe-title", "toolbar", title=title, description=tr("Prototype · test data", "Прототип · тестовые данные"),
                            surface="plain", heading="page", level=1), tabs, menu, shopping],
    }}}}}
