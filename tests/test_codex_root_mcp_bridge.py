from __future__ import annotations

import io
import importlib
import json
import sys
import types
from pathlib import Path

import pytest
from typer.testing import CliRunner

if "y_py" not in sys.modules:
    try:
        importlib.import_module("y_py")
    except ModuleNotFoundError:
        sys.modules["y_py"] = types.SimpleNamespace(YDoc=object)
if "ypy_websocket" not in sys.modules:
    try:
        importlib.import_module("ypy_websocket")
    except ModuleNotFoundError:
        ystore_mod = types.SimpleNamespace(BaseYStore=object, YDocNotFound=RuntimeError)
        sys.modules["ypy_websocket"] = types.SimpleNamespace(ystore=ystore_mod)
        sys.modules["ypy_websocket.ystore"] = ystore_mod

from adaos.apps.cli.commands import dev as dev_cmd
from adaos.services.root_mcp import codex_bridge as bridge_mod


def test_existing_bridge_aliases_have_exact_contract_or_direct_admission_mapping(monkeypatch):
    from adaos.services.root_mcp.service import list_tool_contracts

    profile = bridge_mod.CodexBridgeProfile(root_url="http://root.example.test")
    names = {definition["name"] for definition in bridge_mod.CodexRootMcpBridge(profile).tool_definitions()}
    # Companion's existing feature gate changes the current owner catalog.
    # Static compatibility aliases do not publish a disabled plane.
    monkeypatch.setenv("ADAOS_COMPANION_SAGE_ENABLED", "false")
    disabled = {contract.id for contract in list_tool_contracts()}
    assert not set(bridge_mod._COMPANION_ALIASES.values()) & disabled
    monkeypatch.setenv("ADAOS_COMPANION_SAGE_ENABLED", "true")
    canonical = {contract.id for contract in list_tool_contracts()}
    assert set(bridge_mod._ROOT_CONTRACT_ALIASES.values()) <= canonical
    assert set(bridge_mod._ROOT_CONTRACT_ALIASES).isdisjoint(bridge_mod._DIRECT_ROUTE_CAPABILITIES)
    assert names == set(bridge_mod._ROOT_CONTRACT_ALIASES) | set(bridge_mod._DIRECT_ROUTE_CAPABILITIES)
    observed = []
    def allowed(capability):
        observed.append(capability)
        return capability == "operations.read.targets"
    assert bridge_mod.current_bridge_tool_names({"hub.get_status"}, allowed) == {
        "get_status", "get_subnet_info", "get_subnet_diagnostics",
    }
    assert sorted(observed) == ["audit.read", "operations.read.targets"]


def test_bridge_materializes_only_requested_model_projection(monkeypatch):
    def unexpected(_value):
        pytest.fail("unrequested model projection materialized")
    monkeypatch.setattr(bridge_mod, "_jsonl_text", unexpected)
    monkeypatch.setattr(bridge_mod, "_toon_text", unexpected)
    payload = {"result": {"items": [{"id": "a", "state": [1, 2]}]}}
    compact = bridge_mod._tool_text(payload, model_text_format="min_json")
    assert json.loads(compact["content"][0]["text"]) == payload
    assert compact["structuredContent"] == payload
    monkeypatch.setattr(bridge_mod, "_min_json_text", unexpected)
    ordinary = bridge_mod._tool_text(payload)
    assert json.loads(ordinary["content"][0]["text"]) == payload
    assert ordinary["structuredContent"] == payload


