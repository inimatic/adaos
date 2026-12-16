from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path
import sqlite3
import threading
from types import SimpleNamespace

import pytest
from y_py import YDoc

from adaos.services.builder.preview_reconciler import BuilderPreviewReconciler
from adaos.domain.project_events import (
    BUILDER_CONTEXT_SELECTED,
    PROJECT_CONTENT_CHANGED,
    legacy_project_event_topic,
)
from adaos.services.workspaces.relations import (
    BUILDER_PROJECT_PREVIEW,
    BUILDER_SELF_HOST,
    WebspaceRelationshipRegistry,
)
from adaos.services.builder.workbench import BuilderWorkbenchService


class _Sql:
    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self):
        return sqlite3.connect(self.path)

    def workspace(self, identifier, *, kind="workspace", scenario="builder"):
        with self.connect() as con:
            con.execute("CREATE TABLE IF NOT EXISTS y_workspaces(workspace_id TEXT PRIMARY KEY, kind TEXT, home_scenario TEXT, ui_overlay_json TEXT)")
            con.execute("INSERT OR REPLACE INTO y_workspaces VALUES(?,?,?,NULL)", (identifier, kind, scenario))


class _Webspaces:
    def __init__(self, *items) -> None:
        self.items = list(items)

    def list(self, *, mode: str = "mixed"):
        assert mode == "mixed"
        return list(self.items)

    def get(self, webspace_id):
        return next((item for item in self.items if item.id == webspace_id), None)


def test_preview_rejects_missing_and_orphan_hosts_without_allocating(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    for source in ("e2e-invented", "missing-dev"):
        with pytest.raises(ValueError, match="does not exist"):
            registry.ensure(source, purpose=BUILDER_PROJECT_PREVIEW)
    registry.sql.workspace("orphan", kind="dev")
    with pytest.raises(ValueError, match="production parent"):
        registry.ensure("orphan", purpose=BUILDER_PROJECT_PREVIEW)
    assert registry.list() == []


def test_preview_reads_do_not_allocate_and_creation_reuses_one_target(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    service = BuilderWorkbenchService(state_dir=tmp_path, relationship_registry=registry)
    binding = service.get_workspace_binding("absent")
    assert binding["relationship"] is None
    assert registry.list() == []
    assert not service.binding_path("absent").exists()
    registry.sql.workspace("desktop")
    first, _ = registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW, scenario_id="one")
    second, created = registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW, scenario_id="two")
    assert not created
    assert first.target_webspace_id == second.target_webspace_id == "desktop-dev"
    assert len(registry.list()) == 1


def test_established_preview_registry_reads_do_not_run_schema_ddl(tmp_path, monkeypatch):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    with registry.sql.connect() as con:
        registry._ensure_schema(con)

    def reject_ddl(_con):
        raise AssertionError("established registry reads must not run schema DDL")

    monkeypatch.setattr(registry, "_ensure_schema", reject_ddl)
    assert registry.get_outgoing("desktop") is None
    assert registry.get_incoming("desktop-dev") is None
    assert registry.list() == []


