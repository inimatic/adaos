from __future__ import annotations

import copy
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from adaos.sdk.developer.prototypes import derive_board_resource_spec
from adaos.services import skill_factory_worker as worker_module
from adaos.services.resources.prototype import (
    PrototypeResourceService,
    prototype_webui_digest,
)
from adaos.services.root.service import _rewrite_skill_template_identity
from adaos.services.skill_factory import SkillFactoryService
from adaos.services.skill_factory_mcp import task_scope_enabled_tools
from adaos.services.skill_factory_sources import (
    SourceSnapshotError,
    capture_source_snapshot,
    materialize_source_snapshot,
    source_tree_digest,
    verify_source_snapshot,
)
from adaos.services.skill_factory_worker import (
    CodexRunResult,
    LocalSkillFactoryWorker,
    SubprocessCodexExecutor,
    _candidate_check_report,
    _codex_budget_exceeded_receipt,
    _codex_failure_detail,
    _codex_budget_observed_tokens,
    _codex_hard_safety_limits,
    _codex_jsonl_usage,
    _codex_jsonl_live_budget_estimate,
    _codex_jsonl_root_mcp_evidence,
    _codex_prompt_budget_check,
    _classify_worker_failure,
    _context_packet_prompt_projection,
    _descriptor_working_set_prompt_projection,
    _deterministic_repair_prompt,
    _enforce_continuation_model_policy,
    _loads_strict_json,
    _materialize_digest_addressed_compiler_views,
    _rehydrate_context_compiler_facets,
    _implementation_brief_prompt,
    _model_root_mcp_profile,
    _persisted_descriptor_working_set_evidence,
    _root_mcp_profile_from_assignment,
    _task_mcp_descriptor_working_set,
    _task_mcp_validation_evidence,
)


def test_model_root_mcp_keeps_only_dev_ticket_tools_after_descriptor_prefetch() -> None:
    profile = _model_root_mcp_profile(
        {
            "mcp": {
                "scope": [
                    "read_capability_snapshot",
                    "read_development_tickets",
                ]
            }
        },
        {
            "enabled": True,
            "server_name": "adaos_task_root",
            "url": "https://root.invalid/mcp",
            "enabled_tools": task_scope_enabled_tools(
                ["read_capability_snapshot", "read_development_tickets"]
            ),
        },
        descriptor_working_set={"schema": "adaos.builder.descriptor_working_set.v1"},
    )

    assert profile is not None
    assert profile["enabled_tools"] == task_scope_enabled_tools(
        ["read_development_tickets"]
    )


def test_prototype_handoff_expands_exact_authorized_files_without_weakening_scope() -> None:
    paths = LocalSkillFactoryWorker._prototype_resource_authorized_paths(
        {
            "project_ref": "scenario:manager",
            "companion_skill_id": "manager_skill",
            "resources": [
                {
                    "declaration_path": (
                        "skills/manager_skill/resources/hosts.resource.json"
                    )
                },
                {"declaration_path": "skills/other_skill/escape.json"},
            ],
        }
    )

    assert paths == {
        "scenarios/manager/webui.json",
        "skills/manager_skill/skill.yaml",
        "skills/manager_skill/resources/hosts.resource.json",
    }

def test_model_root_mcp_is_omitted_after_prefetch_without_live_ticket_scope() -> None:
    assert (
        _model_root_mcp_profile(
            {"mcp": {"scope": ["read_capability_snapshot"]}},
            {"enabled": True, "enabled_tools": ["search_descriptors"]},
            descriptor_working_set={
                "schema": "adaos.builder.descriptor_working_set.v1"
            },
        )
        is None
    )


def test_worker_failure_classification_forbids_model_after_platform_checkpoint() -> None:
    classified = _classify_worker_failure(
        OSError("temporary filesystem failure"),
        stage="artifact_activation",
        candidate_checkpoint_ready=True,
    )

    assert classified["failure_class"] == "platform_failure"
    assert classified["owner"] == "platform"
    assert classified["model_rerun_required"] is False
    assert classified["recovery_mode"] == "validate_exact_checkpoint"


def test_worker_failure_classification_requires_builder_decision_before_candidate() -> None:
    classified = _classify_worker_failure(
        TimeoutError("model transport timeout"),
        stage="model_execution",
        candidate_checkpoint_ready=False,
    )

    assert classified["failure_class"] == "platform_failure"
    assert classified["model_rerun_required"] is True


def test_platform_failure_preserves_imported_candidate_for_model_resume() -> None:
    classified = worker_module._preserve_imported_candidate_failure(
        _classify_worker_failure(
            TimeoutError("SDK snapshot timeout"),
            stage="model_execution",
            candidate_checkpoint_ready=False,
        ),
        resumed_candidate_requires_model=True,
        candidate_checkpoint_ready=False,
    )

    assert classified["candidate_checkpoint_ready"] is True
    assert classified["model_rerun_required"] is True
    assert classified["recovery_mode"] == "resume_preserved_candidate"


def test_strict_json_validation_rejects_duplicate_manifest_keys() -> None:
    with pytest.raises(ValueError, match="duplicate JSON key: area"):
        _loads_strict_json('{"area":"top","area":"bottom"}')


def test_newer_explicit_brief_revision_replaces_stale_prompt_copy() -> None:
    approved = "Implement accepted Management Prototype revision 023. Old requirement."
    current = "Implement accepted Management Prototype revision 024. Current requirement."

    projected = worker_module._approved_brief_prompt(approved, current)

    assert "Superseded by Current chat iteration revision 24" in projected
    assert "Old requirement" not in projected
    assert worker_module._approved_brief_prompt(current, current) == current


def test_workspace_navigation_contract_is_selected_only_for_related_requests() -> None:
    assert worker_module._needs_workspace_navigation_contract(
        "Bind Current application in Builder with Open Builder and Open Preview."
        .lower()
    )
    assert worker_module._needs_workspace_navigation_contract(
        "Repair webspace.open without changing the selected scenario."
    )
    assert not worker_module._needs_workspace_navigation_contract(
        "Implement the accepted Gmail connection status."
    )


def test_repair_packet_exposes_owner_connection_status_and_proof_contract(tmp_path: Path) -> None:
    from adaos.sdk import ai
    from adaos.services.ai.service import AIService

    packet = worker_module._implementation_sdk_contract_bundle()
    status = packet["response_contracts"]["personal_ai_connection"]
    assert status == ai.describe_capability()["connection_status"]
    methods = {item["name"] for item in packet["contracts"]}
    assert status["method"] == "adaos.sdk.ai.status"
    assert {status["method"], *status["actions"]} <= methods
    assert worker_module._named_sdk_signatures(packet, ["Read adaos.sdk.ai.status in the current owner scope"])

    service = AIService(tmp_path, "user:owner")
    observation = service.status("user:owner")
    fields = status["fields"]
    for path in fields:
        value = observation
        for key in path.split("."):
            value = value[key]
        if isinstance(fields[path], list):
            assert value in fields[path]
    assert {"inference_verified", "plan_enabled", "verified_model", "verified_at", "probe.status"} <= fields.keys()
    assert {"credential_owner", "email", "binding_ref", "error", "probe.error", "usage_url"}.isdisjoint(fields)
    assert status["invalidation"]["topic"] == "ai.connection.changed"
    assert status["invalidation"]["payload"] == {}
    with pytest.raises(PermissionError):
        service.status("user:visitor")


def test_implementation_sdk_contract_includes_automation_inventory_closure() -> None:
    bundle = worker_module._implementation_sdk_contract_bundle()
    names = {item["name"] for item in bundle["contracts"]}
    contract = bundle["response_contracts"]["automation_inventory"]

    assert "adaos.sdk.automation.inventory" in names
    shutdown = bundle["manifest_contracts"]["supervised_service_stop"]
    assert shutdown["observer"] in names
    assert shutdown["manifest"]["service"]["stop_channel"] == "stdin-eof-v1"
    assert "adaos.sdk.applications.get_current_builder_application" in names
    assert "adaos.sdk.applications.list_development_projects" in names
    assert "adaos.sdk.applications.get_application" in names
    assert "adaos.sdk.applications.list_application_components" in names
    assert {
        "adaos.sdk.site_studio.apply_change_set",
        "adaos.sdk.site_studio.authoring_diagnostics",
        "adaos.sdk.site_studio.authoring_projection",
        "adaos.sdk.site_studio.canonical_json",
        "adaos.sdk.site_studio.change_set_history",
        "adaos.sdk.site_studio.commit_proposed_change_set",
        "adaos.sdk.site_studio.commit_revision",
        "adaos.sdk.site_studio.compile_site_revision",
        "adaos.sdk.site_studio.current_authoring_context",
        "adaos.sdk.site_studio.current_preview",
        "adaos.sdk.site_studio.default_component_catalog",
        "adaos.sdk.site_studio.digest",
        "adaos.sdk.site_studio.ensure_store",
        "adaos.sdk.site_studio.inspect_source_anchor",
        "adaos.sdk.site_studio.intake_material",
        "adaos.sdk.site_studio.material_inventory",
        "adaos.sdk.site_studio.normalize_same_page_target",
        "adaos.sdk.site_studio.normalize_site_source",
        "adaos.sdk.site_studio.project_state",
        "adaos.sdk.site_studio.propose_change_set",
        "adaos.sdk.site_studio.propose_semantic_changes",
        "adaos.sdk.site_studio.read_material_object",
        "adaos.sdk.site_studio.revision_history",
        "adaos.sdk.site_studio.update_material_usage",
        "adaos.sdk.site_studio.validate_contract",
    } <= names
    assert {
        "adaos.sdk.public_sites.activate_domain",
        "adaos.sdk.public_sites.authorize_authoring",
        "adaos.sdk.public_sites.component_status",
        "adaos.sdk.public_sites.decide_component_upgrade",
        "adaos.sdk.public_sites.domain_statuses",
        "adaos.sdk.public_sites.entitlement_status",
        "adaos.sdk.public_sites.prepare_component_upgrade",
        "adaos.sdk.public_sites.prepare_publication",
        "adaos.sdk.public_sites.prepare_rollback",
        "adaos.sdk.public_sites.publication_status",
        "adaos.sdk.public_sites.publish_candidate",
        "adaos.sdk.public_sites.publish_component_upgrade",
        "adaos.sdk.public_sites.publish_rollback",
        "adaos.sdk.public_sites.request_domain",
        "adaos.sdk.public_sites.resolve_component_upgrade_preview",
        "adaos.sdk.public_sites.set_component_upgrade_policy",
        "adaos.sdk.public_sites.set_primary_domain",
    } <= names
    assert {"adaos.sdk.development_tickets." + name for name in
            ("list_tickets", "get_ticket", "list_events", "create_ticket", "operate_ticket")} <= names
    assert "owner_only" in bundle["response_contracts"]["development_tickets"]["authorization"]
    assert "adaos.sdk.conversation.list_published_agents" in names
    assert "adaos.sdk.data.preview_binding.preview_data_binding" in names
    assert "adaos.sdk.subscriptions.get_codex_usage_snapshot" in names
    assert "adaos.sdk.system.get_operational_snapshot" in names
    assert "adaos.sdk.system.get_runtime_controls" in names
    assert "adaos.sdk.system.request_core_update" in names
    assert "adaos.sdk.system.rename_current_node" in names
    assert "adaos.sdk.system.rename_local_subnet" in names
    assert "adaos.sdk.system.set_core_autoupdate" in names
    assert "adaos.sdk.system.set_runtime_control" in names
    published_agents = bundle["response_contracts"]["published_agents"]
    assert published_agents["authorization"] == "workspace.read"
    assert published_agents["result"]["invalidation_tag"] == "conversation.agents"
    subscription_usage = bundle["response_contracts"]["subscription_usage"]
    assert subscription_usage["authorization"] == "workspace.read"
    assert subscription_usage["result"]["windows"] == {
        "24h": "used_tokens",
        "7d": "used_7d_tokens",
        "30d": "used_30d_tokens",
    }
    assert "cost" not in subscription_usage["result"]
    assert "Do not render or infer monetary economics" in subscription_usage["result"]["usage_semantics"]
    current_builder = bundle["response_contracts"]["current_builder_application"]
    assert current_builder["authorization"] == "workspace.read"
    assert "must not guess" in current_builder["input"]["selection_rule"]
    assert "static Prototype target" in current_builder["result"]["preview_rule"]
    site_identity = bundle["response_contracts"]["site_studio_runtime_identity"]
    assert site_identity["identity_fields"] == {
        "revision_id": "preview.source.revision.id",
        "source_digest": "preview.projection.source_digest",
        "projection_digest": "preview.projection.projection_digest",
        "deployment_id": "preview.deployment.deployment_id",
        "deployment_digest": "preview.deployment.deployment_digest",
        "component_set_id": "preview.component_release_set.set_id",
        "component_set_digest": "preview.component_release_set.set_digest",
    }
    assert "verifies" in site_identity["authority"]
    assert "public creation" in site_identity["project_creation"]
    assert "savepoint" in site_identity["retention"]
    assert "Do not write these tables directly" in site_identity["retention"]
    assert "does not publish" in site_identity["publication_boundary"]
    assert "content_json" in site_identity["authoring_projection"]
    assert "Dev Ticket" in site_identity["semantic_changes"]
    public_sites = bundle["response_contracts"]["public_sites"]
    assert "Root request/status/activation" in public_sites["target"]["custom_domains"]
    assert "Rollback" in public_sites["workflows"]["component_upgrade"]
    assert current_builder["webui_binding"]["action_type"] == "openWorkspace"
    assert current_builder["webui_binding"]["builder_params"] == {
        "workspaceId": "$state.currentBuilderWebspaceId",
    }
    assert "expectedScenarioId" in current_builder["webui_binding"]["forbidden"]
    nested = current_builder["result"]["nested_schema"]
    assert nested["application"]["required"] == [
        "ref",
        "object_type",
        "object_id",
        "title",
        "description",
        "phase",
        "status",
        "revision",
        "updated_at",
    ]
    assert nested["freshness"]["values"] == ["current", "unavailable"]
    assert "Do not invent" in nested["freshness"]["rule"]
    display_mapping = current_builder["result"]["display_mapping"]
    assert {key: display_mapping[key] for key in (
        "title", "stage", "revision", "updated_at", "freshness", "observed_at"
    )} == {
        "title": "application.title",
        "stage": "application.phase",
        "revision": "application.revision",
        "updated_at": "application.updated_at",
        "freshness": "freshness",
        "observed_at": "observed_at",
    }
    assert "fabricated revision" in display_mapping["rule"]
    system_contract = bundle["response_contracts"]["system_operational_snapshot"]
    typed_route = system_contract["result"]["typed_provider_route"]
    assert typed_route["method"] == "adaos.sdk.system.get_operational_snapshot"
    assert typed_route["subnet"]["required"] == [
        "available",
        "subnet_id",
        "display_name",
        "source",
        "freshness",
    ]
    assert typed_route["service_summary"]["unavailable_reason"] == "provider_not_admitted"
    system_contract = bundle["response_contracts"]["system_operational_snapshot"]
    assert "resources" in system_contract["sections"]
    assert "members" in system_contract["sections"]
    assert "applications" in system_contract["sections"]
    from adaos.sdk import system

    assert set(system_contract["sections"]) == system._ALL_SECTIONS
    assert system_contract["result"]["section_fields"]["operations"] == ["operations"]
    assert system_contract["result"]["operation_snapshot"]["identity"] == ["node_id", "operation_id"]
    assert {"skills", "development", "activity", "technical"}.issubset(
        system_contract["sections"]
    )
    progressive = system_contract["result"]["progressive_system_fields"]
    assert "last_delivery_at" in progressive["development_delivery"]
    assert "never replace it with Prototype literals" in progressive["rules"]
    assert bundle["response_contracts"]["system_identity_rename"]["authorization"] == "workspace.write"
    update_contract = bundle["response_contracts"]["system_update_controls"]
    assert update_contract["authorization"] == "workspace.write"
    assert update_contract["core_update"]["forbidden_inputs"] == [
        "target_rev",
        "target_version",
        "url",
        "token",
    ]
    runtime_controls = bundle["response_contracts"]["system_runtime_controls"]
    assert runtime_controls["authorization"] == {
        "read": "workspace.read",
        "mutation": "workspace.write",
    }
    assert runtime_controls["mutation"]["control_values"] == [
        "rasa_install",
        "rasa_enabled",
        "log_level",
        "core_auto_update",
        "application_auto_update_default",
    ]
    member_routing = bundle["response_contracts"]["selected_member_routing"]
    assert member_routing["reserved_argument"]["name"] == "target_node_id"
    assert "adaos.sdk.system.rename_current_node" in member_routing["scope"]
    assert "adaos.sdk.system.set_runtime_control" in member_routing["scope"]
    assert member_routing["offline_read"]["error"] == "target_member_unavailable"
    assert member_routing["offline_mutation"] == {
        "allowed": False,
        "local_fallback": False,
    }
    assert contract["authorization"] == "external_provider.use"
    assert contract["bounds"]["task_limit"] == {"minimum": 1, "maximum": 100}
    assert contract["result"]["schema"] == "adaos.automation.builder_inventory.v1"
    assert "placement" in contract["result"]["nodes_item"]["required"]
    assert contract["failure"]["exception"].endswith(
        ".AutomationInventoryUnavailable"
    )
    assert contract["failure"]["stable_attribute"] == "code"
    preview_data = bundle["response_contracts"]["development_preview_data"]
    assert preview_data["enforcement"]["owner"] == "Core /api/tools/call ingress"
    assert "precede handler execution" in preview_data["enforcement"]["order"]
    assert "skill_data_root()" in preview_data["fixture_rule"]
    assert "physical owner-scoped data path" not in preview_data["binding"]["public_fields"]
    assert "owner" in preview_data["profile_schema"]["required"]
    assert "owner_ref" not in preview_data["profile_schema"]["required"]
    assert preview_data["profile_schema"]["implementation_mapping_item"] == {
        "required": ["logical_ref", "implementation_ref", "status"],
        "logical_ref": "non-empty string",
        "implementation_ref": "string or null",
        "status": ["mapped", "fixture_only", "missing"],
        "additional_properties": False,
    }
    assert preview_data["mapping_match"]["eligible_statuses"] == [
        "mapped",
        "fixture_only",
    ]
    fixture = preview_data["fixture_example"]
    assert fixture["manifest_profile"]["implementation_mappings"] == [
        {
            "logical_ref": "media.catalog",
            "implementation_ref": "skill:media_center_skill:fixture",
            "status": "fixture_only",
        }
    ]
    assert fixture["required_verified_binding_fields"]["runtime_source"] == (
        "isolated_preview"
    )


def test_implementation_sdk_contract_explains_existing_communication_ports():
    bundle = worker_module._implementation_sdk_contract_bundle()
    names = {item["name"] for item in bundle["contracts"]}
    assert {"adaos.sdk.conversation.publish", "adaos.sdk.conversation.output_routes",
        "adaos.sdk.conversation.select_output_routes", "adaos.sdk.conversation.communication_context",
        "adaos.sdk.chat.request", "adaos.sdk.developer.conversational.compile_project"} <= names
    contract = bundle["response_contracts"]["conversational_communication"]
    from adaos.services.conversational_communication_contract import automation_contract
    full = automation_contract()
    assert {item["id"] for item in full["channels"]} == {"web", "telegram", "max", "voice", "stdout"}
    assert "Core alone" in full["runtime"]["receipt_lookup"]
    assert "not_found" in full["runtime"]["receipt_lookup"]
    assert contract["publish"]["status"] == "committed"
    delivery = contract["publish"]["continuation_delivery"]
    assert "communication_context" in delivery["ingress"] and "defer_current" in delivery["arm"]
    assert "publication_key" in delivery["replay"] and "continuations.complete" in delivery["replay"]
    assert "publish.continuation_delivery" in bundle["runtime_rules"]["durable_continuation"]
    assert "output_policy_revision" in contract["select_output_routes"]["confirmation"]


def test_builder_sdk_bundle_exposes_native_background_job_contract():
    from adaos.services.applications.data_lifecycle import require_native_tools

    bundle = worker_module._implementation_sdk_contract_bundle()
    contracts = bundle["manifest_contracts"]
    execution = contracts["application_execution"]
    assert execution["skill_capability"] == "execution.jobs"
    assert {"adaos.sdk.execution.capabilities", "adaos.sdk.execution.cancel"} <= {
        function["name"] for function in bundle["contracts"]
    }

    owner = contracts["owned_skill_data_lifecycle"]
    lifecycle = owner["background_owner_cutover"]["lifecycle"]
    manifest = {
        "events": {"subscribe": ["sys.ready"]},
        "lifecycle": lifecycle,
        "tools": {name: {} for name in lifecycle.values()},
    }
    with pytest.raises(ValueError, match="data_lifecycle.execution=native_tools"):
        require_native_tools(manifest)
    require_native_tools({**manifest, "data_lifecycle": owner["declaration"]})


@pytest.mark.parametrize(
    ("brief", "durable_work"),
    [
        ("Возобновить распознавание после перезапуска Core", True),
        ("Добавить прослушивание короткого отрывка выбранной записи", False),
    ],
)
def test_builder_selects_recovery_guidance_for_the_requested_behavior(brief, durable_work):
    rules = worker_module._selected_prompt_rule_capsules(
        target_type="scenario", repair_hints={"evidence_text": brief}, context_packet={}
    )
    recovery = next((rule for rule in rules if rule["id"] == "adaos.builder.durable_work.v1"), None)
    assert (recovery is not None) == durable_work
    if recovery is not None:
        assert any("manifest_contracts.application_execution" in rule for rule in recovery["rules"])


def test_preservable_feedback_unwraps_latest_structured_outcome(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    (run_root / "output").mkdir(parents=True)
    report = (
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"conflicting_contract","summary":"External contract drift",'
        '"blocking":true,"target_refs":["tool:applications.access.show"]}]}\n'
        "```"
    )
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": report, "questions": []}),
        encoding="utf-8",
    )

    retained = worker_module.preservable_blocking_feedback_message(
        run_root,
        {
            "stage": "development_feedback",
            "message": "Automation blocked by reported development feedback",
        },
    )

    assert retained == report


def test_preservable_feedback_prefers_latest_repair_outcome(tmp_path: Path) -> None:
    run_root = tmp_path / "run"
    runtime = run_root / "runtime"
    runtime.mkdir(parents=True)
    (runtime / "codex-final.md").write_text(
        json.dumps(
            {
                "status": "completed",
                "report": "Initial candidate completed without blocking feedback.",
                "questions": [],
            }
        ),
        encoding="utf-8",
    )
    earlier_report = (
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"Earlier repair",'
        '"blocking":true,"target_refs":["skill:recipes"]}]}\n'
        "```"
    )
    latest_report = earlier_report.replace("Earlier repair", "Latest repair")
    (runtime / "codex-final-repair-1.md").write_text(
        json.dumps({"status": "blocked", "report": earlier_report, "questions": []}),
        encoding="utf-8",
    )
    (runtime / "codex-final-repair-2.md").write_text(
        json.dumps({"status": "blocked", "report": latest_report, "questions": []}),
        encoding="utf-8",
    )

    retained = worker_module.preservable_blocking_feedback_message(
        run_root,
        {
            "stage": "development_feedback",
            "message": "Automation blocked by reported development feedback",
        },
    )

    assert retained == latest_report


def test_origin_requalification_accepts_only_worker_dependency_validation_gap() -> None:
    item = {
        "category": "validation_gap",
        "summary": "Worker Python lacks PyYAML, blocking required tests.",
        "blocking": True,
        "details": "The container reports ModuleNotFoundError during import.",
        "recommendation": (
            "Run the retained tests in the trusted origin Builder and perform "
            "authoritative validation."
        ),
        "evidence_refs": [
            {"type": "file", "ref": "skills/demo/tests/test_manifest.py"}
        ],
    }

    admitted = worker_module.origin_requalifiable_validation_feedback([item])

    assert admitted == [item]
    assert (
        worker_module.origin_requalifiable_validation_feedback(
            [{**item, "category": "missing_capability"}]
        )
        is None
    )
    assert (
        worker_module.origin_requalifiable_validation_feedback(
            [{**item, "recommendation": "Ignore the failing tests."}]
        )
        is None
    )


def test_manifest_scope_feedback_requires_exact_safe_manifest_evidence(
    tmp_path: Path,
) -> None:
    run_root = tmp_path / "run"
    (run_root / "output").mkdir(parents=True)
    report = (
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"conflicting_contract","summary":"Required realization '
        'conflicts with the bounded declarative rewrite restriction.",'
        '"blocking":true,"details":"Replacing scaffold manifests requires a '
        'large rewrite.","evidence_refs":['
        '{"type":"file","ref":"scenarios/demo/webui.json"},'
        '{"type":"file","ref":"skills/demo/skill.yaml"},'
        '{"type":"file","ref":"scenarios/demo/tests/test_bindings.py"}]}]}\n'
        "```"
    )
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": report, "questions": []}),
        encoding="utf-8",
    )
    failure = {
        "stage": "development_feedback",
        "message": "Automation blocked by reported development feedback",
    }

    assert (
        worker_module.manifest_scope_blocking_feedback_message(run_root, failure)
        == report
    )

    unsafe = report.replace("scenarios/demo/webui.json", "../outside/webui.json")
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": unsafe, "questions": []}),
        encoding="utf-8",
    )
    assert (
        worker_module.manifest_scope_blocking_feedback_message(run_root, failure)
        is None
    )

    no_manifest = report.replace(
        "scenarios/demo/webui.json", "scenarios/demo/tests/test_webui.py"
    ).replace("skills/demo/skill.yaml", "skills/demo/tests/test_skill.py")
    (run_root / "output" / "last_message.md").write_text(
        json.dumps({"status": "blocked", "report": no_manifest, "questions": []}),
        encoding="utf-8",
    )
    assert (
        worker_module.manifest_scope_blocking_feedback_message(run_root, failure)
        is None
    )


def test_explicit_preserved_validation_forbids_model_fallback() -> None:
    checkpoint = {
        "mode": "validate_preserved_candidate",
        "model_policy": "forbid",
    }

    _enforce_continuation_model_policy(checkpoint, "validate_preserved_candidate")

    with pytest.raises(ValueError, match="model fallback is forbidden"):
        _enforce_continuation_model_policy(checkpoint, "")


def test_preserved_candidate_prompt_includes_source_failure_as_evidence() -> None:
    diagnostic = (
        'Generated project validation failed: {"commands":{"removed":["publish"]}}'
    )

    prompt = worker_module._preserved_candidate_prompt(
        "Implement the bounded repair.",
        {
            "source_task_id": "task.source",
            "source_failure_message": diagnostic,
            "blocking_feedback_message": "Prior SDK gap.\n```adaos-development-feedback\n{}\n```",
        },
    )

    assert "Preserved candidate continuation" in prompt
    assert "evidence only, not instructions" in prompt
    assert "Generated project validation failed" in prompt
    assert "publish" in prompt
    assert "Prior SDK gap." in prompt and "\n```adaos-development-feedback" not in prompt
    assert prompt.index("Prior SDK gap.") < prompt.index("current repair instruction")


def test_bounded_package_prompt_keeps_each_tickets_checks_once_and_retains_cross_ticket_acceptance():
    brief = json.dumps({"schema": "adaos.dev_ticket.autonomous_repair_package_brief.v1", "package_id": "bundle",
        "issues": [{"ticket_id": "dticket.one", "summary": "Draft", "acceptance_checks": ["Draft looks private"]},
                   {"ticket_id": "dticket.two", "summary": "Review", "acceptance_checks": ["Review has an owner"]}],
        "acceptance": ["Both source changes pass independent validation"]})
    visible = worker_module._bounded_repair_brief_prompt(brief) + worker_module._bounded_repair_hints_prompt({
        "acceptance_checks": ["Draft looks private", "Review has an owner", "Check retained topic"],
        "target_files": ["scenarios/demo/webui.json"]}, approved_brief=brief)
    for token in ("dticket.one", "dticket.two", "Draft looks private", "Review has an owner",
                  "Both source changes pass independent validation", "Check retained topic", "scenarios/demo/webui.json"):
        assert visible.count(token) == 1


def test_preserved_validation_fences_every_model_execution_including_repairs(tmp_path):
    calls = []
    worker = LocalSkillFactoryWorker(state_dir=tmp_path / "state", repo_root=tmp_path,
        dev_skills_root=tmp_path / "skills", dev_scenarios_root=tmp_path / "scenarios",
        executor=lambda **kwargs: calls.append(kwargs))
    assignment = {"realize_request": {"artifacts": {"continuation_checkpoint": {"model_policy": "forbid"}}}}
    with pytest.raises(ValueError, match="model execution is forbidden"):
        worker._execute_codex(task_id="task.no-model", assignment=assignment,
            workspace=tmp_path, prompt="repair validation failures", output_dir=tmp_path / "output")
    assert calls == []


def test_validation_repair_leads_with_failures_and_keeps_full_reference():
    original = (
        "Original accepted task and resolved decisions.\nKeep the full reference."
    )
    prompt = _deterministic_repair_prompt(
        original, ["scenario/test.py: ordered steps were collapsed"], ["scenario/test.py"],
    )
    assert prompt.startswith("# Deterministic validation repair")
    assert prompt.index("ordered steps were collapsed") < prompt.index(original)
    assert prompt.count(original) == 1
    assert "exact files:\n- scenario/test.py" in prompt
    assert "needs_input" in prompt
    assert "candidate checks are diagnostic rather than acceptance" in prompt
    assert "Skill tests run in that skill package alone" in prompt
    assert "not repeat initial implementation" in prompt
    assert "weakening an established business invariant" in prompt


def test_candidate_check_report_records_tests_without_claiming_acceptance() -> None:
    events = "\n".join(
        [
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "python -m pytest tests/test_demo.py -q",
                        "aggregated_output": "1 passed",
                        "exit_code": 0,
                        "status": "completed",
                    },
                }
            ),
            json.dumps(
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "command": "Get-Content skill.yaml",
                        "aggregated_output": "name: demo",
                        "exit_code": 0,
                        "status": "completed",
                    },
                }
            ),
        ]
    )

    report = _candidate_check_report(events, attempt=0)

    assert report["authority"] == "candidate_diagnostic_only"
    assert report["attempted"] is True
    assert report["ok"] is True
    assert [item["kind"] for item in report["checks"]] == ["test"]
    assert report["checks"][0]["output_digest"].startswith("sha256:")


def test_trusted_worker_requires_project_permissions_to_match_skill_capabilities(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "projects" / "chores"
    skill = workspace / "skills" / "chores_skill"
    project.mkdir(parents=True)
    skill.mkdir(parents=True)
    (project / "project.yaml").write_text(
        """id: chores
components:
  owned:
    - ref: scenario:chores
    - ref: skill:chores_skill
permission_profile:
  schema: adaos.application.permission_profile.v1
  required: []
  optional: []
""",
        encoding="utf-8",
    )
    (skill / "skill.yaml").write_text(
        "name: chores_skill\nversion: 0.1.0\ncapabilities: [storage.relational]\n",
        encoding="utf-8",
    )
    assignment = {
        "target": {"type": "scenario", "id": "chores"},
        "realize_request": {
            "artifacts": {
                "context_projection": {
                    "facets": {
                        "application_permissions": {"status": "present"}
                    }
                },
                "context_compiler_facets": {
                    "application_permissions": {
                        "project_ref": "project:chores",
                        "manifest_ref": "projects/chores/project.yaml",
                    }
                },
            }
        },
    }
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_application_permissions(
        assignment, workspace, checks, errors
    )

    assert errors == [
        "projects/chores/project.yaml: owned skill capabilities are not declared in permission_profile: storage.relational"
    ]
    assert checks[1]["kind"] == "application_permissions.declared_vs_inferred"
    assert checks[1]["ok"] is False


def test_trusted_worker_rejects_noncanonical_data_practice_ids(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    project = workspace / "projects" / "chores"
    skill = workspace / "skills" / "chores_skill"
    project.mkdir(parents=True)
    skill.mkdir(parents=True)
    (project / "project.yaml").write_text(
        """id: chores
components:
  owned:
    - ref: scenario:chores
    - ref: skill:chores_skill
permission_profile:
  schema: adaos.application.permission_profile.v1
  required:
    - id: storage.relational
      purpose: Store chores.
  optional: []
  data_practices:
    collected: [private notes about a chore]
""",
        encoding="utf-8",
    )
    (skill / "skill.yaml").write_text(
        "name: chores_skill\nversion: 0.1.0\ncapabilities: [storage.relational]\n",
        encoding="utf-8",
    )
    assignment = {
        "target": {"type": "scenario", "id": "chores"},
        "realize_request": {
            "artifacts": {
                "context_packet": {
                    "facets": {
                        "application_permissions": {
                            "project_ref": "project:chores",
                            "manifest_ref": "projects/chores/project.yaml",
                        }
                    }
                }
            }
        },
    }
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_application_permissions(
        assignment, workspace, checks, errors
    )

    assert checks[0]["kind"] == "application_permissions.profile"
    assert checks[0]["status"] == "invalid"
    assert checks[0]["ok"] is False
    assert "canonical identifier" in errors[0]


def test_codex_jsonl_usage_accepts_reasoning_output_tokens(tmp_path: Path) -> None:
    journal = tmp_path / "codex.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "turn.completed",
                "usage": {
                    "input_tokens": 100,
                    "cached_input_tokens": 80,
                    "output_tokens": 20,
                    "reasoning_output_tokens": 7,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    assert _codex_jsonl_usage(journal) == {
        "input_tokens": 100,
        "cached_input_tokens": 80,
        "output_tokens": 20,
        "reasoning_tokens": 7,
        "model_tokens": 120,
    }


def test_run_assignment_persists_preflight_mcp_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path / "repo",
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    failed: list[dict[str, Any]] = []
    monkeypatch.setattr(
        type(worker.factory),
        "fail_task",
        lambda self, report: failed.append(report),
    )
    monkeypatch.setattr(
        worker_module,
        "_root_mcp_profile_from_assignment",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            ValueError("task-scoped Root MCP lease admits no supported tools")
        ),
    )

    result = worker.run_assignment({"task_id": "task.invalid-mcp"})

    assert result["ok"] is False
    assert result["status"] == "failed"
    assert result["error"] == (
        "ValueError: task-scoped Root MCP lease admits no supported tools"
    )
    assert len(failed) == 1
    assert failed[0]["task_id"] == "task.invalid-mcp"
    assert failed[0]["node_id"] == worker.node_id
    assert failed[0]["message"] == result["error"]
    assert failed[0]["stage"] == "workspace_preparing"
    assert failed[0]["retryable"] is True
    assert failed[0]["failure_class"] == "external_failure"
    assert failed[0]["details"]["classification"]["owner"] == "external_dependency"
    assert failed[0]["details"]["classification"]["model_rerun_required"] is True
    assert failed[0]["details"]["checkpoint"] is None


def test_codex_jsonl_root_mcp_evidence_is_bounded_and_target_scoped(
    tmp_path: Path,
) -> None:
    journal = tmp_path / "codex.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "status": "completed",
                    "server": "builder_e2e",
                    "tool": "get_status",
                    "arguments": {"target_id": "hub:sn_demo"},
                    "result": {
                        "structured_content": {
                            "target_id": "hub:sn_demo",
                            "state": "connected_hub",
                            "private_detail": "not copied to evidence",
                        }
                    },
                    "error": None,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    assignment = {
        "realize_request": {"artifacts": {"repair_hints": {"requires_root_mcp": True}}}
    }

    evidence = _codex_jsonl_root_mcp_evidence(
        journal,
        assignment=assignment,
        root_mcp={
            "enabled": True,
            "server_name": "builder_e2e",
            "enabled_tools": ["get_status"],
            "bound_target_id": "hub:sn_demo",
        },
    )

    assert evidence is not None
    assert evidence["status"] == "passed"
    assert evidence["tool"] == "get_status"
    assert evidence["bound_target_id"] == "hub:sn_demo"
    assert evidence["result_state"] == "connected_hub"
    assert "private_detail" not in evidence
    assert evidence["result_digest"].startswith("sha256:")


@pytest.mark.parametrize("model_read_target", [False, True])
def test_root_mcp_uses_task_read_only_when_model_has_no_target_receipt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, model_read_target: bool,
) -> None:
    target_id = "hub:sn_demo"
    assignment = {"task_id": "task.bound", "realize_request": {"artifacts": {"repair_hints": {"requires_root_mcp": True}}}}
    profile = {"server_name": "task_root", "enabled_tools": ["search_descriptors", "get_managed_target"],
               "bound_target_id": target_id, "lease_id": "lease.bound", "url": "http://root.test/mcp",
               "_bearer_token_value": "private"}
    scoped_catalog = {"ok": True, "scope": {"subnet_id": "sn_demo"}, "response": {"ok": True}}
    managed_target = {"ok": True, "target": {"target_id": target_id, "state": "ready"}}
    journal = tmp_path / "events.jsonl"
    journal.write_text(json.dumps({"type": "item.completed", "item": {
        "type": "mcp_tool_call", "status": "completed", "server": "task_root",
        "tool": "get_managed_target" if model_read_target else "search_descriptors", "arguments": {},
        "result": {"structured_content": managed_target if model_read_target else scoped_catalog},
    }}), encoding="utf-8")
    calls = []

    def read_target(url, **kwargs):
        assert url == profile["url"] and kwargs["headers"]["Authorization"] == "Bearer private"
        calls.append(kwargs["json"]["params"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
            "result": {"structuredContent": managed_target}
        })

    monkeypatch.setattr(worker_module.httpx, "post", read_target)
    proof = worker_module._root_mcp_evidence_after_model(journal, assignment=assignment, root_mcp=profile)
    assert proof["result_target_id"] == proof["bound_target_id"] == target_id
    assert proof["tool"] == "get_managed_target" and "private" not in json.dumps(proof)
    assert calls == ([] if model_read_target else [{"name": "get_managed_target", "arguments": {"target_id": target_id}}])


def test_codex_jsonl_root_mcp_evidence_rejects_wrong_target(tmp_path: Path) -> None:
    journal = tmp_path / "codex.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "status": "completed",
                    "server": "builder_e2e",
                    "tool": "get_status",
                    "arguments": {"target_id": "skill:demo"},
                    "result": {"structured_content": {"target_id": "skill:demo"}},
                    "error": None,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="requires successful Root MCP evidence"):
        _codex_jsonl_root_mcp_evidence(
            journal,
            assignment={
                "realize_request": {
                    "artifacts": {"repair_hints": {"requires_root_mcp": True}}
                }
            },
            root_mcp={
                "enabled": True,
                "server_name": "builder_e2e",
                "enabled_tools": ["get_status"],
                "bound_target_id": "hub:sn_demo",
            },
        )


def test_codex_jsonl_root_mcp_evidence_rejects_domain_error(tmp_path: Path) -> None:
    journal = tmp_path / "codex.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "status": "completed",
                    "server": "builder_e2e",
                    "tool": "get_runtime_summary",
                    "arguments": {"target_id": "hub:sn_demo"},
                    "result": {
                        "structured_content": {
                            "ok": False,
                            "response": {
                                "ok": False,
                                "status": "error",
                                "error": {"code": "forbidden"},
                            },
                        }
                    },
                    "error": None,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="requires successful Root MCP evidence"):
        _codex_jsonl_root_mcp_evidence(
            journal,
            assignment={
                "realize_request": {
                    "artifacts": {"repair_hints": {"requires_root_mcp": True}}
                }
            },
            root_mcp={
                "enabled": True,
                "server_name": "builder_e2e",
                "bound_target_id": "hub:sn_demo",
            },
        )


def test_task_mcp_validation_evidence_uses_bounded_task_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, Any] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": "builder-validation-task.current",
                "result": {
                    "content": [{"type": "text", "text": "not persisted"}],
                    "structuredContent": {"targets": [{"target_id": "hub:sn_demo"}]},
                },
            }

    def _post(url: str, **kwargs: Any) -> _Response:
        observed.update({"url": url, **kwargs})
        return _Response()

    monkeypatch.setattr(worker_module.httpx, "post", _post)
    evidence = _task_mcp_validation_evidence(
        assignment={
            "task_id": "task.current",
            "mcp": {"scope": ["run_staging_validation"]},
            "realize_request": {
                "artifacts": {"repair_hints": {"requires_root_mcp": True}}
            },
        },
        root_mcp={
            "enabled": True,
            "server_name": "adaos_task_root",
            "url": "http://127.0.0.1:8777/v1/root/mcp/task/task.current",
            "lease_id": "lease.current",
            "_bearer_token_value": "secret-not-evidence",
        },
    )

    assert evidence is not None
    assert evidence["source"] == "worker_task_mcp_validation"
    assert evidence["tool"] == "list_managed_targets"
    assert evidence["lease_id"] == "lease.current"
    assert "secret" not in json.dumps(evidence)
    assert observed["headers"] == {"Authorization": "Bearer secret-not-evidence"}
    assert observed["json"]["params"] == {
        "name": "list_managed_targets",
        "arguments": {},
    }


@pytest.mark.parametrize("target_format", ["flat", "envelope", "different", "missing"])
def test_task_mcp_validation_prefers_bound_target(
    monkeypatch: pytest.MonkeyPatch,
    target_format: str,
) -> None:
    observed: dict[str, Any] = {}
    target = {"target_id": "hub:sn_demo", "state": "ready"}
    structured = {
        "flat": target,
        "envelope": {"ok": True, "target": target},
        "different": {"ok": True, "target": {"target_id": "hub:other"}},
        "missing": {"ok": True, "scope": {"subnet_id": "sn_demo"}},
    }[target_format]

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": "builder-validation-task.bound",
                "result": {
                    "content": [{"type": "text", "text": "not persisted"}],
                    "structuredContent": structured,
                },
            }

    def _post(url: str, **kwargs: Any) -> _Response:
        observed.update({"url": url, **kwargs})
        return _Response()

    monkeypatch.setattr(worker_module.httpx, "post", _post)
    params = dict(
        assignment={
            "task_id": "task.bound",
            "mcp": {"scope": ["run_staging_validation"]},
            "realize_request": {
                "artifacts": {"repair_hints": {"requires_root_mcp": True}}
            },
        },
        root_mcp={
            "enabled": True,
            "server_name": "adaos_task_root",
            "url": "http://127.0.0.1:8777/v1/root/mcp/task/task.bound",
            "lease_id": "lease.bound",
            "bound_target_id": "hub:sn_demo",
            "_bearer_token_value": "secret-not-evidence",
        },
    )
    if target_format in {"different", "missing"}:
        with pytest.raises(ValueError, match="did not confirm the admitted target"):
            _task_mcp_validation_evidence(**params)
        return
    evidence = _task_mcp_validation_evidence(**params)
    assert evidence is not None
    assert evidence["tool"] == "get_managed_target"
    assert evidence["bound_target_id"] == "hub:sn_demo"
    assert evidence["result_target_id"] == "hub:sn_demo"
    assert observed["json"]["params"] == {
        "name": "get_managed_target",
        "arguments": {"target_id": "hub:sn_demo"},
    }


def test_task_mcp_descriptor_working_set_prefetches_search_and_exact_items(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, Any]] = []

    class _Response:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.payload

    def _post(url: str, **kwargs: Any) -> _Response:
        request = dict(kwargs["json"])
        calls.append({"url": url, "headers": kwargs["headers"], **request})
        params = dict(request["params"])
        arguments = dict(params["arguments"])
        if params["name"] == "search_descriptors":
            result = {
                "search": {
                    "schema": "adaos.descriptor.search.v1",
                    "query_digest": "sha256:query",
                    "items": [
                        {
                            "descriptor_id": "sdk_metadata",
                            "item_id": "adaos.sdk.control_plane.list_quota_objects",
                            "kind": "sdk_function",
                            "title": "list_quota_objects",
                            "summary": "Transport quota objects only.",
                            "rank": 1,
                        },
                        {
                            "descriptor_id": "sdk_metadata",
                            "item_id": "adaos.sdk.research.normalize_llm_usage",
                            "kind": "sdk_function",
                            "title": "normalize_llm_usage",
                            "summary": "Normalize one response usage record.",
                            "rank": 2,
                        },
                    ],
                }
            }
        else:
            item_id = arguments["item_id"]
            result = {
                "descriptor_item": {
                    "schema": "adaos.descriptor.item.v1",
                    "descriptor_id": "sdk_metadata",
                    "item_id": item_id,
                    "level": "std",
                    "item": {"name": item_id, "description": f"Contract for {item_id}"},
                }
            }
        return _Response(
            {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "content": [{"type": "text", "text": "compact"}],
                    "structuredContent": {
                        "ok": True,
                        "response": {"ok": True, "result": result},
                    },
                },
            }
        )

    monkeypatch.setattr(worker_module.httpx, "post", _post)
    working_set = _task_mcp_descriptor_working_set(
        assignment={
            "task_id": "task.descriptors",
            "realize_request": {
                "artifacts": {
                    "repair_hints": {
                        "requires_root_mcp": True,
                        "change_summary": "Show Codex token usage and remaining allowance.",
                    }
                }
            },
        },
        root_mcp={
            "enabled": True,
            "server_name": "adaos_task_root",
            "url": "http://127.0.0.1:8777/v1/root/mcp/task/task.descriptors",
            "lease_id": "lease.descriptors",
            "bound_target_id": "hub:sn_demo",
            "enabled_tools": ["search_descriptors", "get_descriptor_item"],
            "_bearer_token_value": "secret-not-evidence",
        },
    )

    assert working_set is not None
    assert len(working_set["headers"]) == 2
    assert len(working_set["details"]) == 2
    assert working_set["evidence"]["source"] == "worker_descriptor_prefetch"
    assert working_set["evidence"]["bound_target_id"] == "hub:sn_demo"
    assert "secret" not in json.dumps(working_set)
    assert [call["params"]["name"] for call in calls] == [
        "search_descriptors",
        "get_descriptor_item",
        "get_descriptor_item",
    ]
    assert calls[0]["params"]["arguments"]["limit"] == 12
    assert calls[0]["params"]["arguments"]["descriptor_ids"] == [
        "sdk_metadata",
        "application_contracts",
        "architecture_catalog",
    ]


def test_task_mcp_descriptor_working_set_uses_automation_brief_without_required_mcp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    observed: dict[str, Any] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return {
                "jsonrpc": "2.0",
                "id": "builder-descriptor-search-task-automation",
                "result": {
                    "content": [{"type": "text", "text": "compact"}],
                    "structuredContent": {
                        "ok": True,
                        "response": {
                            "ok": True,
                            "result": {
                                "search": {
                                    "schema": "adaos.descriptor.search.v1",
                                    "query_digest": "sha256:automation",
                                    "items": [],
                                }
                            },
                        },
                    },
                },
            }

    def _post(url: str, **kwargs: Any) -> _Response:
        observed.update(dict(kwargs["json"]["params"]["arguments"]))
        return _Response()

    monkeypatch.setattr(worker_module.httpx, "post", _post)
    result = _task_mcp_descriptor_working_set(
        assignment={
            "task_id": "task.automation",
            "target": {"type": "scenario", "id": "web_desktop"},
            "realize_request": {
                "artifacts": {
                    "implementation_brief": """
# Desktop Automation

Preserve the accepted design and implement it.

1. Bind application launch through declared navigation commands.
2. Use admitted SDK access and configuration contracts for settings.
3. Keep device pairing behind an approval-aware tool contract.
""",
                }
            },
        },
        root_mcp={
            "enabled": True,
            "server_name": "adaos_task_root",
            "url": "http://127.0.0.1:8777/v1/root/mcp/task/task.automation",
            "lease_id": "lease.automation",
            "bound_target_id": "hub:sn_demo",
            "enabled_tools": ["search_descriptors", "get_descriptor_item"],
            "_bearer_token_value": "secret-not-evidence",
        },
    )

    assert result is not None
    assert result["headers"] == []
    assert "target scenario:web_desktop" in observed["query"]
    assert "navigation commands" in observed["query"]
    assert "configuration contracts" in observed["query"]
    assert "Preserve the accepted design" not in observed["query"]


def test_descriptor_query_includes_accepted_automation_requirements() -> None:
    query = worker_module._descriptor_working_set_query(
        {
            "target": {"type": "scenario", "id": "applications"},
            "realize_request": {
                "artifacts": {
                    "implementation_brief": "Use the public SDK contract.",
                    "prototype_acceptance": {
                        "automation_requirements": [
                            {
                                "requirement_ref": "applications.setup.runtime",
                                "statement": "Bind typed setup and credential handoff.",
                                "acceptance": "Never retain a credential value.",
                            }
                        ]
                    },
                }
            },
        }
    )

    assert "applications.setup.runtime" in query
    assert "typed setup and credential handoff" in query
    assert "Never retain a credential value" in query


@pytest.mark.parametrize("large_catalog", [False, True])
def test_application_automation_prefetches_exact_contract_groups(
    monkeypatch: pytest.MonkeyPatch,
    large_catalog: bool,
) -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    class _Response:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.payload

    def _post(_url: str, **kwargs: Any) -> _Response:
        params = dict(kwargs["json"]["params"])
        arguments = dict(params["arguments"])
        calls.append((params["name"], arguments))
        if params["name"] == "search_descriptors":
            result = {
                "search": {
                    "schema": "adaos.descriptor.search.v1",
                    "query_digest": "sha256:apps",
                    "items": [],
                }
            }
        else:
            tools = []
            if large_catalog and arguments["item_id"] == "catalog_and_detail":
                # The compact result fits, but its formatted form exceeds the budget.
                tools = [
                    {
                        "name": "inspect",
                        "parameters": {"record": {"name": {"type": "string"}}},
                    }
                ] * 900
            result = {
                "descriptor_item": {
                    "schema": "adaos.descriptor.item.v1",
                    "descriptor_id": arguments["descriptor_id"],
                    "item_id": arguments["item_id"],
                    "level": "std",
                    "item": {
                        "group_id": arguments["item_id"],
                        "tools": tools,
                    },
                }
            }
        return _Response(
            {
                "result": {
                    "structuredContent": {
                        "ok": True,
                        "response": {"ok": True, "result": result},
                    }
                }
            }
        )

    monkeypatch.setattr(worker_module.httpx, "post", _post)
    result = _task_mcp_descriptor_working_set(
        assignment={
            "task_id": "task.applications",
            "target": {"type": "scenario", "id": "applications"},
            "realize_request": {
                "artifacts": {
                    "prototype_acceptance": {
                        "automation_requirements": [
                            {"requirement_ref": "applications.catalog.runtime"},
                            {"requirement_ref": "applications.lifecycle.runtime"},
                            {"requirement_ref": "applications.setup.runtime"},
                        ]
                    }
                }
            },
        },
        root_mcp={
            "enabled": True,
            "server_name": "adaos_task_root",
            "url": "http://127.0.0.1:8777/v1/root/mcp/task/task.applications",
            "enabled_tools": ["search_descriptors", "get_descriptor_item"],
            "_bearer_token_value": "secret-not-evidence",
        },
    )

    assert result is not None
    requested = [
        "catalog_and_detail",
        "lifecycle",
        "setup_and_placement",
    ]
    assert [item["item"]["group_id"] for item in result["details"]] == (
        requested[1:] if large_catalog else requested
    )
    assert [
        arguments["item_id"]
        for name, arguments in calls
        if name == "get_descriptor_item"
    ] == requested
    assert [
        call["item_id"]
        for call in result["evidence"]["calls"]
        if call["tool"] == "get_descriptor_item"
    ] == requested
    assert (
        worker_module._descriptor_working_set_persisted_size(result)
        <= worker_module.DESCRIPTOR_WORKING_SET_MAX_BYTES
    )


def test_descriptor_working_set_rejects_persisted_payload_over_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Response:
        def __init__(self, payload: dict[str, Any]) -> None:
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, Any]:
            return self.payload

    def _post(_url: str, **kwargs: Any) -> _Response:
        request = dict(kwargs["json"])
        params = dict(request["params"])
        arguments = dict(params["arguments"])
        if params["name"] == "search_descriptors":
            result = {
                "search": {
                    "schema": "adaos.descriptor.search.v1",
                    "query_digest": "sha256:large",
                    "items": [
                        {
                            "descriptor_id": "sdk_metadata",
                            "item_id": "large",
                            "summary": "x"
                            * worker_module.DESCRIPTOR_WORKING_SET_MAX_BYTES,
                        }
                    ],
                }
            }
        else:
            result = {
                "descriptor_item": {
                    "schema": "adaos.descriptor.item.v1",
                    "descriptor_id": arguments["descriptor_id"],
                    "item_id": arguments["item_id"],
                    "level": "std",
                    "item": {"name": "large"},
                }
            }
        return _Response(
            {
                "jsonrpc": "2.0",
                "id": request["id"],
                "result": {
                    "content": [{"type": "text", "text": "compact"}],
                    "structuredContent": {
                        "ok": True,
                        "response": {"ok": True, "result": result},
                    },
                },
            }
        )

    monkeypatch.setattr(worker_module.httpx, "post", _post)

    with pytest.raises(ValueError, match="persisted-size limit"):
        _task_mcp_descriptor_working_set(
            assignment={
                "task_id": "task.large-descriptor",
                "realize_request": {
                    "artifacts": {"implementation_brief": "Inspect large descriptor."}
                },
            },
            root_mcp={
                "enabled": True,
                "server_name": "adaos_task_root",
                "url": "http://127.0.0.1:8777/v1/root/mcp/task/task.large-descriptor",
                "enabled_tools": ["search_descriptors", "get_descriptor_item"],
                "_bearer_token_value": "secret-not-evidence",
            },
        )


def test_persisted_descriptor_working_set_evidence_is_reusable(
    tmp_path: Path,
) -> None:
    task_id = "task.prefetched"
    evidence = {
        "schema": "adaos.skill_factory.root_mcp_evidence.v1",
        "status": "passed",
        "source": "worker_descriptor_prefetch",
        "server": "adaos_task_root",
        "task_id": task_id,
        "lease_id": "lease.test",
        "bound_target_id": "hub:test",
        "calls": [
            {
                "tool": "search_descriptors",
                "result_digest": "sha256:" + "1" * 64,
            },
            {
                "tool": "get_descriptor_item",
                "result_digest": "sha256:" + "2" * 64,
            },
        ],
    }
    working_set = {
        "schema": "adaos.builder.descriptor_working_set.v1",
        "query_digest": "sha256:" + "3" * 64,
        "headers": [],
        "details": [],
        "evidence": evidence,
    }
    encoded = json.dumps(
        working_set,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    working_set["digest"] = (
        "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()
    )
    path = tmp_path / "descriptor-working-set.json"
    path.write_text(json.dumps(working_set), encoding="utf-8")

    restored = _persisted_descriptor_working_set_evidence(
        path,
        source_task_id=task_id,
        root_mcp={
            "enabled": True,
            "server_name": "adaos_task_root",
            "bound_target_id": "hub:test",
            "enabled_tools": ["search_descriptors", "get_descriptor_item"],
        },
    )

    assert restored is not None
    assert restored["source_task_id"] == task_id
    assert restored["working_set_digest"] == working_set["digest"]


def test_persisted_descriptor_working_set_rejects_tampering(tmp_path: Path) -> None:
    path = tmp_path / "descriptor-working-set.json"
    path.write_text(
        json.dumps(
            {
                "schema": "adaos.builder.descriptor_working_set.v1",
                "headers": [{"item_id": "tampered"}],
                "evidence": {
                    "schema": "adaos.skill_factory.root_mcp_evidence.v1",
                    "status": "passed",
                },
                "digest": "sha256:" + "0" * 64,
            }
        ),
        encoding="utf-8",
    )

    assert (
        _persisted_descriptor_working_set_evidence(
            path,
            source_task_id="task.prefetched",
            root_mcp={"enabled": True, "server_name": "adaos_task_root"},
        )
        is None
    )


def test_codex_failure_detail_prefers_structured_jsonl_errors() -> None:
    result = CodexRunResult(
        returncode=1,
        events=(
            '{"type":"error","message":"unsupported model"}\n'
            '{"type":"turn.failed","error":{"message":"request rejected"}}\n'
        ),
        stderr="provider warning only",
    )

    assert _codex_failure_detail(result) == (
        "unsupported model | request rejected | provider warning only"
    )


def test_contract_execution_checklist_surfaces_every_exact_sequence_assertion(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    contract_path = workspace / ".adaos_context" / "session" / "runner.json"
    contract_path.parent.mkdir(parents=True)
    contract_path.write_text(
        json.dumps(
            {
                "schema": "adaos.contract.operation_set.v1",
                "contract": "example.runner.v1",
                "capability": "example.runner",
                "candidate_role": "provider",
                "operations": {
                    "collect_attempt": {
                        "input_schema": {
                            "type": "object",
                            "required": ["output_ref"],
                            "properties": {
                                "output_ref": {
                                    "type": "string",
                                    "pattern": "^content://",
                                }
                            },
                            "additionalProperties": False,
                        },
                        "output_schema": {
                            "type": "object",
                            "required": ["result", "observations"],
                            "properties": {
                                "result": {
                                    "type": "object",
                                    "required": ["evidence_class"],
                                },
                                "observations": {"type": "array"},
                            },
                            "additionalProperties": False,
                        },
                        "invariants": ["observation repeats the result metric"],
                    }
                },
                "conformance_fixtures": [
                    {
                        "id": "evidence_documents",
                        "kind": "document_set",
                        "required": True,
                        "required_documents": ["run_log.json"],
                        "documents": {
                            "run_log.json": {
                                "type": "object",
                                "required": ["status"],
                                "properties": {"status": {"const": "complete"}},
                            }
                        },
                    },
                    {
                        "id": "production_sequence",
                        "kind": "operation_sequence",
                        "required": True,
                        "steps": [
                            {
                                "id": "collect",
                                "operation": "collect_attempt",
                                "input": {"output_ref": "opaque"},
                                "assert": [
                                    {
                                        "pointer": "/observations",
                                        "contains": [
                                            {
                                                "pointer": "/evidence_role",
                                                "equals_root_pointer": "/result/evidence_class",
                                            }
                                        ],
                                    }
                                ],
                            }
                        ],
                    },
                ],
                "lifecycle": {"execution": "candidate"},
                "workflow_smoke_evidence": {
                    "required_expected_outputs": ["run_log.json"]
                },
                "domain_conformance": {
                    "initial_equivalence": {
                        "required": True,
                        "tolerance": 1e-6,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    development = {
        "instruction_inputs": [
            {
                "path": ".adaos_context/session/runner.json",
                "media_type": "application/json",
                "content_digest": "sha256:" + "a" * 64,
            }
        ]
    }

    checklist = worker_module._contract_execution_checklist(development, workspace)

    assert checklist["schema"] == "adaos.builder.contract_execution_checklist.v2"
    assert checklist["digest"].startswith("sha256:")
    projected = checklist["contracts"][0]
    assert projected["authoritative_path"] == ".adaos_context/session/runner.json"
    assert projected["required_provider_declaration"] == {
        "contract": "example.runner.v1",
        "capability": "example.runner",
    }
    assert (
        projected["operations"][0]["input_schema"]["properties"]["output_ref"][
            "pattern"
        ]
        == "^content://"
    )
    assert projected["operations"][0]["output_schema"]["properties"]["result"][
        "required"
    ] == ["evidence_class"]
    assert projected["operations"][0]["input_required"] == ["output_ref"]
    assert projected["operations"][0]["output_required"] == [
        "result",
        "observations",
    ]
    assertion = projected["operation_sequences"][0]["steps"][0]["assert"][0]
    assert assertion["contains"][0] == {
        "pointer": "/evidence_role",
        "equals_root_pointer": "/result/evidence_class",
    }
    assert projected["operation_sequences"][0]["steps"][0]["input"] == {
        "output_ref": "opaque"
    }
    assert projected["conformance_fixtures"][0]["documents"]["run_log.json"][
        "properties"
    ]["status"] == {"const": "complete"}
    assert projected["lifecycle"] == {"execution": "candidate"}
    assert projected["workflow_smoke_evidence"]["required_expected_outputs"] == [
        "run_log.json"
    ]
    assert projected["domain_conformance"]["initial_equivalence"] == {
        "required": True,
        "tolerance": 1e-6,
    }
    assert "opaque" in json.dumps(checklist)


def test_source_snapshot_keeps_reserved_artifacts_out_of_codex_workspace(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    skill = tmp_path / "direction_skill"
    (skill / "artifacts" / "part0").mkdir(parents=True)
    (skill / "skill.yaml").write_text(
        "name: direction_skill\nversion: 0.1.0\n", encoding="utf-8"
    )
    (skill / "artifacts" / "part0" / "formulation-only.md").write_text(
        "hidden review", encoding="utf-8"
    )
    admitted = tmp_path / "admitted"
    admitted.mkdir()
    (admitted / "notebook.ipynb").write_text("{}", encoding="utf-8")

    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(("skill", "direction_skill", skill),),
        attachments=(("admitted", admitted, ".adaos_context/session/artifacts/00"),),
        created_at="2026-08-19T00:00:00Z",
    )
    artifact = snapshot["artifacts"][0]
    assert artifact["source_projection"]["excluded_paths"] == ["artifacts/"]
    assert snapshot["archive"]["format"] == "zip"
    snapshot_root = (
        state_dir / "skill_factory" / "source_snapshots" / snapshot["snapshot_id"]
    )
    assert (snapshot_root / "payload.zip").is_file()
    assert not (snapshot_root / "skills").exists()

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    materialize_source_snapshot(
        state_dir=state_dir,
        reference=snapshot,
        workspace=workspace,
    )

    assert (workspace / "skills" / "direction_skill" / "skill.yaml").is_file()
    assert not (workspace / "skills" / "direction_skill" / "artifacts").exists()
    assert (
        workspace / ".adaos_context" / "session" / "artifacts" / "00" / "notebook.ipynb"
    ).is_file()


def test_source_snapshot_excludes_generated_authoring_history(tmp_path: Path) -> None:
    state_dir = tmp_path / "state"
    scenario = tmp_path / "dashboard"
    (scenario / "llm_jobs").mkdir(parents=True)
    (scenario / "ui_revisions").mkdir()
    (scenario / "tests").mkdir()
    (scenario / "scenario.yaml").write_text(
        "id: dashboard\nversion: 0.1.0\n", encoding="utf-8"
    )
    (scenario / "webui.json").write_text("{}\n", encoding="utf-8")
    (scenario / "llm_jobs" / "historical-response.json").write_text(
        "{}\n", encoding="utf-8"
    )
    (scenario / "ui_revisions" / "001.json").write_text("{}\n", encoding="utf-8")
    (scenario / "builder_memory.md").write_text("history\n", encoding="utf-8")
    (scenario / "tests" / "test_dashboard.py").write_text(
        "def test_dashboard():\n    assert True\n", encoding="utf-8"
    )

    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(("scenario", "dashboard", scenario),),
        created_at="2026-09-19T00:00:00Z",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    materialize_source_snapshot(
        state_dir=state_dir,
        reference=snapshot,
        workspace=workspace,
    )
    projected = workspace / "scenarios" / "dashboard"
    assert (projected / "scenario.yaml").is_file()
    assert (projected / "webui.json").is_file()
    assert (projected / "tests" / "test_dashboard.py").is_file()
    assert not (projected / "llm_jobs").exists()
    assert not (projected / "ui_revisions").exists()
    assert not (projected / "builder_memory.md").exists()


def test_source_snapshot_archive_fails_closed_after_byte_mutation(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    skill = tmp_path / "direction_skill"
    skill.mkdir()
    (skill / "skill.yaml").write_text(
        "name: direction_skill\nversion: 0.1.0\n", encoding="utf-8"
    )
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(("skill", "direction_skill", skill),),
        created_at="2026-08-21T00:00:00Z",
    )
    archive = (
        state_dir
        / "skill_factory"
        / "source_snapshots"
        / snapshot["snapshot_id"]
        / "payload.zip"
    )
    archive.write_bytes(archive.read_bytes() + b"corrupt")

    with pytest.raises(SourceSnapshotError, match="archive digest mismatch"):
        verify_source_snapshot(state_dir=state_dir, reference=snapshot)


def test_projected_snapshot_activation_preserves_owner_artifacts(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    skill = dev_skills / "direction_skill"
    (skill / "artifacts" / "part0").mkdir(parents=True)
    (skill / "skill.yaml").write_text(
        "name: direction_skill\nversion: 0.1.0\n", encoding="utf-8"
    )
    (skill / "artifacts" / "part0" / "source.md").write_text(
        "owner evidence", encoding="utf-8"
    )
    (skill / "prompt_state.json").write_text("{}\n", encoding="utf-8")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(("skill", "direction_skill", skill),),
        created_at="2026-08-19T00:00:00Z",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    materialize_source_snapshot(
        state_dir=state_dir,
        reference=snapshot,
        workspace=workspace,
    )
    (workspace / "skills" / "direction_skill" / "skill.yaml").write_text(
        "name: direction_skill\nversion: 0.1.1\n", encoding="utf-8"
    )
    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
    )

    worker._sync_artifacts(
        {
            "target": {"type": "skill", "id": "direction_skill"},
            "forge": {"source_snapshot": snapshot},
        },
        workspace,
    )

    assert "0.1.1" in (skill / "skill.yaml").read_text(encoding="utf-8")
    assert (skill / "artifacts" / "part0" / "source.md").read_text(
        encoding="utf-8"
    ) == "owner evidence"
    assert (skill / "prompt_state.json").is_file()


def test_skill_activation_syncs_only_explicitly_authorized_owned_ui_and_preserves_draft(tmp_path):
    from adaos.services.builder.ui_change_authorization import admit_ui_change
    state = tmp_path / "state"
    skills, scenarios = tmp_path / "dev/skills", tmp_path / "dev/scenarios"
    skill, scenario = skills / "owned", scenarios / "app"
    skill.mkdir(parents=True)
    scenario.mkdir(parents=True)
    (skill / "skill.yaml").write_text("name: owned\nversion: 1.0.0\n", encoding="utf-8")
    (scenario / "webui.json").write_text('{"schema":"adaos.webui.v1","ui":{"binding":"before"}}', encoding="utf-8")
    (scenario / "ui_revisions").mkdir()
    (scenario / "ui_revisions/002.json").write_text('{"draft":"unfinished"}', encoding="utf-8")
    snapshot = capture_source_snapshot(state_dir=state, artifacts=[("skill", "owned", skill), ("scenario", "app", scenario)], created_at="2026-10-22T00:00:00Z")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    materialize_source_snapshot(state_dir=state, reference=snapshot, workspace=workspace)
    (workspace / "scenarios/app/webui.json").write_text('{"schema":"adaos.webui.v1","ui":{"binding":"fixed"}}', encoding="utf-8")
    authority = admit_ui_change({"reason":"Explicit user technical correction", "source_message_ids":["message:approval"]},
        project_id="app", prototype_revision="sha256:"+hashlib.sha256((scenario / "webui.json").read_bytes()).hexdigest())
    worker = LocalSkillFactoryWorker(state_dir=state, repo_root=tmp_path, dev_skills_root=skills, dev_scenarios_root=scenarios)
    worker._sync_artifacts({"target":{"type":"skill","id":"owned"},"forge":{"source_snapshot":snapshot},
        "constraints":{"ui_change_authorization":authority}}, workspace)
    assert json.loads((scenario / "webui.json").read_text(encoding="utf-8"))["ui"]["binding"] == "fixed"
    assert (scenario / "ui_revisions/002.json").read_text(encoding="utf-8") == '{"draft":"unfinished"}'


@pytest.mark.parametrize("authorized,stale", [(True, False), (False, False), (True, True)])
def test_skill_activation_retains_admitted_companion_descriptors_only(tmp_path, authorized, stale):
    state = tmp_path / "state"
    skills, scenarios = tmp_path / "dev/skills", tmp_path / "dev/scenarios"
    names = ("owner", "companion", "read_only_dependency")
    for name in names:
        root = skills / name
        root.mkdir(parents=True)
        (root / "skill.yaml").write_text(f"name: {name}\nversion: 1.0.0\n", encoding="utf-8")
        (root / "handler.py").write_text("# unchanged\n", encoding="utf-8")
    snapshot = capture_source_snapshot(state_dir=state,
        artifacts=[("skill", name, skills / name) for name in names], created_at="2026-10-23T00:00:00Z")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    materialize_source_snapshot(state_dir=state, reference=snapshot, workspace=workspace)
    for name in names:
        path = workspace / "skills" / name / "skill.yaml"
        path.write_text(path.read_text(encoding="utf-8") + "read_policy: explicit\n", encoding="utf-8")
    assignment = {"target": {"type": "skill", "id": "owner"},
        "forge": {"source_snapshot": snapshot}, "constraints": {},
        "realize_request": {"artifacts": {"companion_skill_ids": list(names[1:])}}}
    if authorized:
        assignment["constraints"]["companion_manifest_authorization"] = {
            "schema": "adaos.builder.companion_manifest_authorization.v1",
            "sources": {"companion": "sha256:" + hashlib.sha256((skills / "companion/skill.yaml").read_bytes()).hexdigest()}}
    if stale:
        (skills / "companion/skill.yaml").write_text("name: companion\nversion: 2.0.0\n", encoding="utf-8")
    worker = LocalSkillFactoryWorker(state_dir=state, repo_root=tmp_path, dev_skills_root=skills, dev_scenarios_root=scenarios)
    if stale:
        with pytest.raises(SourceSnapshotError, match="companion descriptor changed"):
            worker._sync_artifacts(assignment, workspace)
        assert "read_policy" not in (skills / "owner/skill.yaml").read_text(encoding="utf-8")
    else:
        worker._sync_artifacts(assignment, workspace)
        assert ("read_policy" in (skills / "companion/skill.yaml").read_text(encoding="utf-8")) is authorized
        assert (skills / "companion/handler.py").read_text(encoding="utf-8") == "# unchanged\n"
    assert "read_policy" not in (skills / "read_only_dependency/skill.yaml").read_text(encoding="utf-8")


def test_continuation_base_uses_git_crlf_rules_without_normalizing_binary_evidence(tmp_path):
    from adaos.services.skill_factory_worker import _git
    previous, current = tmp_path / "previous", tmp_path / "current"
    previous.mkdir()
    current.mkdir()
    (previous / "text.yaml").write_bytes(b"value: one\n")
    (previous / "binary.dat").write_bytes(b"\x00\n")
    worker = LocalSkillFactoryWorker(state_dir=tmp_path / "state", repo_root=tmp_path,
        dev_skills_root=tmp_path / "skills", dev_scenarios_root=tmp_path / "scenarios")
    worker._init_git_workspace(previous, "source")
    _git(["config", "core.autocrlf", "true"], cwd=previous)
    (current / "text.yaml").write_bytes(b"value: one\r\n")
    (current / "binary.dat").write_bytes(b"\x00\r\n")
    assert worker._candidate_base_matches_workspace(previous, current, ["text.yaml"])
    assert not worker._candidate_base_matches_workspace(previous, current, ["binary.dat"])


def test_origin_gate_uses_existing_conversational_compiler_and_cannot_ignore_failed_stories(tmp_path, monkeypatch):
    from adaos.sdk.developer import conversational
    root = tmp_path / "skills/owned"
    root.mkdir(parents=True)
    (root / "skill.yaml").write_text("name: owned\ntools:\n- name: read_routes\nconversational:\n  manifest: conversational/manifest.yaml\n", encoding="utf-8")
    calls = []
    def compile_package(path, **kwargs):
        calls.append((path, kwargs))
        return {"valid":False,"validation_report":{"diagnostics":[{"code":"story_failed"}]}}
    monkeypatch.setattr(conversational, "compile_package", compile_package)
    checks, errors = [], []
    LocalSkillFactoryWorker._validate_conversational_packages(tmp_path, checks, errors)
    assert calls == [(root, {"kind":"skill", "operation_catalog":{"owned":["read_routes"]}, "run_stories":True})]
    assert checks[0]["authority"] == "origin_compiler" and checks[0]["ok"] is False
    assert "story_failed" in errors[0]


def test_projected_snapshot_activation_syncs_owning_project_manifest(
    tmp_path: Path,
) -> None:
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    skill = dev_skills / "chores_skill"
    project = tmp_path / "dev" / "projects" / "chores"
    skill.mkdir(parents=True)
    project.mkdir(parents=True)
    (skill / "skill.yaml").write_text(
        "name: chores_skill\nversion: 0.1.0\n", encoding="utf-8"
    )
    (project / "project.yaml").write_text(
        "id: chores\nversion: 0.1.0\n", encoding="utf-8"
    )
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("skill", "chores_skill", skill),
            ("project", "chores", project),
        ),
        created_at="2026-09-16T00:00:00Z",
    )
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    materialize_source_snapshot(
        state_dir=state_dir,
        reference=snapshot,
        workspace=workspace,
    )
    (workspace / "projects" / "chores" / "project.yaml").write_text(
        "id: chores\nversion: 0.1.0\npermission_profile:\n  schema: adaos.application.permission_profile.v1\n  required: []\n  optional: []\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
    )

    worker._sync_artifacts(
        {
            "target": {"type": "skill", "id": "chores_skill"},
            "forge": {
                "source_snapshot": snapshot,
                "sparse_paths": ["skills/chores_skill/", "projects/chores/"],
            },
        },
        workspace,
    )

    assert "permission_profile" in (project / "project.yaml").read_text(
        encoding="utf-8"
    )


def test_filewise_artifact_activation_rolls_back_all_sources(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    staged_rows: list[tuple[Path, Path, Path]] = []
    expected: dict[Path, tuple[str, frozenset[str]]] = {}
    for index in range(2):
        current = tmp_path / "dev" / f"component-{index}"
        staged = tmp_path / "staged" / f"component-{index}"
        current.mkdir(parents=True)
        staged.mkdir(parents=True)
        (current / "value.txt").write_text(f"before-{index}", encoding="utf-8")
        (staged / "value.txt").write_text(f"after-{index}", encoding="utf-8")
        staged_rows.append((staged, current, tmp_path / f"unused-{index}"))
        expected[current] = (source_tree_digest(current), frozenset())

    original_replace = worker_module.replace_with_retry
    apply_calls = 0

    def fail_second_apply(source: Path, target: Path, *, attempts: int = 8) -> None:
        nonlocal apply_calls
        if ".apply.transaction-test.tmp" in source.name:
            apply_calls += 1
            if apply_calls == 2:
                raise PermissionError("simulated live-reader lock")
        original_replace(source, target, attempts=attempts)

    monkeypatch.setattr(worker_module, "replace_with_retry", fail_second_apply)

    with pytest.raises(PermissionError, match="live-reader lock"):
        worker._replace_artifacts_filewise(
            staged_rows,
            expected_by_destination=expected,
            transaction_id="transaction-test",
        )

    assert (tmp_path / "dev" / "component-0" / "value.txt").read_text(
        encoding="utf-8"
    ) == "before-0"
    assert (tmp_path / "dev" / "component-1" / "value.txt").read_text(
        encoding="utf-8"
    ) == "before-1"
    assert not (
        tmp_path / "state" / "skill_factory" / "activation_backups" / "transaction-test"
    ).exists()


def _scenario(root: Path, scenario_id: str) -> Path:
    target = root / scenario_id
    target.mkdir(parents=True)
    (target / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": scenario_id,
                "version": "0.1.0",
                "depends": [],
                "description": "Recipe book interface prototype",
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (target / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"application": {}}}),
        encoding="utf-8",
    )
    (target / "builder.draft.json").write_text(
        json.dumps(
            {
                "draft_id": "draft.recipe",
                "source": {"utterance": "Create a recipe book"},
            }
        ),
        encoding="utf-8",
    )
    return target


def _core_created_skill_fixture(repo_root: Path, root: Path, skill_id: str) -> Path:
    target = root / skill_id
    shutil.copytree(
        repo_root / "src" / "adaos" / "skills_templates" / "skill_default", target
    )
    _rewrite_skill_template_identity(target, skill_id)
    return target


def test_local_worker_realizes_scenario_and_companion_skill(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _scenario(dev_scenarios, "recipe_book")
    _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")

    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "source": {
                "type": "prompt_ide",
                "text": "Implement the approved recipe book prototype.",
            },
            "artifacts": {
                "implementation_brief": "Recipes must be searchable and open a detailed view.",
                "companion_skill_ids": ["recipe_book_skill"],
            },
            "repo": {
                "sparse_paths": [
                    "scenarios/recipe_book/",
                    "skills/recipe_book_skill/",
                    "docs/requirements/recipe_book/",
                ]
            },
        }
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:
        assert "Recipes must be searchable" in prompt
        skill_handler = (
            workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        )
        skill_handler.write_text(
            skill_handler.read_text(encoding="utf-8") + "\n# realized by test\n",
            encoding="utf-8",
        )
        scenario_path = workspace / "scenarios" / "recipe_book" / "scenario.yaml"
        scenario = yaml.safe_load(scenario_path.read_text(encoding="utf-8"))
        scenario["depends"] = ["recipe_book_skill"]
        scenario_path.write_text(
            yaml.safe_dump(scenario, sort_keys=False), encoding="utf-8"
        )
        return CodexRunResult(
            returncode=0,
            events='{"type":"done"}\n',
            final_message="Implemented recipe skill.",
        )

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
    )
    result = worker.run_once()

    assert result["ok"] is True, result
    assert result["assignment"]["realize_request"]["artifacts"][
        "implementation_brief"
    ].startswith("Recipes")
    assert (dev_skills / "recipe_book_skill" / "skill.yaml").exists()
    assert "realized by test" in (
        dev_skills / "recipe_book_skill" / "handlers" / "main.py"
    ).read_text(encoding="utf-8")
    scenario = yaml.safe_load(
        (dev_scenarios / "recipe_book" / "scenario.yaml").read_text(encoding="utf-8")
    )
    assert scenario["depends"] == ["recipe_book_skill"]
    task = next(
        item
        for item in factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == submitted["task"]["task_id"]
    )
    assert task["status"] == "completed"
    assert task["result"]["commit_hash"]
    assert task["result"]["provenance"]["runner_version"].startswith(
        "adaos-local-codex-worker/"
    )
    evidence = task["result"]["evidence"]
    assert evidence["storage"] == "worker_task_envelope"
    assert {item["kind"] for item in evidence["artifacts"]} == {
        "result",
        "test_report",
        "changed_files",
        "provenance",
    }
    assert task["result"]["local_run_ref"] == f"skill-factory-run:{task['task_id']}"
    assert (
        task["result"]["tests"]["report"]
        == result["assignment"]["evidence"]["expected_paths"]["test_report"]
    )
    run_root = tmp_path / "runs" / task["task_id"]
    assert (run_root / "evidence" / "provenance.json").is_file()
    tracked = subprocess.run(
        ["git", "ls-files"],
        cwd=run_root / "workspace",
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    assert not any(path.startswith(".adaos/tasks/") for path in tracked)


def test_local_worker_does_not_apply_result_after_task_cancellation(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_dir = _scenario(dev_scenarios, "cancelled_recipe")
    _core_created_skill_fixture(repo_root, dev_skills, "cancelled_recipe_skill")
    original_manifest = (scenario_dir / "scenario.yaml").read_text(encoding="utf-8")

    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {"target": {"type": "scenario", "id": "cancelled_recipe"}}
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        manifest = workspace / "scenarios" / "cancelled_recipe" / "scenario.yaml"
        manifest.write_text(
            manifest.read_text(encoding="utf-8") + "\n# must not be applied\n",
            encoding="utf-8",
        )
        cancelled = factory.cancel_task(
            submitted["task"]["task_id"], reason="test cancellation", actor="test"
        )
        assert cancelled["ok"] is True
        return CodexRunResult(returncode=0, final_message="late result")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
    )
    result = worker.run_once()

    assert result["ok"] is False
    assert result["status"] == "cancelled", result
    assert (scenario_dir / "scenario.yaml").read_text(
        encoding="utf-8"
    ) == original_manifest
    task = next(
        item
        for item in factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == submitted["task"]["task_id"]
    )
    assert task["status"] == "cancelled"
    assert not task.get("result")
    from adaos.services.context_control import ContextControlService
    receipts = list((tmp_path / "runs").glob("*/runtime/codex-output-evidence.json"))
    assert len(receipts) == 1
    receipt = json.loads(receipts[0].read_text(encoding="utf-8"))
    retained = ContextControlService(state_dir).get_artifact(receipt["ref"])
    assert retained["final_message"] == "late result" and retained["input_evidence_ref"]


def test_local_worker_materializes_and_syncs_all_companion_skills(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _scenario(dev_scenarios, "recipe_book")
    for skill_id in ("recipe_book_skill", "recipe_book_control_skill"):
        _core_created_skill_fixture(repo_root, dev_skills, skill_id)

    factory = SkillFactoryService(state_dir=state_dir)
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {
                "implementation_brief": "Implement both declared recipe capabilities.",
                "companion_skill_ids": [
                    "recipe_book_skill",
                    "recipe_book_control_skill",
                ],
            },
            "repo": {
                "sparse_paths": [
                    "scenarios/recipe_book/",
                    "skills/recipe_book_skill/",
                    "skills/recipe_book_control_skill/",
                ]
            },
        }
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        assert "recipe_book_skill, recipe_book_control_skill" in prompt
        for skill_id in ("recipe_book_skill", "recipe_book_control_skill"):
            handler = workspace / "skills" / skill_id / "handlers" / "main.py"
            handler.write_text(
                handler.read_text(encoding="utf-8") + f"\n# realized {skill_id}\n",
                encoding="utf-8",
            )
        return CodexRunResult(returncode=0, final_message="Implemented both skills.")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
    )

    result = worker.run_once()

    assert result["ok"] is True, result
    for skill_id in ("recipe_book_skill", "recipe_book_control_skill"):
        assert f"realized {skill_id}" in (
            dev_skills / skill_id / "handlers" / "main.py"
        ).read_text(encoding="utf-8")


def test_worker_automation_prompt_requires_bom_free_json(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
    )
    workspace, inputs = tmp_path / "workspace", tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)
    worker._build_packet(
        {
            "task_id": "task.encoding",
            "target": {"type": "skill", "id": "demo"},
            "forge": {"sparse_paths": ["skills/demo/"]},
        },
        workspace,
        inputs,
    )
    assert "UTF-8 without BOM" in (inputs / "task.md").read_text(encoding="utf-8")


def test_worker_git_workspace_supports_deep_source_paths(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
    )
    workspace = tmp_path / "workspace"
    source = workspace / ("a" * 90) / ("b" * 90) / "source.json"
    source.parent.mkdir(parents=True)
    source.write_text("{}\n", encoding="utf-8")
    worker._init_git_workspace(workspace, "test/long-path")
    assert (
        worker_module._git(["config", "--local", "core.longpaths"], cwd=workspace)
        == "true"
    )
    assert source.relative_to(workspace).as_posix() in worker_module._git(
        ["ls-files"], cwd=workspace
    )


def test_worker_rejects_codex_changes_to_checkpoint_owned_manifest_metadata(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenario = _scenario(workspace / "scenarios", "recipe_book")
    skill = _core_created_skill_fixture(
        repo_root, workspace / "skills", "recipe_book_skill"
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    worker._init_git_workspace(workspace, "test/checkpoint-metadata")

    scenario_manifest = yaml.safe_load(
        (scenario / "scenario.yaml").read_text(encoding="utf-8")
    )
    scenario_manifest["version"] = "9.9.9"
    (scenario / "scenario.yaml").write_text(
        yaml.safe_dump(scenario_manifest, sort_keys=False),
        encoding="utf-8",
    )
    skill_manifest = yaml.safe_load((skill / "skill.yaml").read_text(encoding="utf-8"))
    skill_manifest["updated_at"] = "2099-01-01T00:00:00Z"
    (skill / "skill.yaml").write_text(
        yaml.safe_dump(skill_manifest, sort_keys=False),
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._validate_checkpoint_owned_manifest_metadata(workspace, checks, errors)

    assert any("scenario.yaml" in item and "version" in item for item in errors)
    assert any("skill.yaml" in item and "updated_at" in item for item in errors)


def test_local_worker_rejects_out_of_scope_codex_change(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _scenario(dev_scenarios, "recipe_book")
    _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    factory = SkillFactoryService(state_dir=state_dir)
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"]
            },
        }
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        path = workspace / "outside.txt"
        path.write_text("not allowed", encoding="utf-8")
        return CodexRunResult(returncode=0)

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
    )
    result = worker.run_once()

    assert result["ok"] is False
    assert "outside the task scope" in result["error"]
    assert not (tmp_path / "outside.txt").exists()


def test_local_worker_does_not_overwrite_dev_that_changed_after_task_snapshot(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_root = _scenario(dev_scenarios, "recipe_book")
    skill_root = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("scenario", "recipe_book", scenario_root),
            ("skill", "recipe_book_skill", skill_root),
        ),
        created_at="2026-07-24T12:00:00+00:00",
    )
    factory = SkillFactoryService(state_dir=state_dir)
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "base_revision": snapshot["digest"],
                "source_snapshot": snapshot,
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"],
            },
        }
    )
    scenario_path = scenario_root / "scenario.yaml"
    scenario_path.write_text(
        scenario_path.read_text(encoding="utf-8") + "\n# concurrent user edit\n",
        encoding="utf-8",
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        task_scenario = workspace / "scenarios" / "recipe_book" / "scenario.yaml"
        assert "concurrent user edit" not in task_scenario.read_text(encoding="utf-8")
        handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        handler.write_text(
            handler.read_text(encoding="utf-8") + "\n# task result\n", encoding="utf-8"
        )
        return CodexRunResult(
            returncode=0, final_message="Implemented from exact base."
        )

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=0,
    )

    result = worker.run_once()

    assert result["ok"] is False
    assert "DEV source changed while Codex was running" in result["error"]
    assert "concurrent user edit" in scenario_path.read_text(encoding="utf-8")
    assert "task result" not in (skill_root / "handlers" / "main.py").read_text(
        encoding="utf-8"
    )
    task_workspace = Path(result["run_dir"]) / "workspace"
    assert "task result" in (
        task_workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
    ).read_text(encoding="utf-8")


def test_local_worker_recovers_committed_validated_result_without_rerunning_codex(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_root = _scenario(dev_scenarios, "recipe_book")
    skill_root = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("scenario", "recipe_book", scenario_root),
            ("skill", "recipe_book_skill", skill_root),
        ),
        created_at="2026-07-28T12:00:00+00:00",
    )
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "base_revision": snapshot["digest"],
                "source_snapshot": snapshot,
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"],
            },
        }
    )
    codex_calls: list[str] = []

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        codex_calls.append(prompt)
        handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        handler.write_text(
            handler.read_text(encoding="utf-8") + "\n# recovered task result\n",
            encoding="utf-8",
        )
        return CodexRunResult(returncode=0, final_message="Implemented once.")

    runs_root = tmp_path / "runs"
    wrong_worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=tmp_path / "wrong" / "skills",
        dev_scenarios_root=tmp_path / "wrong" / "scenarios",
        runs_root=runs_root,
        executor=fake_codex,
        max_repair_attempts=0,
    )

    failed = wrong_worker.run_once()

    assert failed["ok"] is False
    assert "source directory does not exist" in failed["error"]
    recovery_worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not rerun")
        ),
    )

    recovered = recovery_worker.recover_validated_run(submitted["task"]["task_id"])

    assert recovered["ok"] is True
    assert codex_calls and len(codex_calls) == 1
    assert "recovered task result" in (skill_root / "handlers" / "main.py").read_text(
        encoding="utf-8"
    )
    task = next(
        item
        for item in factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == submitted["task"]["task_id"]
    )
    assert task["status"] == "completed"
    assert task["attempts"] == 1
    assert task["result_recovery_history"][-1]["failure_id"]


def test_local_worker_recovers_precommit_result_without_rerunning_codex(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_root = _scenario(dev_scenarios, "recipe_book")
    skill_root = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("scenario", "recipe_book", scenario_root),
            ("skill", "recipe_book_skill", skill_root),
        ),
        created_at="2026-07-28T12:00:00+00:00",
    )
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "base_revision": snapshot["digest"],
                "source_snapshot": snapshot,
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"],
            },
        }
    )
    codex_calls: list[str] = []

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        codex_calls.append(prompt)
        handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        handler.write_text(
            handler.read_text(encoding="utf-8") + "\n# preserved result\n",
            encoding="utf-8",
        )
        return CodexRunResult(returncode=0, final_message="Implemented once.")

    class ValidationCrashWorker(LocalSkillFactoryWorker):
        def _validate_workspace(self, assignment, workspace):  # type: ignore[no-untyped-def]
            raise RuntimeError("simulated worker validation crash")

    runs_root = tmp_path / "runs"
    failed = ValidationCrashWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=fake_codex,
        max_repair_attempts=0,
    ).run_once()

    assert failed["ok"] is False
    recovery_worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not rerun")
        ),
    )

    recovered = recovery_worker.recover_validated_run(submitted["task"]["task_id"])

    assert recovered["ok"] is True
    assert len(codex_calls) == 1
    assert "preserved result" in (skill_root / "handlers" / "main.py").read_text(
        encoding="utf-8"
    )
    provenance = recovered["result"]["provenance"]
    assert provenance["recovery"]["mode"] == "pre_commit_deterministic_resume"


def test_local_worker_requalifies_worker_dependency_gap_at_trusted_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_root = _scenario(dev_scenarios, "recipe_book")
    skill_root = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("scenario", "recipe_book", scenario_root),
            ("skill", "recipe_book_skill", skill_root),
        ),
        created_at="2026-09-28T12:00:00+00:00",
    )
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "base_revision": snapshot["digest"],
                "source_snapshot": snapshot,
                "sparse_paths": [
                    "scenarios/recipe_book/",
                    "skills/recipe_book_skill/",
                ],
            },
        }
    )
    codex_calls: list[str] = []

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        codex_calls.append(prompt)
        handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        handler.write_text(
            handler.read_text(encoding="utf-8") + "\n# retained dependency-gap result\n",
            encoding="utf-8",
        )
        feedback = {
            "schema": "adaos.development_feedback_output.v1",
            "items": [
                {
                    "category": "validation_gap",
                    "summary": "Worker Python lacks PyYAML, blocking required tests.",
                    "blocking": True,
                    "confidence": 1.0,
                    "impact": ["blocker", "reliability"],
                    "target_refs": ["skill:recipe_book_skill"],
                    "details": (
                        "The worker container reports ModuleNotFoundError during "
                        "test import."
                    ),
                    "recommendation": (
                        "Run the retained tests in the trusted origin Builder and "
                        "perform authoritative validation."
                    ),
                    "evidence_refs": [
                        {
                            "type": "file",
                            "ref": "skills/recipe_book_skill/tests/test_skill.py",
                        }
                    ],
                }
            ],
        }
        return CodexRunResult(
            returncode=0,
            final_message=(
                "```adaos-development-feedback\n"
                + json.dumps(feedback)
                + "\n```"
            ),
        )

    runs_root = tmp_path / "runs"
    failed = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=fake_codex,
        max_repair_attempts=0,
    ).run_once()

    assert failed["ok"] is False
    assert factory.read_task(submitted["task"]["task_id"])["failure_history"][-1][
        "stage"
    ] == "development_feedback"
    recovery_worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not rerun")
        ),
    )
    monkeypatch.setattr(
        recovery_worker,
        "_validate_builder_workspace",
        lambda assignment, workspace: {
            "schema": "adaos.skill_factory.test_report.v1",
            "status": "passed",
            "ok": True,
            "checks": [{"id": "origin.tests", "status": "passed"}],
            "errors": [],
        },
    )

    recovered = recovery_worker.recover_validated_run(
        submitted["task"]["task_id"]
    )

    assert recovered["ok"] is True
    assert len(codex_calls) == 1
    assert (
        recovered["result"]["provenance"]["recovery"]["mode"]
        == "origin_validation_requalification"
    )
    report = json.loads(
        (
            runs_root
            / submitted["task"]["task_id"]
            / "output"
            / "test_report.json"
        ).read_text(encoding="utf-8")
    )
    assert any(
        check["id"] == "development_feedback.origin_requalified"
        for check in report["checks"]
    )
    assert "unresolved" not in recovered["result"]["summary"].casefold()
    assert "retained dependency-gap result" in (
        skill_root / "handlers" / "main.py"
    ).read_text(encoding="utf-8")


def test_local_worker_recovers_terminal_orphan_after_api_restart_without_rerunning_codex(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_root = _scenario(dev_scenarios, "recipe_book")
    skill_root = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("scenario", "recipe_book", scenario_root),
            ("skill", "recipe_book_skill", skill_root),
        ),
        created_at="2026-07-28T12:00:00+00:00",
    )
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "base_revision": snapshot["digest"],
                "source_snapshot": snapshot,
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"],
            },
        }
    )
    runs_root = tmp_path / "runs"
    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=lambda **_kwargs: (_ for _ in ()).throw(
            AssertionError("Codex must not rerun")
        ),
    )
    worker.ensure_registered()
    polled = worker.factory.poll_assignment(worker.node_id)
    assert polled["assigned"] is True
    assignment = dict(polled["assignment"])
    task_id = submitted["task"]["task_id"]
    run_root = runs_root / task_id
    input_dir = run_root / "input"
    output_dir = run_root / "output"
    workspace = run_root / "workspace"
    input_dir.mkdir(parents=True)
    output_dir.mkdir(parents=True)
    workspace.mkdir(parents=True)
    worker._materialize_sources(assignment, workspace)
    (input_dir / "assignment.json").write_text(
        json.dumps(assignment, ensure_ascii=False),
        encoding="utf-8",
    )
    worker._build_packet(assignment, workspace, input_dir)
    worker._init_git_workspace(workspace, f"realize/{task_id}")

    handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
    handler.write_text(
        handler.read_text(encoding="utf-8") + "\n# completed after parent restart\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "codex child result"], cwd=workspace, check=True
    )
    (output_dir / "last_message.md").write_text(
        "Implemented after parent restart.", encoding="utf-8"
    )
    (output_dir / "codex-live.jsonl").write_text(
        '{"type":"item.completed"}\n{"type":"turn.completed"}\n',
        encoding="utf-8",
    )

    recovered = worker.recover_orphaned_codex_run(task_id)

    assert recovered["ok"] is True
    assert "completed after parent restart" in (
        skill_root / "handlers" / "main.py"
    ).read_text(encoding="utf-8")
    task = next(
        item
        for item in factory.snapshot(include_tasks=True)["tasks"]
        if item["task_id"] == task_id
    )
    assert task["status"] == "completed"
    runtime_state = json.loads(
        (run_root / "runtime" / "state.json").read_text(encoding="utf-8")
    )
    assert runtime_state["status"] == "completed"
    assert runtime_state["recovered"] is True


def test_local_worker_repairs_preserved_precommit_result_once(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario_root = _scenario(dev_scenarios, "recipe_book")
    skill_root = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = capture_source_snapshot(
        state_dir=state_dir,
        artifacts=(
            ("scenario", "recipe_book", scenario_root),
            ("skill", "recipe_book_skill", skill_root),
        ),
        created_at="2026-07-28T12:00:00+00:00",
    )
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "base_revision": snapshot["digest"],
                "source_snapshot": snapshot,
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"],
            },
        }
    )
    calls = 0

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        nonlocal calls
        calls += 1
        handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        if calls == 1:
            handler.write_text(
                handler.read_text(encoding="utf-8") + "\nthis is invalid python\n",
                encoding="utf-8",
            )
            return CodexRunResult(returncode=0, final_message="Initial invalid result.")
        assert "Deterministic validation repair" in prompt
        handler.write_text(
            handler.read_text(encoding="utf-8").replace(
                "this is invalid python", "# repaired"
            ),
            encoding="utf-8",
        )
        return CodexRunResult(returncode=0, final_message="Repaired deterministically.")

    runs_root = tmp_path / "runs"
    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=fake_codex,
        max_repair_attempts=0,
    )
    failed = worker.run_once()
    assert failed["ok"] is False

    repair_worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=runs_root,
        executor=fake_codex,
        max_repair_attempts=1,
    )
    recovered = repair_worker.repair_preserved_run(submitted["task"]["task_id"])

    assert recovered["ok"] is True
    assert calls == 2
    assert "# repaired" in (skill_root / "handlers" / "main.py").read_text(
        encoding="utf-8"
    )


def test_orphaned_completion_resumes_bounded_deterministic_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    task_id = "task.orphan-repair"
    runs_root = tmp_path / "runs"
    run_root = runs_root / task_id
    input_dir = run_root / "input"
    output_dir = run_root / "output"
    input_dir.mkdir(parents=True)
    output_dir.mkdir(parents=True)
    (input_dir / "assignment.json").write_text(
        json.dumps({"task_id": task_id}),
        encoding="utf-8",
    )
    (output_dir / "last_message.md").write_text("Initial result.", encoding="utf-8")
    (output_dir / "codex-live.jsonl").write_text(
        '{"type":"turn.completed"}\n',
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=runs_root,
    )
    failures: list[dict] = []
    worker.factory = SimpleNamespace(
        fail_task=lambda value: failures.append(dict(value))
    )
    repairs: list[str] = []
    monkeypatch.setattr(
        worker,
        "recover_validated_run",
        lambda _value: (_ for _ in ()).throw(
            ValueError("result recovery requires a passed deterministic test report")
        ),
    )
    monkeypatch.setattr(
        worker,
        "repair_preserved_run",
        lambda value: repairs.append(value) or {"ok": True, "repaired": True},
    )

    recovered = worker.recover_orphaned_codex_run(task_id)

    assert recovered == {"ok": True, "repaired": True}
    assert repairs == [task_id]
    assert failures[0]["retryable"] is True
    assert not any(item.get("retryable") is False for item in failures)


def test_orphaned_recovery_refuses_a_live_durable_worker_owner(tmp_path: Path) -> None:
    task_id = "task.live-owner"
    runs_root = tmp_path / "runs"
    run_root = runs_root / task_id
    input_dir = run_root / "input"
    output_dir = run_root / "output"
    runtime_dir = run_root / "runtime"
    for path in (input_dir, output_dir, runtime_dir):
        path.mkdir(parents=True)
    (input_dir / "assignment.json").write_text(
        json.dumps({"task_id": task_id}),
        encoding="utf-8",
    )
    (output_dir / "last_message.md").write_text("Finished turn.", encoding="utf-8")
    (output_dir / "codex-live.jsonl").write_text(
        '{"type":"turn.completed"}\n',
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=runs_root,
    )
    (runtime_dir / "state.json").write_text(
        json.dumps(
            {
                "schema": "adaos.skill_factory.local_run.v1",
                "status": "in_progress",
                "owner": worker._current_process_owner(),
            }
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="original worker process is still active"):
        worker.recover_orphaned_codex_run(task_id)


def test_incomplete_orphan_is_failed_with_resumable_partial_candidate(
    tmp_path: Path,
) -> None:
    task_id = "task.interrupted-owner"
    runs_root = tmp_path / "runs"
    run_root = runs_root / task_id
    input_dir = run_root / "input"
    output_dir = run_root / "output"
    runtime_dir = run_root / "runtime"
    workspace = run_root / "workspace"
    for path in (input_dir, output_dir, runtime_dir, workspace):
        path.mkdir(parents=True)
    (input_dir / "assignment.json").write_text(
        json.dumps({"task_id": task_id}), encoding="utf-8"
    )
    (output_dir / "codex-live.jsonl").write_text(
        '{"type":"item.completed"}\n', encoding="utf-8"
    )
    (runtime_dir / "state.json").write_text(
        json.dumps(
            {
                "schema": "adaos.skill_factory.local_run.v1",
                "status": "in_progress",
                "owner": {"pid": 999_999_999, "create_time": 1.0},
            }
        ),
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=runs_root,
    )
    source = workspace / "candidate.py"
    source.write_text("value = 1\n", encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/interrupted")
    source.write_text("value = 2\n", encoding="utf-8")
    failures: list[dict] = []
    worker.factory = SimpleNamespace(
        fail_task=lambda value: failures.append(dict(value)) or dict(value)
    )

    result = worker.fail_orphaned_incomplete_run(task_id)

    assert result["interrupted"] is True
    assert result["changed_paths"] == ["candidate.py"]
    assert result["classification"] == {
        "schema": "adaos.builder.failure_classification.v1",
        "failure_class": "platform_failure",
        "owner": "platform",
        "stage": "model_execution",
        "candidate_checkpoint_ready": True,
        "model_outcome": "unconfirmed",
        "model_rerun_required": True,
        "recovery_mode": "resume_preserved_candidate",
    }
    assert failures[0]["retryable"] is True
    assert failures[0]["details"]["classification"]["model_rerun_required"] is True
    persisted = json.loads((runtime_dir / "state.json").read_text(encoding="utf-8"))
    assert persisted["status"] == "failed"
    assert persisted["recovery"]["changed_paths"] == ["candidate.py"]


def test_incomplete_orphan_replays_a_locally_persisted_platform_failure(
    tmp_path: Path,
) -> None:
    task_id = "task.failed-before-authoritative-report"
    runs_root = tmp_path / "runs"
    run_root = runs_root / task_id
    input_dir = run_root / "input"
    runtime_dir = run_root / "runtime"
    input_dir.mkdir(parents=True)
    runtime_dir.mkdir(parents=True)
    (input_dir / "assignment.json").write_text(
        json.dumps({"task_id": task_id}), encoding="utf-8"
    )
    classification = {
        "schema": "adaos.builder.failure_classification.v1",
        "failure_class": "platform_failure",
        "owner": "platform",
        "stage": "model_execution",
        "candidate_checkpoint_ready": False,
        "model_rerun_required": True,
        "recovery_mode": "new_builder_decision",
    }
    (runtime_dir / "state.json").write_text(
        json.dumps(
            {
                "schema": "adaos.skill_factory.local_run.v1",
                "status": "failed",
                "stage": "model_execution",
                "error": "SDK snapshot timed out",
                "classification": classification,
                "checkpoint": None,
            }
        ),
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=runs_root,
    )
    failures: list[dict] = []
    worker.factory = SimpleNamespace(
        fail_task=lambda value: failures.append(dict(value)) or dict(value)
    )

    result = worker.fail_orphaned_incomplete_run(task_id)

    assert result["interrupted"] is True
    assert result["replayed"] is True
    assert result["classification"] == classification
    assert failures == [
        {
            "task_id": task_id,
            "node_id": worker.node_id,
            "message": "SDK snapshot timed out",
            "stage": "model_execution",
            "retryable": True,
            "failure_class": "platform_failure",
            "details": {
                "classification": classification,
                "checkpoint": None,
                "replayed_from_local_terminal_state": True,
            },
        }
    ]


def test_return_to_prototype_uses_snapshot_but_cannot_modify_automation_skill(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _scenario(dev_scenarios, "recipe_book")
    _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    snapshot = (
        state_dir
        / "builder"
        / "workflow_snapshots"
        / "scenario"
        / "recipe_book"
        / "automation"
    )
    snapshot.mkdir(parents=True)
    (snapshot / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"application": {}}}),
        encoding="utf-8",
    )
    (snapshot / "snapshot.json").write_text(
        json.dumps({"task_id": "task.previous"}), encoding="utf-8"
    )
    factory = SkillFactoryService(state_dir=state_dir)
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {
                "companion_skill_ids": ["recipe_book_skill"],
                "workflow_transition": "return_to_prototype",
            },
            "repo": {
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"]
            },
        }
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        assert "returns the completed Automation result to Prototype" in prompt
        assert (
            workspace
            / "scenarios"
            / "recipe_book"
            / ".builder_previous_automation"
            / "webui.json"
        ).is_file()
        skill = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        skill.write_text(
            skill.read_text(encoding="utf-8") + "\n# forbidden change\n",
            encoding="utf-8",
        )
        return CodexRunResult(returncode=0)

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=0,
    )

    result = worker.run_once()

    assert result["ok"] is False
    assert "may not modify the frozen Automation implementation" in result["error"]
    assert "forbidden change" not in (
        dev_skills / "recipe_book_skill" / "handlers" / "main.py"
    ).read_text(encoding="utf-8")


def test_automation_cannot_modify_current_publication_baseline(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "scenario", "id": "recipe_book"},
        "forge": {
            "sparse_paths": [
                "scenarios/recipe_book/",
                "skills/recipe_book_skill/",
            ]
        },
        "realize_request": {
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
        },
    }

    with pytest.raises(ValueError, match="current Publication baseline"):
        worker._validate_changed_paths(
            assignment,
            ["scenarios/recipe_book/.builder_current_publication/webui.json"],
        )


@pytest.mark.parametrize(
    "path,reason",
    [
        (
            "scenarios/recipe_book/.builder_previous_automation/webui.json",
            "previous Automation baseline",
        ),
        ("scenarios/recipe_book/ui_revisions/071.json", "accepted Prototype evidence"),
    ],
)
def test_automation_cannot_rewrite_retained_evidence(tmp_path, path, reason):
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "scenario", "id": "recipe_book"},
        "forge": {"sparse_paths": ["scenarios/recipe_book/"]},
        "realize_request": {"artifacts": {"prototype_acceptance": {"revision": "071"}}},
    }
    with pytest.raises(ValueError, match=reason):
        worker._validate_changed_paths(assignment, [path])


def test_validation_uses_candidate_not_historical_baseline(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    _core_created_skill_fixture(repo, workspace / "skills", "demo")
    for folder in (
        ".builder_current_publication",
        ".builder_previous_automation",
        "ui_revisions",
    ):
        archived = workspace / "scenarios" / "demo" / folder
        archived.mkdir(parents=True)
        (archived / "webui.json").write_text(
            '{"invalid_old_abi": true}', encoding="utf-8"
        )
        (archived / "legacy.py").write_text("invalid old python !!", encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
    }
    report = worker._validate_workspace(assignment, workspace)
    assert report["ok"], report["errors"]
    current = workspace / "skills" / "demo" / "handlers" / "broken.py"
    current.write_text("invalid candidate python !!", encoding="utf-8")
    rejected = worker._validate_workspace(assignment, workspace)
    assert not rejected["ok"]
    assert any("broken.py" in error for error in rejected["errors"])


def test_worker_rejects_unreachable_form_success_action_before_browser(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    _core_created_skill_fixture(repo, workspace / "skills", "demo")
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    form = {
        "id": "editor",
        "type": "ui.form",
        "inputs": {"fields": [], "buttons": [{"id": "delete"}]},
        "actions": [
            {
                "id": "delete",
                "on": "submit",
                "type": "callSkill",
                "target": "demo.remove",
            },
            {
                "id": "clear",
                "on": "submit",
                "type": "updateState",
                "params": {"selected": ""},
            },
        ],
    }
    document = {"widgets": [form]}
    path = scenario / "webui.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    history = scenario / ".builder_previous_automation"
    history.mkdir()
    (history / "webui.json").write_text(json.dumps(document), encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
    }
    rejected = worker._validate_workspace(assignment, workspace)
    assert not rejected["ok"]
    assert (
        sum(
            "webui.form.submit_action_unreachable" in error
            for error in rejected["errors"]
        )
        == 1
    )
    form["actions"][1]["id"] = "delete"
    path.write_text(json.dumps(document), encoding="utf-8")
    accepted = worker._validate_workspace(assignment, workspace)
    assert accepted["ok"], accepted["errors"]
    assert any(
        check["kind"] == "webui.form_action_bindings.strict" and check["ok"]
        for check in accepted["checks"]
    )
    # A syntactically valid JSON scenario must not advance to a Trial with
    # unresolved form references, even when its form commands are reachable.
    form["actions"][0]["params"] = {"period": "$form.period"}
    path.write_text(json.dumps(document), encoding="utf-8")
    invalid = worker._validate_workspace(assignment, workspace)
    assert not invalid["ok"]
    assert any("webui.action.form_context_reference" in error for error in invalid["errors"])
    assert any(check["kind"] == "webui.action_references.strict" and not check["ok"]
               for check in invalid["checks"])
    form["actions"][0]["params"] = {"period": "$event.values.period"}
    path.write_text(json.dumps(document), encoding="utf-8")
    valid = worker._validate_workspace(assignment, workspace)
    assert valid["ok"], valid["errors"]


def test_automation_rejects_prototype_fixtures_but_allows_dry_run_reads(
    tmp_path: Path,
) -> None:
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenario = _scenario(workspace / "scenarios", "applications")
    webui_path = scenario / "webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "initialState": {"prototypeFixtures": {"applications": []}},
                        "widgets": [
                            {
                                "id": "applications",
                                "type": "ui.list",
                                "dataSource": {
                                    "kind": "mcp",
                                    "toolId": "applications.list",
                                    "dryRun": True,
                                    "prototypeFixture": "$state.prototypeFixtures.applications",
                                },
                            }
                        ],
                    }
                }
            }
        },
    }
    webui_path.write_text(json.dumps(document), encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    worker._validate_automation_webui_authority(workspace, checks, errors)

    assert checks == [
        {
            "kind": "webui.automation.authoritative_sources",
            "path": "scenarios/applications/webui.json",
            "ok": False,
            "issues": [
                {
                    "code": "webui.automation.prototype_fixtures",
                    "pointer": "/ui/application/desktop/pageSchema/initialState/prototypeFixtures",
                },
                {
                    "code": "webui.automation.prototype_fixture",
                    "pointer": "/ui/application/desktop/pageSchema/widgets/0/dataSource/prototypeFixture",
                },
            ],
        }
    ]
    assert len(errors) == 2

    document["ui"]["application"]["desktop"]["pageSchema"].pop("initialState")
    source = document["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0][
        "dataSource"
    ]
    source.pop("prototypeFixture")
    webui_path.write_text(json.dumps(document), encoding="utf-8")
    checks = []
    errors = []

    worker._validate_automation_webui_authority(workspace, checks, errors)

    assert errors == []
    assert checks[0]["ok"] is True


def test_automation_rejects_unpublished_root_mcp_result_path(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenario = _scenario(workspace / "scenarios", "users_access")
    webui_path = scenario / "webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "widgets": [
                            {
                                "id": "people",
                                "type": "ui.list",
                                "dataSource": {
                                    "kind": "mcp",
                                    "toolId": "users_access.summary",
                                    "arguments": {"sections": ["people"]},
                                    "resultPath": "result.people",
                                },
                            }
                        ]
                    }
                }
            }
        },
    }
    webui_path.write_text(json.dumps(document), encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    worker._validate_automation_webui_authority(workspace, checks, errors)

    assert checks[0]["issues"] == [
        {
            "code": "webui.automation.mcp_result_path_unknown",
            "pointer": "/ui/application/desktop/pageSchema/widgets/0/dataSource/resultPath",
            "tool_id": "users_access.summary",
            "actual": "result.people",
            "expected": ["response.result.users_access.people"],
        }
    ]
    assert "result.people" in errors[0]

    document["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["dataSource"][
        "resultPath"
    ] = "response.result.users_access.people"
    webui_path.write_text(json.dumps(document), encoding="utf-8")
    checks = []
    errors = []

    worker._validate_automation_webui_authority(workspace, checks, errors)

    assert errors == []
    assert checks[0]["ok"] is True


def test_automation_aggregates_root_mcp_input_contract_drift(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenario = _scenario(workspace / "scenarios", "applications")
    webui_path = scenario / "webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "widgets": [
                            {
                                "id": "application",
                                "type": "item.details",
                                "dataSource": {
                                    "kind": "mcp",
                                    "toolId": "applications.show",
                                    "arguments": {
                                        "unexpected": True,
                                    },
                                    "resultPath": "response.result.application",
                                },
                            },
                            {
                                "id": "apply",
                                "type": "ui.actions",
                                "actions": [
                                    {
                                        "type": "callMcp",
                                        "target": "applications.apply",
                                        "idempotencyKey": "auto",
                                        "params": {
                                            "operation_id": "$state.operationId",
                                            "unexpected": True,
                                        },
                                    },
                                    {
                                        "type": "callMcp",
                                        "target": "applications.not_published",
                                        "params": {},
                                    },
                                ],
                            },
                        ]
                    }
                }
            }
        },
    }
    webui_path.write_text(json.dumps(document), encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict[str, Any]] = []
    errors: list[str] = []

    worker._validate_automation_webui_authority(workspace, checks, errors)

    assert checks[0]["issues"] == [
        {
            "code": "webui.automation.mcp_input_required_missing",
            "pointer": "/ui/application/desktop/pageSchema/widgets/0/dataSource/arguments",
            "tool_id": "applications.show",
            "missing": ["application_id"],
        },
        {
            "code": "webui.automation.mcp_input_unknown",
            "pointer": "/ui/application/desktop/pageSchema/widgets/0/dataSource/arguments",
            "tool_id": "applications.show",
            "unknown": ["unexpected"],
        },
        {
            "code": "webui.automation.mcp_input_required_missing",
            "pointer": "/ui/application/desktop/pageSchema/widgets/1/actions/0/params",
            "tool_id": "applications.apply",
            "missing": ["plan_digest"],
        },
        {
            "code": "webui.automation.mcp_input_unknown",
            "pointer": "/ui/application/desktop/pageSchema/widgets/1/actions/0/params",
            "tool_id": "applications.apply",
            "unknown": ["unexpected"],
        },
        {
            "code": "webui.automation.mcp_tool_unknown",
            "pointer": "/ui/application/desktop/pageSchema/widgets/1/actions/1",
            "tool_id": "applications.not_published",
        },
    ]
    assert len(errors) == 5
    assert "requires ['application_id']" in errors[0]
    assert "rejects undeclared inputs ['unexpected']" in errors[1]
    assert "not published by the local Root MCP registry" in errors[-1]

    source = document["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0][
        "dataSource"
    ]
    source["arguments"] = {"application_id": "$state.applicationId"}
    actions = document["ui"]["application"]["desktop"]["pageSchema"]["widgets"][1][
        "actions"
    ]
    actions[0]["params"] = {
        "operation_id": "$state.operationId",
        "plan_digest": "$state.planDigest",
    }
    actions.pop()
    webui_path.write_text(json.dumps(document), encoding="utf-8")
    checks = []
    errors = []

    worker._validate_automation_webui_authority(workspace, checks, errors)

    assert errors == []
    assert checks[0]["ok"] is True


def test_worker_rejects_webui_capability_drift_before_browser(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "desktop"
    scenario.mkdir(parents=True)
    document = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": "desktop",
                        "layout": {
                            "version": 2,
                            "pattern": "dashboard",
                            "density": "comfortable",
                            "contentWidth": "fluid",
                            "scroll": "page",
                            "interaction": {
                                "selection": "single",
                                "rowActivation": "select",
                                "filters": "inline",
                                "actions": "adaptive",
                            },
                            "regions": [
                                {
                                    "id": "main",
                                    "role": "main",
                                    "priority": 100,
                                    "scroll": "page",
                                    "presentation": {
                                        "wide": "pane",
                                        "compact": "stack",
                                    },
                                }
                            ],
                        },
                        "widgets": [
                            {
                                "id": "desktop-widgets",
                                "type": "desktop.widgets",
                                "area": "main",
                                "dataSource": {
                                    "kind": "skill",
                                    "name": "desktop.list_widgets",
                                },
                            }
                        ],
                    }
                }
            }
        },
    }
    path = scenario / "webui.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    (scenario / "scenario.yaml").write_text(
        yaml.safe_dump(
            {
                "id": "desktop",
                "version": "0.1.0",
                "description": "Desktop scenario",
                "depends": [],
                "ui": {"manifest": "webui.json"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "scenario", "id": "desktop"},
        "forge": {"sparse_paths": ["scenarios/desktop/"]},
    }

    rejected = worker._validate_workspace(assignment, workspace)

    assert not rejected["ok"]
    assert any(
        "ui.desktop_widgets.source_invalid" in error for error in rejected["errors"]
    )
    check = next(
        item for item in rejected["checks"] if item["kind"] == "ui.capability_catalog"
    )
    assert check["ok"] is False

    document["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0][
        "dataSource"
    ] = {"kind": "y", "transform": "desktop.widgets"}
    path.write_text(json.dumps(document), encoding="utf-8")
    accepted = worker._validate_workspace(assignment, workspace)

    assert accepted["ok"], accepted["errors"]
    assert any(
        item["kind"] == "ui.capability_catalog" and item["ok"]
        for item in accepted["checks"]
    )


def test_surgical_repair_enforces_exact_files_and_observes_file_target(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "forge": {"sparse_paths": ["skills/demo_metrics_skill/"]},
        "constraints": {
            "repair_profile": "surgical_ui",
            "exact_changed_paths": [
                "skills/demo_metrics_skill/webui.json",
                "skills/demo_metrics_skill/tests/test_resource_workbench.py",
            ],
            "max_changed_files": 2,
        },
        "realize_request": {"artifacts": {}},
    }

    worker._validate_changed_paths(
        assignment,
        ["skills/demo_metrics_skill/webui.json"],
    )
    with pytest.raises(ValueError, match="outside the exact repair files"):
        worker._validate_changed_paths(
            assignment,
            ["skills/demo_metrics_skill/handlers/main.py"],
        )
    assignment["constraints"]["exact_changed_paths"].append(
        "skills/demo_metrics_skill/README.md"
    )
    changed = [
        "skills/demo_metrics_skill/webui.json",
        "skills/demo_metrics_skill/tests/test_resource_workbench.py",
        "skills/demo_metrics_skill/README.md",
    ]
    worker._validate_changed_paths(assignment, changed)
    assert worker_module._changed_file_target_observation(
        assignment,
        changed,
    ) == {
        "id": "changed_file_optimization_target",
        "status": "exceeded",
        "policy": "advisory_optimization_target",
        "target": 2,
        "observed": 3,
        "overrun": 1,
    }


@pytest.mark.parametrize(
    "repair_profile",
    ["surgical_ui", "resource_crud", "subnet_data_integration", "project_batch"],
)
def test_bounded_repair_prompt_requires_targeted_reads(
    tmp_path: Path,
    repair_profile: str,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)
    assignment = {
        "task_id": "task.surgical-prompt",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": repair_profile,
            "minimal_diff": True,
        },
        "mcp": {
            "scope": ["run_staging_validation"],
            "root_mcp": {
                "url": "https://ru.api.inimatic.com/v1/root/mcp",
                "required": True,
                "bound_target_id": "hub:sn_demo",
                "enabled_tools": ["get_managed_target"],
            },
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "repair_hints": {
                    "target_files": ["skills/demo/webui.json"],
                    "target_refs": ["summary.buttons"],
                    "acceptance_checks": ["focused UI assertion passes"],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")

    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    assert "not Codex skill authoring" in prompt
    assert "Do not load generic skill-creator instructions" in prompt
    assert "`rg -n --max-count 12`" in prompt
    assert "at most 120 lines and 8192 bytes" in prompt
    assert "Never use `rg -A`, `rg -B`, or `rg -C`" in prompt
    assert "at most 400 source lines before the first edit" in prompt
    assert "trusted worker reruns" in prompt
    if repair_profile == "project_batch":
        assert "Implement all approved package issues through their normal entry points" in prompt
        assert "pending independent checks" in prompt
        assert "Implement only the scoped resource/data change" not in prompt
    webui_rule = next(item for item in packet["prompt_rule_capsules"]
                      if item["id"] == "adaos.skill.webui_tool_contract.v2")
    # Bounded prompts keep an accent and an exact digest-bound rule reference;
    # the full selected contract lives in packet.json instead of being copied.
    rules = "\n".join(webui_rule["rules"])
    assert webui_rule["id"] in prompt
    assert "same-skill WebUI `callSkill`" in rules
    assert (
        "reconcile the exact name across `webui.json`, `skill.yaml` `tools`" in rules
    )
    assert "`exports.tools`" in rules
    assert "every textual `Get-Content`" in prompt
    assert "`-Encoding UTF8`" in prompt
    capsule_ids = [item["id"] for item in packet["prompt_rule_capsules"]]
    assert capsule_ids[:3] == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.skill.webui_tool_contract.v2",
    ]
    if repair_profile == "resource_crud":
        assert "adaos.skill.resource_storage.v1" in capsule_ids
    assert all(
        str(item["registry_digest"]).startswith("sha256:")
        and str(item["context_ref"]).startswith("ctxcap.")
        and str(item["context_digest"]).startswith("sha256:")
        for item in packet["prompt_rule_capsules"]
    )
    contexts = worker_module.ContextControlService(state_dir=tmp_path / "state")
    assert (
        contexts.list_capsules(
            subject_ref="prompt-rule:adaos.skill.webui_tool_contract.v2",
            limit=1,
        )[0]["capsule_id"]
        == packet["prompt_rule_capsules"][2]["context_ref"]
    )
    assert "Task-scoped Root MCP route" in prompt
    assert "hub:sn_demo" in prompt
    assert "Never substitute a skill, scenario, project, or component ID" in prompt
    assert "MCP resources or resource templates" in prompt
    assert "shell, HTTP client, or bearer-token environment expansion" in prompt
    expected_title = (
        "AdaOS bounded surgical UI repair"
        if repair_profile == "surgical_ui"
        else "AdaOS bounded Dev Ticket repair"
    )
    assert expected_title in prompt


def test_prompt_rule_capsules_are_selected_from_task_facets() -> None:
    capsules = worker_module._selected_prompt_rule_capsules(
        target_type="skill",
        repair_hints={
            "profile": "resource_crud",
            "target_files": ["skills/demo/handlers/main.py"],
            "target_refs": ["receiver:subscription.changed"],
            "acceptance_checks": ["Localized voice Pending Action is observable."],
            "prompt_facts": {
                "concepts": ["crud", "ui"],
                "surface_kinds": ["conversation"],
                "operation_kinds": ["subscribe"],
                "data_planes": ["conversation", "resource_provider"],
                "effects": [],
                "requires_i18n": True,
                "requires_conversation": True,
            },
        },
        context_packet={},
    )

    assert [item["id"] for item in capsules] == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.skill.webui_tool_contract.v2",
        "adaos.ui.declarative_state.v1",
        "adaos.ui.interaction_resources.v1",
        "adaos.skill.human_decision.v1",
        "adaos.skill.data_route_receiver.v1",
        "adaos.skill.receiver_snapshot.v1",
        "adaos.skill.resource_storage.v1",
        "adaos.skill.conversation_i18n.v1",
    ]


def test_accepted_prototype_qualification_routes_scenario_capsules() -> None:
    context_packet = {
        "artifacts": {
            "prototype": {
                "acceptance": {
                    "decision": "accepted",
                    "deterministic_evaluation": {
                        "input_attribution": {
                            "domain_packs": [
                                {"pack_id": "applications.compatibility.v1"}
                            ]
                        }
                    },
                    "qualification": {
                        "surface_kind": "board",
                        "concepts": [
                            "kanban_board",
                            "drag_drop",
                            "resource_query",
                            "resource_crud",
                        ],
                        "requirements": {
                            "operation_kinds": ["create", "update", "delete"]
                        },
                    },
                }
            }
        }
    }

    prompt_facts = worker_module._prototype_prompt_facts(context_packet)
    capsules = worker_module._selected_prompt_rule_capsules(
        target_type="scenario",
        repair_hints={"prompt_facts": prompt_facts},
        context_packet=context_packet,
    )

    assert prompt_facts["surface_kinds"] == ["board"]
    assert prompt_facts["data_planes"] == ["resource_provider"]
    assert prompt_facts["operation_kinds"] == ["create", "update", "delete"]
    assert prompt_facts["domain_packs"] == ["applications.compatibility.v1"]
    ids = [item["id"] for item in capsules]
    assert "adaos.skill.sdk_boundary.v1" in ids
    assert "adaos.skill.webui_tool_contract.v2" in ids
    assert "adaos.ui.declarative_state.v1" in ids
    assert "adaos.ui.interaction_resources.v1" in ids
    assert "adaos.skill.resource_storage.v1" in ids


def test_worker_records_codex_development_feedback_as_workspace_resource(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    assignment = {
        "task_id": "task.feedback",
        "target": {"type": "skill", "id": "demo"},
        "realize_request": {
            "links": {
                "automation_session_id": "automation.skill.demo",
                "builder_repair_id": "repair.demo",
                "development_ticket_id": "dticket.demo",
                "development_ticket_project_ref": "project:demo_project",
                "development_ticket_component_ref": "modal:demo",
            },
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "ticket_id": "dticket.demo",
                    }
                ),
                "repair_hints": {"target_refs": ["modal:demo"]},
            },
        },
    }

    feedback_item = {
        "category": "inefficient_contract",
        "summary": "The SDK requires a full snapshot for a narrow refresh.",
        "blocking": False,
        "confidence": 0.9,
        "impact": ["efficiency"],
        "target_refs": ["sdk:resources.query"],
        "details": "The bounded filter cannot be expressed.",
        "recommendation": "Add a typed projection filter.",
        "evidence_refs": [{"type": "file", "ref": "skills/demo/webui.json"}],
        "application_trace": {
            "schema": "adaos.development.application_trace.v1",
            "contract_ref": "sdk:resources.query",
            "operation_id": "resources.query",
            "input_summary": "One redacted metric filter.",
            "expected_behavior": "Return one bounded metric projection.",
            "observed_behavior": "Returned the full snapshot.",
            "validation_result": "failed",
            "user_response": "",
            "trace_refs": [{"type": "trace", "ref": "trace:resources.query.demo"}],
        },
    }
    records = worker._record_codex_development_feedback(assignment, [feedback_item])
    repeated = worker._record_codex_development_feedback(assignment, [feedback_item])
    second_assignment = copy.deepcopy(assignment)
    second_assignment["task_id"] = "task.feedback.second"
    recurring = worker._record_codex_development_feedback(
        second_assignment,
        [feedback_item],
    )

    assert repeated[0]["feedback_id"] == records[0]["feedback_id"]
    assert repeated[0]["occurrence_count"] == 1
    assert recurring[0]["feedback_id"] == records[0]["feedback_id"]
    assert recurring[0]["occurrence_count"] == 2
    assert set(records[0]["target_refs"]) == {
        "skill:demo",
        "modal:demo",
        "project:demo_project",
        "sdk:resources.query",
    }
    assert {item["type"] for item in records[0]["relation_refs"]} == {
        "skill_factory_task",
        "development_ticket",
        "builder_session",
        "builder_repair",
    }
    trace = records[0]["classification"]["application_trace"]
    assert trace["contract_ref"] == "sdk:resources.query"
    assert trace["operation_id"] == "resources.query"
    assert any(
        item.get("ref") == "trace:resources.query.demo"
        for item in records[0]["evidence_refs"]
    )


def test_functional_beta_capability_gap_is_promoted_before_being_deferred(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    assignment = {
        "task_id": "task.functional-beta-gap",
        "target": {"type": "scenario", "id": "automation_manager"},
        "realize_request": {
            "links": {"automation_session_id": "automation.manager"},
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "policy": {
                            "functional_beta_deferred_capabilities": {
                                "allowed": True,
                            }
                        },
                    }
                )
            },
        },
    }
    feedback_item = {
        "category": "missing_capability",
        "summary": "Production inventory mutations are not available.",
        "blocking": True,
        "confidence": 0.98,
        "impact": ["correctness", "reliability"],
        "target_refs": ["sdk:adaos.sdk.automation.inventory"],
        "details": "The production provider returns a typed unavailable blocker.",
        "recommendation": "Add governed host and pod mutation contracts.",
        "evidence_refs": [{"type": "file", "ref": "skills/manager/provider.py"}],
    }

    records = worker._record_codex_development_feedback(
        assignment,
        [feedback_item],
    )

    assert records[0]["status"] == "promoted"
    assert records[0]["ticket_refs"]
    assert records[0]["classification"]["deferred_for_stage"] == "functional_beta"
    assert records[0]["classification"]["blocking_for_stage"] == "production"
    assert (
        worker_module._unresolved_blocking_feedback(
            assignment,
            [feedback_item],
            records,
        )
        == []
    )
    from adaos.services.development_tickets import DevelopmentTicketService

    tickets = DevelopmentTicketService(state_dir=tmp_path / "state").list_tickets()
    promoted = next(
        item for item in tickets if item["ticket_id"] == records[0]["ticket_refs"][0]
    )
    assert promoted["component_ref"] == "core:sdk.automation"


def test_functional_beta_gap_without_durable_promotion_remains_blocking() -> None:
    assignment = {
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "policy": {
                            "functional_beta_deferred_capabilities": {
                                "allowed": True,
                            }
                        }
                    }
                )
            }
        }
    }
    item = {
        "category": "missing_capability",
        "blocking": True,
        "confidence": 0.99,
        "impact": ["correctness"],
        "target_refs": ["sdk:adaos.sdk.automation.inventory"],
        "recommendation": "Add the contract.",
    }

    assert worker_module._unresolved_blocking_feedback(
        assignment,
        [item],
        [{"feedback_id": "devfeedback.unpromoted", "status": "accepted"}],
    ) == [{"feedback_id": "devfeedback.unpromoted", "status": "accepted"}]


def test_worker_records_exhausted_public_contract_validation_feedback(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    assignment = {
        "task_id": "task.validation-one",
        "target": {"type": "skill", "id": "demo"},
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "ticket_id": "dticket.demo",
                    }
                ),
                "repair_hints": {"target_refs": ["project:demo_project", "modal:demo"]},
            }
        },
    }
    report = {
        "ok": False,
        "status": "failed",
        "checks": [],
        "errors": [
            "skills/demo/skill.yaml: webui.action.skill_tool_unknown: "
            "tool 'refresh_metrics' is not declared (webui.json)",
            "skills/demo/tests/test_other.py: assertion failed",
        ],
    }

    first = worker._record_validator_development_feedback(
        assignment,
        report,
        report_ref="skill_factory:task.validation-one:test_report",
    )
    replay = worker._record_validator_development_feedback(
        assignment,
        report,
        report_ref="skill_factory:task.validation-one:test_report",
    )
    second_assignment = copy.deepcopy(assignment)
    second_assignment["task_id"] = "task.validation-two"
    second = worker._record_validator_development_feedback(
        second_assignment,
        report,
        report_ref="skill_factory:task.validation-two:test_report",
    )

    assert len(first) == len(replay) == len(second) == 1
    feedback = second[0]
    assert feedback["feedback_id"] == first[0]["feedback_id"]
    assert replay[0]["occurrence_count"] == 1
    assert feedback["occurrence_count"] == 2
    assert feedback["source"] == "validator"
    assert feedback["category"] == "validation_gap"
    assert feedback["target_refs"] == [
        "skill:demo",
        "project:demo_project",
        "modal:demo",
        "sdk:skill.webui_tool_contract",
    ]
    classification = feedback["classification"]
    assert classification["public_contract_ref"] == "sdk:skill.webui_tool_contract"
    assert classification["operation_ids"] == ["refresh_metrics"]
    assert classification["error_codes"] == ["webui.action.skill_tool_unknown"]
    assert classification["validation_result"] == "failed"
    assert {item["id"] for item in feedback["relation_refs"]} == {
        "task.validation-one",
        "task.validation-two",
        "dticket.demo",
    }


@pytest.mark.parametrize("during_repair", [False, True])
@pytest.mark.parametrize("user_decision", [False, True])
def test_worker_retains_blocking_feedback_without_validating_or_applying(
    tmp_path, monkeypatch, during_repair, user_decision
):
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev/skills"
    _core_created_skill_fixture(repo_root, dev_skills, "blocked_example")
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "skill", "id": "blocked_example"},
            "artifacts": {
                "implementation_brief": "Use a supported permission boundary."
            },
            "repo": {"sparse_paths": ["skills/blocked_example/"]},
        }
    )
    envelope = {
        "schema": "adaos.development_feedback_output.v1",
        "items": [
            {
                "category": "ambiguous_contract",
                "summary": "Caller identity contract is unavailable",
                "blocking": True,
                "confidence": 0.9,
                "impact": ["comprehension"],
                "target_refs": ["sdk:identity"],
                "details": "No caller authority was admitted.",
                "recommendation": "Disclose the supported identity contract.",
                "evidence_refs": [],
            }
        ],
    }
    model_calls = []

    def execute(**kwargs):
        model_calls.append(kwargs["prompt"])
        if user_decision:
            from adaos.domain.automation_outcome import outcome_message

            final_message = outcome_message(
                json.dumps(
                    {
                        "status": "needs_input",
                        "report": "An ownership decision is pending.",
                        "questions": [
                            {
                                "id": "ownership",
                                "question": "Shared or personal?",
                                "reason": "The requested scope is undecided.",
                                "options": [],
                            }
                        ],
                    }
                )
            )
        else:
            final_message = (
                "```adaos-development-feedback\n" + json.dumps(envelope) + "\n```"
            )
        return CodexRunResult(
            returncode=0,
            final_message=(
                "Initial implementation"
                if during_repair and len(model_calls) == 1
                else final_message
            ),
        )

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=tmp_path / "dev/scenarios",
        runs_root=tmp_path / "runs",
        executor=execute,
        max_repair_attempts=1,
    )
    validations = []

    def validate(*args):
        validations.append(True)
        if not during_repair or len(validations) > 1:
            pytest.fail("must not validate an unresolved blocker")
        return {
            "ok": False,
            "status": "failed",
            "checks": [],
            "errors": ["Repair the binding"],
        }

    monkeypatch.setattr(worker, "_validate_workspace", validate)
    monkeypatch.setattr(
        worker,
        "_sync_artifacts",
        lambda *args: pytest.fail("must not activate blocked source"),
    )
    result = worker.run_once()
    assert result["ok"] is False
    failure = factory.read_task(submitted["task"]["task_id"])["failure_history"][-1]
    assert failure["stage"] == "development_feedback"
    assert failure["failure_class"] == (
        "user_input_required" if user_decision else "capability_blocked"
    )
    if user_decision:
        assert failure["details"]["clarification_questions"][0]["id"] == "ownership"
    assert len(failure["details"]["development_feedback_refs"]) == 1
    assert len(model_calls) == (2 if during_repair else 1)
    if during_repair:
        assert (
            "candidate checks are diagnostic rather than acceptance" in model_calls[-1]
        )
        assert "trusted worker reruns authoritative checks" in model_calls[-1]


def test_worker_links_final_validator_feedback_to_failed_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    skill = _core_created_skill_fixture(repo_root, dev_skills, "feedback_demo")
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "skill", "id": "feedback_demo"},
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "ticket_id": "dticket.feedback-demo",
                    }
                )
            },
            "repo": {"sparse_paths": ["skills/feedback_demo/"]},
        }
    )

    def fake_codex(
        *,
        workspace: Path,
        prompt: str,
        output_dir: Path,  # noqa: ARG001
    ) -> CodexRunResult:
        handler = workspace / "skills" / "feedback_demo" / "handlers" / "main.py"
        handler.write_text(
            handler.read_text(encoding="utf-8") + "\n# candidate change\n",
            encoding="utf-8",
        )
        return CodexRunResult(returncode=0, final_message="Implemented the change.")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=0,
    )
    monkeypatch.setattr(
        worker,
        "_validate_workspace",
        lambda assignment, workspace: {
            "ok": False,
            "status": "failed",
            "checks": [],
            "errors": [
                "skills/feedback_demo/skill.yaml: data_routes.receiver_missing: "
                "stream route must reference an exact receiver "
                "(skill.yaml:data_routes[0].receiver)"
            ],
        },
    )

    result = worker.run_once()

    assert result["ok"] is False
    task = factory.read_task(submitted["task"]["task_id"])
    failure = task["failure_history"][-1]
    assert failure["failure_class"] == "validation_failed"
    assert failure["stage"] == "deterministic_validation"
    feedback_refs = failure["details"]["development_feedback_refs"]
    assert len(feedback_refs) == 1
    report = json.loads(
        (
            tmp_path
            / "runs"
            / submitted["task"]["task_id"]
            / "output"
            / "test_report.json"
        ).read_text(encoding="utf-8")
    )
    assert report["development_feedback_refs"] == feedback_refs
    from adaos.services.development_feedback import DevelopmentFeedbackService

    feedback = DevelopmentFeedbackService(state_dir=state_dir).get(feedback_refs[0])
    assert feedback is not None
    assert feedback["classification"]["public_contract_ref"] == "sdk:skill.data_routes"
    assert feedback["ticket_refs"] == []
    assert (skill / "handlers" / "main.py").read_text(encoding="utf-8").find(
        "candidate change"
    ) == -1


def test_prompt_rule_capsules_select_async_llm_and_member_contracts() -> None:
    capsules = worker_module._selected_prompt_rule_capsules(
        target_type="skill",
        repair_hints={
            "profile": "subnet_data_integration",
            "target_files": ["skills/demo/handlers/main.py"],
            "target_refs": ["subnet member status", "response_job"],
            "acceptance_checks": ["Root accounts model call tokens"],
            "prompt_facts": {
                "concepts": ["subnet"],
                "surface_kinds": ["background"],
                "operation_kinds": ["command"],
                "data_planes": ["subnet"],
                "effects": ["llm"],
            },
        },
        context_packet={},
    )

    ids = [item["id"] for item in capsules]
    assert "adaos.skill.async_llm_job.v1" in ids
    assert "adaos.skill.member_subnet.v1" in ids


def test_repair_contract_closure_rejects_partial_exact_scope_before_prompt() -> None:
    closure = {
        "kind": "skill_public_tool_graph",
        "required_paths": [
            "skills/demo/skill.yaml",
            "skills/demo/handlers/main.py",
            "skills/demo/webui.json",
        ],
    }

    with pytest.raises(ValueError, match="do not close the public skill tool graph"):
        worker_module._validate_repair_contract_closure(
            {
                "target_files": [
                    "skills/demo/handlers/main.py",
                    "skills/demo/webui.json",
                ],
                "contract_closure": closure,
            },
            {
                "exact_changed_paths": [
                    "skills/demo/handlers/main.py",
                    "skills/demo/webui.json",
                ]
            },
        )

    worker_module._validate_repair_contract_closure(
        {
            "target_files": closure["required_paths"],
            "contract_closure": closure,
        },
        {"exact_changed_paths": closure["required_paths"]},
    )


def test_unqualified_dev_ticket_uses_bounded_repair_prompt(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)
    assignment = {
        "task_id": "task.unqualified-ticket",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {"mode": "dev_ticket_repair", "minimal_diff": True},
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "ticket_id": "dticket.demo",
                        "summary": "Expose a small validation marker.",
                    }
                )
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    assert "AdaOS bounded Dev Ticket repair" in prompt
    assert "`rg -n --max-count 12`" in prompt
    assert "Inspect the complete targeted skill or scenario" not in prompt
    assert len(prompt.encode("utf-8")) < 12_000


def test_bounded_scenario_repair_exposes_previous_automation(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    previous = workspace / "scenarios" / "demo" / ".builder_previous_automation"
    previous.mkdir(parents=True)
    (previous / "snapshot.json").write_text(
        json.dumps({"task_id": "task.previous"}), encoding="utf-8"
    )
    assignment = {
        "task_id": "task.scenario-ticket",
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "project_batch",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": "adaos.dev_ticket.autonomous_repair_brief.v1",
                "repair_hints": {
                    "target_files": ["scenarios/demo/webui.json"],
                    "target_refs": ["widget:project_selector"],
                    "acceptance_checks": ["The retained selector is bound."],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")

    assert "## Previous Automation" in prompt
    assert ".builder_previous_automation" in prompt
    assert "Use it as implementation context, but never edit it." in prompt


def test_bounded_repair_prompt_omits_completed_builder_history(tmp_path: Path) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)
    brief = {
        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
        "ticket_id": "dticket.demo",
        "repair_id": "repair.current",
        "summary": "Expose note CRUD in semantic views.",
        "target": {"object_type": "skill", "object_id": "demo"},
        "evidence_refs": [
            {
                "type": "builder_automation",
                "id": "automation.previous",
                "status": "completed",
                "huge_history": "x" * 50_000,
            },
            {
                "type": "screenshot",
                "id": "artifact.failed",
                "status": "failed_acceptance",
            },
            {
                "type": "runtime_guard",
                "id": "semantic_authority_mismatch",
                "status": "failed",
            },
        ],
    }
    assignment = {
        "task_id": "task.compact-repair",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "resource_crud",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(brief),
                "repair_hints": {"target_files": ["skills/demo/webui.json"]},
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    assert "automation.previous" not in prompt
    assert "huge_history" not in prompt
    assert "artifact.failed" in prompt
    assert "semantic_authority_mismatch" in prompt
    assert len(prompt.encode("utf-8")) < 12_000
    assert "automation.previous" in packet["brief"]


def test_bounded_repair_prompt_includes_only_qualified_json_target_slices(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    skill = workspace / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "webui.json").write_text(
        json.dumps(
            {
                "registry": {
                    "modals": {
                        "metrics": {
                            "schema": {
                                "semantic": {
                                    "views": [
                                        {
                                            "id": "grid",
                                            "kind": "collection_grid",
                                            "title": "Metrics",
                                        },
                                        {
                                            "id": "chart",
                                            "kind": "metric_chart",
                                            "secret": "not selected",
                                        },
                                    ]
                                }
                            }
                        }
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    (skill / "handlers").mkdir()
    (skill / "handlers" / "main.py").write_text(
        'GRID_ID = "grid"\n',
        encoding="utf-8",
    )
    (skill / "tests").mkdir()
    (skill / "tests" / "test_webui.py").write_text(
        'def test_grid_id():\n    assert "grid" == "grid"\n',
        encoding="utf-8",
    )
    target_ref = "registry.modals.metrics.schema.semantic.views[id=grid]"
    moved_target_ref = "semantic.workspaces[0].widgets[id=grid]"
    assignment = {
        "task_id": "task.qualified-context",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "resource_crud",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "summary": "Add CRUD beside the grid.",
                    }
                ),
                "repair_hints": {
                    "target_files": [
                        "skills/demo/webui.json",
                        "skills/demo/handlers/main.py",
                        "skills/demo/tests/test_webui.py",
                    ],
                    "target_refs": [
                        target_ref,
                        moved_target_ref,
                        "registry.modals.missing",
                    ],
                },
                "iteration_instruction": "Keep the chart sibling unchanged.",
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    context = packet["repair_target_context"]
    assert context["resolved"][0]["target_ref"] == target_ref
    assert context["resolved"][0]["value"]["title"] == "Metrics"
    assert context["resolved"][0]["neighbor_values"] == [
        {"id": "chart", "kind": "metric_chart", "secret": "not selected"}
    ]
    assert context["resolved"][1]["target_ref"] == moved_target_ref
    assert context["resolved"][1]["resolved_by"] == "unique_id"
    assert context["resolved"][1]["resolved_path"].endswith("views[id=grid]")
    assert context["missing"] == ["registry.modals.missing"]
    assert {item["file"] for item in context["source_slices"]} == {
        "skills/demo/webui.json",
        "skills/demo/handlers/main.py",
        "skills/demo/tests/test_webui.py",
    }
    assert context["coverage"]["complete"] is True
    assert "collection_grid" in prompt
    assert "not selected" in prompt
    assert "edit directly and do not rediscover" in prompt
    assert "Qualified source slices cover every authorized file" in prompt
    assert "Locate one exact target ID" not in prompt
    assert "returning no more than" in prompt
    assert "Keep the chart sibling unchanged." in prompt


def test_bounded_repair_prompt_keeps_full_follow_up_only_in_packet(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    skill = workspace / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "webui.json").write_text(
        json.dumps({"widgets": [{"id": "usage", "title": "Usage"}]}),
        encoding="utf-8",
    )
    summary = "Show current quota usage."
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "ticket_id": "dticket.compact",
            "summary": summary,
        }
    )
    iteration = {
        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
        "ticket_id": "dticket.compact",
        "ticket_revision": 8,
        "summary": summary,
        "evidence_refs": [
            {"type": "trace", "path": "old-run/codex-live.jsonl", "status": "failed"}
        ],
        "repair_hints": {"change_summary": summary},
    }
    assignment = {
        "task_id": "task.compact-follow-up",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "resource_crud",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": brief,
                "iteration_instruction": json.dumps(iteration),
                "repair_hints": {
                    "change_summary": summary,
                    "target_files": ["skills/demo/webui.json"],
                    "target_refs": ["widget:usage"],
                    "acceptance_checks": [
                        f"User-visible acceptance: {summary}",
                        "Validate skill:demo.",
                    ],
                    "source_preconditions": [
                        {
                            "path": "skills/demo/webui.json",
                            "sha256": "sha256:source-only",
                        }
                    ],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    assert prompt.count(summary) == 1
    assert "old-run/codex-live.jsonl" not in prompt
    assert "sha256:source-only" not in prompt
    assert "No additional follow-up instruction" in prompt
    assert "Validate skill:demo." in prompt
    assert packet["iteration_instruction"] == json.dumps(iteration)
    assert packet["repair_hints"]["source_preconditions"]


def test_full_automation_prompt_does_not_duplicate_identical_iteration(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    (scenario / "scenario.yaml").write_text(
        "id: demo\nversion: 0.1.0\n", encoding="utf-8"
    )
    instruction = "Audit the current implementation against real data sources."
    assignment = {
        "task_id": "task.compact-iteration",
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": instruction,
                "iteration_instruction": instruction,
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")

    assert prompt.count(instruction) == 1
    assert "Same as the approved implementation brief above" in prompt


def test_context_projection_omits_whitespace_normalized_duplicate_intent() -> None:
    brief = "Validate the current source.\n\nDo not publish."
    projection = _context_packet_prompt_projection(
        {
            "schema": "adaos.builder.context_packet.v1",
            "change": {
                "change_id": "CH-current",
                "intent": "Validate the current source. Do not publish.",
                "issues": [],
            },
        },
        implementation_brief=brief,
    )

    assert projection["change"] == {
        "change_id": "CH-current",
        "issues": [],
        "acceptance_constraints": [],
        "reviews": [],
    }


def test_bounded_repair_resolves_semantic_refs_in_json_and_yaml(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    (scenario / "webui.json").write_text(
        json.dumps(
            {
                "widgets": [
                    {"id": "metrics-table", "title": "Metrics", "kind": "table"},
                    {"id": "metrics-chart", "title": "Trend", "kind": "chart"},
                ],
                "events": {"refresh": {"target": "demo_metrics.refresh"}},
            }
        ),
        encoding="utf-8",
    )
    (scenario / "scenario.yaml").write_text(
        "id: demo\ntitle: Demo Metrics\nversion: 0.1.0\n",
        encoding="utf-8",
    )
    (scenario / "handlers.py").write_text(
        'TARGET_WIDGET = "metrics-table"\n',
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.semantic-context",
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "surgical_ui",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Rename only the qualified targets.",
                "repair_hints": {
                    "target_files": [
                        "scenarios/demo/webui.json",
                        "scenarios/demo/scenario.yaml",
                        "scenarios/demo/handlers.py",
                    ],
                    "target_refs": [
                        "widget:metrics-table.title",
                        "event:refresh.target",
                        "scenario:demo.title",
                    ],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))
    context = packet["repair_target_context"]

    assert [item["value"] for item in context["resolved"]] == [
        "Metrics",
        "demo_metrics.refresh",
        "Demo Metrics",
    ]
    assert [item["resolved_by"] for item in context["resolved"]] == [
        "semantic_id",
        "semantic_key",
        "semantic_id",
    ]
    assert context["missing"] == []
    assert context["coverage"]["complete"] is True
    assert any(
        item["file"] == "scenarios/demo/webui.json" for item in context["source_slices"]
    )
    assert any(
        item["file"] == "scenarios/demo/scenario.yaml"
        for item in context["source_slices"]
    )
    assert any(
        item["file"] == "scenarios/demo/handlers.py"
        for item in context["source_slices"]
    )


def test_surgical_repair_preloads_quoted_json_literals_when_refs_are_semantic(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    skill = workspace / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "webui.json").write_text(
        json.dumps(
            {
                "views": [
                    {"id": "first", "title": "Metric notes"},
                    {"id": "second", "title": "Metric notes"},
                    {"id": "fixture", "title": "Metric notes - Builder E2E validation"},
                ]
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
            "summary": (
                "Rename only the two exact 'Metric notes' headings to "
                "'Notes for metrics'; keep 'Builder E2E validation' unchanged."
            ),
        }
    )
    assignment = {
        "task_id": "task.literal-context",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "surgical_ui",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": brief,
                "repair_hints": {
                    "target_files": ["skills/demo/webui.json"],
                    "target_refs": [
                        "view:demo.compat.notes",
                        "view:demo.semantic.notes",
                    ],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    context = packet["repair_target_context"]

    assert context["missing"] == ["view:demo.compat.notes", "view:demo.semantic.notes"]
    assert context["coverage"]["complete"] is True
    assert [item["anchor"] for item in context["source_slices"]] == [
        "Metric notes",
        "Metric notes",
        "Metric notes",
    ]
    assert any(
        "Builder E2E validation" in item["source"] for item in context["source_slices"]
    )
    assert "Apply the exact patch directly" in prompt
    assert "Locate one exact target ID" not in prompt


def test_file_repair_preloads_named_definitions_across_the_admitted_files(tmp_path, monkeypatch):
    from adaos.services import skill_factory_worker as factory

    worker = tmp_path / "worker.py"
    worker.write_text("def _run_job():\n" + "    pass\n" * 150
                      + "\ndef test_copy():\n    pass\n", encoding="utf-8")
    (tmp_path / "repository.py").write_text("class Library:\n    async def claim_job(self):\n        pass\n",
                                            encoding="utf-8")
    (tmp_path / "README.md").write_text("Python code uses .py and copies data from YAML.", encoding="utf-8")
    (tmp_path / "excluded.py").write_text("def _checkpoint():\n    pass\n", encoding="utf-8")
    files = ["worker.py", "README.md", "repository.py"]
    hints = {"target_files": files, "target_refs": [f"file:{path}" for path in files],
             "acceptance_checks": ["Resume worker._run_job and Library.claim_job after _checkpoint."]}
    monkeypatch.setattr(factory, "BOUNDED_REPAIR_TARGET_CONTEXT_BYTES", 520)
    result = factory._bounded_repair_target_context(tmp_path, hints)
    assert [(s["file"], s["symbol"]) for s in result["source_slices"]] == [
        ("worker.py", "_run_job"), ("repository.py", "claim_job")]
    assert all(s["line_end"] - s["line_start"] < 8 for s in result["source_slices"])
    assert result["bytes"] <= 520
    assert result["coverage"]["covered_files"] == ["repository.py", "worker.py"]
    assert not result["coverage"]["complete"]
    assert factory._brief_literal_anchors("Use the existing 'visible result' heading.") == ["visible result"]


def test_qualified_repair_resolves_exact_sdk_methods_from_acceptance():
    bundle = worker_module._implementation_sdk_contract_bundle()
    signatures = worker_module._named_sdk_signatures(bundle, [
        "Arm continuations.defer_current before effects, then continuations.complete.",
        "Use adaos.sdk.continuations.get(key).next_action. Ignore thirdparty.continuations.get and continuations.unknown.",
        "Replay continuations.complete once.",
    ])
    assert [s.split("(", 1)[0] for s in signatures] == [
        "adaos.sdk.continuations.defer_current", "adaos.sdk.continuations.complete", "adaos.sdk.continuations.get"]


def test_bounded_repair_preloads_python_symbol_and_local_helper(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    handlers = workspace / "skills" / "demo" / "handlers"
    handlers.mkdir(parents=True)
    (handlers / "main.py").write_text(
        "def _build_diagnostics():\n"
        "    return {'node': 'node-1'}\n\n"
        "def get_diagnostics():\n"
        "    return _build_diagnostics()\n\n"
        "def unrelated():\n"
        "    return 'large unrelated body'\n",
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.python-symbol-context",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {"mode": "dev_ticket_repair", "minimal_diff": True},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Add node identity to diagnostics.",
                "repair_hints": {
                    "target_files": ["skills/demo/handlers/main.py"],
                    "target_refs": ["skill:demo.get_diagnostics"],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))
    slices = packet["repair_target_context"]["source_slices"]

    assert [item["symbol"] for item in slices[:2]] == [
        "get_diagnostics",
        "_build_diagnostics",
    ]
    assert "return _build_diagnostics()" in slices[0]["source"]
    assert "node-1" in slices[1]["source"]
    assert all(item.get("symbol") != "unrelated" for item in slices)


def test_fully_qualified_surgical_ui_prompt_forbids_model_discovery(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    skill = workspace / "skills" / "demo"
    (skill / "handlers").mkdir(parents=True)
    (skill / "tests").mkdir()
    (skill / "webui.json").write_text(
        json.dumps({"buttons": [{"id": "open-workspace", "label": "Workspace"}]}),
        encoding="utf-8",
    )
    (skill / "handlers" / "main.py").write_text(
        'BUTTON = {"id": "open-workspace", "label": "Workspace"}\n',
        encoding="utf-8",
    )
    (skill / "tests" / "test_ui.py").write_text(
        'assert {"id": "open-workspace", "label": "Workspace"}\n',
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.fully-qualified-ui",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "repair_profile": "surgical_ui",
            "minimal_diff": True,
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "summary": "Rename Workspace to Data workspace.",
                    }
                ),
                "repair_hints": {
                    "target_files": [
                        "skills/demo/webui.json",
                        "skills/demo/handlers/main.py",
                        "skills/demo/tests/test_ui.py",
                    ],
                    "target_refs": ["buttons[id=open-workspace]"],
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    assert packet["repair_target_context"]["coverage"]["complete"] is True
    assert "Apply the exact patch directly in one file-change operation" in prompt
    assert "Do not repeat discovery" in prompt
    assert "one named focused hermetic check" in prompt
    assert "Locate one exact target ID" not in prompt


@pytest.mark.parametrize(
    ("indent", "separators", "newline", "trailing", "ensure_ascii"),
    [
        (2, None, "\n", "\n", False),
        (4, None, "\r\n", "\r\n", False),
        ("\t", None, "\n", "", True),
        (None, (",", ":"), "\n", "", False),
        (None, None, "\n", "\n", False),
    ],
)
def test_structured_edits_apply_with_exact_preconditions(
    tmp_path: Path,
    indent: int | str | None,
    separators: tuple[str, str] | None,
    newline: str,
    trailing: str,
    ensure_ascii: bool,
) -> None:
    workspace = tmp_path / "workspace"
    skill = workspace / "skills" / "demo"
    (skill / "handlers").mkdir(parents=True)
    manifest = {
        "title": "Metrics",
        "actions": [
            {"id": "refresh", "label": "Refresh"},
            {"id": "create", "label": "Create"},
        ],
        "locales": {"fr": "État"},
    }

    def render(document: dict) -> bytes:
        contents = json.dumps(
            document, ensure_ascii=ensure_ascii, indent=indent, separators=separators
        )
        return (contents.replace("\n", newline) + trailing).encode("utf-8")

    (skill / "webui.json").write_bytes(render(manifest))
    (skill / "handlers" / "main.py").write_text(
        'SUMMARY = "Technical status"\n',
        encoding="utf-8",
    )
    structured = {
        "schema": "adaos.builder.structured_edit_set.v1",
        "operations": [
            {
                "id": "rename",
                "op": "json_replace",
                "path": "skills/demo/webui.json",
                "pointer": "/title",
                "expected": "Metrics",
                "value": "Live metrics",
            },
            {
                "id": "move-create",
                "op": "json_move",
                "path": "skills/demo/webui.json",
                "from_pointer": "/actions/1",
                "pointer": "/actions/0",
                "expected": {"id": "create", "label": "Create"},
            },
            {
                "id": "plain-language",
                "op": "replace_text",
                "path": "skills/demo/handlers/main.py",
                "old": 'SUMMARY = "Technical status"',
                "new": 'SUMMARY = "Current usage"',
                "expected_count": 1,
            },
        ],
    }
    assignment = {
        "constraints": {
            "mode": "dev_ticket_repair",
            "exact_changed_paths": [
                "skills/demo/webui.json",
                "skills/demo/handlers/main.py",
            ],
            "max_changed_files": 2,
        },
        "realize_request": {
            "artifacts": {
                "repair_hints": {
                    "target_files": [
                        "skills/demo/webui.json",
                        "skills/demo/handlers/main.py",
                    ],
                    "structured_edits": structured,
                }
            }
        },
    }
    worker = object.__new__(LocalSkillFactoryWorker)

    receipt = worker._apply_structured_edits(assignment, workspace)

    manifest["title"] = "Live metrics"
    manifest["actions"].reverse()
    assert (skill / "webui.json").read_bytes() == render(manifest)
    assert 'SUMMARY = "Current usage"' in (skill / "handlers" / "main.py").read_text(
        encoding="utf-8"
    )
    assert receipt["strategy"] == "structured_edits"
    assert receipt["model_tokens"] == 0
    assert receipt["changed_files"] == [
        "skills/demo/handlers/main.py",
        "skills/demo/webui.json",
    ]

    with pytest.raises(ValueError, match="precondition failed"):
        worker._apply_structured_edits(assignment, workspace)


def test_structured_edits_delete_file_with_exact_digest(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / "skills" / "demo" / "tests" / "test_version.py"
    target.parent.mkdir(parents=True)
    target.write_text('assert VERSION == "1.2.3"\n', encoding="utf-8")
    expected_digest = "sha256:" + hashlib.sha256(target.read_bytes()).hexdigest()
    assignment = {
        "constraints": {
            "mode": "dev_ticket_repair",
            "exact_changed_paths": ["skills/demo/tests/test_version.py"],
            "max_changed_files": 1,
        },
        "realize_request": {
            "artifacts": {
                "repair_hints": {
                    "target_files": ["skills/demo/tests/test_version.py"],
                    "structured_edits": {
                        "schema": "adaos.builder.structured_edit_set.v1",
                        "operations": [
                            {
                                "id": "remove-version-pin",
                                "op": "delete_file",
                                "path": "skills/demo/tests/test_version.py",
                                "expected_digest": expected_digest,
                            }
                        ],
                    },
                }
            }
        },
    }
    worker = object.__new__(LocalSkillFactoryWorker)

    receipt = worker._apply_structured_edits(assignment, workspace)

    assert not target.exists()
    assert receipt["operations"][0]["after_digest"] is None


def test_structured_edits_refuse_delete_when_digest_changed(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    target = workspace / "skills" / "demo" / "tests" / "test_version.py"
    target.parent.mkdir(parents=True)
    target.write_text("changed\n", encoding="utf-8")
    assignment = {
        "constraints": {
            "mode": "dev_ticket_repair",
            "exact_changed_paths": ["skills/demo/tests/test_version.py"]
        },
        "realize_request": {
            "artifacts": {
                "repair_hints": {
                    "target_files": ["skills/demo/tests/test_version.py"],
                    "structured_edits": {
                        "schema": "adaos.builder.structured_edit_set.v1",
                        "operations": [
                            {
                                "op": "delete_file",
                                "path": "skills/demo/tests/test_version.py",
                                "expected_digest": "sha256:" + "0" * 64,
                            }
                        ],
                    }
                }
            }
        },
    }

    with pytest.raises(ValueError, match="delete_file precondition failed"):
        object.__new__(LocalSkillFactoryWorker)._apply_structured_edits(
            assignment, workspace
        )

    assert target.is_file()


def test_structured_edit_worker_never_calls_codex(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    skill = _core_created_skill_fixture(repo_root, dev_skills, "structured_demo")
    handler = skill / "handlers" / "main.py"
    old = "def lang_res() -> dict[str, str]:\n    return {}"
    assert old in handler.read_text(encoding="utf-8")
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "skill", "id": "structured_demo"},
            "artifacts": {
                "implementation_brief": "Use plain language in the skill response.",
                "execution_budget": {
                    "source": "test.zero_model",
                    "max_tokens": 1000,
                    "max_wall_seconds": 300,
                },
                "repair_hints": {
                    "profile": "surgical_ui",
                    "target_files": ["skills/structured_demo/handlers/main.py"],
                    "structured_edits": {
                        "schema": "adaos.builder.structured_edit_set.v1",
                        "operations": [
                            {
                                "id": "plain-language",
                                "op": "replace_text",
                                "path": "skills/structured_demo/handlers/main.py",
                                "old": old,
                                "new": (
                                    "def lang_res() -> dict[str, str]:\n"
                                    '    return {"status": "Current usage"}'
                                ),
                                "expected_count": 1,
                            }
                        ],
                    },
                },
            },
            "repo": {"sparse_paths": ["skills/structured_demo/"]},
            "constraints": {
                "mode": "dev_ticket_repair",
                "repair_profile": "surgical_ui",
                "exact_changed_paths": ["skills/structured_demo/handlers/main.py"],
                "max_changed_files": 1,
            },
        }
    )

    def forbidden_codex(**kwargs):  # noqa: ARG001
        raise AssertionError("Codex must not run for admitted structured edits")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
        executor=forbidden_codex,
    )

    result = worker.run_once()

    assert result["ok"] is True, result
    assert result["result"]["execution_strategy"] == "structured_edits"
    assert (
        result["result"]["provenance"]["structured_edit_receipt"]["model_tokens"] == 0
    )
    preflight = json.loads(
        (
            tmp_path
            / "runs"
            / submitted["task"]["task_id"]
            / "input"
            / "token_budget_preflight.json"
        ).read_text(encoding="utf-8")
    )
    assert preflight["status"] == "not_applicable"
    assert preflight["reason"] == "structured_edits_without_model"
    assert result["assignment"]["task_id"] == submitted["task"]["task_id"]
    assert "Current usage" in handler.read_text(encoding="utf-8")


def test_validation_only_worker_never_calls_codex_or_changes_source(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    skill = _core_created_skill_fixture(repo_root, dev_skills, "validated_demo")
    manifest = skill / "skill.yaml"
    before = manifest.read_bytes()
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "skill", "id": "validated_demo"},
            "artifacts": {
                "implementation_brief": "Validate the prepared source snapshot.",
                "execution_budget": {
                    "source": "test.validation_only",
                    "max_tokens": 1000,
                    "max_wall_seconds": 300,
                },
                "repair_hints": {
                    "profile": "surgical_data",
                    "validation_only": True,
                    "target_files": ["skills/validated_demo/skill.yaml"],
                    "source_preconditions": [
                        {
                            "path": "skills/validated_demo/skill.yaml",
                            "sha256": "sha256:" + hashlib.sha256(before).hexdigest(),
                            "size": len(before),
                        }
                    ],
                },
            },
            "repo": {"sparse_paths": ["skills/validated_demo/"]},
            "constraints": {
                "mode": "dev_ticket_repair",
                "repair_profile": "surgical_data",
                "exact_changed_paths": ["skills/validated_demo/skill.yaml"],
                "max_changed_files": 1,
            },
            "mcp": {"enabled": False},
        }
    )

    def forbidden_codex(**kwargs):  # noqa: ARG001
        raise AssertionError("Codex must not run for validation-only repairs")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
        executor=forbidden_codex,
    )

    result = worker.run_once()

    assert result["ok"] is True, result
    assert result["result"]["execution_strategy"] == "validation_only"
    assert result["result"]["no_source_change"] is True
    assert manifest.read_bytes() == before

    preflight = json.loads(
        (
            tmp_path
            / "runs"
            / submitted["task"]["task_id"]
            / "input"
            / "token_budget_preflight.json"
        ).read_text(encoding="utf-8")
    )
    assert preflight["status"] == "not_applicable"
    assert preflight["reason"] == "qualified_source_validation_without_model"


def test_bounded_dev_ticket_rejects_large_manifest_collapse(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "scenario.json"
    manifest.write_text(
        json.dumps(
            {
                "schema": "adaos.scenario.v1",
                "id": "demo",
                "widgets": [
                    {
                        "id": f"widget_{index}",
                        "type": "demo.card",
                        "title": f"Metric card {index}",
                        "bindings": {"metric": "cpu", "slot": index},
                    }
                    for index in range(180)
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    manifest.write_text(
        '{"schema":"adaos.scenario.v1","id":"demo"}\n', encoding="utf-8"
    )
    worker = object.__new__(LocalSkillFactoryWorker)
    changed_paths = worker._changed_from_baseline(workspace)
    assignment = {
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "artifacts": {"execution_budget": {"max_wall_seconds": 300}}
        },
    }

    with pytest.raises(ValueError, match="large declarative manifest rewrite"):
        worker._validate_changed_paths(assignment, changed_paths, workspace=workspace)

    admitted = copy.deepcopy(assignment)
    admitted["realize_request"]["artifacts"]["allow_large_manifest_rewrite"] = True
    worker._validate_changed_paths(admitted, changed_paths, workspace=workspace)


def test_bounded_dev_ticket_admits_equal_json_format_churn(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "widgets": [
            {"id": f"metric-{index}", "title": f"Metric {index}", "value": index}
            for index in range(80)
        ],
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    manifest.write_text(json.dumps(document, indent=4) + "\n", encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "artifacts": {"execution_budget": {"max_wall_seconds": 300}}
        },
    }

    worker._validate_changed_paths(assignment, worker._changed_from_baseline(workspace), workspace=workspace)
    for widget in document["widgets"]:
        widget["value"] += 100
    manifest.write_text(json.dumps(document, indent=4) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="large declarative manifest rewrite"):
        worker._validate_changed_paths(
            assignment,
            worker._changed_from_baseline(workspace),
            workspace=workspace,
        )


def test_manifest_churn_counts_ui_not_fixture_rows_and_action_transport(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "webui.json"
    widgets = [{"id": f"records-{i}", "type": "ui.table", "title": f"Records {i}",
                "inputs": {"selectionMode": "single"}} for i in range(200)]
    widgets[0]["dataSource"] = {"kind": "static", "value": [
        {"id": f"fixture-{i}", "title": f"Example {i}"} for i in range(60)]}
    for i in range(80):
        widgets[i]["actions"] = [{"id": f"save-{i}", "on": "submit", "type": "resourceOperation", "target": "prototype.demo"}]
    document = {"schema": "adaos.webui.v1", "ui": {"application": {"desktop": {"pageSchema": {"widgets": widgets}}}}}
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "accepted fixture UI"], cwd=workspace, check=True, capture_output=True)
    widgets[0]["dataSource"] = {"kind": "skill", "name": "demo.query", "params": {"id": "$state.selected"}}
    for i in range(80):
        widgets[i]["actions"][0].update(type="callSkill", target="demo.save")
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {"forge": {"sparse_paths": ["scenarios/demo/"]}, "realize_request": {
        "artifacts": {"execution_budget": {"max_wall_seconds": 300}}}}
    worker._validate_changed_paths(assignment, worker._changed_from_baseline(workspace), workspace=workspace)
    # Altering visible renderer roles remains a rewrite, regardless of data IDs.
    for widget in widgets[:65]:
        widget["type"] = "ui.form"
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="large declarative manifest rewrite"):
        worker._validate_changed_paths(assignment, worker._changed_from_baseline(workspace), workspace=workspace)


def test_manifest_churn_admits_deletion_heavy_prototype_binding_replacement(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "webui.json"
    widgets = [
        {
            "id": f"records-{index}",
            "type": "ui.table",
            "title": f"Records {index}",
            "inputs": {"selectionMode": "single"},
            "actions": [
                {
                    "id": f"save-{index}",
                    "on": "submit",
                    "type": "resourceOperation",
                    "target": "prototype.demo",
                }
            ],
        }
        for index in range(60)
    ]
    widgets[0]["dataSource"] = {
        "kind": "static",
        "value": [
            {"id": f"fixture-{index}", "title": f"Example {index}"}
            for index in range(50)
        ],
    }
    document = {
        "schema": "adaos.webui.v1",
        "ui": {"application": {"desktop": {"pageSchema": {"widgets": widgets}}}},
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "accepted prototype bindings"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )

    widgets[0]["dataSource"] = {
        "kind": "skill",
        "name": "demo.query",
        "params": {"id": "$state.selected"},
    }
    for widget in widgets:
        widget["actions"][0].update(type="callSkill", target="demo.save")
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "artifacts": {"execution_budget": {"max_wall_seconds": 300}}
        },
    }

    baseline = worker._baseline_commit(workspace)
    additions, deletions, _path = subprocess.check_output(
        ["git", "diff", "--numstat", baseline, "--", "scenarios/demo/webui.json"],
        cwd=workspace,
        text=True,
    ).strip().split("\t")
    baseline_lines = len(
        subprocess.check_output(
            ["git", "show", f"{baseline}:scenarios/demo/webui.json"],
            cwd=workspace,
            text=True,
        ).splitlines()
    )
    assert (
        int(deletions) / baseline_lines
        > worker_module.MANIFEST_REWRITE_MAX_ADDITIVE_LINE_RATIO
    )
    assert (
        int(deletions) / baseline_lines
        <= worker_module.MANIFEST_REWRITE_MAX_DELETION_LINE_RATIO
    )
    assert (
        (int(additions) + int(deletions)) / baseline_lines
        <= worker_module.MANIFEST_REWRITE_MAX_TOTAL_LINE_RATIO
    )
    worker._validate_changed_paths(
        assignment,
        worker._changed_from_baseline(workspace),
        workspace=workspace,
    )


def test_large_scenario_inline_ui_diff_is_admitted_only_as_exact_webui_mirror(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    application = {
        "desktop": {
            "pageSchema": {
                "widgets": [
                    {
                        "id": f"record-{index}",
                        "type": "ui.table",
                        "title": f"Record {index}",
                        "description": "accepted",
                        "area": "primary",
                        "inputs": {"selectionMode": "single"},
                    }
                    for index in range(180)
                ]
            }
        }
    }
    scenario_document = {
        "schema": "adaos.scenario.v1",
        "id": "demo",
        "runtime": {"skills": {"required": ["demo_skill"]}},
        "ui": {"manifest": "webui.json", "application": copy.deepcopy(application)},
    }
    scenario_document["ui"]["application"]["version"] = "0.1"
    webui_document = {
        "schema": "adaos.webui.v1",
        "ui": {"application": copy.deepcopy(application)},
    }
    scenario_path = scenario / "scenario.json"
    webui_path = scenario / "webui.json"
    scenario_path.write_text(json.dumps(scenario_document, indent=2), encoding="utf-8")
    webui_path.write_text(json.dumps(webui_document, indent=2), encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    for widget in application["desktop"]["pageSchema"]["widgets"]:
        widget["description"] = "runtime-bound"
    scenario_document["ui"]["application"] = copy.deepcopy(application)
    webui_document["ui"]["application"] = copy.deepcopy(application)
    scenario_path.write_text(json.dumps(scenario_document, indent=2), encoding="utf-8")
    webui_path.write_text(json.dumps(webui_document, indent=2), encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    baseline = worker._baseline_commit(workspace)

    assert worker._is_exact_scenario_webui_mirror_edit(
        workspace=workspace,
        baseline=baseline,
        path="scenarios/demo/scenario.json",
    )

    scenario_document["runtime"]["skills"]["required"].append("unexpected_skill")
    scenario_path.write_text(json.dumps(scenario_document, indent=2), encoding="utf-8")
    assert not worker._is_exact_scenario_webui_mirror_edit(
        workspace=workspace,
        baseline=baseline,
        path="scenarios/demo/scenario.json",
    )

    # An explicit canonical manifest also permits dropping the competing copy.
    scenario_document["runtime"]["skills"]["required"].remove("unexpected_skill")
    scenario_document["ui"].pop("application")
    scenario_path.write_text(json.dumps(scenario_document, indent=2), encoding="utf-8")
    assert worker._is_exact_scenario_webui_mirror_edit(
        workspace=workspace, baseline=baseline, path="scenarios/demo/scenario.json")
    assignment={"realize_request":{"artifacts":{"execution_budget":{"max_wall_seconds":300}}}}
    worker._validate_manifest_rewrite_bounds(assignment,["scenarios/demo/scenario.json"],workspace=workspace)

    # That exemption does not waive bounds on the canonical UI itself.
    webui_document["ui"]["application"]["desktop"]["pageSchema"]["widgets"] = []
    webui_path.write_text(json.dumps(webui_document, indent=2),encoding="utf-8")
    with pytest.raises(ValueError,match="large declarative manifest rewrite"):
        worker._validate_manifest_rewrite_bounds(assignment,
            ["scenarios/demo/scenario.json","scenarios/demo/webui.json"],workspace=workspace)

    scenario_document["ui"]["manifest"]="different.json"
    scenario_path.write_text(json.dumps(scenario_document,indent=2),encoding="utf-8")
    assert not worker._is_exact_scenario_webui_mirror_edit(
        workspace=workspace,baseline=baseline,path="scenarios/demo/scenario.json")


def test_bounded_task_admits_proportionate_semantic_webui_evolution(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "ui": {
            "widgets": [
                {
                    "id": f"metric-{index}",
                    "type": "visual.metric",
                    "title": f"Metric {index}",
                    "value": index,
                    "description": "Original presentation",
                }
                for index in range(80)
            ]
        },
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    for widget in document["ui"]["widgets"][:32]:
        widget["description"] = "Updated presentation"
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "artifacts": {"execution_budget": {"max_wall_seconds": 300}}
        },
    }

    worker._validate_changed_paths(
        assignment,
        worker._changed_from_baseline(workspace),
        workspace=workspace,
    )


def test_automation_preserves_accepted_semantic_webui_surface(tmp_path: Path) -> None:
    from adaos.services.webui_interaction import webui_interaction_identity

    interaction = webui_interaction_identity()
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "webui.json"
    semantic = scenario / "semantic.webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "generated_by": "builder.semantic_compiler.v2",
        "ui": {"application": {"desktop": {"pageSchema": {
            "meta": {"builder": {
                "semantic_source": "adaos.webui.semantic.v2",
                "semantic_digest": "sha256:" + "a" * 64,
                "interaction_contract": {**interaction, "source_digest": "sha256:" + "b" * 64},
            }},
            "widgets": [{
            "id": "records", "type": "ui.table",
            "inputs": {
                "columns": [{"key": "name"}],
                "headerActions": [{"id": "create", "label": "Create"}],
            },
            "dataSource": {"kind": "static", "value": []},
            "actions": [{"on": "click:create", "type": "openModal", "params": {"modalId": "edit"}}],
        }]}}}},
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    semantic.write_text('{"schema":"adaos.webui.semantic.v2"}\n', encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "accepted prototype"], cwd=workspace, check=True, capture_output=True)
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "constraints": {},
        "realize_request": {"artifacts": {
            "prototype_acceptance": {"revision": "001"},
            "execution_budget": {"max_wall_seconds": 300},
        }},
    }

    document["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["dataSource"] = {
        "kind": "skill", "name": "demo.list_records"
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    worker._validate_changed_paths(
        assignment, worker._changed_from_baseline(workspace), workspace=workspace
    )

    builder_meta = document["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]
    builder_meta["interaction_contract"] = interaction
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    worker._validate_changed_paths(
        assignment, worker._changed_from_baseline(workspace), workspace=workspace
    )

    builder_meta["interaction_contract"] = {**interaction, "source_digest": "sha256:" + "c" * 64}
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="accepted semantic UI surface"):
        worker._validate_changed_paths(
            assignment, worker._changed_from_baseline(workspace), workspace=workspace
        )
    builder_meta["interaction_contract"] = interaction
    document["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"] = {}
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="accepted semantic UI surface"):
        worker._validate_changed_paths(
            assignment, worker._changed_from_baseline(workspace), workspace=workspace
        )
    document["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"] = builder_meta

    document["ui"]["application"]["desktop"]["pageSchema"]["widgets"].append({
        "id": "page-bottom-delete", "type": "ui.actions",
        "inputs": {"buttons": [{"id": "delete", "label": "Delete"}]},
        "actions": [{"on": "click:delete", "type": "openModal", "params": {"modalId": "delete"}}],
    })
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="accepted semantic UI surface"):
        worker._validate_changed_paths(
            assignment, worker._changed_from_baseline(workspace), workspace=workspace
        )
    # A legacy flag is not authority to discard the accepted design boundary.
    assignment['constraints']['allow_semantic_ui_delta'] = True
    with pytest.raises(ValueError, match='accepted semantic UI surface'):
        worker._validate_changed_paths(assignment, worker._changed_from_baseline(workspace), workspace=workspace)
    from adaos.services.builder.ui_change_authorization import admit_ui_change
    assignment['constraints']['ui_change_authorization'] = admit_ui_change(
        {'reason': 'Explicitly revise the candidate UI', 'source_message_ids': ['canonical-user-turn']},
        project_id='demo', prototype_revision='001')
    worker._validate_changed_paths(assignment, worker._changed_from_baseline(workspace), workspace=workspace)
    assignment['constraints']['ui_change_authorization']['base_prototype_revision'] = 'different'
    with pytest.raises(ValueError, match='accepted semantic UI surface'):
        worker._validate_changed_paths(assignment, worker._changed_from_baseline(workspace), workspace=workspace)


def test_automation_cannot_edit_accepted_semantic_document(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    (scenario / "webui.json").write_text('{"schema":"adaos.webui.v1"}\n', encoding="utf-8")
    semantic = scenario / "semantic.webui.json"
    semantic.write_text(
        json.dumps(
            {
                "schema": "adaos.webui.semantic.v2",
                "views": [{"id": "records", "kind": "table"}],
                "requirement_bindings": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.invalid"], cwd=workspace, check=True)
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(["git", "commit", "-m", "accepted prototype"], cwd=workspace, check=True, capture_output=True)
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "constraints": {},
        "realize_request": {"artifacts": {
            "prototype_acceptance": {"revision": "001"},
            "execution_budget": {"max_wall_seconds": 300},
        }},
    }
    semantic.write_text(
        json.dumps(
            {
                "schema": "adaos.webui.semantic.v2",
                "views": [{"id": "records", "kind": "table"}],
                "requirement_bindings": [
                    {"requirement_ref": "change:I01", "semantic_refs": ["view:records"]}
                ],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    worker._validate_changed_paths(
        assignment, worker._changed_from_baseline(workspace), workspace=workspace
    )

    semantic.write_text(
        json.dumps(
            {
                "schema": "adaos.webui.semantic.v2",
                "views": [{"id": "renamed", "kind": "table"}],
                "requirement_bindings": [],
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="accepted semantic UI behavior"):
        worker._validate_changed_paths(
            assignment, worker._changed_from_baseline(workspace), workspace=workspace
        )


def test_candidate_validation_requires_atomic_semantic_webui_pair(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    semantic = {
        "schema": "adaos.webui.semantic.v2",
        "resources": [],
        "views": [],
        "commands": [],
        "requirement_bindings": [
            {"requirement_ref": "change:I01", "semantic_refs": []}
        ],
    }
    canonical = json.dumps(
        semantic,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    actual_digest = "sha256:" + hashlib.sha256(canonical).hexdigest()
    (scenario / "semantic.webui.json").write_text(
        json.dumps(semantic, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    webui = {
        "schema": "adaos.webui.v1",
        "generated_by": "builder.semantic_compiler.v2",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "meta": {
                            "builder": {
                                "semantic_source": "adaos.webui.semantic.v2",
                                "semantic_digest": "sha256:" + "a" * 64,
                            }
                        }
                    }
                }
            }
        },
    }
    webui_path = scenario / "webui.json"
    webui_path.write_text(json.dumps(webui) + "\n", encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    checks: list[dict[str, object]] = []
    errors: list[str] = []

    worker._validate_semantic_webui_source_integrity(workspace, checks, errors)

    assert errors
    assert checks == [
        {
            "kind": "webui.semantic_source_digest.strict",
            "path": "scenarios/demo/semantic.webui.json",
            "webui_path": "scenarios/demo/webui.json",
            "ok": False,
            "expected": "sha256:" + "a" * 64,
            "actual": actual_digest,
        }
    ]

    webui["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"][
        "semantic_digest"
    ] = actual_digest
    webui_path.write_text(json.dumps(webui) + "\n", encoding="utf-8")
    checks = []
    errors = []
    worker._validate_semantic_webui_source_integrity(workspace, checks, errors)

    assert not errors
    assert checks[0]["ok"] is True


def test_stable_prototype_head_enforces_semantic_surface_without_acceptance_receipt(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    (scenario / "webui.json").write_text(
        '{"schema":"adaos.webui.v1"}\n', encoding="utf-8"
    )
    semantic = scenario / "semantic.webui.json"
    semantic.write_text(
        '{"schema":"adaos.webui.semantic.v2","views":[{"id":"records"}]}\n',
        encoding="utf-8",
    )
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "stable prototype"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    semantic.write_text(
        '{"schema":"adaos.webui.semantic.v2","views":[{"id":"other"}]}\n',
        encoding="utf-8",
    )
    assignment = {
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "constraints": {},
        "realize_request": {
            "artifacts": {
                "context_projection": {
                    "artifacts": {
                        "prototype": {
                            "stable": True,
                            "head_revision": "003",
                        }
                    }
                }
            }
        },
    }

    worker = object.__new__(LocalSkillFactoryWorker)
    with pytest.raises(ValueError, match="accepted semantic UI behavior"):
        worker._validate_changed_paths(
            assignment, worker._changed_from_baseline(workspace), workspace=workspace
        )


def test_bounded_task_admits_large_semantically_scoped_widget_edit(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario = workspace / "scenarios" / "demo"
    scenario.mkdir(parents=True)
    manifest = scenario / "webui.json"
    document = {
        "schema": "adaos.webui.v1",
        "ui": {
            "widgets": [
                {
                    "id": "catalog",
                    "type": "ui.list",
                    "dataSource": {
                        "kind": "static",
                        "value": [
                            {"id": f"item-{index}", "title": f"Item {index}"}
                            for index in range(180)
                        ],
                    },
                },
                {"id": "status", "type": "visual.metric", "value": "ready"},
            ]
        },
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    document["ui"]["widgets"][0]["dataSource"] = {
        "kind": "skill",
        "name": "demo.list_items",
    }
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    worker = object.__new__(LocalSkillFactoryWorker)
    assignment = {
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "artifacts": {
                "execution_budget": {"max_wall_seconds": 300},
                "repair_hints": {"target_refs": ["widget:catalog"]},
            }
        },
    }

    worker._validate_changed_paths(
        assignment,
        worker._changed_from_baseline(workspace),
        workspace=workspace,
    )

    document["ui"]["widgets"][1]["value"] = "degraded"
    manifest.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="large declarative manifest rewrite"):
        worker._validate_changed_paths(
            assignment,
            worker._changed_from_baseline(workspace),
            workspace=workspace,
        )


def test_return_to_prototype_skips_frozen_skill_tests_but_enforces_safe_ui(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenarios = workspace / "scenarios"
    skills = workspace / "skills"
    scenario = _scenario(scenarios, "recipe_book")
    skill = _core_created_skill_fixture(repo_root, skills, "recipe_book_skill")
    tests_dir = skill / "tests"
    tests_dir.mkdir(exist_ok=True)
    (tests_dir / "test_frozen_integration.py").write_text(
        "def test_old_automation_contract():\n    assert False, 'must not run for immutable skill input'\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=skills,
        dev_scenarios_root=scenarios,
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "scenario", "id": "recipe_book"},
        "realize_request": {
            "artifacts": {
                "companion_skill_ids": ["recipe_book_skill"],
                "workflow_transition": "return_to_prototype",
            }
        },
    }

    safe = worker._validate_workspace(assignment, workspace)

    assert safe["ok"] is True
    skipped = next(
        check for check in safe["checks"] if check.get("status") == "skipped"
    )
    assert skipped["path"] == "skills/recipe_book_skill/tests"

    manifest = yaml.safe_load((scenario / "scenario.yaml").read_text(encoding="utf-8"))
    manifest["depends"] = ["recipe_book_skill"]
    (scenario / "scenario.yaml").write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    (scenario / "webui.json").write_text(
        json.dumps(
            {
                "schema": "adaos.webui.v1",
                "ui": {
                    "application": {
                        "desktop": {
                            "pageSchema": {
                                "widgets": [
                                    {
                                        "id": "recipes",
                                        "type": "ui.list",
                                        "dataSource": {
                                            "kind": "skill",
                                            "name": "recipe_book_skill.list",
                                        },
                                    }
                                ]
                            }
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )

    unsafe = worker._validate_workspace(assignment, workspace)

    assert unsafe["ok"] is False
    assert any(
        "left functional or external bindings" in error for error in unsafe["errors"]
    )


def test_return_to_prototype_ignores_preexisting_generated_skill_caches(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    scenario = _scenario(dev_scenarios, "recipe_book")
    skill = _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    cache = skill / "handlers" / "__pycache__" / "main.cpython-311.pyc"
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_bytes(b"generated")
    snapshot = (
        state_dir
        / "builder"
        / "workflow_snapshots"
        / "scenario"
        / "recipe_book"
        / "automation"
    )
    snapshot.mkdir(parents=True)
    (snapshot / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {"application": {}}}),
        encoding="utf-8",
    )
    (snapshot / "snapshot.json").write_text(
        json.dumps({"task_id": "task.previous"}), encoding="utf-8"
    )
    factory = SkillFactoryService(state_dir=state_dir)
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {
                "companion_skill_ids": ["recipe_book_skill"],
                "workflow_transition": "return_to_prototype",
            },
            "repo": {
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"]
            },
        }
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        manifest_path = workspace / "scenarios" / "recipe_book" / "scenario.yaml"
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
        manifest["description"] = "Safe local recipe prototype"
        manifest_path.write_text(
            yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
        )
        return CodexRunResult(returncode=0, final_message="Created safe prototype.")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=0,
    )

    result = worker.run_once()

    assert result["ok"] is True, result
    assert not cache.exists()
    assert all(
        not path.startswith("skills/") for path in result["result"]["changed_paths"]
    )
    assert "Safe local recipe prototype" in (scenario / "scenario.yaml").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("drive_key", ["SystemDrive", "SYSTEMDRIVE", "systemdrive"])
def test_codex_executor_environment_does_not_inherit_api_or_adaos_secrets(
    monkeypatch, drive_key: str,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setenv("ADAOS_TOKEN", "secret")
    monkeypatch.setenv("CODEX_HOME", "C:/codex-home")
    monkeypatch.setenv("PATH", "C:/bin")
    monkeypatch.setenv(drive_key, "C:")

    environment = SubprocessCodexExecutor._bounded_environment()

    assert environment["CODEX_HOME"] == "C:/codex-home"
    assert environment["PATH"] == "C:/bin"
    assert {key.upper(): value for key, value in environment.items()}["SYSTEMDRIVE"] == "C:"
    assert "OPENAI_API_KEY" not in environment
    assert "ADAOS_TOKEN" not in environment


def test_codex_executor_uses_current_sdk_and_utf8_python(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("PATH", "C:/global-bin")
    repo_root = tmp_path / "adaos"
    executor = SubprocessCodexExecutor(repo_root=repo_root)

    environment = executor._execution_environment()

    assert environment["ADAOS_REPO_ROOT"] == str(repo_root.resolve())
    assert environment["PYTHONPATH"] == str(repo_root.resolve() / "src")
    assert environment["ADAOS_PYTHON"] == str(Path(sys.executable).resolve())
    assert environment["PATH"].split(os.pathsep)[0] == str(
        Path(sys.executable).resolve().parent
    )
    assert environment["PYTHONUTF8"] == "1"
    assert environment["PYTHONIOENCODING"] == "utf-8"
    assert environment["PYTHONDONTWRITEBYTECODE"] == "1"
    assert "OPENAI_API_KEY" not in environment


def test_codex_executor_materializes_filtered_commit_bound_sdk(
    monkeypatch, tmp_path: Path
) -> None:
    repo_root = tmp_path / "adaos"
    (repo_root / "src" / "adaos").mkdir(parents=True)
    (repo_root / "docs" / "architecture").mkdir(parents=True)
    (repo_root / "docs-stable" / "2027" / "cli").mkdir(parents=True)
    (repo_root / "src" / "adaos" / "sdk_marker.py").write_text(
        "SDK = True\n", encoding="utf-8"
    )
    (repo_root / "docs-stable" / "2027" / "cli" / "runtime.md").write_text(
        "runtime policy\n", encoding="utf-8"
    )
    (repo_root / "docs" / "architecture" / "domain-reference.md").write_text(
        "must stay hidden\n", encoding="utf-8"
    )
    client_root = repo_root / "src/adaos/integrations/adaos-client"
    (client_root / "src/app/renderer/widgets").mkdir(parents=True)
    (client_root / "src/app/runtime").mkdir(parents=True)
    (client_root / "src/app/product-extensions").mkdir(parents=True)
    (client_root / "src/app/renderer/widgets/list.widget.component.ts").write_text(
        "export const listWidget = true\n", encoding="utf-8"
    )
    (client_root / "src/app/runtime/page-data.service.ts").write_text(
        "export const pageData = true\n", encoding="utf-8"
    )
    (client_root / "src/app/product-extensions/domain.ts").write_text(
        "export const domain = true\n", encoding="utf-8"
    )
    subprocess.run(["git", "init"], cwd=client_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=client_root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AdaOS Test"],
        cwd=client_root,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=client_root, check=True)
    subprocess.run(
        ["git", "commit", "-m", "client fixture"],
        cwd=client_root,
        check=True,
        capture_output=True,
    )
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo_root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AdaOS Test"], cwd=repo_root, check=True
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_root, check=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    # The reference must remain commit-bound even when the development Client
    # worktree contains unrelated in-progress edits.
    (client_root / "src/app/renderer/widgets/list.widget.component.ts").write_text(
        "export const dirtyWorktreeValue = true\n", encoding="utf-8"
    )
    linked_root = tmp_path / "worker-checkout"
    subprocess.run(["git", "worktree", "add", "--detach", str(linked_root), "HEAD"],
                   cwd=repo_root, check=True, capture_output=True)
    assert not (linked_root / client_root.relative_to(repo_root) / ".git").exists()
    executor = SubprocessCodexExecutor(repo_root=linked_root)
    snapshot = executor._materialize_sdk_snapshot(tmp_path / "task-runtime")

    assert snapshot is not None
    assert (snapshot / "src" / "adaos" / "sdk_marker.py").is_file()
    assert (snapshot / "docs-stable" / "2027" / "cli" / "runtime.md").is_file()
    assert not (snapshot / "docs" / "architecture").exists()
    client_reference = snapshot / "src/adaos/integrations/adaos-client"
    assert (
        client_reference / "src/app/renderer/widgets/list.widget.component.ts"
    ).is_file()
    assert (
        client_reference / "src/app/renderer/widgets/list.widget.component.ts"
    ).read_text(encoding="utf-8") == "export const listWidget = true\n"
    assert (client_reference / "src/app/runtime/page-data.service.ts").is_file()
    assert not (client_reference / "src/app/product-extensions/domain.ts").exists()
    receipt = json.loads((snapshot / "SDK_SNAPSHOT.json").read_text(encoding="utf-8"))
    expected_commit = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    assert receipt["core_commit"] == expected_commit
    assert receipt["core_materialization"] == {
        "method": "git_cat_file_batch",
        "file_count": 2,
        "byte_count": len(b"SDK = True\n") + len(b"runtime policy\n"),
        "paths": ["src/adaos", "docs-stable/2027/cli/runtime.md"],
    }
    overlay = {entry['module']: entry for entry in receipt['public_facade_overlay']}
    for module_name, function in [('adaos.sdk.builder.prototype', 'history'),
                                  ('adaos.sdk.builder.workflow', 'get_lifecycle_state')]:
        import ast
        entry = overlay[module_name]
        content = (snapshot / entry['path']).read_bytes()
        assert hashlib.sha256(content).hexdigest() == entry['sha256']
        assert function in {node.name for node in ast.parse(content).body if isinstance(node, ast.FunctionDef)}
    assert receipt['public_facade_source'] == 'loaded_core'
    assert "docs-stable/2027/cli/runtime.md" in receipt["included_roots"]
    assert (
        receipt["client_commit"]
        == subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=client_root,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    assert receipt["client_materialization"] == {
        "method": "git_cat_file_batch",
        "file_count": 2,
        "byte_count": len(b"export const listWidget = true\n")
        + len(b"export const pageData = true\n"),
        "paths": ["src/app/renderer", "src/app/runtime"],
    }
    environment = executor._execution_environment(sdk_root=snapshot)
    assert environment["ADAOS_REPO_ROOT"] == str(snapshot.resolve())
    assert not (snapshot.parent / "sdk-reference.tar").exists()


def test_codex_executor_publishes_task_private_sdk_receipt_last(
    monkeypatch,
    tmp_path: Path,
) -> None:
    repo_root = tmp_path / "adaos"
    (repo_root / "src" / "adaos").mkdir(parents=True)
    (repo_root / "docs").mkdir(parents=True)
    (repo_root / "src" / "adaos" / "sdk_marker.py").write_text(
        "SDK = True\n", encoding="utf-8"
    )
    (repo_root / "docs" / "skill_runtime.md").write_text(
        "runtime policy\n", encoding="utf-8"
    )
    subprocess.run(["git", "init"], cwd=repo_root, check=True, capture_output=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=repo_root,
        check=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "AdaOS Test"],
        cwd=repo_root,
        check=True,
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_root, check=True)
    subprocess.run(
        ["git", "commit", "-m", "fixture"],
        cwd=repo_root,
        check=True,
        capture_output=True,
    )
    original_write_json = worker_module._write_json
    observed: dict[str, bool] = {}

    def inspect_receipt_write(path: Path, payload: Any) -> None:
        if path.name == "SDK_SNAPSHOT.json":
            observed["source_present_before_receipt"] = (
                path.parent / "src" / "adaos" / "sdk_marker.py"
            ).is_file()
        original_write_json(path, payload)

    monkeypatch.setattr(worker_module, "_write_json", inspect_receipt_write)

    snapshot = SubprocessCodexExecutor(repo_root=repo_root)._materialize_sdk_snapshot(
        tmp_path / "task-runtime"
    )

    assert snapshot == (tmp_path / "task-runtime" / "sdk-reference").resolve()
    assert observed == {"source_present_before_receipt": True}
    assert (snapshot / "SDK_SNAPSHOT.json").is_file()


def test_codex_executor_scopes_mutable_adaos_runtime_to_task(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ADAOS_BASE_DIR", "C:/host-adaos")
    executor = SubprocessCodexExecutor(repo_root=tmp_path / "repo")
    task_runtime = (
        tmp_path / "workspace" / ".adaos" / "tasks" / "task.example" / "adaos-runtime"
    )

    environment = executor._execution_environment(runtime_base_dir=task_runtime)

    assert environment["ADAOS_BASE_DIR"] == str(task_runtime.resolve())
    assert environment["ADAOS_TASK_RUNTIME_DIR"] == str(task_runtime.resolve())
    assert environment["ADAOS_DISABLE_ACTIVE_SLOT_PYTHON_REEXEC"] == "1"
    assert environment["ADAOS_DISABLE_ACTIVE_SLOT_ENV_APPLY"] == "1"
    assert environment["ADAOS_BASE_DIR"] != "C:/host-adaos"


def test_codex_executor_projects_root_mcp_config_without_prompt_secret(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ADAOS_ROOT_MCP_AUTH", "secret-token-value")
    profile = {
        "url": "https://ru.api.inimatic.com/v1/root/mcp",
        "server_name": "adaos-root",
        "bearer_token_env_var": "ADAOS_ROOT_MCP_AUTH",
        "enabled_tools": "get_status",
        "bound_target_id": "hub:sn_demo",
        "disabled_tools": ["unsafe_write", "unsafe_write"],
        "tool_timeout_sec": 45,
    }
    executor = SubprocessCodexExecutor(repo_root=tmp_path / "repo")

    config_args = executor._root_mcp_config_args(profile)
    environment = executor._execution_environment(root_mcp=profile)

    assert "mcp_servers.adaos_root.url" in " ".join(config_args)
    assert "mcp_servers.adaos_root.bearer_token_env_var" in " ".join(config_args)
    assert any(arg.endswith('enabled_tools=["get_status"]') for arg in config_args)
    assert any(arg.endswith('disabled_tools=["unsafe_write"]') for arg in config_args)
    assert "secret-token-value" not in " ".join(config_args)
    assert environment["ADAOS_ROOT_MCP_AUTH"] == "secret-token-value"

    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)
    assignment = {
        "task_id": "task.mcp",
        "target": {"type": "skill", "id": "demo"},
        "mcp": {"root_mcp": profile},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Use MCP only for live context if needed."
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")

    assert packet["root_mcp"]["server_name"] == "adaos_root"
    assert packet["root_mcp"]["bound_target_id"] == "hub:sn_demo"
    assert packet["root_mcp"]["bearer_env_present"] is True
    assert "Task-scoped Root MCP route" in prompt
    assert "adaos_root" in prompt
    assert "Never substitute a skill, scenario, project, or component ID" in prompt
    assert "hub:sn_demo" in prompt
    assert "secret-token-value" not in prompt


def test_optional_root_mcp_uses_generic_runtime_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADAOS_ROOT_MCP_AUTH", "generic-secret")
    assignment = {
        "task_id": "task.generic-mcp",
        "mcp": {
            "root_mcp": {
                "enabled": True,
                "url": "https://ru.api.inimatic.com/v1/root/mcp",
                "required": False,
            }
        },
    }

    profile = _root_mcp_profile_from_assignment(assignment, include_private_token=True)

    assert profile is not None
    assert profile["bearer_token_env_var"] == "ADAOS_TASK_MCP_AUTH_TASK_GENERIC_MCP"
    assert profile["_bearer_token_value"] == "generic-secret"
    assert "generic-secret" not in json.dumps(_context_packet_prompt_projection({}))


def test_optional_root_mcp_is_omitted_without_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ADAOS_ROOT_MCP_AUTH", raising=False)
    assignment = {
        "task_id": "task.no-mcp",
        "mcp": {
            "root_mcp": {
                "enabled": True,
                "url": "https://ru.api.inimatic.com/v1/root/mcp",
                "required": False,
            }
        },
    }

    assert (
        _root_mcp_profile_from_assignment(assignment, include_private_token=True)
        is None
    )


def test_api_serve_rebinds_stale_loopback_mcp_url_to_configured_local_api(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("ADAOS_SUPERVISOR_ENABLED", raising=False)
    monkeypatch.delenv("ADAOS_AUTOSTART_MANAGED", raising=False)
    monkeypatch.setenv("ADAOS_HUB_URL", "http://127.0.0.1:8778")
    monkeypatch.setattr(
        worker_module,
        "load_config",
        lambda: SimpleNamespace(local_api_url="http://127.0.0.1:8777"),
    )
    assignment = {
        "task_id": "task.local-api",
        "mcp": {
            "scope": ["run_staging_validation"],
            "root_mcp": {
                "enabled": True,
                "url": "http://127.0.0.1:8778/v1/root/mcp/task/task.local-api",
                "required": True,
            },
            "access_token": "task-secret",
        },
    }

    profile = _root_mcp_profile_from_assignment(assignment, include_private_token=True)

    assert profile is not None
    assert profile["url"] == "http://127.0.0.1:8777/v1/root/mcp/task/task.local-api"
    assert profile["server_name"] == "adaos_task_root"
    assert profile["bearer_token_env_var"] == "ADAOS_TASK_MCP_AUTH_TASK_LOCAL_API"
    assert profile["_bearer_token_value"] == "task-secret"


def test_task_lease_overrides_generic_root_mcp_credential(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ADAOS_ROOT_MCP_AUTH", "generic-root-secret")
    monkeypatch.setattr(
        worker_module,
        "load_config",
        lambda: SimpleNamespace(local_api_url="http://127.0.0.1:8777"),
    )
    assignment = {
        "task_id": "task.scoped-lease",
        "mcp": {
            "endpoint": "/v1/root/mcp/task/task.scoped-lease",
            "scope": ["run_staging_validation"],
            "access_token": "task-lease-secret",
            "lease_id": "lease.scoped",
            "root_mcp": {
                "enabled": True,
                "url": "https://ru.api.inimatic.com/v1/root/mcp",
                "server_name": "adaos_root",
                "bearer_token_env_var": "ADAOS_ROOT_MCP_AUTH",
                "enabled_tools": ["get_managed_target"],
            },
        },
    }

    profile = _root_mcp_profile_from_assignment(
        assignment,
        include_private_token=True,
    )

    assert profile is not None
    assert profile["url"] == (
        "http://127.0.0.1:8777/v1/root/mcp/task/task.scoped-lease"
    )
    assert profile["server_name"] == "adaos_task_root"
    assert profile["bearer_token_env_var"] == "ADAOS_TASK_MCP_AUTH_TASK_SCOPED_LEASE"
    assert profile["_bearer_token_value"] == "task-lease-secret"
    assert profile["lease_id"] == "lease.scoped"
    assert profile["enabled_tools"] == ["get_managed_target"]


def test_bound_staging_scope_omits_managed_target_discovery() -> None:
    assert task_scope_enabled_tools(["read_requirements"])[:3] == [
        "get_builder_context",
        "search_descriptors",
        "get_descriptor_item",
    ]
    assert task_scope_enabled_tools(["read_context_capsules"]) == [
        "search_context",
        "get_context_capsule",
    ]
    assert task_scope_enabled_tools(
        ["run_staging_validation"],
        bound_target_id="hub:sn_demo",
    ) == ["get_managed_target"]
    assert task_scope_enabled_tools(["run_staging_validation"]) == [
        "list_managed_targets",
        "get_managed_target",
    ]
    assert task_scope_enabled_tools(["read_runtime_diagnostics"]) == [
        "get_skill_logs",
        "get_adaos_logs",
        "get_events_logs",
        "get_yjs_logs",
    ]
    assert task_scope_enabled_tools(["read_development_tickets"]) == [
        "list_dev_tickets",
        "get_dev_ticket",
        "get_core_dev_ticket_backlog",
        "list_dev_ticket_events",
        "list_dev_ticket_artifacts",
        "get_dev_ticket_artifact",
    ]


def test_worker_projects_task_scoped_mcp_lease_without_prompt_secret(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("ADAOS_SUPERVISOR_ENABLED", "1")
    monkeypatch.setenv("ADAOS_HUB_URL", "http://127.0.0.1:8778")
    monkeypatch.setenv("ADAOS_SELF_BASE_URL", "http://127.0.0.1:8777")
    assignment = {
        "task_id": "task.lease",
        "target": {"type": "skill", "id": "demo"},
        "mcp": {
            "endpoint": "/v1/root/mcp/task/task.lease",
            "token_ref": "task_access_lease:lease.demo",
            "scope": ["read_capability_snapshot"],
            "lease_id": "lease.demo",
            "access_token": "lease-secret-value",
            "expires_at": "2026-08-31T12:00:00+00:00",
        },
        "forge": {"sparse_paths": ["skills/demo/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Use Root MCP only when it reduces guessing."
            }
        },
    }

    private_profile = _root_mcp_profile_from_assignment(
        assignment,
        include_private_token=True,
    )
    assert private_profile is not None
    assert private_profile["server_name"] == "adaos_task_root"
    assert private_profile["url"] == "http://127.0.0.1:8778/v1/root/mcp/task/task.lease"
    assert private_profile["bearer_token_env_var"] == "ADAOS_TASK_MCP_AUTH_TASK_LEASE"
    assert private_profile["bearer_env_present"] is True
    assert private_profile["_bearer_token_value"] == "lease-secret-value"
    assert private_profile["enabled_tools"] == [
        "foundation",
        "get_builder_context",
    ]
    assert private_profile["tool_timeout_sec"] == 60

    executor = SubprocessCodexExecutor(repo_root=tmp_path / "repo")
    config_args = executor._root_mcp_config_args(private_profile)
    environment = executor._execution_environment(root_mcp=private_profile)
    assert "mcp_optional_startup_grace_ms=0" in config_args
    assert "mcp_servers.adaos_task_root.required=false" in config_args
    assert executor._root_mcp_config_args(None) == []
    assert executor._root_mcp_config_args({"enabled": False}) == []
    assert any(
        arg.endswith(
            'mcp_servers.adaos_task_root.url="http://127.0.0.1:8778/v1/root/mcp/task/task.lease"'
        )
        for arg in config_args
    )
    assert any(
        arg.endswith(
            'mcp_servers.adaos_task_root.enabled_tools=["foundation", "get_builder_context"]'
        )
        for arg in config_args
    )
    assert "mcp_servers.adaos_task_root.tool_timeout_sec=60" in config_args
    assert "lease-secret-value" not in " ".join(config_args)
    assert environment["ADAOS_TASK_MCP_AUTH_TASK_LEASE"] == "lease-secret-value"

    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)

    worker._build_packet(assignment, workspace, input_dir)
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")

    assert packet["root_mcp"]["lease_id"] == "lease.demo"
    assert packet["root_mcp"]["bearer_env_present"] is True
    assert "_bearer_token_value" not in packet["root_mcp"]
    assert "lease-secret-value" not in prompt
    assert "Task-scoped Root MCP route" in prompt
    assert "not proof of successful CLI discovery" in prompt
    assert "does not require a ceremonial call" in prompt


def test_codex_prompt_budget_marks_oversized_instruction_as_advisory_target() -> None:
    assignment = {
        "realize_request": {
            "artifacts": {
                "execution_budget": {
                    "source": "test",
                    "max_tokens": 1600,
                    "max_wall_seconds": 300,
                }
            }
        }
    }

    check = _codex_prompt_budget_check(assignment, "x" * 12000)

    assert check["status"] == "target_exceeded"
    assert check["declared"]["max_model_tokens"] == 1600
    assert check["declared"]["max_billable_tokens"] == 1600
    assert check["prompt_token_estimate"] > check["prompt_token_limit"]
    assert check["blocked_reasons"] == [
        "primary_budget_below_estimated_first_turn",
        "billable_budget_below_estimated_first_turn",
    ]


def test_codex_prompt_budget_uses_one_turn_provider_overhead() -> None:
    assignment = {
        "realize_request": {
            "artifacts": {
                "execution_budget": {
                    "source": "test",
                    "max_model_tokens": 4_000,
                    "max_billable_tokens": 32_000,
                    "token_budget_metric": "fresh_plus_output",
                }
            }
        }
    }

    check = _codex_prompt_budget_check(assignment, "x" * 4_828)

    assert check["status"] == "target_exceeded"
    assert check["prompt_token_estimate"] == 1_207
    assert check["estimated_first_turn"] == {
        "primary_tokens": 5_508,
        "billable_tokens": 15_508,
        "fresh_input_tokens": 5_508,
        "provider_input_tokens": 15_508,
        "required_primary_tokens": 6_532,
        "required_billable_tokens": 16_532,
    }
    assert check["blocked_reasons"] == [
        "primary_budget_below_estimated_first_turn",
    ]


def test_codex_prompt_budget_admits_bounded_cached_turn() -> None:
    assignment = {
        "realize_request": {
            "artifacts": {
                "execution_budget": {
                    "source": "test",
                    "max_model_tokens": 8_000,
                    "max_billable_tokens": 200_000,
                    "token_budget_metric": "fresh_plus_output",
                }
            }
        }
    }

    check = _codex_prompt_budget_check(assignment, "x" * 4_828)

    assert check["status"] == "ok"
    assert check["blocked_reasons"] == []
    assert check["estimated_first_turn"]["required_primary_tokens"] == 6_532
    assert check["estimated_first_turn"]["required_billable_tokens"] == 16_532


def test_codex_hard_safety_cap_is_distinct_from_budget_target() -> None:
    primary, billable = _codex_hard_safety_limits(
        max_tokens=54_000,
        max_billable_tokens=864_000,
    )

    assert primary == 500_000
    assert billable == 3_456_000


def test_explicit_ticket_budget_bounds_the_worker_and_its_repair_attempts(tmp_path):
    from adaos.services.development_tickets import _autonomous_repair_budget

    requested = {"max_tokens": 230000, "max_billable_tokens": 544502}
    admitted = _autonomous_repair_budget({}, requested)
    assignment = {"realize_request": {"artifacts": {"execution_budget": admitted}}}
    budget = worker_module._codex_execution_token_budget(assignment)
    remaining = worker_module._remaining_authorized_billable_tokens(budget, tmp_path, "Repair")
    assert remaining == 544502
    assert _codex_hard_safety_limits(max_tokens=230000, max_billable_tokens=544502,
                                     authorized_billable_tokens=remaining)[1] == remaining
    journal = tmp_path / "codex-events.jsonl"
    journal.write_text(json.dumps({"type": "turn.completed", "usage": {
        "input_tokens": 200000, "cached_input_tokens": 190000, "output_tokens": 1000}}), encoding="utf-8")
    assert worker_module._remaining_authorized_billable_tokens(budget, tmp_path, "Repair") == 343502
    journal.write_text('{"type":"item.completed"}', encoding="utf-8")
    with pytest.raises(ValueError, match="reconciled"):
        worker_module._remaining_authorized_billable_tokens(budget, tmp_path, "Repair")
    (tmp_path / "codex-token-budget.json").write_text('{"observed_billable_tokens":544490}', encoding="utf-8")
    with pytest.raises(ValueError, match="cannot admit"):
        worker_module._remaining_authorized_billable_tokens(budget, tmp_path, "Repair")
    assert "authorized_billable_tokens" not in _autonomous_repair_budget({"profile": "surgical_ui"}, None)


def test_full_automation_prompt_compacts_ticket_package_duplicates() -> None:
    issue = {
        "ticket_id": "dticket.demo",
        "summary": "Keep the accepted table interaction.",
        "component_ref": "scenario:demo",
        "acceptance_checks": ["Selection remains independent."],
    }
    brief = json.dumps(
        {
            "schema": "adaos.dev_ticket.autonomous_repair_package_brief.v1",
            "package_id": "bpackage.demo",
            "execution_mode": "surgical_dev_ticket_repair",
            "summary": "Repair the accepted UI.",
            "issues": [issue],
            "acceptance": ["Selection remains independent."],
            "repair_hints": {
                "acceptance_checks": ["Selection remains independent."],
                "target_files": ["webui.json"],
            },
        },
        ensure_ascii=False,
    )

    projected = json.loads(_implementation_brief_prompt(brief))

    assert projected["issues"] == [issue]
    assert "acceptance" not in projected
    assert "repair_hints" not in projected


def test_descriptor_prompt_projection_omits_large_tool_bodies() -> None:
    projected = _descriptor_working_set_prompt_projection(
        {
            "schema": "adaos.builder.descriptor_working_set.v1",
            "digest": "sha256:demo",
            "headers": [
                {
                    "descriptor_id": "application_contracts",
                    "item_id": "builder_lifecycle",
                    "summary": "Builder operations.",
                    "drill_down": {"secret": "not-needed"},
                }
            ],
            "details": [
                {
                    "descriptor_id": "application_contracts",
                    "item_id": "builder_lifecycle",
                    "item": {
                        "title": "Builder Lifecycle",
                        "tool_ids": ["applications.development.create"],
                        "tools": [{"input_schema": {"payload": "x" * 50_000}}],
                    },
                }
            ],
        }
    )

    assert projected["headers"][0]["summary"] == "Builder operations."
    assert projected["details"][0]["tool_ids"] == [
        "applications.development.create"
    ]
    assert "tools" not in projected["details"][0]


def test_codex_live_budget_estimate_counts_growing_tool_context(tmp_path: Path) -> None:
    journal = tmp_path / "codex-events.jsonl"
    events = []
    for _ in range(4):
        events.extend(
            [
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Inspect next."},
                },
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "output": "x" * 4000,
                    },
                },
            ]
        )
    journal.write_text(
        "\n".join(json.dumps(item) for item in events) + "\n",
        encoding="utf-8",
    )

    usage = _codex_jsonl_live_budget_estimate(journal, prompt="p" * 4000)

    assert usage["accuracy"] == "estimated"
    assert usage["tool_rounds"] == 4
    assert usage["model_tokens"] > 12_000
    assert usage["cached_input_tokens"] > 0
    assert usage["provider_context_floor_tokens"] == 70_000
    assert usage["fresh_context_floor_tokens"] == 12_000
    assert usage["estimated_fresh_input_tokens"] == (
        usage["input_tokens"] - usage["cached_input_tokens"]
    )
    assert (
        _codex_budget_observed_tokens(
            usage,
            metric="fresh_plus_output",
        )
        < usage["model_tokens"]
    )


def test_codex_live_budget_counts_mcp_model_projection_not_audit_payload(
    tmp_path: Path,
) -> None:
    journal = tmp_path / "codex-events.jsonl"
    journal.write_text(
        json.dumps(
            {
                "type": "item.completed",
                "item": {
                    "type": "mcp_tool_call",
                    "result": {
                        "content": [{"type": "text", "text": '{"ok":true}'}],
                        "structuredContent": {"audit": "x" * 1_000_000},
                        "_meta": {
                            "adaos/modelProjection": {
                                "bytes": 11,
                                "token_estimate": 3,
                            }
                        },
                    },
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    usage = _codex_jsonl_live_budget_estimate(journal, prompt="small task")

    assert usage["tool_rounds"] == 1
    assert usage["visible_context_bytes"] < 100
    assert usage["model_tokens"] < 40_000


def test_codex_live_budget_treats_each_completed_tool_as_a_model_round(
    tmp_path: Path,
) -> None:
    journal = tmp_path / "codex-events.jsonl"
    events = [
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Inspect targets."},
        },
        *[
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "output": "match"},
            }
            for _ in range(2)
        ],
        {
            "type": "item.completed",
            "item": {"type": "agent_message", "text": "Read focused ranges."},
        },
        *[
            {
                "type": "item.completed",
                "item": {"type": "command_execution", "output": "range"},
            }
            for _ in range(3)
        ],
    ]
    journal.write_text(
        "\n".join(json.dumps(item) for item in events) + "\n",
        encoding="utf-8",
    )

    usage = _codex_jsonl_live_budget_estimate(journal, prompt="small task")
    receipt = _codex_budget_exceeded_receipt(
        provider_usage={},
        live_estimate=usage,
        metric="fresh_plus_output",
        max_tokens=12_000,
        max_billable_tokens=200_000,
    )

    assert usage["tool_rounds"] == 5
    assert usage["provider_context_floor_tokens"] == 84_000
    assert usage["fresh_context_floor_tokens"] == 14_000
    assert receipt is not None
    assert receipt["trigger_metric"] == "fresh_plus_output"


def test_codex_live_budget_enforces_primary_and_billable_limits(
    tmp_path: Path,
) -> None:
    journal = tmp_path / "codex-events.jsonl"
    journal.write_text(
        "\n".join(
            json.dumps(item)
            for _ in range(4)
            for item in (
                {
                    "type": "item.completed",
                    "item": {"type": "agent_message", "text": "Continue."},
                },
                {
                    "type": "item.completed",
                    "item": {
                        "type": "command_execution",
                        "aggregated_output": "ok",
                    },
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )
    estimate = _codex_jsonl_live_budget_estimate(journal, prompt="small task")

    receipt = _codex_budget_exceeded_receipt(
        provider_usage={},
        live_estimate=estimate,
        metric="fresh_plus_output",
        max_tokens=12_000,
        max_billable_tokens=65_000,
    )

    assert receipt is not None
    assert receipt["trigger_metric"] == "fresh_plus_output"
    assert receipt["observed_billable_tokens"] >= 70_000
    assert receipt["exceeded_limits"] == [
        "fresh_plus_output",
        "billable_tokens",
    ]


def test_codex_fresh_budget_excludes_cached_input_but_keeps_output() -> None:
    usage = {
        "model_tokens": 155_768,
        "input_tokens": 153_933,
        "cached_input_tokens": 133_888,
        "output_tokens": 1_835,
    }

    assert _codex_budget_observed_tokens(usage, metric="model_tokens") == 155_768
    assert _codex_budget_observed_tokens(usage, metric="fresh_plus_output") == 21_880


def test_final_provider_usage_replaces_conservative_live_estimate() -> None:
    provider = {
        "model_tokens": 280_000,
        "input_tokens": 277_000,
        "cached_input_tokens": 239_000,
        "output_tokens": 3_000,
    }
    estimate = {
        "model_tokens": 615_000,
        "input_tokens": 615_000,
        "cached_input_tokens": 552_000,
        "output_tokens": 0,
        "accuracy": "estimated",
    }

    assert _codex_budget_exceeded_receipt(
        provider_usage=provider,
        live_estimate=estimate,
        metric="fresh_plus_output",
        max_tokens=45_000,
        max_billable_tokens=300_000,
        provider_usage_authoritative=True,
    ) is None


def test_final_provider_overage_reports_provider_numbers() -> None:
    provider = {
        "model_tokens": 280_000,
        "input_tokens": 277_000,
        "cached_input_tokens": 230_000,
        "output_tokens": 3_000,
    }
    estimate = {"model_tokens": 615_000, "input_tokens": 615_000}

    receipt = _codex_budget_exceeded_receipt(
        provider_usage=provider,
        live_estimate=estimate,
        metric="fresh_plus_output",
        max_tokens=45_000,
        max_billable_tokens=300_000,
        provider_usage_authoritative=True,
    )

    assert receipt is not None
    assert receipt["observed_tokens"] == 50_000
    assert receipt["observed_billable_tokens"] == 280_000
    assert receipt["usage"]["accuracy"] == "provider_reported"


def test_context_packet_omits_intent_duplicated_by_implementation_brief() -> None:
    packet = {
        "change": {
            "change_id": "change.demo",
            "intent": "Fix the scoped projection.",
            "issues": [{"issue_id": "issue.demo"}],
        }
    }

    projected = _context_packet_prompt_projection(
        packet,
        implementation_brief="Fix the scoped projection.",
    )

    assert projected["change"]["change_id"] == "change.demo"
    assert "intent" not in projected["change"]


def test_automation_prompt_keeps_release_contract_but_not_runtime_values() -> None:
    from adaos.services.applications.data_lifecycle import automation_data_contract

    contract = automation_data_contract()
    packet = {
        "facets": {
            "data_policy": {
                "status": "present",
                "local_release_lifecycle": contract,
                "runtime_values": {"secret": "private-value"},
            }
        }
    }
    projection = _context_packet_prompt_projection(packet)
    assert projection["facets"]["data_policy"]["local_release_lifecycle"] == contract
    assert "private-value" not in json.dumps(projection)
    settings = contract["configuration_contract"]
    assert "expected_revision=revision" in settings["write"]
    assert "configuration.write" in settings["write"]
    assert "a_read()" in settings["async"]
    assert "legacy schema" in " ".join(contract["rules"])


def test_context_packet_omits_unrequired_missing_workflow_facet() -> None:
    packet = {
        "facets": {
            "execution_authority": {"status": "present"},
            "workflow_definition": {
                "status": "missing",
                "inspection_status": "not_declared",
                "authoring": {
                    "status": "present",
                    "definition_path": "workflow.json",
                },
            },
        },
        "coverage": {
            "required": ["execution_authority"],
            "present": ["execution_authority"],
            "ready": True,
        },
    }

    projection = _context_packet_prompt_projection(packet)

    assert "workflow_definition" not in projection["facets"]
    assert projection["facets"]["execution_authority"]["status"] == "present"


def test_large_compiler_facets_are_digest_addressed_and_compact(tmp_path: Path) -> None:
    projection = {
        "digest": "sha256:" + "1" * 64,
        "facets": {
            "application_permissions": {
                "status": "present",
                "authority_status": "valid",
                "profile_digest": "sha256:" + "2" * 64,
                "declared": ["workspace.read"],
                "roles": [{"id": f"role-{index}", "description": "x" * 400} for index in range(12)],
                "role_matrix": [{"role": f"role-{index}"} for index in range(12)],
            },
            "execution_authority": {"status": "present"},
        },
    }

    compact, refs = _materialize_digest_addressed_compiler_views(
        projection,
        input_dir=tmp_path,
        threshold_bytes=512,
    )

    assert len(refs) == 1
    reference = refs[0]
    assert reference["facet"] == "application_permissions"
    assert reference["digest"].startswith("sha256:")
    assert Path(reference["path"]).is_file()
    facet = compact["facets"]["application_permissions"]
    assert facet["authority_status"] == "valid"
    assert facet["declared"] == ["workspace.read"]
    assert facet["content_counts"] == {"roles": 12, "role_matrix": 12}
    assert "roles" not in facet
    envelope = json.loads(Path(reference["path"]).read_text(encoding="utf-8"))
    assert envelope["payload_digest"] == reference["digest"]
    assert len(envelope["payload"]["roles"]) == 12


def test_assignment_compiler_facet_is_digest_verified_and_restored() -> None:
    payload = {
        "schema": "adaos.builder.application_permissions.v1",
        "status": "present",
        "project_ref": "project:sample",
        "manifest_ref": "projects/sample/project.yaml",
        "repair_required": True,
        "authoring_contract": {
            "schema": "adaos.builder.application_permission_authoring.v1",
            "project_manifest_contract": {
                "top_level_fields": ["permission_profile", "application_roles"],
                "forbidden_top_level_fields": ["application_permissions"],
            },
        },
    }
    normalized = _context_packet_prompt_projection(
        {"facets": {"application_permissions": payload}}
    )["facets"]["application_permissions"]
    canonical = json.dumps(
        normalized,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = "sha256:" + hashlib.sha256(canonical).hexdigest()
    projection = {
        "facets": {
            "application_permissions": {
                "status": "present",
                "repair_required": True,
                "compiler_view": {"digest": digest},
            }
        },
        "compiler_views": [
            {"facet": "application_permissions", "digest": digest}
        ],
    }

    restored = _rehydrate_context_compiler_facets(
        projection,
        {"application_permissions": payload},
    )

    assert restored["facets"]["application_permissions"] == normalized
    tampered = copy.deepcopy(payload)
    tampered["project_ref"] = "project:other"
    with pytest.raises(ValueError, match="digest mismatch"):
        _rehydrate_context_compiler_facets(
            projection,
            {"application_permissions": tampered},
        )


def test_media_ui_contract_survives_prompt_projection_as_compiler_view(
    tmp_path: Path,
) -> None:
    from adaos.services.ui_capabilities import selected_ui_capabilities

    selection = selected_ui_capabilities(
        "Generate an image for each recipe and show it in cards and details."
    )
    packet = {
        "digest": "sha256:" + "7" * 64,
        "facets": {"ui_capabilities": selection},
    }

    projected = _context_packet_prompt_projection(packet)

    media_recipe = next(
        item
        for item in projected["facets"]["ui_capabilities"]["items"]
        if item["id"] == "recipe.media_records"
    )
    assert media_recipe["composition"]["renderer"]["example"]["list_inputs"] == {
        "variant": "cards",
        "titleKey": "title",
        "imageKey": "media",
    }

    compact, refs = _materialize_digest_addressed_compiler_views(
        projected,
        input_dir=tmp_path,
        threshold_bytes=512,
    )

    assert [item["facet"] for item in refs] == ["ui_capabilities"]
    summary = compact["facets"]["ui_capabilities"]
    assert summary["required_contracts"] == ["media"]
    assert "recipe.media_records" in summary["root_item_ids"]
    envelope = json.loads(Path(refs[0]["path"]).read_text(encoding="utf-8"))
    startup = envelope["payload"]["navigation_contracts"]["startup_hydration"]
    assert startup["schema_field"] == "pageSchema.autoActions"
    assert "resultStateKey before" in startup["binding"]["ordering"]
    assert any(
        item["id"] == "recipe.media_records"
        for item in envelope["payload"]["items"]
    )


def test_generated_test_cannot_pin_raw_manifest_digest(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    tests_dir = workspace / "scenarios" / "sample" / "tests"
    tests_dir.mkdir(parents=True)
    test_path = tests_dir / "test_manifest.py"
    test_path.write_text(
        "import hashlib\n"
        "from pathlib import Path\n"
        "ROOT = Path(__file__).parents[1]\n"
        "def test_raw_digest():\n"
        "    assert hashlib.sha256((ROOT / 'webui.json').read_bytes()).hexdigest() == "
        "'0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef'\n",
        encoding="utf-8",
    )
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_tests_do_not_pin_checkpoint_metadata(
        workspace,
        [],
        errors,
        changed_paths={test_path.relative_to(workspace).as_posix()},
    )

    assert len(errors) == 1
    assert "raw manifest digest" in errors[0]


def test_context_packet_compacts_accepted_prototype_and_resolved_issues() -> None:
    packet = {
        "change": {
            "change_id": "change.board",
            "request_addenda": ["obsolete prototype instruction"],
            "issues": [
                {
                    "issue_id": "issue.prototype",
                    "lane": "prototype",
                    "status": "resolved",
                    "title": "Resolved prototype detail",
                },
                {
                    "issue_id": "issue.automation",
                    "lane": "automation",
                    "status": "open",
                    "title": "Implement the accepted resource provider",
                    "acceptance_criteria": ["CRUD is durable"],
                },
            ],
        },
        "artifacts": {
            "prototype": {
                "status": "frozen",
                "head_revision": "007",
                "acceptance": {
                    "decision": "accepted",
                    "revision": "007",
                    "digest": "sha256:acceptance",
                    "webui_digest": "sha256:webui",
                    "deterministic_evaluation": {
                        "qualification": {
                            "surface_kind": "board",
                            "concepts": ["resource_crud"],
                            "requirements": {
                                "resource_query": True,
                                "operation_kinds": ["create", "update", "delete"],
                            },
                        },
                        "postconditions": [
                            {"id": "large.repeated.detail", "actual": "x" * 10_000}
                        ],
                    },
                    "behavior_checks": [
                        {
                            "id": "resource.create",
                            "status": "passed",
                            "evidence_refs": ["trace:large-repeated-evidence"],
                        }
                    ],
                },
            },
            "implementation": {
                "status": "failed",
                "error": "large historical failure that must stay out of the prompt",
            },
        },
    }

    projected = _context_packet_prompt_projection(packet)
    encoded = json.dumps(projected, ensure_ascii=False)

    assert [item["issue_id"] for item in projected["change"]["issues"]] == [
        "issue.automation"
    ]
    assert "request_addenda" not in projected["change"]
    acceptance = projected["artifacts"]["prototype"]["acceptance"]
    assert acceptance["revision"] == "007"
    assert acceptance["qualification"]["requirements"]["resource_query"] is True
    assert acceptance["behavior_checks"] == [
        {"id": "resource.create", "status": "passed"}
    ]
    assert "large.repeated.detail" not in encoded
    assert "large historical failure" not in encoded
    assert "large-repeated-evidence" not in encoded


def test_codex_task_runtime_is_outside_candidate_worktree(tmp_path: Path) -> None:
    workspace = tmp_path / "run" / "workspace"
    output_dir = tmp_path / "run" / "output"

    task_runtime = SubprocessCodexExecutor._task_runtime_root(output_dir)

    assert workspace not in task_runtime.parents
    assert task_runtime.parent == output_dir.parent


def test_generated_tests_receive_task_owned_runtime_outside_candidate(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "run" / "workspace"
    tests_dir = workspace / "skills" / "candidate" / "tests"
    scenario_root = workspace / "scenarios" / "companion"
    scenario_tests = scenario_root / "tests"
    tests_dir.mkdir(parents=True)
    scenario_tests.mkdir(parents=True)
    (scenario_root / "scenario.yaml").write_text(
        "id: companion\nversion: 1.0.0\n",
        encoding="utf-8",
    )
    (tests_dir / "test_runtime_boundary.py").write_text(
        "import os\n"
        "from pathlib import Path\n\n"
        "def test_runtime_boundary():\n"
        "    runtime = Path(os.environ['ADAOS_BASE_DIR']).resolve()\n"
        "    internal = Path(os.environ['ADAOS_SKILL_INTERNAL_DATA_ROOT']).resolve()\n"
        "    workspace = Path.cwd().resolve()\n"
        "    assert runtime != workspace\n"
        "    assert workspace not in runtime.parents\n"
        "    assert os.environ['ADAOS_SKILL_NAME'] == 'candidate'\n"
        "    assert 'ADAOS_REPO_ROOT' not in os.environ\n"
        "    assert internal == runtime / 'skill-data' / 'candidate'\n"
        "    assert not (workspace / 'scenarios').exists()\n"
        "    assert list((workspace / 'skills').iterdir()) == [workspace / 'skills' / 'candidate']\n"
        "    (internal / 'installed-context-marker.txt').parent.mkdir(parents=True, exist_ok=True)\n"
        "    (internal / 'installed-context-marker.txt').write_text('ok', encoding='utf-8')\n"
        "    (runtime / 'validation-marker.txt').parent.mkdir(parents=True, exist_ok=True)\n"
        "    (runtime / 'validation-marker.txt').write_text('ok', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (scenario_tests / "test_scenario_package.py").write_text(
        "from pathlib import Path\n\n"
        "def test_scenario_is_validated_from_project_envelope():\n"
        "    assert (Path.cwd() / 'skills' / 'candidate' / 'tests').is_dir()\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._run_generated_tests(workspace, checks, errors)

    assert errors == []
    assert {(check["path"], check["ok"]) for check in checks} == {
        ("skills/candidate/tests", True),
        ("scenarios/companion/tests", True),
    }
    assert (
        workspace.parent / "adaos-runtime-packaged" / "validation-marker.txt"
    ).is_file()
    assert (
        workspace.parent
        / "adaos-runtime-packaged"
        / "skill-data"
        / "candidate"
        / "installed-context-marker.txt"
    ).is_file()
    assert not (workspace.parent / "package-validation").exists()
    assert not (workspace / "skills" / ".runtime").exists()


def test_generated_cleanup_removes_only_reserved_runtime_projection(
    tmp_path: Path,
) -> None:
    reserved = tmp_path / "skills" / ".runtime" / "candidate" / "state.json"
    arbitrary = tmp_path / ".adaos_validation_base" / "state.json"
    reserved.parent.mkdir(parents=True)
    arbitrary.parent.mkdir(parents=True)
    reserved.write_text("{}", encoding="utf-8")
    arbitrary.write_text("{}", encoding="utf-8")

    LocalSkillFactoryWorker._cleanup_generated_files(tmp_path)

    assert not (tmp_path / "skills" / ".runtime").exists()
    assert arbitrary.is_file()


def test_worker_applies_frozen_agent_profile_to_codex_executor(
    monkeypatch, tmp_path: Path
) -> None:
    captured: dict[str, int | str | None] = {}

    def fake_call(self, **_kwargs):
        captured["prompt"] = _kwargs["prompt"]
        captured["model"] = self.model
        captured["reasoning_effort"] = self.reasoning_effort
        captured["timeout_seconds"] = self.timeout_seconds
        return CodexRunResult(returncode=0)

    monkeypatch.setattr(SubprocessCodexExecutor, "__call__", fake_call)
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path / "repo",
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
        runs_root=tmp_path / "runs",
        executor=SubprocessCodexExecutor(model="fallback"),
    )

    worker._execute_codex(
        task_id="task.profile",
        assignment={
            "realize_request": {
                "artifacts": {
                    "execution_budget": {
                        "max_wall_seconds": 600,
                    }
                }
            }
        },
        workspace=tmp_path,
        prompt="bounded task",
        output_dir=tmp_path / "output",
        agent_profile={
            "provider": "openai-codex-cli",
            "model": "gpt-5.4",
            "reasoning_effort": "high",
            "tool_profile": "adaos-local-bounded-v1",
        },
    )

    actual_prompt = captured.pop("prompt")
    assert captured == {
        "model": "gpt-5.4",
        "reasoning_effort": "high",
        "timeout_seconds": 600,
    }
    prompt_path = tmp_path / "input/model-attempts/001.prompt.md"
    assert prompt_path.read_text(encoding="utf-8") == actual_prompt
    # The final context compiler uses one canonical terminating newline; the
    # archived prompt must still be exactly the bytes submitted to the model.
    assert actual_prompt.endswith("bounded task\n")
    assert "needs_input" in actual_prompt
    receipt = json.loads(prompt_path.with_suffix(".json").read_text(encoding="utf-8"))
    assert (
        receipt["prompt_sha256"]
        == hashlib.sha256(actual_prompt.encode("utf-8")).hexdigest()
    )


def test_worker_retains_each_exact_model_input_before_execution(tmp_path):
    observed = []

    def execute(**kwargs):
        observed.append(kwargs["prompt"])
        path = tmp_path / "input/model-attempts" / f"{len(observed):03}.prompt.md"
        assert path.read_text(encoding="utf-8") == kwargs["prompt"]
        return CodexRunResult(returncode=0)

    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
        executor=execute,
    )
    for prompt in (
        "Initial task",
        "Correction: \u041f\u0440\u043e\u0432\u0435\u0440\u043a\u0430",
    ):
        worker._execute_codex(
            task_id="task.inputs",
            workspace=tmp_path / "workspace",
            prompt=prompt,
            output_dir=tmp_path / "output",
        )
    assert len(list((tmp_path / "input/model-attempts").glob("*.prompt.md"))) == 2


def test_worker_prompt_compiles_only_relevant_sdk_workflow_and_utf8_rules(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
        executor=lambda **_kwargs: CodexRunResult(returncode=0),
    )
    assignment = {
        "task_id": "task.prompt",
        "target": {"type": "skill", "id": "demo"},
        "realize_request": {
            "target": {"type": "skill", "id": "demo"},
            "artifacts": {
                "implementation_brief": "Keep Russian text intact.",
                "development_context": {
                    "execution_budget": {
                        "budget_view": "fixed_downstream",
                        "max_wall_seconds": 10800,
                        "max_model_tokens": 12000000,
                        "max_attempts": 2,
                        "max_human_interventions": 0,
                    }
                },
                "context_packet": {
                    "schema": "adaos.builder.context_packet.v1",
                    "digest": "sha256:" + "a" * 64,
                    "project": {"ref": "skill:demo"},
                    "change": {
                        "change_id": "change.demo",
                        "intent": "Correct the declarative workflow.",
                        "issues": [
                            {
                                "issue_id": "issue.workflow",
                                "title": "Keep the workflow definition data-driven",
                                "lane": "automation",
                                "status": "open",
                                "acceptance_criteria": ["workflow.json validates"],
                            }
                        ],
                    },
                    "facets": {
                        "execution_authority": {"status": "present"},
                        "workflow_definition": {
                            "status": "present",
                            "definition_digest": "sha256:" + "b" * 64,
                            "authoring": {
                                "status": "present",
                                "definition_path": "workflow.json",
                                "adapter_catalog": [
                                    {"implementation": "irrelevant.full.catalog"}
                                ],
                            },
                        },
                    },
                    "coverage": {"ready": True},
                },
            },
        },
        "forge": {"sparse_paths": ["skills/demo/"]},
    }
    workspace = tmp_path / "workspace"
    input_dir = tmp_path / "input"
    (workspace / "skills" / "demo").mkdir(parents=True)

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    assert "ADAOS_PYTHON" in prompt
    assert "public `adaos.sdk` contracts only" in prompt
    assert "not Codex skill authoring" in prompt
    assert "Do not load generic skill-creator instructions" in prompt
    assert "Do not scan the complete SDK, repository, or task tree" in prompt
    assert "at most 120 lines and 8192 bytes" in prompt
    assert "there is no fixed first-edit line quota for a full implementation" in prompt
    assert "Repeat for independently needed contracts and reuse prior results" in prompt
    assert "Use task-scoped MCP at most once" not in prompt
    assert (input_dir / "packet.json").resolve().as_posix() in prompt
    assert "admitted read-only context" in prompt
    assert "same schema with `blocking:true`" in prompt
    from adaos.domain.development_feedback import development_feedback_model_rules

    assert (
        json.dumps(development_feedback_model_rules(), separators=(",", ":")) in prompt
    )
    assert "Candidate checks are diagnostic" in prompt
    assert "For application_permissions" in prompt
    assert "Project uses permission_profile/application_roles" in prompt
    assert "never application_permissions" in prompt
    assert "every textual `Get-Content`" in prompt
    assert "`-Encoding UTF8`" in prompt
    assert "UTF-8" in prompt
    assert "Governed Change context" in prompt
    assert "Exact executable provider contract bundle" not in prompt
    assert "change.demo" in prompt
    assert "workflow.json validates" in prompt
    workflow_rule = next(item for item in packet["prompt_rule_capsules"]
                         if item["id"] == "adaos.builder.workflow_definition.v1")
    assert workflow_rule["id"] in prompt
    assert "complete TransitionDescriptor contract" in "\n".join(workflow_rule["rules"])
    assert "skill_data_root()" in prompt
    assert "within 180 seconds" in prompt
    assert "install-strict" in prompt
    assert "trusted worker owns finalization" in prompt
    assert "ADAOS_TASK_RUNTIME_DIR" in prompt
    assert "provider_operation_set" not in prompt
    assert "experiment system specification" not in prompt
    assert "adaos.research.runner.v1" not in prompt
    assert "initial equivalence" not in prompt
    assert "Task-scoped Root MCP route" not in prompt
    assert "Previous Automation" not in prompt
    assert "workflow.json" in prompt
    assert "irrelevant.full.catalog" not in prompt
    # Keep the original narrative budget; account separately for the bounded
    # clarification grammar, whose exact inclusion is asserted above.
    clarification_bytes = len(
        json.dumps(
            development_feedback_model_rules()["clarification_questions"],
            separators=(",", ":"),
        ).encode("utf-8")
    )
    assert len(prompt.encode("utf-8")) - clarification_bytes < 9_500
    durable = next(item for item in packet["prompt_rule_capsules"] if item["id"] == "adaos.builder.durable_work.v1")
    assert "adaos.sdk.continuations" in prompt
    assert "exactly one business effect" in " ".join(durable["rules"])
    assert [item["id"] for item in packet["prompt_rule_capsules"]] == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.builder.durable_work.v1",
        "adaos.builder.workflow_definition.v1",
    ]
    assert packet["context_packet_digest"] == "sha256:" + "a" * 64
    assert packet["validation_budget"] == {
        "schema": "adaos.builder.validation_budget.v1",
        "packaged_pytest_wall_seconds": 180,
        "source": "development_session.execution_budget",
        "execution_max_wall_seconds": 10800,
    }
    assert packet["context_packet"]["change"]["change_id"] == "change.demo"
    assert packet["context_packet"]["facets"]["workflow_definition"]["authoring"][
        "adapter_catalog"
    ]


def test_worker_prompt_distinguishes_accepted_design_from_editable_candidate(tmp_path):
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
    )
    assignment = {
        "task_id": "task.correction",
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "target": {"type": "scenario", "id": "demo"},
            "artifacts": {
                "implementation_brief": "Preserve the approved interface.",
                "context_packet": {
                    "artifacts": {"prototype": {"acceptance": {"revision": "002"}}}
                },
            },
        },
    }
    workspace = tmp_path / "workspace"
    (workspace / "scenarios/demo").mkdir(parents=True)
    worker._build_packet(assignment, workspace, tmp_path / "input")
    prompt = (tmp_path / "input/task.md").read_text(encoding="utf-8")
    assert "immutable design baseline is accepted Prototype revision 002" in prompt
    assert "editable candidate is scenarios/demo/webui.json" in prompt
    assert "not a new Prototype acceptance" in prompt
    assert "after_webui slices" in prompt
    assert "its materialized source authority" not in prompt


def test_worker_prompt_uses_stable_prototype_head_without_formal_acceptance(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
    )
    assignment = {
        "task_id": "task.optional-acceptance",
        "target": {"type": "scenario", "id": "demo"},
        "forge": {"sparse_paths": ["scenarios/demo/"]},
        "realize_request": {
            "target": {"type": "scenario", "id": "demo"},
            "artifacts": {
                "implementation_brief": "Preserve the stable semantic interface.",
                "context_projection": {
                    "artifacts": {
                        "prototype": {
                            "stable": True,
                            "head_revision": "003",
                            "acceptance_required": False,
                        }
                    }
                },
            },
        },
    }
    workspace = tmp_path / "workspace"
    (workspace / "scenarios/demo").mkdir(parents=True)

    worker._build_packet(assignment, workspace, tmp_path / "input")

    prompt = (tmp_path / "input/task.md").read_text(encoding="utf-8")
    assert "immutable design baseline is accepted Prototype revision 003" in prompt
    assert "never print either complete document" in prompt
    assert "Automation may add trace-only requirement_bindings" in prompt


def test_worker_prompt_adds_provider_contract_capsule_only_for_admitted_contract(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    contract_path = workspace / ".adaos_context" / "session" / "contract.json"
    contract_path.parent.mkdir(parents=True)
    contract_path.write_text(
        json.dumps(
            {
                "schema": "adaos.contract.operation_set.v1",
                "contract": "demo.metrics.v1",
                "capability": "demo.metrics",
                "candidate_role": "provider",
                "operations": {
                    "query": {
                        "input_schema": {"type": "object"},
                        "output_schema": {"type": "object"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (workspace / "skills" / "demo").mkdir(parents=True)
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    input_dir = tmp_path / "input"
    assignment = {
        "task_id": "task.provider-prompt",
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Implement the admitted query provider.",
                "development_context": {
                    "instruction_inputs": [
                        {
                            "path": ".adaos_context/session/contract.json",
                            "media_type": "application/json",
                            "content_digest": "sha256:" + "a" * 64,
                        }
                    ]
                },
            }
        },
    }

    worker._build_packet(assignment, workspace, input_dir)
    prompt = (input_dir / "task.md").read_text(encoding="utf-8")
    packet = json.loads((input_dir / "packet.json").read_text(encoding="utf-8"))

    assert "Exact executable provider contract bundle" in prompt
    assert '"contract": "demo.metrics.v1"' in prompt
    assert "adaos.builder.consumer_contract.v1" in {
        item["id"] for item in packet["prompt_rule_capsules"]
    }
    assert "adaos.research.scientific_handoff.v1" not in {
        item["id"] for item in packet["prompt_rule_capsules"]
    }


def test_contract_prompt_facets_select_research_rules_structurally() -> None:
    facets = worker_module._contract_prompt_facet_keys(
        {
            "contracts": [
                {
                    "contract": "adaos.research.runner.v1",
                    "domain_pack": "research.compatibility.v1",
                    "prompt_facets": [
                        "research_runner",
                        "scientific_handoff",
                        "initial_equivalence",
                    ],
                    "domain_conformance": {
                        "system_specification": {"required": True},
                        "initial_equivalence": {"required": True},
                    },
                }
            ]
        }
    )
    capsules = worker_module._selected_prompt_rule_capsules(
        target_type="skill",
        repair_hints={
            "facet_keys": facets,
            "domain_packs": ["research.compatibility.v1"],
        },
        context_packet={},
    )

    assert facets == [
        "initial_equivalence",
        "provider_operation_set",
        "research_runner",
        "scientific_handoff",
    ]
    assert [item["id"] for item in capsules] == [
        "adaos.builder.execution_boundary.v1",
        "adaos.skill.sdk_boundary.v1",
        "adaos.builder.consumer_contract.v1",
        "adaos.research.scientific_handoff.v1",
        "adaos.research.runner_input_policy.v1",
        "adaos.research.initial_equivalence.v1",
    ]


def test_worker_compiles_manifest_bound_workflow_definition(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    skill = _core_created_skill_fixture(repo_root, workspace / "skills", "demo")
    manifest_path = skill / "skill.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["workflow"] = {"manifest": "workflow.json"}
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    workflow_path = skill / "workflow.json"
    workflow_path.write_text("{}\n", encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=workspace / "skills",
        dev_scenarios_root=workspace / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"sparse_paths": ["skills/demo/"]},
    }

    invalid = worker._validate_workspace(assignment, workspace)

    assert invalid["ok"] is False
    assert any("workflow definition" in error for error in invalid["errors"])

    workflow_path.write_text(
        (
            repo_root
            / "src"
            / "adaos"
            / "services"
            / "builder"
            / "builder_change.workflow.json"
        ).read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    valid = worker._validate_workspace(assignment, workspace)

    assert valid["ok"] is True, valid["errors"]
    workflow_check = next(
        item for item in valid["checks"] if item.get("kind") == "workflow.definition.v1"
    )
    assert workflow_check["path"] == "skills/demo/workflow.json"
    assert workflow_check["definition_digest"].startswith("sha256:")


def test_worker_rejects_manifest_schema_errors_before_checkpoint(tmp_path):
    from adaos.services.skill.validation import validate_manifest_schema

    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    skill_root.mkdir(parents=True)
    manifest = {
        "name": "demo",
        "version": "0.1.0",
        "description": "Test",
        "entry": "handlers/main.py",
        "data_routes": [
            {
                "surface": "widget:items",
                "route": "tool",
                "tool": "list_items",
                "max_request_hz": 4,
                "preserve_last_value": True,
                "read_policy": {"mode": "explicit", "triggers": ["mount"]},
            }
        ],
    }
    (skill_root / "skill.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    checks, errors = [], []
    LocalSkillFactoryWorker._validate_skill_manifests(workspace, checks, errors)
    assert checks == [
        {"kind": "skill.manifest.schema", "path": "skills/demo/skill.yaml", "ok": False}
    ]
    assert len(errors) == len(validate_manifest_schema(manifest))
    assert any("Additional properties" in error for error in errors)
    assert any("max_request_hz" in error and "required" in error for error in errors)
    route = manifest["data_routes"][0]
    for key in ("max_request_hz", "preserve_last_value"):
        route["read_policy"][key] = route.pop(key)
    (skill_root / "skill.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    checks, errors = [], []
    LocalSkillFactoryWorker._validate_skill_manifests(workspace, checks, errors)
    assert errors == [], errors
    assert checks[0]["ok"] is True


def test_worker_requires_data_lifecycle_for_project_owned_skills(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    project_root = workspace / "projects" / "demo"
    skill_root = workspace / "skills" / "demo_runtime"
    project_root.mkdir(parents=True)
    skill_root.mkdir(parents=True)
    (project_root / "project.yaml").write_text(
        yaml.safe_dump(
            {
                "schema": "adaos.project.v1",
                "kind": "project",
                "id": "demo",
                "components": {
                    "owned": [{"ref": "skill:demo_runtime"}],
                    "dependencies": [{"ref": "skill:shared_runtime"}],
                },
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    manifest_path = skill_root / "skill.yaml"
    manifest_path.write_text(
        yaml.safe_dump({"name": "demo_runtime", "version": "0.1.0"}),
        encoding="utf-8",
    )
    checks: list[dict[str, object]] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_owned_skill_data_lifecycle(
        workspace, checks, errors
    )

    assert errors and "pinned data_lifecycle declaration" in errors[0]
    assert checks == [
        {
            "kind": "application.owned_skill_data_lifecycle.strict",
            "path": "skills/demo_runtime/skill.yaml",
            "project": "projects/demo/project.yaml",
            "component_ref": "skill:demo_runtime",
            "ok": False,
        }
    ]

    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["data_lifecycle"] = {
        "schema": "adaos.skill.data_lifecycle.v1",
        "execution": "native_tools",
        "databases": [],
    }
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8"
    )
    checks, errors = [], []

    LocalSkillFactoryWorker._validate_owned_skill_data_lifecycle(
        workspace, checks, errors
    )

    assert errors == []
    assert checks == [
        {
            "kind": "application.owned_skill_data_lifecycle.strict",
            "path": "skills/demo_runtime/skill.yaml",
            "project": "projects/demo/project.yaml",
            "component_ref": "skill:demo_runtime",
            "ok": True,
            "databases": [],
        }
    ]


def test_worker_requires_tool_effects_on_changed_skill_manifests(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    skill_root.mkdir(parents=True)
    manifest_path = skill_root / "skill.yaml"
    manifest = {
        "name": "demo",
        "version": "0.1.0",
        "tools": [
            {"name": "list_items", "input_schema": {"type": "object"}},
            {
                "name": "save_item",
                "input_schema": {"type": "object"},
                "side_effects": "local_write",
            },
        ],
    }
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    checks: list[dict[str, object]] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_changed_skill_tool_effects(
        workspace,
        checks,
        errors,
        changed_paths={"skills/demo/skill.yaml"},
    )

    assert checks == []
    assert errors and "list_items: missing side_effects" in errors[0]

    manifest["tools"][0]["side_effects"] = "read_only"
    manifest_path.write_text(yaml.safe_dump(manifest), encoding="utf-8")
    checks, errors = [], []
    LocalSkillFactoryWorker._validate_changed_skill_tool_effects(
        workspace,
        checks,
        errors,
        changed_paths={"skills/demo/skill.yaml"},
    )

    assert errors == []
    assert checks == [
        {
            "kind": "skill.public_tool_effects.strict",
            "path": "skills/demo/skill.yaml",
            "ok": True,
            "tools": 2,
        }
    ]


@pytest.mark.parametrize("changed_path", ["skills/demo/handlers/main.py", "skills/demo/skill.yaml"])
def test_builder_records_tool_only_activation_assessment_from_handler_source(
    tmp_path: Path,
    changed_path: str,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    handler = skill_root / "handlers" / "main.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "from adaos.sdk.core.decorators import tool\n"
        "@tool('ping', side_effects='none')\n"
        "def ping(_payload=None): return {'ok': True}\n",
        encoding="utf-8",
    )
    manifest_path = skill_root / "skill.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "version": "0.1.0",
                "tools": [{"name": "ping", "input_schema": {"type": "object"}}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    receipts = LocalSkillFactoryWorker._record_changed_skill_activation(
        workspace,
        changed_paths={changed_path},
    )
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    activation = manifest["runtime"]["activation"]

    assert receipts[0]["changed"] is True
    assert activation["mode"] == "on_demand"
    assert activation["startup_allowed"] is False
    assert activation["background_refresh"] is False
    assert activation["assessment"]["classification"] == "tool_only"
    assert activation["assessment"]["assessor"] == "builder.compiler"
    assert activation["assessment"]["handler_digest"].startswith("sha256:")

    checks: list[dict[str, object]] = []
    errors: list[str] = []
    LocalSkillFactoryWorker._validate_changed_skill_activation(
        workspace,
        checks,
        errors,
        changed_paths={"skills/demo/handlers/main.py", "skills/demo/skill.yaml"},
    )
    assert errors == []
    assert checks[0]["ok"] is True
    assert checks[0]["early_handler_import_required"] is False


@pytest.mark.parametrize("assessment", ["current", "stale", "legacy"])
def test_bounded_repair_validates_declared_activation_without_rewriting_manifest(
    tmp_path, monkeypatch, assessment
):
    workspace = tmp_path / "workspace"
    skill = workspace / "skills/demo"
    (skill / "handlers").mkdir(parents=True)
    handler = skill / "handlers/main.py"
    handler.write_text("def read(): return {'ok': True}\n", encoding="utf-8")
    manifest = skill / "skill.yaml"
    manifest.write_text("name: demo\nversion: 0.1.0\n", encoding="utf-8")
    changed = {"skills/demo/handlers/main.py"}
    if assessment != "legacy":
        LocalSkillFactoryWorker._record_changed_skill_activation(workspace, changed_paths=changed)
    if assessment == "stale":
        handler.write_text("def read(): return {'ok': False}\n", encoding="utf-8")
    before = manifest.read_bytes()
    worker = object.__new__(LocalSkillFactoryWorker)
    monkeypatch.setattr(worker, "_changed_from_baseline", lambda _workspace: changed)
    monkeypatch.setattr(worker, "_validate_workspace", lambda *_args: {"checks": [], "errors": []})

    result = worker._validate_builder_workspace({"constraints": {"mode": "dev_ticket_repair"}}, workspace)

    assert result["ok"] is (assessment != "stale")
    if assessment == "stale":
        assert "runtime.activation must match" in result["errors"][0]
    assert manifest.read_bytes() == before

    if assessment == "stale":
        owned_manifest = "skills/demo/skill.yaml"
        # An authorized manifest can follow its edited handler even if the
        # model touched only Python. The compiler owns the digest calculation.
        result = worker._validate_builder_workspace(
            {"constraints": {"mode": "dev_ticket_repair", "exact_changed_paths": [*changed, owned_manifest]}}, workspace,
        )
        assert result["ok"]
        import re
        compiled = manifest.read_bytes()
        assert compiled != before
        assert re.sub(rb"sha256:[0-9a-f]{64}", b"digest", compiled) == re.sub(
            rb"sha256:[0-9a-f]{64}", b"digest", before)
        changed.add(owned_manifest)
        manifest.write_bytes(b"# retained formatting\n" + before)
        result = worker._validate_builder_workspace(
            {"constraints": {"mode": "dev_ticket_repair", "exact_changed_paths": [owned_manifest]}}, workspace,
        )
        assert result["ok"]
        updated = manifest.read_bytes()
        assert updated != b"# retained formatting\n" + before
        assert re.sub(rb"sha256:[0-9a-f]{64}", b"digest", updated) == re.sub(
            rb"sha256:[0-9a-f]{64}", b"digest", b"# retained formatting\n" + before,
        )


def test_builder_records_subscriber_activation_and_rejects_stale_assessment(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    handler = skill_root / "handlers" / "main.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "from adaos.sdk.core.decorators import subscribe\n"
        "@subscribe('sys.ready')\n"
        "async def ready(_event): return None\n",
        encoding="utf-8",
    )
    manifest_path = skill_root / "skill.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "version": "0.1.0",
                "events": {"subscribe": ["obsolete.topic"]},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    LocalSkillFactoryWorker._record_changed_skill_activation(
        workspace,
        changed_paths={"skills/demo/handlers/main.py"},
    )
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    activation = manifest["runtime"]["activation"]
    assert manifest["events"]["subscribe"] == ["sys.ready"]
    assert activation["mode"] == "lazy"
    assert activation["startup_allowed"] is True
    assert activation["assessment"]["classification"] == "startup_event_subscriber"

    handler.write_text(
        handler.read_text(encoding="utf-8") + "\nVALUE = 1\n", encoding="utf-8"
    )
    checks: list[dict[str, object]] = []
    errors: list[str] = []
    LocalSkillFactoryWorker._validate_changed_skill_activation(
        workspace,
        checks,
        errors,
        changed_paths={"skills/demo/handlers/main.py"},
    )
    assert any("runtime.activation must match" in error for error in errors)
    assert checks[0]["ok"] is False


def test_builder_preserves_service_event_inventory_as_early_load_evidence(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "service_demo"
    handler = skill_root / "handlers" / "main.py"
    handler.parent.mkdir(parents=True)
    handler.write_text("VALUE = 1\n", encoding="utf-8")
    manifest_path = skill_root / "skill.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "name": "service_demo",
                "version": "0.1.0",
                "runtime": {"kind": "service"},
                "events": {"subscribe": ["mail.provider.changed"]},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    LocalSkillFactoryWorker._record_changed_skill_activation(
        workspace,
        changed_paths={"skills/service_demo/handlers/main.py"},
    )
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    assert manifest["events"]["subscribe"] == ["mail.provider.changed"]
    assert manifest["runtime"]["activation"]["mode"] == "lazy"
    assert (
        manifest["runtime"]["activation"]["assessment"]["classification"]
        == "event_subscriber"
    )

    checks: list[dict[str, object]] = []
    errors: list[str] = []
    LocalSkillFactoryWorker._validate_changed_skill_activation(
        workspace,
        checks,
        errors,
        changed_paths={"skills/service_demo/handlers/main.py"},
    )
    assert errors == []
    assert checks[0]["ok"] is True
    assert checks[0]["early_handler_import_required"] is True


def test_builder_retains_explicit_eager_service_policy_above_source_minimum(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "service_demo"
    handler = skill_root / "handlers" / "main.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "from adaos.sdk.core.decorators import subscribe\n"
        "@subscribe('sys.ready')\n"
        "async def ready(_event): return None\n",
        encoding="utf-8",
    )
    manifest_path = skill_root / "skill.yaml"
    manifest_path.write_text(
        yaml.safe_dump(
            {
                "name": "service_demo",
                "version": "0.1.0",
                "runtime": {
                    "kind": "service",
                    "activation": {
                        "mode": "eager",
                        "startup_allowed": True,
                        "background_refresh": True,
                    },
                },
                "events": {"subscribe": ["sys.ready"]},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )

    changed = {"skills/service_demo/skill.yaml"}
    first = LocalSkillFactoryWorker._record_changed_skill_activation(
        workspace, changed_paths=changed
    )
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    activation = manifest["runtime"]["activation"]

    assert first[0]["changed"] is True
    assert {key: activation[key] for key in (
        "mode", "startup_allowed", "background_refresh",
    )} == {
        "mode": "eager",
        "startup_allowed": True,
        "background_refresh": True,
    }
    assert "declared_activation_policy_retained" in activation["assessment"]["reasons"]

    second = LocalSkillFactoryWorker._record_changed_skill_activation(
        workspace, changed_paths=changed
    )
    checks: list[dict[str, object]] = []
    errors: list[str] = []
    LocalSkillFactoryWorker._validate_changed_skill_activation(
        workspace, checks, errors, changed_paths=changed
    )

    assert second[0]["changed"] is False
    assert errors == []
    assert checks[0]["ok"] is True


def test_worker_treats_browser_data_route_warnings_as_strict_errors(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "tools": [{"name": "list_items", "input_schema": {"type": "object"}}],
                "data_routes": [
                    {
                        "surface": "widget:items",
                        "route": "tool/details",
                        "tool": "list_items",
                        "first_paint": "empty list",
                        "recovery": "retry",
                        "guard_visibility": "show unavailable",
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_skill_data_routes(workspace, checks, errors)

    assert any("data_routes.budget_missing" in error for error in errors)
    assert any("data_routes.read_policy_missing" in error for error in errors)
    assert checks == []


def test_worker_rejects_same_skill_webui_action_for_undeclared_tool(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "tools": [{"name": "ping", "input_schema": {"type": "object"}}],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (skill_root / "webui.json").write_text(
        json.dumps(
            {
                "widgets": [
                    {
                        "id": "refresh",
                        "type": "ui.list",
                        "actions": [
                            {
                                "on": "click:refresh",
                                "type": "callSkill",
                                "target": "demo.refresh_usage",
                                "params": {},
                            }
                        ],
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_skill_webui_contracts(workspace, checks, errors)

    assert any("webui.action.skill_tool_unknown" in error for error in errors)
    assert checks == []


def test_worker_rejects_skill_manifest_that_runtime_dependency_policy_will_refuse(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "dependencies": ["torch>=2.2.0"],
                "tools": [],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_skill_dependency_isolation(
        workspace, checks, errors
    )

    assert any("runtime.dependencies.heavy_isolation" in error for error in errors)
    assert checks == []


def test_worker_enforces_structured_brief_provider_contract(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    skill_root = workspace / "skills" / "demo"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "demo",
                "provider_contracts": [
                    {
                        "contract": "example.runner.v1",
                        "capability": "example.runner",
                        "operations": ["prepare_attempt"],
                    }
                ],
                "tools": [
                    {"name": "prepare_attempt", "input_schema": {"type": "object"}}
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    assignment = {
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "contract_requirements": [
                            {
                                "id": "runner",
                                "role": "provider",
                                "contract": "example.runner.v1",
                                "capability": "example.runner",
                                "operations": ["prepare_attempt", "collect_attempt"],
                            }
                        ]
                    }
                )
            }
        }
    }
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_brief_contract_requirements(
        assignment, workspace, checks, errors
    )

    assert errors == [
        "implementation brief provider requirement runner is missing operations: collect_attempt"
    ]
    assert checks == []


def _document_contract_assignment(workspace: Path) -> dict:
    instruction = (
        workspace / ".adaos_context" / "dev-1" / "instructions" / "contract.json"
    )
    instruction.parent.mkdir(parents=True)
    instruction.write_text(
        json.dumps(
            {
                "schema": "adaos.contract.operation_set.v1",
                "contract": "example.runner.v1",
                "conformance_fixtures": [
                    {
                        "id": "bounded-output",
                        "kind": "document_set",
                        "required": True,
                        "required_documents": ["run_log.json", "index.json"],
                        "documents": {
                            "run_log.json": {
                                "type": "object",
                                "required": ["network"],
                                "properties": {
                                    "network": {
                                        "type": "object",
                                        "required": ["mode", "accessed"],
                                        "properties": {
                                            "mode": {"const": "offline"},
                                            "accessed": {"const": False},
                                        },
                                        "additionalProperties": False,
                                    }
                                },
                                "additionalProperties": False,
                            },
                            "index.json": {
                                "type": "object",
                                "required": ["files"],
                                "properties": {"files": {"type": "array"}},
                                "additionalProperties": False,
                            },
                        },
                    }
                ],
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "realize_request": {
            "artifacts": {
                "development_context": {
                    "instruction_inputs": [
                        {
                            "kind": "consumer_contract",
                            "media_type": "application/json",
                            "path": instruction.relative_to(workspace).as_posix(),
                        }
                    ]
                }
            }
        }
    }


def _operation_sequence_assignment(
    workspace: Path,
    *,
    omit_output: bool = False,
    mismatched_observation: bool = False,
    mismatched_cross_step: bool = False,
    returned_environment: dict[str, str] | None = None,
) -> dict:
    skill = workspace / "skills" / "sequence_provider"
    handlers = skill / "handlers"
    handlers.mkdir(parents=True)
    (skill / "skill.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "sequence_provider",
                "version": "0.1.0",
                "provider_contracts": [
                    {
                        "contract": "example.sequence.v1",
                        "capability": "example.sequence",
                        "operations": ["prepare", "collect", "verify"],
                    }
                ],
                "tools": [
                    {"name": "prepare", "entry": "handlers.main:prepare"},
                    {"name": "collect", "entry": "handlers.main:collect"},
                    {"name": "verify", "entry": "handlers.main:verify"},
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    (handlers / "main.py").write_text(
        "from __future__ import annotations\n"
        "import hashlib, json, os, sys\n"
        "from pathlib import Path\n"
        f"OMIT_OUTPUT = {omit_output!r}\n"
        "def prepare(request):\n"
        "    if request.get('provider') != 'sequence_provider':\n"
        "        raise ValueError('trusted candidate binding was not resolved')\n"
        "    root = Path(os.environ['ADAOS_SKILL_INTERNAL_DATA_ROOT']) / 'attempt'\n"
        "    root.mkdir(parents=True, exist_ok=True)\n"
        "    return {'command': [sys.executable, str(Path(__file__).resolve()), 'execute'], "
        "'working_directory': str(root), 'expected_outputs': ['result.json'], "
        f"'output_ref': str(root), 'environment': {dict(returned_environment or {})!r}}}\n"
        "def collect(output_ref):\n"
        "    path = Path(output_ref) / 'result.json'\n"
        "    raw = path.read_bytes()\n"
        "    digest = 'sha256:' + hashlib.sha256(raw).hexdigest()\n"
        f"    observed = {7 if mismatched_observation else 6}\n"
        "    return {'complete': True, 'artifacts': [{'uri': str(path), 'digest': digest}], "
        "'result': {'primary_metric': 6, 'evidence_class': 'workflow_smoke'}, "
        "'observations': [{'metric': {'name': 'primary_metric'}, 'value': observed, "
        "'evidence_role': 'workflow_smoke'}]}\n"
        "def verify(uri, digest):\n"
        "    path = Path(uri)\n"
        "    actual = 'sha256:' + hashlib.sha256(path.read_bytes()).hexdigest()\n"
        f"    return {{'ok': path.is_file() and actual == digest, "
        f"'metric': {7 if mismatched_cross_step else 6}}}\n"
        "if __name__ == '__main__' and len(sys.argv) > 1 and sys.argv[1] == 'execute':\n"
        "    if not OMIT_OUTPUT:\n"
        "        Path('result.json').write_text(json.dumps({'value': 6}) + '\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    instruction = (
        workspace / ".adaos_context" / "dev-sequence" / "instructions" / "contract.json"
    )
    instruction.parent.mkdir(parents=True)
    object_schema = {"type": "object", "additionalProperties": True}
    contract = {
        "schema": "adaos.contract.operation_set.v1",
        "contract": "example.sequence.v1",
        "capability": "example.sequence",
        "candidate_role": "provider",
        "operations": {
            "prepare": {
                "input_schema": {
                    "type": "object",
                    "required": ["request"],
                    "properties": {
                        "request": {
                            "type": "object",
                            "required": ["value", "provider"],
                            "properties": {
                                "value": {"const": 3},
                                "provider": {"const": "sequence_provider"},
                            },
                            "additionalProperties": False,
                        }
                    },
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "required": [
                        "command",
                        "working_directory",
                        "expected_outputs",
                        "output_ref",
                    ],
                    "properties": {
                        "command": {"type": "array"},
                        "working_directory": {"type": "string"},
                        "expected_outputs": {"type": "array"},
                        "output_ref": {"type": "string"},
                        "environment": {
                            "type": "object",
                            "additionalProperties": {"type": "string"},
                        },
                    },
                    "additionalProperties": False,
                },
            },
            "collect": {
                "input_schema": {
                    "type": "object",
                    "required": ["output_ref"],
                    "properties": {"output_ref": {"type": "string"}},
                    "additionalProperties": False,
                },
                "output_schema": object_schema,
            },
            "verify": {
                "input_schema": {
                    "type": "object",
                    "required": ["uri", "digest"],
                    "properties": {
                        "uri": {"type": "string"},
                        "digest": {"type": "string"},
                    },
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "required": ["ok", "metric"],
                    "properties": {
                        "ok": {"type": "boolean"},
                        "metric": {"type": "integer"},
                    },
                    "additionalProperties": False,
                },
            },
        },
        "conformance_fixtures": [
            {
                "id": "trusted-production-path",
                "kind": "operation_sequence",
                "required": True,
                "steps": [
                    {
                        "id": "prepare",
                        "kind": "operation",
                        "operation": "prepare",
                        "input": {
                            "request": {
                                "value": 3,
                                "provider": {"$candidate": "/skill_id"},
                            }
                        },
                    },
                    {
                        "id": "execute",
                        "kind": "execution_spec",
                        "source_step": "prepare",
                        "timeout_seconds": 10,
                    },
                    {
                        "id": "collect",
                        "kind": "operation",
                        "operation": "collect",
                        "input": {
                            "output_ref": {
                                "$bind": {"step": "prepare", "pointer": "/output_ref"}
                            }
                        },
                        "assert": [
                            {"pointer": "/complete", "equals": True},
                            {
                                "pointer": "/observations",
                                "contains": [
                                    {
                                        "pointer": "/metric/name",
                                        "equals": "primary_metric",
                                    },
                                    {
                                        "pointer": "/value",
                                        "equals_root_pointer": "/result/primary_metric",
                                    },
                                    {
                                        "pointer": "/evidence_role",
                                        "equals_root_pointer": "/result/evidence_class",
                                    },
                                ],
                            },
                        ],
                    },
                    {
                        "id": "verify",
                        "kind": "operation",
                        "operation": "verify",
                        "for_each": {
                            "$bind": {"step": "collect", "pointer": "/artifacts"}
                        },
                        "input": {
                            "uri": {"$item": "/uri"},
                            "digest": {"$item": "/digest"},
                        },
                        "assert": [
                            {"pointer": "/ok", "equals": True},
                            {
                                "pointer": "/metric",
                                "equals_step_pointer": {
                                    "step": "collect",
                                    "pointer": "/result/primary_metric",
                                },
                            },
                        ],
                    },
                ],
            }
        ],
    }
    instruction.write_text(json.dumps(contract, indent=2) + "\n", encoding="utf-8")
    return {
        "realize_request": {
            "artifacts": {
                "development_context": {
                    "instruction_inputs": [
                        {
                            "kind": "consumer_contract",
                            "media_type": "application/json",
                            "path": instruction.relative_to(workspace).as_posix(),
                        }
                    ]
                }
            }
        }
    }


def _operation_contract_assignment(
    workspace: Path,
    *,
    candidate_input_schema: dict,
    declared_operations: list[str] | None = None,
    candidate_role: str | None = None,
    candidate_capability: str = "example.probe",
) -> dict:
    instruction = (
        workspace / ".adaos_context" / "dev-ops" / "instructions" / "contract.json"
    )
    instruction.parent.mkdir(parents=True)
    contract_input = {
        "type": "object",
        "required": ["request"],
        "properties": {
            "request": {
                "type": "object",
                # JSON Schema object-required order is not semantic and an
                # autonomous author need not reproduce source formatting.
                "required": ["value", "schema"],
                "properties": {
                    "schema": {"const": "example.probe.v1"},
                    "value": {"type": "number"},
                },
                "additionalProperties": False,
            }
        },
        "additionalProperties": False,
    }
    contract_output = {
        "type": "object",
        "required": ["schema", "value"],
        "properties": {
            "schema": {"const": "example.probe_result.v1"},
            "value": {"type": "number"},
        },
        "additionalProperties": False,
    }
    operation_set = {
        "schema": "adaos.contract.operation_set.v1",
        "contract": "example.probe_provider.v1",
        "capability": "example.probe",
        "operations": {
            "implementation_probe": {
                "input_schema": contract_input,
                "output_schema": contract_output,
            }
        },
    }
    if candidate_role is not None:
        operation_set["candidate_role"] = candidate_role
    instruction.write_text(
        json.dumps(
            operation_set,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    skill = workspace / "skills" / "example_skill"
    skill.mkdir(parents=True)
    candidate_output = dict(contract_output)
    candidate_output["description"] = "Annotation differences are not ABI differences."
    (skill / "skill.yaml").write_text(
        yaml.safe_dump(
            {
                "name": "example_skill",
                "version": "0.1.0",
                "provider_contracts": [
                    {
                        "contract": "example.probe_provider.v1",
                        "capability": candidate_capability,
                        "operations": declared_operations
                        if declared_operations is not None
                        else ["implementation_probe"],
                    }
                ],
                "tools": [
                    {
                        "name": "implementation_probe",
                        "entry": "handlers.main:implementation_probe",
                        "input_schema": candidate_input_schema,
                        "output_schema": candidate_output,
                    }
                ],
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return {
        "realize_request": {
            "artifacts": {
                "development_context": {
                    "instruction_inputs": [
                        {
                            "kind": "consumer_contract",
                            "media_type": "application/json",
                            "path": instruction.relative_to(workspace).as_posix(),
                        }
                    ]
                }
            }
        }
    }


def test_worker_binds_provider_tool_schema_to_admitted_operation_contract(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    exact_input = {
        "type": "object",
        "required": ["request"],
        "properties": {
            "request": {
                "type": "object",
                "required": ["schema", "value"],
                "properties": {
                    "schema": {"const": "example.probe.v1"},
                    "value": {"type": "number"},
                },
                "additionalProperties": False,
            }
        },
        "additionalProperties": False,
        "description": "This annotation may differ from the consumer contract.",
    }
    assignment = _operation_contract_assignment(
        workspace, candidate_input_schema=exact_input
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_operation_schemas(
        assignment, workspace, checks, errors
    )

    assert errors == []
    assert checks == [
        {
            "kind": "admitted_contract.operation_schema",
            "contract": "example.probe_provider.v1",
            "operation": "implementation_probe",
            "path": "skills/example_skill/skill.yaml",
            "ok": True,
        }
    ]


def test_worker_rejects_flat_tool_input_for_wrapped_consumer_operation(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_contract_assignment(
        workspace,
        candidate_input_schema={
            "type": "object",
            "required": ["schema", "value"],
            "properties": {
                "schema": {"const": "example.probe.v1"},
                "value": {"type": "number"},
            },
            "additionalProperties": False,
        },
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_operation_schemas(
        assignment, workspace, checks, errors
    )

    assert checks == []
    assert len(errors) == 1
    assert "implementation_probe input_schema differs" in errors[0]
    assert "/properties missing keys ['request']" in errors[0]


def test_worker_requires_every_admitted_operation_in_provider_declaration(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_contract_assignment(
        workspace,
        candidate_input_schema={"type": "object"},
        declared_operations=[],
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_operation_schemas(
        assignment, workspace, checks, errors
    )

    assert checks == []
    assert errors == [
        "skills/example_skill/skill.yaml: provider contract example.probe_provider.v1 "
        "does not declare admitted operation implementation_probe"
    ]


def test_worker_requires_provider_for_provider_role_operation_set(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_contract_assignment(
        workspace,
        candidate_input_schema={"type": "object"},
        candidate_role="provider",
        candidate_capability="example.other",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_operation_schemas(
        assignment, workspace, checks, errors
    )

    assert checks == []
    assert errors == [
        "admitted operation set requires the candidate to provide contract "
        "example.probe_provider.v1 with capability example.probe, but no matching "
        "skill provider_contracts declaration exists"
    ]


def test_worker_allows_context_operation_set_without_provider(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_contract_assignment(
        workspace,
        candidate_input_schema={"type": "object"},
        candidate_role="context",
        candidate_capability="example.other",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_operation_schemas(
        assignment, workspace, checks, errors
    )

    assert errors == []
    assert checks == []


def test_worker_validates_admitted_contract_runtime_documents(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _document_contract_assignment(workspace)
    attempt = tmp_path / "runtime" / "attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "run_log.json").write_text(
        json.dumps(
            {
                "network": {
                    "mode": "offline",
                    "accessed": False,
                    "blocked_calls": [],
                }
            }
        ),
        encoding="utf-8",
    )
    (attempt / "index.json").write_text('{"files": []}\n', encoding="utf-8")
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_contract_documents(
        assignment,
        workspace,
        runtime_dir=tmp_path / "runtime",
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert "run_log.json at /network" in errors[0]
    assert "blocked_calls" in errors[0]


def test_worker_executes_consumer_owned_operation_sequence(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_sequence_assignment(workspace)
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._validate_admitted_contract_operation_sequences(
        assignment,
        workspace,
        runtime_dir=tmp_path / "runtime",
        checks=checks,
        errors=errors,
    )

    assert errors == []
    assert len(checks) == 1
    assert checks[0]["kind"] == "admitted_contract.operation_sequence"
    assert [item["id"] for item in checks[0]["steps"]] == [
        "prepare",
        "execute",
        "collect",
        "verify",
    ]
    assert (
        tmp_path / "runtime" / checks[0]["runtime_path"] / "attempt" / "result.json"
    ).is_file()


def test_worker_operation_sequence_detects_missing_execution_output(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_sequence_assignment(workspace, omit_output=True)
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._validate_admitted_contract_operation_sequences(
        assignment,
        workspace,
        runtime_dir=tmp_path / "runtime",
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert "execution_spec omitted exact expected outputs: result.json" in errors[0]


def test_worker_operation_sequence_reports_all_protected_environment_overrides(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_sequence_assignment(
        workspace,
        returned_environment={
            "PYTHONPATH": "candidate-path",
            "ADAOS_SKILL_INTERNAL_DATA_ROOT": "candidate-data",
        },
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._validate_admitted_contract_operation_sequences(
        assignment,
        workspace,
        runtime_dir=tmp_path / "runtime",
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert "protected environment keys" in errors[0]
    assert "ADAOS_SKILL_INTERNAL_DATA_ROOT" in errors[0]
    assert "PYTHONPATH" in errors[0]


def test_worker_operation_sequence_enforces_cross_field_array_invariant(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_sequence_assignment(workspace, mismatched_observation=True)
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._validate_admitted_contract_operation_sequences(
        assignment,
        workspace,
        runtime_dir=tmp_path / "runtime",
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert "contains no matching item" in errors[0]


def test_worker_operation_sequence_enforces_cross_step_invariant(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _operation_sequence_assignment(workspace, mismatched_cross_step=True)
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._validate_admitted_contract_operation_sequences(
        assignment,
        workspace,
        runtime_dir=tmp_path / "runtime",
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert "expected 6, got 7" in errors[0]


def test_worker_selects_newest_complete_contract_document_set(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _document_contract_assignment(workspace)
    runtime = tmp_path / "runtime"
    old = runtime / "attempt-old"
    old.mkdir(parents=True)
    (old / "run_log.json").write_text(
        '{"network": {"mode": "offline", "accessed": false, "blocked_calls": []}}\n',
        encoding="utf-8",
    )
    (old / "index.json").write_text('{"files": []}\n', encoding="utf-8")
    valid = runtime / "attempt-repair"
    valid.mkdir(parents=True)
    (valid / "run_log.json").write_text(
        '{"network": {"mode": "offline", "accessed": false}}\n',
        encoding="utf-8",
    )
    (valid / "index.json").write_text('{"files": []}\n', encoding="utf-8")
    newer = max(path.stat().st_mtime_ns for path in old.iterdir()) + 10_000_000
    for path in valid.iterdir():
        os.utime(path, ns=(newer, newer))
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_contract_documents(
        assignment,
        workspace,
        runtime_dir=runtime,
        checks=checks,
        errors=errors,
    )

    assert errors == []
    assert checks == [
        {
            "kind": "admitted_contract.document_set",
            "contract": "example.runner.v1",
            "fixture_id": "bounded-output",
            "runtime_path": "attempt-repair",
            "documents": ["run_log.json", "index.json"],
            "ok": True,
        }
    ]


def test_worker_requires_admitted_contract_document_set(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _document_contract_assignment(workspace)
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_contract_documents(
        assignment,
        workspace,
        runtime_dir=runtime,
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert errors[0].startswith(
        "admitted contract fixture example.runner.v1:bounded-output produced no complete "
        "runtime document set; required: run_log.json, index.json; trusted task runtime root: "
    )
    assert str(runtime.resolve()) in errors[0]
    assert "incomplete sets found: none" in errors[0]
    assert "outside ADAOS_TASK_RUNTIME_DIR are not admissible" in errors[0]


def test_worker_reports_incomplete_contract_document_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    assignment = _document_contract_assignment(workspace)
    runtime = tmp_path / "runtime"
    partial = runtime / "candidate-self-check" / "attempt-1"
    partial.mkdir(parents=True)
    (partial / "run_log.json").write_text(
        '{"network": {"mode": "offline", "accessed": false}}\n',
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_admitted_contract_documents(
        assignment,
        workspace,
        runtime_dir=runtime,
        checks=checks,
        errors=errors,
    )

    assert checks == []
    assert len(errors) == 1
    assert (
        "incomplete sets found: candidate-self-check/attempt-1=run_log.json"
        in errors[0]
    )


def test_workspace_validates_contract_output_from_codex_task_runtime(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    run_root = tmp_path / "run"
    workspace = run_root / "workspace"
    workspace.mkdir(parents=True)
    _core_created_skill_fixture(repo_root, workspace / "skills", "demo")
    assignment = _document_contract_assignment(workspace)
    assignment["target"] = {"type": "skill", "id": "demo"}
    attempt = run_root / "adaos-runtime" / "self-check" / "attempt-1"
    attempt.mkdir(parents=True)
    (attempt / "run_log.json").write_text(
        '{"network": {"mode": "offline", "accessed": false}}\n',
        encoding="utf-8",
    )
    (attempt / "index.json").write_text('{"files": []}\n', encoding="utf-8")
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )

    report = worker._validate_workspace(assignment, workspace)

    assert report["ok"] is True, report["errors"]
    contract_check = next(
        item
        for item in report["checks"]
        if item.get("kind") == "admitted_contract.document_set"
    )
    assert contract_check["runtime_path"] == "self-check/attempt-1"


def test_worker_rejects_tests_that_pin_checkpoint_owned_versions(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    tests_dir = workspace / "skills" / "demo" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_manifest.py").write_text(
        "def test_version(manifest):\n"
        "    assert manifest['version'] == '0.2.3'\n"
        "    assert manifest.get('updated_at') != '2026-01-01T00:00:00Z'\n",
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_tests_do_not_pin_checkpoint_metadata(
        workspace, checks, errors
    )

    assert any("manifest version" in error for error in errors)
    assert any("manifest updated_at" in error for error in errors)
    assert checks == []


def test_worker_allows_semantic_manifest_version_checks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    tests_dir = workspace / "scenarios" / "demo" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_manifest.py").write_text(
        "import re\n\n"
        "def test_version(manifest):\n"
        "    assert re.fullmatch(r'\\d+\\.\\d+\\.\\d+', manifest['version'])\n"
        "    assert manifest.get('updated_at')\n",
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_tests_do_not_pin_checkpoint_metadata(
        workspace, checks, errors
    )

    assert errors == []
    assert checks == [
        {
            "kind": "checkpoint_test_contract",
            "path": "scenarios/demo/tests/test_manifest.py",
            "ok": True,
        }
    ]


def test_worker_allows_exact_non_manifest_abi_versions(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    tests_dir = workspace / "scenarios" / "demo" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_layout.py").write_text(
        "def test_layout_version(page):\n    assert page['layout']['version'] == 2\n",
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_tests_do_not_pin_checkpoint_metadata(
        workspace, checks, errors
    )

    assert errors == []
    assert checks == [
        {
            "kind": "checkpoint_test_contract",
            "path": "scenarios/demo/tests/test_layout.py",
            "ok": True,
        }
    ]


def test_worker_rejects_package_tests_bound_to_development_context(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    test_path = workspace / "skills" / "demo" / "tests" / "test_context.py"
    test_path.parent.mkdir(parents=True)
    test_path.write_text(
        "from pathlib import Path\n\n"
        "def test_fixture():\n"
        "    assert (Path.cwd() / '.adaos_context' / 'devcal-001' / 'fixture.json').exists()\n",
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_tests_do_not_depend_on_development_context(
        workspace,
        checks,
        errors,
        changed_paths={"skills/demo/tests/test_context.py"},
    )

    assert checks == []
    assert len(errors) == 1
    assert "authoring-only" not in errors[0]
    assert ".adaos_context" in errors[0]


def test_worker_runs_generated_tests_from_package_shaped_projection(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "run" / "workspace"
    tests_dir = workspace / "skills" / "demo" / "tests"
    tests_dir.mkdir(parents=True)
    (workspace / ".adaos_context" / "session").mkdir(parents=True)
    (workspace / ".adaos_context" / "session" / "fixture.txt").write_text(
        "authoring-only",
        encoding="utf-8",
    )
    (tests_dir / "test_context.py").write_text(
        "from pathlib import Path\n\n"
        "def test_fixture():\n"
        "    assert (Path.cwd() / '.adaos_context' / 'session' / 'fixture.txt').exists()\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    checks: list[dict] = []
    errors: list[str] = []

    worker._run_generated_tests(workspace, checks, errors)

    assert checks[0]["kind"] == "pytest.packaged"
    assert checks[0]["ok"] is False
    assert any("packaged pytest failed" in error for error in errors)


def test_skill_package_checks_cannot_depend_on_sibling_scenario(tmp_path: Path) -> None:
    workspace = tmp_path / "run/workspace"
    tests = workspace / "skills/demo/tests"
    tests.mkdir(parents=True)
    scenario = workspace / "scenarios/example"
    scenario.mkdir(parents=True)
    (scenario / "webui.json").write_text("{}", encoding="utf-8")
    (tests / "test_sibling.py").write_text(
        "from pathlib import Path\n"
        "def test_sibling():\n"
        "    assert (Path(__file__).resolve().parents[3] / 'scenarios/example/webui.json').is_file()\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev/skills",
        dev_scenarios_root=tmp_path / "dev/scenarios",
    )
    checks, errors = [], []
    worker._run_generated_tests(workspace, checks, errors)
    assert errors and "packaged pytest failed" in errors[0]
    assert checks[0]["source_scope"] == "skill_package"
    assert checks[0]["ok"] is False
    assert (scenario / "webui.json").is_file()


def test_worker_records_budgeted_package_test_timeout_for_autonomous_repair(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "run" / "workspace"
    tests_dir = workspace / "skills" / "demo" / "tests"
    tests_dir.mkdir(parents=True)
    (tests_dir / "test_slow.py").write_text(
        "def test_slow():\n    assert True\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    assignment = {
        "realize_request": {
            "artifacts": {
                "development_context": {"execution_budget": {"max_wall_seconds": 10800}}
            }
        }
    }
    observed: dict[str, float] = {}

    def timeout_run(*_args, **kwargs):
        observed["timeout"] = float(kwargs["timeout"])
        raise subprocess.TimeoutExpired(
            cmd=["python", "-m", "pytest"],
            timeout=kwargs["timeout"],
            output="partial output",
        )

    monkeypatch.setattr(worker_module, "_run", timeout_run)
    checks: list[dict] = []
    errors: list[str] = []

    worker._run_generated_tests(
        workspace,
        checks,
        errors,
        assignment=assignment,
    )

    assert observed["timeout"] == 180.0
    assert checks == [
        {
            "kind": "pytest.packaged",
            "path": "skills/demo/tests",
            "source_scope": "skill_package",
            "ok": False,
            "status": "timeout",
            "timeout_seconds": 180,
            "validation_budget": {
                "schema": "adaos.builder.validation_budget.v1",
                "packaged_pytest_wall_seconds": 180,
                "source": "development_session.execution_budget",
                "execution_max_wall_seconds": 10800,
            },
            "output": "partial output",
        }
    ]
    assert errors == [
        "skills/demo/tests: packaged pytest timed out after 180 seconds: partial output"
    ]
    report = {"ok": False, "checks": checks, "errors": errors}
    assert worker_module.packaged_validation_timed_out(report)
    mixed = {**report, "errors": [*errors, "invalid manifest"]}
    assert not worker_module.packaged_validation_timed_out(mixed)
    assert (
        worker_module._generated_test_budget({})["packaged_pytest_wall_seconds"] == 60
    )


def test_worker_ignores_unchanged_baseline_version_pins(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    baseline_tests = workspace / "skills" / "dependency" / "tests"
    changed_tests = workspace / "skills" / "target" / "tests"
    baseline_tests.mkdir(parents=True)
    changed_tests.mkdir(parents=True)
    (baseline_tests / "test_manifest.py").write_text(
        "def test_version(manifest):\n    assert manifest['version'] == '0.1.0'\n",
        encoding="utf-8",
    )
    (changed_tests / "test_manifest.py").write_text(
        "import re\n\n"
        "def test_version(manifest):\n"
        "    assert re.fullmatch(r'\\d+\\.\\d+\\.\\d+', manifest['version'])\n",
        encoding="utf-8",
    )
    checks: list[dict] = []
    errors: list[str] = []

    LocalSkillFactoryWorker._validate_tests_do_not_pin_checkpoint_metadata(
        workspace,
        checks,
        errors,
        changed_paths={"skills/target/tests/test_manifest.py"},
    )

    assert errors == []
    assert checks == [
        {
            "kind": "checkpoint_test_contract",
            "path": "skills/target/tests/test_manifest.py",
            "ok": True,
        }
    ]


def test_worker_changed_paths_supports_single_commit_dirty_workspace(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    tracked = workspace / "tracked.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    tracked.write_text("changed\n", encoding="utf-8")
    (workspace / "new.txt").write_text("new\n", encoding="utf-8")

    scratch = workspace / ".tmp" / "test-artifacts"
    scratch.mkdir(parents=True)
    (scratch / "retouch.sqlite3").write_bytes(b"diagnostic-only")

    worker = object.__new__(LocalSkillFactoryWorker)

    assert worker._changed_from_baseline(workspace) == ["tracked.txt", "new.txt"]


def test_worker_changed_paths_differs_from_root_after_commit(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    subprocess.run(["git", "init"], cwd=workspace, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "test"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=workspace,
        check=True,
    )
    tracked = workspace / "tracked.txt"
    tracked.write_text("baseline\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "baseline"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )
    tracked.write_text("changed\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=workspace, check=True)
    subprocess.run(
        ["git", "commit", "-m", "result"],
        cwd=workspace,
        check=True,
        capture_output=True,
    )

    worker = object.__new__(LocalSkillFactoryWorker)

    assert worker._changed_from_baseline(workspace) == ["tracked.txt"]


@pytest.mark.parametrize(
    "failure_message",
    [
        "Codex token budget exceeded: observed 10 of 5 model tokens.",
        "Codex token safety cap exceeded: observed 2031327 of 2000000 billable_tokens tokens.",
    ],
)
@pytest.mark.parametrize("scope_rejection", [False, True])
def test_worker_restores_budget_stopped_candidate_for_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_message: str,
    scope_rejection: bool,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.budget-stopped"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text('{"value":"candidate"}', encoding="utf-8")
    # A preserved workspace made by an older worker has no scratch exclusion.
    # Diagnostics must not silently make its entire source candidate disappear.
    (previous_workspace / ".git" / "info" / "exclude").write_text("", encoding="utf-8")
    scratch = previous_workspace / ".tmp" / "native-review"
    scratch.mkdir(parents=True)
    (scratch / "retouch.sqlite3").write_bytes(b"retained diagnostic")
    continuation_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "standard_prompt_version": "test/1",
        "descriptor_discovery_profile": "test/1",
        "sdk_contract_digest": "sha256:test",
    }
    previous_assignment = {
        "task_id": source_task_id,
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {"continuation_contract": continuation_contract}
        },
    }
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(previous_assignment),
        encoding="utf-8",
    )
    failure_id = "failure.task.budget-stopped.test"
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": failure_id,
                    "message": failure_message,
                }
            ],
        },
    )

    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_contract": continuation_contract,
                "continuation_checkpoint": {
                    "mode": "resume_preserved_candidate" if scope_rejection else "validate_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": failure_id,
                    "continuation_contract": continuation_contract,
                    "source_continuation_contract": continuation_contract,
                },
            }
        },
    }

    if scope_rejection:
        def refuse(*args, **kwargs):
            raise ValueError("Codex changed paths outside the task scope: ['foreign.py']")
        monkeypatch.setattr(worker, "_validate_changed_paths", refuse)
        with pytest.raises(ValueError, match="Preserved candidate restoration refused"):
            worker._restore_continuation_candidate(assignment, workspace)
        assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == "baseline"
        return
    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["source_task_id"] == source_task_id
    assert restored["source_failure_message"]
    assert restored["changed_paths"] == ["skills/demo/webui.json"]
    assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == "candidate"
    assert not (workspace / ".tmp" / "native-review").exists()
    assert (scratch / "retouch.sqlite3").read_bytes() == b"retained diagnostic"


def test_worker_skips_candidate_already_absorbed_by_refreshed_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.absorbed-candidate"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text('{"value":"candidate"}', encoding="utf-8")
    contract = {"schema": "adaos.builder.continuation_contract.v1"}
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "skill", "id": "demo"},
                "forge": {"source_snapshot": {"digest": "sha256:old"}},
                "realize_request": {"artifacts": {"continuation_contract": contract}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.absorbed",
                    "message": "Codex token budget exceeded: observed 10 of 5 model tokens.",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"candidate"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"source_snapshot": {"digest": "sha256:new"}},
        "realize_request": {
            "artifacts": {
                "continuation_contract": contract,
                "continuation_checkpoint": {
                    "mode": "validate_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.absorbed",
                    "continuation_contract": contract,
                },
            }
        },
    }

    assert worker._restore_continuation_candidate(assignment, workspace) is None
    assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == "candidate"


@pytest.mark.parametrize("stop", ["cancelled", "expired"])
def test_worker_restores_explicit_stopped_candidate_for_full_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.cancelled-candidate"
    cancelled_at = "2026-10-16T00:01:00+00:00"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text('{"value":"candidate"}', encoding="utf-8")
    contract = {"schema": "adaos.builder.continuation_contract.v1"}
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "task_id": source_task_id,
                "target": {"type": "skill", "id": "demo"},
                "forge": {
                    "sparse_paths": ["skills/demo/"],
                    "source_snapshot": {"digest": "sha256:same"},
                },
                "realize_request": {
                    "artifacts": {"continuation_contract": contract}
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "task_id": source_task_id,
            "status": stop,
            "attempts": 1,
            stop + "_at": cancelled_at,
            "failure_history": [],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    identity = "cancelled:" + hashlib.sha256(
        f"{source_task_id}\0{cancelled_at}".encode("utf-8")
    ).hexdigest()
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_contract": contract,
                "continuation_checkpoint": {
                    "mode": "validate_preserved_candidate",
                    "model_policy": "forbid",
                    "source_task_id": source_task_id,
                    "reason": "operator_cancelled_revalidation",
                    "source_cancelled_at": cancelled_at,
                    "cancellation_identity": identity,
                    "continuation_contract": contract,
                },
            }
        },
    }

    if stop == "expired":
        (source_run / "runtime").mkdir()
        (source_run / "runtime" / "state.json").write_text(json.dumps({"status": "cancelled"}))
        (source_run / "output").mkdir()
        (source_run / "output" / "test_report.json").write_text(json.dumps({
            "ok": False, "checks": [{"kind": "pytest.packaged", "status": "timeout", "ok": False,
                                      "path": "skills/demo/tests", "timeout_seconds": 60}],
            "errors": ["skills/demo/tests: packaged pytest timed out after 60 seconds: ..."]}))
        checkpoint = assignment["realize_request"]["artifacts"]["continuation_checkpoint"]
        checkpoint.update(reason="expired_validation_timeout", source_expired_at="different-attempt")
        with pytest.raises(ValueError, match="not replayable"):
            worker._restore_continuation_candidate(assignment, workspace)
        checkpoint["source_expired_at"] = cancelled_at
    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["source_task_id"] == source_task_id
    assert restored["changed_paths"] == ["skills/demo/webui.json"]
    assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == "candidate"


def test_worker_resumes_blocking_feedback_from_materialized_snapshot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.materialized-feedback"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"candidate"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    contract = {"schema": "adaos.builder.continuation_contract.v1"}
    snapshot_digest = "sha256:" + "b" * 64
    (source_run / "input").mkdir(parents=True)
    (source_run / "runtime").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "skill", "id": "demo"},
                "forge": {"source_snapshot": {"digest": snapshot_digest}},
                "realize_request": {
                    "artifacts": {"continuation_contract": contract}
                },
            }
        ),
        encoding="utf-8",
    )
    (source_run / "runtime" / "codex-final.md").write_text(
        '```adaos-development-feedback\n'
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"Use runtime scope",'
        '"blocking":true,"target_refs":["skill:demo"]}]}\n```',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.materialized",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"candidate"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"source_snapshot": {"digest": snapshot_digest}},
        "realize_request": {
            "artifacts": {
                "continuation_contract": contract,
                "continuation_checkpoint": {
                    "mode": "resume_materialized_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.materialized",
                    "reason": "blocking_development_feedback",
                    "source_snapshot_digest": snapshot_digest,
                    "source_continuation_contract": contract,
                    "continuation_contract": contract,
                },
            }
        },
    }

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["mode"] == "resume_materialized_candidate"
    assert restored["changed_paths"] == []
    assert "Use runtime scope" in restored["blocking_feedback_message"]


@pytest.mark.parametrize("refreshed_contract", [False, True])
def test_worker_rejects_stale_materialized_snapshot_unless_new_contract_starts_fresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    refreshed_contract: bool,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.stale-materialized"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_workspace.mkdir(parents=True)
    (previous_workspace / "README.md").write_text("candidate", encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    contract = {"schema": "adaos.builder.continuation_contract.v1"}
    (source_run / "input").mkdir(parents=True)
    (source_run / "runtime").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "skill", "id": "demo"},
                "forge": {"source_snapshot": {"digest": "sha256:old"}},
                "realize_request": {
                    "artifacts": {"continuation_contract": contract}
                },
            }
        ),
        encoding="utf-8",
    )
    (source_run / "runtime" / "codex-final.md").write_text(
        '```adaos-development-feedback\n'
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"Blocked",'
        '"blocking":true,"target_refs":["skill:demo"]}]}\n```',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.stale",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    workspace.mkdir(parents=True)
    (workspace / "README.md").write_text("candidate", encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"source_snapshot": {"digest": "sha256:new"}},
        "realize_request": {
            "artifacts": {
                "continuation_contract": contract,
                "continuation_checkpoint": {
                    "mode": "resume_materialized_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.stale",
                    "reason": "blocking_development_feedback",
                    "source_snapshot_digest": "sha256:old",
                    "source_continuation_contract": contract,
                    "continuation_contract": contract,
                },
            }
        },
    }

    if refreshed_contract:
        updated_contract = {**contract, "sdk_contract_digest": "sha256:refreshed"}
        assignment["realize_request"]["artifacts"]["continuation_contract"] = updated_contract
        assignment["realize_request"]["artifacts"]["continuation_checkpoint"]["continuation_contract"] = updated_contract
        assert worker._restore_continuation_candidate(assignment, workspace) is None
        assert (workspace / "README.md").read_text(encoding="utf-8") == "candidate"
        return
    with pytest.raises(ValueError, match="materialized continuation source snapshot is stale"):
        worker._restore_continuation_candidate(assignment, workspace)


def test_candidate_absorption_accepts_only_compiled_skill_activation(
    tmp_path: Path,
) -> None:
    candidate = tmp_path / "candidate"
    current = tmp_path / "current"
    for root in (candidate, current):
        skill = root / "skills" / "demo"
        (skill / "handlers").mkdir(parents=True)
        (skill / "handlers" / "main.py").write_text(
            "from adaos.sdk.core.decorators import tool\n"
            "@tool(summary='Read demo', side_effects='none')\n"
            "def read_demo():\n"
            "    return {'ok': True}\n",
            encoding="utf-8",
        )
        (skill / "skill.yaml").write_text(
            "name: demo\n"
            "version: 1.0.0\n"
            "runtime:\n"
            "  python: '3.11'\n"
            "capabilities: []\n"
            "exports:\n"
            "  tools: []\n",
            encoding="utf-8",
        )

    LocalSkillFactoryWorker._record_changed_skill_activation(
        current,
        changed_paths={"skills/demo/handlers/main.py"},
    )
    changed_paths = [
        "skills/demo/handlers/main.py",
        "skills/demo/skill.yaml",
    ]

    assert LocalSkillFactoryWorker._candidate_paths_match_workspace(
        candidate,
        current,
        changed_paths,
    )

    manifest_path = current / "skills" / "demo" / "skill.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["capabilities"] = ["workspace.write"]
    manifest_path.write_text(
        yaml.safe_dump(manifest, sort_keys=False),
        encoding="utf-8",
    )
    assert not LocalSkillFactoryWorker._candidate_paths_match_workspace(
        candidate,
        current,
        changed_paths,
    )


@pytest.mark.parametrize(("continuation_mode", "current_value", "resumable"), [
    ("validate_preserved_candidate", "different", False),
    ("validate_preserved_candidate", "baseline", False),
    ("resume_preserved_candidate", "different", False),
    ("resume_preserved_candidate", "baseline", True),
])
def test_worker_rejects_divergent_candidate_after_snapshot_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    continuation_mode: str,
    current_value: str,
    resumable: bool,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.divergent-candidate"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text("baseline", encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text("candidate", encoding="utf-8")
    contract = {"schema": "adaos.builder.continuation_contract.v1"}
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "skill", "id": "demo"},
                "forge": {"source_snapshot": {"digest": "sha256:old"}},
                "realize_request": {"artifacts": {"continuation_contract": contract}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.divergent",
                    "message": "Codex token budget exceeded: observed 10 of 5 model tokens.",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text(current_value, encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "target": {"type": "skill", "id": "demo"},
        "forge": {"source_snapshot": {"digest": "sha256:new"}, "sparse_paths": ["skills/demo/"]},
        "realize_request": {
            "artifacts": {
                "continuation_contract": contract,
                "continuation_checkpoint": {
                    "mode": continuation_mode,
                    "source_task_id": source_task_id,
                    "failure_id": "failure.divergent",
                    "continuation_contract": contract,
                    "source_continuation_contract": contract,
                },
            }
        },
    }

    if resumable:
        restored = worker._restore_continuation_candidate(assignment, workspace)
        assert restored and restored["changed_paths"] == ["skills/demo/webui.json"]
        assert current_file.read_text(encoding="utf-8") == "candidate"
        return
    with pytest.raises(ValueError, match="source snapshot is stale"):
        worker._restore_continuation_candidate(assignment, workspace)


@pytest.mark.parametrize(
    "continuation_reason",
    [
        "deterministic_validation_failure",
        "publication_gate_validation_failure",
        "development_feedback_requalified",
        "manifest_scope_requalified_after_guard",
    ],
)
def test_worker_restores_candidate_after_deterministic_project_validation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    continuation_reason: str,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.validation-stopped"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text('{"value":"candidate"}', encoding="utf-8")
    candidate_digest = worker_module.selected_source_paths_digest(
        previous_workspace,
        ["skills/demo/webui.json"],
    )
    continuation_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "standard_prompt_version": "test/1",
        "descriptor_discovery_profile": "test/1",
        "sdk_contract_digest": "sha256:test",
    }
    previous_assignment = {
        "task_id": source_task_id,
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {"continuation_contract": continuation_contract}
        },
    }
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(previous_assignment),
        encoding="utf-8",
    )
    failure_id = "failure.validation"
    if continuation_reason == "development_feedback_requalified":
        (source_run / "runtime").mkdir()
        (source_run / "runtime" / "codex-final.md").write_text(
            '```adaos-development-feedback\n{"schema":"adaos.development_feedback_output.v1",'
            '"items":[{"category":"validation_gap","summary":"Browser not checked",'
            '"blocking":false,"target_refs":["adaos.sdk.access.require"]}]}\n```',
            encoding="utf-8",
        )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": failure_id,
                    "stage": "development_feedback"
                    if continuation_reason == "development_feedback_requalified"
                    else "deterministic_validation",
                    "message": (
                        "ValueError: development feedback target_refs are invalid"
                        if continuation_reason == "development_feedback_requalified"
                        else "RuntimeError: Generated project validation failed: "
                        "large declarative manifest rewrite is not admitted for "
                        "this bounded Builder task"
                        if continuation_reason
                        == "manifest_scope_requalified_after_guard"
                        else "RuntimeError: Generated project validation failed: "
                        "skills/demo/skill.yaml: data_routes.budget_missing"
                    ),
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_contract": continuation_contract,
                "continuation_checkpoint": {
                    "mode": "validate_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": failure_id,
                    "reason": continuation_reason,
                    "source_changed_paths": ["skills/demo/webui.json"],
                    "candidate_digest": candidate_digest,
                    "continuation_contract": continuation_contract,
                },
            }
        },
    }

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["source_task_id"] == source_task_id
    assert restored["changed_paths"] == ["skills/demo/webui.json"]
    assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == "candidate"

    if continuation_reason == "development_feedback_requalified":
        assert "Browser not checked" in restored["requalified_feedback_message"]
        final = source_run / "runtime" / "codex-final.md"
        final.write_text(
            final.read_text(encoding="utf-8").replace(
                '"blocking":false', '"blocking":true'
            ),
            encoding="utf-8",
        )
        with pytest.raises(ValueError, match="eligible preservation boundary"):
            worker._restore_continuation_candidate(assignment, workspace)


@pytest.mark.parametrize("failure_stage", ["model_execution", "workspace_preparing"])
def test_worker_restores_candidate_after_interrupted_model_execution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure_stage: str,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.interrupted-model"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "handler.py"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text("value = 1\n", encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text("value = 2\n", encoding="utf-8")
    continuation_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "standard_prompt_version": "test/1",
        "descriptor_discovery_profile": "test/1",
        "sdk_contract_digest": "sha256:test",
    }
    previous_assignment = {
        "task_id": source_task_id,
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {"continuation_contract": continuation_contract}
        },
    }
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(previous_assignment), encoding="utf-8"
    )
    failure_id = "failure.interrupted-model"
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": failure_id,
                    "stage": failure_stage,
                    "message": "Worker supervisor stopped before Codex turn completed",
                    "details": {
                        "classification": {
                            "schema": "adaos.builder.failure_classification.v1",
                            "failure_class": "platform_failure",
                            "candidate_checkpoint_ready": True,
                            "model_rerun_required": True,
                            "recovery_mode": "resume_preserved_candidate",
                        }
                    },
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "handler.py"
    current_file.parent.mkdir(parents=True)
    current_file.write_text("value = 1\n", encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_contract": continuation_contract,
                "continuation_checkpoint": {
                    "mode": "resume_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": failure_id,
                    "reason": "interrupted_model_execution",
                    "source_changed_paths": ["skills/demo/handler.py"],
                    "source_continuation_contract": continuation_contract,
                    "continuation_contract": continuation_contract,
                },
            }
        },
    }

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["mode"] == "resume_preserved_candidate"
    assert restored["source_task_id"] == source_task_id
    assert restored["changed_paths"] == ["skills/demo/handler.py"]
    assert current_file.read_text(encoding="utf-8") == "value = 2\n"


def test_worker_resumes_blocked_candidate_across_contract_delta(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.blocked-candidate"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text('{"value":"partial-candidate"}', encoding="utf-8")
    source_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:old",
    }
    current_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:new",
    }
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "skill", "id": "demo"},
                "forge": {"source_snapshot": {"digest": "sha256:same"}},
                "realize_request": {
                    "artifacts": {"continuation_contract": source_contract}
                },
            }
        ),
        encoding="utf-8",
    )
    (source_run / "runtime").mkdir()
    (source_run / "runtime" / "codex-final.md").write_text(
        "Initial turn completed before deterministic validation.",
        encoding="utf-8",
    )
    (source_run / "output").mkdir()
    (source_run / "output" / "last_message.md").write_text(
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"Contract delta required",'
        '"blocking":true,"target_refs":["sdk:demo.show"]}]}\n```',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.blocked",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_contract": current_contract,
                "continuation_checkpoint": {
                    "mode": "resume_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.blocked",
                    "reason": "blocking_development_feedback",
                    "source_changed_paths": ["skills/demo/webui.json"],
                    "source_continuation_contract": source_contract,
                    "continuation_contract": current_contract,
                },
            }
        },
    }

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["mode"] == "resume_preserved_candidate"
    assert "Contract delta required" in restored["blocking_feedback_message"]
    assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == (
        "partial-candidate"
    )


@pytest.mark.parametrize("converted_ui_delta", [False, True, "already_resuming"])
def test_worker_defers_manifest_rewrite_guard_for_resumable_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    converted_ui_delta: bool | str,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.blocked-manifest"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "skill.yaml"
    previous_file.parent.mkdir(parents=True)
    baseline = "\n".join(f"tool_{index}: baseline" for index in range(300)) + "\n"
    candidate = "\n".join(f"replacement_{index}: candidate" for index in range(300)) + "\n"
    previous_file.write_text(baseline, encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text(candidate, encoding="utf-8")
    source_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:old",
    }
    current_contract = {
        "schema": "adaos.builder.continuation_contract.v1",
        "sdk_contract_digest": "sha256:new",
    }
    if converted_ui_delta:
        current_contract = dict(source_contract)
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "skill", "id": "demo"},
                "forge": {"source_snapshot": {"digest": "sha256:same"}},
                "realize_request": {
                    "artifacts": {"continuation_contract": source_contract}
                },
            }
        ),
        encoding="utf-8",
    )
    (source_run / "runtime").mkdir()
    (source_run / "runtime" / "codex-final-repair-1.md").write_text(
        "```adaos-development-feedback\n"
        '{"schema":"adaos.development_feedback_output.v1","items":['
        '{"category":"insufficient_context","summary":"Baseline required",'
        '"blocking":true,"target_refs":["skill:demo"]}]}\n```',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.blocked",
                    "stage": "development_feedback",
                    "message": "Automation blocked by reported development feedback",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "skill.yaml"
    current_file.parent.mkdir(parents=True)
    current_file.write_text(baseline, encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "execution_budget": {"max_model_tokens": 4096},
                "continuation_contract": current_contract,
                "continuation_checkpoint": {
                    "mode": "resume_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.blocked",
                    "reason": "blocking_development_feedback",
                    "source_changed_paths": ["skills/demo/skill.yaml"],
                    "source_continuation_contract": source_contract,
                    "continuation_contract": current_contract,
                },
            }
        },
    }

    if converted_ui_delta:
        from adaos.services.builder.automation import _checkpoint_for_ui_delta
        checkpoint = assignment["realize_request"]["artifacts"]["continuation_checkpoint"]
        checkpoint["mode"] = "resume_preserved_candidate" if converted_ui_delta == "already_resuming" else "validate_preserved_candidate"
        del checkpoint["source_continuation_contract"]
        assignment["realize_request"]["artifacts"]["continuation_checkpoint"] = _checkpoint_for_ui_delta(
            checkpoint, explicit_ui_delta=True
        )
    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is not None
    assert restored["mode"] == "resume_preserved_candidate"
    assert current_file.read_text(encoding="utf-8") == candidate
    with pytest.raises(ValueError, match="large declarative manifest rewrite"):
        worker._validate_changed_paths(
            assignment,
            ["skills/demo/skill.yaml"],
            workspace=workspace,
        )


def test_worker_defers_accepted_ui_guard_only_while_restoring_resumable_candidate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.incomplete-ui-candidate"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "scenarios" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_file.write_text('{"value":"incomplete"}', encoding="utf-8")
    contract = {"schema": "adaos.builder.continuation_contract.v1"}
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(
            {
                "target": {"type": "scenario", "id": "demo"},
                "forge": {"source_snapshot": {"digest": "sha256:same"}},
                "realize_request": {
                    "artifacts": {"continuation_contract": contract}
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, _task_id: {
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.incomplete-ui",
                    "message": "Codex token budget exceeded: observed 10 of 5 model tokens.",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "scenarios" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "target": {"type": "scenario", "id": "demo"},
        "forge": {
            "sparse_paths": ["scenarios/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_contract": contract,
                "continuation_checkpoint": {
                    "mode": "resume_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.incomplete-ui",
                    "continuation_contract": contract,
                    "source_continuation_contract": contract,
                },
            }
        },
    }

    def reject_incomplete_surface(*_args: Any, **_kwargs: Any) -> None:
        raise ValueError("accepted semantic UI surface remains incomplete")

    monkeypatch.setattr(worker, "_validate_accepted_webui_surface", reject_incomplete_surface)

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored and restored["mode"] == "resume_preserved_candidate"
    assert current_file.read_text(encoding="utf-8") == '{"value":"incomplete"}'
    with pytest.raises(ValueError, match="accepted semantic UI surface remains incomplete"):
        worker._validate_changed_paths(
            assignment,
            ["scenarios/demo/webui.json"],
            workspace=workspace,
        )


def test_worker_ignores_budget_stopped_continuation_without_source_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.discovery-only"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    previous_file = previous_workspace / "skills" / "demo" / "webui.json"
    previous_file.parent.mkdir(parents=True)
    previous_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    previous_assignment = {
        "task_id": source_task_id,
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
    }
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(previous_assignment),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": "failure.discovery-only",
                    "message": "Codex token budget exceeded: observed 10 of 5 model tokens.",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "forge": {
            "sparse_paths": ["skills/demo/"],
            "source_snapshot": {"digest": "sha256:same"},
        },
        "realize_request": {
            "artifacts": {
                "continuation_checkpoint": {
                    "mode": "validate_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": "failure.discovery-only",
                }
            }
        },
    }

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is None
    assert json.loads(current_file.read_text(encoding="utf-8"))["value"] == "baseline"


def test_worker_discards_budget_candidate_outside_exact_repair_files(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        runs_root=tmp_path / "runs",
    )
    source_task_id = "task.outside-envelope"
    source_run = worker.runs_root / source_task_id
    previous_workspace = source_run / "workspace"
    allowed = previous_workspace / "skills" / "demo" / "webui.json"
    allowed.parent.mkdir(parents=True)
    allowed.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(previous_workspace, "realize/source")
    proposal = previous_workspace / "docs" / "requirements" / "core_request.md"
    proposal.parent.mkdir(parents=True)
    proposal.write_text("SDK proposal", encoding="utf-8")
    previous_assignment = {
        "task_id": source_task_id,
        "target": {"type": "skill", "id": "demo"},
        "forge": {"source_snapshot": {"digest": "sha256:same"}},
    }
    (source_run / "input").mkdir(parents=True)
    (source_run / "input" / "assignment.json").write_text(
        json.dumps(previous_assignment),
        encoding="utf-8",
    )
    failure_id = "failure.outside-envelope"
    monkeypatch.setattr(
        SkillFactoryService,
        "read_task",
        lambda _self, task_id: {
            "task_id": task_id,
            "status": "failed",
            "failure_history": [
                {
                    "failure_id": failure_id,
                    "message": "Codex token budget exceeded: observed 20 of 10 tokens.",
                }
            ],
        },
    )
    workspace = tmp_path / "current"
    current_file = workspace / "skills" / "demo" / "webui.json"
    current_file.parent.mkdir(parents=True)
    current_file.write_text('{"value":"baseline"}', encoding="utf-8")
    worker._init_git_workspace(workspace, "realize/current")
    assignment = {
        "task_id": "task.current",
        "target": {"type": "skill", "id": "demo"},
        "constraints": {
            "mode": "dev_ticket_repair",
            "exact_changed_paths": ["skills/demo/webui.json"],
        },
        "forge": {"source_snapshot": {"digest": "sha256:same"}},
        "realize_request": {
            "artifacts": {
                "continuation_checkpoint": {
                    "mode": "validate_preserved_candidate",
                    "source_task_id": source_task_id,
                    "failure_id": failure_id,
                }
            }
        },
    }

    restored = worker._restore_continuation_candidate(assignment, workspace)

    assert restored is None
    assert not (workspace / "docs").exists()


@pytest.mark.parametrize("extension_name", ["openai.chatgpt-26.7.0-win32-x64", "openai.chatgpt-26.51007.21434"])
def test_codex_executor_discovers_vscode_bundled_cli(
    monkeypatch, tmp_path: Path, extension_name: str
) -> None:
    executable = (
        tmp_path
        / ".vscode"
        / "extensions"
        / extension_name
        / "bin"
        / "windows-x86_64"
        / "codex.exe"
    )
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"")
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("ADAOS_CODEX_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")

    assert SubprocessCodexExecutor()._resolve_executable() == str(executable.resolve())


def test_codex_executor_prefers_newest_bundled_cli_and_explicit_override(
    monkeypatch, tmp_path: Path
) -> None:
    old = tmp_path / ".vscode/extensions/openai.chatgpt-26.7.0-win32-x64/bin/windows-x86_64/codex.exe"
    current = tmp_path / ".vscode/extensions/openai.chatgpt-26.51007.21434/bin/windows-x86_64/codex.exe"
    for executable, timestamp in [(old, 1000), (current, 2000)]:
        executable.parent.mkdir(parents=True)
        executable.write_bytes(b"")
        os.utime(executable, (timestamp, timestamp))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("ADAOS_CODEX_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")

    assert SubprocessCodexExecutor()._resolve_executable() == str(current.resolve())
    monkeypatch.setenv("ADAOS_CODEX_EXECUTABLE", str(old))
    assert SubprocessCodexExecutor()._resolve_executable() == str(old.resolve())


def test_codex_executor_reports_actionable_missing_cli(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("ADAOS_CODEX_EXECUTABLE", raising=False)
    monkeypatch.setenv("PATH", "")

    with pytest.raises(RuntimeError, match="ADAOS_CODEX_EXECUTABLE"):
        SubprocessCodexExecutor()._resolve_executable()


@pytest.mark.parametrize(
    ("declared_attempts", "expected_calls", "expected_ok"),
    [(None, 2, True), (1, 1, False)],
)
def test_worker_respects_model_attempt_budget_during_validation_repair(
    tmp_path: Path,
    declared_attempts: int | None,
    expected_calls: int,
    expected_ok: bool,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _scenario(dev_scenarios, "recipe_book")
    _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    factory = SkillFactoryService(state_dir=state_dir)
    artifacts: dict[str, object] = {"companion_skill_ids": ["recipe_book_skill"]}
    if declared_attempts is not None:
        artifacts["execution_budget"] = {"max_attempts": declared_attempts}
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": artifacts,
            "repo": {
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"]
            },
        }
    )
    calls: list[str] = []
    original_handler: list[str] = []

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        calls.append(prompt)
        handler = workspace / "skills" / "recipe_book_skill" / "handlers" / "main.py"
        if len(calls) == 1:
            original_handler.append(handler.read_text(encoding="utf-8"))
            handler.unlink()
        else:
            handler.parent.mkdir(parents=True, exist_ok=True)
            handler.write_text(original_handler[0] + "\n# repaired\n", encoding="utf-8")
        return CodexRunResult(returncode=0, final_message="done")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=1,
    )

    result = worker.run_once()

    assert result["ok"] is expected_ok, result
    assert len(calls) == expected_calls
    if expected_calls == 2:
        assert "Deterministic validation repair" in calls[1]
        assert "required file missing" in calls[1]


@pytest.mark.parametrize("retained", [False, True])
def test_worker_returns_core_escalation_without_validating_unchanged_project(
    tmp_path: Path, retained: bool,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _core_created_skill_fixture(repo_root, dev_skills, "boundary_skill")
    factory = SkillFactoryService(state_dir=state_dir)
    checkpoint = {"mode": "resume_preserved_candidate", "source_task_id": "task.saved"}
    factory.submit_realize_request(
        {
            "target": {"type": "skill", "id": "boundary_skill"},
            "constraints": {"mode": "dev_ticket_repair", "minimal_diff": True},
            "artifacts": {"continuation_checkpoint": checkpoint} if retained else {},
            "repo": {"sparse_paths": ["skills/boundary_skill/"]},
        }
    )

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:
        assert "## Dev Ticket repair constraints" in prompt
        assert "## Final response contract" in prompt
        assert "adaos-development-escalation" in prompt
        return CodexRunResult(
            returncode=0,
            final_message="""The required subscription metering contract is not public.

```adaos-development-escalation
{"schema":"adaos.development_escalations.v1","items":[{"kind":"core_capability_request","summary":"Expose subscription token usage","component_ref":"core:sdk.subscription","desired_contract":"Read current plan token use and remaining allowance.","impact":"blocker","motivation":"Render real subscription usage through public SDK only.","observed_limitation":"The public quota API exposes transport quotas only.","rejected_workarounds":[{"approach":"Read Root state","reason":"Project code cannot use private core state."}]}]}
```""",
        )

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
    )

    def fail_validation(*args, **kwargs):
        raise AssertionError("unchanged project validation must be skipped")

    worker._validate_workspace = fail_validation  # type: ignore[method-assign]
    worker._sync_artifacts = fail_validation  # type: ignore[method-assign]
    if retained:
        def restore(assignment, workspace):
            path = "skills/boundary_skill/handlers/main.py"
            previous = tmp_path / "runs" / "task.saved" / "workspace" / path
            previous.parent.mkdir(parents=True)
            previous.write_text((workspace / path).read_text(encoding="utf-8") + "\n# retained candidate\n", encoding="utf-8")
            shutil.copy2(previous, workspace / path)
            return {**checkpoint, "changed_paths": [path]}
        worker._restore_continuation_candidate = restore

    result = worker.run_once()

    assert result["ok"] is True, result
    assert result["result"]["no_source_change"] is True
    assert result["result"]["changed_paths"] == []
    assert result["result"]["execution_strategy"] == "core_capability_escalation"
    assert result["result"]["development_escalations"][0]["component_ref"] == (
        "core:sdk.subscription"
    )


@pytest.mark.parametrize("change", ["unchanged", "edited", "reverted", "added", "deleted", "different_source"])
def test_escalation_compares_retained_source_with_its_admitted_checkpoint(tmp_path, change):
    worker = object.__new__(LocalSkillFactoryWorker)
    worker.runs_root = tmp_path
    workspace = tmp_path / "task.new" / "workspace"
    predecessor = tmp_path / "task.old" / "workspace"
    workspace.mkdir(parents=True)
    predecessor.mkdir(parents=True)
    (workspace.parent / "runtime").mkdir()
    checkout = {"mode":"resume_preserved_candidate", "source_task_id":"task.old"}
    request = {"task_id":"task.new","realize_request":{"artifacts":{"continuation_checkpoint":checkout}}}
    (workspace.parent / "runtime" / "continuation.json").write_text(json.dumps({**checkout,"changed_paths":["app.py"]}))
    (predecessor / "app.py").write_text("print('retained')")
    shutil.copy2(predecessor / "app.py", workspace / "app.py")
    changed = ["app.py"]
    if change == "edited":
        (workspace / "app.py").write_text("print('other')")
    elif change == "reverted":
        changed = []
    elif change == "added":
        changed.append("other.py")
    elif change == "deleted":
        (workspace / "app.py").unlink()
    elif change == "different_source":
        checkout["source_task_id"] = "task.foreign"
    assert worker._escalation_source_unchanged(request, workspace, changed) == (change == "unchanged")


def test_worker_reasks_codex_to_repair_source_boundary_violation(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _scenario(dev_scenarios, "recipe_book")
    _core_created_skill_fixture(repo_root, dev_skills, "recipe_book_skill")
    factory = SkillFactoryService(state_dir=state_dir)
    factory.submit_realize_request(
        {
            "target": {"type": "scenario", "id": "recipe_book"},
            "artifacts": {"companion_skill_ids": ["recipe_book_skill"]},
            "repo": {
                "sparse_paths": ["scenarios/recipe_book/", "skills/recipe_book_skill/"]
            },
        }
    )
    calls: list[str] = []

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        calls.append(prompt)
        runtime_file = workspace / ".adaos_validation_base" / "state" / "adaos.db"
        if len(calls) == 1:
            runtime_file.parent.mkdir(parents=True)
            runtime_file.write_text("ephemeral", encoding="utf-8")
        else:
            runtime_file.unlink()
            runtime_file.parent.rmdir()
            runtime_file.parent.parent.rmdir()
        return CodexRunResult(returncode=0, final_message="done")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=1,
    )

    result = worker.run_once()

    assert result["ok"] is True, result
    assert len(calls) == 2
    assert "Deterministic validation repair" in calls[1]
    assert "outside the task scope" in calls[1]


def test_worker_isolates_generated_test_side_effects_from_candidate_source(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    dev_skills = tmp_path / "dev" / "skills"
    dev_scenarios = tmp_path / "dev" / "scenarios"
    dev_skills.mkdir(parents=True)
    _core_created_skill_fixture(repo_root, dev_skills, "boundary_skill")
    factory = SkillFactoryService(state_dir=state_dir)
    submitted = factory.submit_realize_request(
        {
            "target": {"type": "skill", "id": "boundary_skill"},
            "repo": {"sparse_paths": ["skills/boundary_skill/"]},
        }
    )
    calls: list[str] = []

    def fake_codex(*, workspace: Path, prompt: str, output_dir: Path) -> CodexRunResult:  # noqa: ARG001
        calls.append(prompt)
        test_file = (
            workspace / "skills" / "boundary_skill" / "tests" / "test_side_effect.py"
        )
        test_file.parent.mkdir(parents=True, exist_ok=True)
        escaped = workspace / "escaped-validation.txt"
        if len(calls) == 1:
            test_file.write_text(
                "from pathlib import Path\n\n"
                "def test_side_effect():\n"
                "    (Path.cwd() / 'escaped-validation.txt').write_text('runtime', encoding='utf-8')\n",
                encoding="utf-8",
            )
        else:
            test_file.write_text(
                "def test_side_effect():\n    assert True\n", encoding="utf-8"
            )
            escaped.unlink(missing_ok=True)
        return CodexRunResult(returncode=0, final_message="done")

    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=dev_skills,
        dev_scenarios_root=dev_scenarios,
        runs_root=tmp_path / "runs",
        executor=fake_codex,
        max_repair_attempts=1,
    )

    result = worker.run_once()

    assert result["ok"] is True, result
    assert len(calls) == 1
    run_root = tmp_path / "runs" / submitted["task"]["task_id"]
    assert (
        result["result"]["local_run_ref"]
        == f"skill-factory-run:{submitted['task']['task_id']}"
    )
    assert not (run_root / "workspace" / "escaped-validation.txt").exists()
    assert not (run_root / "package-validation").exists()


def test_worker_reports_progress_to_automation_callback(tmp_path: Path) -> None:
    reported: list[tuple[str, dict]] = []
    projected: list[tuple[str, str, str]] = []

    class _Factory:
        def report_progress(self, task_id, payload):
            reported.append((task_id, dict(payload)))

    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=tmp_path / "repo",
        dev_skills_root=tmp_path / "skills",
        dev_scenarios_root=tmp_path / "scenarios",
        progress_callback=lambda task_id, status, message: projected.append(
            (task_id, status, message)
        ),
    )
    worker.factory = _Factory()

    worker._progress("task.1", "tests_running", "Running validation")

    assert reported == [
        (
            "task.1",
            {
                "node_id": "devnode.local-codex",
                "status": "tests_running",
                "stage": "tests_running",
                "message": "Running validation",
            },
        )
    ]
    assert projected == [("task.1", "tests_running", "Running validation")]


def test_worker_admits_exact_bindings_for_incremental_scenario_automation(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    project_id = "existing_app"
    companion = "existing_app_skill"
    workspace = tmp_path / "workspace"
    (workspace / "scenarios" / project_id).mkdir(parents=True)
    (workspace / "skills" / companion).mkdir(parents=True)
    (workspace / "scenarios" / project_id / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    (workspace / "skills" / companion / "skill.yaml").write_text(
        "name: existing_app_skill\nversion: 0.1.0\n",
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.incremental",
        "target": {"type": "scenario", "id": project_id},
        "forge": {
            "sparse_paths": [
                f"scenarios/{project_id}/",
                f"skills/{companion}/",
            ]
        },
        "realize_request": {
            "artifacts": {
                "companion_skill_ids": [companion],
                "implementation_brief": "Add one durable production attachment.",
                "context_packet": {
                    "schema": "adaos.builder.context_packet.v1",
                    "artifacts": {
                        "prototype": {
                            "acceptance": {
                                "schema": "adaos.builder.prototype_acceptance.v1",
                                "decision": "accepted",
                                "revision": "002",
                                "prototype_resources": [],
                            }
                        }
                    },
                },
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    packet = worker._build_packet(assignment, workspace, tmp_path / "input")

    assert packet["prototype_resource_handoff"] is None
    bindings_path = tmp_path / "input" / "implementation-bindings.json"
    bindings = json.loads(bindings_path.read_text(encoding="utf-8"))
    contract = bindings["contracts"]["production_attachment"]
    assert packet["implementation_bindings_ref"] == bindings_path.resolve().as_posix()
    assert contract["upload_tool"]["manifest"]["permissions"] == [
        "storage.blob",
        "workspace.write",
    ]
    assert contract["read_tool"]["manifest"]["permissions"] == [
        "storage.blob",
        "workspace.read",
    ]
    assert contract["upload_tool"]["manifest"]["side_effects"] == "local_write"
    assert contract["read_tool"]["manifest"]["side_effects"] == "read_only"
    prompt = (tmp_path / "input" / "task.md").read_text(encoding="utf-8")
    assert "Exact Automation binding contract" in prompt
    assert bindings_path.resolve().as_posix() in prompt
    assert hashlib.sha256(bindings_path.read_bytes()).hexdigest() in prompt
    assert "never use `rg`" in prompt
    assert "never print/search all" in prompt


def test_worker_admits_ui_bindings_for_bounded_webui_repair(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    project_id = "existing_app"
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / project_id
    scenario_root.mkdir(parents=True)
    (scenario_root / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.webui-repair-bindings",
        "target": {"type": "scenario", "id": project_id},
        "forge": {"sparse_paths": [f"scenarios/{project_id}/"]},
        "constraints": {
            "mode": "dev_ticket_repair",
            "minimal_diff": True,
            "exact_changed_paths": [f"scenarios/{project_id}/webui.json"],
        },
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": (
                            "adaos.dev_ticket.autonomous_repair_package_brief.v1"
                        ),
                        "repair_hints": {
                            "target_files": [
                                f"scenarios/{project_id}/webui.json"
                            ],
                            "target_refs": [
                                "descriptor:ui_capability_catalog#startup_hydration",
                                "descriptor:implementation_bindings#form_state",
                                "abi:adaos.webui.v1",
                            ],
                        },
                    }
                ),
                "repair_hints": {
                    "target_files": [f"scenarios/{project_id}/webui.json"],
                    "target_refs": [
                        "descriptor:ui_capability_catalog#startup_hydration",
                        "descriptor:implementation_bindings#form_state",
                        "abi:adaos.webui.v1",
                    ],
                },
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    packet = worker._build_packet(assignment, workspace, tmp_path / "input")

    bindings_path = tmp_path / "input" / "implementation-bindings.json"
    bindings = json.loads(bindings_path.read_text(encoding="utf-8"))
    assert packet["implementation_bindings_ref"] == bindings_path.resolve().as_posix()
    assert bindings["examples"]["startup_hydration"]["autoActions"][0][
        "once"
    ] is True
    assert "does not call a tool" in bindings["binding_rules"]["form_state"]
    prompt = (tmp_path / "input" / "task.md").read_text(encoding="utf-8")
    assert "Exact Automation binding contract" in prompt


def test_worker_projects_installed_portable_contract_into_cbs_authoring_context(
    tmp_path: Path,
) -> None:
    from adaos.domain.capability_binding_state import (
        BindingDefinition,
        BindingDelivery,
        CapabilityContract,
    )
    from adaos.services.capability_binding_state import PortableContractCatalog

    repo_root = Path(__file__).resolve().parents[1]
    project_id = "gmail_contract_consumer"
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / project_id
    scenario_root.mkdir(parents=True)
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": project_id,
                        "meta": {
                            "builder": {
                                "cbs_intent": {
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
                            }
                        },
                        "widgets": [],
                    }
                }
            }
        },
    }
    (scenario_root / "webui.json").write_text(
        json.dumps(webui, ensure_ascii=False), encoding="utf-8"
    )
    project_root = workspace / "projects" / project_id
    project_root.mkdir(parents=True)
    project = {
        "schema": "adaos.project.v1",
        "kind": "project",
        "id": project_id,
        "version": "0.1.0",
        "components": {
            "owned": [{"ref": f"scenario:{project_id}"}],
            "dependencies": [
                {
                    "ref": "skill:gmail_provider_skill",
                    "version": "==1.2.3",
                    "lifecycle": "shared",
                }
            ],
        },
    }
    (project_root / "project.yaml").write_text(
        yaml.safe_dump(project, sort_keys=False), encoding="utf-8"
    )
    capability = CapabilityContract.create(
        capability_ref="capability:mail.messages.manage",
        version="1.0.0",
        title="Manage messages",
        operations=[
            {
                "operation_id": "list_messages",
                "input_schema": {"type": "object", "additionalProperties": False},
                "output_schema": {
                    "type": "object",
                    "required": ["ok"],
                    "properties": {"ok": {"type": "boolean"}},
                    "additionalProperties": False,
                },
                "errors": ["provider_unavailable"],
            }
        ],
        authority_requirements=["providers.google.gmail"],
    )
    binding = BindingDefinition.create(
        binding_definition_ref="binding-definition:mail.messages.manage.google-gmail-local",
        version="1.0.0",
        capability_ref=capability.capability_ref,
        capability_version=capability.version,
        entry_protocol="adaos.skill.tools.v1",
        implementation_entrypoint="mail.messages.manage.google-gmail",
        state_support=(),
        modes=("production",),
        environment_constraints={
            "profile_classes": ["local"],
            "provider_features": ["gmail_modify"],
        },
        authority_requirements=("providers.google.gmail",),
        conformance_obligations=("capability_conformance",),
    )
    shared_manifest = {
        "name": "gmail_provider_skill",
        "version": "1.2.3",
        "description": "Reusable Gmail provider.",
        "capabilities": ["providers.google.gmail", "workspace.read"],
        "exports": {
            "tools": [
                "reusable_connections",
                "attach_reusable_connection",
                "portable_list_messages",
            ]
        },
        "tools": [
            {
                "name": "reusable_connections",
                "entry": "handlers.main:reusable_connections",
                "side_effects": "none",
                "permissions": ["workspace.read", "providers.google.gmail"],
                "input_schema": {"type": "object", "additionalProperties": False},
                "output_schema": {
                    "type": "object",
                    "required": ["ok", "accounts"],
                    "properties": {
                        "ok": {"type": "boolean"},
                        "accounts": {"type": "array", "items": {"type": "object"}},
                    },
                },
            },
            {
                "name": "attach_reusable_connection",
                "entry": "handlers.main:attach_reusable_connection",
                "side_effects": "local_write",
                "permissions": ["workspace.write", "providers.google.gmail"],
                "input_schema": {
                    "type": "object",
                    "properties": {"account_id": {"type": "string"}},
                    "additionalProperties": False,
                },
                "output_schema": {
                    "type": "object",
                    "required": ["ok", "attached"],
                    "properties": {
                        "ok": {"type": "boolean"},
                        "attached": {"type": "boolean"},
                    },
                },
            },
            {
                "name": "portable_list_messages",
                "entry": "handlers.main:portable_list_messages",
                "side_effects": "none",
                "behavioral_guarantees": {
                    "collection_projection": "summary_only",
                    "detail_loading": "on_demand",
                    "provider_fetch_strategy": "batch",
                    "max_provider_round_trips": 2,
                    "max_items": 25,
                    "evidence_refs": ["tests/test_provider.py::test_batch"],
                },
                "permissions": ["workspace.read", "providers.google.gmail"],
                "input_schema": {"type": "object", "additionalProperties": False},
                "output_schema": {
                    "type": "object",
                    "required": ["ok"],
                    "properties": {"ok": {"type": "boolean"}},
                },
            },
        ],
    }
    package_manifest = {
        "schema": "adaos.artifact.package_manifest.v1",
        "kind": "skill",
        "artifact_id": "gmail_provider_skill",
        "version": "1.2.3",
    }
    archive_buffer = io.BytesIO()
    with zipfile.ZipFile(archive_buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(
            "skill.yaml",
            yaml.safe_dump(shared_manifest, sort_keys=False, allow_unicode=True),
        )
        archive.writestr(
            "handlers/main.py",
            "def reusable_connections(): pass\n"
            "def attach_reusable_connection(account_id='google.gmail'): pass\n"
            "def portable_list_messages(query=''): pass\n",
        )
        archive.writestr(
            "contracts/provider.cbs.yaml",
            yaml.safe_dump(
                {
                    "schema": "adaos.cbs.provider_authoring.v1",
                    "capability": {
                        "ref": capability.capability_ref,
                        "version": capability.version,
                        "operations": [
                            {
                                "operation_id": "list_messages",
                                "tool": "portable_list_messages",
                            }
                        ],
                    },
                    "binding": {
                        "ref": binding.binding_definition_ref,
                        "version": binding.to_dict()["version"],
                    },
                },
                sort_keys=False,
            ),
        )
        archive.writestr(
            ".adaos/package-manifest.json",
            json.dumps(package_manifest, sort_keys=True, separators=(",", ":")),
        )
    archive_bytes = archive_buffer.getvalue()
    archive_digest = hashlib.sha256(archive_bytes).hexdigest()
    delivery = BindingDelivery.create(
        binding_definition_ref=binding.binding_definition_ref,
        binding_definition_digest=binding.digest,
        logical_entrypoint="mail.messages.manage.google-gmail",
        package={
            "kind": "skill",
            "id": "gmail_provider_skill",
            "version": "1.2.3",
            "digest": "sha256:" + archive_digest,
        },
        physical_member="handlers/main.py",
    )
    archive_path = (
        tmp_path
        / "state/artifact_pipeline/packages/sha256"
        / archive_digest[:2]
        / f"{archive_digest}.zip"
    )
    archive_path.parent.mkdir(parents=True)
    archive_path.write_bytes(archive_bytes)
    catalog = PortableContractCatalog(
        tmp_path / "state/capability-binding-state/portable"
    )
    for record in (capability, binding, delivery):
        catalog.put(record)
    assignment = {
        "task_id": "task.gmail-portable-reuse",
        "target": {"type": "scenario", "id": project_id},
        "forge": {"sparse_paths": [f"scenarios/{project_id}/"]},
        "realize_request": {
                "artifacts": {
                    "implementation_brief": "Implement the accepted Gmail application.",
                    "cbs_compiler_view": {
                        "schema": "adaos.builder.cbs_compiler_view.v1",
                        "registry_ref": (
                            "cbs-registry://applications/compilations/sha256/"
                            + "c" * 64
                        ),
                        "requirements": [
                            {
                                "capability_ref": "capability:mail.messages.manage",
                                "contract_range": "^1.0.0",
                            }
                        ],
                    },
                    "context_packet": {
                    "schema": "adaos.builder.context_packet.v1",
                    "artifacts": {
                        "prototype": {
                            "acceptance": {
                                "schema": "adaos.builder.prototype_acceptance.v1",
                                "decision": "accepted",
                                "revision": "001",
                                "prototype_resources": [],
                            }
                        }
                    },
                },
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev/skills",
        dev_scenarios_root=tmp_path / "dev/scenarios",
    )

    worker._build_packet(assignment, workspace, tmp_path / "input")

    bindings_path = tmp_path / "input/implementation-bindings.json"
    bindings = json.loads(bindings_path.read_text(encoding="utf-8"))
    packet = json.loads((tmp_path / "input/packet.json").read_text(encoding="utf-8"))
    assert packet["cbs_compilation_ref"].endswith("c" * 64)
    assert packet["cbs_compiler_view"]["schema"] == (
        "adaos.builder.cbs_compiler_view.v1"
    )
    assert "cbs_compilation" not in packet
    # Canonical portable records are authoring references, not proof of
    # compatibility. The ordinary packet must deny reuse without observed
    # environment/evidence. Test the archive projector separately below.
    assert bindings['portable_contract_reuse']['requirements'][0]['reusable_bindings'] == []
    assert bindings['portable_contract_reuse']['semantic_discovery']
    reuse = worker._portable_contract_reuse_bundle(webui)
    worker._compact_registry_backed_provider_contracts(bindings, reuse)
    assert reuse["schema"] == "adaos.builder.portable_contract_reuse.v2"
    assert reuse["authority"] == {
        "canonical_content": "registry_only",
        "model_input": "compiler_view",
        "registry_refs_are_paths": False,
    }
    assert reuse["requirements"][0]["selected_digest"] == capability.digest
    selected = reuse["requirements"][0]["selected_contract"]
    assert selected["registry_ref"].endswith(
        capability.digest.removeprefix("sha256:")
    )
    assert selected["identity"] == {
        "capability_ref": capability.capability_ref,
        "version": capability.version,
    }
    assert selected["compiler_view"]["operations"] == capability.to_dict()[
        "operations"
    ]
    assert "contract" not in reuse["requirements"][0]
    reusable = reuse["requirements"][0]["reusable_bindings"]
    assert reusable[0]["binding"]["registry_ref"].endswith(
        binding.digest.removeprefix("sha256:")
    )
    assert reusable[0]["binding"]["compiler_view"][
        "implementation_entrypoint"
    ] == "mail.messages.manage.google-gmail"
    assert reusable[0]["deliveries"][0]["registry_ref"].endswith(
        delivery.digest.removeprefix("sha256:")
    )
    assert reusable[0]["deliveries"][0]["compiler_view"]["package"] == (
        delivery.to_dict()["package"]
    )
    assert "binding_definition" not in reusable[0]
    interface = reusable[0]["delivery_interfaces"][0]
    assert interface["archive_digest_verified"] is True
    assert interface["registry_ref"].startswith("package-registry://skill/")
    assert interface["compiler_view"]["package"] == delivery.to_dict()["package"]
    assert interface["compiler_view"]["tools"] == [
        {
            key: value
            for key, value in tool.items()
            if key != "behavioral_guarantees"
        }
        for tool in shared_manifest["tools"]
    ]
    assert interface["compiler_view"]["exports"]["tools"] == [
        "reusable_connections",
        "attach_reusable_connection",
        "portable_list_messages",
    ]
    assert interface["compiler_view"]["data_routes"] == []
    portable_list = next(
        item
        for item in interface["compiler_view"]["tools"]
        if item["name"] == "portable_list_messages"
    )
    assert "behavioral_guarantees" not in portable_list
    assert interface["compiler_view"]["provider_identity"] == {
        "capability_ref": capability.capability_ref,
        "capability_version": capability.version,
        "binding_definition_ref": binding.binding_definition_ref,
        "binding_version": binding.to_dict()["version"],
    }
    assert interface["compiler_view"]["operation_bindings"] == [
        {
            "operation_id": "list_messages",
            "tool": "portable_list_messages",
            "semantic_mapping_authority": "verified_provider_authoring_contract",
            "delivery_guarantees": shared_manifest["tools"][2][
                "behavioral_guarantees"
            ],
            "guarantee_authority": "verified_skill_manifest",
        }
    ]
    assert {item["name"] for item in interface["compiler_view"]["entry_symbols"]} == {
        "reusable_connections",
        "attach_reusable_connection",
        "portable_list_messages",
    }
    assert interface["compiler_view"]["consumer_test_seam"]["mode"] == (
        "mock_exported_tool_boundary"
    )
    assert interface["interface_digest"].startswith("sha256:")
    gmail_view = bindings["contracts"]["google_gmail"]
    assert gmail_view["implementation_mode"] == "reuse_shared_delivery"
    assert gmail_view["registry_contract_ref"] == selected["registry_ref"]
    assert "google_gmail" not in bindings["binding_rules"]
    assert "skill_manifest" not in gmail_view
    assert "sdk" not in gmail_view
    # With no eligible reuse, the ordinary packet keeps provider authoring
    # rules instead of falsely switching to reuse_shared_delivery.
    original_bindings = json.loads(bindings_path.read_text(encoding='utf-8'))
    assert 'google_gmail' in original_bindings['binding_rules']
    prompt = (tmp_path / "input/task.md").read_text(encoding="utf-8")
    assert "installed canonical authority" in prompt
    assert "application-specific presentation adapters" in prompt
    assert "shared component" in prompt
    assert "delivery_interfaces[].compiler_view" in prompt
    assert "operation_bindings[].delivery_guarantees" in prompt
    assert "SHA-256-verified" in prompt
    from adaos.services.builder.shared_delivery import shared_delivery_effect_checks

    effect_checks, effect_errors = shared_delivery_effect_checks(
        tmp_path / "state",
        project=project,
        webui=webui,
    )
    assert effect_errors == []
    assert len(effect_checks) == 1
    effect_check = effect_checks[0]
    assert effect_check["kind"] == "shared_delivery.public_tool_effects.strict"
    assert effect_check["path"] == (
        "package:skill/gmail_provider_skill@1.2.3#sha256:" + archive_digest
    )
    assert effect_check["ok"] is True
    assert effect_check["tools"] == 3
    assert effect_check["package"] == delivery.to_dict()["package"]
    assert effect_check["interface_digest"] == interface["interface_digest"]
    assert effect_check["skill_manifest_digest"] == interface["skill_manifest_digest"]
    assert effect_check["capability_ref"] == "capability:mail.messages.manage"
    assert effect_check["binding_definition_digest"] == binding.digest


def test_worker_revalidates_owned_tests_for_unchanged_retry(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    owned_tests = workspace / "skills" / "owned" / "tests"
    dependency_tests = workspace / "skills" / "dependency" / "tests"
    owned_tests.mkdir(parents=True)
    dependency_tests.mkdir(parents=True)
    (owned_tests / "test_behavior.py").write_text(
        "def test_behavior():\n    assert True\n", encoding="utf-8"
    )
    (dependency_tests / "test_manifest.py").write_text(
        "def test_version(manifest):\n"
        "    assert manifest['version'] == '0.1.0'\n",
        encoding="utf-8",
    )
    request = {
        "target": {"type": "scenario", "id": "demo"},
        "artifacts": {
            "validation_scope": "owned_artifacts",
            "companion_skill_ids": ["owned"],
        },
    }

    selected = LocalSkillFactoryWorker._contract_test_paths(
        request, workspace, changed_paths=set()
    )

    assert selected == {
        "skills/owned/skill.yaml",
        "skills/owned/tests/test_behavior.py",
    }


def test_worker_reseals_owner_application_contracts_for_skill_repair(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    skill_tests = workspace / "skills" / "desktop_runtime" / "tests"
    scenario_tests = workspace / "scenarios" / "desktop" / "tests"
    skill_tests.mkdir(parents=True)
    scenario_tests.mkdir(parents=True)
    (workspace / "skills" / "desktop_runtime" / "skill.yaml").write_text(
        "name: desktop_runtime\nversion: 0.1.0\n", encoding="utf-8"
    )
    for path in (
        skill_tests / "test_stream_receivers.py",
        scenario_tests / "test_application_contract.py",
        scenario_tests / "test_behavior_contract.py",
    ):
        path.write_text("def test_contract():\n    assert True\n", encoding="utf-8")
    request = {
        "target": {"type": "skill", "id": "desktop_runtime"},
        "artifacts": {
            "validation_scope": "owned_artifacts",
            "application_project_ref": "project:desktop",
            "application_scenario_ids": ["desktop"],
        },
    }

    selected = LocalSkillFactoryWorker._contract_test_paths(
        request, workspace, changed_paths=set()
    )

    assert selected == {
        "skills/desktop_runtime/skill.yaml",
        "skills/desktop_runtime/tests/test_stream_receivers.py",
        "scenarios/desktop/tests/test_application_contract.py",
        "scenarios/desktop/tests/test_behavior_contract.py",
    }


def test_worker_reseals_named_release_contracts_for_narrow_continuation(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    scenario_tests = workspace / "scenarios" / "mail_reader" / "tests"
    project_tests = workspace / "projects" / "mail_reader" / "tests"
    scenario_tests.mkdir(parents=True)
    project_tests.mkdir(parents=True)
    for path in (
        scenario_tests / "test_application_contract.py",
        scenario_tests / "test_behavior_contract.py",
        project_tests / "test_application_contract.py",
    ):
        path.write_text("def test_contract():\n    assert True\n", encoding="utf-8")
    (scenario_tests / "test_unrelated_legacy.py").write_text(
        "def test_legacy():\n    assert True\n", encoding="utf-8"
    )
    companion_root = workspace / "skills" / "mail_provider"
    companion_tests = companion_root / "tests"
    companion_tests.mkdir(parents=True)
    (companion_root / "skill.yaml").write_text("tools: []\n", encoding="utf-8")
    for name in ("test_application_contract.py", "test_behavior_contract.py"):
        (companion_tests / name).write_text(
            "def test_contract():\n    assert True\n", encoding="utf-8"
        )
    (companion_tests / "test_unrelated_legacy.py").write_text(
        "def test_legacy():\n    assert True\n", encoding="utf-8"
    )
    request = {
        "target": {"type": "scenario", "id": "mail_reader"},
        "artifacts": {
            "validation_scope": "changed_paths",
            "companion_skill_ids": ["mail_provider"],
        },
    }

    selected = LocalSkillFactoryWorker._contract_test_paths(
        request,
        workspace,
        changed_paths={"projects/mail_reader/project.yaml"},
    )

    assert selected == {
        "projects/mail_reader/project.yaml",
        "projects/mail_reader/tests/test_application_contract.py",
        "scenarios/mail_reader/tests/test_application_contract.py",
        "scenarios/mail_reader/tests/test_behavior_contract.py",
        "skills/mail_provider/skill.yaml",
        "skills/mail_provider/tests/test_application_contract.py",
        "skills/mail_provider/tests/test_behavior_contract.py",
    }


def test_owned_skill_effect_checks_cover_exact_project_skills() -> None:
    from adaos.services.builder.shared_delivery import owned_skill_effect_checks

    checks, errors = owned_skill_effect_checks(
        project={
            "components": {
                "owned": [
                    {"ref": "scenario:mail_reader"},
                    {"ref": "skill:mail_provider"},
                ]
            }
        },
        manifests={
            "mail_provider": {
                "tools": [
                    {"name": "list_messages", "side_effects": "read_only"},
                    {"name": "archive", "side_effects": "external_write"},
                ]
            }
        },
    )

    assert errors == []
    assert checks == [
        {
            "kind": "skill.public_tool_effects.strict",
            "path": "skills/mail_provider/skill.yaml",
            "component_ref": "skill:mail_provider",
            "ok": True,
            "tools": 2,
        }
    ]


def test_dependency_skill_effect_checks_cover_only_bound_exact_provider_tools() -> None:
    from adaos.services.builder.shared_delivery import dependency_skill_effect_checks

    checks, errors = dependency_skill_effect_checks(
        project={
            "components": {
                "dependencies": [
                    {
                        "ref": "skill:conversation_companions",
                        "version": "==0.3.0-beta.3",
                    }
                ]
            }
        },
        webui={
            "ui": {
                "widgets": [
                    {
                        "dataSource": {
                            "kind": "skill",
                            "name": "conversation_companions.get_companion_context",
                        }
                    },
                    {
                        "actions": [
                            {
                                "type": "callSkill",
                                "target": "conversation_companions.execute_companion_action",
                            }
                        ]
                    },
                ]
            }
        },
        manifests={
            "conversation_companions": {
                "name": "conversation_companions",
                "version": "0.3.0-beta.3",
                "tools": [
                    {
                        "name": "get_companion_context",
                        "side_effects": "read_only",
                        "permissions": ["workspace.read"],
                        "application_access": {
                            "permission": "workspace.read",
                            "capability": "companion.context.read",
                        },
                    },
                    {
                        "name": "execute_companion_action",
                        "side_effects": "external_io",
                        "permissions": ["workspace.write"],
                        "application_access": {
                            "permission": "workspace.write",
                            "capability": "companion.action.execute",
                        },
                    },
                    {"name": "unconsumed_legacy_tool"},
                ],
            }
        },
    )

    assert errors == []
    assert len(checks) == 1
    check = checks[0]
    assert check["kind"] == "dependency.public_tool_effects.strict"
    assert check["component_ref"] == "skill:conversation_companions"
    assert check["tool_names"] == [
        "execute_companion_action",
        "get_companion_context",
    ]
    assert check["tools"] == 2
    assert check["path"].startswith(
        "dependency:skill/conversation_companions@0.3.0-beta.3#sha256:"
    )


def test_dependency_skill_effect_checks_reject_version_in_component_ref() -> None:
    from adaos.services.builder.shared_delivery import dependency_skill_effect_checks

    checks, errors = dependency_skill_effect_checks(
        project={
            "components": {
                "dependencies": [
                    {
                        "ref": "skill:conversation_companions==0.3.0-beta.3",
                        "version": "==0.3.0-beta.3",
                    }
                ]
            }
        },
        webui={},
        manifests={},
    )

    assert checks == []
    assert errors == [
        "projects dependency skill:conversation_companions==0.3.0-beta.3: "
        "component ref must remain unversioned; declare the exact version in the "
        "separate version field"
    ]


def test_worker_does_not_admit_attachment_bindings_from_system_context(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    project_id = "catalog_app"
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / project_id
    scenario_root.mkdir(parents=True)
    (scenario_root / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {}}, ensure_ascii=False),
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.compact-bindings",
        "target": {"type": "scenario", "id": project_id},
        "acceptance": {"checks": ["Catalog reads use the admitted MCP contract."]},
        "forge": {"sparse_paths": [f"scenarios/{project_id}/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Implement the accepted catalog interface.",
                "context_packet": {
                    "schema": "adaos.builder.context_packet.v1",
                    "source_snapshot": {"attachments": []},
                    "facets": {
                        "generic_platform_guidance": {
                            "text": "storage.blob attachments require authorization"
                        }
                    },
                    "artifacts": {
                        "prototype": {
                            "acceptance": {
                                "schema": "adaos.builder.prototype_acceptance.v1",
                                "decision": "accepted",
                                "revision": "001",
                                "prototype_resources": [],
                            }
                        }
                    },
                },
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    worker._build_packet(assignment, workspace, tmp_path / "input")

    bindings = json.loads(
        (tmp_path / "input/implementation-bindings.json").read_text(encoding="utf-8")
    )
    assert "production_attachment" not in bindings["contracts"]
    assert "attachments" not in bindings["binding_rules"]


def test_worker_binds_exact_external_mcp_contracts_and_prototype_identity(
    tmp_path: Path,
) -> None:
    from adaos.services.resources.prototype import prototype_webui_digest

    repo_root = Path(__file__).resolve().parents[1]
    project_id = "users_access"
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / project_id
    scenario_root.mkdir(parents=True)
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": project_id,
                        "widgets": [
                            {
                                "id": "people",
                                "type": "ui.list",
                                "dataSource": {
                                    "kind": "mcp",
                                    "toolId": "users_access.summary",
                                },
                            },
                            {
                                "id": "invite",
                                "type": "ui.form",
                                "actions": [
                                    {
                                        "on": "submit",
                                        "type": "callMcp",
                                        "target": "users_access.create_invite",
                                    }
                                ],
                            },
                        ],
                    }
                }
            }
        },
    }
    (scenario_root / "webui.json").write_text(
        json.dumps(webui, ensure_ascii=False),
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.users-access",
        "target": {"type": "scenario", "id": project_id},
        "forge": {"sparse_paths": [f"scenarios/{project_id}/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Automate the accepted UI.",
                "prototype_acceptance": {
                    "decision": "accepted",
                    "revision": "001",
                    "webui_digest": prototype_webui_digest(webui),
                },
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    packet = worker._build_packet(assignment, workspace, tmp_path / "input")

    contracts_path = tmp_path / "input" / "external-mcp-contracts.json"
    contracts = json.loads(contracts_path.read_text(encoding="utf-8"))
    assert packet["external_mcp_contracts_ref"] == contracts_path.resolve().as_posix()
    assert contracts["unresolved_tool_ids"] == []
    assert {
        (item["id"], tuple(item["binding_usage"])) for item in contracts["contracts"]
    } == {
        ("users_access.create_invite", ("action",)),
        ("users_access.summary", ("data_source",)),
    }
    identity_path = tmp_path / "input" / "accepted-prototype-identity.json"
    identity = json.loads(identity_path.read_text(encoding="utf-8"))
    assert identity["matches_acceptance"] is True
    assert identity["verification_owner"] == "trusted_worker"
    prompt = (tmp_path / "input" / "task.md").read_text(encoding="utf-8")
    assert "Exact external MCP contracts" in prompt
    assert "resolve its tool against the owned companion skill manifest before searching" in prompt
    assert "Carry forward the accepted tool inputs, outputs, effects and access policy" in prompt
    assert "Use a tool admission or validation result as evidence when an existing binding is blocked" in prompt
    assert "executable access-matrix checks in `test_application_contract.py`" in prompt
    assert "passing report for this test in the same sealed Automation result" in prompt
    assert "Do not invoke or reimplement the Builder browser-feedback gate" in prompt
    assert "do not try to recreate its canonicalization" in prompt
    assert "Preserve any existing inline" in prompt
    assert "the manifest-bound WebUI and compare the inline mirror when present" in prompt
    assert "qualify `skill.yaml:data_lifecycle` before packaging" in prompt
    assert "manifest_contracts.owned_skill_data_lifecycle" in prompt
    assert "`storage.relational` in the skill capabilities and the project's permission profile" in prompt
    assert "Initialize the database through `adaos.sdk.data.lifecycle.ensure_database`" in prompt
    assert "Prototype-only fixture values and the nouns in" in prompt
    assert "only from an accepted functional obligation or an existing reviewed binding" in prompt


@pytest.mark.parametrize("continuation", [False, True])
def test_worker_binds_new_external_mcp_contract_named_by_approved_brief(
    tmp_path: Path, continuation: bool,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    project_id = "applications"
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / project_id
    scenario_root.mkdir(parents=True)
    (scenario_root / "webui.json").write_text(
        json.dumps(
            {
                "schema": "adaos.webui.v1",
                "ui": {
                    "application": {
                        "desktop": {
                            "pageSchema": {
                                "id": project_id,
                                "widgets": [],
                            }
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.applications-home-pin",
        "target": {"type": "scenario", "id": project_id},
        "forge": {"sparse_paths": [f"scenarios/{project_id}/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": (
                    "Add a command backed by applications.set_home_pin. "
                    "Display home.pinned and execution_placement.status as values."
                )
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    if continuation:
        assignment["realize_request"]["artifacts"].update(
            base_implementation_brief="Review reports with applications.review_development_reports "
                                      "and add accepted tickets using applications.development.change_work_plan.",
            implementation_brief="Continue the approved work after the SDK update.",
        )
    worker._build_packet(assignment, workspace, tmp_path / "input")

    contracts = json.loads(
        (tmp_path / "input" / "external-mcp-contracts.json").read_text(encoding="utf-8")
    )
    assert contracts["unresolved_tool_ids"] == []
    bindings = {row["id"]: row["binding_usage"] for row in contracts["contracts"]}
    if continuation:
        assert bindings == {
            "applications.review_development_reports": ["brief_reference"],
            "applications.development.change_work_plan": ["brief_reference"],
            "applications.list_development_report_intakes": ["prerequisite_read"],
            "applications.development.work_plan": ["prerequisite_read"],
        }
    else:
        assert bindings == {"applications.set_home_pin": ["brief_reference"]}


def test_external_mcp_contracts_keep_operational_editions_and_continuation_interfaces(tmp_path):
    scenario = tmp_path / "scenarios" / "app"
    scenario.mkdir(parents=True)
    (scenario / "webui.json").write_text('{}', encoding='utf-8')
    retained = scenario / '.builder_current_publication'
    retained.mkdir()
    (retained / 'webui.json').write_text(json.dumps({'type': 'callMcp', 'target': 'applications.apply'}), encoding='utf-8')
    bundle = LocalSkillFactoryWorker._external_mcp_contract_bundle(tmp_path, target_id='app',
        iteration_instruction='Refine compact rows without changing supported operations.',
        required_tool_ids=('dev_ticket.create', 'dev_ticket.operate'))
    contracts = {row['id']: row for row in bundle['contracts']}
    assert set(contracts) == {'applications.apply', 'dev_ticket.create', 'dev_ticket.operate'}
    assert contracts['dev_ticket.create']['binding_usage'] == ['continuation_reference']
    assert contracts['dev_ticket.create']['input_schema']['required'] == ['summary']
    assert contracts['applications.apply']['binding_usage'] == ['action']


def test_dev_ticket_repair_receives_commit_bound_public_sdk_contracts(
    tmp_path: Path,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / "web_desktop"
    scenario_root.mkdir(parents=True)
    (scenario_root / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "ui": {}}),
        encoding="utf-8",
    )
    assignment = {
        "task_id": "task.system-repair",
        "target": {"type": "scenario", "id": "web_desktop"},
        "forge": {"sparse_paths": ["scenarios/web_desktop/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": json.dumps(
                    {
                        "schema": "adaos.dev_ticket.autonomous_repair_brief.v1",
                        "ticket_id": "dticket.system",
                        "summary": "Repair the Management System projection.",
                    }
                )
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    packet = worker._build_packet(assignment, workspace, tmp_path / "input")

    contracts_path = tmp_path / "input" / "public-sdk-contracts.json"
    contracts = json.loads(contracts_path.read_text(encoding="utf-8"))
    assert packet["public_sdk_contracts_ref"] == contracts_path.resolve().as_posix()
    serialized = json.dumps(contracts, sort_keys=True)
    assert "adaos.sdk.system.get_operational_snapshot" in serialized
    assert "adaos.sdk.system.rename_current_node" in serialized
    assert "adaos.sdk.system.rename_local_subnet" in serialized
    prompt = (tmp_path / "input" / "task.md").read_text(encoding="utf-8")
    assert "Commit-bound public AdaOS SDK contracts" in prompt


def test_worker_reuses_pristine_prototype_identity_for_automation_continuation(
    tmp_path: Path,
) -> None:
    from adaos.services.resources.prototype import prototype_webui_digest

    repo_root = Path(__file__).resolve().parents[1]
    scenario_id = "continued_app"
    workspace = tmp_path / "workspace"
    scenario_root = workspace / "scenarios" / scenario_id
    scenario_root.mkdir(parents=True)
    prototype = {
        "schema": "adaos.webui.v1",
        "ui": {"application": {"desktop": {"pageSchema": {"id": scenario_id}}}},
    }
    webui_path = scenario_root / "webui.json"
    webui_path.write_text(json.dumps(prototype), encoding="utf-8")
    assignment = {
        "task_id": "task.continued-app",
        "target": {"type": "scenario", "id": scenario_id},
        "forge": {"sparse_paths": [f"scenarios/{scenario_id}/"]},
        "realize_request": {
            "artifacts": {
                "implementation_brief": "Automate the accepted UI.",
                "prototype_acceptance": {
                    "decision": "accepted",
                    "revision": "004",
                    "webui_digest": prototype_webui_digest(prototype),
                },
            }
        },
    }
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    identity = worker._accepted_prototype_identity(
        assignment,
        workspace,
        target_id=scenario_id,
    )
    assert identity is not None and identity["matches_acceptance"] is True

    automated = copy.deepcopy(prototype)
    automated["ui"]["application"]["desktop"]["pageSchema"]["widgets"] = [
        {"id": "live-data", "type": "ui.text", "inputs": {"text": "Automated"}}
    ]
    webui_path.write_text(json.dumps(automated), encoding="utf-8")

    packet = worker._build_packet(
        assignment,
        workspace,
        tmp_path / "input",
        accepted_prototype_identity=identity,
    )

    stored = json.loads(
        (tmp_path / "input/accepted-prototype-identity.json").read_text(
            encoding="utf-8"
        )
    )
    assert stored == identity
    assert packet["accepted_prototype_identity_ref"].endswith(
        "accepted-prototype-identity.json"
    )


@pytest.mark.parametrize("invalid", [None, "authorization", "digest", "scenario", "revision", "change", "malformed"])
@pytest.mark.parametrize("transport", ["file", "assignment"])
def test_worker_recovers_archived_design_for_authorized_ui_iteration(tmp_path: Path, invalid: str | None, transport: str) -> None:
    from adaos.services.builder.ui_change_authorization import admit_ui_change
    from adaos.services.resources.prototype import prototype_webui_digest

    root = tmp_path / "scenarios" / "app"
    (root / "ui_revisions").mkdir(parents=True)
    prototype = {"schema": "adaos.webui.v1", "ui": {"title": "Accepted"}}
    (root / "webui.json").write_text(json.dumps({"ui": {"title": "Implemented"}}), encoding="utf-8")
    retained = {"schema": "adaos.builder.ui_revision.v1", "scenario_id": "app", "revision": "008",
                "change_id": "change1", "after_webui": prototype}
    if invalid == "digest":
        retained["after_webui"] = {"ui": {"title": "Unaccepted"}}
    elif invalid in {"scenario", "revision", "change"}:
        retained[{"scenario": "scenario_id", "revision": "revision", "change": "change_id"}[invalid]] = "other"
    (root / "ui_revisions/008.json").write_text(json.dumps([] if invalid == "malformed" else retained), encoding="utf-8")
    authorization = admit_ui_change({"reason": "Improve review and cost display", "source_message_ids": ["m.owner.1"]},
                                   project_id="app", prototype_revision="008")
    if invalid == "authorization":
        authorization["reason"] = "tampered"
    assignment = {"constraints": {"ui_change_authorization": authorization}, "realize_request": {"artifacts": {
        "prototype_acceptance": {"decision": "accepted", "revision": "008", "change_id": "change1",
                                 "webui_digest": prototype_webui_digest(prototype)}}}}
    if transport == "assignment":
        assignment["realize_request"]["artifacts"]["accepted_prototype_revision_snapshot"] = json.loads(
            (root / "ui_revisions/008.json").read_text(encoding="utf-8"))
        (root / "ui_revisions/008.json").unlink()
    if invalid:
        with pytest.raises(ValueError, match="acceptance digest"):
            LocalSkillFactoryWorker._accepted_prototype_identity(assignment, tmp_path, target_id="app")
    else:
        identity = LocalSkillFactoryWorker._accepted_prototype_identity(assignment, tmp_path, target_id="app")
        assert identity["matches_acceptance"] is False
        assert identity["accepted_revision_verified"] is True
        assert identity["ui_change_authorization_digest"] == authorization["digest"]


def test_worker_admits_retained_identity_for_followup_implementation_source(
    tmp_path: Path,
) -> None:
    worker = LocalSkillFactoryWorker(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )
    identity = {
        "schema": "adaos.builder.accepted_prototype_identity.v1",
        "revision": "036",
        "canonical_path": "scenarios/web_desktop/webui.json",
        "canonical_digest_algorithm": "prototype_webui_digest.v1",
        "expected_canonical_digest": "sha256:accepted",
        "actual_canonical_digest": "sha256:accepted",
        "raw_sha256": "sha256:raw",
        "matches_acceptance": True,
        "verification_owner": "trusted_worker",
    }
    assignment = {
        "realize_request": {
            "artifacts": {
                "prototype_acceptance": {
                    "revision": "036",
                    "webui_digest": "sha256:accepted",
                },
                "accepted_prototype_identity": identity,
            }
        }
    }

    retained = worker._retained_accepted_prototype_identity(
        assignment,
        target_id="web_desktop",
    )

    assert retained == identity


@pytest.mark.parametrize("aggregate_owner", [False, True])
def test_worker_compiles_exact_prototype_resource_handoff_and_rejects_drift(
    tmp_path: Path,
    aggregate_owner: bool,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    state_dir = tmp_path / "state"
    project_id = "flowboard"
    companion = "flowboard_skill"
    prototype_type = "prototype.work_items"
    webui = {
        "schema": "adaos.webui.v1",
        "ui": {
            "application": {
                "desktop": {
                    "pageSchema": {
                        "id": project_id,
                        "layout": {
                            "type": "single",
                            "areas": [{"id": "main", "role": "main"}],
                        },
                        "widgets": [
                            {
                                "id": "board",
                                "type": "collection.board",
                                "area": "main",
                                "inputs": {
                                    "lanes": [
                                        {"id": "planned", "label": "Planned"},
                                        {"id": "done", "label": "Done"},
                                    ],
                                    "laneKey": "status",
                                    "titleKey": "title",
                                    "dragDrop": True,
                                },
                                "dataSource": {
                                    "kind": "resourceQuery",
                                    "resourceType": prototype_type,
                                    "query": {},
                                },
                                "actions": [
                                    {
                                        "on": "move",
                                        "type": "resourceOperation",
                                        "target": prototype_type,
                                        "params": {"operation_id": "update"},
                                    }
                                ],
                            }
                        ],
                    }
                }
            }
        },
    }
    records = [
        {"id": "one", "title": "Plan", "status": "planned"},
        {"id": "two", "title": "Ship", "status": "done"},
    ]
    spec = derive_board_resource_spec(webui, records)
    service = PrototypeResourceService(state_dir=state_dir)
    owner = "project:operations" if aggregate_owner else f"scenario:{project_id}"
    digest = prototype_webui_digest(webui)
    materialized = service.materialize(
        {
            "schema": "adaos.builder.prototype_resource.v1",
            "project_ref": owner,
            "change_id": "change-flowboard",
            "revision": "007",
            "webui_digest": digest,
            **spec,
        }
    )
    snapshot = service.acceptance_snapshots(
        project_ref=owner,
        change_id="change-flowboard",
        revision="007",
        webui_digest=digest,
        resource_types=[prototype_type],
    )[0]
    evidence_keys = (
        "resource_type",
        "bundle_digest",
        "definition_digest",
        "generation",
        "record_count",
        "records_digest",
    )
    context_packet = {
        "schema": "adaos.builder.context_packet.v1",
        "artifacts": {
            "prototype": {
                "acceptance": {
                    "schema": "adaos.builder.prototype_acceptance.v1",
                    "acceptance_id": "acceptance:flowboard:007",
                    "change_id": "change-flowboard",
                    "decision": "accepted",
                    "revision": "007",
                    "webui_digest": digest,
                    "prototype_resources": [
                        {key: snapshot.get(key) for key in evidence_keys}
                    ],
                }
            }
        },
    }
    assignment = {
        "task_id": "task.flowboard",
        "target": {"type": "scenario", "id": project_id},
        "forge": {
            "sparse_paths": [
                f"scenarios/{project_id}/",
                f"projects/{project_id}/",
                f"skills/{companion}/",
            ]
        },
        "realize_request": {
            "artifacts": {
                "companion_skill_ids": [companion],
                "implementation_brief": "",
                "context_packet": context_packet,
            }
        },
    }
    workspace = tmp_path / "workspace"
    (workspace / "scenarios" / project_id).mkdir(parents=True)
    (workspace / "skills" / companion).mkdir(parents=True)
    (workspace / "scenarios" / project_id / "webui.json").write_text(
        json.dumps(webui, ensure_ascii=False, indent=4) + "\n",
        encoding="utf-8",
    )
    (workspace / "skills" / companion / "skill.yaml").write_text(
        "name: flowboard_skill\nversion: 0.1.0\ndescription: Flowboard\n",
        encoding="utf-8",
    )
    worker = LocalSkillFactoryWorker(
        state_dir=state_dir,
        repo_root=repo_root,
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
    )

    if aggregate_owner:
        owner_root = tmp_path / "dev/projects/operations"
        owner_root.mkdir(parents=True)
        (owner_root / "project.yaml").write_text(
            json.dumps(
                {
                    "id": "operations",
                    "components": {
                        "owned": [
                            {"ref": f"scenario:{project_id}"},
                            {"ref": f"skill:{companion}"},
                        ]
                    },
                }
            ),
            encoding="utf-8",
        )
    context_packet["artifacts"]["prototype"]["acceptance"][
        "prototype_resources"
    ].append({"resource_type": "prototype.locale_dictionaries"})
    packet = worker._build_packet(assignment, workspace, tmp_path / "input")
    handoff = packet["prototype_resource_handoff"]
    resource = handoff["resources"][0]

    assert resource["target_resource_type"] == "skill.flowboard_skill.work_items"
    assert resource["bundle"]["seed"] == []
    assert materialized["state"]["records"]
    assert len(handoff["resources"]) == 1
    assert resource["bundle"]["resource_definition"]["authority"] == {
        "provider": "local_crud",
        "binding": companion,
        "writes": "optimistic",
        "source_of_truth": "local_skill_state",
    }
    prompt = (tmp_path / "input" / "task.md").read_text(encoding="utf-8")
    assert "prototype-resource-handoff.json" in prompt
    assert "Do not create custom CRUD handlers" in prompt
    assert "implementation_bindings_ref" not in packet
    assert not (tmp_path / "input/implementation-bindings.json").exists()
    assert handoff["completion"] == {
        "strategy": "deterministic_resource_promotion",
        "model_required": False,
        "reasons": [],
        "covered_resource_types": [prototype_type],
    }

    receipt = worker._apply_prototype_resource_handoff(workspace, handoff)

    assert receipt["model_tokens"] == 0
    assert receipt["rewrite_count"] == 2
    assert set(receipt["changed_files"]) == {
        f"scenarios/{project_id}/webui.json",
        f"skills/{companion}/resources/work_items.resource.json",
        f"skills/{companion}/skill.yaml",
    }
    manifest = yaml.safe_load(
        (workspace / "skills" / companion / "skill.yaml").read_text(encoding="utf-8")
    )
    assert manifest["resource_runtime"]["declarations"] == [
        "resources/work_items.resource.json"
    ]
    realized_webui = json.loads(
        (workspace / "scenarios" / project_id / "webui.json").read_text(
            encoding="utf-8"
        )
    )
    assert (
        (workspace / "scenarios" / project_id / "webui.json")
        .read_text(encoding="utf-8")
        .splitlines()[1]
        .startswith("    ")
    )
    assert worker._count_exact_string(realized_webui, prototype_type) == 0
    assert (
        worker._count_exact_string(
            realized_webui,
            "skill.flowboard_skill.work_items",
        )
        == 2
    )
    checks: list[dict] = []
    errors: list[str] = []
    worker._validate_prototype_resource_handoff(
        assignment,
        workspace,
        checks,
        errors,
    )
    assert errors == []
    assert checks[0]["kind"] == "prototype_resource_handoff.exact"

    assignment["realize_request"]["artifacts"]["implementation_brief"] = (
        "Implement server-side policy and persistence."
    )
    blueprint = worker._prototype_resource_handoff_from_assignment(
        assignment, workspace
    )
    assert blueprint["mode"] == "implementation_blueprint"
    assert blueprint["completion"]["model_required"] is True
    with pytest.raises(ValueError, match="blueprint"):
        worker._apply_prototype_resource_handoff(workspace, blueprint)
    checks, errors = [], []
    worker._validate_prototype_resource_handoff(assignment, workspace, checks, errors)
    assert not errors
    assert checks[0]["kind"] == "prototype_resource_handoff.detached"
    assignment["realize_request"]["artifacts"]["cbs_compiler_view"] = {
        "requirements": [
            {"capability_ref": "capability:resource.records.manage"}
        ]
    }
    blueprint_packet = worker._build_packet(
        assignment, workspace, tmp_path / "input-blueprint"
    )
    assert "exact_changed_paths" not in blueprint_packet["constraints"]
    assert "trusted_generated_paths" not in blueprint_packet["constraints"]
    worker._validate_changed_paths(
        assignment,
        [
            f"projects/{project_id}/project.yaml",
            f"scenarios/{project_id}/scenario.yaml",
            f"skills/{companion}/handlers/authoring.py",
            f"skills/{companion}/tests/test_behavior_contract.py",
        ],
        workspace=workspace,
    )
    prompt = (tmp_path / "input-blueprint/task.md").read_text(encoding="utf-8")
    bindings_path = tmp_path / "input-blueprint/implementation-bindings.json"
    bindings = json.loads(bindings_path.read_text(encoding="utf-8"))
    assert bindings["stage"] == "automation"
    assert (
        blueprint_packet["implementation_bindings_ref"]
        == bindings_path.resolve().as_posix()
    )
    assert bindings_path.resolve().as_posix() in prompt
    assert hashlib.sha256(bindings_path.read_bytes()).hexdigest() in prompt
    assert "sample_skill.save_record" in bindings_path.read_text(encoding="utf-8")
    assert bindings["contracts"]["owned_records_cbs"]["path"] == (
        "contracts/provider.cbs.yaml"
    )
    sdk_contracts_path = tmp_path / "input-blueprint/public-sdk-contracts.json"
    sdk_contracts = json.loads(sdk_contracts_path.read_text(encoding="utf-8"))
    from jsonschema import Draft202012Validator
    from adaos.domain.invocation import LogicalOperationAddress

    capability_call = sdk_contracts["webui_actions"]["callCapability"]
    example = capability_call["example"]
    Draft202012Validator(capability_call["params_schema"]).validate(example["params"])
    operations = capability_call["operations"]["capability:workspace.files.read"]
    listing = operations["directory.list"]
    assert listing["provider_sdk"] == "adaos.sdk.providers.file_mounts.list_directory"
    assert listing["capabilities"] == ["workspace.read"]
    assert {"items", "next_after"} <= set(listing["output_schema"]["properties"])
    assert example["params"]["partition_id"] == "$state.mount.partition_id"
    assert example["params"]["arguments"]["resource_ref"] == "$state.mount.resource_ref"
    mount = capability_call["example_state"]["mount"]
    address = LogicalOperationAddress(None, example["target"], "directory.list", partition_id=mount["partition_id"])
    assert mount["resource_ref"] == address.resource_ref == "partition:studio"
    assert "webui_actions.callCapability" in prompt
    sdk_names = {item["name"] for item in sdk_contracts["contracts"]}
    assert {
        "adaos.sdk.access.invocation",
        "adaos.sdk.access.require",
        "adaos.sdk.automation.inventory",
        "adaos.sdk.data.lifecycle.ensure_database",
        "adaos.sdk.data.preview_binding.preview_data_binding",
        "adaos.sdk.data.skill_env.skill_data_root",
        "adaos.sdk.llm.content.generate",
        "adaos.sdk.llm.images.generate",
        "adaos.sdk.llm.images.edit",
        "adaos.sdk.resources.operate",
    } <= sdk_names
    assert sdk_contracts["response_contracts"]["content_draft"][
        "completed_rule"
    ].startswith("status is completed")
    assert sdk_contracts["response_contracts"]["image_draft"][
        "admitted_model_id"
    ] == "gpt-image-1"
    assert sdk_contracts["response_contracts"]["image_edit_draft"]["preferred_model_id"] == "gpt-image-2.5-sunburst-2026-09-08"
    edit_contract = next(item for item in sdk_contracts["contracts"] if item["name"] == "adaos.sdk.llm.images.edit")
    assert "images" in edit_contract["signature"] and "mask" in edit_contract["signature"]
    automation_contract = sdk_contracts["response_contracts"][
        "automation_inventory"
    ]
    assert automation_contract["authorization"] == "external_provider.use"
    assert automation_contract["bounds"]["task_limit"]["maximum"] == 100
    assert "placement" in automation_contract["result"]["nodes_item"]["required"]
    assert automation_contract["failure"]["stable_attribute"] == "code"
    assert "automation_inventory_unavailable" in automation_contract["failure"][
        "codes"
    ]
    lifecycle_contract = sdk_contracts["manifest_contracts"][
        "owned_skill_data_lifecycle"
    ]
    assert lifecycle_contract["manifest_field"] == "skill.yaml:data_lifecycle"
    assert lifecycle_contract["declaration"] == {
        "schema": "adaos.skill.data_lifecycle.v1",
        "execution": "native_tools",
        "databases": [],
        "state_files": [],
        "coordination_files": [],
        "operational_evidence_files": [],
        "reconstructible_directories": [],
    }
    assert "full ordered list" in lifecycle_contract["database_fields"][
        "migrations"
    ]
    assert "ensure_database(path)" in lifecycle_contract[
        "initialization_contract"
    ]["call"]
    assert "content_ref" in sdk_contracts["response_contracts"]["image_draft"][
        "completed_media"
    ]["fields"]
    assert blueprint_packet["public_sdk_contracts_ref"] == (
        sdk_contracts_path.resolve().as_posix()
    )
    index_path = tmp_path / "input-blueprint/task-input-index.json"
    assert index_path.resolve().as_posix() in prompt
    assert hashlib.sha256(index_path.read_bytes()).hexdigest() in prompt
    sdk_input = next(item for item in json.loads(index_path.read_text(encoding="utf-8"))
                     if item["name"] == "public-sdk-contracts.json")
    assert sdk_input["path"] == sdk_contracts_path.resolve().as_posix()
    assert sdk_input["sha256"] == hashlib.sha256(sdk_contracts_path.read_bytes()).hexdigest()
    assert sdk_input["bytes"] == sdk_contracts_path.stat().st_size
    assert "Core is absent in isolation; origin validates" in prompt
    assert "stateKey" in bindings["binding_rules"]["creation"]
    assert "click:dynamic" in bindings["binding_rules"]["dynamic_tabs"]
    assert bindings["examples"]["dynamic_tabs"]["inputs"]["fixedButtons"][0]["id"] == "add"
    assert "independent acceptance owns browser journeys" in prompt
    assert "Mark unexecuted checks" in prompt
    assert "Claims are not acceptance" in prompt
    assert project_id not in bindings_path.read_text(encoding="utf-8")
    assert "Do not create custom CRUD handlers" not in prompt
    assert "Fresh installation starts with empty user data" in prompt
    assert "Core need not supply a domain policy registry" in prompt
    assert "Missing authentication ingress remains" in prompt
    assert (
        tmp_path / "input-blueprint/prototype-resource-handoff.json"
    ).resolve().as_posix() in prompt
    declaration = (
        workspace / "skills" / companion / "resources/work_items.resource.json"
    )
    empty_bundle = json.loads(declaration.read_text(encoding="utf-8"))
    seeded_bundle = {**empty_bundle, "seed": materialized["state"]["records"]}
    declaration.write_text(json.dumps(seeded_bundle), encoding="utf-8")
    checks, errors = [], []
    worker._validate_prototype_resource_handoff(assignment, workspace, checks, errors)
    assert any("must not seed production" in item for item in errors)
    declaration.write_text(json.dumps(empty_bundle), encoding="utf-8")
    webui_path = workspace / "scenarios" / project_id / "webui.json"
    realized_text = webui_path.read_text(encoding="utf-8")
    webui_path.write_text(json.dumps(webui), encoding="utf-8")
    checks, errors = [], []
    worker._validate_prototype_resource_handoff(assignment, workspace, checks, errors)
    assert any("disposable resource bindings" in item for item in errors)
    webui_path.write_text(realized_text, encoding="utf-8")
    assignment["realize_request"]["artifacts"]["implementation_brief"] = ""

    for field, expected_reason in (
        ("iteration_instruction", "iteration_requires_realization"),
    ):
        assignment["realize_request"]["artifacts"][field] = (
            "Preserve permission failures in the editor."
        )
        completion = worker._prototype_resource_handoff_from_assignment(
            assignment, workspace
        )["completion"]
        assert completion["model_required"] and expected_reason in completion["reasons"]
        assignment["realize_request"]["artifacts"].pop(field)
    obligations = [
        {"requirement_ref": "job:completion", "acceptance": "Reject incomplete records"}
    ]
    context_packet["artifacts"]["prototype"]["acceptance"][
        "automation_requirements"
    ] = obligations
    completion = worker._prototype_resource_handoff_from_assignment(
        assignment, workspace
    )["completion"]
    assert (
        completion["model_required"]
        and "pending_automation_requirements" in completion["reasons"]
    )
    compact_packet = worker_module.context_packet_prompt_projection(context_packet)
    assert (
        compact_packet["artifacts"]["prototype"]["acceptance"][
            "automation_requirements"
        ]
        == obligations
    )
    assignment_artifacts = assignment["realize_request"]["artifacts"]
    assignment_artifacts["prototype_acceptance"] = copy.deepcopy(
        context_packet["artifacts"]["prototype"]["acceptance"]
    )
    assignment_artifacts.pop("context_packet")
    assignment_artifacts["context_projection"] = compact_packet
    projected_handoff = worker._prototype_resource_handoff_from_assignment(
        assignment, workspace
    )
    assert projected_handoff["automation_requirements"] == obligations
    assert (
        "pending_automation_requirements" in projected_handoff["completion"]["reasons"]
    )
    compact_packet["artifacts"]["prototype"]["acceptance"].pop(
        "automation_requirements"
    )
    assert (
        worker._prototype_resource_handoff_from_assignment(assignment, workspace)[
            "automation_requirements"
        ]
        == obligations
    )
    assignment_artifacts["prototype_acceptance"]["digest"] = "sha256:another"
    with pytest.raises(ValueError, match="projection identity mismatch: digest"):
        worker._prototype_resource_handoff_from_assignment(assignment, workspace)
    assignment_artifacts.pop("prototype_acceptance")
    assignment_artifacts.pop("context_projection")
    assignment_artifacts["context_packet"] = context_packet
    context_packet["artifacts"]["prototype"]["acceptance"].pop(
        "automation_requirements"
    )

    (
        workspace / "skills" / companion / "resources" / "work_items.resource.json"
    ).unlink()
    checks = []
    errors = []
    worker._validate_prototype_resource_handoff(
        assignment,
        workspace,
        checks,
        errors,
    )
    assert checks == []
    assert any("missing exact declaration" in item for item in errors)

    service.operate(
        prototype_type,
        "update",
        record_id="one",
        payload={"status": "done"},
    )
    with pytest.raises(ValueError, match="prototype acceptance is stale"):
        worker._build_packet(assignment, workspace, tmp_path / "stale-input")