class _FakeRootMcpClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def foundation(self) -> dict:
        self.calls.append(("foundation", "", {}))
        return {"foundation": {"id": "root-mcp-foundation"}}

    def get_adaos_dev_architecture_catalog(
        self,
        *,
        query: str | None = None,
        roots: list[str] | None = None,
        depth: int = 1,
        limit: int = 12,
        cursor: str | None = None,
        if_none_match: str | None = None,
        since_digest: str | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_adaos_dev_architecture_catalog",
                "",
                {
                    "query": query,
                    "roots": roots or [],
                    "depth": depth,
                    "limit": limit,
                    "cursor": cursor,
                    "if_none_match": if_none_match,
                    "since_digest": since_digest,
                },
            )
        )
        return {"descriptor": {"payload": {"available": True, "page_count": 3}}}

    def get_adaos_dev_sdk_metadata(
        self,
        *,
        level: str = "std",
        query: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
        purpose: str = "authoring",
        consumer: str = "builder",
        if_none_match: str | None = None,
        since_digest: str | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_adaos_dev_sdk_metadata",
                level,
                {
                    "query": query,
                    "limit": limit,
                    "cursor": cursor,
                    "purpose": purpose,
                    "consumer": consumer,
                    "if_none_match": if_none_match,
                    "since_digest": since_digest,
                },
            )
        )
        return {"descriptor": {"payload": {"meta": {"generated_at": "2026-01-01T00:00:00+00:00"}, "level": level}}}

    def search_descriptors(
        self,
        query: str,
        *,
        descriptor_ids: list[str] | None = None,
        kinds: list[str] | None = None,
        limit: int = 12,
        cursor: str | None = None,
    ) -> dict:
        self.calls.append(
            (
                "search_descriptors",
                query,
                {
                    "descriptor_ids": descriptor_ids or [],
                    "kinds": kinds or [],
                    "limit": limit,
                    "cursor": cursor,
                },
            )
        )
        return {
            "search": {
                "items": [
                    {
                        "descriptor_id": "sdk_metadata",
                        "item_id": "adaos.sdk.control_plane.list_quota_objects",
                    }
                ]
            }
        }

    def get_descriptor_item(
        self,
        descriptor_id: str,
        item_id: str,
        *,
        level: str = "std",
        purpose: str = "authoring",
        consumer: str = "builder",
    ) -> dict:
        self.calls.append(
            (
                "get_descriptor_item",
                descriptor_id,
                {
                    "item_id": item_id,
                    "level": level,
                    "purpose": purpose,
                    "consumer": consumer,
                },
            )
        )
        return {
            "descriptor_item": {
                "descriptor_id": descriptor_id,
                "item_id": item_id,
                "level": level,
            }
        }

    def search_context_capsules(
        self,
        query: str,
        *,
        subject_ref: str | None = None,
        kind: str | None = None,
        trust_class: str | None = None,
        limit: int = 12,
        offset: int = 0,
    ) -> dict:
        self.calls.append(
            (
                "search_context_capsules",
                query,
                {
                    "subject_ref": subject_ref,
                    "kind": kind,
                    "trust_class": trust_class,
                    "limit": limit,
                    "offset": offset,
                },
            )
        )
        return {
            "search": {
                "schema": "adaos.context.search.v1",
                "items": [{"capsule_id": "ctxcap.rule"}],
            }
        }

    def get_context_capsule(self, capsule_id: str) -> dict:
        self.calls.append(("get_context_capsule", capsule_id, {}))
        return {"capsule": {"capsule_id": capsule_id, "artifact": {"content": {}}}}

    def get_adaos_dev_template_catalog(self) -> dict:
        self.calls.append(("get_adaos_dev_template_catalog", "", {}))
        return {"descriptor": {"payload": {"skills": ["skill_default"], "scenarios": ["scenario_default"]}}}

    def get_adaos_dev_public_skill_registry(self) -> dict:
        self.calls.append(("get_adaos_dev_public_skill_registry", "", {}))
        return {"descriptor": {"payload": {"kind": "skills", "item_count": 2}}}

    def get_adaos_dev_public_scenario_registry(self) -> dict:
        self.calls.append(("get_adaos_dev_public_scenario_registry", "", {}))
        return {"descriptor": {"payload": {"kind": "scenarios", "item_count": 2}}}

    def get_adaos_dev_named_entity_registry(
        self,
        *,
        webspace_id: str | None = None,
        kind: str | None = None,
        limit: int = 24,
        offset: int = 0,
        include_conflicts: bool = False,
    ) -> dict:
        self.calls.append(
            (
                "get_adaos_dev_named_entity_registry",
                webspace_id or "",
                {
                    "kind": kind,
                    "limit": limit,
                    "offset": offset,
                    "include_conflicts": include_conflicts,
                },
            )
        )
        return {
            "descriptor": {
                "payload": {
                    "version": 1,
                    "webspace_id": webspace_id or "desktop",
                    "items": [{"canonical_ref": "device:browser:browser-1", "kind": kind or "device.browser"}],
                }
            }
        }

    def get_builder_context(
        self,
        *,
        webspace_id: str | None = None,
        level: str = "mini",
        request_locale: str | None = None,
        preferred_locales: list[str] | None = None,
        include_live: bool = True,
        include_hints: bool = True,
        include_payloads: bool = False,
    ) -> dict:
        self.calls.append(
            (
                "get_builder_context",
                webspace_id or "",
                {
                    "level": level,
                    "request_locale": request_locale,
                    "preferred_locales": preferred_locales or [],
                    "include_live": include_live,
                    "include_hints": include_hints,
                    "include_payloads": include_payloads,
                },
            )
        )
        return {"builder_context": {"context_id": "builder_context.v1", "webspace_id": webspace_id or "desktop"}}

    def resolve_context(self, arguments: dict) -> dict:
        self.calls.append(("resolve_context", "", dict(arguments)))
        return {"resolution": {"status": "ready", "required": [{"ref": "ctxcap.demo", "kind": "project"}]}}

    def plan_context(self, arguments: dict) -> dict:
        self.calls.append(("plan_context", "", dict(arguments)))
        return {"plan": {"plan_id": "ctxplan.demo", "selected": [{"ref": "ctxcap.demo"}]}}

    def compile_context(self, arguments: dict) -> dict:
        self.calls.append(("compile_context", "", dict(arguments)))
        return {"compilation": {"packet_ref": "artifact://context/sha256/demo"}}

    def inspect_context(self, run_ref: str) -> dict:
        self.calls.append(("inspect_context", run_ref, {}))
        return {"inspection": {"run_ref": run_ref, "receipt_count": 1}}

    def record_context_receipt(self, receipt: dict) -> dict:
        self.calls.append(("record_context_receipt", "", dict(receipt)))
        return {"receipt": {"receipt_id": "ctxreceipt.demo"}}

    def propose_context_memory(self, proposal: dict) -> dict:
        self.calls.append(("propose_context_memory", "", dict(proposal)))
        return {"candidate": {"candidate_id": "ctxmem.demo", "status": "proposed"}}

    def list_dev_tickets(self, **filters) -> dict:
        self.calls.append(("list_dev_tickets", "", dict(filters)))
        return {"tickets": [{"ticket_id": "dticket.demo", "status": "accepted"}], "count": 1}

    def get_dev_ticket(self, ticket_id: str) -> dict:
        self.calls.append(("get_dev_ticket", ticket_id, {}))
        return {"ticket": {"ticket_id": ticket_id, "status": "accepted"}}

    def get_core_dev_ticket_backlog(self, **filters) -> dict:
        self.calls.append(("get_core_dev_ticket_backlog", "", dict(filters)))
        return {"items": [{"ticket_id": "dticket.core", "impact": "blocker"}], "count": 1}

    def list_dev_ticket_events(self, **filters) -> dict:
        self.calls.append(("list_dev_ticket_events", "", dict(filters)))
        return {"events": [{"event_id": "dtevent.demo"}], "cursor": "dtevent.demo"}

    def create_dev_ticket(self, request: dict) -> dict:
        self.calls.append(("create_dev_ticket", "", dict(request)))
        return {"ticket": {"ticket_id": "dticket.new", "summary": request.get("summary")}}

    def operate_dev_ticket(self, ticket_id: str, operation: str, **request) -> dict:
        self.calls.append(("operate_dev_ticket", ticket_id, {"operation": operation, **request}))
        return {"ticket": {"ticket_id": ticket_id, "status": operation}}

    def list_dev_ticket_artifacts(self, ticket_id: str | None = None) -> dict:
        self.calls.append(("list_dev_ticket_artifacts", ticket_id or "", {}))
        return {"artifacts": [{"artifact_id": "artifact.demo"}]}

    def get_dev_ticket_artifact(self, artifact_id: str) -> dict:
        self.calls.append(("get_dev_ticket_artifact", artifact_id, {}))
        return {"artifact": {"artifact_id": artifact_id, "exists": True}}

    def get_nlu_authoring_context(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        kind: str | None = None,
        request_locale: str | None = None,
        preferred_locales: list[str] | None = None,
        include_live: bool = True,
        include_hints: bool = True,
    ) -> dict:
        self.calls.append(
            (
                "get_nlu_authoring_context",
                webspace_id or "",
                {
                    "target_id": target_id,
                    "kind": kind,
                    "request_locale": request_locale,
                    "preferred_locales": preferred_locales or [],
                    "include_live": include_live,
                    "include_hints": include_hints,
                },
            )
        )
        return {
            "context": {
                "plane_id": "nlu_authoring",
                "webspace_id": webspace_id or "desktop",
                "named_entities": {"items": [{"canonical_ref": "device:browser:browser-1", "kind": kind or "device.browser"}]},
            }
        }

    def check_nlu_authoring_phrase(
        self,
        text: str,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        use_rasa: bool = True,
        emit_trace: bool = False,
        request_locale: str | None = None,
        preferred_locales: list[str] | None = None,
    ) -> dict:
        self.calls.append(
            (
                "check_nlu_authoring_phrase",
                webspace_id or "",
                {
                    "text": text,
                    "target_id": target_id,
                    "use_rasa": use_rasa,
                    "emit_trace": emit_trace,
                    "request_locale": request_locale,
                    "preferred_locales": preferred_locales or [],
                },
            )
        )
        return {"check": {"ok": True, "intent": "desktop.open_weather", "text": text}}

    def get_nlu_authoring_trace(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        request_id: str | None = None,
        candidate_id: str | None = None,
        limit: int = 80,
    ) -> dict:
        self.calls.append(
            (
                "get_nlu_authoring_trace",
                webspace_id or "",
                {"target_id": target_id, "request_id": request_id, "candidate_id": candidate_id, "limit": limit},
            )
        )
        return {"ok": True, "trace": [{"request_id": request_id}], "candidates": []}

    def get_nlu_authoring_dialog_context(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        request_id: str | None = None,
        candidate_id: str | None = None,
        limit: int = 25,
    ) -> dict:
        self.calls.append(
            (
                "get_nlu_authoring_dialog_context",
                webspace_id or "",
                {"target_id": target_id, "request_id": request_id, "candidate_id": candidate_id, "limit": limit},
            )
        )
        return {"ok": True, "threads_by_request": [{"request_id": request_id}], "candidates": []}

    def get_nlu_authoring_recent_failures(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        limit: int = 50,
    ) -> dict:
        self.calls.append(("get_nlu_authoring_recent_failures", webspace_id or "", {"target_id": target_id, "limit": limit}))
        return {"ok": True, "failures": [{"reason": "no_match"}]}

    def get_desktop_registry_lookup(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        include_live: bool = True,
    ) -> dict:
        self.calls.append(("get_desktop_registry_lookup", webspace_id or "", {"target_id": target_id, "include_live": include_live}))
        return {"ok": True, "lookups": {"modal_id": [{"value": "nlu_teacher_modal"}]}}

    def describe_skill_nlu(self, skill_id: str, *, target_id: str | None = None) -> dict:
        self.calls.append(("describe_skill_nlu", skill_id, {"target_id": target_id}))
        return {"ok": True, "owner": {"type": "skill", "id": skill_id}, "nlu": {"intents": {}}}

    def describe_scenario_nlu(self, scenario_id: str, *, target_id: str | None = None) -> dict:
        self.calls.append(("describe_scenario_nlu", scenario_id, {"target_id": target_id}))
        return {"ok": True, "owner": {"type": "scenario", "id": scenario_id}, "nlu": {"intents": {}}}

    def describe_sdk_surface(self, *, target_id: str | None = None, level: str = "std") -> dict:
        self.calls.append(("describe_sdk_surface", level, {"target_id": target_id}))
        return {"ok": True, "surface_id": "adaos.sdk.describe_surface.v1"}

    def list_nlu_authoring_templates(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        owner_type: str | None = None,
        owner_id: str | None = None,
        include_system_actions: bool = True,
    ) -> dict:
        self.calls.append(
            (
                "list_nlu_authoring_templates",
                webspace_id or "",
                {
                    "target_id": target_id,
                    "owner_type": owner_type,
                    "owner_id": owner_id,
                    "include_system_actions": include_system_actions,
                },
            )
        )
        return {"ok": True, "templates": [{"id": "tpl.test", "owner": {"type": owner_type, "id": owner_id}}]}

    def list_nlu_authoring_training_targets(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        include_system_actions: bool = True,
    ) -> dict:
        self.calls.append(
            (
                "list_nlu_authoring_training_targets",
                webspace_id or "",
                {"target_id": target_id, "include_system_actions": include_system_actions},
            )
        )
        return {"ok": True, "targets": [{"type": "skill", "id": "weather_skill"}]}

    def preview_nlu_authoring_template_patch(
        self,
        *,
        operation: str,
        target: dict,
        intent: str,
        target_id: str | None = None,
        webspace_id: str | None = None,
        text: str | None = None,
        pattern: str | None = None,
        slots: dict | None = None,
        base_fingerprint: str | None = None,
    ) -> dict:
        self.calls.append(
            (
                "preview_nlu_authoring_template_patch",
                webspace_id or "",
                {
                    "target_id": target_id,
                    "operation": operation,
                    "target": target,
                    "intent": intent,
                    "text": text,
                    "pattern": pattern,
                    "slots": slots or {},
                    "base_fingerprint": base_fingerprint,
                },
            )
        )
        return {"ok": True, "status": "ready", "normalized_patch": {"operation": operation}}

    def preview_desktop_action(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        action_id: str | None = None,
        intent: str | None = None,
        host_action: str | None = None,
        params: dict | None = None,
    ) -> dict:
        self.calls.append(
            (
                "preview_desktop_action",
                webspace_id or "",
                {"target_id": target_id, "action_id": action_id, "intent": intent, "host_action": host_action, "params": params or {}},
            )
        )
        return {"ok": True, "status": "ready", "would_dispatch": {"target": host_action or "desktop.modal.open"}}

    def add_nlu_authoring_device_alias(
        self,
        *,
        device_ref: str,
        alias: str,
        locale: str | None = None,
        actor: str | None = None,
        base_fingerprint: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        self.calls.append(
            (
                "add_nlu_authoring_device_alias",
                device_ref,
                {
                    "alias": alias,
                    "locale": locale,
                    "actor": actor,
                    "base_fingerprint": base_fingerprint,
                    "dry_run": dry_run,
                },
            )
        )
        return {"ok": True, "status": "proposed" if dry_run else "applied", "device_ref": device_ref}

    def remove_nlu_authoring_device_alias(
        self,
        *,
        device_ref: str,
        alias: str,
        locale: str | None = None,
        actor: str | None = None,
        base_fingerprint: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        self.calls.append(
            (
                "remove_nlu_authoring_device_alias",
                device_ref,
                {
                    "alias": alias,
                    "locale": locale,
                    "actor": actor,
                    "base_fingerprint": base_fingerprint,
                    "dry_run": dry_run,
                },
            )
        )
        return {"ok": True, "status": "proposed" if dry_run else "applied", "device_ref": device_ref}

    def deprecate_nlu_authoring_device_alias(
        self,
        *,
        device_ref: str,
        alias: str,
        locale: str | None = None,
        actor: str | None = None,
        base_fingerprint: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict:
        self.calls.append(
            (
                "deprecate_nlu_authoring_device_alias",
                device_ref,
                {
                    "alias": alias,
                    "locale": locale,
                    "actor": actor,
                    "base_fingerprint": base_fingerprint,
                    "dry_run": dry_run,
                },
            )
        )
        return {"ok": True, "status": "proposed" if dry_run else "applied", "device_ref": device_ref}

    def get_profileops_status(self, target_id: str) -> dict:
        self.calls.append(("get_profileops_status", target_id, {}))
        return {"target_id": target_id, "report_count": 1, "latest_session": {"session_id": "mem-001"}}

    def list_profileops_sessions(self, target_id: str, *, state: str | None = None, suspected_only: bool = False) -> dict:
        self.calls.append(("list_profileops_sessions", target_id, {"state": state, "suspected_only": suspected_only}))
        return {"target_id": target_id, "sessions": [{"session_id": "mem-001"}]}

    def get_profileops_session(self, target_id: str, session_id: str) -> dict:
        self.calls.append(("get_profileops_session", target_id, {"session_id": session_id}))
        return {"target_id": target_id, "session": {"session_id": session_id}}

    def list_profileops_incidents(self, target_id: str) -> dict:
        self.calls.append(("list_profileops_incidents", target_id, {}))
        return {"target_id": target_id, "incidents": [{"session_id": "mem-001"}]}

    def list_profileops_artifacts(self, target_id: str, session_id: str) -> dict:
        self.calls.append(("list_profileops_artifacts", target_id, {"session_id": session_id}))
        return {"target_id": target_id, "artifacts": [{"artifact_id": "art-1"}]}

    def get_profileops_artifact(self, target_id: str, session_id: str, artifact_id: str, *, offset: int = 0, max_bytes: int = 256 * 1024) -> dict:
        self.calls.append(
            ("get_profileops_artifact", target_id, {"session_id": session_id, "artifact_id": artifact_id, "offset": offset, "max_bytes": max_bytes})
        )
        return {"target_id": target_id, "artifact": {"artifact_id": artifact_id}, "exists": True}

    def start_profileops_session(self, target_id: str, *, profile_mode: str = "sampled_profile", reason: str = "root_mcp.memory.start", trigger_source: str = "root_mcp") -> dict:
        self.calls.append(("start_profileops_session", target_id, {"profile_mode": profile_mode, "reason": reason, "trigger_source": trigger_source}))
        return {"target_id": target_id, "profile": {"control": {"session": {"session_id": "mem-101", "profile_mode": profile_mode}}}}

    def stop_profileops_session(self, target_id: str, session_id: str, *, reason: str = "root_mcp.memory.stop") -> dict:
        self.calls.append(("stop_profileops_session", target_id, {"session_id": session_id, "reason": reason}))
        return {"target_id": target_id, "profile": {"control": {"session": {"session_id": session_id, "session_state": "cancelled"}}}}

    def retry_profileops_session(self, target_id: str, session_id: str, *, reason: str = "root_mcp.memory.retry") -> dict:
        self.calls.append(("retry_profileops_session", target_id, {"session_id": session_id, "reason": reason}))
        return {"target_id": target_id, "profile": {"control": {"retry_of_session_id": session_id, "session": {"session_id": "mem-102"}}}}

    def publish_profileops_session(self, target_id: str, session_id: str, *, reason: str = "root_mcp.memory.publish") -> dict:
        self.calls.append(("publish_profileops_session", target_id, {"session_id": session_id, "reason": reason}))
        return {"target_id": target_id, "profile": {"control": {"session": {"session_id": session_id, "publish_state": "published"}}}}

    def list_managed_targets(self, *, environment: str | None = None) -> dict:
        self.calls.append(("list_managed_targets", environment or "", {}))
        return {"targets": [{"target_id": "hub:test-subnet"}]}

    def get_managed_target(self, target_id: str) -> dict:
        self.calls.append(("get_managed_target", target_id, {}))
        return {"target": {"target_id": target_id}}

    def get_operational_surface(self, target_id: str) -> dict:
        self.calls.append(("get_operational_surface", target_id, {}))
        return {"target_id": target_id, "operational_surface": {"published_by": "skill:infra_access_skill"}}

    def get_target_status(self, target_id: str) -> dict:
        self.calls.append(("get_target_status", target_id, {}))
        return {"target_id": target_id, "status": "ok"}

    def get_target_runtime_summary(self, target_id: str) -> dict:
        self.calls.append(("get_target_runtime_summary", target_id, {}))
        return {"target_id": target_id, "runtime": {"skills_active": 2}}

    def get_target_activity_log(self, target_id: str, *, limit: int = 50, errors_only: bool = False) -> dict:
        self.calls.append(("get_target_activity_log", target_id, {"limit": limit, "errors_only": errors_only}))
        return {"target_id": target_id, "activity": [{"status": "ok"}]}

    def get_target_capability_usage_summary(self, target_id: str, *, limit: int = 200) -> dict:
        self.calls.append(("get_target_capability_usage_summary", target_id, {"limit": limit}))
        return {"target_id": target_id, "usage": [{"tool_id": "hub.get_status", "count": 3}]}

    def get_target_logs(self, target_id: str, *, tail: int = 200) -> dict:
        self.calls.append(("get_target_logs", target_id, {"tail": tail}))
        return {"target_id": target_id, "logs": {"files": []}}

    def run_target_healthchecks(self, target_id: str) -> dict:
        self.calls.append(("run_target_healthchecks", target_id, {}))
        return {"target_id": target_id, "healthchecks": {"status": "ok"}}

    def recent_audit(
        self,
        *,
        limit: int = 50,
        tool_id: str | None = None,
        trace_id: str | None = None,
        target_id: str | None = None,
        subnet_id: str | None = None,
    ) -> dict:
        self.calls.append(
            (
                "recent_audit",
                target_id or "",
                {"limit": limit, "tool_id": tool_id, "trace_id": trace_id, "subnet_id": subnet_id},
            )
        )
        return {"events": [{"tool_id": tool_id or "hub.get_status"}]}

    def get_yjs_load_mark_history(
        self,
        *,
        limit: int = 100,
        webspace_id: str | None = None,
        kind: str | None = None,
        bucket_id: str | None = None,
        display_contains: str | None = None,
        status: str | None = None,
        last_source: str | None = None,
        since_ts: float | None = None,
        until_ts: float | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_yjs_load_mark_history",
                webspace_id or "",
                {
                    "limit": limit,
                    "kind": kind,
                    "bucket_id": bucket_id,
                    "display_contains": display_contains,
                    "status": status,
                    "last_source": last_source,
                    "since_ts": since_ts,
                    "until_ts": until_ts,
                },
            )
        )
        return {"history": {"count": 1, "items": [{"bucket_id": bucket_id or "_by_owner/unknown"}]}}

    def get_yjs_logs(
        self,
        *,
        limit: int = 5,
        lines: int = 200,
        contains: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        page_size: int = 50,
        file: str | None = None,
        scope: str | None = None,
        include_hub: bool | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_yjs_logs",
                "",
                {"limit": limit, "lines": lines, "contains": contains, "query": query, "cursor": cursor, "page_size": page_size, "file": file, "scope": scope, "include_hub": include_hub},
            )
        )
        return {"logs": {"category": "yjs", "items": [{"rel": file or "yjs_load_mark.jsonl"}]}}

    def get_skill_logs(
        self,
        *,
        limit: int = 5,
        lines: int = 200,
        skill: str | None = None,
        contains: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        page_size: int = 50,
        file: str | None = None,
        scope: str | None = None,
        include_hub: bool | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_skill_logs",
                skill or "",
                {"limit": limit, "lines": lines, "contains": contains, "query": query, "cursor": cursor, "page_size": page_size, "file": file, "scope": scope, "include_hub": include_hub},
            )
        )
        return {"logs": {"category": "skills", "items": [{"rel": f"service.{skill or 'infra_access_skill'}.log"}]}}

    def get_adaos_logs(
        self,
        *,
        limit: int = 5,
        lines: int = 200,
        contains: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        page_size: int = 50,
        file: str | None = None,
        scope: str | None = None,
        include_hub: bool | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_adaos_logs",
                "",
                {"limit": limit, "lines": lines, "contains": contains, "query": query, "cursor": cursor, "page_size": page_size, "file": file, "scope": scope, "include_hub": include_hub},
            )
        )
        return {"logs": {"category": "adaos", "items": [{"rel": "adaos.log"}]}}

    def get_events_logs(
        self,
        *,
        limit: int = 5,
        lines: int = 200,
        contains: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        page_size: int = 50,
        file: str | None = None,
        scope: str | None = None,
        include_hub: bool | None = None,
    ) -> dict:
        self.calls.append(
            (
                "get_events_logs",
                "",
                {"limit": limit, "lines": lines, "contains": contains, "query": query, "cursor": cursor, "page_size": page_size, "file": file, "scope": scope, "include_hub": include_hub},
            )
        )
        return {"logs": {"category": "events", "items": [{"rel": file or "events.log"}]}}

    def get_subnet_info(self, *, target_id: str | None = None) -> dict:
        self.calls.append(("get_subnet_info", target_id or "", {}))
        return {"subnet": {"target_id": target_id or "hub:test-subnet", "subnet_id": "test-subnet"}}


