from __future__ import annotations

import json
from pathlib import Path

from jsonschema import Draft202012Validator

from adaos.services.prompt_rules import (
    context_capsule_request,
    load_prompt_rule_registry,
    select_prompt_rules,
)
from adaos.services.context_control import ContextControlService


def test_prompt_rule_registry_is_versioned_and_selects_by_facets() -> None:
    registry = load_prompt_rule_registry()
    schema = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "src"
            / "adaos"
            / "abi"
            / "builder.prompt_rule_registry.v1.schema.json"
        ).read_text(encoding="utf-8")
    )

    Draft202012Validator(schema).validate(
        {key: value for key, value in registry.items() if key != "digest"}
    )
    assert registry["schema"] == "adaos.builder.prompt_rule_registry.v1"
    assert registry["version"] == "0.7.8"
    assert registry["digest"].startswith("sha256:")
    assert len({item["id"] for item in registry["items"]}) == len(registry["items"])
    assert [
        item["id"]
        for item in select_prompt_rules(
            target_type="skill",
            evidence="webui.json uses response_job for a subnet member status",
        )
    ] == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.skill.webui_tool_contract.v2",
        "adaos.skill.async_llm_job.v1",
        "adaos.skill.member_subnet.v1",
    ]


def test_prompt_rule_registry_uses_structured_task_facts() -> None:
    ids = [
        item["id"]
        for item in select_prompt_rules(
            target_type="skill",
            evidence="rename the visible control",
            facts={
                "profile": "resource_crud",
                "target_files": [
                    "skills/demo/handlers/main.py",
                    "skills/demo/webui.json",
                ],
                "target_refs": ["resource:demo.note"],
            },
        )
    ]

    assert ids[:4] == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.skill.webui_tool_contract.v2",
        "adaos.ui.declarative_state.v1",
    ]
    assert "adaos.skill.resource_storage.v1" in ids


def test_visual_reference_applies_to_design_handoffs() -> None:
    selected = select_prompt_rules(target_type="scenario", evidence="Перенести HTML-черновик в WebUI")
    rule = next(item for item in selected if item["id"] == "adaos.ui.visual_reference.v1")
    assert any("same usable content widths" in text for text in rule["rules"])
    assert all(item["id"] != rule["id"] for item in select_prompt_rules(target_type="scenario", evidence="Rename a field"))


def test_scenario_always_gets_composition_boundary() -> None:
    ids = [
        item["id"]
        for item in select_prompt_rules(
            target_type="scenario",
            evidence="rename a title",
        )
    ]

    assert ids == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.scenario.composition_boundary.v1",
    ]
    rule = next(item for item in select_prompt_rules(target_type="scenario", evidence="repair release tests")
                if item["id"] == "adaos.scenario.composition_boundary.v1")
    assert any("derived runtime descriptor" in text and "historical" in text for text in rule["rules"])
    assert any("Preserve those guards" in text and "release test" in text for text in rule["rules"])


def test_structured_facts_select_rules_without_english_text_markers() -> None:
    ids = [
        item["id"]
        for item in select_prompt_rules(
            target_type="skill",
            evidence="Нужно корректно переживать повторный запуск после обновления.",
            facts={
                "concepts": ["validation"],
                "surface_kinds": ["background"],
                "operation_kinds": ["validate"],
                "data_planes": [],
                "effects": ["publication"],
                "requires_lifecycle": True,
            },
        )
    ]

    assert "adaos.skill.runtime_lifecycle.v1" in ids
    assert "adaos.skill.python_lifecycle.v1" in ids
    assert "adaos.builder.durable_work.v1" in ids
    assert "adaos.ui.declarative_state.v1" not in ids


def test_prompt_rule_capsule_registration_is_idempotent_and_searchable(
    tmp_path,
) -> None:
    contexts = ContextControlService(tmp_path)
    rule = next(
        item
        for item in select_prompt_rules(
            target_type="skill",
            evidence="webui.json",
        )
        if item["id"] == "adaos.skill.webui_tool_contract.v2"
    )

    first = contexts.register_capsule(context_capsule_request(rule))
    second = contexts.register_capsule(context_capsule_request(rule))

    assert second["capsule_id"] == first["capsule_id"]
    assert second["digest"] == first["digest"]
    assert contexts.list_capsules(search="skill.yaml exports.tools", limit=1) == [first]


def test_applications_builder_gets_lifecycle_authority_capsule() -> None:
    selected = select_prompt_rules(
        target_type="scenario",
        evidence="Create the Applications catalog with prerelease and stable controls",
        facts={"concepts": ["application", "catalog", "prerelease"]},
        domain_packs=("applications.compatibility.v1",),
    )
    rule = next(
        item for item in selected if item["id"] == "adaos.application.lifecycle.v1"
    )

    assert "adaos.sdk.builder.applications" in rule["rules"][0]
    assert "top-level `trials`" in rule["rules"][1]


def test_generic_prompt_rules_do_not_retrieve_subject_policies() -> None:
    selected = select_prompt_rules(
        target_type="scenario",
        evidence="Create the Applications catalog with prerelease and stable controls",
        facts={"concepts": ["application", "catalog", "prerelease"]},
    )

    assert all("adaos.application." not in item["id"] for item in selected)
    assert all("adaos.research." not in item["id"] for item in selected)


def test_human_decision_rule_is_selected_independently_from_conversation() -> None:
    selected = select_prompt_rules(
        target_type="skill",
        evidence="Delete the selected release only after owner approval.",
        facts={
            "effects": ["destructive", "human_decision"],
            "requires_human_decision": True,
            "requires_conversation": False,
        },
    )
    ids = [item["id"] for item in selected]

    assert "adaos.skill.human_decision.v1" in ids
    rules = next(
        item["rules"]
        for item in selected
        if item["id"] == "adaos.skill.human_decision.v1"
    )
    assert any("explicit standard action preset" in rule for rule in rules)
    assert any("successful callback is not an observed outcome" in rule for rule in rules)
    assert any("required_decision" in rule and "future deadline" in rule for rule in rules)
