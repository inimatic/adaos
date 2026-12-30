from __future__ import annotations

import copy
from types import SimpleNamespace

import pytest

from adaos.services.builder.prototype_acceptance import (
    admit_prototype_acceptance,
    build_prototype_acceptance,
)
from adaos.services.builder.workflow import BuilderWorkflowError


def test_review_read_reports_capability_blockers_without_an_approval_plan():
    from adaos.services.builder.human_review import review_plan

    webui = _webui()
    gap = {"code": "file_navigation_unsupported", "requirement_ref": "req:navigation",
           "detail": "The two panels cannot show this navigation path."}
    webui["ui"]["application"]["desktop"]["pageSchema"]["meta"] = {"builder": {"capability_gaps": [gap]}}
    state = {"active_phase": "prototype", "prototype": {"head_revision": "006"}, "generation": 14,
             "change": {"change_id": "change-2", "status": "in_progress"}}
    source = {"project_ref": "scenario:files", "change_id": "change-2", "revision": "006", "webui": webui,
              "request": "Show a navigation path", "prototype_resources": []}
    workflow = SimpleNamespace(describe=lambda *_: state, _prototype_assessment_inputs=lambda *_: source)

    blocked = review_plan(workflow, "scenario", "files", include_blockers=True)
    assert blocked["status"] == "blocked" and blocked["revision"] == "006" and blocked["generation"] == 14
    assert "digest" not in blocked
    assert blocked["checks"][1] == {"id": "review.gap.1", "title": gap["detail"],
                                    "code": gap["code"], "requirement_ref": gap["requirement_ref"]}
    with pytest.raises(BuilderWorkflowError, match="unresolved platform capability gaps"):
        review_plan(workflow, "scenario", "files")


def test_shipped_canvas_becomes_reviewable_when_the_author_changes_its_content():
    import json
    from pathlib import Path
    from adaos.services.builder.prototype_stage import is_initial_canvas

    template = Path(__file__).resolve().parents[1] / "src/adaos/scenario_templates/scenario_default/webui.json"
    webui = json.loads(template.read_text(encoding="utf-8"))
    assert is_initial_canvas(webui)
    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    page["meta"]["builder"].pop("empty_canvas", None)
    assert is_initial_canvas(webui)
    page["widgets"][0]["inputs"]["fields"][0]["content"] = "Today's voyage is HAR-017."
    assert not is_initial_canvas(webui)