def test_codex_bridge_profile_roundtrip(tmp_path: Path) -> None:
    profile_path, token_path = bridge_mod.default_profile_paths(tmp_path, "adaos-test-hub")
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        subnet_id="test-subnet",
        zone="lab-a",
        server_name="adaos-test-hub",
    )
    stored_profile_path, stored_token_path = bridge_mod.write_codex_bridge_profile(
        profile_path=profile_path,
        token_path=token_path,
        profile=profile,
        access_token="secret-token",
    )

    loaded = bridge_mod.load_codex_bridge_profile(stored_profile_path)

    assert stored_profile_path.exists()
    assert stored_token_path.exists()
    assert loaded.root_url == "https://root.example.test"
    assert loaded.target_id == "hub:test-subnet"
    assert loaded.subnet_id == "test-subnet"
    assert loaded.zone == "lab-a"
    assert loaded.bootstrap_mode == "mcp_session_lease"
    assert loaded.resolved_access_token() == "secret-token"


def test_codex_bridge_rejects_target_outside_binding() -> None:
    bridge = bridge_mod.CodexRootMcpBridge(
        bridge_mod.CodexBridgeProfile(
            root_url="https://root.example.test",
            target_id="hub:sn_bound",
            access_token="access-123",
        )
    )

    assert bridge._effective_target_id({}) == "hub:sn_bound"
    assert bridge._effective_target_id({"target_id": "hub:sn_bound"}) == "hub:sn_bound"
    with pytest.raises(ValueError, match="outside this bridge binding"):
        bridge._effective_target_id({"target_id": "hub:sn_other"})