def test_self_host_checks_actual_scenario_and_production_ancestor(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    registry.ensure("desktop", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    registry.sql.workspace("desktop-dev", kind="dev", scenario="another-app")
    with pytest.raises(ValueError, match="active DEV Builder"):
        registry.ensure("desktop-dev", purpose=BUILDER_PROJECT_PREVIEW)
    registry.sql.workspace("desktop-dev", kind="dev")
    child, _ = registry.ensure("desktop-dev", purpose=BUILDER_PROJECT_PREVIEW)
    assert child.target_webspace_id == "desktop-dev-dev"
    with registry.sql.connect() as con:
        con.execute("DELETE FROM y_workspaces WHERE workspace_id='desktop'")
    with pytest.raises(ValueError, match="production parent"):
        registry.require_preview_target(child.target_webspace_id)


def test_candidate_materialization_falls_back_from_dormant_self_host(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    registry.ensure("desktop", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    registry.sql.workspace("desktop-dev", kind="dev", scenario="applications")
    service = BuilderWorkbenchService(
        state_dir=tmp_path / "state",
        relationship_registry=registry,
    )

    assert service.resolve_source_webspace_id("desktop-dev") == "desktop-dev"
    assert service.resolve_candidate_materialization_host("desktop-dev") == "desktop"

    registry.sql.workspace("desktop-dev", kind="dev", scenario="builder")
    assert service.resolve_candidate_materialization_host("desktop-dev") == "desktop-dev"


@pytest.mark.asyncio
async def test_automation_observation_uses_the_parent_of_a_self_hosting_preview(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from adaos.apps.api import node_api

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("dev1")
    relation, _ = registry.ensure("dev1", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    preview = relation.target_webspace_id
    registry.sql.workspace(preview, kind="dev", scenario="recipes")
    service = BuilderWorkbenchService(state_dir=tmp_path / "state", relationship_registry=registry)
    service.set_preview_target(source_webspace_id="dev1", target={
        "object_type": "scenario", "object_id": "builder", "scenario_id": "builder",
        "stage": "automation", "revision": "task.validated", "follow_active": False,
    })
    assert service.resolve_source_webspace_id(preview) == preview

    monkeypatch.setattr(BuilderWorkbenchService, "from_context", lambda: service)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api, "describe_webspace_rebuild_state", lambda _: {"status": "idle"})

    async def observe(source, revision="task.validated"):
        return await node_api.node_yjs_builder_materialization_observe(
            preview, node_api.BuilderRevisionMaterializationRequest(
                scenario_id="builder", revision=revision, preview_stage="automation", source_webspace_id=source,
            ),
        )

    assert (await observe("dev1"))["status"] == "not_observed"
    for source, revision in ((preview, "task.validated"), ("dev1", "task.previous")):
        with pytest.raises(HTTPException, match="builder_preview_target_changed"):
            await observe(source, revision)


def test_exact_builder_self_preview_requires_its_own_paired_host_and_scenario(tmp_path, monkeypatch):
    from adaos.services.builder.workflow import BuilderWorkflowService

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    relation, _ = registry.ensure("desktop", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    registry.sql.workspace(relation.target_webspace_id, kind="dev", scenario="builder")
    other, _ = registry.ensure(relation.target_webspace_id, purpose=BUILDER_PROJECT_PREVIEW,
                               scenario_id="recipes")
    registry.sql.workspace(other.target_webspace_id, kind="dev", scenario="recipes")
    service = BuilderWorkbenchService(state_dir=tmp_path / "state", relationship_registry=registry)
    selection = {"object_type": "project", "object_id": "adaos_builder", "primary_ref": "scenario:builder"}
    monkeypatch.setattr(BuilderWorkbenchService, "get_workspace_binding",
                        lambda _self, _source=None: {"selection": selection})
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: object())
    monkeypatch.setattr("adaos.services.builder.authoring_scope.resolve_authoring_scope",
                        lambda _workflow, ref: {"object_type": "scenario", "object_id": "builder"})
    assert service.exact_preview_selection(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
                                           scenario_id="builder") == {"kind": "project", "id": "adaos_builder"}
    for source, target, scenario in (
        ("another-desktop", "desktop-dev", "builder"),
        ("desktop", "desktop-dev", "recipes"),
        ("desktop", "desktop-dev", "prompt_engineer_scenario"),
        ("desktop", "desktop-dev-dev", "builder"),
        ("desktop-dev", "desktop-dev-dev", "builder"),
    ):
        with pytest.raises(ValueError):
            service.begin_exact_preview_materialization(source_webspace_id=source, preview_webspace_id=target,
                                                        scenario_id=scenario, stage="prototype", revision="013")
    assert service.reconciler.describe("desktop")["generation"] == 0
    operation = service.begin_exact_preview_materialization(source_webspace_id="desktop",
        preview_webspace_id="desktop-dev", scenario_id="builder", stage="automation", revision="task.qualified")
    assert operation["selected_project"] == {"kind": "project", "id": "adaos_builder"}
    assert operation["exact_target"] == {"stage": "automation", "revision": "task.qualified"}


@pytest.mark.asyncio
async def test_exact_self_host_materializer_receipt_attests_parent_not_its_child(monkeypatch, tmp_path):
    from adaos.services.builder import workbench
    from adaos.services.scenario import webspace_runtime
    from adaos.sdk import navigation

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    relation, _ = registry.ensure("desktop", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    preview = relation.target_webspace_id
    registry.sql.workspace(preview, kind="dev", scenario="builder")
    child, _ = registry.ensure(preview, purpose=BUILDER_PROJECT_PREVIEW, scenario_id="recipes")
    registry.sql.workspace(child.target_webspace_id, kind="dev", scenario="recipes")
    service = BuilderWorkbenchService(state_dir=tmp_path / "state", relationship_registry=registry)
    monkeypatch.setattr(workbench, "BuilderWorkbenchService", lambda: service)
    operation, _ = service.reconciler.request(source_webspace_id="desktop", preview_webspace_id=preview,
        project_kind="project", project_id="adaos_builder", desired_scenario="builder",
        target_stage="automation", target_revision="task.qualified")
    parent_id = operation["operation_id"]
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": preview,
                "scenario_id": "builder", "revision": "task.qualified",
                "source_fingerprint": "automation_sha256_" + "c" * 64}
    event = SimpleNamespace(type="builder.preview.materialized", payload={
        "webspace_id": preview, "scenario_id": "builder", "request_id": "apply-1", "operation_id": parent_id})
    receipt = {"request_id": "apply-1", "operation_id": parent_id, "identity": identity}
    # Normal reload (including nested host activity) cannot certify exact bytes.
    await workbench._on_builder_preview_webspace_reloaded(SimpleNamespace(
        type="desktop.webspace.reloaded", payload={"webspace_id": preview, "scenario_id": "builder"}))
    assert not service.reconciler.describe("desktop").get("review_evidence")
    monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda _: {
        "builder_preview_receipt": {**receipt, "operation_id": "stale"}})
    await workbench._on_builder_preview_webspace_reloaded(event)
    assert not service.reconciler.describe("desktop").get("review_evidence")
    monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda _: {
        "builder_preview_receipt": receipt})
    # The live SDK subscriber receives the payload dictionary, preserving the
    # event topic in _meta. Exercise that contract, not just DomainEvent.
    from adaos.sdk.data.bus import _payload_with_event_meta
    await workbench._on_builder_preview_webspace_reloaded(_payload_with_event_meta(event, event.payload))
    ready = service.reconciler.describe("desktop")
    assert ready["status"] == "ready" and ready["review_evidence"]["ui_digest"] == "sha256:" + "c" * 64
    service.set_preview_target(source_webspace_id="desktop", target={
        "object_type": "project", "object_id": "adaos_builder", "scenario_id": "builder",
        "stage": "automation", "revision": "task.qualified", "follow_active": False})
    monkeypatch.setattr(navigation, "runtime_scope", lambda: {"zone": "lo", "subnet_id": "sn_review"})
    link = service.review_preview_destination("desktop", parent_id, base_url="http://localhost:8100")
    assert link["destination"]["expected_scenario_id"] == "builder"
    assert link["destination"]["expected_ui_digest"] == ready["review_evidence"]["ui_digest"]
    assert service.preview_inspection("desktop", "builder")["status"] == "ready"
    assert service.feedback_preview_ref(preview, link["destination"])["id"] == parent_id
    with pytest.raises(ValueError):
        service.feedback_preview_ref(child.target_webspace_id, link["destination"])
    # The nested DEV Builder changing what it is rendering revokes the parent's
    # exact inspection but cannot silently replace the parent's selected target.
    await workbench._on_builder_preview_webspace_reloaded(SimpleNamespace(
        type="desktop.webspace.reloaded", payload={"webspace_id": preview, "scenario_id": "another-app"}))
    assert service.preview_inspection("desktop", "builder")["status"] == "stale"


@pytest.mark.asyncio
async def test_exact_builder_preview_restores_its_own_selection(monkeypatch, tmp_path):
    from adaos.sdk.core.decorators import subscriptions
    from adaos.sdk.data.bus import _payload_with_event_meta
    from adaos.services.builder import workbench
    from adaos.services.scenario import webspace_runtime
    from adaos.services.yjs import doc

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    relation, _ = registry.ensure("desktop", purpose=BUILDER_SELF_HOST, scenario_id="builder")
    preview = relation.target_webspace_id
    registry.sql.workspace(preview, kind="dev", scenario="builder")
    service = BuilderWorkbenchService(state_dir=tmp_path / "state", relationship_registry=registry)
    service.set_selected_project(source_webspace_id="desktop", object_type="project", object_id="adaos_builder")
    service.set_selected_project(source_webspace_id=preview, object_type="project", object_id="analytics")

    ydoc = YDoc()

    @asynccontextmanager
    async def active_room(webspace_id, **_):
        assert webspace_id == preview
        yield ydoc

    scheduled = []
    monkeypatch.setattr(workbench, "BuilderWorkbenchService", lambda: service)
    monkeypatch.setattr(workbench, "_schedule_projection_publish", lambda _, source: scheduled.append(source))
    monkeypatch.setattr(doc, "async_get_ydoc", active_room)
    event = SimpleNamespace(type="builder.preview.materialized", payload={
        "webspace_id": preview, "scenario_id": "builder", "request_id": "apply-1", "operation_id": "review-1",
    })
    receipt = {"request_id": "apply-1", "operation_id": "review-1", "identity": {"scenario_id": "builder"}}
    payload = _payload_with_event_meta(event, event.payload)
    handler = workbench._on_builder_source_webspace_reloaded
    assert (event.type, handler) in subscriptions

    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "builder")
    monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda _: {
        "builder_preview_receipt": {**receipt, "request_id": "apply-2"},
    })
    await handler(payload)
    assert ydoc.get_map("data").get("builder") is None

    monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda _: {
        "builder_preview_receipt": receipt,
    })
    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "recipes")
    await handler(payload)
    assert ydoc.get_map("data").get("builder") is None

    with ydoc.begin_transaction() as txn:
        ydoc.get_map("ui").set(txn, "current_scenario", "builder")
    await handler(payload)
    projected = ydoc.get_map("data").get("builder")
    assert projected["source_webspace_id"] == preview
    assert projected["selection"]["ref"] == "project:analytics"
    assert scheduled == [preview]


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_binding", [False, True])
async def test_direct_dev_creation_requires_builder_pair_and_rebinds_after_delete(monkeypatch, stale_binding):
    from adaos.services.scenario import webspace_runtime as runtime
    from adaos.services.workspaces import index

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(runtime, "_seed_webspace_from_scenario", noop)
    monkeypatch.setattr(runtime, "rebuild_webspace_from_sources", noop)
    monkeypatch.setattr(runtime.WebspaceService, "_sync_listing", noop)
    service = runtime.WebspaceService()
    with pytest.raises(ValueError, match="explicit Builder"):
        await service.create("orphan-dev", "orphan", dev=True)
    assert index.get_workspace("orphan-dev") is None
    with pytest.raises(ValueError, match="explicit Builder"):
        index.ensure_workspace("orphan-dev")
    with pytest.raises(ValueError, match="explicit Builder"):
        index.set_workspace_manifest("orphan", kind="dev")
    assert index.get_workspace("orphan") is None
    with pytest.raises(ValueError, match="Select a Builder preview"):
        await service.ensure_dev_for_scenario("example")
    index.ensure_workspace("desktop")
    registry = WebspaceRelationshipRegistry()
    original, _ = registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW)
    first, created = await service.ensure_dev_for_scenario("one", requested_id=original.target_webspace_id)
    assert created and first.id == "desktop-dev"
    index.delete_workspace("desktop-dev")
    if stale_binding:
        # Older Builder versions could persist a legacy relation without
        # noticing that its target had already been retired.
        with registry.sql.connect() as con:
            con.execute("INSERT INTO webspace_relations VALUES (?, ?, ?, ?, ?, ?, ?, '{}')", (
                original.relation_id, original.source_webspace_id, original.target_webspace_id,
                original.purpose, original.generation, original.created_at, original.updated_at,
            ))
            con.commit()
    replacement, _ = registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW)
    assert (replacement.relation_id == original.relation_id) == stale_binding
    assert replacement.generation == (original.generation + 1 if stale_binding else 1)
    assert replacement.target_webspace_id == "desktop-dev"
    with pytest.raises(index.WorkspaceDeletedError):
        index.ensure_workspace(first.id)
    second, created = await service.ensure_dev_for_scenario("two", requested_id=replacement.target_webspace_id)
    assert created and second.id == first.id
    assert not index.is_workspace_deleted(first.id)
    assert registry.get_incoming(first.id) == replacement
    assert registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW) == (replacement, False)
    assert service.list_ids(mode="dev") == [second.id]


