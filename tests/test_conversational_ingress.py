from __future__ import annotations

import json
from pathlib import Path
from shutil import copytree

import yaml

from adaos.sdk.builder import conversation
from adaos.services.conversational_compiler import resolve_message
from adaos.services.governed_workflow import compile_definition, new_instance, workflow_ref


EXAMPLE = Path(__file__).parents[1] / "src/adaos/skills_templates/conversational_workflow"


def _instance_ref() -> dict:
    definition = compile_definition(json.loads((EXAMPLE / "workflow.json").read_text(encoding="utf-8")))
    instance = new_instance(definition, "release:demo")
    return workflow_ref(
        "workflow",
        instance["instance_id"],
        version=instance["definition_version"],
        generation=instance["generation"],
        digest=instance["definition_digest"],
    )


def test_web_telegram_voice_and_text_share_one_package_bound_proposal() -> None:
    proposals = {
        channel: conversation.emit_intent_proposal(
            EXAMPLE,
            manifest_name="skill.yaml",
            intent_id="submit_release",
            source_text="Submit the release",
            source_message_id=f"message:{channel}",
            conversation_id="conversation:demo",
            locale="en",
            channel=channel,
            modality="voice" if channel == "voice" else "text",
            workflow_instance_ref=_instance_ref(),
        )
        for channel in ("web", "telegram", "voice", "text")
    }

    acts = [proposal["semantic_acts"][0] for proposal in proposals.values()]
    assert {act["kind"] for act in acts} == {"workflow_command"}
    assert {act["command"] for act in acts} == {"submit"}
    assert {act["arguments"]["risk"] for act in acts} == {"isolated_write"}
    assert len({proposal["provenance"]["package_digest"] for proposal in proposals.values()}) == 1
    assert {proposal["input_context"]["channel"] for proposal in proposals.values()} == {
        "web",
        "telegram",
        "voice",
        "text",
    }


def test_informational_acts_keep_their_kind_and_turn_context_without_invoking_an_affordance(tmp_path):
    root = copytree(EXAMPLE, tmp_path / "example")
    path = root / "conversational/input.yaml"
    source = yaml.safe_load(path.read_text(encoding="utf-8"))
    kinds = ("question", "feedback", "unrelated")
    for kind in kinds:
        source["intents"].append({
            "id": f"test.{kind}", "kind": kind, "description": kind,
            "affordance_id": "submit_release" if kind == "question" else None,
            "workflow": None, "skill_invocation": None, "example_ids": [], "slots": [],
        })
    path.write_text(yaml.safe_dump(source), encoding="utf-8")
    focus = workflow_ref("command_context", "project:test-project")
    route = workflow_ref("reply_route", "dialog:test")
    for kind in kinds:
        result = conversation.emit_intent_proposal(
            root, manifest_name="skill.yaml", intent_id=f"test.{kind}", source_text="How does release work?",
            source_message_id=f"turn:{kind}", conversation_id="dialog:test", locale="en",
            channel="telegram", context_ref=focus, reply_route_ref=route,
        )
        act, = result["semantic_acts"]
        assert act["kind"] == kind and act["command"] is None and act["skill_invocation"] is None
        assert result["input_context"]["channel"] == "telegram"
        assert result["input_context"]["context_ref"] == focus
        assert result["input_context"]["reply_route_ref"] == route


def test_semantic_output_is_localized_before_channel_materialization() -> None:
    output = conversation.semantic_output(
        EXAMPLE,
        manifest_name="skill.yaml",
        output_ref="release_submitted",
        conversation_id="conversation:demo",
        locale="en-GB",
    )

    assert output["summary"] == "Release submitted for review."
    assert output["metadata"]["requested_locale"] == "en-GB"
    assert output["metadata"]["locale"] == "en"
    assert output["metadata"]["locale_fallback"] is True
    assert output["provenance"]["package_digest"].startswith("sha256:")


def test_locale_fallback_is_deterministic_and_catalog_bound() -> None:
    bundle = {
        "default_locale": "en",
        "supported_locales": ["en", "ru"],
        "catalog_digest": "sha256:" + "1" * 64,
        "catalogs": {
            "en": {"status.ready": "Ready"},
            "ru": {"status.ready": "Готово"},
        },
    }
    assert resolve_message(bundle, "status.ready", locale="ru-RU")["text"] == "Готово"
    assert resolve_message(bundle, "status.ready", locale="de", fallback="Ready")["text"] == "Ready"
