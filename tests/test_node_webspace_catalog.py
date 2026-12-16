from __future__ import annotations

import asyncio
import threading
import time
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api import node_api
from adaos.services.scenario import webspace_runtime
from adaos.services.workspaces import index as workspace_index
from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW, WebspaceRelationshipRegistry
from adaos.services.applications import runtime_selection
from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable


def test_desktop_catalog_does_not_scan_application_sources_on_api_event_loop(monkeypatch):
    owner = threading.get_ident()
    calls = []
    workspace_index.ensure_workspace("desktop")
    WebspaceRelationshipRegistry().ensure("desktop", purpose=BUILDER_PROJECT_PREVIEW)
    workspace_index.ensure_workspace("desktop-2")
    WebspaceRelationshipRegistry().ensure("desktop-2", purpose=BUILDER_PROJECT_PREVIEW)
    for identifier in ("desktop-2-dev", "desktop-dev"):
        workspace_index.ensure_workspace(identifier)
        workspace_index.set_workspace_manifest(identifier, kind="dev", source_mode="dev")
    WebspaceRelationshipRegistry().remove_outgoing("desktop-2")
    version = workspace_index.workspace_catalog_version()
    original = workspace_index.observe_catalog
    def read(ids, **kwargs):
        calls.append(threading.get_ident())
        assert threading.get_ident() != owner, "catalog scan blocks API owner loop"
        assert ids is None and kwargs["discoverable"] and kwargs["owner_version"]
        return original(ids, **kwargs)
    monkeypatch.setattr(workspace_index, "observe_catalog", read)
    def unexpected(*args, **kwargs):
        raise AssertionError("inventory must not verify runtime sources")
    monkeypatch.setattr(webspace_runtime, "_scenario_exists_for_source_mode", unexpected)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(node_api, "_local_node_id", lambda: "test-node")
    monkeypatch.setattr(node_api, "_local_node_label", lambda: "Test node")
    result = asyncio.run(node_api.node_yjs_webspaces())
    assert calls and result["ok"] and result["accepted"]
    assert result["catalog_version"] == version
    ids = {item["id"] for item in result["items"]}
    assert {"desktop", "desktop-dev"} <= ids
    assert "desktop-2-dev" not in ids


def test_passive_catalog_does_not_initialize_schema_or_defaults(monkeypatch):
    workspace_index.ensure_workspace("catalog-read-only")
    version = workspace_index.workspace_catalog_version()
    def unexpected(*args, **kwargs):
        raise AssertionError("passive catalog entered a mutation owner")
    with monkeypatch.context() as guard:
        guard.setattr(workspace_index, "_ensure_schema", unexpected)
        guard.setattr(workspace_index, "ensure_workspace", unexpected)
        assert workspace_index.observe_catalog(()).manifests == ()
        assert workspace_index.observe_catalog(("missing-read-only",)).manifests == ()
        observed = workspace_index.observe_catalog(("catalog-read-only",), discoverable=True, owner_version=True)
        assert [row.workspace_id for row in observed.manifests] == ["catalog-read-only"]
        assert observed.owner_version is None
        full = workspace_index.observe_catalog(None, discoverable=True, owner_version=True)
        assert full.owner_version == version
    assert workspace_index.workspace_catalog_version() == version


def test_inventory_reads_manifests_without_opening_documents_or_verifying_sources(monkeypatch):
    workspace_index.ensure_workspace("legacy-desktop")
    workspace_index.ensure_workspace("trial-desktop")
    workspace_index.set_workspace_current_scenario_overlay("trial-desktop", "trial-app")

    def unexpected(*args, **kwargs):
        raise AssertionError("catalog enumeration must not load documents or verify runtime sources")

    monkeypatch.setattr(webspace_runtime, "_try_read_live_current_scenario", unexpected)
    monkeypatch.setattr(webspace_runtime, "_scenario_exists_for_source_mode", unexpected)
    entries = {item.id: item for item in webspace_runtime.WebspaceService().list(validate=False)}
    assert {"legacy-desktop", "trial-desktop"} <= entries.keys()
    assert entries["legacy-desktop"].current_scenario is None
    assert entries["trial-desktop"].current_scenario == "trial-app"
    assert entries["trial-desktop"].home_scenario == "web_desktop"
    assert entries["trial-desktop"].home_scenario_exists is None
    assert entries["trial-desktop"].current_scenario_exists is None