def _webspace(
    webspace_id: str,
    *,
    current: str,
    kind: str = "workspace",
    exists: bool = True,
    degraded: bool = False,
):
    from types import SimpleNamespace

    return SimpleNamespace(
        id=webspace_id,
        title=webspace_id.replace("-", " ").title(),
        kind=kind,
        source_mode=kind,
        home_scenario=current,
        current_scenario=current,
        current_scenario_exists=exists,
        degraded=degraded,
        validation_reason="scenario_missing" if not exists else None,
        recommended_action=None,
    )


def test_builder_host_discovery_uses_active_scenario_and_existing_topology_only(tmp_path: Path) -> None:
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    for identifier in ("dev1", "default", "lab", "broken"):
        registry.sql.workspace(identifier)
    valid_relation, _created = registry.ensure(
        "dev1",
        purpose=BUILDER_SELF_HOST,
        scenario_id="builder",
        legacy_target_webspace_id="dev1-dev",
    )
    registry.ensure(
        "default",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="test05_recipes",
        legacy_target_webspace_id="default-dev",
    )
    service = BuilderWorkbenchService(
        state_dir=tmp_path / "state",
        relationship_registry=registry,
        webspace_service=_Webspaces(
            _webspace("default", current="web_desktop"),
            _webspace("default-dev", current="test05_recipes", kind="dev"),
            _webspace("dev1", current="builder"),
            _webspace("dev1-dev", current="test04_recipes", kind="dev"),
            _webspace("lab", current="builder"),
            _webspace("broken", current="builder", exists=False, degraded=True),
        ),
    )

    before = registry.list()
    contexts = service.list_builder_hosts()
    after = registry.list()

    assert [item["builder_webspace_id"] for item in contexts] == ["dev1", "broken", "lab"]
    assert contexts[0] == {
        "schema": "adaos.builder.context_ref.v1",
        "builder_webspace_id": "dev1",
        "builder_title": "Dev1",
        "builder_space_kind": "workspace",
        "builder_source_mode": "workspace",
        "builder_scenario_id": "builder",
        "preview_webspace_id": "dev1-dev",
        "preview_relation_id": valid_relation.relation_id,
        "preview_relation_generation": valid_relation.generation,
        "status": "ready",
        "selectable": True,
        "reason": None,
    }
    assert contexts[1]["status"] == "builder_degraded"
    assert contexts[2]["status"] == "preview_relation_missing"
    assert before == after
    assert not (tmp_path / "state" / "builder" / "workbench" / "bindings" / "lab.json").exists()
    assert service.resolve_builder_context("dev1") == contexts[0]
    with pytest.raises(ValueError, match="not active"):
        service.resolve_builder_context("default")
    with pytest.raises(ValueError, match="not ready"):
        service.resolve_builder_context("lab")