def test_codex_bridge_filters_task_scoped_tools() -> None:
    bridge = bridge_mod.CodexRootMcpBridge(
        bridge_mod.CodexBridgeProfile(
            root_url="https://root.example.test",
            target_id="hub:sn_bound",
            task_id="task.bound",
            access_token="access-123",
            enabled_tools=["foundation", "get_managed_target"],
        )
    )

    assert {item["name"] for item in bridge.tool_definitions()} == {
        "foundation",
        "get_managed_target",
    }
    with pytest.raises(PermissionError, match="outside this bridge profile"):
        bridge.call_tool("get_runtime_summary", {})


def test_task_scoped_bootstrap_projects_model_text_without_transport_envelope(
    monkeypatch,
) -> None:
    class WrappedClient(_FakeRootMcpClient):
        def foundation(self) -> dict:
            return {
                "ok": True,
                "scope": {"subnet_id": "sn_bound"},
                "foundation": {
                    "id": "root-mcp-foundation",
                    "status": "experimental",
                    "build": {"version": "0.1.test"},
                    "preferred_descriptive_surface": "adaos_dev",
                    "registries": {"large": "x" * 100_000},
                },
            }

        def get_builder_context(self, **kwargs) -> dict:
            return {
                "ok": True,
                "response": {
                    "result": {
                        "builder_context": {
                            "context_id": "builder_context.v1",
                            "descriptor_level": "mini",
                            "next_tools": ["search_descriptors"],
                        }
                    }
                },
                "audit": {"large": "y" * 100_000},
            }

    bridge = bridge_mod.CodexRootMcpBridge(
        bridge_mod.CodexBridgeProfile(
            root_url="https://root.example.test",
            target_id="hub:sn_bound",
            task_id="task.bound",
            access_token="task-access",
            enabled_tools=["foundation", "get_builder_context"],
        )
    )
    monkeypatch.setattr(bridge, "_client", WrappedClient)

    definitions = {item["name"]: item for item in bridge.tool_definitions()}
    foundation = bridge.call_tool("foundation", {})
    context = bridge.call_tool(
        "get_builder_context",
        {"level": "mini", "model_text_format": "json"},
    )

    assert definitions["foundation"]["inputSchema"]["properties"]["model_text_format"]["enum"] == ["min_json"]
    assert definitions["get_builder_context"]["inputSchema"]["properties"]["model_text_format"]["enum"] == ["min_json"]
    assert foundation["structuredContent"]["foundation"]["registries"]["large"]
    assert "registries" not in foundation["content"][0]["text"]
    assert context["structuredContent"]["audit"]["large"]
    assert json.loads(context["content"][0]["text"]) == {
        "builder_context": {
            "context_id": "builder_context.v1",
            "descriptor_level": "mini",
            "next_tools": ["search_descriptors"],
        }
    }
    assert len(foundation["content"][0]["text"]) < 1_000
    assert len(context["content"][0]["text"]) < 1_000


