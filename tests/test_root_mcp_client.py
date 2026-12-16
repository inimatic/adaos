from __future__ import annotations

from adaos.services.root_mcp.client import RootMcpClient, RootMcpClientConfig


class _StubRootHttpClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method: str, path: str, **kwargs):
        self.calls.append((method, path, dict(kwargs)))
        return {"ok": True, "path": path}


def test_root_mcp_client_preserves_exact_discovery_target_on_existing_surfaces() -> None:
    stub = _StubRootHttpClient()
    client = RootMcpClient(config=RootMcpClientConfig(root_url="https://root.example.test"),
                           http=stub)  # type: ignore[arg-type]
    target = "hub:fixture-target"
    client.foundation(target_id=target)
    client.list_contracts(plane_id="profile_ops", target_id=target)
    client.list_planes(target_id=target)
    client.get_plane("profile_ops", target_id=target)
    client.get_descriptor("mcp_plane_registry", target_id=target)
    assert stub.calls[0][2]["params"] == {"target_id": target}
    assert stub.calls[1][2]["params"] == {"plane_id": "profile_ops", "target_id": target}
    assert stub.calls[2][2]["json"]["arguments"] == {"target_id": target}
    assert stub.calls[3][2]["json"]["arguments"] == {"plane_id": "profile_ops", "target_id": target}
    assert stub.calls[4][2]["params"]["target_id"] == target


def test_root_mcp_client_exposes_builder_source_recovery() -> None:
    stub = _StubRootHttpClient()
    client = RootMcpClient(
        config=RootMcpClientConfig(root_url="https://root.example.test"),
        http=stub,  # type: ignore[arg-type]
    )

    client.plan_builder_source_recovery(kind="project", artifact_id="demo")
    client.apply_builder_source_recovery(
        kind="project",
        artifact_id="demo",
        expected_plan_digest="sha256:" + "a" * 64,
        decisions={"scenario:demo": "keep_dev"},
        actor="builder:test",
        dry_run=True,
    )

    assert stub.calls[0][2]["json"]["tool_id"] == "builder.source_recovery.plan"
    assert stub.calls[1][2]["json"]["tool_id"] == "builder.source_recovery.apply"
    assert stub.calls[1][2]["json"]["arguments"]["decisions"] == {
        "scenario:demo": "keep_dev"
    }
    assert stub.calls[1][2]["json"]["dry_run"] is True


def test_root_mcp_client_exposes_descriptor_search_and_exact_item() -> None:
    stub = _StubRootHttpClient()
    client = RootMcpClient(
        config=RootMcpClientConfig(root_url="https://root.example.test"),
        http=stub,  # type: ignore[arg-type]
    )

    client.search_descriptors(
        "quota usage",
        descriptor_ids=["sdk_metadata"],
        kinds=["sdk_function"],
        limit=8,
        cursor="next-page",
    )
    client.get_descriptor_item(
        "sdk_metadata",
        "adaos.sdk.control_plane.list_quota_objects",
        level="std",
        consumer="builder",
    )

    assert stub.calls[0][2]["json"]["tool_id"] == "development.search_descriptors"
    assert stub.calls[0][2]["json"]["arguments"] == {
        "query": "quota usage",
        "descriptor_ids": ["sdk_metadata"],
        "kinds": ["sdk_function"],
        "limit": 8,
        "cursor": "next-page",
    }
    assert stub.calls[1][2]["json"]["tool_id"] == "development.get_descriptor_item"
    assert stub.calls[1][2]["json"]["arguments"]["item_id"] == (
        "adaos.sdk.control_plane.list_quota_objects"
    )
    assert stub.calls[1][2]["json"]["arguments"]["consumer"] == "builder"