def test_exact_builder_resolution_reads_only_its_single_preview(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("host")
    relation, _ = registry.ensure("host", purpose=BUILDER_PROJECT_PREVIEW)
    registry.sql.workspace(relation.target_webspace_id, kind="dev")

    class ExactReads(_Webspaces):
        reads = []

        def list(self, **kwargs):
            raise AssertionError("A Builder turn must not discover all Webspaces")

        def get(self, identifier):
            self.reads.append(identifier)
            return super().get(identifier)

    webspaces = ExactReads(_webspace("host", current="builder"),
                          _webspace("host-dev", current="app", kind="dev"),
                          _webspace("unrelated", current="builder"))
    service = BuilderWorkbenchService(state_dir=tmp_path / "state", relationship_registry=registry,
                                      webspace_service=webspaces)
    assert service.resolve_builder_context("host")["preview_webspace_id"] == "host-dev"
    assert webspaces.reads == ["host", "host-dev"]
    assert len(registry.list()) == 1


def test_exact_builder_resolution_revalidates_preview_kind_without_provisioning(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("host")
    registry.ensure("host", purpose=BUILDER_PROJECT_PREVIEW)
    webspaces = _Webspaces(_webspace("host", current="builder"))
    service = BuilderWorkbenchService(state_dir=tmp_path / "state", relationship_registry=registry,
                                      webspace_service=webspaces)
    assert service.resolve_builder_context("host", require_ready=False)["status"] == "preview_webspace_missing"
    webspaces.items.append(_webspace("host-dev", current="app", kind="workspace"))
    with pytest.raises(ValueError, match="preview_webspace_invalid"):
        service.resolve_builder_context("host")


@pytest.mark.asyncio
async def test_builder_bootstrap_reads_only_the_registered_preview(tmp_path):
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("host")
    registry.ensure("host", purpose=BUILDER_PROJECT_PREVIEW)
    registry.sql.workspace("host-dev", kind="dev", scenario="app")

    class PointOnly(_Webspaces):
        def list(self, **kwargs):
            raise AssertionError("Bootstrap must not discover unrelated Webspaces")

        async def create(self, *args, **kwargs):
            raise AssertionError("Existing single Preview must be reused")

    service = BuilderWorkbenchService(
        state_dir=tmp_path / "state",
        relationship_registry=registry,
        webspace_service=PointOnly(_webspace("host-dev", current="app", kind="dev")),
    )
    result = await service.ensure_dev_webspace("host", prepare_runtime=False)
    assert result["preview_webspace_id"] == "host-dev"
    assert result["created"] is False


@pytest.mark.parametrize(
    "reason",
    [
        "project_loaded",
        "project_selected",
        "builder_project_created",
        "builder_project_switched",
    ],
)
def test_legacy_selection_reasons_never_map_to_content_reload(reason: str) -> None:
    assert legacy_project_event_topic(reason) == BUILDER_CONTEXT_SELECTED
    assert legacy_project_event_topic("builder_project_updated") == PROJECT_CONTENT_CHANGED


def test_builder_preview_topology_allows_only_one_self_host_level(tmp_path: Path) -> None:
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("prod-builder")

    self_host, created = registry.ensure(
        "prod-builder",
        purpose=BUILDER_SELF_HOST,
        scenario_id="builder",
    )
    assert created is True
    assert self_host.target_webspace_id == "prod-builder-dev"
    registry.sql.workspace(self_host.target_webspace_id, kind="dev")
    assert registry.resolve_builder_host(self_host.target_webspace_id) == self_host.target_webspace_id

    child, _created = registry.ensure(
        self_host.target_webspace_id,
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="target-scenario",
    )
    assert child.source_webspace_id == self_host.target_webspace_id
    assert child.target_webspace_id == f"{self_host.target_webspace_id}-dev"
    registry.sql.workspace(child.target_webspace_id, kind="dev", scenario="target-scenario")
    assert registry.resolve_builder_host(child.target_webspace_id) == self_host.target_webspace_id

    with pytest.raises(ValueError, match="cannot own"):
        registry.ensure(
            child.target_webspace_id,
            purpose=BUILDER_PROJECT_PREVIEW,
            scenario_id="forbidden-grandchild",
        )

    demoted, created = registry.ensure(
        "prod-builder",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="ordinary-project",
    )
    assert created is False
    assert demoted.target_webspace_id == self_host.target_webspace_id
    assert registry.get_outgoing(self_host.target_webspace_id) == child
    with pytest.raises(ValueError, match="cannot own"):
        registry.require_preview_target(child.target_webspace_id)


def test_builder_preview_topology_adopts_legacy_binding_without_parsing_it(tmp_path: Path) -> None:
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("dev1")

    relation, created = registry.ensure(
        "dev1",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="shopping",
        legacy_target_webspace_id="dev1-dev",
        metadata={"migrated_from": "test"},
    )

    assert created is True
    assert relation.target_webspace_id == "dev1-dev"
    assert registry.resolve_builder_host("dev1-dev") == "dev1"
    assert registry.resolve_builder_host("unrelated-dev") == "unrelated-dev"


def test_active_builder_claims_legacy_preview_and_owns_one_named_child(tmp_path: Path) -> None:
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("dev1")
    registry.sql.workspace("dev1-dev", kind="dev")
    original, _created = registry.ensure(
        "dev1",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="previous-project",
        legacy_target_webspace_id="dev1-dev",
    )
    assert original.purpose == BUILDER_PROJECT_PREVIEW

    claimed = registry.claim_builder_self_host("dev1-dev", scenario_id="builder")
    assert claimed == "dev1-dev"
    promoted = registry.get_outgoing("dev1")
    assert promoted is not None
    assert promoted.purpose == BUILDER_SELF_HOST
    assert promoted.target_webspace_id == "dev1-dev"

    child, _created = registry.ensure(
        claimed,
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="test05_recipes",
    )
    assert child.source_webspace_id == "dev1-dev"
    assert child.target_webspace_id == "dev1-dev-dev"
    registry.sql.workspace(child.target_webspace_id, kind="dev", scenario="test05_recipes")

    with pytest.raises(ValueError, match="cannot own"):
        registry.ensure(
            child.target_webspace_id,
            purpose=BUILDER_PROJECT_PREVIEW,
            scenario_id="forbidden-grandchild",
        )


def test_builder_self_host_claim_verifies_server_workspace_before_mutating_topology(
    tmp_path: Path,
) -> None:
    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    registry.sql.workspace("desktop-dev", kind="dev", scenario="ordinary-application")
    original, _created = registry.ensure(
        "desktop",
        purpose=BUILDER_PROJECT_PREVIEW,
        scenario_id="ordinary-application",
        legacy_target_webspace_id="desktop-dev",
    )

    with pytest.raises(ValueError, match="active DEV Builder"):
        registry.claim_builder_self_host("desktop-dev", scenario_id="builder")

    unchanged = registry.get_outgoing("desktop")
    assert unchanged == original
    assert unchanged is not None
    assert unchanged.purpose == BUILDER_PROJECT_PREVIEW


@pytest.mark.asyncio
async def test_preview_reconciler_applies_only_latest_generation(tmp_path: Path) -> None:
    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    first_started = asyncio.Event()
    release_first = asyncio.Event()
    applied: list[str] = []

    reconciler.request(
        source_webspace_id="dev1",
        preview_webspace_id="preview-one",
        project_kind="scenario",
        project_id="first",
        desired_scenario="first",
    )

    async def _apply(record):
        desired = str(record["desired_scenario"])
        applied.append(desired)
        if desired == "first":
            first_started.set()
            await release_first.wait()
        return {"ok": True, "accepted": True, "scenario_id": desired}

    task = asyncio.create_task(reconciler.reconcile("dev1", _apply, wait=True))
    await first_started.wait()
    second, coalesced = reconciler.request(
        source_webspace_id="dev1",
        preview_webspace_id="preview-one",
        project_kind="scenario",
        project_id="second",
        desired_scenario="second",
    )
    assert coalesced is False
    assert second["generation"] == 2
    release_first.set()

    result = await task
    assert result["status"] == "ready"
    assert result["desired_scenario"] == "second"
    assert result["observed_scenario"] == "second"
    assert applied == ["first", "second"]


@pytest.mark.asyncio
async def test_exact_alpha_needs_materialized_revision_on_its_reserved_preview(tmp_path: Path) -> None:
    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    target = dict(source_webspace_id="dev1-dev", preview_webspace_id="dev1-dev-dev", project_kind="scenario",
                  project_id="recipes", desired_scenario="recipes", target_stage="prototype")
    first, _ = reconciler.request(**target, target_revision="001")
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": "dev1-dev-dev", "scenario_id": "recipes",
                "revision": "001", "source_fingerprint": "prototype_sha256_" + "a" * 64}

    async def apply(_):
        return {"ok": True, "accepted": True, "materialization_identity": identity}
    ready = await reconciler.reconcile("dev1-dev", apply, wait=True)
    assert ready["review_evidence"]["ui_digest"] == "sha256:" + "a" * 64
    second, coalesced = reconciler.request(**target, target_revision="002")
    assert not coalesced and second["generation"] > first["generation"]
    assert second["review_evidence"] is None and second["result"] is None
    async def scheduled(_):
        return {"ok": True, "scheduled": True}
    queued = await reconciler.reconcile("dev1-dev", scheduled, wait=True)
    assert queued["status"] == "accepted"
    location = dict(source_webspace_id="dev1-dev", preview_webspace_id="dev1-dev-dev", observed_scenario="recipes")
    assert reconciler.observe(**location, observed_version="002")["status"] == "accepted"
    assert reconciler.observe(**location, operation_id=first["operation_id"], materialization_identity=identity)["review_evidence"] is None
    assert reconciler.observe(**location, operation_id=second["operation_id"], materialization_identity=identity)["review_evidence"] is None
    proof = dict(identity, revision="002", source_fingerprint="prototype_sha256_" + "b" * 64)
    ready = reconciler.observe(**location, operation_id=second["operation_id"], materialization_identity=proof)
    assert ready["status"] == "ready" and ready["review_evidence"]["revision"] == "002"
    assert ready["review_evidence"]["ui_digest"] == "sha256:" + "b" * 64
    restarted = BuilderPreviewReconciler(state_dir=tmp_path)
    assert restarted.describe("dev1-dev")["review_evidence"] == ready["review_evidence"]


@pytest.mark.asyncio
async def test_review_observer_requires_the_current_materializer_receipt(monkeypatch, tmp_path):
    from adaos.services.builder import workbench
    from adaos.services.scenario import webspace_runtime

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    relation, _ = registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW, scenario_id="recipes")
    preview = relation.target_webspace_id
    service = BuilderWorkbenchService(state_dir=tmp_path, relationship_registry=registry)
    monkeypatch.setattr(workbench, "BuilderWorkbenchService", lambda: service)
    current, _ = service.reconciler.request(source_webspace_id="desktop", preview_webspace_id=preview,
        project_kind="scenario", project_id="recipes", desired_scenario="recipes", target_stage="prototype", target_revision="002")
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": preview,
                "scenario_id": "recipes", "revision": "002", "source_fingerprint": "prototype_sha256_" + "b" * 64}
    request_id = "builder-materialization-2"
    operation_id = current["operation_id"]
    event = SimpleNamespace(type="builder.preview.materialized", source="scenario.webspace_runtime", payload={
        "webspace_id": preview, "scenario_id": "recipes", "operation_id": operation_id,
        "request_id": request_id, "materialization_identity": dict(identity, source_fingerprint="prototype_sha256_" + "c" * 64)})
    receipt = {"request_id": request_id, "operation_id": operation_id, "identity": identity}
    for committed in (None, dict(receipt, request_id="other"), dict(receipt, operation_id="other")):
        monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda _, row=committed: {"builder_preview_receipt": row})
        await workbench._on_builder_preview_webspace_reloaded(event)
        assert service.reconciler.describe("desktop")["review_evidence"] is None
    monkeypatch.setattr(webspace_runtime, "describe_webspace_rebuild_state", lambda _: {"builder_preview_receipt": receipt})
    await workbench._on_builder_preview_webspace_reloaded(event)
    ready = service.reconciler.describe("desktop")
    assert ready["review_evidence"]["ui_digest"] == "sha256:" + "b" * 64
    await workbench._on_builder_preview_webspace_reloaded(event)
    assert service.reconciler.describe("desktop")["updated_at"] == ready["updated_at"]
    from adaos.sdk import navigation
    monkeypatch.setattr(navigation, "runtime_scope", lambda: {"zone": "lo", "subnet_id": "sn_review"})
    target = {"object_id": "recipes", "stage": "prototype", "revision": "002", "follow_active": False}
    service.set_preview_target(source_webspace_id="desktop", target=target)
    from adaos.sdk.builder import preview as preview_sdk
    monkeypatch.setattr(preview_sdk, "_service", lambda: service)
    link = preview_sdk.navigation_link("desktop", review_operation_id=operation_id, base_url="http://localhost:8100")
    assert link["url"].startswith("http://localhost:8100/")
    assert navigation.parse_url(link["url"]) == link["destination"]
    assert link["destination"]["expected_ui_digest"] == ready["review_evidence"]["ui_digest"]
    assert link["destination"]["webspace_id"] == preview
    inspection = preview_sdk.inspection_projection("recipes", source_webspace_id="desktop")
    assert inspection == {"schema":"adaos.ui.workspace_preview.v1", "status":"ready", "source_webspace_id":"desktop",
                          "operation_id":operation_id,"destination":link["destination"]}
    assert "url" not in inspection
    assert preview_sdk.inspection_projection("another-project", source_webspace_id="desktop")["status"] == "not_selected"
    assert service.reconciler.describe("desktop") == ready
    observed = service.observed_prototype_preview("desktop", "recipes", "002")
    assert observed["url"].partition("?")[2] == link["url"].partition("?")[2]
    assert observed["evidence"] == link["evidence"]
    assert service.observed_prototype_preview("desktop", "recipes", "003") == {"status": "not_selected"}
    assert service.observed_prototype_preview("desktop", "another-project", "002") == {"status": "not_selected"}
    ref = service.feedback_preview_ref(preview, link["destination"])
    assert ref["id"] == operation_id and ref["revision"] == "002" and ref["ui_digest"] == ready["review_evidence"]["ui_digest"]
    with pytest.raises(ValueError, match="different desktop|before attaching"):
        service.feedback_preview_ref("unrelated", link["destination"])
    with pytest.raises(ValueError, match="Alpha review changed"):
        service.feedback_preview_ref(preview, {**link["destination"], "expected_ui_digest": "sha256:" + "d" * 64})
    service.set_preview_target(source_webspace_id="desktop", target={**target, "revision": "003"})
    with pytest.raises(ValueError, match="selection changed"):
        service.review_preview_destination("desktop", operation_id)
    stale = preview_sdk.inspection_projection("recipes", source_webspace_id="desktop")
    assert stale["status"] == "stale" and "destination" not in stale


