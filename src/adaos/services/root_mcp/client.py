from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

from adaos.services.root.client import RootHttpClient


@dataclass(slots=True)
class RootMcpClientConfig:
    root_url: str
    subnet_id: str | None = None
    access_token: str | None = None
    zone: str | None = None
    timeout: float = 15.0
    extra_headers: dict[str, str] = field(default_factory=dict)

    def headers(self) -> dict[str, str]:
        headers = dict(self.extra_headers)
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
        if self.subnet_id:
            headers["X-AdaOS-Subnet-Id"] = str(self.subnet_id)
        if self.zone:
            headers["X-AdaOS-Zone"] = str(self.zone)
        return headers


@dataclass(slots=True)
class RootMcpClient:
    config: RootMcpClientConfig
    http: RootHttpClient | None = None

    def __post_init__(self) -> None:
        if self.http is None:
            self.http = RootHttpClient(
                base_url=self.config.root_url,
                timeout=float(self.config.timeout),
                default_headers=self.config.headers(),
            )

    def foundation(self, *, target_id: str | None = None) -> dict[str, Any]:
        return dict(self._request("GET", "/v1/root/mcp/foundation",
            **({"params": {"target_id": target_id}} if target_id else {})))

    def list_contracts(self, *, surface: str | None = None, plane_id: str | None = None,
                       target_id: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if surface:
            params["surface"] = surface
        if plane_id:
            params["plane_id"] = plane_id
        if target_id:
            params["target_id"] = target_id
        return dict(self._request("GET", "/v1/root/mcp/contracts", params=params))

    def list_planes(self, *, target_id: str | None = None) -> dict[str, Any]:
        return self.call("development.list_planes", **({"arguments": {"target_id": target_id}} if target_id else {}))

    def get_plane(self, plane_id: str, *, target_id: str | None = None) -> dict[str, Any]:
        return self.call("development.get_plane", arguments={"plane_id": str(plane_id),
            **({"target_id": target_id} if target_id else {})})

    def list_descriptors(self) -> dict[str, Any]:
        return dict(self._request("GET", "/v1/root/mcp/descriptors"))

    def get_descriptor(
        self,
        descriptor_id: str,
        *,
        level: str = "std",
        query: str | None = None,
        limit: int = 24,
        cursor: str | None = None,
        roots: list[str] | tuple[str, ...] | None = None,
        depth: int | None = None,
        purpose: str = "authoring",
        if_none_match: str | None = None,
        since_digest: str | None = None,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if target_id:
            params["target_id"] = target_id
        if level:
            params["level"] = level
        if query:
            params["query"] = str(query)
        params["limit"] = max(1, min(int(limit or 24), 64))
        if cursor:
            params["cursor"] = str(cursor)
        if roots:
            params["roots"] = [str(item) for item in roots if str(item).strip()]
        if depth is not None:
            params["depth"] = max(0, min(int(depth), 3))
        if str(purpose or "authoring") == "migration":
            params["purpose"] = "migration"
        if if_none_match:
            params["if_none_match"] = str(if_none_match)
        if since_digest:
            params["since_digest"] = str(since_digest)
        return dict(self._request("GET", f"/v1/root/mcp/descriptors/{descriptor_id}", params=params))

    def search_descriptors(
        self,
        query: str,
        *,
        descriptor_ids: list[str] | tuple[str, ...] | None = None,
        kinds: list[str] | tuple[str, ...] | None = None,
        limit: int = 12,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"query": str(query), "limit": max(1, min(int(limit or 12), 64))}
        if descriptor_ids:
            arguments["descriptor_ids"] = [str(item) for item in descriptor_ids]
        if kinds:
            arguments["kinds"] = [str(item) for item in kinds]
        if cursor:
            arguments["cursor"] = str(cursor)
        return self.call("development.search_descriptors", arguments=arguments)

    def get_descriptor_item(
        self,
        descriptor_id: str,
        item_id: str,
        *,
        level: str = "std",
        purpose: str = "authoring",
        consumer: str | None = None,
        expected_source_digest: str | None = None,
    ) -> dict[str, Any]:
        arguments = {
            "descriptor_id": str(descriptor_id),
            "item_id": str(item_id),
            "level": str(level or "std"),
        }
        if str(purpose or "authoring") == "migration":
            arguments["purpose"] = "migration"
        if consumer:
            arguments["consumer"] = str(consumer)
        if expected_source_digest is not None:
            arguments["expected_source_digest"] = str(expected_source_digest)
        return self.call(
            "development.get_descriptor_item",
            arguments=arguments,
        )

    def search_context_capsules(
        self,
        query: str,
        *,
        subject_ref: str | None = None,
        kind: str | None = None,
        trust_class: str | None = None,
        limit: int = 12,
        offset: int = 0,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "query": str(query),
            "limit": max(1, min(int(limit or 12), 64)),
            "offset": max(0, min(int(offset or 0), 1_000_000)),
        }
        for key, value in (
            ("subject_ref", subject_ref),
            ("kind", kind),
            ("trust_class", trust_class),
        ):
            if value:
                arguments[key] = str(value)
        return self.call("context.search", arguments=arguments)

    def get_context_capsule(self, capsule_id: str) -> dict[str, Any]:
        return self.call(
            "context.get_capsule",
            arguments={"capsule_id": str(capsule_id)},
        )

    def get_adaos_dev_architecture_catalog(
        self,
        *,
        query: str | None = None,
        roots: list[str] | tuple[str, ...] | None = None,
        depth: int | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        if_none_match: str | None = None,
        since_digest: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if query:
            arguments["query"] = str(query)
        if roots:
            arguments["roots"] = [str(item) for item in roots if str(item).strip()]
        if depth is not None:
            arguments["depth"] = max(0, min(int(depth), 3))
        if limit is not None:
            arguments["limit"] = max(1, min(int(limit), 64))
        if cursor:
            arguments["cursor"] = str(cursor)
        if if_none_match:
            arguments["if_none_match"] = str(if_none_match)
        if since_digest:
            arguments["since_digest"] = str(since_digest)
        return self.call("adaos_dev.get_architecture_catalog", arguments=arguments, request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def get_adaos_dev_sdk_metadata(
        self,
        *,
        level: str = "std",
        query: str | None = None,
        limit: int = 12,
        cursor: str | None = None,
        purpose: str = "authoring",
        consumer: str = "builder",
        if_none_match: str | None = None,
        since_digest: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "level": str(level),
            "limit": max(1, min(int(limit or 12), 64)),
        }
        if query:
            arguments["query"] = str(query)
        if cursor:
            arguments["cursor"] = str(cursor)
        if str(purpose or "authoring") == "migration":
            arguments["purpose"] = "migration"
        consumer_token = str(consumer or "builder").strip().lower()
        if consumer_token in {"builder", "migration", "diagnostics"}:
            arguments["consumer"] = consumer_token
        if if_none_match:
            arguments["if_none_match"] = str(if_none_match)
        if since_digest:
            arguments["since_digest"] = str(since_digest)
        return self.call(
            "adaos_dev.get_sdk_metadata",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_adaos_dev_template_catalog(
        self,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call("adaos_dev.get_template_catalog", request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def get_adaos_dev_public_skill_registry(
        self,
        *,
        query: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        if_none_match: str | None = None,
        since_digest: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        for key, value in (("query", query), ("cursor", cursor), ("if_none_match", if_none_match), ("since_digest", since_digest)):
            if value:
                arguments[key] = str(value)
        if limit is not None:
            arguments["limit"] = max(1, min(int(limit), 64))
        return self.call("adaos_dev.get_public_skill_registry", arguments=arguments, request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def get_adaos_dev_public_scenario_registry(
        self,
        *,
        query: str | None = None,
        limit: int | None = None,
        cursor: str | None = None,
        if_none_match: str | None = None,
        since_digest: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        for key, value in (("query", query), ("cursor", cursor), ("if_none_match", if_none_match), ("since_digest", since_digest)):
            if value:
                arguments[key] = str(value)
        if limit is not None:
            arguments["limit"] = max(1, min(int(limit), 64))
        return self.call("adaos_dev.get_public_scenario_registry", arguments=arguments, request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def get_adaos_dev_named_entity_registry(
        self,
        *,
        webspace_id: str | None = None,
        kind: str | None = None,
        limit: int = 20,
        offset: int = 0,
        include_conflicts: bool = False,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if kind:
            arguments["kind"] = str(kind)
        arguments["limit"] = max(1, min(int(limit or 20), 64))
        arguments["offset"] = max(0, min(int(offset or 0), 1_000_000))
        arguments["include_conflicts"] = bool(include_conflicts)
        return self.call(
            "adaos_dev.get_named_entity_registry",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_builder_context(
        self,
        *,
        webspace_id: str | None = None,
        level: str = "mini",
        request_locale: str | None = None,
        preferred_locales: list[str] | tuple[str, ...] | None = None,
        include_live: bool = True,
        include_hints: bool = True,
        include_payloads: bool = False,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "level": str(level or "mini"),
            "include_live": bool(include_live),
            "include_hints": bool(include_hints),
            "include_payloads": bool(include_payloads),
        }
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if request_locale:
            arguments["request_locale"] = str(request_locale)
        if preferred_locales:
            arguments["preferred_locales"] = [str(item) for item in preferred_locales]
        return self.call(
            "builder.get_context",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def plan_builder_source_recovery(
        self,
        *,
        kind: str,
        artifact_id: str,
        project_id: str | None = None,
    ) -> dict[str, Any]:
        arguments = {"kind": str(kind), "artifact_id": str(artifact_id)}
        if project_id:
            arguments["project_id"] = str(project_id)
        return self.call("builder.source_recovery.plan", arguments=arguments)

    def apply_builder_source_recovery(
        self,
        *,
        kind: str,
        artifact_id: str,
        expected_plan_digest: str,
        decisions: Mapping[str, str] | None = None,
        project_id: str | None = None,
        actor: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "kind": str(kind),
            "artifact_id": str(artifact_id),
            "expected_plan_digest": str(expected_plan_digest),
            "decisions": dict(decisions or {}),
        }
        if project_id:
            arguments["project_id"] = str(project_id)
        if actor:
            arguments["actor"] = str(actor)
        return self.call(
            "builder.source_recovery.apply",
            arguments=arguments,
            dry_run=dry_run,
        )

    def list_dev_tickets(self, **filters: Any) -> dict[str, Any]:
        arguments = {key: value for key, value in filters.items() if value is not None}
        return self.call("dev_ticket.list", arguments=arguments)

    def get_dev_ticket(self, ticket_id: str) -> dict[str, Any]:
        return self.call("dev_ticket.show", arguments={"ticket_id": str(ticket_id)})

    def get_dev_ticket_work_progress(self, ticket_id: str) -> dict[str, Any]:
        return self.call("dev_ticket.show", arguments={"ticket_id": str(ticket_id), "projection": "work_progress"})

    def get_core_dev_ticket_backlog(self, **filters: Any) -> dict[str, Any]:
        arguments = {key: value for key, value in filters.items() if value is not None}
        return self.call("dev_ticket.core_backlog", arguments=arguments)

    def list_dev_ticket_events(self, **filters: Any) -> dict[str, Any]:
        arguments = {key: value for key, value in filters.items() if value is not None}
        return self.call("dev_ticket.events", arguments=arguments)

    def create_dev_ticket(self, request: Mapping[str, Any], *, dry_run: bool = False) -> dict[str, Any]:
        return self.call("dev_ticket.create", arguments=dict(request), dry_run=dry_run)

    def operate_dev_ticket(
        self,
        ticket_id: str,
        operation: str,
        *,
        actor: str | None = None,
        payload: Mapping[str, Any] | None = None,
        evidence_refs: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...] = (),
        expected_revision: int | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "ticket_id": str(ticket_id),
            "operation": str(operation),
            "payload": dict(payload or {}),
            "evidence_refs": [dict(item) for item in evidence_refs],
        }
        if actor:
            arguments["actor"] = str(actor)
        if expected_revision is not None:
            arguments["expected_revision"] = int(expected_revision)
        return self.call("dev_ticket.operate", arguments=arguments, dry_run=dry_run)

    def list_dev_ticket_artifacts(self, ticket_id: str | None = None) -> dict[str, Any]:
        arguments = {"ticket_id": str(ticket_id)} if ticket_id else {}
        return self.call("dev_ticket.artifacts", arguments=arguments)

    def get_dev_ticket_artifact(self, artifact_id: str) -> dict[str, Any]:
        return self.call("dev_ticket.get_artifact", arguments={"artifact_id": str(artifact_id)})

    def resolve_context(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return self.call("context.resolve", arguments=dict(arguments))

    def plan_context(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return self.call("context.plan", arguments=dict(arguments))

    def compile_context(self, arguments: Mapping[str, Any]) -> dict[str, Any]:
        return self.call("context.compile", arguments=dict(arguments))

    def inspect_context(self, run_ref: str) -> dict[str, Any]:
        return self.call("context.inspect", arguments={"run_ref": str(run_ref)})

    def record_context_receipt(self, receipt: Mapping[str, Any]) -> dict[str, Any]:
        return self.call("context.record_receipt", arguments=dict(receipt))

    def propose_context_memory(self, proposal: Mapping[str, Any]) -> dict[str, Any]:
        return self.call("context.propose_memory", arguments=dict(proposal))

    def get_nlu_authoring_context(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        kind: str | None = None,
        request_locale: str | None = None,
        preferred_locales: list[str] | tuple[str, ...] | None = None,
        include_live: bool = True,
        include_hints: bool = True,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"include_live": bool(include_live), "include_hints": bool(include_hints)}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if kind:
            arguments["kind"] = str(kind)
        if request_locale:
            arguments["request_locale"] = str(request_locale)
        if preferred_locales:
            arguments["preferred_locales"] = [str(item) for item in preferred_locales if str(item).strip()]
        return self.call(
            "nlu_authoring.get_context",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def check_nlu_authoring_phrase(
        self,
        text: str,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        use_rasa: bool = True,
        emit_trace: bool = False,
        request_locale: str | None = None,
        preferred_locales: list[str] | tuple[str, ...] | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "text": str(text or ""),
            "use_rasa": bool(use_rasa),
            "emit_trace": bool(emit_trace),
        }
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if request_locale:
            arguments["request_locale"] = str(request_locale)
        if preferred_locales:
            arguments["preferred_locales"] = [str(item) for item in preferred_locales if str(item).strip()]
        return self.call(
            "nlu_authoring.check_phrase",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_nlu_authoring_trace(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        request_id: str | None = None,
        candidate_id: str | None = None,
        limit: int | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if request_id:
            arguments["request_id"] = str(request_id)
        if candidate_id:
            arguments["candidate_id"] = str(candidate_id)
        if limit is not None:
            arguments["limit"] = int(limit)
        return self.call("nlu_authoring.get_trace", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def get_nlu_authoring_dialog_context(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        request_id: str | None = None,
        candidate_id: str | None = None,
        limit: int | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if request_id:
            arguments["request_id"] = str(request_id)
        if candidate_id:
            arguments["candidate_id"] = str(candidate_id)
        if limit is not None:
            arguments["limit"] = int(limit)
        return self.call("nlu_authoring.get_dialog_context", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def get_nlu_authoring_recent_failures(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        limit: int | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if limit is not None:
            arguments["limit"] = int(limit)
        return self.call("nlu_authoring.get_recent_failures", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def get_desktop_registry_lookup(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        include_live: bool = True,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"include_live": bool(include_live)}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        return self.call("desktop.registry.lookup", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def describe_skill_nlu(
        self,
        skill_id: str,
        *,
        target_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"skill_id": str(skill_id or "")}
        if target_id:
            arguments["target_id"] = str(target_id)
        return self.call("skill.describe_nlu", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def describe_scenario_nlu(
        self,
        scenario_id: str,
        *,
        target_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"scenario_id": str(scenario_id or "")}
        if target_id:
            arguments["target_id"] = str(target_id)
        return self.call("scenario.describe_nlu", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def describe_sdk_surface(
        self,
        *,
        target_id: str | None = None,
        level: str = "std",
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"level": str(level or "std")}
        if target_id:
            arguments["target_id"] = str(target_id)
        return self.call("sdk.describe_surface", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def list_nlu_authoring_templates(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        owner_type: str | None = None,
        owner_id: str | None = None,
        include_system_actions: bool = True,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"include_system_actions": bool(include_system_actions)}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if owner_type:
            arguments["owner_type"] = str(owner_type)
        if owner_id:
            arguments["owner_id"] = str(owner_id)
        return self.call("nlu_authoring.list_templates", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def list_nlu_authoring_training_targets(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        include_system_actions: bool = True,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"include_system_actions": bool(include_system_actions)}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        return self.call("nlu_authoring.list_training_targets", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def preview_nlu_authoring_template_patch(
        self,
        *,
        operation: str,
        target: Mapping[str, Any],
        intent: str,
        target_id: str | None = None,
        webspace_id: str | None = None,
        text: str | None = None,
        pattern: str | None = None,
        slots: Mapping[str, Any] | None = None,
        base_fingerprint: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "operation": str(operation or ""),
            "target": dict(target or {}),
            "intent": str(intent or ""),
        }
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if text:
            arguments["text"] = str(text)
        if pattern:
            arguments["pattern"] = str(pattern)
        if slots:
            arguments["slots"] = dict(slots)
        if base_fingerprint:
            arguments["base_fingerprint"] = str(base_fingerprint)
        return self.call("nlu_authoring.preview_template_patch", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

    def preview_desktop_action(
        self,
        *,
        target_id: str | None = None,
        webspace_id: str | None = None,
        action_id: str | None = None,
        intent: str | None = None,
        host_action: str | None = None,
        params: Mapping[str, Any] | None = None,
        trace_id: str | None = None,
        dry_run: bool = True,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"params": dict(params or {}) if isinstance(params, Mapping) else {}}
        if target_id:
            arguments["target_id"] = str(target_id)
        if webspace_id:
            arguments["webspace_id"] = str(webspace_id)
        if action_id:
            arguments["action_id"] = str(action_id)
        if intent:
            arguments["intent"] = str(intent)
        if host_action:
            arguments["host_action"] = str(host_action)
        return self.call("desktop.preview_action", arguments=arguments, trace_id=trace_id, dry_run=dry_run)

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
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "device_ref": str(device_ref or ""),
            "alias": str(alias or ""),
        }
        if locale:
            arguments["locale"] = str(locale)
        if actor:
            arguments["actor"] = str(actor)
        if base_fingerprint:
            arguments["base_fingerprint"] = str(base_fingerprint)
        if request_id:
            arguments["request_id"] = str(request_id)
        return self.call(
            "nlu_authoring.add_device_alias",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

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
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "device_ref": str(device_ref or ""),
            "alias": str(alias or ""),
        }
        if locale:
            arguments["locale"] = str(locale)
        if actor:
            arguments["actor"] = str(actor)
        if base_fingerprint:
            arguments["base_fingerprint"] = str(base_fingerprint)
        if request_id:
            arguments["request_id"] = str(request_id)
        return self.call(
            "nlu_authoring.remove_device_alias",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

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
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "device_ref": str(device_ref or ""),
            "alias": str(alias or ""),
        }
        if locale:
            arguments["locale"] = str(locale)
        if actor:
            arguments["actor"] = str(actor)
        if base_fingerprint:
            arguments["base_fingerprint"] = str(base_fingerprint)
        if request_id:
            arguments["request_id"] = str(request_id)
        return self.call(
            "nlu_authoring.deprecate_device_alias",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def list_managed_targets(self, *, environment: str | None = None) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if environment:
            params["environment"] = environment
        return dict(self._request("GET", "/v1/root/mcp/targets", params=params))

    def upsert_managed_target(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return dict(self._request("POST", "/v1/root/mcp/targets", json=dict(payload)))

    def get_managed_target(self, target_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/v1/root/mcp/targets/{target_id}"))

    def issue_access_token(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return dict(self._request("POST", "/v1/root/mcp/access-tokens", json=dict(payload)))

    def list_access_tokens(
        self,
        *,
        limit: int = 100,
        status: str | None = None,
        audience: str | None = None,
        target_id: str | None = None,
        active_only: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if status:
            params["status"] = status
        if audience:
            params["audience"] = audience
        if target_id:
            params["target_id"] = target_id
        if active_only:
            params["active_only"] = True
        return dict(self._request("GET", "/v1/root/mcp/access-tokens", params=params))

    def revoke_access_token(self, token_id: str, *, reason: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if reason:
            payload["reason"] = str(reason)
        return dict(self._request("POST", f"/v1/root/mcp/access-tokens/{token_id}/revoke", json=payload))

    def issue_session_lease(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return dict(self._request("POST", "/v1/root/mcp/sessions", json=dict(payload)))

    def list_session_leases(
        self,
        *,
        limit: int = 100,
        status: str | None = None,
        audience: str | None = None,
        target_id: str | None = None,
        capability_profile: str | None = None,
        active_only: bool = False,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if status:
            params["status"] = status
        if audience:
            params["audience"] = audience
        if target_id:
            params["target_id"] = target_id
        if capability_profile:
            params["capability_profile"] = capability_profile
        if active_only:
            params["active_only"] = True
        return dict(self._request("GET", "/v1/root/mcp/sessions", params=params))

    def get_session_lease(self, session_id: str) -> dict[str, Any]:
        return dict(self._request("GET", f"/v1/root/mcp/sessions/{session_id}"))

    def get_session_openai_tool(
        self,
        session_id: str,
        *,
        server_label: str | None = None,
        require_approval: str | None = None,
        allowed_tools: list[str] | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if server_label:
            params["server_label"] = str(server_label)
        if require_approval:
            params["require_approval"] = str(require_approval)
        if allowed_tools:
            params["allowed_tools"] = ",".join(str(item) for item in allowed_tools if str(item).strip())
        return dict(self._request("GET", f"/v1/root/mcp/sessions/{session_id}/openai-tool", params=params))

    def revoke_session_lease(self, session_id: str, *, reason: str | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {}
        if reason:
            payload["reason"] = str(reason)
        return dict(self._request("POST", f"/v1/root/mcp/sessions/{session_id}/revoke", json=payload))

    def get_operational_surface(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.get_operational_surface",
            arguments={"target_id": str(target_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_target_status(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.get_status",
            arguments={"target_id": str(target_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_target_runtime_summary(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.get_runtime_summary",
            arguments={"target_id": str(target_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_target_activity_log(
        self,
        target_id: str,
        *,
        limit: int = 50,
        errors_only: bool = False,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.get_activity_log",
            arguments={
                "target_id": str(target_id),
                "limit": int(limit),
                "errors_only": bool(errors_only),
            },
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_target_capability_usage_summary(
        self,
        target_id: str,
        *,
        limit: int = 200,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.get_capability_usage_summary",
            arguments={"target_id": str(target_id), "limit": int(limit)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_profileops_status(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call("hub.memory.get_status", arguments={"target_id": str(target_id)}, request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def list_profileops_sessions(
        self,
        target_id: str,
        *,
        state: str | None = None,
        suspected_only: bool = False,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {"target_id": str(target_id), "suspected_only": bool(suspected_only)}
        if state:
            arguments["state"] = str(state)
        return self.call("hub.memory.list_sessions", arguments=arguments, request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def get_profileops_session(
        self,
        target_id: str,
        session_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.get_session",
            arguments={"target_id": str(target_id), "session_id": str(session_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def list_profileops_incidents(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call("hub.memory.list_incidents", arguments={"target_id": str(target_id)}, request_id=request_id, trace_id=trace_id, dry_run=dry_run)

    def list_profileops_artifacts(
        self,
        target_id: str,
        session_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.list_artifacts",
            arguments={"target_id": str(target_id), "session_id": str(session_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_profileops_artifact(
        self,
        target_id: str,
        session_id: str,
        artifact_id: str,
        *,
        offset: int = 0,
        max_bytes: int = 256 * 1024,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.get_artifact",
            arguments={
                "target_id": str(target_id),
                "session_id": str(session_id),
                "artifact_id": str(artifact_id),
                "offset": int(offset),
                "max_bytes": int(max_bytes),
            },
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def start_profileops_session(
        self,
        target_id: str,
        *,
        profile_mode: str = "sampled_profile",
        reason: str = "root_mcp.memory.start",
        trigger_source: str = "root_mcp",
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.start_profile",
            arguments={
                "target_id": str(target_id),
                "profile_mode": str(profile_mode),
                "reason": str(reason),
                "trigger_source": str(trigger_source),
            },
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def stop_profileops_session(
        self,
        target_id: str,
        session_id: str,
        *,
        reason: str = "root_mcp.memory.stop",
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.stop_profile",
            arguments={"target_id": str(target_id), "session_id": str(session_id), "reason": str(reason)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def retry_profileops_session(
        self,
        target_id: str,
        session_id: str,
        *,
        reason: str = "root_mcp.memory.retry",
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.retry_profile",
            arguments={"target_id": str(target_id), "session_id": str(session_id), "reason": str(reason)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def publish_profileops_session(
        self,
        target_id: str,
        session_id: str,
        *,
        reason: str = "root_mcp.memory.publish",
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.memory.publish_profile",
            arguments={"target_id": str(target_id), "session_id": str(session_id), "reason": str(reason)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def get_target_logs(
        self,
        target_id: str,
        *,
        tail: int = 200,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.get_logs",
            arguments={"target_id": str(target_id), "tail": int(tail)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def run_target_healthchecks(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.run_healthchecks",
            arguments={"target_id": str(target_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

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
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "audience": str(audience),
        }
        if ttl_seconds is not None:
            arguments["ttl_seconds"] = int(ttl_seconds)
        if capabilities is not None:
            arguments["capabilities"] = [str(item) for item in capabilities]
        if note:
            arguments["note"] = str(note)
        return self.call(
            "hub.issue_access_token",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def list_target_access_tokens(
        self,
        target_id: str,
        *,
        limit: int = 50,
        status: str | None = None,
        active_only: bool = False,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "limit": int(limit),
            "active_only": bool(active_only),
        }
        if status:
            arguments["status"] = str(status)
        return self.call(
            "hub.list_access_tokens",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def revoke_target_access_token(
        self,
        target_id: str,
        token_id: str,
        *,
        reason: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "token_id": str(token_id),
        }
        if reason:
            arguments["reason"] = str(reason)
        return self.call(
            "hub.revoke_access_token",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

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
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "audience": str(audience),
        }
        if ttl_seconds is not None:
            arguments["ttl_seconds"] = int(ttl_seconds)
        if capability_profile:
            arguments["capability_profile"] = str(capability_profile)
        if capabilities is not None:
            arguments["capabilities"] = [str(item) for item in capabilities]
        if note:
            arguments["note"] = str(note)
        return self.call(
            "hub.issue_mcp_session",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def list_target_mcp_sessions(
        self,
        target_id: str,
        *,
        limit: int = 50,
        status: str | None = None,
        capability_profile: str | None = None,
        active_only: bool = False,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "limit": int(limit),
            "active_only": bool(active_only),
        }
        if status:
            arguments["status"] = str(status)
        if capability_profile:
            arguments["capability_profile"] = str(capability_profile)
        return self.call(
            "hub.list_mcp_sessions",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def revoke_target_mcp_session(
        self,
        target_id: str,
        session_id: str,
        *,
        reason: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "session_id": str(session_id),
        }
        if reason:
            arguments["reason"] = str(reason)
        return self.call(
            "hub.revoke_mcp_session",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def deploy_target_ref(
        self,
        target_id: str,
        *,
        ref: str,
        note: str | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        arguments: dict[str, Any] = {
            "target_id": str(target_id),
            "ref": str(ref),
        }
        if note:
            arguments["note"] = str(note)
        return self.call(
            "hub.deploy_ref",
            arguments=arguments,
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def rollback_last_test_deploy(
        self,
        target_id: str,
        *,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.call(
            "hub.rollback_last_test_deploy",
            arguments={"target_id": str(target_id)},
            request_id=request_id,
            trace_id=trace_id,
            dry_run=dry_run,
        )

    def recent_audit(
        self,
        *,
        limit: int = 50,
        tool_id: str | None = None,
        trace_id: str | None = None,
        target_id: str | None = None,
        subnet_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if tool_id:
            params["tool_id"] = tool_id
        if trace_id:
            params["trace_id"] = trace_id
        if target_id:
            params["target_id"] = target_id
        if subnet_id:
            params["subnet_filter"] = subnet_id
        return dict(self._request("GET", "/v1/root/mcp/audit", params=params))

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
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"limit": int(limit)}
        if webspace_id:
            params["webspace_id"] = webspace_id
        if kind:
            params["kind"] = kind
        if bucket_id:
            params["bucket_id"] = bucket_id
        if display_contains:
            params["display_contains"] = display_contains
        if status:
            params["status"] = status
        if last_source:
            params["last_source"] = last_source
        if since_ts is not None:
            params["since_ts"] = float(since_ts)
        if until_ts is not None:
            params["until_ts"] = float(until_ts)
        return dict(self._request("GET", "/v1/root/mcp/yjs/load-mark/history", params=params))

    def get_logs(
        self,
        category: str,
        *,
        limit: int = 5,
        lines: int = 200,
        contains: str | None = None,
        query: str | None = None,
        cursor: str | None = None,
        page_size: int = 50,
        skill: str | None = None,
        file: str | None = None,
        scope: str | None = None,
        include_hub: bool | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "limit": int(limit),
            "lines": int(lines),
        }
        if contains:
            params["contains"] = contains
        if query:
            params["query"] = query
        if cursor:
            params["cursor"] = cursor
        params["page_size"] = int(page_size)
        if skill:
            params["skill"] = skill
        if file:
            params["file"] = file
        if scope:
            params["scope"] = scope
        if include_hub is not None:
            params["include_hub"] = bool(include_hub)
        return dict(self._request("GET", f"/v1/root/mcp/logs/{category}", params=params))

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
    ) -> dict[str, Any]:
        return self.get_logs("yjs", limit=limit, lines=lines, contains=contains, query=query, cursor=cursor, page_size=page_size, file=file, scope=scope, include_hub=include_hub)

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
    ) -> dict[str, Any]:
        return self.get_logs("skills", limit=limit, lines=lines, skill=skill, contains=contains, query=query, cursor=cursor, page_size=page_size, file=file, scope=scope, include_hub=include_hub)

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
    ) -> dict[str, Any]:
        return self.get_logs("adaos", limit=limit, lines=lines, contains=contains, query=query, cursor=cursor, page_size=page_size, file=file, scope=scope, include_hub=include_hub)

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
    ) -> dict[str, Any]:
        return self.get_logs("events", limit=limit, lines=lines, contains=contains, query=query, cursor=cursor, page_size=page_size, file=file, scope=scope, include_hub=include_hub)

    def get_subnet_info(
        self,
        *,
        target_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if target_id:
            params["target_id"] = target_id
        return dict(self._request("GET", "/v1/root/mcp/subnet/info", params=params))

    def get_subnet_analysis_health(
        self,
        *,
        target_id: str | None = None,
        probe_logs: bool = True,
        lines: int = 20,
        include_hub: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "probe_logs": bool(probe_logs),
            "lines": int(lines),
            "include_hub": bool(include_hub),
        }
        if target_id:
            params["target_id"] = target_id
        return dict(self._request("GET", "/v1/root/mcp/subnet/analysis-health", params=params))

    def get_subnet_timeline(
        self,
        *,
        target_id: str | None = None,
        limit: int = 100,
        include_control_reports: bool = True,
        include_profile_ops: bool = True,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "limit": int(limit),
            "include_control_reports": bool(include_control_reports),
            "include_profile_ops": bool(include_profile_ops),
        }
        if target_id:
            params["target_id"] = target_id
        return dict(self._request("GET", "/v1/root/mcp/subnet/timeline", params=params))

    def get_subnet_diagnostics(
        self,
        *,
        target_id: str | None = None,
        session_limit: int = 5,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {
            "session_limit": int(session_limit),
        }
        if target_id:
            params["target_id"] = target_id
        return dict(self._request("GET", "/v1/root/mcp/subnet/diagnostics", params=params))

    def create_360log_snapshot(
        self,
        *,
        reason: str | None = None,
        scope: str = "auto",
        subnet_id: str | None = None,
        webspace_id: str | None = "desktop",
        lines: int = 300,
        files: int = 8,
        timeout: float = 2.0,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "scope": scope,
            "webspace_id": webspace_id,
            "lines": int(lines),
            "files": int(files),
            "timeout": float(timeout),
        }
        if reason:
            payload["reason"] = reason
        if subnet_id:
            payload["subnet_id"] = subnet_id
        return dict(self._request("POST", "/v1/root/mcp/360log/snapshots", json=payload))

    def list_360log_snapshots(self, *, limit: int = 20) -> dict[str, Any]:
        return dict(self._request("GET", "/v1/root/mcp/360log/snapshots", params={"limit": int(limit)}))

    def get_360log_snapshot(
        self,
        snapshot_id: str,
        *,
        include_timeline: bool = True,
        timeline_limit: int = 300,
        include_sources: bool = True,
    ) -> dict[str, Any]:
        return dict(
            self._request(
                "GET",
                f"/v1/root/mcp/360log/snapshots/{snapshot_id}",
                params={
                    "include_timeline": bool(include_timeline),
                    "timeline_limit": int(timeline_limit),
                    "include_sources": bool(include_sources),
                },
            )
        )

    def call(
        self,
        tool_id: str,
        *,
        arguments: Mapping[str, Any] | None = None,
        request_id: str | None = None,
        trace_id: str | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "tool_id": str(tool_id),
            "arguments": dict(arguments or {}),
            "dry_run": bool(dry_run),
        }
        if request_id:
            payload["request_id"] = str(request_id)
        if trace_id:
            payload["trace_id"] = str(trace_id)
        return dict(self._request("POST", "/v1/root/mcp/call", json=payload))

    def _request(
        self,
        method: str,
        path: str,
        *,
        json: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> Any:
        client = self.http
        if client is None:  # pragma: no cover - guarded by __post_init__
            raise RuntimeError("RootMcpClient is not initialized")
        return client.request(method, path, json=json, params=params)


__all__ = ["RootMcpClient", "RootMcpClientConfig"]