def test_root_mcp_client_exposes_context_search_and_exact_capsule() -> None:
    stub = _StubRootHttpClient()
    client = RootMcpClient(
        config=RootMcpClientConfig(root_url="https://root.example.test"),
        http=stub,  # type: ignore[arg-type]
    )

    client.search_context_capsules(
        "manifest contract",
        subject_ref="prompt-rule:manifest",
        kind="procedural",
        trust_class="validated",
        limit=8,
        offset=16,
    )
    client.get_context_capsule("ctxcap.rule")

    assert stub.calls[0][2]["json"] == {
        "tool_id": "context.search",
        "arguments": {
            "query": "manifest contract",
            "subject_ref": "prompt-rule:manifest",
            "kind": "procedural",
            "trust_class": "validated",
            "limit": 8,
            "offset": 16,
        },
        "dry_run": False,
    }
    assert stub.calls[1][2]["json"] == {
        "tool_id": "context.get_capsule",
        "arguments": {"capsule_id": "ctxcap.rule"},
        "dry_run": False,
    }


def test_root_mcp_client_forwards_application_registry_read_constraints() -> None:
    stub = _StubRootHttpClient()
    client = RootMcpClient(
        config=RootMcpClientConfig(root_url="https://root.example.test"),
        http=stub,  # type: ignore[arg-type]
    )
    arguments = {
        "view": "summary",
        "limit": 20,
        "read": {
            "mode": "at_least",
            "cut": {
                "authority_ref": "subnet:local",
                "collection_ref": "applications:catalog",
                "token": "signed-cut-token",
            },
        },
    }

    client.call("applications.list", arguments=arguments)

    assert stub.calls[0][2]["json"] == {
        "tool_id": "applications.list",
        "arguments": arguments,
        "dry_run": False,
    }