@pytest.mark.asyncio
async def test_chat_can_request_a_specific_prototype_without_switching_the_workbench_project(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from adaos.apps.api.builder import BuilderWorkbenchEnsureRequest, ensure_workbench
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.scenario import webspace_runtime

    registry = WebspaceRelationshipRegistry(_Sql(tmp_path / "relations.db"))
    registry.sql.workspace("desktop")
    relation, _ = registry.ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW, scenario_id="recipes")
    preview = relation.target_webspace_id
    service = BuilderWorkbenchService(state_dir=tmp_path, relationship_registry=registry,
        webspace_service=_Webspaces(_webspace(preview, current="recipes", kind="dev")))
    monkeypatch.setattr(BuilderWorkflowService, "from_context",
                        lambda: SimpleNamespace(current_prototype_revision=lambda kind, identity: "002"))
    applied = asyncio.Event()

    async def accept_request(webspace_id, **kwargs):
        assert webspace_id == preview and kwargs["scenario_id"] == "recipes" and kwargs["revision"] == "002"
        assert kwargs["event_payload"]["operation_id"]
        applied.set()
        return {"ok": True, "accepted": True, "scheduled": True}

    monkeypatch.setattr(webspace_runtime, "apply_builder_revision_materialization", accept_request)
    service.set_active_draft(source_webspace_id="desktop", active_draft_id="gmail", dev_webspace_id=preview,
                             scenario_id="builder", runtime_scenario_id="gmail", persist_projection=False)
    before = service.get_workspace_binding("desktop")
    body = BuilderWorkbenchEnsureRequest(webspace_id="desktop", runtime_scenario_id="recipes", prototype_review_revision="002")
    first = await ensure_workbench(body, service)
    assert first["ok"] and first["review"]["status"] in {"requested", "running", "applying", "accepted"}
    assert "url" not in first["review"]
    await asyncio.wait_for(applied.wait(), timeout=3)
    second = await ensure_workbench(body, service)
    assert second["review"]["operation_id"] == first["review"]["operation_id"]
    after = service.get_workspace_binding("desktop")
    assert after["active_draft_id"] == before["active_draft_id"] == "gmail"
    assert after["runtime_scenario_id"] == before["runtime_scenario_id"]
    assert service.existing_preview_target(preview)["revision"] == "002"
    with pytest.raises(ValueError, match="revision changed"):
        await service.ensure_dev_webspace("desktop", runtime_scenario_id="recipes", prototype_review_revision="001")
    assert service.existing_preview_target(preview)["revision"] == "002"