def test_model_text_formats_preserve_canonical_structured_content(monkeypatch) -> None:
    payload = {
        "schema": "adaos.test.overview.v1",
        "items": [
            {"id": "one", "title": "First", "status": "ready"},
            {"id": "two", "title": "Second", "status": "blocked"},
        ],
    }
    projections = {
        output_format: bridge_mod._tool_text(payload, model_text_format=output_format)
        for output_format in ("json", "min_json", "jsonl", "toon")
    }

    for output_format, result in projections.items():
        assert result["structuredContent"] == payload
        metadata = result["_meta"]["adaos/modelProjection"]
        assert metadata["canonical_format"] == "json"
        assert metadata["model_text_format"] == output_format
        assert metadata["token_estimate"] > 0
    assert projections["json"]["content"][0]["text"] != projections["min_json"]["content"][0]["text"]
    assert projections["toon"]["content"][0]["text"].startswith("path\tvalue")

    compact = bridge_mod._tool_text(
        {"response": {"result": {"search": payload}}, "audit": {"large": "metadata"}},
        model_text_format="min_json",
        model_payload={"search": payload},
    )
    assert json.loads(compact["content"][0]["text"]) == {"search": payload}
    assert compact["structuredContent"]["audit"] == {"large": "metadata"}
    assert (
        compact["_meta"]["adaos/modelProjection"]["token_estimate"]
        < compact["_meta"]["adaos/modelProjection"]["canonical_token_estimate"]
    )

    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        access_token="access-123",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)
    response = bridge.call_tool(
        "context_resolve",
        {
            "subject_refs": ["project:demo"],
            "purpose": "builder.automation",
            "model_text_format": "toon",
        },
    )
    definition = next(item for item in bridge.tool_definitions() if item["name"] == "context_resolve")
    compile_definition = next(
        item for item in bridge.tool_definitions() if item["name"] == "context_compile"
    )

    assert response["structuredContent"]["resolution"]["status"] == "ready"
    assert response["_meta"]["adaos/modelProjection"]["model_text_format"] == "toon"
    assert fake_client.calls[-1][2] == {
        "subject_refs": ["project:demo"],
        "purpose": "builder.automation",
    }
    assert "model_text_format" in definition["inputSchema"]["properties"]
    assert "base_packet_ref" in compile_definition["inputSchema"]["properties"]


def test_model_output_limit_replaces_oversized_text_and_structured_content(
    monkeypatch,
) -> None:
    monkeypatch.setenv("ADAOS_MCP_MODEL_OUTPUT_MAX_BYTES", "4096")
    payload = {"items": [{"id": "large", "body": "x" * 10_000}]}

    result = bridge_mod._tool_text(
        payload,
        model_text_format="min_json",
    )

    limited = result["structuredContent"]
    assert limited["schema"] == "adaos.mcp.output_limited.v1"
    assert limited["status"] == "output_limited"
    assert limited["output_bytes"] > limited["limit_bytes"]
    assert limited["digest"].startswith("sha256:")
    assert json.loads(result["content"][0]["text"]) == limited
    assert result["_meta"]["adaos/modelProjection"]["output_limited"] is True


def test_codex_bridge_exposes_dev_ticket_workflow(monkeypatch) -> None:
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        access_token="access-123",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)

    definitions = {item["name"]: item for item in bridge.tool_definitions()}
    listed = bridge.call_tool(
        "list_dev_tickets",
        {"status_group": "open", "component_ref": "skill:demo", "model_text_format": "min_json"},
    )
    backlog = bridge.call_tool(
        "get_core_dev_ticket_backlog",
        {"impact": "blocker", "model_text_format": "min_json"},
    )
    created = bridge.call_tool(
        "create_dev_ticket",
        {"summary": "Demo improvement", "component_ref": "skill:demo"},
    )
    operated = bridge.call_tool(
        "operate_dev_ticket",
        {
            "ticket_id": "dticket.demo",
            "operation": "comment",
            "actor": "codex:test",
            "payload": {"body": "Started"},
        },
    )

    assert {
        "list_dev_tickets",
        "get_dev_ticket",
        "get_core_dev_ticket_backlog",
        "list_dev_ticket_events",
        "create_dev_ticket",
        "operate_dev_ticket",
        "list_dev_ticket_artifacts",
        "get_dev_ticket_artifact",
    } <= definitions.keys()
    assert listed["structuredContent"]["count"] == 1
    assert backlog["structuredContent"]["items"][0]["impact"] == "blocker"
    assert listed["_meta"]["adaos/modelProjection"]["model_text_format"] == "min_json"
    assert created["structuredContent"]["ticket"]["ticket_id"] == "dticket.new"
    assert operated["structuredContent"]["ticket"]["status"] == "comment"
    assert fake_client.calls[-1][2]["payload"] == {"body": "Started"}