def test_root_mcp_client_uses_root_url_scope_and_bearer_headers() -> None:
    stub = _StubRootHttpClient()
    config = RootMcpClientConfig(
        root_url="https://root.example.test",
        subnet_id="subnet:test-zone",
        access_token="access-123",
        zone="lab-a",
    )
    client = RootMcpClient(config=config, http=stub)  # type: ignore[arg-type]

    client.foundation()
    client.list_contracts(plane_id="profile_ops")
    client.list_planes()
    client.get_plane("profile_ops")
    client.list_descriptors()
    client.get_descriptor("capability_registry")
    client.get_adaos_dev_architecture_catalog()
    client.get_adaos_dev_sdk_metadata(level="mini")
    client.get_adaos_dev_template_catalog()
    client.get_adaos_dev_public_skill_registry()
    client.get_adaos_dev_public_scenario_registry()
    client.get_builder_context(webspace_id="desktop", level="mini", request_locale="ru", preferred_locales=["en"], include_payloads=True)
    client.get_profileops_status("hub:test-zone")
    client.list_profileops_sessions("hub:test-zone", state="finished", suspected_only=True)
    client.get_profileops_session("hub:test-zone", "mem-001")
    client.list_profileops_incidents("hub:test-zone")
    client.list_profileops_artifacts("hub:test-zone", "mem-001")
    client.get_profileops_artifact("hub:test-zone", "mem-001", "art-1", max_bytes=1024)
    client.start_profileops_session("hub:test-zone", profile_mode="trace_profile")
    client.stop_profileops_session("hub:test-zone", "mem-001")
    client.retry_profileops_session("hub:test-zone", "mem-001")
    client.publish_profileops_session("hub:test-zone", "mem-001")
    client.list_managed_targets(environment="test")
    client.upsert_managed_target({"target_id": "hub:test-zone"})
    client.get_managed_target("hub:test-zone")
    client.issue_access_token({"audience": "codex-vscode"})
    client.list_access_tokens(active_only=True)
    client.revoke_access_token("tok-1", reason="rotate")
    client.issue_session_lease({"audience": "codex-vscode", "target_id": "hub:test-zone"})
    client.list_session_leases(active_only=True, capability_profile="ProfileOpsRead")
    client.get_session_lease("sess-1")
    client.revoke_session_lease("sess-1", reason="rotate-session")
    client.get_operational_surface("hub:test-zone")
    client.get_target_activity_log("hub:test-zone", limit=25, errors_only=True)
    client.get_target_capability_usage_summary("hub:test-zone", limit=150)
    client.issue_target_access_token("hub:test-zone", audience="codex-vscode", note="web-client")
    client.list_target_access_tokens("hub:test-zone", active_only=True)
    client.revoke_target_access_token("hub:test-zone", "tok-2", reason="rotate-target")
    client.issue_target_mcp_session("hub:test-zone", audience="codex-vscode", capability_profile="ProfileOpsRead")
    client.list_target_mcp_sessions("hub:test-zone", active_only=True, capability_profile="ProfileOpsRead")
    client.revoke_target_mcp_session("hub:test-zone", "sess-2", reason="rotate-target-session")
    client.deploy_target_ref("hub:test-zone", ref="refs/heads/test-main", note="pilot")
    client.rollback_last_test_deploy("hub:test-zone")
    client.get_yjs_load_mark_history(limit=25, webspace_id="desktop", kind="owner", bucket_id="_by_owner/unknown", status="high")
    client.get_yjs_logs(
        limit=3,
        lines=120,
        contains="load_mark",
        query="timeout",
        cursor="cursor-1",
        page_size=25,
        scope="subnet_active",
        include_hub=False,
    )
    client.get_skill_logs(limit=4, lines=80, skill="infra_access_skill")
    client.get_adaos_logs(limit=2, lines=60)
    client.get_events_logs(limit=2, lines=40, file="events.log")
    client.get_subnet_info(target_id="hub:test-zone")
    client.call("development.list_descriptor_sets", request_id="req-1")
    client.get_adaos_dev_named_entity_registry(webspace_id="desktop", kind="device.browser")
    client.get_nlu_authoring_context(webspace_id="desktop", kind="skill", request_locale="ru", preferred_locales=["en"])
    client.add_nlu_authoring_device_alias(
        device_ref="browser:browser-1",
        alias="office browser",
        locale="en",
        base_fingerprint="fp-1",
        dry_run=True,
    )
    client.remove_nlu_authoring_device_alias(
        device_ref="browser:browser-1",
        alias="office browser",
        locale="en",
        base_fingerprint="fp-2",
        dry_run=True,
    )
    client.deprecate_nlu_authoring_device_alias(
        device_ref="browser:browser-1",
        alias="old browser",
        locale="en",
        base_fingerprint="fp-3",
        dry_run=True,
    )
    client.check_nlu_authoring_phrase(
        "weather in Berlin",
        webspace_id="desktop",
        use_rasa=False,
        request_locale="en",
        preferred_locales=["ru"],
    )

    assert config.headers()["Authorization"] == "Bearer access-123"
    assert config.headers()["X-AdaOS-Subnet-Id"] == "subnet:test-zone"
    assert config.headers()["X-AdaOS-Zone"] == "lab-a"
    assert stub.calls[0][1] == "/v1/root/mcp/foundation"
    assert stub.calls[1][1] == "/v1/root/mcp/contracts"
    assert stub.calls[1][2]["params"]["plane_id"] == "profile_ops"
    assert stub.calls[2][2]["json"]["tool_id"] == "development.list_planes"
    assert stub.calls[3][2]["json"]["tool_id"] == "development.get_plane"
    assert stub.calls[3][2]["json"]["arguments"]["plane_id"] == "profile_ops"
    assert stub.calls[4][1] == "/v1/root/mcp/descriptors"
    assert stub.calls[5][1] == "/v1/root/mcp/descriptors/capability_registry"
    assert stub.calls[6][2]["json"]["tool_id"] == "adaos_dev.get_architecture_catalog"
    assert stub.calls[7][2]["json"]["tool_id"] == "adaos_dev.get_sdk_metadata"
    assert stub.calls[7][2]["json"]["arguments"]["level"] == "mini"
    assert stub.calls[7][2]["json"]["arguments"]["limit"] == 12
    assert stub.calls[8][2]["json"]["tool_id"] == "adaos_dev.get_template_catalog"
    assert stub.calls[9][2]["json"]["tool_id"] == "adaos_dev.get_public_skill_registry"
    assert stub.calls[10][2]["json"]["tool_id"] == "adaos_dev.get_public_scenario_registry"
    assert stub.calls[11][2]["json"]["tool_id"] == "builder.get_context"
    assert stub.calls[11][2]["json"]["arguments"]["webspace_id"] == "desktop"
    assert stub.calls[11][2]["json"]["arguments"]["level"] == "mini"
    assert stub.calls[11][2]["json"]["arguments"]["include_payloads"] is True

    offset = 1
    assert stub.calls[11 + offset][2]["json"]["tool_id"] == "hub.memory.get_status"
    assert stub.calls[12 + offset][2]["json"]["tool_id"] == "hub.memory.list_sessions"
    assert stub.calls[12 + offset][2]["json"]["arguments"]["state"] == "finished"
    assert stub.calls[13 + offset][2]["json"]["tool_id"] == "hub.memory.get_session"
    assert stub.calls[13 + offset][2]["json"]["arguments"]["session_id"] == "mem-001"
    assert stub.calls[14 + offset][2]["json"]["tool_id"] == "hub.memory.list_incidents"
    assert stub.calls[15 + offset][2]["json"]["tool_id"] == "hub.memory.list_artifacts"
    assert stub.calls[16 + offset][2]["json"]["tool_id"] == "hub.memory.get_artifact"
    assert stub.calls[16 + offset][2]["json"]["arguments"]["artifact_id"] == "art-1"
    assert stub.calls[17 + offset][2]["json"]["tool_id"] == "hub.memory.start_profile"
    assert stub.calls[17 + offset][2]["json"]["arguments"]["profile_mode"] == "trace_profile"
    assert stub.calls[18 + offset][2]["json"]["tool_id"] == "hub.memory.stop_profile"
    assert stub.calls[18 + offset][2]["json"]["arguments"]["session_id"] == "mem-001"
    assert stub.calls[19 + offset][2]["json"]["tool_id"] == "hub.memory.retry_profile"
    assert stub.calls[20 + offset][2]["json"]["tool_id"] == "hub.memory.publish_profile"
    assert stub.calls[21 + offset][2]["params"]["environment"] == "test"
    assert stub.calls[22 + offset][1] == "/v1/root/mcp/targets"
    assert stub.calls[22 + offset][2]["json"]["target_id"] == "hub:test-zone"
    assert stub.calls[23 + offset][1] == "/v1/root/mcp/targets/hub:test-zone"
    assert stub.calls[24 + offset][1] == "/v1/root/mcp/access-tokens"
    assert stub.calls[24 + offset][2]["json"]["audience"] == "codex-vscode"
    assert stub.calls[25 + offset][1] == "/v1/root/mcp/access-tokens"
    assert stub.calls[25 + offset][2]["params"]["active_only"] is True
    assert stub.calls[26 + offset][1] == "/v1/root/mcp/access-tokens/tok-1/revoke"
    assert stub.calls[26 + offset][2]["json"]["reason"] == "rotate"
    assert stub.calls[27 + offset][1] == "/v1/root/mcp/sessions"
    assert stub.calls[27 + offset][2]["json"]["target_id"] == "hub:test-zone"
    assert stub.calls[28 + offset][1] == "/v1/root/mcp/sessions"
    assert stub.calls[28 + offset][2]["params"]["capability_profile"] == "ProfileOpsRead"
    assert stub.calls[29 + offset][1] == "/v1/root/mcp/sessions/sess-1"
    assert stub.calls[30 + offset][1] == "/v1/root/mcp/sessions/sess-1/revoke"
    assert stub.calls[30 + offset][2]["json"]["reason"] == "rotate-session"
    assert stub.calls[31 + offset][2]["json"]["tool_id"] == "hub.get_operational_surface"
    assert stub.calls[31 + offset][2]["json"]["arguments"]["target_id"] == "hub:test-zone"
    assert stub.calls[32 + offset][2]["json"]["tool_id"] == "hub.get_activity_log"
    assert stub.calls[32 + offset][2]["json"]["arguments"]["errors_only"] is True
    assert stub.calls[33 + offset][2]["json"]["tool_id"] == "hub.get_capability_usage_summary"
    assert stub.calls[33 + offset][2]["json"]["arguments"]["limit"] == 150
    assert stub.calls[34 + offset][2]["json"]["tool_id"] == "hub.issue_access_token"
    assert stub.calls[34 + offset][2]["json"]["arguments"]["note"] == "web-client"
    assert stub.calls[35 + offset][2]["json"]["tool_id"] == "hub.list_access_tokens"
    assert stub.calls[35 + offset][2]["json"]["arguments"]["active_only"] is True
    assert stub.calls[36 + offset][2]["json"]["tool_id"] == "hub.revoke_access_token"
    assert stub.calls[36 + offset][2]["json"]["arguments"]["token_id"] == "tok-2"
    assert stub.calls[37 + offset][2]["json"]["tool_id"] == "hub.issue_mcp_session"
    assert stub.calls[37 + offset][2]["json"]["arguments"]["capability_profile"] == "ProfileOpsRead"
    assert stub.calls[38 + offset][2]["json"]["tool_id"] == "hub.list_mcp_sessions"
    assert stub.calls[38 + offset][2]["json"]["arguments"]["active_only"] is True
    assert stub.calls[39 + offset][2]["json"]["tool_id"] == "hub.revoke_mcp_session"
    assert stub.calls[39 + offset][2]["json"]["arguments"]["session_id"] == "sess-2"
    assert stub.calls[40 + offset][2]["json"]["tool_id"] == "hub.deploy_ref"
    assert stub.calls[40 + offset][2]["json"]["arguments"]["ref"] == "refs/heads/test-main"
    assert stub.calls[41 + offset][2]["json"]["tool_id"] == "hub.rollback_last_test_deploy"
    assert stub.calls[42 + offset][1] == "/v1/root/mcp/yjs/load-mark/history"
    assert stub.calls[42 + offset][2]["params"]["webspace_id"] == "desktop"
    assert stub.calls[42 + offset][2]["params"]["kind"] == "owner"
    assert stub.calls[42 + offset][2]["params"]["bucket_id"] == "_by_owner/unknown"
    assert stub.calls[42 + offset][2]["params"]["status"] == "high"
    assert stub.calls[43 + offset][1] == "/v1/root/mcp/logs/yjs"
    assert stub.calls[43 + offset][2]["params"]["contains"] == "load_mark"
    assert stub.calls[43 + offset][2]["params"]["query"] == "timeout"
    assert stub.calls[43 + offset][2]["params"]["cursor"] == "cursor-1"
    assert stub.calls[43 + offset][2]["params"]["page_size"] == 25
    assert stub.calls[43 + offset][2]["params"]["scope"] == "subnet_active"
    assert stub.calls[43 + offset][2]["params"]["include_hub"] is False
    assert stub.calls[44 + offset][1] == "/v1/root/mcp/logs/skills"
    assert stub.calls[44 + offset][2]["params"]["skill"] == "infra_access_skill"
    assert stub.calls[45 + offset][1] == "/v1/root/mcp/logs/adaos"
    assert stub.calls[46 + offset][1] == "/v1/root/mcp/logs/events"
    assert stub.calls[46 + offset][2]["params"]["file"] == "events.log"
    assert stub.calls[47 + offset][1] == "/v1/root/mcp/subnet/info"
    assert stub.calls[47 + offset][2]["params"]["target_id"] == "hub:test-zone"
    assert stub.calls[48 + offset][2]["json"]["tool_id"] == "development.list_descriptor_sets"
    assert stub.calls[49 + offset][2]["json"]["tool_id"] == "adaos_dev.get_named_entity_registry"
    assert stub.calls[49 + offset][2]["json"]["arguments"]["webspace_id"] == "desktop"
    assert stub.calls[49 + offset][2]["json"]["arguments"]["kind"] == "device.browser"
    assert stub.calls[49 + offset][2]["json"]["arguments"]["limit"] == 20
    assert stub.calls[49 + offset][2]["json"]["arguments"]["offset"] == 0
    assert stub.calls[49 + offset][2]["json"]["arguments"]["include_conflicts"] is False
    assert stub.calls[50 + offset][2]["json"]["tool_id"] == "nlu_authoring.get_context"
    assert stub.calls[50 + offset][2]["json"]["arguments"]["webspace_id"] == "desktop"
    assert stub.calls[50 + offset][2]["json"]["arguments"]["kind"] == "skill"
    assert stub.calls[50 + offset][2]["json"]["arguments"]["request_locale"] == "ru"
    assert stub.calls[50 + offset][2]["json"]["arguments"]["preferred_locales"] == ["en"]
    assert stub.calls[50 + offset][2]["json"]["arguments"]["include_live"] is True
    assert stub.calls[50 + offset][2]["json"]["arguments"]["include_hints"] is True
    assert stub.calls[51 + offset][2]["json"]["tool_id"] == "nlu_authoring.add_device_alias"
    assert stub.calls[51 + offset][2]["json"]["arguments"]["device_ref"] == "browser:browser-1"
    assert stub.calls[51 + offset][2]["json"]["arguments"]["alias"] == "office browser"
    assert stub.calls[51 + offset][2]["json"]["arguments"]["locale"] == "en"
    assert stub.calls[51 + offset][2]["json"]["arguments"]["base_fingerprint"] == "fp-1"
    assert stub.calls[51 + offset][2]["json"]["dry_run"] is True
    assert stub.calls[52 + offset][2]["json"]["tool_id"] == "nlu_authoring.remove_device_alias"
    assert stub.calls[52 + offset][2]["json"]["arguments"]["device_ref"] == "browser:browser-1"
    assert stub.calls[52 + offset][2]["json"]["arguments"]["alias"] == "office browser"
    assert stub.calls[52 + offset][2]["json"]["arguments"]["base_fingerprint"] == "fp-2"
    assert stub.calls[52 + offset][2]["json"]["dry_run"] is True
    assert stub.calls[53 + offset][2]["json"]["tool_id"] == "nlu_authoring.deprecate_device_alias"
    assert stub.calls[53 + offset][2]["json"]["arguments"]["device_ref"] == "browser:browser-1"
    assert stub.calls[53 + offset][2]["json"]["arguments"]["alias"] == "old browser"
    assert stub.calls[53 + offset][2]["json"]["arguments"]["base_fingerprint"] == "fp-3"
    assert stub.calls[53 + offset][2]["json"]["dry_run"] is True
    assert stub.calls[54 + offset][2]["json"]["tool_id"] == "nlu_authoring.check_phrase"
    assert stub.calls[54 + offset][2]["json"]["arguments"]["text"] == "weather in Berlin"
    assert stub.calls[54 + offset][2]["json"]["arguments"]["webspace_id"] == "desktop"
    assert stub.calls[54 + offset][2]["json"]["arguments"]["use_rasa"] is False
    assert stub.calls[54 + offset][2]["json"]["arguments"]["request_locale"] == "en"
    assert stub.calls[54 + offset][2]["json"]["arguments"]["preferred_locales"] == ["ru"]