def _webui() -> dict:
    return {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "kanban",
                        "layout": {
                            "version": 2,
                            "pattern": "board",
                            "density": "comfortable",
                            "regions": [{
                                "id": "main",
                                "role": "main",
                                "presentation": {"wide": "pane", "compact": "stack"},
                            }],
                        },
                        "initialState": {"searchQuery": ""},
                        "widgets": [
                            {
                                "id": "search",
                                "type": "input.text",
                                "area": "main",
                                "actions": [
                                    {
                                        "on": "change",
                                        "type": "updateState",
                                        "params": {"searchQuery": "$event.value"},
                                    }
                                ],
                            },
                            {
                                "id": "tasks",
                                "type": "collection.board",
                                "area": "main",
                                "inputs": {
                                    "lanes": [
                                        {"id": "planned", "label": "Planned"},
                                        {"id": "doing", "label": "In progress"},
                                        {"id": "done", "label": "Done"},
                                    ],
                                    "laneKey": "status",
                                    "titleKey": "title",
                                    "dragDrop": True,
                                },
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": "prototype.kanban_card",
                                    "query": {"search": "$state.searchQuery"},
                                },
                                "actions": [
                                    {
                                        "on": "move",
                                        "type": "resourceOperation",
                                        "target": "prototype.kanban_card",
                                        "params": {
                                            "operation_id": "update",
                                            "record_id": "$event.id",
                                            "payload": "$event.patch",
                                        },
                                    },
                                    {
                                        "on": "add",
                                        "type": "openModal",
                                        "params": {"modalId": "create-card"},
                                    },
                                    {
                                        "on": "click:edit",
                                        "type": "updateState",
                                        "params": {
                                            "selectedRecord": "$event",
                                            "selectedRecordId": "$event.id",
                                        },
                                    },
                                    {
                                        "on": "click:edit",
                                        "type": "openModal",
                                        "params": {"modalId": "edit-card"},
                                    },
                                    {
                                        "on": "click:delete",
                                        "type": "resourceOperation",
                                        "target": "prototype.kanban_card",
                                        "params": {
                                            "operation_id": "delete",
                                            "record_id": "$event.id",
                                        },
                                    },
                                ],
                            }
                        ],
                    }
                },
                "modals": {
                    "create-card": {
                        "id": "create-card",
                        "schema": {
                            "id": "create-card",
                            "layout": {
                                "version": 2,
                                "pattern": "task-flow",
                                "density": "comfortable",
                                "regions": [{
                                    "id": "main",
                                    "role": "main",
                                    "presentation": {"wide": "pane", "compact": "stack"},
                                }],
                            },
                            "widgets": [
                                {
                                    "id": "create-form",
                                    "type": "ui.form",
                                    "area": "main",
                                    "inputs": {
                                        "fields": [
                                            {"id": "title", "type": "text", "required": True},
                                            {
                                                "id": "status",
                                                "type": "select",
                                                "required": True,
                                                "options": [
                                                    {"label": "Planned", "value": "planned"},
                                                    {"label": "Doing", "value": "doing"},
                                                    {"label": "Done", "value": "done"},
                                                ],
                                            },
                                        ]
                                    },
                                    "actions": [
                                        {
                                            "on": "submit",
                                            "type": "resourceOperation",
                                            "target": "prototype.kanban_card",
                                            "params": {
                                                "operation_id": "create",
                                                "payload": "$event.values",
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                    "edit-card": {
                        "id": "edit-card",
                        "schema": {
                            "id": "edit-card",
                            "layout": {
                                "version": 2,
                                "pattern": "task-flow",
                                "density": "comfortable",
                                "regions": [{
                                    "id": "main",
                                    "role": "main",
                                    "presentation": {"wide": "pane", "compact": "stack"},
                                }],
                            },
                            "widgets": [
                                {
                                    "id": "edit-form",
                                    "type": "ui.form",
                                    "area": "main",
                                    "inputs": {
                                        "fields": [
                                            {"id": "title", "type": "text"},
                                            {"id": "status", "type": "text"},
                                        ]
                                    },
                                    "actions": [
                                        {
                                            "on": "submit",
                                            "type": "resourceOperation",
                                            "target": "prototype.kanban_card",
                                            "params": {
                                                "operation_id": "update",
                                                "record_id": "$state.selectedRecordId",
                                                "payload": "$event.values",
                                            },
                                        }
                                    ],
                                }
                            ],
                        },
                    },
                },
            }
        },
    }


def _behavior_checks() -> list[dict]:
    return [
        {"id": identifier, "status": "passed", "evidence_refs": [f"trace:{identifier}"]}
        for identifier in (
            "render.ready",
            "board.lanes",
            "board.select",
            "board.move",
            "board.move.alternative",
            "resource.query",
            "resource.filter",
            "resource.create",
            "resource.update",
            "resource.delete",
        )
    ]


def _visual_checks() -> list[dict]:
    return [
        {
            "breakpoint": "compact",
            "viewport": {"width": 390, "height": 844},
            "status": "passed",
            "evidence_ref": "screenshot:.tmp/kanban-compact.png",
        },
        {
            "breakpoint": "wide",
            "viewport": {"width": 1440, "height": 900},
            "status": "passed",
            "evidence_ref": "screenshot:.tmp/kanban-wide.png",
        },
    ]


def _acceptance(webui: dict | None = None) -> dict:
    return build_prototype_acceptance(
        acceptance_id="prototype-acceptance-1",
        project_ref="project:kanban",
        change_id="change-kanban",
        revision="003",
        webui=webui or _webui(),
        request=(
            "Create a Kanban board with filters and drag and drop. "
            "Allow users to create, edit, and delete cards."
        ),
        reviewer={"id": "agent:codex", "kind": "agent", "delegated_by": "user:owner"},
        behavior_checks=_behavior_checks(),
        visual_checks=_visual_checks(),
        prototype_records=[{"id": "card-1", "title": "Prepare venue", "status": "planned"}],
        accepted_at="2026-09-04T00:00:00+00:00",
    )


def test_build_and_admit_prototype_acceptance() -> None:
    acceptance = _acceptance()

    admitted = admit_prototype_acceptance(
        acceptance,
        expected_project_ref="project:kanban",
        expected_change_id="change-kanban",
        expected_revision="003",
        expected_webui_digest=acceptance["webui_digest"],
    )

    assert admitted == acceptance
    assert admitted["deterministic_evaluation"]["ok"] is True


def test_build_acceptance_forwards_project_domain_packs(monkeypatch) -> None:
    import adaos.services.builder.prototype_acceptance as acceptance_module

    observed: dict = {}

    def evaluate(request, webui, **kwargs):
        observed.update(kwargs)
        return {
            "ok": True,
            "qualification": {"requirements": {}},
            "capability_validation": {"ok": True, "findings": []},
            "postconditions": [],
            "capability_gaps": [],
        }

    monkeypatch.setattr(acceptance_module, "evaluate_ui_request", evaluate)

    build_prototype_acceptance(
        acceptance_id="prototype-acceptance-domain-pack",
        project_ref="project:applications",
        change_id="change-applications",
        revision="027",
        webui=_webui(),
        request="Manage installed Applications.",
        reviewer={"id": "agent:codex", "kind": "agent"},
        behavior_checks=[
            {
                "id": "render.ready",
                "status": "passed",
                "evidence_refs": ["browser:applications"],
            }
        ],
        visual_checks=_visual_checks(),
        domain_packs=("applications.compatibility.v1",),
    )

    assert observed["domain_packs"] == ("applications.compatibility.v1",)


@pytest.mark.parametrize("disclosure", [{"en": "Rule not enforced yet."}, {"ru": "Правило пока не исполняется."},
                                       {"en": "Rule not enforced yet.", "ru": "Правило пока не исполняется."}])
def test_acceptance_keeps_pending_rules_for_automation_and_does_not_mark_them_done(disclosure) -> None:
    from adaos.services.builder.prototype_stage import automation_acceptance_checks

    webui = _webui()
    obligation = {
        "requirement_ref": "job:01", "reason": "business_rule",
        "statement": "Enforce completion policy",
        "acceptance": "Reject invalid completion and preserve the saved record.",
        "disclosure": disclosure,
        "prototype_refs": ["view:tasks"], "status": "pending_automation",
        "brief_ref": "brief:" + "a" * 24, "brief_digest": "sha256:" + "a" * 64,
    }
    webui["ui"]["application"]["desktop"]["pageSchema"]["meta"] = {
        "builder": {"automation_requirements": [obligation]}
    }
    acceptance = _acceptance(webui)
    assert acceptance["acceptance_stage"] == "prototype"
    assert acceptance["automation_requirements"] == [obligation]
    assert "Reject invalid completion" in automation_acceptance_checks(acceptance)[0]
    assert "fixtures or disclosure alone do not pass" in automation_acceptance_checks(acceptance)[0]
    invalid = copy.deepcopy(webui)
    invalid["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]["automation_requirements"][0]["disclosure"] = {}
    with pytest.raises(BuilderWorkflowError, match="disclosure"):
        _acceptance(invalid)

    with pytest.raises(BuilderWorkflowError, match="automation requirements"):
        admit_prototype_acceptance(
            acceptance, expected_project_ref="project:kanban",
            expected_change_id="change-kanban", expected_revision="003",
            expected_webui_digest=acceptance["webui_digest"],
            expected_automation_requirements=[{**obligation, "acceptance": "Changed rule"}],
        )


def test_acceptance_pins_compact_cbs_intent() -> None:
    webui = _webui()
    intent = {
        "schema": "adaos.builder.cbs_intent.v1",
        "requirements": [
            {
                "id": "mail",
                "capability_ref": "capability:mail.messages.manage",
                "contract_range": "^1.0.0",
                "origin": "human_explicit",
            }
        ],
    }
    webui["ui"]["application"]["desktop"]["pageSchema"]["meta"] = {
        "builder": {"cbs_intent": intent}
    }

    acceptance = _acceptance(webui)

    assert acceptance["cbs_intent"] == intent
    admitted = admit_prototype_acceptance(
        acceptance,
        expected_project_ref="project:kanban",
        expected_change_id="change-kanban",
        expected_revision="003",
        expected_webui_digest=acceptance["webui_digest"],
        expected_cbs_intent=intent,
    )
    assert admitted["cbs_intent"] == intent
    with pytest.raises(BuilderWorkflowError, match="CBS intent"):
        admit_prototype_acceptance(
            acceptance,
            expected_project_ref="project:kanban",
            expected_change_id="change-kanban",
            expected_revision="003",
            expected_webui_digest=acceptance["webui_digest"],
            expected_cbs_intent={
                **intent,
                "requirements": [{**intent["requirements"][0], "contract_range": "^2.0.0"}],
            },
        )


def test_acceptance_does_not_excuse_a_true_platform_gap() -> None:
    webui = _webui()
    webui["ui"]["application"]["desktop"]["pageSchema"]["meta"] = {
        "builder": {"capability_gaps": [{"requirement_ref": "job:01", "code": "unsupported_view"}]}
    }
    with pytest.raises(BuilderWorkflowError, match="platform capability gaps"):
        _acceptance(webui)


def test_acceptance_evidence_capacity_includes_locale_snapshot() -> None:
    import json
    from pathlib import Path
    from jsonschema import Draft202012Validator, ValidationError

    abi = Path(__file__).parents[1] / "src/adaos/abi"
    candidate = json.loads((abi / "builder.semantic_prototype_candidate.v2.schema.json").read_text(encoding="utf-8"))
    schema = json.loads((abi / "builder.prototype_acceptance.v1.schema.json").read_text(encoding="utf-8"))
    limit = candidate["properties"]["resources"]["maxItems"]
    assert schema["properties"]["prototype_resources"]["maxItems"] == limit + 1
    acceptance = _acceptance()
    evidence = {"resource_type": "prototype.locale_dictionaries", "generation": 1, "record_count": 1,
                **{key: "sha256:" + "a" * 64 for key in ("definition_digest", "bundle_digest", "records_digest")}}
    acceptance["prototype_resources"] = [{**evidence, "resource_type": f"prototype.record_{index}"} for index in range(limit)] + [evidence]
    Draft202012Validator(schema).validate(acceptance)
    records_only = copy.deepcopy(acceptance)
    records_only["prototype_resources"][-1]["resource_type"] = "prototype.ninth_record_source"
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(records_only)
    acceptance["prototype_resources"].append({**evidence, "resource_type": "prototype.extra"})
    with pytest.raises(ValidationError):
        Draft202012Validator(schema).validate(acceptance)


def test_acceptance_requires_non_drag_move_evidence() -> None:
    checks = [item for item in _behavior_checks() if item["id"] != "board.move.alternative"]

    with pytest.raises(BuilderWorkflowError, match="board.move.alternative"):
        build_prototype_acceptance(
            acceptance_id="prototype-acceptance-1",
            project_ref="project:kanban",
            change_id="change-kanban",
            revision="003",
            webui=_webui(),
            request=(
                "Create a Kanban board with filters and drag and drop. "
                "Allow users to create, edit, and delete cards."
            ),
            reviewer={"id": "agent:codex", "kind": "agent"},
            behavior_checks=checks,
            visual_checks=_visual_checks(),
            prototype_records=[{"id": "card-1", "title": "Prepare venue", "status": "planned"}],
        )


def test_acceptance_digest_and_revision_are_fail_closed() -> None:
    acceptance = _acceptance()
    tampered = copy.deepcopy(acceptance)
    tampered["visual_checks"][0]["viewport"]["width"] = 400

    with pytest.raises(BuilderWorkflowError, match="digest"):
        admit_prototype_acceptance(
            tampered,
            expected_project_ref="project:kanban",
            expected_change_id="change-kanban",
            expected_revision="003",
            expected_webui_digest=acceptance["webui_digest"],
        )
    with pytest.raises(BuilderWorkflowError, match="stale"):
        admit_prototype_acceptance(
            acceptance,
            expected_project_ref="project:kanban",
            expected_change_id="change-kanban",
            expected_revision="004",
            expected_webui_digest=acceptance["webui_digest"],
        )


def test_resource_backed_acceptance_binds_the_reviewed_records() -> None:
    records = [
        {"id": f"{lane}-{index}", "title": f"{lane} {index}", "status": lane}
        for lane in ("planned", "doing", "done")
        for index in (1, 2)
    ]
    resources = [
        {
            "resource_type": "prototype.kanban_card",
            "bundle_digest": "sha256:" + "1" * 64,
            "definition_digest": "sha256:" + "2" * 64,
            "generation": 4,
            "record_count": 6,
            "records_digest": "sha256:" + "3" * 64,
        }
    ]

    acceptance = build_prototype_acceptance(
        acceptance_id="prototype-acceptance-resource",
        project_ref="project:kanban",
        change_id="change-kanban",
        revision="003",
        webui=_webui(),
        request=(
            "Create a Kanban board with three columns and exactly two sample cards in each column. "
            "Allow users to create, edit, and delete cards."
        ),
        reviewer={"id": "agent:codex", "kind": "agent"},
        behavior_checks=_behavior_checks(),
        visual_checks=_visual_checks(),
        prototype_records=records,
        prototype_resources=resources,
    )

    assert acceptance["deterministic_evaluation"]["ok"] is True
    assert acceptance["prototype_resources"] == resources
    admitted = admit_prototype_acceptance(
        acceptance,
        expected_project_ref="project:kanban",
        expected_change_id="change-kanban",
        expected_revision="003",
        expected_webui_digest=acceptance["webui_digest"],
        expected_prototype_resources=resources,
    )
    assert admitted == acceptance

    changed = copy.deepcopy(resources)
    changed[0]["records_digest"] = "sha256:" + "4" * 64
    with pytest.raises(BuilderWorkflowError, match="prototype_resources"):
        admit_prototype_acceptance(
            acceptance,
            expected_project_ref="project:kanban",
            expected_change_id="change-kanban",
            expected_revision="003",
            expected_webui_digest=acceptance["webui_digest"],
            expected_prototype_resources=changed,
        )