def test_codex_bridge_handles_initialize_and_tool_calls(monkeypatch) -> None:
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        subnet_id="test-subnet",
        access_token="access-123",
        server_name="adaos-test-hub",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)

    initialize = bridge.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    tools_list = bridge.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
    status = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "get_status", "arguments": {}},
        }
    )
    architecture = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "get_architecture_catalog", "arguments": {}},
        }
    )
    builder_context = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 40,
            "method": "tools/call",
            "params": {
                "name": "get_builder_context",
                "arguments": {
                    "webspace_id": "desktop",
                    "level": "mini",
                    "request_locale": "ru",
                    "preferred_locales": ["en"],
                    "include_payloads": True,
                },
            },
        }
    )
    named_entities = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 41,
            "method": "tools/call",
            "params": {"name": "get_named_entity_registry", "arguments": {"webspace_id": "desktop", "kind": "device.browser"}},
        }
    )
    nlu_context = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 42,
            "method": "tools/call",
            "params": {
                "name": "get_nlu_authoring_context",
                "arguments": {"webspace_id": "desktop", "kind": "device.browser", "request_locale": "ru", "preferred_locales": ["en"]},
            },
        }
    )
    nlu_check = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 421,
            "method": "tools/call",
            "params": {
                "name": "check_nlu_phrase",
                "arguments": {"text": "weather in Berlin", "webspace_id": "desktop", "use_rasa": False},
            },
        }
    )
    nlu_trace = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 422,
            "method": "tools/call",
            "params": {
                "name": "get_nlu_trace",
                "arguments": {"webspace_id": "desktop", "request_id": "req-1", "limit": 12},
            },
        }
    )
    nlu_dialog = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 423,
            "method": "tools/call",
            "params": {
                "name": "get_nlu_dialog_context",
                "arguments": {"webspace_id": "desktop", "candidate_id": "cand-1", "limit": 7},
            },
        }
    )
    nlu_failures = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 424,
            "method": "tools/call",
            "params": {"name": "get_nlu_recent_failures", "arguments": {"webspace_id": "desktop", "limit": 9}},
        }
    )
    desktop_lookup = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 425,
            "method": "tools/call",
            "params": {"name": "lookup_desktop_registry", "arguments": {"webspace_id": "desktop", "include_live": False}},
        }
    )
    skill_nlu = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 426,
            "method": "tools/call",
            "params": {"name": "describe_skill_nlu", "arguments": {"skill_id": "weather_skill"}},
        }
    )
    scenario_nlu = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 427,
            "method": "tools/call",
            "params": {"name": "describe_scenario_nlu", "arguments": {"scenario_id": "web_desktop"}},
        }
    )
    sdk_surface = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 428,
            "method": "tools/call",
            "params": {"name": "describe_sdk_surface", "arguments": {"level": "mini"}},
        }
    )
    nlu_templates = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 429,
            "method": "tools/call",
            "params": {
                "name": "list_nlu_templates",
                "arguments": {"webspace_id": "desktop", "owner_type": "skill", "owner_id": "weather_skill"},
            },
        }
    )
    nlu_targets = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 430,
            "method": "tools/call",
            "params": {"name": "list_nlu_training_targets", "arguments": {"webspace_id": "desktop", "include_system_actions": False}},
        }
    )
    preview_patch = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 431,
            "method": "tools/call",
            "params": {
                "name": "preview_nlu_template_patch",
                "arguments": {
                    "webspace_id": "desktop",
                    "operation": "add_regex_rule",
                    "target": {"type": "skill", "id": "weather_skill"},
                    "intent": "desktop.open_weather",
                    "text": "weather in Berlin",
                    "pattern": r"\bweather\b",
                },
            },
        }
    )
    preview_action = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 432,
            "method": "tools/call",
            "params": {
                "name": "preview_desktop_action",
                "arguments": {"webspace_id": "desktop", "action_id": "host.desktop.modal.open", "params": {"modal_id": "nlu_teacher_modal"}},
            },
        }
    )
    add_alias = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 43,
            "method": "tools/call",
            "params": {
                "name": "add_device_alias",
                "arguments": {
                    "device_ref": "browser:browser-1",
                    "alias": "office browser",
                    "locale": "en",
                    "base_fingerprint": "fp-1",
                    "dry_run": True,
                },
            },
        }
    )
    remove_alias = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 44,
            "method": "tools/call",
            "params": {
                "name": "remove_device_alias",
                "arguments": {
                    "device_ref": "browser:browser-1",
                    "alias": "office browser",
                    "locale": "en",
                    "base_fingerprint": "fp-2",
                    "dry_run": True,
                },
            },
        }
    )
    deprecate_alias = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 45,
            "method": "tools/call",
            "params": {
                "name": "deprecate_device_alias",
                "arguments": {
                    "device_ref": "browser:browser-1",
                    "alias": "old browser",
                    "locale": "en",
                    "base_fingerprint": "fp-3",
                    "dry_run": True,
                },
            },
        }
    )
    profileops = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "get_profileops_status", "arguments": {}},
        }
    )
    profileops_start = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "start_profileops_session", "arguments": {"profile_mode": "trace_profile"}},
        }
    )
    load_mark_history = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "get_yjs_load_mark_history",
                "arguments": {"webspace_id": "desktop", "kind": "owner", "bucket_id": "_by_owner/unknown", "limit": 25},
            },
        }
    )
    yjs_logs = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {
                "name": "get_yjs_logs",
                "arguments": {
                    "limit": 3,
                    "lines": 120,
                    "contains": "load_mark",
                    "query": "timeout",
                    "cursor": "cursor-1",
                    "page_size": 25,
                    "scope": "subnet_active",
                    "include_hub": False,
                },
            },
        }
    )
    subnet_info = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "get_subnet_info", "arguments": {}},
        }
    )

    assert initialize is not None
    assert initialize["result"]["serverInfo"]["name"] == "adaos-test-hub"
    assert "hub:test-subnet" in initialize["result"]["instructions"]
    assert "AdaOSDevPlane" in initialize["result"]["instructions"]
    assert tools_list is not None
    tool_names = {item["name"] for item in tools_list["result"]["tools"]}
    assert "get_status" in tool_names
    assert "get_builder_context" in tool_names
    assert "get_architecture_catalog" in tool_names
    assert "get_named_entity_registry" in tool_names
    assert "get_nlu_authoring_context" in tool_names
    assert "check_nlu_phrase" in tool_names
    assert "get_nlu_trace" in tool_names
    assert "get_nlu_dialog_context" in tool_names
    assert "get_nlu_recent_failures" in tool_names
    assert "lookup_desktop_registry" in tool_names
    assert "describe_skill_nlu" in tool_names
    assert "describe_scenario_nlu" in tool_names
    assert "describe_sdk_surface" in tool_names
    assert "list_nlu_templates" in tool_names
    assert "list_nlu_training_targets" in tool_names
    assert "preview_nlu_template_patch" in tool_names
    assert "preview_desktop_action" in tool_names
    assert "add_device_alias" in tool_names
    assert "remove_device_alias" in tool_names
    assert "deprecate_device_alias" in tool_names
    assert "get_sdk_metadata" in tool_names
    assert "get_profileops_status" in tool_names
    assert "list_profileops_sessions" in tool_names
    assert "start_profileops_session" in tool_names
    assert "get_yjs_load_mark_history" in tool_names
    assert "get_yjs_logs" in tool_names
    assert "get_skill_logs" in tool_names
    assert "get_adaos_logs" in tool_names
    assert "get_events_logs" in tool_names
    assert "get_subnet_info" in tool_names
    assert status is not None
    assert status["result"]["structuredContent"]["target_id"] == "hub:test-subnet"
    assert architecture is not None
    assert architecture["result"]["structuredContent"]["descriptor"]["payload"]["page_count"] == 3
    assert builder_context is not None
    assert builder_context["result"]["structuredContent"]["builder_context"]["context_id"] == "builder_context.v1"
    assert named_entities is not None
    assert named_entities["result"]["structuredContent"]["descriptor"]["payload"]["items"][0]["canonical_ref"] == "device:browser:browser-1"
    assert nlu_context is not None
    assert nlu_context["result"]["structuredContent"]["context"]["plane_id"] == "nlu_authoring"
    assert nlu_check is not None
    assert nlu_check["result"]["structuredContent"]["check"]["intent"] == "desktop.open_weather"
    assert nlu_trace is not None
    assert nlu_trace["result"]["structuredContent"]["trace"][0]["request_id"] == "req-1"
    assert nlu_dialog is not None
    assert nlu_dialog["result"]["structuredContent"]["threads_by_request"][0]["request_id"] is None
    assert nlu_failures is not None
    assert nlu_failures["result"]["structuredContent"]["failures"][0]["reason"] == "no_match"
    assert desktop_lookup is not None
    assert desktop_lookup["result"]["structuredContent"]["lookups"]["modal_id"][0]["value"] == "nlu_teacher_modal"
    assert skill_nlu is not None
    assert skill_nlu["result"]["structuredContent"]["owner"]["id"] == "weather_skill"
    assert scenario_nlu is not None
    assert scenario_nlu["result"]["structuredContent"]["owner"]["id"] == "web_desktop"
    assert sdk_surface is not None
    assert sdk_surface["result"]["structuredContent"]["surface_id"] == "adaos.sdk.describe_surface.v1"
    assert nlu_templates is not None
    assert nlu_templates["result"]["structuredContent"]["templates"][0]["id"] == "tpl.test"
    assert nlu_targets is not None
    assert nlu_targets["result"]["structuredContent"]["targets"][0]["id"] == "weather_skill"
    assert preview_patch is not None
    assert preview_patch["result"]["structuredContent"]["status"] == "ready"
    assert preview_action is not None
    assert preview_action["result"]["structuredContent"]["would_dispatch"]["target"] == "desktop.modal.open"
    assert add_alias is not None
    assert add_alias["result"]["structuredContent"]["status"] == "proposed"
    assert remove_alias is not None
    assert remove_alias["result"]["structuredContent"]["status"] == "proposed"
    assert deprecate_alias is not None
    assert deprecate_alias["result"]["structuredContent"]["status"] == "proposed"
    assert profileops is not None
    assert profileops["result"]["structuredContent"]["latest_session"]["session_id"] == "mem-001"
    assert profileops_start is not None
    assert profileops_start["result"]["structuredContent"]["profile"]["control"]["session"]["profile_mode"] == "trace_profile"
    assert load_mark_history is not None
    assert load_mark_history["result"]["structuredContent"]["history"]["count"] == 1
    assert yjs_logs is not None
    assert yjs_logs["result"]["structuredContent"]["logs"]["category"] == "yjs"
    assert subnet_info is not None
    assert subnet_info["result"]["structuredContent"]["subnet"]["subnet_id"] == "test-subnet"
    assert ("get_target_status", "hub:test-subnet", {}) in fake_client.calls
    assert (
        "get_adaos_dev_architecture_catalog",
        "",
        {
            "query": None,
            "roots": [],
            "depth": 1,
            "limit": 12,
            "cursor": None,
            "if_none_match": None,
            "since_digest": None,
        },
    ) in fake_client.calls
    assert (
        "get_builder_context",
        "desktop",
        {
            "level": "mini",
            "request_locale": "ru",
            "preferred_locales": ["en"],
            "include_live": True,
            "include_hints": True,
            "include_payloads": True,
        },
    ) in fake_client.calls
    assert (
        "get_adaos_dev_named_entity_registry",
        "desktop",
        {
            "kind": "device.browser",
            "limit": 20,
            "offset": 0,
            "include_conflicts": False,
        },
    ) in fake_client.calls
    assert (
        "get_nlu_authoring_context",
        "desktop",
        {
            "target_id": None,
            "kind": "device.browser",
            "request_locale": "ru",
            "preferred_locales": ["en"],
            "include_live": True,
            "include_hints": True,
        },
    ) in fake_client.calls
    assert (
        "check_nlu_authoring_phrase",
        "desktop",
        {
            "text": "weather in Berlin",
            "target_id": None,
            "use_rasa": False,
            "emit_trace": False,
            "request_locale": None,
            "preferred_locales": [],
        },
    ) in fake_client.calls
    assert (
        "get_nlu_authoring_trace",
        "desktop",
        {"target_id": None, "request_id": "req-1", "candidate_id": None, "limit": 12},
    ) in fake_client.calls
    assert (
        "get_nlu_authoring_dialog_context",
        "desktop",
        {"target_id": None, "request_id": None, "candidate_id": "cand-1", "limit": 7},
    ) in fake_client.calls
    assert ("get_nlu_authoring_recent_failures", "desktop", {"target_id": None, "limit": 9}) in fake_client.calls
    assert ("get_desktop_registry_lookup", "desktop", {"target_id": None, "include_live": False}) in fake_client.calls
    assert ("describe_skill_nlu", "weather_skill", {"target_id": None}) in fake_client.calls
    assert ("describe_scenario_nlu", "web_desktop", {"target_id": None}) in fake_client.calls
    assert ("describe_sdk_surface", "mini", {"target_id": None}) in fake_client.calls
    assert (
        "list_nlu_authoring_templates",
        "desktop",
        {"target_id": None, "owner_type": "skill", "owner_id": "weather_skill", "include_system_actions": True},
    ) in fake_client.calls
    assert (
        "list_nlu_authoring_training_targets",
        "desktop",
        {"target_id": None, "include_system_actions": False},
    ) in fake_client.calls
    assert (
        "preview_nlu_authoring_template_patch",
        "desktop",
        {
            "target_id": None,
            "operation": "add_regex_rule",
            "target": {"type": "skill", "id": "weather_skill"},
            "intent": "desktop.open_weather",
            "text": "weather in Berlin",
            "pattern": r"\bweather\b",
            "slots": {},
            "base_fingerprint": None,
        },
    ) in fake_client.calls
    assert (
        "preview_desktop_action",
        "desktop",
        {
            "target_id": None,
            "action_id": "host.desktop.modal.open",
            "intent": None,
            "host_action": None,
            "params": {"modal_id": "nlu_teacher_modal"},
        },
    ) in fake_client.calls
    assert (
        "add_nlu_authoring_device_alias",
        "browser:browser-1",
        {"alias": "office browser", "locale": "en", "actor": None, "base_fingerprint": "fp-1", "dry_run": True},
    ) in fake_client.calls
    assert (
        "remove_nlu_authoring_device_alias",
        "browser:browser-1",
        {"alias": "office browser", "locale": "en", "actor": None, "base_fingerprint": "fp-2", "dry_run": True},
    ) in fake_client.calls
    assert (
        "deprecate_nlu_authoring_device_alias",
        "browser:browser-1",
        {"alias": "old browser", "locale": "en", "actor": None, "base_fingerprint": "fp-3", "dry_run": True},
    ) in fake_client.calls
    assert ("get_profileops_status", "hub:test-subnet", {}) in fake_client.calls
    assert ("start_profileops_session", "hub:test-subnet", {"profile_mode": "trace_profile", "reason": "root_mcp.memory.start", "trigger_source": "root_mcp"}) in fake_client.calls
    assert ("get_yjs_load_mark_history", "desktop", {"limit": 25, "kind": "owner", "bucket_id": "_by_owner/unknown", "display_contains": None, "status": None, "last_source": None, "since_ts": None, "until_ts": None}) in fake_client.calls
    assert (
        "get_yjs_logs",
        "",
        {"limit": 3, "lines": 120, "contains": "load_mark", "query": "timeout", "cursor": "cursor-1", "page_size": 25, "file": None, "scope": "subnet_active", "include_hub": False},
    ) in fake_client.calls
    assert ("get_subnet_info", "", {}) in fake_client.calls