def test_preview_reconciler_serializes_materialization_across_event_loops(tmp_path: Path) -> None:
    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    first_started = threading.Event()
    release_first = threading.Event()
    counter_lock = threading.Lock()
    results: list[dict[str, object]] = []
    errors: list[BaseException] = []
    applied: list[str] = []
    active = 0
    max_active = 0

    reconciler.request(
        source_webspace_id="dev1",
        preview_webspace_id="preview-one",
        project_kind="scenario",
        project_id="first",
        desired_scenario="first",
    )

    async def _apply(record):
        nonlocal active, max_active
        desired = str(record["desired_scenario"])
        with counter_lock:
            active += 1
            max_active = max(max_active, active)
            applied.append(desired)
        try:
            if desired == "first":
                first_started.set()
                await asyncio.to_thread(release_first.wait)
            return {"ok": True, "accepted": True, "scenario_id": desired}
        finally:
            with counter_lock:
                active -= 1

    def _run_loop() -> None:
        try:
            results.append(asyncio.run(reconciler.reconcile("dev1", _apply, wait=True)))
        except BaseException as exc:
            errors.append(exc)

    first_thread = threading.Thread(target=_run_loop)
    first_thread.start()
    assert first_started.wait(timeout=5.0)

    reconciler.request(
        source_webspace_id="dev1",
        preview_webspace_id="preview-one",
        project_kind="scenario",
        project_id="second",
        desired_scenario="second",
    )
    second_thread = threading.Thread(target=_run_loop)
    second_thread.start()
    assert second_thread.is_alive()
    assert max_active == 1

    release_first.set()
    first_thread.join(timeout=5.0)
    second_thread.join(timeout=5.0)

    assert errors == []
    assert not first_thread.is_alive()
    assert not second_thread.is_alive()
    assert max_active == 1
    assert applied == ["first", "second"]
    assert all(result["observed_scenario"] == "second" for result in results)


