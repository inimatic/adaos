from __future__ import annotations

import json
import copy
import pytest

from adaos.sdk.builder import intent, prototype
from adaos.services.builder.semantic_prototype import _brief_requirement_ids


@pytest.mark.parametrize("directive,owner", [
    ("Работа строго без MCP и других инструментов модели: вся необходимая справка и контракты переданы в полном контексте", "model_execution"),
    ("Используй выбранную модель личного ChatGPT gpt-example", "model_execution"),
    ("Prototype strictly without MCP or other model tools", "model_execution"),
    ("с нуля, не редактирование прежнего example_app", "source_preservation"),
    ("Это только Prototype: никаких Automation/Codex, публикации, установки Beta или внешних операций", "stage_boundary"),
    ("Do not inspect installed records, settings or secrets", "data_isolation"),
    ("After applying, stop for independent Prototype review", "stage_boundary"),
    ("do not start Automation or publish", "stage_boundary"),
    ("do not start Automation, Beta preparation or publication automatically", "stage_boundary"),
    ("Stop for Prototype review", "stage_boundary"),
    ("Do not inspect or copy installed Workspace/Trial records, settings values or credentials", "data_isolation"),
    ("Do not inspect or copy installed Workspace/Trial records, settings or credentials", "data_isolation"),
    ("Describe the implementation/data migration work needed by Automation", "automation_scope"),
    ("do not claim Prototype persistence is production persistence", "automation_scope"),
    ("Outline the implementation required for the Codex stage", "automation_scope"),
    ("Опиши работы по миграции данных для этапа автоматизации", "automation_scope"),
    ("Не выдавай хранение данных прототипа за промышленное хранение данных", "automation_scope"),
    ("Не запускай автоматизацию, подготовку beta или публикацию автоматически", "stage_boundary"),
    ("Refine the current Example prototype 003 only", "stage_boundary"),
    ("Do not rename the existing resource field identifiers merely to qualify references", "source_preservation"),
    ("reference qualification and field identity are different", "source_preservation"),
    ("Use the existing languages and preserve working behavior", "source_preservation"),
    ("real search and duplicate enforcement belong to Automation", "automation_scope"),
    ("Не читай пользовательские данные и секреты", "data_isolation"),
    ("Не запускай автоматизацию", "stage_boundary"),
    ("Сохрани существующие языки интерфейса", "source_preservation"),
])
def test_process_constraints_are_retained_without_fabricated_widget_proof(directive, owner):
    # Legacy Briefs keep their original content address and exact requirement IDs.
    brief = intent.compile_brief("Search requests by title.")
    brief["residual_requirements"].append({"id": "residual:process", "statement": directive,
                                          "evidence": ["intent.statement"], "confidence": 1.0})
    original = copy.deepcopy(brief)
    context = prototype.model_context(brief, compact=True)
    assert brief == original
    constraints = context["process_constraints"]
    assert constraints == [{"id": "residual:process", "statement": directive,
                            "kind": "residual", "verification_owner": owner}]
    assert "residual:process" not in _brief_requirement_ids(brief)
    assert all(row["id"] != "residual:process" for row in context["required_references"])
    assert any(row["kind"] == "operation" for row in context["required_references"])
    assert "not automatically passed" in context["process_constraint_policy"]


@pytest.mark.parametrize("statement", [
    "Покажи настройки подключения MCP в приложении",
    "Use a ChatGPT model selector in the application",
    "Do not delete completed records", "Prevent users from reading other users' secrets",
    "Do not start a timer before an item is selected", "Show a review before applying changes",
    "Do not inspect installed records in this application: offer a button for their owners instead",
    "Не удалять запись без подтверждения", "Не показывать секреты в таблице",
    "Use an Automation tab to show process status", "Preserve create and edit dialogs",
    "Do not start Automation tasks before the application owner selects a record",
    "Describe the data migration work in a panel with editable steps",
    "Do not claim a book before its owner approves",
    "Do not inspect production records without the user's consent in this application",
])
def test_ambiguous_and_application_rules_are_not_discarded_as_process_constraints(statement):
    from adaos.services.builder_intent import process_constraint_kind
    assert process_constraint_kind(statement) is None


def test_model_context_keeps_semantics_without_repeating_full_intent() -> None:
    statement = (
        "A coordinator saves an unfinished request and then completes it. "
        "Show an empty queue and prevent completion without an owner."
    )
    brief = intent.compile_brief(statement)

    context = prototype.model_context(brief)

    assert context["schema"] == "adaos.builder.prototype_model_context.v1"
    assert context["brief_ref"] == brief["brief_id"]
    assert context["brief_digest"] == brief["digest"]
    assert context["stage_contract"]["stage"] == "prototype"
    assert context["stage_contract"]["acceptance"] == "interactive_preview_not_production_readiness"
    assert "problem" not in context
    assert statement not in json.dumps(context)
    assert context["state_requirements"] == [
        {"job_ref": "job:01"},
        {"job_ref": "job:02"},
    ]
    assert context["constraints"]["locale"] == "en"
    assert context["boundaries"]["data_effects"] == "prototype_only"


def test_model_context_rejects_an_untyped_mapping() -> None:
    try:
        prototype.model_context({"schema": "other"})
    except ValueError as exc:
        assert "Prototype Brief" in str(exc)
    else:
        raise AssertionError("untyped context must be rejected")


def test_model_context_assigns_stable_ids_to_independent_state_requirements() -> None:
    brief = intent.compile_brief(
        "Move work through New, In progress, Blocked and Done."
    )

    context = prototype.model_context(brief)

    assert context["state_requirements"] == [
        {"id": "representative_state:01", "statement": "New"},
        {"id": "representative_state:02", "statement": "In progress"},
        {"id": "representative_state:03", "statement": "Blocked"},
        {"id": "representative_state:04", "statement": "Done"},
    ]