def test_root_mcp_client_exposes_dev_ticket_lifecycle() -> None:
    stub = _StubRootHttpClient()
    client = RootMcpClient(
        config=RootMcpClientConfig(root_url="https://root.example.test", access_token="access-123"),
        http=stub,  # type: ignore[arg-type]
    )

    client.list_dev_tickets(status_group="open", component_ref="skill:demo")
    client.get_dev_ticket("dticket.test")
    client.get_core_dev_ticket_backlog(impact="blocker", affected_project_id="demo")
    client.list_dev_ticket_events(after="dtevent.previous", limit=10)
    client.create_dev_ticket({"summary": "Demo improvement", "component_ref": "skill:demo"})
    client.operate_dev_ticket(
        "dticket.test",
        "resolve",
        actor="codex:test",
        payload={"resolved_by_version": "1.2.3"},
        evidence_refs=[{"type": "test", "ref": "test_demo"}],
    )
    client.list_dev_ticket_artifacts("dticket.test")
    client.get_dev_ticket_artifact("artifact.test")

    tool_ids = [call[2]["json"]["tool_id"] for call in stub.calls]
    assert tool_ids == [
        "dev_ticket.list",
        "dev_ticket.show",
        "dev_ticket.core_backlog",
        "dev_ticket.events",
        "dev_ticket.create",
        "dev_ticket.operate",
        "dev_ticket.artifacts",
        "dev_ticket.get_artifact",
    ]
    assert stub.calls[0][2]["json"]["arguments"]["component_ref"] == "skill:demo"
    assert stub.calls[5][2]["json"]["arguments"]["payload"]["resolved_by_version"] == "1.2.3"