@pytest.mark.asyncio
async def test_preview_reconciler_coalesces_selection_stress_and_bounds_state(tmp_path: Path) -> None:
    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    for _index in range(100):
        _record, coalesced = reconciler.request(
            source_webspace_id="dev1",
            preview_webspace_id="preview-one",
            project_kind="scenario",
            project_id="builder",
            desired_scenario="builder",
        )
    assert coalesced is True

    calls = 0

    async def _apply(_record):
        nonlocal calls
        calls += 1
        return {"ok": True, "accepted": True, "scenario_id": "builder"}

    result = await reconciler.reconcile("dev1", _apply, wait=True)
    assert result["status"] == "ready"
    assert result["generation"] == 1
    assert calls == 1
    assert len(list(reconciler.root.glob("*.json"))) == 1


@pytest.mark.asyncio
async def test_preview_reconciler_keeps_background_apply_as_accepted(tmp_path: Path) -> None:
    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    reconciler.request(
        source_webspace_id="dev1",
        preview_webspace_id="preview-one",
        project_kind="scenario",
        project_id="builder",
        desired_scenario="builder",
    )

    async def _apply(_record):
        return {"ok": True, "accepted": True, "background_rebuild": True}

    result = await reconciler.reconcile("dev1", _apply, wait=True)
    assert result["status"] == "accepted"
    assert result["observed_scenario"] is None