def test_task_scoped_sdk_metadata_enforces_bounded_mini(monkeypatch) -> None:
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        task_id="task.sdk-metadata",
        task_scopes=["read_requirements"],
        context_query="Show token usage and remaining quota",
        capabilities=["development.read.descriptors"],
        enabled_tools=["get_sdk_metadata"],
        access_token="task-access",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)

    listed = bridge.handle_request(
        {"jsonrpc": "2.0", "id": "tools", "method": "tools/list", "params": {}}
    )

    result = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "sdk-metadata",
            "method": "tools/call",
            "params": {
                "name": "get_sdk_metadata",
                "arguments": {
                    "level": "rich",
                    "limit": 50,
                    "model_text_format": "json",
                },
            },
        }
    )

    assert listed is not None
    definition = next(
        item
        for item in listed["result"]["tools"]
        if item["name"] == "get_sdk_metadata"
    )
    assert definition["inputSchema"]["properties"]["level"]["default"] == "mini"
    assert definition["inputSchema"]["properties"]["level"]["enum"] == ["mini"]
    assert definition["inputSchema"]["properties"]["limit"]["maximum"] == 24
    assert definition["inputSchema"]["properties"]["model_text_format"]["enum"] == ["min_json"]
    assert result is not None
    assert result["result"].get("isError") is not True
    assert result["result"]["_meta"]["adaos/modelProjection"]["model_text_format"] == "min_json"
    assert (
        "get_adaos_dev_sdk_metadata",
        "mini",
        {
            "query": "Show token usage and remaining quota",
            "limit": 24,
            "cursor": None,
            "purpose": "authoring",
            "consumer": "builder",
            "if_none_match": None,
            "since_digest": None,
        },
    ) in fake_client.calls


def test_task_scoped_descriptor_search_defaults_query_and_bounds_drilldown(monkeypatch) -> None:
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        task_id="task.descriptor-search",
        task_scopes=["read_requirements"],
        context_query="Show token usage and remaining quota",
        capabilities=["development.read.descriptors"],
        enabled_tools=["search_descriptors", "get_descriptor_item"],
        access_token="task-access",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)

    definitions = {item["name"]: item for item in bridge.tool_definitions()}
    search = bridge.call_tool(
        "search_descriptors",
        {"limit": 50, "model_text_format": "json"},
    )
    detail = bridge.call_tool(
        "get_descriptor_item",
        {
            "descriptor_id": "sdk_metadata",
            "item_id": "adaos.sdk.control_plane.list_quota_objects",
            "level": "rich",
            "model_text_format": "json",
        },
    )

    assert definitions["search_descriptors"]["inputSchema"]["properties"]["limit"]["maximum"] == 6
    assert definitions["get_descriptor_item"]["inputSchema"]["properties"]["level"]["enum"] == ["std"]
    assert search["_meta"]["adaos/modelProjection"]["model_text_format"] == "min_json"
    assert detail["_meta"]["adaos/modelProjection"]["model_text_format"] == "min_json"
    assert json.loads(search["content"][0]["text"]) == search["structuredContent"]
    assert json.loads(detail["content"][0]["text"]) == detail["structuredContent"]
    assert (
        "search_descriptors",
        "Show token usage and remaining quota",
        {"descriptor_ids": [], "kinds": [], "limit": 6, "cursor": None},
    ) in fake_client.calls
    assert (
        "get_descriptor_item",
        "sdk_metadata",
        {
            "item_id": "adaos.sdk.control_plane.list_quota_objects",
            "level": "std",
            "purpose": "authoring",
            "consumer": "builder",
        },
    ) in fake_client.calls