def test_model_context_keeps_attachment_capture_without_renderer_terms() -> None:
    brief = intent.compile_brief(
        "A field worker uploads a photo before completing the report."
    )

    context = prototype.model_context(brief)

    assert context["information_requirements"] == [
        {
            "id": "information:01",
            "kind": "attachment",
            "interaction": "capture",
            "statement": "uploads a photo",
        }
    ]
    assert "fileUpload" not in json.dumps(context)


def test_model_context_keeps_residual_requirements_addressable() -> None:
    brief = intent.compile_brief(
        "Record expenses; compare this month with the previous month."
    )

    context = prototype.model_context(brief)

    assert context["residual_requirements"] == [
        {
            "id": "residual:01",
            "statement": "compare this month with the previous month",
        }
    ]


def test_context_compacts_job_aliases_without_losing_requirement_inventory() -> None:
    brief = prototype.merge_briefs(
        intent.compile_brief("Create a new application for a small team."),
        intent.compile_brief("Edit a request and edit its owner. Search records; show empty results."),
    )
    context = prototype.model_context(brief)
    required_ids = {item["id"] for item in context["required_references"]}
    related_job_refs = {
        ref
        for operation in context["operations"]
        for ref in operation["related_job_refs"]
    }
    assert required_ids | related_job_refs == _brief_requirement_ids(brief)
    assert required_ids.isdisjoint(related_job_refs)
    edits = [item for item in context["operations"] if item["kind"] == "update"]
    assert len(edits) == 2
    assert edits[0]["statement"] != edits[1]["statement"]
    assert all(item["related_job_refs"] for item in edits)
    assert all(item["source_clause"] == "Edit a request and edit its owner" for item in edits)
    assert all(item["target"]["state"] == "unknown" for item in edits)


def test_context_preserves_coordinated_operation_context_without_guessing_target() -> None:
    context = prototype.model_context(intent.compile_brief("Assign or remove a person from a shift."))
    operations = context["operations"]
    assert len(operations) == 2
    assert "person" in operations[0]["source_clause"]
    assert "shift" in operations[0]["source_clause"]
    assert operations[0]["target"]["state"] == "unknown"


def test_residual_and_state_with_identical_text_keep_distinct_proof_obligations() -> None:
    brief = intent.compile_brief("Добавь реалистичные данные и пустой список дефицита.")
    context = prototype.model_context(brief, compact=True)
    required = {item["id"]: item for item in context["required_references"]}
    assert "residual:01" in required
    assert "representative_state:01" in required
    assert required["residual:01"]["kind"] == "residual"
    assert required["representative_state:01"]["kind"] == "representative_state"


def test_compound_procurement_states_are_visible_to_the_model_before_validation() -> None:
    text = "Собирать заявку на закупку. Добавь реалистичные данные, валюту и единицы измерения, пустой список дефицита и состояние ожидания решения."
    brief = intent.compile_brief(text)
    assert brief["representative_states"]["value"] == ["пустой список дефицита", "состояние ожидания решения"]
    context = prototype.model_context(brief, compact=True)
    state_refs = {item["id"] for item in context["required_references"] if item["kind"] == "representative_state"}
    assert state_refs == {"representative_state:01", "representative_state:02"}
    assert state_refs.issubset(_brief_requirement_ids(brief))


def test_compact_context_preserves_exact_inventory_without_repeated_statements() -> None:
    brief = intent.compile_brief("Assign or remove a person from a shift. Search records.")
    full = prototype.model_context(brief)
    compact = prototype.model_context(brief, compact=True)
    assert compact["schema"].endswith(".v2")
    assert compact["required_references"] == full["required_references"]
    assert "stage_contract" not in compact
    assert "primary_jobs" not in compact
    assert all("statement" not in item for item in compact["operations"])
    assert "source_clause" not in compact["operations"][0]
    assert full["operations"][0]["source_clause"]
    assert len(json.dumps(compact)) < len(json.dumps(full))


def test_output_locales_default_to_current_language_and_preserve_explicit_translations() -> None:
    assert prototype.output_locales("Show a queue", locale="ru-RU") == ("en", "ru")
    assert prototype.output_locales("Show a queue", locale="fr-FR") == ("en", "fr")
    assert prototype.output_locales("Make it bilingual EN/RU", locale="en") == ("en", "ru")
    assert prototype.output_locales("На русском и английском", locale="ru") == ("en", "ru")
    assert prototype.output_locales("Show a queue", locale="ru", existing=["en"]) == ("en",)


def test_output_locale_agrees_with_admitted_brief_over_node_default() -> None:
    statement = "Интерфейс на русском. Покажи очередь заявок."
    brief = intent.compile_brief(statement)
    assert prototype.model_context(brief)["constraints"]["locale"] == "ru"
    assert prototype.output_locales(statement, locale="en", brief=brief) == ("ru",)
    assert prototype.output_locales(statement, locale="en", existing=["en"], brief=brief) == ("en", "ru")


def test_wrapped_sentence_does_not_lose_cancel_constraint_or_action_context() -> None:
    statement = "При отмене редактирования список не\nменяется. По клику на строке покажи\nподробности выбранной записи."
    context = prototype.model_context(intent.compile_brief(statement))
    serialized = json.dumps(context, ensure_ascii=False)
    assert "При отмене редактирования список не" in serialized
    assert "По клику на строке покажи" in serialized