def test_materialization_worker_default_and_test_override(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime

    monkeypatch.delenv("ADAOS_MATERIALIZATION_WORKER", raising=False)
    monkeypatch.delenv("ADAOS_TESTING", raising=False)
    assert webspace_runtime._materialization_worker_enabled() is True

    monkeypatch.setenv("ADAOS_TESTING", "1")
    assert webspace_runtime._materialization_worker_enabled() is False

    monkeypatch.setenv("ADAOS_MATERIALIZATION_WORKER", "1")
    assert webspace_runtime._materialization_worker_enabled() is True


@pytest.mark.asyncio
async def test_materialization_worker_carries_exact_preview_override(monkeypatch) -> None:
    from adaos.services.scenario import webspace_runtime

    captured: dict[str, object] = {}

    async def run_worker(request, **kwargs):
        captured["request"] = request
        captured["kwargs"] = kwargs
        return {"ok": True}

    monkeypatch.setattr(
        webspace_runtime._RUNTIME.materialization_executor,
        "run_worker",
        run_worker,
    )
    content = {"ui": {"application": {"desktop": {"pageSchema": {"id": "management"}}}}}

    result = await webspace_runtime._run_materialization_worker(
        "desktop-dev",
        mode="payload_only",
        scenario_id="web_desktop",
        scenario_content_override=content,
        skill_source_mode="automation",
    )

    assert result == {"ok": True}
    request = captured["request"]
    assert request["scenario_content_override"] == content
    assert request["scenario_content_override"] is not content
    assert request["skill_source_mode"] == "automation"


@pytest.mark.asyncio
async def test_preview_reconciler_keeps_one_bounded_record_for_100_distinct_selections(tmp_path: Path) -> None:
    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    applied: list[str] = []

    async def _apply(record):
        desired = str(record["desired_scenario"])
        applied.append(desired)
        return {"ok": True, "accepted": True, "scenario_id": desired}

    for index in range(100):
        scenario_id = f"scenario-{index}"
        reconciler.request(
            source_webspace_id="dev1",
            preview_webspace_id="preview-one",
            project_kind="scenario",
            project_id=scenario_id,
            desired_scenario=scenario_id,
        )
        result = await reconciler.reconcile("dev1", _apply, wait=True)

    state_files = list(reconciler.root.glob("*.json"))
    assert result["generation"] == 100
    assert result["observed_scenario"] == "scenario-99"
    assert applied == [f"scenario-{index}" for index in range(100)]
    assert len(state_files) == 1
    assert state_files[0].stat().st_size < 16 * 1024