def test_lightweight_http_catalog_still_filters_access_and_revocation(monkeypatch, tmp_path):
    from adaos.apps.api.desktop_access import require_desktop_caller
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services import personalization_runtime
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore

    owner = SubjectRef("user", "catalog-owner")
    visitor = SubjectRef("user", "catalog-visitor")
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / "access.json"), owner=owner)
    policy = DesktopAccessService(access)
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda: access)
    monkeypatch.setattr(personalization_runtime, "current_user_id", lambda: owner.id)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setenv("ADAOS_TOKEN", "catalog-owner-secret")
    workspace_index.ensure_workspace("catalog-private")
    workspace_index.ensure_workspace("catalog-shared")
    grant = policy.share(DesktopPrincipal(owner), "catalog-shared", visitor)
    access.put_session(SessionKey(session_id="catalog-session", key_id="test", subject=visitor,
                                  expires_at=time.time() + 3600))
    token = policy.issue_credential(DesktopPrincipal(SubjectRef("session", "catalog-session"), "catalog-session"))["access_token"]

    def unexpected(*args, **kwargs):
        raise AssertionError("HTTP catalog must not validate runtime sources")

    monkeypatch.setattr(webspace_runtime, "_scenario_exists_for_source_mode", unexpected)
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces", node_api.node_yjs_webspaces,
                      dependencies=[Depends(require_desktop_caller)])
    with TestClient(app) as client:
        owner_response = client.get("/api/node/yjs/webspaces", headers={"X-AdaOS-Token": "catalog-owner-secret"})
        assert owner_response.status_code == 200
        assert owner_response.json()["can_create"] is True
        headers = {"X-AdaOS-Desktop-Credential": token}
        hydrated = []
        original = workspace_index._row_from_db
        def observed(row, *args, **kwargs):
            hydrated.append(row[0])
            return original(row, *args, **kwargs)
        with monkeypatch.context() as guard:
            guard.setattr(workspace_index, "_row_from_db", observed)
            response = client.get("/api/node/yjs/webspaces", headers=headers)
        assert hydrated == ["catalog-shared"]
        assert response.status_code == 200
        catalog = response.json()
        assert catalog["can_create"] is False
        assert [item["id"] for item in catalog["items"]] == ["catalog-shared"]
        assert catalog["items"][0]["can_administer"] is False
        # Changes to a hidden desktop must not change the visitor's version.
        workspace_index.ensure_workspace("another-hidden-desktop")
        assert client.get("/api/node/yjs/webspaces", headers=headers).json()["catalog_version"] == catalog["catalog_version"]
        policy.revoke(DesktopPrincipal(owner), "catalog-shared", grant["grant_id"])
        assert client.get("/api/node/yjs/webspaces", headers=headers).json()["items"] == []


def test_catalog_scope_rechecks_current_policy_before_disclosing_hydrated_rows(monkeypatch, tmp_path):
    from adaos.apps.api.desktop_access import require_desktop_caller
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services import personalization_runtime
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore

    owner = SubjectRef("user", "scope-owner")
    visitor = SubjectRef("user", "scope-visitor")
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / "scope.json"), owner=owner)
    policy = DesktopAccessService(access)
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda: access)
    monkeypatch.setattr(personalization_runtime, "current_user_id", lambda: owner.id)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    workspace_index.ensure_workspace("scope-before")
    workspace_index.ensure_workspace("scope-after")
    grant = policy.share(DesktopPrincipal(owner), "scope-before", visitor)
    access.put_session(SessionKey(session_id="scope-session", key_id="test", subject=visitor,
                                  expires_at=time.time() + 3600))
    token = policy.issue_credential(DesktopPrincipal(SubjectRef("session", "scope-session"), "scope-session"))["access_token"]
    original = workspace_index.observe_catalog
    scopes = []
    def changing(scope, **kwargs):
        rows = original(scope, **kwargs)
        scopes.append(scope)
        if len(scopes) == 1:
            policy.revoke(DesktopPrincipal(owner), "scope-before", grant["grant_id"])
            policy.share(DesktopPrincipal(owner), "scope-after", visitor)
        return rows
    monkeypatch.setattr(workspace_index, "observe_catalog", changing)
    app = FastAPI()
    app.add_api_route("/api/node/yjs/webspaces", node_api.node_yjs_webspaces, dependencies=[Depends(require_desktop_caller)])
    with TestClient(app) as client:
        response = client.get("/api/node/yjs/webspaces", headers={"X-AdaOS-Desktop-Credential": token})
    assert response.status_code == 200
    assert scopes == [("scope-before",), ("scope-after",)]
    assert [row["id"] for row in response.json()["items"]] == ["scope-after"]


def test_expired_trial_marks_its_desktop_degraded_without_hiding_healthy_desktops(monkeypatch):
    workspace_index.ensure_workspace("healthy-desktop")
    workspace_index.ensure_workspace("expired-preview")
    workspace_index.set_workspace_current_scenario_overlay("expired-preview", "expired-app")
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *args: None)

    def selected(*args):
        if args[-1] == "expired-app":
            raise TrialRuntimeUnavailable("Trial has expired")
        return None

    monkeypatch.setattr(runtime_selection, "selected_trial", selected)
    # A same-named development source must not bypass the expired Trial pin.
    monkeypatch.setattr(webspace_runtime, "_scenario_exists_for_switch", lambda *args, **kwargs: True)
    entries = {item.id: item for item in webspace_runtime.WebspaceService().list()}
    assert not entries["healthy-desktop"].degraded
    expired = entries["expired-preview"]
    assert expired.degraded and expired.current_scenario_exists is False
    assert expired.validation_reason == "current_scenario_missing"