def test_task_scoped_context_search_is_explicit_and_bounded(monkeypatch) -> None:
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        task_id="task.context-search",
        task_scopes=["read_context_capsules"],
        context_query="manifest contract",
        capabilities=["context.read"],
        enabled_tools=["search_context", "get_context_capsule"],
        access_token="task-access",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)

    definitions = {item["name"]: item for item in bridge.tool_definitions()}
    search = bridge.call_tool("search_context", {"limit": 99})
    detail = bridge.call_tool(
        "get_context_capsule",
        {"capsule_id": "ctxcap.rule"},
    )

    assert set(definitions) == {"search_context", "get_context_capsule"}
    assert definitions["search_context"]["inputSchema"]["properties"]["limit"]["maximum"] == 6
    assert search["_meta"]["adaos/modelProjection"]["model_text_format"] == "min_json"
    assert detail["_meta"]["adaos/modelProjection"]["model_text_format"] == "min_json"
    assert (
        "search_context_capsules",
        "manifest contract",
        {
            "subject_ref": None,
            "kind": None,
            "trust_class": None,
            "limit": 6,
            "offset": 0,
        },
    ) in fake_client.calls
    assert ("get_context_capsule", "ctxcap.rule", {}) in fake_client.calls


def test_general_sdk_metadata_preserves_explicit_detail(monkeypatch) -> None:
    profile = bridge_mod.CodexBridgeProfile(
        root_url="https://root.example.test",
        target_id="hub:test-subnet",
        capabilities=["development.read.descriptors"],
        enabled_tools=["get_sdk_metadata"],
        access_token="operator-access",
    )
    bridge = bridge_mod.CodexRootMcpBridge(profile)
    fake_client = _FakeRootMcpClient()
    monkeypatch.setattr(bridge, "_client", lambda: fake_client)

    result = bridge.handle_request(
        {
            "jsonrpc": "2.0",
            "id": "sdk-metadata-rich",
            "method": "tools/call",
            "params": {
                "name": "get_sdk_metadata",
                "arguments": {
                    "level": "rich",
                    "limit": 50,
                    "model_text_format": "json",
                },
            },
        }
    )

    assert result is not None
    assert result["result"]["_meta"]["adaos/modelProjection"]["model_text_format"] == "json"
    assert (
        "get_adaos_dev_sdk_metadata",
        "rich",
        {
            "query": None,
            "limit": 50,
            "cursor": None,
            "purpose": "authoring",
            "consumer": "builder",
            "if_none_match": None,
            "since_digest": None,
        },
    ) in fake_client.calls


def test_build_codex_stdio_command_uses_profile_and_server_name(tmp_path: Path) -> None:
    profile_path = tmp_path / "adaos-test-hub.profile.json"
    command = bridge_mod.build_codex_stdio_command(
        server_name="adaos-test-hub",
        python_executable="D:\\git\\adaos\\.venv\\Scripts\\python.exe",
        profile_path=profile_path,
    )

    assert command[:4] == ["codex", "mcp", "add", "adaos-test-hub"]
    assert f"ADAOS_MCP_PROFILE={profile_path}" in command
    assert command[-6:] == ["-m", "adaos", "dev", "root", "mcp", "serve"]


def test_bridge_framing_roundtrip() -> None:
    buffer = io.BytesIO()
    payload = {"jsonrpc": "2.0", "id": 1, "method": "ping"}

    bridge_mod._write_framed_message(buffer, payload)
    buffer.seek(0)
    restored = bridge_mod._read_framed_message(buffer)

    assert restored == payload


def test_prepare_codex_writes_profile_and_prints_command(tmp_path: Path, monkeypatch) -> None:
    class _Cfg:
        subnet_id = "test-subnet"
        zone_id = "lab-a"
        root_settings = types.SimpleNamespace(base_url="https://root.example.test")

    class _FakeSetupClient:
        def get_managed_target(self, target_id: str) -> dict:
            return {"target": {"target_id": target_id, "subnet_id": "test-subnet", "zone": "lab-a"}}

        def issue_target_mcp_session(
            self,
            target_id: str,
            *,
            audience: str,
            ttl_seconds: int | None = None,
            capability_profile: str | None = None,
            capabilities: list[str] | None = None,
            note: str | None = None,
            request_id: str | None = None,
            trace_id: str | None = None,
            dry_run: bool = False,
        ) -> dict:
            return {
                "response": {
                    "result": {
                        "session_id": "sess-1",
                        "access_token": "mcp-session-secret",
                        "expires_at": "2026-04-08T12:00:00+00:00",
                        "capability_profile": capability_profile,
                        "capabilities": list(capabilities or []),
                    }
                }
            }

        def issue_target_access_token(
            self,
            target_id: str,
            *,
            audience: str,
            ttl_seconds: int | None = None,
            capabilities: list[str] | None = None,
            note: str | None = None,
            request_id: str | None = None,
            trace_id: str | None = None,
            dry_run: bool = False,
        ) -> dict:
            return {
                "response": {
                    "result": {
                        "token_id": "tok-1",
                        "access_token": "mcp-secret",
                        "expires_at": "2026-04-08T12:00:00+00:00",
                        "capabilities": list(capabilities or []),
                    }
                }
            }

    monkeypatch.setattr(
        dev_cmd,
        "_resolve_root_mcp_management_client",
        lambda **kwargs: (_FakeSetupClient(), _Cfg(), "owner_bearer"),
    )

    result = CliRunner().invoke(dev_cmd.mcp_app, ["prepare-codex", "--json"])

    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["bootstrap_mode"] == "mcp-session"
    assert payload["target_id"] == "hub:test-subnet"
    assert payload["session_id"] == "sess-1"
    assert payload["capability_profile"] == "ProfileOpsRead"
    assert payload["subnet_id"] is None
    assert payload["zone"] is None
    assert Path(payload["profile_file"]).exists()
    assert Path(payload["token_file"]).exists()
    assert Path(payload["token_file"]).read_text(encoding="utf-8").strip() == "mcp-session-secret"
    stored_profile = json.loads(Path(payload["profile_file"]).read_text(encoding="utf-8"))
    assert stored_profile["root_url"] == "https://root.example.test"
    assert stored_profile["target_id"] == "hub:test-subnet"
    assert stored_profile["bootstrap_mode"] == "mcp_session_lease"
    assert stored_profile["session_id"] == "sess-1"
    assert stored_profile["capability_profile"] == "ProfileOpsRead"
    assert payload["codex_add_command"][:4] == ["codex", "mcp", "add", "adaos-test-hub"]


def test_prepare_codex_discovers_target_through_native_mcp_fallback() -> None:
    class _NativeOnlyClient:
        def call(self, tool: str) -> dict:
            assert tool == "list_managed_targets"
            return {
                "response": {
                    "result": {
                        "targets": [
                            {
                                "target_id": "hub:test-subnet",
                                "subnet_id": "test-subnet",
                                "zone": "lab-a",
                                "status": "online",
                            }
                        ]
                    }
                }
            }

    target = dev_cmd._managed_target_via_native_mcp(
        _NativeOnlyClient(),
        "hub:test-subnet",
    )

    assert target == {
        "target": {
            "target_id": "hub:test-subnet",
            "subnet_id": "test-subnet",
            "zone": "lab-a",
            "status": "online",
        }
    }
