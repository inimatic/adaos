"""Current resource-registry provider and its actual trusted MCP consumer."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from adaos.domain.personalization_access import ActorContext, ScopeRef, SubjectRef
from adaos.ports.resource_registry import MAX_REGISTRY_CURSOR_LENGTH, RegistryReadConstraint
from adaos.sdk import applications as sdk
from adaos.sdk.data import root_mcp as sdk_root_mcp
from adaos.services.applications.registry_read import (
    ApplicationRegistryReadProvider, RegistryCursorCodec, RegistryPolicyObservation,
)
from adaos.services.applications.trusted_metadata import MetadataSigner
from adaos.services.root_mcp import opaque_cursor, service as mcp_service
from adaos.services.root_mcp.registry_read import (
    current_application_registry_reader, current_subnet_node_registry_reader, verified_registry_ingress,
)
from adaos.services.workspaces import index as workspace_index
from test_application_registry_catalog import catalog, ready  # synthetic owner fixture
from test_application_registry_navigation import application
from test_desktop_access_ingress import authority, credential

_ACTUAL_APPLICATION_ENRICHMENT = sdk._enrich_application_models
_OBSERVE_WORKSPACE_MANIFEST = workspace_index.observe_workspace_manifest


@pytest.fixture
def reader(catalog, monkeypatch):
    store, projection, service = catalog
    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    actor = ActorContext(SubjectRef("external", "fixture-reader"))
    scope = ScopeRef("subnet", "publisher")
    policy = {"allowed": True, "revision": "visibility-1"}
    calls = []
    def authorize(requested_actor, requested_scope):
        calls.append((requested_actor, requested_scope))
        return RegistryPolicyObservation(
            policy["allowed"] and requested_actor == actor and requested_scope == scope,
            policy["revision"],
        )
    provider = ApplicationRegistryReadProvider(
        authority_ref="subnet:publisher", authorize=authorize,
        cursor_codec=RegistryCursorCodec(opaque_cursor.encode_opaque_cursor, opaque_cursor.decode_opaque_cursor,
                                         opaque_cursor.decode_opaque_cursor_position),
    )
    return SimpleNamespace(store=store, projection=projection, provider=provider,
                           actor=actor, scope=scope, policy=policy, calls=calls)


def page(r, **request):
    return r.provider.query({"limit": 1, **request}, actor=r.actor, scope=r.scope,
                            read=RegistryReadConstraint())


@pytest.mark.asyncio
async def test_installed_browser_coalesces_only_waiting_reads_of_the_same_owner_page(reader, authority, monkeypatch):
    import asyncio
    from threading import Event

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers

    room, path = "catalog-room", "/api/node/yjs/webspaces/catalog-room/application-registry/catalog"
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(workspace_index, "workspace_exists", lambda ident: ident == room)
    node_headers = {"X-AdaOS-Token": "owner-node-secret"}
    paired_headers = {"X-AdaOS-Desktop-Credential": credential(authority, authority.access.owner)}
    first_started, followers_admitted, release_first = asyncio.Event(), asyncio.Event(), Event()
    loop = asyncio.get_running_loop()
    node_reads = []
    admitted = 0
    original_read = api._read
    coalesce = api.coalesce_owner_observation

    def observe(principal, webspace_id, **kwargs):
        page = original_read(principal, webspace_id, **kwargs)
        if principal.session_id is None and kwargs["query"]["limit"] == 1:
            node_reads.append(page)
            if len(node_reads) == 1:
                loop.call_soon_threadsafe(first_started.set)
                assert release_first.wait(10)
        return page

    async def record_admission(request, webspace_id, principal, scope, read, dispatch):
        nonlocal admitted
        if principal.session_id is None and scope[1] == 1:
            admitted += 1
            if admitted == 5:
                followers_admitted.set()
        return await coalesce(request, webspace_id, principal, scope, read, dispatch)

    monkeypatch.setattr(api, "_read", observe)
    monkeypatch.setattr(api, "coalesce_owner_observation", record_admission)
    app = FastAPI()
    mount_runtime_routers(app)

    def first_title(response):
        assert response.status_code == 200, response.text
        return response.json()["items"][0]["application"]["display"]["title"]

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        first = asyncio.create_task(client.get(path, headers=node_headers, params={"limit": 1}))
        try:
            await asyncio.wait_for(first_started.wait(), 5)
            followers = [asyncio.create_task(client.get(path, headers=node_headers, params={"limit": 1}))
                         for _ in range(4)]
            await asyncio.wait_for(followers_admitted.wait(), 5)
            assert len(node_reads) == 1
            alpha = reader.store.get_application("alpha")
            reader.store.save_application(replace(alpha, revision=alpha.revision + 1, display={"title": "Updated"}),
                                          expected_revision=alpha.revision)
            paired = await client.get(path, headers=paired_headers, params={"limit": 1})
            assert first_title(paired) == "Updated"
            larger = await client.get(path, headers=node_headers, params={"limit": 2})
            assert larger.status_code == 200 and len(larger.json()["items"]) == 2
        finally:
            release_first.set()
        assert first_title(await first) == "Straße alpha"
        assert [first_title(response) for response in await asyncio.gather(*followers)] == ["Updated"] * 4
        assert len(node_reads) == 2
        assert first_title(await client.get(path, headers=node_headers, params={"limit": 1})) == "Updated"
        assert len(node_reads) == 3
        assert app.state.desktop_owner_observations == {}


def test_marketplace_order_and_filters_precede_hydration_of_the_current_page(reader, monkeypatch):
    from test_application_registry_navigation import release

    for app_id, title, updated_at in (
        ("a_recent", "Zulu", "2026-12-01T04:30:00+00:00"),
        ("z_first", "Aardvark STRAẞE", "2026-12-01T10:00:00+06:00"),
    ):
        app = replace(application(app_id, app_id), display={"title": title},
                      updated_at=updated_at, visibility="public")
        reader.store.save_application(app, expected_revision=0)
        published = reader.store.put_release(release(app, app_id))
        reader.store.set_channel(app_id, "stable", published.release_digest, expected_release_digest=None)

    calls = []
    native = sdk._service().list_summary_models_for_ids

    def observe(addresses, **kwargs):
        calls.append(tuple(addresses))
        return native(addresses, **kwargs)

    monkeypatch.setattr(sdk._service(), "list_summary_models_for_ids", observe)
    request = {"view": "marketplace", "sort": "application", "installed": False}
    first = page(reader, **request)
    assert first.records[0].resource_ref == "application:z_first"
    assert calls == [("z_first", "a_recent")]
    assert page(reader, **{**request, "cursor": first.next_cursor}).records[0].resource_ref == "application:a_recent"
    assert page(reader, **{**request, "sort": "updated", "cursor": first.next_cursor}).status == "resync_required"
    assert page(reader, **{**request, "sort": "updated"}).records[0].resource_ref == "application:a_recent"
    assert page(reader, **{**request, "title": "strasse"}).records[0].resource_ref == "application:z_first"
    assert page(reader, **{**request, "installed": True}).records[0].resource_ref == "application:alpha"
    assert page(reader, **{**request, "available_only": True}).status == "unsupported"


def test_browser_catalog_and_cbs_keep_owner_session_and_export_boundaries(reader, authority, monkeypatch):
    from fastapi import Depends, FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.auth import require_token
    from adaos.apps.api.router_registry import mount_runtime_routers
    from adaos.apps.api.server import admin_root_mcp_call
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.workspaces import index

    target = "/api/node/yjs/webspaces/catalog-room/application-registry"
    guest = SubjectRef("user", "catalog-guest")
    owner = authority.access.owner
    authority.share(DesktopPrincipal(owner), "catalog-room", guest)
    paired = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    visitor = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(index, "workspace_exists", lambda ident: ident == "catalog-room")
    secret = "private-projection-details-should-stay-on-core"
    revoke = False
    observed = []
    native = sdk._indexed_summary_page

    def observe(**kwargs):
        observed.append(kwargs)
        result = native(**kwargs)
        for model in result.models:
            model["application"]["source_path"] = secret
            model["attention"] = {"status": "current", "message": secret}
            model["access_grants"] = [{"credential": secret}]
        if revoke:
            authority.access.revoke_session("session-" + owner.id, actor=owner)
        return result

    monkeypatch.setattr(sdk, "_indexed_summary_page", observe)
    app = FastAPI()
    mount_runtime_routers(app)
    app.add_api_route("/api/admin/root_mcp/call", admin_root_mcp_call, methods=["POST"],
                      dependencies=[Depends(require_token)])
    client = TestClient(app)
    assert client.get(target + "/catalog").status_code == 401
    assert client.get(target + "/catalog", headers=visitor).status_code == 403
    assert client.get(target.replace("catalog-room", "missing") + "/catalog", headers=paired).status_code == 403
    assert client.post("/api/admin/root_mcp/call", headers=paired, json={
        "tool_id": "applications.list", "arguments": {},
    }).status_code == 403
    assert observed == []
    response = client.get(target + "/catalog", headers=paired, params={"view": "marketplace", "title": "strasse"})
    assert response.status_code == 200 and response.headers["Cache-Control"] == "private, no-store"
    assert [row["application"]["application_id"] for row in response.json()["items"]] == ["alpha"]
    assert secret not in response.text
    assert response.json()["pagination"] == {"cursor": "", "has_more": False, "next_cursor": None}
    assert observed[0]["webspace_id"] == "catalog-room" and observed[0]["limit"] == 101
    assert observed[0]["catalog_cards_only"] is True

    summary = client.get(target + "/alpha/cbs", headers=paired)
    assert summary.status_code == 200 and summary.json() == sdk._get_application_cbs_summary("alpha")
    assert client.get(target + "/alpha/cbs", headers=visitor).status_code == 403
    installed = client.get(target + "/catalog", headers=paired)
    assert installed.status_code == 200
    outside = reader.store.get_application("beta")
    reader.projection.navigation.begin_definition(outside.application_id, replace(outside, revision=2))
    installed_while_pending = client.get(target + "/catalog", headers=paired)
    assert installed_while_pending.status_code == 200 and installed_while_pending.json() == installed.json()
    marketplace_while_pending = client.get(target + "/catalog", headers=paired, params={"view": "marketplace"})
    assert marketplace_while_pending.status_code == 503
    assert marketplace_while_pending.json()["detail"]["reason_code"] == "catalog_projection_pending"
    revoke = True
    rejected = client.get(target + "/catalog", headers=paired)
    assert rejected.status_code == 403 and "items" not in rejected.json() and secret not in rejected.text


def test_paired_desktop_resumes_a_complete_aggregate_catalog_snapshot(reader, authority, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers
    from adaos.services.desktop_access import DesktopPrincipal
    from adaos.services.workspaces import index

    beta = reader.store.get_application("beta")
    release_digest = reader.store.get_installation("beta").installed_release_digest
    reader.store.set_channel("beta", "stable", release_digest, expected_release_digest=None)
    reader.store.save_application(replace(beta, visibility="public", revision=2), expected_revision=1)

    room, other_room = "catalog-room", "another-catalog-room"
    url = f"/api/node/yjs/webspaces/{room}/application-registry/catalog"
    owner = authority.access.owner
    guest = SubjectRef("user", "catalog-snapshot-guest")
    authority.share(DesktopPrincipal(owner), room, guest)
    owner_headers = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    guest_headers = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(index, "workspace_exists", lambda ident: ident in {room, other_room})
    app = FastAPI()
    mount_runtime_routers(app)
    client = TestClient(app)
    enrichment = []
    enrich = sdk._enrich_application_models

    def observe_enrichment(models, **kwargs):
        enrichment.extend(model["application"]["application_id"] for model in models)
        return enrich(models, **kwargs)

    monkeypatch.setattr(sdk, "_enrich_application_models", observe_enrichment)
    options = {"view": "marketplace", "limit": 1}
    first = client.get(url + "/snapshot", headers=owner_headers, params=options)
    assert first.status_code == 200 and first.headers["Cache-Control"] == "private, no-store"
    first_page = first.json()
    assert first_page["change_checkpoint"] is None
    assert first_page["items"][0]["resource_ref"] == "application:alpha"
    assert set(first_page["items"][0]) == {"application", "resource_ref", "revision"}
    cursor = first_page["pagination"]["next_cursor"]
    assert client.get(url + "/snapshot", headers=owner_headers,
                      params={"view": "installed", "limit": 1, "cursor": cursor}).status_code == 409
    second = client.get(url + "/snapshot", headers=owner_headers, params={**options, "cursor": cursor})
    assert second.status_code == 200
    second_page = second.json()
    assert second_page["items"][0]["resource_ref"] == "application:beta"
    assert second_page["pagination"] == {"has_more": False, "next_cursor": None}
    checkpoint = second_page["change_checkpoint"]
    assert checkpoint["collection_ref"] == "applications:public_aggregate_catalog"
    installed = client.get(url + "/snapshot", headers=owner_headers)
    assert installed.status_code == 200
    installed_page = installed.json()
    assert [item["resource_ref"] for item in installed_page["items"]] == ["application:alpha", "application:trial_app"]
    assert installed_page["change_checkpoint"]["collection_ref"] == "applications:installed_aggregate_catalog"
    assert enrichment == []
    reference = aggregate_page(reader, catalog_only=True)
    assert enrichment == ["alpha", "beta"]
    assert [item.resource_ref for item in reference.records] == ["application:alpha", "application:beta"]

    market_options = {**options, "sort": "application"}
    market_first = client.get(url, headers=owner_headers, params={**market_options, "observe_changes": True})
    assert market_first.status_code == 200 and market_first.json()["pagination"]["has_more"]
    observed_market = market_first.json()["observation_cut"]
    assert observed_market == checkpoint
    market_cursor = market_first.json()["pagination"]["next_cursor"]
    market_next = {**market_options, "cursor": market_cursor}
    market_second = client.get(url, headers=owner_headers, params=market_next)
    assert market_second.status_code == 200
    assert client.get(url, headers=owner_headers, params={**market_next, "sort": "updated"}).status_code == 409

    private = reader.store.get_application("managed")
    reader.store.save_application(replace(private, revision=2), expected_revision=1)
    continued = client.get(url + "/snapshot", headers=owner_headers, params={**options, "cursor": cursor})
    assert continued.status_code == 200 and continued.json() == second_page
    retained_market_page = client.get(url, headers=owner_headers, params=market_next)
    assert retained_market_page.status_code == 200 and retained_market_page.json() == market_second.json()
    empty = client.post(url + "/changes", headers=owner_headers, json={"after": checkpoint, "limit": 1})
    assert empty.status_code == 200 and empty.json()["changes"] == []
    assert empty.json()["has_more"] is False and empty.json()["next_cut"] != checkpoint
    alpha = reader.store.get_application("alpha")
    reader.store.save_application(replace(alpha, visibility="private", revision=2), expected_revision=1)
    args = {"after": checkpoint, "limit": 1}
    assert client.post(url + "/changes", json=args).status_code == 401
    assert client.post(url + "/changes", headers=guest_headers, json=args).status_code == 403
    assert client.post((url + "/changes").replace(room, other_room), headers=owner_headers, json=args).status_code == 409
    assert client.get(url + "/snapshot", headers=owner_headers, params={**options, "cursor": cursor}).status_code == 409
    assert client.get(url, headers=owner_headers, params=market_next).status_code == 409

    with monkeypatch.context() as changes_only:
        changes_only.setattr(sdk, "_indexed_summary_page", lambda **_: pytest.fail("change read hydrated a catalog page"))
        removal = client.post(url + "/changes", headers=owner_headers, json=args)
        assert removal.status_code == 200 and removal.headers["Cache-Control"] == "private, no-store"
    comparison = reader.provider.changes(after=reference.cut, actor=reader.actor, scope=reader.scope, limit=2)
    event, = comparison.changes
    assert removal.json()["changes"] == [{"resource_ref": "application:alpha", "kind": "remove",
                                          "revision": 2, "event_ref": event.event_ref}]
    assert removal.json()["has_more"] is False

    authority.access.revoke_session("session-" + owner.id, actor=owner)
    refused = client.post(url + "/changes", headers=owner_headers, json={"after": removal.json()["next_cut"]})
    assert refused.status_code == 403 and "changes" not in refused.json()


def test_installed_browser_searches_past_the_first_page_and_binds_the_continuation(reader, authority, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers
    from adaos.services.workspaces import index
    from test_application_registry_navigation import installation, release

    for app_id, title, updated_at in (
        *((f"installed_{i:03d}", f"Ordinary {i}", "2026-12-01T04:30:00+00:00") for i in range(101)),
        ("zz_recent", "Gemeinde STRAẞE B", "2026-12-01T04:30:00+00:00"),
        ("zz_by_title", "Gemeinde STRAẞE A", "2026-12-01T10:00:00+06:00"),
        ("zz_legacy_neighbor", "legacy_z zebra", "2026-12-01T01:00:00+00:00"),
    ):
        app = replace(application(app_id, app_id), display={"title": title}, updated_at=updated_at)
        reader.store.save_application(app, expected_revision=0)
        installed_release = reader.store.put_release(release(app, app_id))
        reader.store.save_installation(installation(installed_release), expected_revision=0)

    target = "/api/node/yjs/webspaces/catalog-room/application-registry/catalog"
    paired = {"X-AdaOS-Desktop-Credential": credential(authority, authority.access.owner)}
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(index, "workspace_exists", lambda ident: ident == "catalog-room")
    app = FastAPI()
    mount_runtime_routers(app)
    client = TestClient(app)

    def page_ids(response):
        assert response.status_code == 200, response.text
        return [row["application"]["application_id"] for row in response.json()["items"]]

    original_page = page_ids(client.get(target, headers=paired))
    assert len(original_page) == 100
    assert {"zz_recent", "zz_by_title"}.isdisjoint(original_page)

    hydrated = []
    native = sdk._service().list_summary_models_for_ids

    def observe(addresses, **kwargs):
        hydrated.append(tuple(addresses))
        return native(addresses, **kwargs)

    monkeypatch.setattr(sdk._service(), "list_summary_models_for_ids", observe)
    query = {"view": "installed", "title": "gemeinde strasse", "sort": "application", "limit": 1}
    first = client.get(target, headers=paired, params=query)
    assert page_ids(first) == ["zz_by_title"]
    assert hydrated == [("zz_by_title", "zz_recent")]
    cursor = first.json()["pagination"]["next_cursor"]
    continuation = {**query, "cursor": cursor}
    assert page_ids(client.get(target, headers=paired, params=continuation)) == ["zz_recent"]
    assert client.get(target, headers=paired, params={**continuation, "sort": "updated"}).status_code == 409
    assert page_ids(client.get(target, headers=paired, params={**query, "sort": "updated"})) == ["zz_recent"]
    assert page_ids(client.get(target, headers=paired, params={**query, "title": "legacy_z", "limit": 2})) == [
        "legacy_z", "zz_legacy_neighbor",
    ]
    assert page_ids(client.get(target, headers=paired, params={**query, "title": "trial_app"})) == ["trial_app"]

    attention = {"zz_by_title": "current", "zz_recent": "current",
                 "trial_app": "action_required", "legacy_z": "action_required"}
    default_status = "current"

    def observe_conditions(models, **kwargs):
        for model in models:
            identity = model["application"]["application_id"]
            model["attention"] = {"status": attention.get(identity, default_status)}
        return models

    monkeypatch.setattr(sdk, "_enrich_application_models", observe_conditions)
    filtered = {"view": "installed", "attention": "current", "sort": "application", "limit": 1}
    hydrated.clear()
    assert len(page_ids(client.get(target, headers=paired, params={**filtered, "limit": 6}))) == 6
    assert len(hydrated) == 1 and len(hydrated[0]) <= 16
    default_status = "unknown"
    filtered_first = client.get(target, headers=paired, params=filtered)
    assert page_ids(filtered_first) == ["zz_by_title"]
    filtered_next = {**filtered, "cursor": filtered_first.json()["pagination"]["next_cursor"]}
    assert page_ids(client.get(target, headers=paired, params=filtered_next)) == ["zz_recent"]
    assert page_ids(client.get(target, headers=paired, params={
        **filtered, "attention": "action_required", "limit": 6,
    })) == ["legacy_z", "trial_app"]
    # The current suffix can change while the already observed prefix remains valid.
    attention["zz_recent"] = "progressing"
    assert page_ids(client.get(target, headers=paired, params=filtered_next)) == []
    attention["zz_by_title"] = "degraded"
    assert client.get(target, headers=paired, params=filtered_next).status_code == 409
    assert page_ids(client.get(target, headers=paired, params={**filtered, "attention": "progressing"})) == ["zz_recent"]
    assert client.get(target, headers=paired, params={**filtered, "attention": "invalid"}).status_code == 422

    updated = reader.store.get_application("zz_recent")
    reader.store.save_application(replace(updated, revision=updated.revision + 1, display={"title": "Moved"}),
                                  expected_revision=updated.revision)
    assert client.get(target, headers=paired, params=continuation).status_code == 409


def test_paired_installed_cursor_tracks_workspace_compatibility_and_installed_members(reader, authority, monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers
    from adaos.ports.resource_registry import MAX_REGISTRY_CHANGE_BATCH_ITEMS
    from adaos.sdk.developer import compositions
    from adaos.services.application_registry_projection import WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND
    from adaos.services.applications.registry_changes import CatalogHeaderWitness, append_catalog_change
    from adaos.services.workspaces import index
    from test_application_registry_projection import _project, _write_project

    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    room, other_room = "catalog-room", "another-catalog-room"
    monkeypatch.setattr(index, "workspace_exists", lambda ident: ident in {room, other_room})
    owner = authority.access.owner
    paired = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    app = FastAPI()
    mount_runtime_routers(app)
    route = f"/api/node/yjs/webspaces/{room}/application-registry/catalog"
    query = {"view": "installed", "sort": "application", "limit": 1}
    with TestClient(app) as client:
        first = client.get(route, headers=paired, params={**query, "observe_changes": True})
        assert first.status_code == 200 and first.json()["pagination"]["has_more"]
        observation = first.json()["observation_cut"]
        assert observation["collection_ref"] == "applications:installed_catalog_observation"
        other_route = route.replace(room, other_room)
        assert client.get(other_route, headers=paired, params=query).status_code == 200
        other_batch = client.post(other_route + "/changes", headers=paired, json={"after": observation})
        assert other_batch.status_code == 409 and "changes" not in other_batch.json()
        continuation = {**query, "cursor": first.json()["pagination"]["next_cursor"]}
        original_page = client.get(route, headers=paired, params=continuation)
        assert original_page.status_code == 200

        outside = reader.store.get_application("beta")
        assert reader.store.get_installation("beta").status == "removed"
        reader.store.save_application(replace(outside, revision=2, display={"title": "Updated elsewhere"}), expected_revision=1)
        retained = client.get(route, headers=paired, params=continuation)
        assert retained.status_code == 200 and retained.json() == original_page.json()

        # A burst of commits outside Installed still has continuous journal
        # evidence, even when it exceeds one change response's row limit.
        with reader.projection.navigation._write() as con:
            sequence = con.execute("SELECT card_change_sequence FROM application_navigation_state").fetchone()[0]
            before = CatalogHeaderWitness("before", 2, False, False)
            for revision in range(3, 4 + MAX_REGISTRY_CHANGE_BATCH_ITEMS):
                after = CatalogHeaderWitness(str(revision), revision, False, False)
                append_catalog_change(con, "beta", before, after)
                before = after
        retained = client.get(route, headers=paired, params=continuation)
        assert retained.status_code == 200 and retained.json() == original_page.json()

        with reader.projection.navigation._write() as con:
            lost = con.execute("DELETE FROM application_catalog_card_change WHERE sequence=? RETURNING *",
                               (sequence + 1,)).fetchone()
        assert client.get(route, headers=paired, params=continuation).status_code == 409
        with reader.projection.navigation._write() as con:
            con.execute("INSERT INTO application_catalog_card_change VALUES(?,?,?,?,?,?,?)", tuple(lost))

        empty = client.post(route + "/changes", headers=paired, json={"after": observation})
        assert empty.status_code == 200 and empty.json()["changes"] == []
        assert empty.json()["next_cut"] != observation

        location = tmp_path / "projects"
        claimed = _project("alpha", "scenario:alpha")
        claimed["catalog"]["title"] = "A Project already represented by its installed Application"
        _write_project(location, claimed)
        reader.projection.refresh_workspace_manifest(location / "alpha" / "project.yaml",
            parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes())
        retained = client.get(route, headers=paired, params=continuation)
        assert retained.status_code == 200 and retained.json() == original_page.json()
        no_compatibility_change = client.post(route + "/changes", headers=paired,
                                              json={"after": empty.json()["next_cut"]})
        assert no_compatibility_change.status_code == 200 and no_compatibility_change.json()["changes"] == []

        entry = _project("legacy_a", "scenario:legacy_a")
        entry["catalog"]["title"] = "A compatibility edition"
        _write_project(location, entry)
        reader.projection.refresh_workspace_manifest(location / "legacy_a" / "project.yaml",
            parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes())
        rejected = client.get(route, headers=paired, params=continuation)
        assert rejected.status_code == 409
        assert rejected.json()["detail"]["reason_code"] == "registry_workspace_project_cut_changed"
        project_change = client.post(route + "/changes", headers=paired, json={"after": empty.json()["next_cut"]})
        assert project_change.status_code == 200
        workspace_projects = {row["id"]: row for row in reader.projection.list_workspace_projects()}
        assert [(change["resource_ref"], change["kind"], change["revision"]) for change in project_change.json()["changes"]] == [
            ("project:legacy_a", "upsert", workspace_projects["legacy_a"]["manifest_digest"]),
        ]
        fresh = client.get(route, headers=paired, params={**query, "observe_changes": True})
        assert fresh.status_code == 200 and fresh.json()["items"][0]["application"]["application_id"] == "legacy_a"
        next_query = {**query, "cursor": fresh.json()["pagination"]["next_cursor"]}
        assert client.get(route, headers=paired, params=next_query).status_code == 200

        alpha = reader.store.get_application("alpha")
        reader.store.save_application(replace(alpha, revision=2), expected_revision=1)
        assert client.get(route, headers=paired, params=next_query).status_code == 409
        batch = client.post(route + "/changes", headers=paired, json={"after": fresh.json()["observation_cut"]})
        assert batch.status_code == 200
        assert [(change["resource_ref"], change["revision"]) for change in batch.json()["changes"]] == [("application:alpha", 2)]

        beta = reader.store.get_installation("beta")
        installed_beta = reader.store.save_installation(
            replace(beta, revision=beta.revision + 1, status="active"), expected_revision=beta.revision,
        )
        beta_event = client.post(route + "/changes", headers=paired,
                                 json={"after": batch.json()["next_cut"], "limit": 1})
        assert beta_event.status_code == 200 and beta_event.json()["has_more"]
        assert [change["resource_ref"] for change in beta_event.json()["changes"]] == ["application:beta"]
        claimed = client.post(route + "/changes", headers=paired, json={"after": beta_event.json()["next_cut"]})
        assert claimed.status_code == 200 and not claimed.json()["has_more"]
        assert [(change["resource_ref"], change["kind"], change["revision"]) for change in claimed.json()["changes"]] == [
            ("project:claimed_legacy", "remove", None),
        ]

        reader.store.save_installation(replace(installed_beta, revision=installed_beta.revision + 1, status="removed"),
                                       expected_revision=installed_beta.revision)
        exposed = client.post(route + "/changes", headers=paired, json={"after": claimed.json()["next_cut"]})
        assert exposed.status_code == 200
        assert [(change["resource_ref"], change["kind"], change["revision"]) for change in exposed.json()["changes"]] == [
            ("application:beta", "remove", 2),
            ("project:claimed_legacy", "upsert", workspace_projects["claimed_legacy"]["manifest_digest"]),
        ]
        with reader.projection.navigation._write() as con:
            missing = con.execute("""DELETE FROM application_catalog_card_change_project
                                      WHERE sequence=(SELECT max(sequence) FROM application_catalog_card_change)
                                      RETURNING *""").fetchone()
        gap = client.post(route + "/changes", headers=paired, json={"after": claimed.json()["next_cut"]})
        assert gap.status_code == 409 and gap.json()["detail"]["reason_code"] == "registry_change_gap"
        with reader.projection.navigation._write() as con:
            con.execute("INSERT INTO application_catalog_card_change_project VALUES(?,?)", tuple(missing))
            generation = reader.projection._project_source_generation(con, WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND)
            reader.projection._set_meta(con, f"project_source_generation:{WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND}", generation + 1)
        old_writer = client.post(route + "/changes", headers=paired, json={"after": exposed.json()["next_cut"]})
        assert old_writer.status_code == 409 and old_writer.json()["detail"]["reason_code"] == "registry_change_epoch_changed"

        authority.access.revoke_session("session-" + owner.id, actor=owner)
        denied = client.post(route + "/changes", headers=paired, json={"after": exposed.json()["next_cut"]})
        assert denied.status_code == 403 and "changes" not in denied.json()


@pytest.mark.parametrize("view", ["installed", "marketplace"])
def test_paired_title_cursor_observes_entries_and_departures_from_search(reader, authority, monkeypatch, tmp_path, view):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers
    from test_application_registry_navigation import installation, release

    room = "catalog-title-room"
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(workspace_index, "workspace_exists", lambda ident: ident == room)
    for app_id, title in (("focus_a", "Focus A"), ("focus_b", "Focus B"), ("outside", "Other")):
        value = reader.store.save_application(
            replace(application(app_id, app_id), display={"title": title}, visibility="public"), expected_revision=0,
        )
        published = reader.store.put_release(release(value, app_id))
        reader.store.set_channel(app_id, "stable", published.release_digest, expected_release_digest=None)
        reader.store.save_installation(installation(published), expected_revision=0)

    def rename(title):
        value = reader.store.get_application("outside")
        reader.store.save_application(
            replace(value, revision=value.revision + 1, display={"title": title}), expected_revision=value.revision,
        )

    app = FastAPI()
    mount_runtime_routers(app)
    route = f"/api/node/yjs/webspaces/{room}/application-registry/catalog"
    headers = {"X-AdaOS-Desktop-Credential": credential(authority, authority.access.owner)}
    query = {"view": view, "title": "FOCUS", "sort": "application", "limit": 1}
    with TestClient(app) as client:
        first = client.get(route, params=query, headers=headers)
        assert first.status_code == 200 and first.json()["items"][0]["application"]["application_id"] == "focus_a"
        next_query = {**query, "cursor": first.json()["pagination"]["next_cursor"]}
        second = client.get(route, params=next_query, headers=headers)
        assert second.status_code == 200 and second.json()["items"][0]["application"]["application_id"] == "focus_b"

        rename("Still outside the search")
        retained = client.get(route, params=next_query, headers=headers)
        assert retained.status_code == 200 and retained.json() == second.json()
        with reader.projection.navigation._write() as con:
            legacy = con.execute("""DELETE FROM application_catalog_card_change_title
                                    WHERE sequence=(SELECT max(sequence) FROM application_catalog_card_change)
                                    RETURNING *""").fetchone()
        assert client.get(route, params=next_query, headers=headers).status_code == 409
        with reader.projection.navigation._write() as con:
            con.execute("INSERT INTO application_catalog_card_change_title VALUES(?,?,?)", tuple(legacy))

        with reader.projection.navigation._write() as con:
            con.execute("DROP TABLE application_catalog_card_change_title")
        assert client.get(route, params=next_query, headers=headers).status_code == 409
        fresh = client.get(route, params=query, headers=headers)
        next_query = {**query, "cursor": fresh.json()["pagination"]["next_cursor"]}
        rename("Another unrelated title")
        assert client.get(route, params=next_query, headers=headers).status_code == 200

        rename("Focus newcomer")
        assert client.get(route, params=next_query, headers=headers).status_code == 409
        first = client.get(route, params=query, headers=headers)
        assert first.status_code == 200 and first.json()["pagination"]["has_more"]
        next_query = {**query, "cursor": first.json()["pagination"]["next_cursor"]}
        rename("Left the search")
        assert client.get(route, params=next_query, headers=headers).status_code == 409

        if view == "installed":
            from adaos.sdk.developer import compositions
            from test_application_registry_projection import _project, _write_project

            project = _project("outside", "scenario:outside")
            project["catalog"]["title"] = "Focus compatibility"
            projects = tmp_path / "compatibility"
            _write_project(projects, project)
            reader.projection.refresh_workspace_manifest(projects / "outside" / "project.yaml",
                parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes())
            first = client.get(route, params=query, headers=headers)
            assert first.status_code == 200 and first.json()["pagination"]["has_more"]
            next_query = {**query, "cursor": first.json()["pagination"]["next_cursor"]}
            installed = reader.store.get_installation("outside")
            reader.store.save_installation(
                replace(installed, revision=installed.revision + 1, status="removed"),
                expected_revision=installed.revision,
            )
            assert client.get(route, params=next_query, headers=headers).status_code == 409


def test_catalog_home_observation_tracks_only_the_current_workspace_pins(reader, authority, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers

    room, other_room = "catalog-home", "another-catalog-home"
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(sdk, "_enrich_application_models", _ACTUAL_APPLICATION_ENRICHMENT)
    home_reads = []

    def observe_home(workspace_id):
        home_reads.append(workspace_id)
        return _OBSERVE_WORKSPACE_MANIFEST(workspace_id)

    monkeypatch.setattr(workspace_index, "observe_workspace_manifest", observe_home)
    for workspace in (room, other_room):
        workspace_index.ensure_workspace(workspace)
    alpha_ref = "scenario:alpha_screen"
    workspace_index.set_workspace_installed_overlay(room, {"apps": [alpha_ref]})
    alpha = reader.store.get_application("alpha")
    reader.store.save_application(replace(alpha, revision=2, display={"title": "A Alpha"}, entrypoints=(
        {"entrypoint_id": "main", "presentation_ref": "scenario:alpha_dev"},
    )), expected_revision=1)
    beta = reader.store.get_application("beta")
    reader.store.save_application(replace(beta, visibility="public", revision=2), expected_revision=1)
    reader.store.set_channel("beta", "stable", reader.store.get_installation("beta").installed_release_digest,
                             expected_release_digest=None)
    app = FastAPI()
    mount_runtime_routers(app)
    client = TestClient(app)
    owner = authority.access.owner
    paired = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    route = f"/api/node/yjs/webspaces/{room}/application-registry/catalog"
    other_route = route.replace(room, other_room)
    dashboard = route.removesuffix("catalog") + "alpha/dashboard"

    def open_page(route, view, **options):
        response = client.get(route, headers=paired, params={"view": view, "sort": "application", "limit": 1,
            "observe_changes": True, "observe_home_pins": True, **options})
        assert response.status_code == 200, response.json()
        return response.json()

    def changes(route, cut):
        return client.post(route + "/changes", headers=paired, json={"after": cut})

    views = {"installed": "applications:installed_catalog_observation",
             "marketplace": "applications:marketplace_catalog_observation"}
    snapshots = {}
    for view, collection in views.items():
        home_reads.clear()
        snapshots[view] = current = open_page(route, view)
        assert home_reads == [room]
        assert current["items"][0]["application"]["application_id"] == "alpha"
        assert current["items"][0]["home"]["pinned"] is True
        assert current["observation_cut"]["collection_ref"] == collection
    assert sdk.get_application("alpha", webspace_id=room, view="dashboard")["home"]["application_ref"] == alpha_ref
    response = client.get(dashboard, headers=paired)
    assert response.status_code == 200 and response.json()["home"]["pinned"] is True
    other = open_page(other_route, "marketplace")["observation_cut"]
    public = client.get(route + "/snapshot", headers=paired, params={"view": "marketplace"})
    public_cut = public.json()["change_checkpoint"]
    assert public_cut["collection_ref"] == "applications:public_aggregate_catalog"
    assert open_page(route, "marketplace", observe_home_pins=False)["observation_cut"] == public_cut

    workspace_index.set_workspace_icon_order_overlay(room, [alpha_ref])
    workspace_index.set_workspace_pinned_applications_overlay(room, [alpha_ref])  # Same effective legacy pin.
    for current in snapshots.values():
        retained = changes(route, current["observation_cut"])
        assert retained.status_code == 200 and retained.json()["next_cut"] == current["observation_cut"]
        assert retained.json()["changes"] == []

    workspace_index.set_workspace_pinned_applications_overlay(room, [])
    response = client.get(dashboard, headers=paired)
    assert response.status_code == 200 and response.json()["home"]["pinned"] is False
    for view, current in snapshots.items():
        previous = current["observation_cut"]
        assert changes(other_route, previous).status_code == 409
        retired = changes(route, previous)
        assert retired.status_code == 409 and retired.json()["detail"]["status"] == "resync_required"
        new_page = open_page(route, view)
        assert new_page["items"][0]["home"]["pinned"] is False
        assert new_page["observation_cut"] != previous
        assert new_page["pagination"]["next_cursor"] == current["pagination"]["next_cursor"]
        following = open_page(route, view, cursor=current["pagination"]["next_cursor"])
        assert following["items"][0]["application"]["application_id"] != "alpha"
    assert changes(other_route, other).json()["next_cut"] == other
    assert changes(route, public_cut).json()["next_cut"] == public_cut
    current = open_page(route, "marketplace")["observation_cut"]
    authority.access.revoke_session("session-" + owner.id, actor=owner)
    denied = changes(route, current)
    assert denied.status_code == 403 and "changes" not in denied.json()


@pytest.mark.parametrize("recover_projection", (False, True), ids=("settled", "recovered"))
def test_desktop_card_observation_and_cursor_ignore_placement_only_owner_commits(
    reader, authority, monkeypatch, recover_projection,
):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.apps.api.router_registry import mount_runtime_routers
    from adaos.services import application_launcher_events
    from adaos.services.applications import registry_changes
    from test_application_registry_navigation import release, selection

    room, neighbor = "catalog-attachments", "catalog-neighbor"
    for workspace in (room, neighbor):
        workspace_index.ensure_workspace(workspace)
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    monkeypatch.setattr(sdk, "_enrich_application_models", _ACTUAL_APPLICATION_ENRICHMENT)
    store = reader.store
    alpha = store.get_application("alpha")
    alpha = store.save_application(replace(alpha, revision=2, display={"title": "A Alpha"}), expected_revision=1)
    current = store.get_release("alpha", store.get_installation("alpha").installed_release_digest)
    store.save_runtime_selection(selection(current, room=room, trial=False), expected_revision=0)
    beta = store.get_application("beta")
    store.save_application(replace(beta, visibility="public", revision=2), expected_revision=1)
    store.set_channel("beta", "stable", store.get_installation("beta").installed_release_digest,
                      expected_release_digest=None)
    wakes = []
    monkeypatch.setattr(application_launcher_events, "publish_application_catalog_changed",
                        lambda _state, views: wakes.append(views))
    app = FastAPI()
    mount_runtime_routers(app)
    paired = {"X-AdaOS-Desktop-Credential": credential(authority, authority.access.owner)}
    route = f"/api/node/yjs/webspaces/{room}/application-registry/catalog"
    query = {"sort": "application", "limit": 1, "observe_changes": True, "observe_home_pins": True}
    sdk_cut = aggregate_page(reader, installed_only=True).cut

    with TestClient(app) as client:
        def page_at(view, **params):
            return client.get(route, headers=paired, params={**query, "view": view, **params})

        def changes(after):
            return client.post(route + "/changes", headers=paired, json={"after": after})

        baselines = {}
        for view in ("installed", "marketplace"):
            response = page_at(view)
            assert response.status_code == 200 and response.json()["pagination"]["has_more"]
            assert response.json()["items"][0]["application"]["application_id"] == "alpha"
            baselines[view] = response.json()

        def assert_cards_current():
            for view, baseline in baselines.items():
                same = page_at(view)
                assert same.status_code == 200 and same.json() == baseline
                cursor = baseline["pagination"]["next_cursor"]
                following = page_at(view, cursor=cursor)
                assert following.status_code == 200 and following.json()["items"] != baseline["items"]
                observed = changes(baseline["observation_cut"])
                assert observed.status_code == 200 and observed.json()["changes"] == []
                assert observed.json()["next_cut"] == baseline["observation_cut"]

        navigation = reader.projection.navigation
        initial_card_sequence = navigation.diagnostics()["card_change_sequence"]
        finish = type(navigation).finish_selection
        pending = []
        with monkeypatch.context() as interrupted:
            interrupted.setattr(type(navigation), "finish_selection",
                                lambda *args, **kwargs: pending.append((args, kwargs)))
            store.save_runtime_selection(selection(current, room=neighbor, trial=False), expected_revision=0)
        assert_cards_current()
        assert reader.provider.changes(after=sdk_cut, actor=reader.actor, scope=reader.scope, limit=10).status == "unavailable"

        args, kwargs = pending.pop()
        assert kwargs["placement_webspace_id"] == neighbor
        if recover_projection:
            assert navigation.recover_pending(store, older_than_seconds=0) == {
                "examined": 1, "recovered": 1, "pending": 0,
            }
        else:
            finish(*args, **kwargs)
        assert store.get_runtime_selection(neighbor, "alpha").release_digest == current.release_digest
        assert_cards_current()
        assert wakes == []
        sdk_batch = reader.provider.changes(after=sdk_cut, actor=reader.actor, scope=reader.scope, limit=10)
        assert sdk_batch.status == "ready"
        assert [(item.resource_ref, item.kind) for item in sdk_batch.changes] == [("application:alpha", "upsert")]

        # A burst of routing changes can retire a full SDK cursor while the
        # Desktop's original card checkpoint is still current.
        monkeypatch.setattr(registry_changes, "CHANGE_RETENTION", 2)
        for _ in range(2):
            assert store.detach_runtime_placement(store.get_runtime_selection(neighbor, "alpha")) == "detached"
            store.save_runtime_selection(selection(current, room=neighbor, trial=False), expected_revision=0)
        assert reader.provider.changes(after=sdk_cut, actor=reader.actor, scope=reader.scope, limit=10).status == "resync_required"
        assert_cards_current()
        assert wakes == []
        assert navigation.diagnostics()["card_change_sequence"] == initial_card_sequence

        updated = store.put_release(release(alpha, "alpha_screen", version="2.0.0"))
        store.set_channel("alpha", "stable", updated.release_digest, expected_release_digest=current.release_digest)
        assert wakes == [("installed", "marketplace")]
        assert navigation.diagnostics()["card_change_sequence"] == initial_card_sequence + 1
        for view, baseline in baselines.items():
            response = changes(baseline["observation_cut"])
            assert response.status_code == 200
            assert [item["resource_ref"] for item in response.json()["changes"]] == ["application:alpha"]
            assert page_at(view, cursor=baseline["pagination"]["next_cursor"]).status_code == 409
            assert page_at(view).json()["items"][0]["marketplace_release"]["version"] == "2.0.0"


def test_installed_card_changes_page_only_its_members_and_resync_on_a_gap(reader):
    store = reader.store
    navigation = reader.projection.navigation
    beta = store.get_application("beta")
    beta = store.save_application(replace(beta, visibility="public", revision=2), expected_revision=1)
    public = store.get_installation("beta").installed_release_digest
    store.set_channel("beta", "stable", public, expected_release_digest=None)
    start = navigation.diagnostics()["card_change_sequence"]

    for edit in range(5):
        beta = store.save_application(replace(beta, revision=beta.revision + 1, display={"title": f"Beta {edit}"}),
                                      expected_revision=beta.revision)
    assert navigation.diagnostics()["card_change_sequence"] == start + 5

    def installed_changes(after):
        return navigation.catalog_changes(after=after, limit=1, installed_only=True, catalog_cards_only=True)

    ignored = installed_changes(start)
    assert not ignored.resync_required and not ignored.has_more
    assert ignored.changes == () and ignored.next_sequence == start + 5

    alpha = store.get_application("alpha")
    for edit in range(2):
        alpha = store.save_application(replace(alpha, revision=alpha.revision + 1, display={"title": f"Alpha {edit}"}),
                                       expected_revision=alpha.revision)
    page = installed_changes(start)
    assert page.has_more and page.next_sequence == start + 6
    assert [(item.application_id, item.revision) for item in page.changes] == [("alpha", alpha.revision - 1)]
    following = installed_changes(page.next_sequence)
    assert not following.has_more and following.next_sequence == start + 7
    assert [(item.application_id, item.revision) for item in following.changes] == [("alpha", alpha.revision)]

    with reader.projection._connect() as con:
        con.execute("DELETE FROM application_catalog_card_change WHERE sequence=?", (start + 2,))
    assert installed_changes(start).resync_required


def test_browser_dashboard_exports_exact_versions_and_status_without_control_authority(reader, authority, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.services.desktop_access import DesktopPrincipal

    owner = authority.access.owner
    guest = SubjectRef("user", "dashboard-guest")
    authority.share(DesktopPrincipal(owner), "dashboard-room", guest)
    local = {"X-AdaOS-Token": "owner-node-secret"}
    paired = {**local, "X-AdaOS-Desktop-Credential": credential(authority, owner)}
    visitor = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    target = "/api/node/yjs/webspaces/dashboard-room/application-registry/alpha/dashboard"
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    private = "private-dashboard-fixture-payload"
    calls = []
    revoke = False

    def observe(application_id, *, webspace_id, view):
        calls.append((application_id, webspace_id, view))
        if application_id == "absent":
            raise FileNotFoundError(application_id)
        if revoke:
            authority.access.revoke_session("session-" + owner.id, actor=owner)
        return {"application": {"application_id": application_id, "display": {"title": "Alpha"},
                                "publisher": {"display_name": "Publisher"}, "metadata": {"owner": private}},
                "installed": True, "home": {"pinned": True}, "attention": {"status": "blocked", "message": private},
                "dashboard": {"busy": True, "operation_observation": {
                                  "status": "preparing", "reason": "operation_profile_unprepared",
                                  "actor_chain": [private], "validation": {"path": private},
                              },
                              "runtime": {"selected_version": "2.0.0", "selected_stage": "beta",
                                                          "installed_version": "1.0.0", "credential": private},
                              "operation": {"action": "finalize", "status": "failed", "phase": "publish_verify",
                                            "task": {"status": "failed", "error": private, "progress": {"completed": 2, "total": 4}}},
                              "positions": [{"id": "private_beta", "stage": "beta", "version": "2.0.0", "active": True,
                                             "actions": {"finalize": {"arguments": {"secret": private}}}}]},
                "effective_navigation": {"target": {"credential": private}}}

    monkeypatch.setattr(sdk, "get_application", observe)
    app = FastAPI()
    app.include_router(api.router, prefix="/api/node")
    client = TestClient(app)
    assert client.get(target, headers=visitor).status_code == 403 and calls == []
    first = client.get(target, headers=paired)
    assert first.status_code == 200 and first.headers["Cache-Control"] == "private, no-store"
    value = first.json()
    assert calls == [("alpha", "dashboard-room", "dashboard")]
    assert value["administrative_controls"] is False and private not in first.text
    assert value["ready"] is False and value["dashboard"]["operation_observation"] == {
        "status": "preparing", "reason": "operation_profile_unprepared",
    }
    assert value["dashboard"]["runtime"] == {"selected_version": "2.0.0", "selected_stage": "beta", "installed_version": "1.0.0"}
    assert value["dashboard"]["operation"]["task"] == {"status": "failed", "progress": {"completed": 2, "total": 4}}
    assert value["items"] == [{"id": "private_beta", "stage": "beta", "version": "2.0.0", "active": True}]
    authorized = client.get(target, headers=local).json()
    assert authorized["administrative_controls"] is True
    assert authorized["items"][0]["actions"]["finalize"]["arguments"] == {"secret": private}
    assert "effective_navigation" in authorized and authorized["items"] == authorized["dashboard"]["positions"]
    assert client.get(target.replace("/alpha/", "/absent/"), headers=paired).status_code == 404
    revoke = True
    response = client.get(target, headers=paired)
    assert response.status_code == 403 and "items" not in response.json() and private not in response.text


def test_development_browser_keeps_the_owner_scope_and_current_card_cut(reader, authority, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from adaos.apps.api import desktop_application_registry as api
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.desktop_access import DesktopPrincipal
    from test_application_registry_owner_operations import _publish

    owner = authority.access.owner
    guest = SubjectRef("user", "development-guest")
    authority.share(DesktopPrincipal(owner), "catalog-room", guest)
    paired = {"X-AdaOS-Desktop-Credential": credential(authority, owner)}
    visiting = {"X-AdaOS-Desktop-Credential": credential(authority, guest)}
    owner_node = {"X-AdaOS-Token": "owner-node-secret"}
    monkeypatch.setattr(api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setattr(api, "current_subnet_id", lambda: "subnet")
    development = ApplicationDevelopmentCoordinator(sdk._state_dir())
    for application_id in ("alpha", "beta"):
        _publish(development, application_id, f"browser-{application_id}", subnet="subnet:publisher")
    secret = "private-development-operation-detail"
    selected_digest = "sha256:" + "1" * 64
    revoke = False
    enriched_ids = []

    def enrich(models, *, development, webspace_id, compact):
        assert compact and webspace_id == "catalog-room"
        for model in models:
            identity = model["application"]["application_id"]
            enriched_ids.append(identity)
            status = "current" if identity == "alpha" else "degraded"
            model["local_development"] = {**development[identity], "phase": "verify", "source_webspace_id": secret}
            model["attention"] = {"status": status, "message": secret}
            model["active_release"] = {"version": "1.0.0", "release_digest": selected_digest}
        if revoke:
            authority.access.revoke_session("session-" + owner.id, actor=owner)
        return models

    monkeypatch.setattr(sdk, "_enrich_application_models", enrich)
    monkeypatch.setattr(sdk._service(), "list_models", lambda **_: pytest.fail("development read scanned unrelated Applications"))
    app = FastAPI()
    app.include_router(api.router, prefix="/api/node")
    client = TestClient(app)
    target = "/api/node/yjs/webspaces/catalog-room/application-registry/catalog"
    query = {"view": "developments", "limit": 1, "sort": "application"}
    assert client.get(target, params=query, headers=visiting).status_code == 403
    first = client.get(target, params=query, headers=paired)
    assert first.status_code == 200 and first.headers["Cache-Control"] == "private, no-store"
    assert secret not in first.text and selected_digest not in first.text
    card, = first.json()["items"]
    assert card["application"]["application_id"] == "beta"
    assert card["local_development"]["phase"] == "verify"
    assert card["local_development"]["status"] == "succeeded"
    assert card["active_release"] == {"version": "1.0.0"}
    cursor = first.json()["pagination"]["next_cursor"]
    assert cursor
    continuation = {**query, "cursor": cursor}
    assert client.get(target, params=continuation, headers=owner_node).status_code == 409
    assert client.get(target, params={**continuation, "attention": "current"}, headers=paired).status_code == 409
    enriched_ids.clear()
    filtered = client.get(target, params={**query, "title": "STRASSE", "attention": "current"}, headers=paired)
    assert [item["application"]["application_id"] for item in filtered.json()["items"]] == ["alpha"]
    assert enriched_ids == ["alpha"]
    assert not filtered.json()["pagination"]["has_more"]
    assert client.get(target, params={**query, "attention": "not_a_status"}, headers=paired).status_code == 422

    reader.store.save_application(application("unrelated_writer", "unrelated_writer"), expected_revision=0)
    next_page = client.get(target, params=continuation, headers=paired)
    assert next_page.status_code == 200
    assert [item["application"]["application_id"] for item in next_page.json()["items"]] == ["alpha"]
    selected_digest = "sha256:" + "2" * 64
    assert client.get(target, params=continuation, headers=paired).status_code == 409
    revoke = True
    rejected = client.get(target, params=query, headers=paired)
    assert rejected.status_code == 403 and "items" not in rejected.json() and secret not in rejected.text


def test_native_application_reads_share_canonical_jsonrpc_contract_and_current_cut(catalog, tmp_path, monkeypatch):
    from jsonschema import Draft202012Validator
    from test_root_mcp_foundation import _make_client
    from test_root_mcp_discovery_visibility import bridge_through_fixture_http
    from adaos.services.root_mcp import tokens
    from adaos.apps.api import root_endpoints
    from adaos.services.applications.registry_read import application_registry_read_profile
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
    from test_application_trusted_metadata import _authority, _records, _target
    from test_application_registry_navigation import release_with_tool, tool_package

    store, projection, _service = catalog
    # The shared candidate fixture deliberately bypasses model enrichment.
    # This cross-surface output schema check must exercise its real owner
    # projection, including the required conditions/navigation fields.
    monkeypatch.setattr(sdk, "_enrich_application_models", _ACTUAL_APPLICATION_ENRICHMENT)
    monkeypatch.setenv("ADAOS_ROOT_OWNER_TOKEN", "fixture-application-jsonrpc-owner")
    monkeypatch.setattr(tokens, "_tokens_path", lambda: tmp_path / "jsonrpc-tokens.json")
    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    client = _make_client()
    owner = {"X-Owner-Token": "fixture-application-jsonrpc-owner"}
    issued = client.post("/v1/root/mcp/access-tokens", headers=owner, json={
        "audience": "fixture-application-jsonrpc", "capabilities": ["applications.read"],
    })
    assert issued.status_code == 200, issued.text
    token = issued.json()["token"]
    auth = {"Authorization": f"Bearer {token['access_token']}", "X-AdaOS-Subnet-Id": "publisher"}
    listed = client.post("/v1/root/mcp", headers=auth, json={
        "jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {},
    })
    assert listed.status_code == 200
    tools = {item["name"]: item for item in listed.json()["result"]["tools"]}
    assert set(tools) == {"applications.list", "applications.show", "applications.changes",
                          "applications.observe_federated_release", "applications.observe_cbs",
                          "applications.observe_tool_interface",
                          "applications.list_cbs_requirements", "applications.list_cbs_requirement_contracts",
                          "applications.list_package_impact",
                          "applications.list_cbs_dependency_impact"}
    for name, definition in tools.items():
        assert definition["inputSchema"] == mcp_service.get_tool_contract(name).input_schema
    calls = bridge_through_fixture_http(client, monkeypatch)
    monkeypatch.setattr(root_endpoints, "visible_tool_contracts",
                        lambda **_: pytest.fail("known Application read required discovery"))
    def read(tool, arguments):
        response = client.post("/v1/root/mcp", headers=auth, json={
            "jsonrpc": "2.0", "id": tool, "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        })
        assert response.status_code == 200
        body = response.json()["result"]
        assert not body.get("isError"), body
        payload = body["structuredContent"]
        Draft202012Validator(tools[tool]["outputSchema"]).validate(payload)
        direct = client.post("/v1/root/mcp/call", headers=auth,
                             json={"tool_id": tool, "arguments": arguments})
        assert direct.status_code == 200
        assert payload["scope"] == direct.json()["scope"] == {"subnet_id": "publisher"}
        assert payload["response"]["result"] == direct.json()["response"]["result"]
        return payload["response"]["result"]
    profile = application_registry_read_profile()
    snapshot = read("applications.list", {**profile["changes"]["snapshot_query"], "limit": 20})
    assert not snapshot["page"]["has_more"]
    cut = snapshot["page"]["cut"]
    shown = read("applications.show", {"application_id": "alpha", "view": "summary"})
    assert shown["application"]["application"]["application_id"] == "alpha"
    alpha = store.get_application("alpha")
    store.save_application(replace(alpha, revision=2), expected_revision=1)
    changes = read("applications.changes", {"after": cut, "limit": 10})
    assert [(item["resource_ref"], item["kind"], item["revision"]) for item in changes["changes"]] == [
        ("application:alpha", "upsert", 2),
    ]
    authority = _authority(tmp_path)
    root = authority.signers["root"].key_id
    application, release = _records()
    now = datetime.now(timezone.utc)
    projection.federation.import_catalog(root, authority.publish((_target(authority),), now=now), now=now)
    remote = read("applications.observe_federated_release", {
        "application_id": application.application_id, "release_digest": release.release_digest,
        "metadata_root_key_id": root,
    })
    assert remote["observation"]["release"]["publisher_ref"] == application.publisher_ref
    assert remote["registry"]["cut"]["collection_ref"] == "applications:federated_releases"

    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services.applications.cbs import ApplicationCBSService
    from test_application_cbs_admission import _compilation

    compilation = _compilation()
    compilation["application_ref"] = "application:alpha"
    compilation.pop("compilation_digest")
    compilation["compilation_digest"] = canonical_payload_digest(compilation)
    cbs = ApplicationCBSService(store.state_dir)
    cbs.register(compilation)
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: SimpleNamespace(paths=SimpleNamespace(workspace_dir=lambda: tmp_path)))
    semantic = read("applications.observe_cbs", {"application_id": "alpha"})
    assert semantic["summary"]["stages"]["requirement"] == {"status": "not_compiled", "count": 0}
    assert semantic["summary"]["stages"]["activation"] == {"status": "active"}
    semantic_cut = semantic["registry"]["cut"]
    unrelated = cbs.semantic_sources_root / "records" / "unrelated.json"
    unrelated.parent.mkdir(parents=True, exist_ok=True)
    unrelated.write_text("{", encoding="utf-8")
    exact_semantic = read("applications.observe_cbs", {"application_id": "alpha",
                          "read": {"mode": "exact", "cut": semantic_cut}})
    assert exact_semantic["summary"] == semantic["summary"]
    assert exact_semantic["registry"]["cut"] == semantic_cut
    old_component_release = semantic["summary"]["selected_release_digest"]
    no_semantics = read("applications.list_cbs_requirements", {"application_id": "alpha", "release_digest": old_component_release})
    assert no_semantics["requirements"] == [] and no_semantics["page"]["has_more"] is False
    installed = store.get_installation("alpha")
    primary = store.get_release("alpha", installed.installed_release_digest).project_release.components[0]
    impact = read("applications.list_package_impact", {"component_ref": primary.key, "package_digest": primary.digest})
    assert impact["applications"] == [{"application_id": "alpha", "release_digest": installed.installed_release_digest,
                                       "installation_revision": installed.revision, "relation": "component"}]
    dependency = read("applications.list_cbs_dependency_impact", {
        "dependency_kind": "binding_instance", "dependency_digest": primary.digest,
    })
    assert dependency["applications"] == [] and dependency["page"]["has_more"] is False
    assert dependency["page"]["cut"]["collection_ref"] == "applications:installed_cbs_dependency_impact"
    built = tool_package(tmp_path / "jsonrpc-skill")
    ContentAddressedPackageStore(store.state_dir / "artifact_pipeline" / "packages").put(built.archive_bytes)
    exact_release = store.put_release(release_with_tool(store.get_application("alpha"), built.ref))
    interface = read("applications.observe_tool_interface", {
        "application_id": exact_release.application_id, "release_digest": exact_release.release_digest,
        "component_ref": built.ref.key, "tool_name": "inspect",
    })
    assert interface["observation"]["package_digest"] == built.ref.digest
    assert interface["registry"]["cut"]["collection_ref"] == "applications:release_tool_interface"

    arguments = {"application_id": "absent", "view": "summary", "read": {"mode": "current"}}
    absent_rpc = client.post("/v1/root/mcp", headers=auth, json={
        "jsonrpc": "2.0", "id": "missing", "method": "tools/call",
        "params": {"name": "applications.show", "arguments": arguments},
    })
    absent_direct = client.post("/v1/root/mcp/call", headers=auth,
                                json={"tool_id": "applications.show", "arguments": arguments})
    assert absent_rpc.status_code == absent_direct.status_code == 200
    absent_tool = absent_rpc.json()["result"]
    assert absent_tool["isError"] is True
    absent_payload = absent_tool["structuredContent"]
    Draft202012Validator(tools["applications.show"]["outputSchema"]).validate(absent_payload)
    error = absent_payload["response"]["error"]
    assert error == absent_direct.json()["response"]["error"]
    assert error["code"] == "not_found"
    assert error["details"] == {
        "reason_code": "application_not_found", "read_status": "not_found", "retryable": False,
    }
    assert len(calls) == 11 and all(call[1] == "/v1/root/mcp/call" for call in calls)


def test_package_impact_pages_only_current_installed_exact_package_relationships(reader, monkeypatch):
    from adaos.domain.artifact_release import ResolvedDependency
    from test_application_registry_navigation import digest, installation, release, selection

    def prepare(identity, *, version="1.0.0", consumer=False, status="active"):
        value = reader.store.save_application(application(identity, identity), expected_revision=0)
        exact = release(value, identity, version=version,
                        supporting=() if consumer else (component,),
                        dependencies=(ResolvedDependency("skill", "shared", version, digest(f"{component}:{version}")),)
                        if consumer else ())
        reader.store.put_release(exact)
        if status == "trial":
            reader.store.save_runtime_selection(selection(exact, room="desktop"), expected_revision=0)
        else:
            reader.store.save_installation(installation(exact, status=status), expected_revision=0)
        return exact

    component = "skill:shared"
    package = digest(f"{component}:1.0.0")
    first_release = prepare("impact_a")
    second_release = prepare("impact_b", consumer=True)
    prepare("impact_c", version="1.0.1")
    prepare("impact_removed", status="removed")
    prepare("impact_trial", status="trial")
    request = {"view": "installed_package_impact", "component_ref": component, "package_digest": package, "limit": 1}

    def read(options, constraint=RegistryReadConstraint()):
        with monkeypatch.context() as no_scan:
            for name in ("list_applications", "list_installations", "get_release", "list_releases"):
                no_scan.setattr(reader.store, name, lambda *_a, **_kw: pytest.fail("impact must use current indexed delivery facts"))
            return reader.provider.query(options, actor=reader.actor, scope=reader.scope, read=constraint)

    first = read(request)
    assert first.status == "ready" and first.next_cursor
    assert first.records[0].value == {"application_id": "impact_a", "release_digest": first_release.release_digest,
                                     "installation_revision": 1, "relation": "component"}
    exact = RegistryReadConstraint("exact", first.cut)
    next_page = {**request, "cursor": first.next_cursor}
    second = read(next_page, exact)
    assert second.status == "ready" and second.cut == first.cut and second.next_cursor is None
    assert second.records[0].value == {"application_id": "impact_b", "release_digest": second_release.release_digest,
                                      "installation_revision": 1, "relation": "dependency"}
    assert read({**next_page, "package_digest": digest(f"{component}:1.0.1")}).reason_code == "registry_cursor_mismatch"
    empty = read({**request, "package_digest": digest("unobserved")})
    assert empty.status == "ready" and empty.records == ()

    removed = replace(reader.store.get_installation("impact_a"), status="removed", revision=2)
    reader.projection.navigation.begin_installation(removed)
    pending = read(request)
    assert pending.status == "unavailable" and pending.reason_code == "addressed_projection_pending" and pending.records == ()
    reader.store.save_installation(removed, expected_revision=1)
    stale = read(next_page, exact)
    assert stale.status == "resync_required" and stale.reason_code == "registry_cut_changed" and stale.records == ()
    assert [row.resource_ref for row in read(request).records] == ["application:impact_b"]
    reader.policy["allowed"] = False
    assert read(request).status == "denied"


def test_native_cbs_requirement_pages_are_exact_and_do_not_disclose_binding_payloads(catalog, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator

    from adaos.apps.api import server as api_server
    from adaos.domain.application import ApplicationRelease
    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services import runtime_executor
    from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
    from test_application_cbs_admission import FIXED_NOW, _compilation, _release
    from test_application_registry_navigation import installation

    store, _projection, _service = catalog
    _mcp_fixture(catalog, monkeypatch)
    app = store.save_application(application("mail_client", "mail_client"), expected_revision=0)
    plan, packages = _release(tmp_path, include_provider=False)
    release = ApplicationRelease(application_id=app.application_id, publisher_ref=app.publisher_ref,
        project_release=plan.release, accepted_candidate_id="candidate-mail", lifecycle="stable",
        acceptance_evidence=({"status": "passed", "validator": "test"},), provenance_refs=(plan.release.release_digest,))
    store.put_release(release)
    installed = store.save_installation(installation(release), expected_revision=0)
    compilation = _compilation()
    compilation["application_ref"] = "application:mail_client"
    compilation.pop("compilation_digest")
    compilation["compilation_digest"] = canonical_payload_digest(compilation)
    now = [FIXED_NOW]
    native = NativeApplicationCBSAdmissionService(store.state_dir, now=lambda: now[0])
    facts = {"application_ref": compilation["application_ref"], "compilation": compilation, "release_plan": plan,
             "package_store": packages, "workspace_ref": "trial:mail-client"}
    admission = native.admit(**facts)
    assert admission["status"] == "unresolved"
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(api_server, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="publisher")))
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", mcp_service.invoke_tool)

    async def dispatch(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch)
    context = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="mail_reader")),
                              paths=SimpleNamespace(workspace_dir=lambda: tmp_path))
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: context)
    capabilities = []
    monkeypatch.setattr(sdk, "require_skill_capability", lambda _ctx, capability: capabilities.append(capability))
    client = TestClient(api_server.app)
    tool_id = "applications.list_cbs_requirements"
    request = {"application_id": app.application_id, "release_digest": release.release_digest, "limit": 1}
    def call_http(tool_id, *, arguments, capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader", **_):
        response = client.post("/api/admin/root_mcp/call", headers={"X-AdaOS-Token": "fixture-local-token"},
                               json={"tool_id": tool_id, "arguments": dict(arguments), "dry_run": True,
                                     "capability_profile": capability_profile, "actor": actor})
        assert response.status_code == 200
        Draft202012Validator(mcp_service.get_tool_contract(tool_id).output_schema).validate(response.json()["response"])
        return response.json()

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", call_http)
    first = call_http(tool_id, arguments=request)["response"]["result"]
    candidate, = first["requirements"]
    assert candidate["status"] == "candidate" and candidate["basis"] == "release_admission"
    candidate_requirement = next(row for row in compilation["requirements"]
                                 if row["requirement_digest"] == candidate["requirement_digest"])
    assert candidate["declaration"] == {name: candidate_requirement[name] for name in ("requirement_ref", "contract_range")}
    source_resolution, = admission["resolutions"]
    selected_contract, = [contract for contract in source_resolution["selected_contracts"]
                          if contract["kind"] == "capability" and contract["ref"] == candidate["capability_ref"]]
    assert candidate["selected_capability_contract"] == {
        "capability_ref": selected_contract["ref"], "version": selected_contract["version"],
        "digest": selected_contract["digest"],
    }
    assert candidate["provenance"] == {
        "resolution_digest": source_resolution["resolution_digest"], "plan_digest": admission["plans"][0]["plan_digest"],
        "binding_definition_digest": source_resolution["binding_definition"]["digest"],
        "binding_instance_digest": source_resolution["binding_instances"][0]["revision_digest"],
        "delivery_digest": source_resolution["delivery"]["delivery_digest"],
        "package_digest": source_resolution["delivery"]["package_digest"],
    }
    assert first["page"]["offset"] == 0 and first["page"]["has_more"]
    exact = {"mode": "exact", "cut": first["page"]["cut"]}
    next_page = {**request, "cursor": first["page"]["next_cursor"], "read": exact}
    unrelated = store.get_application("beta")
    store.save_application(replace(unrelated, revision=unrelated.revision + 1), expected_revision=unrelated.revision)
    second = sdk.list_application_cbs_requirements(**next_page)
    assert second["ok"] and capabilities == ["applications.read"]
    rejected, = second["result"]["requirements"]
    assert rejected["status"] == "rejected" and "unmet_requirement" in rejected["reasons"]
    assert "selected_capability_contract" not in rejected
    assert all(value is None for value in rejected["provenance"].values())
    assert second["result"]["page"]["offset"] == 1 and not second["result"]["page"]["has_more"]
    assert second["result"]["page"]["cut"] == exact["cut"]
    same_candidate = sdk.list_application_cbs_requirements(**request, read=exact)
    assert same_candidate["ok"]
    assert same_candidate["result"]["requirements"] == [candidate]
    assert same_candidate["result"]["page"]["cut"] == exact["cut"]
    primary = release.project_release.components[0]
    impact = sdk.list_application_package_impact(primary.key, primary.digest, limit=1)
    assert impact["ok"] and capabilities == ["applications.read"] * 3
    assert impact["result"]["applications"] == [{"application_id": app.application_id, "release_digest": release.release_digest,
                                                  "installation_revision": installed.revision, "relation": "component"}]

    contracts_tool = "applications.list_cbs_requirement_contracts"
    chosen = {**request, "requirement_digest": candidate["requirement_digest"]}
    contracts_page = call_http(contracts_tool, arguments=chosen)["response"]["result"]
    binding, = contracts_page["contracts"]
    assert binding == {
        "kind": "binding_definition", **source_resolution["binding_definition"], "version": None,
        "resolution_digest": source_resolution["resolution_digest"], "basis": "release_admission",
    }
    contract_read = {"mode": "exact", "cut": contracts_page["page"]["cut"]}
    contract_next = {**chosen, "cursor": contracts_page["page"]["next_cursor"], "read": contract_read}
    contract_sdk = sdk.list_application_cbs_requirement_contracts(**contract_next)
    assert contract_sdk["ok"] and capabilities == ["applications.read"] * 4
    portable, = contract_sdk["result"]["contracts"]
    assert portable == {
        **selected_contract, "kind": "capability_contract",
        "resolution_digest": source_resolution["resolution_digest"], "basis": "release_admission",
    }
    assert contract_sdk["result"]["page"]["cut"] == contract_read["cut"]
    rejected_address = {**chosen, "requirement_digest": rejected["requirement_digest"]}
    empty = call_http(contracts_tool, arguments=rejected_address)["response"]
    assert empty["ok"] and empty["result"]["contracts"] == []
    wrong_cursor = call_http(contracts_tool, arguments={**contract_next, **rejected_address})["response"]
    assert wrong_cursor["error"]["code"] == "registry_resync_required"
    absent = call_http(contracts_tool, arguments={**chosen, "requirement_digest": "sha256:" + "8" * 64})["response"]
    assert absent["error"]["details"]["reason_code"] == "cbs_requirement_not_found"

    from fastapi import FastAPI
    from adaos.apps.api import hosted_application_registry as hosted_api
    from adaos.services.root.client import RootHttpClient, RootHttpError
    from adaos.services.root_mcp import sessions

    hosted = FastAPI()
    hosted.include_router(hosted_api.router)
    hosted_client = TestClient(hosted)
    config = SimpleNamespace(role="hub", zone_id="ru", subnet_id="publisher")
    monkeypatch.setattr(hosted_api, "get_ctx", lambda: SimpleNamespace(config=config))
    root_client = RootHttpClient(base_url="https://root.registry.test", cert=("hub.cert", "hub.key"))
    monkeypatch.setattr(RootHttpClient, "from_hub_config", classmethod(lambda _, conf: root_client))
    monkeypatch.setattr(sessions, "get_mcp_session_lease_record", lambda *_: pytest.fail("used the local lease issuer"))
    handoff = {
        "schema": "adaos.root.mcp.registry_read.v1", "tool_id": contracts_tool,
        "session_id": "mcp_sess_aaaaaaaaaaaaaaaa", "arguments": chosen,
        "target_id": "hub:publisher", "subnet_id": "publisher", "zone": "ru",
        "audience": "paired-reader", "capability_profile": "ApplicationsCatalogReader",
    }
    active_ticket = "x" * 43
    resolver_calls = 0
    revoke_on_resolution = None

    def resolve(self, ticket):
        nonlocal resolver_calls
        assert self is root_client
        resolver_calls += 1
        if ticket != active_ticket or resolver_calls == revoke_on_resolution:
            raise RootHttpError("registry_read_scope_forbidden", status_code=403)
        return handoff

    monkeypatch.setattr(RootHttpClient, "resolve_mcp_registry_read", resolve)
    endpoint = "/api/application-registry/hosted-mcp/read"

    def read_hosted(ticket=active_ticket):
        return hosted_client.post(endpoint, json={"ticket": ticket})

    first_hosted = read_hosted()
    assert first_hosted.status_code == 200 and first_hosted.headers["cache-control"] == "private, no-store"
    first_result = first_hosted.json()["result"]
    assert first_result["contracts"] == [binding]
    hosted_cut = first_result["page"]["cut"]
    assert {key: value for key, value in hosted_cut.items() if key != "token"} == {
        key: value for key, value in contracts_page["page"]["cut"].items() if key != "token"
    }
    assert resolver_calls >= 2
    remote_cursor = first_result["page"]["next_cursor"]
    assert isinstance(remote_cursor, str) and remote_cursor
    handoff["arguments"] = {**chosen, "cursor": remote_cursor, "read": {"mode": "exact", "cut": hosted_cut}}
    resumed_hosted = read_hosted()
    assert resumed_hosted.json()["result"]["contracts"] == contract_sdk["result"]["contracts"]
    assert resumed_hosted.json()["result"]["page"]["cut"] == hosted_cut

    handoff["session_id"] = "mcp_sess_bbbbbbbbbbbbbbbb"
    denied_cursor = read_hosted()
    assert denied_cursor.json()["error"]["code"] == "registry_resync_required"
    assert not denied_cursor.json().get("result")
    handoff["arguments"] = chosen
    assert read_hosted().json()["result"]["contracts"] == [binding]
    handoff["zone"] = "us"
    assert read_hosted().status_code == 403
    handoff["zone"] = "ru"
    assert read_hosted("z" * 43).status_code == 403
    misplaced = hosted_client.post(endpoint, json={"ticket": active_ticket, "zone": "ru"})
    assert misplaced.status_code == 422 and active_ticket not in misplaced.text
    revoke_on_resolution = resolver_calls + 3
    revoked = read_hosted()
    assert revoked.status_code == 403 and not revoked.json().get("result")

    now[0] += timedelta(seconds=30)
    requalified = native.admit(**(facts | {"workspace_ref": "trial:mail-client-requalified"}))
    assert requalified["admission_digest"] != admission["admission_digest"]
    stale = call_http(tool_id, arguments=next_page)["response"]
    assert stale["error"]["code"] == "registry_resync_required" and not stale.get("result")
    stale_contract = call_http(contracts_tool, arguments=contract_next)["response"]
    assert stale_contract["error"]["code"] == "registry_resync_required" and not stale_contract.get("result")
    store.save_installation(replace(installed, revision=2, status="removed"), expected_revision=1)
    changed = call_http(tool_id, arguments=request)["response"]
    assert changed["error"]["details"]["reason_code"] == "cbs_selected_release_changed" and not changed.get("result")


def test_exact_cbs_reads_survive_new_placements_of_the_same_edition(reader, tmp_path, monkeypatch):
    from adaos.services.applications.cbs import ApplicationCBSService
    from test_application_registry_navigation import selection

    store = reader.store
    application_id = "alpha"
    installation = store.get_installation(application_id)
    release = store.get_release(application_id, installation.installed_release_digest)
    store.save_runtime_selection(selection(release, trial=False), expected_revision=0)
    initial = store.observe_application_runtime_channel(application_id).snapshot
    owner = SimpleNamespace(paths=SimpleNamespace(workspace_dir=lambda: tmp_path),
                            application_registry_profile_required=True)
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: owner)

    def summary(constraint=RegistryReadConstraint()):
        return reader.provider.get(f"application:{application_id}", view="cbs", actor=reader.actor,
                                   scope=reader.scope, read=constraint)

    def requirements(constraint=RegistryReadConstraint()):
        options = {"view": "cbs_requirements", "application_id": application_id,
                   "release_digest": release.release_digest}
        return reader.provider.query(options, actor=reader.actor, scope=reader.scope, read=constraint)

    cuts = [(read, read()) for read in (summary, requirements)]
    assert all(previous.status == "ready" for _, previous in cuts)

    observe = ApplicationCBSService.observe_lifecycle_sources
    rooms = iter(("sibling_summary", "sibling_requirements"))

    def attach_during_read(service, *args, **kwargs):
        source = observe(service, *args, **kwargs)
        store.save_runtime_selection(selection(release, room=next(rooms), trial=False), expected_revision=0,
                                     join_existing=True, expected_edition_revision=initial.edition_revision)
        return source

    monkeypatch.setattr(ApplicationCBSService, "observe_lifecycle_sources", attach_during_read)
    for read, previous in cuts:
        current = read(RegistryReadConstraint("exact", previous.cut))
        assert current.status == "ready" and current.cut == previous.cut
        assert current.records == previous.records
    resulting = store.observe_application_runtime_channel(application_id).snapshot
    assert resulting.selected_edition == initial.selected_edition
    assert resulting.placements_revision == initial.placements_revision + 2

    def remove_installation_during_read(service, *args, **kwargs):
        source = observe(service, *args, **kwargs)
        store.save_installation(replace(installation, revision=2, status="removed"), expected_revision=1)
        return source

    monkeypatch.setattr(ApplicationCBSService, "observe_lifecycle_sources", remove_installation_during_read)
    mixed = summary()
    assert mixed.status == "unavailable" and mixed.reason_code == "cbs_summary_changed_during_read"
    assert mixed.records == ()


def test_published_application_change_snapshot_query_is_the_actual_supported_profile(reader):
    from adaos.services.applications.registry_read import application_registry_read_profile

    profile = application_registry_read_profile()
    first = reader.provider.query(profile["changes"]["snapshot_query"], actor=reader.actor, scope=reader.scope,
                                  read=RegistryReadConstraint())
    assert first.status == "ready" and first.next_cursor is None and first.cut is not None
    assert first.cut.collection_ref == profile["changes"]["collection_ref"]
    batch = reader.provider.changes(after=first.cut, actor=reader.actor, scope=reader.scope, limit=10)
    assert batch.status == "ready"


def test_development_cbs_reads_revisioned_project_and_reverse_capability_through_local_sdk(catalog, tmp_path, monkeypatch):
    from pathlib import Path

    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator

    from adaos.apps.api import server as api_server
    from adaos.sdk.developer import compositions
    from adaos.services import runtime_executor
    from adaos.services.applications import registry_development_cbs
    from adaos.services.applications.registry_read import DEVELOPMENT_CBS_TOOL
    from test_application_registry_projection import _project, _rebuild, _write_project

    _mcp_fixture(catalog, monkeypatch)
    store, projection, _ = catalog
    installed = store.list_installations()
    projects = tmp_path / "projects"
    monkeypatch.setattr(compositions, "_root_parent", lambda: projects)
    monkeypatch.setattr(compositions, "_registry_projection", lambda: projection)
    alpha = _project("alpha")
    capability = "capability:metrics.manage"
    alpha["compatibility"] = {"required_contracts": [f"{capability}@^1.0.0"]}
    beta = _project("beta") | {"compatibility": alpha["compatibility"]}
    unrelated = _project("other")
    for project in (alpha, beta, unrelated):
        _write_project(projects, project)

    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(api_server, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="publisher")))
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", mcp_service.invoke_tool)

    async def dispatch(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch)
    context = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="builder")))
    monkeypatch.setattr(sdk, "require_ctx", lambda *_args: context)
    capabilities = []
    monkeypatch.setattr(sdk, "require_skill_capability", lambda _ctx, capability: capabilities.append(capability))
    client = TestClient(api_server.app)

    def call_http(tool_id, *, arguments, capability_profile="BuilderDeveloper", actor="skill:builder", **options):
        response = client.post("/api/admin/root_mcp/call", headers={"X-AdaOS-Token": "fixture-local-token"}, json={
            "tool_id": tool_id, "arguments": dict(arguments), "capability_profile": capability_profile, "actor": actor,
            "scope": options.get("scope", {}),
        })
        assert response.status_code == 200, response.text
        assert response.headers["Cache-Control"] == "no-store"
        body = response.json()
        Draft202012Validator(mcp_service.get_tool_contract(tool_id).output_schema).validate(body["response"])
        return body

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", call_http)
    assert sdk.list_development_cbs_requirements(project_id="alpha")["error"]["code"] == "application_registry_unavailable"
    assert not projection.prepare_development_cbs(projects)
    assert _rebuild(projection, projects)["status"] == "completed"
    # Emulate an accepted DEV projection written before the CBS profile existed.
    with projection._connect() as con:
        con.execute("DELETE FROM projection_meta WHERE key=?", (registry_development_cbs.DEVELOPMENT_CBS_PROFILE_KEY,))
        con.execute("DROP TABLE development_cbs_requirement")
        con.execute("DROP TABLE development_cbs_project")
        con.execute("DROP TABLE development_cbs_capability_cut")
    assert sdk.list_development_cbs_requirements(capability_ref=capability)["error"]["code"] == "application_registry_unavailable"
    remaining = iter((False, False, True))
    assert not projection.prepare_development_cbs(projects, cancelled=lambda: next(remaining))
    with closing(projection._open_snapshot_reader()) as con:
        assert con.execute("SELECT 1 FROM sqlite_schema WHERE name='development_cbs_project'").fetchone() is None
    with monkeypatch.context() as migration:
        migration.setattr(Path, "read_bytes", lambda *_args: pytest.fail("CBS migration reopened an accepted source"))
        assert projection.prepare_development_cbs(projects)
    read_bytes = Path.read_bytes

    def read_addressed_source(path):
        if path.name == "project.yaml" and path.parent.name != "alpha":
            pytest.fail("addressed DEV read opened an unrelated Project")
        return read_bytes(path)

    with monkeypatch.context() as checks:
        checks.setattr(Path, "read_bytes", read_addressed_source)
        checks.setattr(registry_development_cbs, "compile_project_cbs",
                       lambda *_args: pytest.fail("registry read compiled a DEV source"))
        forward = sdk.list_development_cbs_requirements(project_id="alpha")["result"]
        reverse = sdk.list_development_cbs_requirements(capability_ref=capability, limit=1)["result"]
    declared, = [item for item in forward["requirements"] if item["capability_ref"] == capability]
    assert declared == reverse["requirements"][0]
    assert declared["project_id"] == "alpha" and declared["contract_range"] == "^1.0.0"
    assert capabilities == ["applications.develop"] * 4 and reverse["page"]["has_more"]
    cursor = reverse["page"]["next_cursor"]

    unrelated["catalog"]["title"] = "Updated unrelated project"
    _write_project(projects, unrelated)
    assert _rebuild(projection, projects)["status"] == "completed"
    continuation = sdk.list_development_cbs_requirements(capability_ref=capability, limit=1, cursor=cursor)["result"]
    assert continuation["page"]["cut"] == reverse["page"]["cut"]
    assert [item["project_id"] for item in continuation["requirements"]] == ["beta"]

    changed = alpha | {"compatibility": {"required_contracts": [f"{capability}@^2.0.0"]}}
    _write_project(projects, changed)
    assert sdk.list_development_cbs_requirements(project_id="alpha")["error"]["code"] == "application_registry_unavailable"
    assert sdk.list_development_cbs_requirements(capability_ref=capability, limit=1)["result"] == reverse

    projection.refresh_development_manifest(projects / "alpha" / "project.yaml", parser=compositions._parse_project,
                                            schema_bytes=compositions._schema_path().read_bytes())
    old = sdk.list_development_cbs_requirements(project_id="alpha", source_digest=declared["source_digest"])
    assert old["error"]["code"] == "registry_resync_required"
    assert sdk.list_development_cbs_requirements(capability_ref=capability, limit=1, cursor=cursor)["error"]["code"] == "registry_resync_required"
    current = sdk.list_development_cbs_requirements(capability_ref=capability, limit=1)["result"]["requirements"][0]
    assert current["contract_range"] == "^2.0.0" and current["requirement_digest"] != declared["requirement_digest"]
    assert current["source_digest"] != declared["source_digest"]
    projection.remove_development_project("alpha")
    remaining = sdk.list_development_cbs_requirements(capability_ref=capability)["result"]["requirements"]
    assert [item["project_id"] for item in remaining] == ["beta"]
    assert store.list_installations() == installed

    remote = mcp_service.invoke_tool(
        DEVELOPMENT_CBS_TOOL, arguments={"capability_ref": capability}, actor="owner:fixture", auth_method="owner_token",
        auth_context={"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture", "capabilities": ["*"]},
        scope={"subnet_id": "publisher"},
    ).to_dict()
    assert remote["error"]["code"] == "forbidden"
    wrong_scope = call_http(DEVELOPMENT_CBS_TOOL, arguments={"capability_ref": capability},
                            scope={"subnet_id": "foreign"})["response"]
    assert wrong_scope["error"]["code"] == "forbidden"
    ordinary = client.post("/api/admin/root_mcp/call", headers={"X-AdaOS-Token": "fixture-local-token"}, json={
        "tool_id": DEVELOPMENT_CBS_TOOL, "arguments": {"capability_ref": capability},
        "capability_profile": "ApplicationsCatalogReader", "actor": "skill:registry_reader",
    })
    assert ordinary.status_code == 403


def test_verified_ingress_only_binds_the_matching_registry_owner(monkeypatch):
    from adaos.services.root_mcp.policy import RootMcpPolicyDecision

    monkeypatch.setattr(sdk, "_local_subnet_ref", lambda: "subnet:publisher")
    application = mcp_service.get_tool_contract("applications.list")
    subnet = mcp_service.get_tool_contract("subnet.nodes.list")
    auth = {"actor": "bearer:root", "method": "bearer", "verified": True,
            "capabilities": ["applications.read", "subnet.nodes.read"]}
    def ingress(contract, arguments):
        return verified_registry_ingress(
            contract, RootMcpPolicyDecision(True), actor="bearer:root",
            auth_method="bearer", arguments=arguments, scope={"subnet_id": "publisher"}, auth_context=auth,
        )

    with ingress(application, {"view": "summary"}):
        assert current_application_registry_reader() is not None
        assert current_subnet_node_registry_reader() is None
    with ingress(subnet, {}):
        assert current_application_registry_reader() is None
    for contract, arguments in (
        (application, {"view": "full"}),
        (replace(application, required_capability="subnet.nodes.read"), {"view": "summary"}),
        (replace(application, metadata={**application.metadata, "registry_provider": "subnet_nodes"}), {"view": "summary"}),
        (replace(subnet, required_capability="applications.read"), {}),
    ):
        with ingress(contract, arguments):
            assert current_application_registry_reader() is None
            assert current_subnet_node_registry_reader() is None
    assert current_application_registry_reader() is None


def test_current_scoped_cursor_and_resource_revision_are_distinct(reader):
    r = reader
    first = page(r)
    assert first.status == "ready" and first.next_cursor and first.cut
    assert first.records[0].resource_ref == "application:alpha"
    assert first.records[0].revision == 1
    assert first.cut.authority_ref == "subnet:publisher"
    assert first.cut.collection_ref == "applications:catalog"
    assert len(r.calls) == 2  # before and after the owner read
    next_page = page(r, cursor=first.next_cursor)
    assert next_page.status == "ready" and next_page.cut == first.cut
    assert next_page.records[0].resource_ref != first.records[0].resource_ref
    same = r.provider.query({"limit": 1}, actor=r.actor, scope=r.scope,
                            read=RegistryReadConstraint("at_least", first.cut))
    assert same.status == "ready" and same.cut == first.cut
    # Exact current-cut reads do not imply retained historical payloads.
    exact = r.provider.query({"limit": 1}, actor=r.actor, scope=r.scope,
                             read=RegistryReadConstraint("exact", first.cut))
    assert exact.status == "ready" and exact.cut == first.cut
    assert r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=10).status == "unsupported"


def test_cursor_resyncs_after_owner_commit_or_different_query(reader):
    r = reader
    first = page(r)
    assert page(r, cursor="c" * (MAX_REGISTRY_CURSOR_LENGTH + 1)).status == "invalid"
    assert page(r, cursor=first.next_cursor, query="alpha").status == "resync_required"
    assert page(r, cursor="invalid-cursor").status == "resync_required"
    assert page(r, cursor=first.next_cursor, offset=1).status == "invalid"
    app = r.store.get_application("alpha")
    r.store.save_application(replace(app, revision=2), expected_revision=1)
    result = page(r, cursor=first.next_cursor)
    assert result.status == "resync_required" and not result.records and result.next_cursor is None
    result = r.provider.query({"limit": 1}, actor=r.actor, scope=r.scope,
                              read=RegistryReadConstraint("at_least", first.cut))
    assert result.status == "ready" and result.records[0].revision == 2
    assert result.cut != first.cut
    result = r.provider.query({"limit": 1}, actor=r.actor, scope=r.scope,
                              read=RegistryReadConstraint("exact", first.cut))
    assert result.status == "resync_required" and not result.records


def test_policy_is_checked_before_and_after_current_read(reader, monkeypatch):
    r = reader
    first = page(r)
    r.policy["revision"] = "visibility-2"
    assert page(r, cursor=first.next_cursor).status == "resync_required"
    other = ActorContext(SubjectRef("external", "other-reader"))
    with monkeypatch.context() as patch:
        patch.setattr(r.provider, "read_page", lambda **_: pytest.fail("denied read touched source"))
        denied = r.provider.query({"limit": 1}, actor=other, scope=r.scope, read=RegistryReadConstraint())
        assert denied.status == "denied" and not denied.records
        denied = r.provider.query({"limit": 1}, actor=r.actor, scope=ScopeRef("subnet", "other"), read=RegistryReadConstraint())
        assert denied.status == "denied"
    original = r.provider.read_page
    def revoke(**kwargs):
        result = original(**kwargs)
        r.policy["allowed"] = False
        return result
    monkeypatch.setattr(r.provider, "read_page", revoke)
    denied = page(r)
    assert denied.status == "denied" and not denied.records and denied.cut is None


def test_exact_application_get_is_addressed_and_current_pending_is_not_empty(reader, monkeypatch):
    r = reader
    app = r.store.get_application("beta")
    r.projection.navigation.begin_definition("beta", replace(app, revision=2))
    monkeypatch.setattr(r.store, "list_applications", lambda: pytest.fail("exact lookup scanned definitions"))
    found = r.provider.get("application:alpha", actor=r.actor, scope=r.scope, read=RegistryReadConstraint())
    assert found.status == "ready" and [x.resource_ref for x in found.records] == ["application:alpha"]
    exact_found = r.provider.get(
        "application:alpha", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint("exact", found.cut),
    )
    assert exact_found.status == "ready" and exact_found.cut == found.cut
    assert r.provider.get("application:beta", actor=r.actor, scope=r.scope, read=RegistryReadConstraint()).status == "unavailable"
    assert page(r).status == "unavailable"
    r.projection.navigation.recover_pending(r.store, older_than_seconds=0)
    assert r.provider.get("application:absent", actor=r.actor, scope=r.scope, read=RegistryReadConstraint()).status == "not_found"
    assert page(r, query="no matching fixture").status == "ready"
    assert not page(r, query="no matching fixture").records
    ready(r.projection, 0)
    assert page(r).status == "unavailable"


def test_addressed_get_preserves_application_and_legacy_project_resource_identity(reader, monkeypatch):
    r = reader
    monkeypatch.setattr(r.store, "list_applications", lambda: pytest.fail("addressed lookup scanned definitions"))
    listed = r.provider.query(
        {"include_projects": True, "limit": 100}, actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    )
    assert listed.status == "ready"
    assert "project:legacy_a" in [record.resource_ref for record in listed.records]

    application_ref = r.provider.get(
        "application:legacy_a", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    )
    assert application_ref.status == "not_found"
    assert not application_ref.records

    project_ref = r.provider.get(
        "project:legacy_a", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    )
    assert project_ref.status == "ready"
    assert [record.resource_ref for record in project_ref.records] == ["project:legacy_a"]

    claimed_project_ref = r.provider.get(
        "project:alpha", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    )
    assert claimed_project_ref.status == "not_found"


def test_cursor_does_not_survive_a_new_projection_epoch(reader):
    r = reader
    first = page(r)
    r.projection.start_epoch(runtime_instance_id="new-fixture-runtime")
    r.projection.navigation.rebuild(r.store)
    result = page(r, cursor=first.next_cursor)
    assert result.status == "resync_required" and not result.records
    at_least = r.provider.query(
        {"limit": 1}, actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint("at_least", first.cut),
    )
    assert at_least.status == "resync_required" and not at_least.records
    exact = r.provider.query(
        {"limit": 1}, actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint("exact", first.cut),
    )
    assert exact.status == "resync_required" and not exact.records


def aggregate_page(r, *, read=RegistryReadConstraint(), **request):
    return r.provider.query({"aggregate_only": True, "include_projects": True, "limit": 10, **request},
                            actor=r.actor, scope=r.scope, read=read)


def test_aggregate_snapshot_uses_signed_keyset_and_never_deep_offset(reader, monkeypatch):
    r = reader
    read_page = r.provider.read_page
    calls = []

    def observe(**request):
        calls.append((request["offset"], request["after_application_id"]))
        return read_page(**request)

    monkeypatch.setattr(r.provider, "read_page", observe)
    cursor, cut, found = None, None, []
    for position in range(4):
        result = aggregate_page(r, limit=1, cursor=cursor)
        assert result.status == "ready" and result.position == position
        if cut is None:
            cut = result.cut
        assert result.cut == cut
        found.append(result.records[0].resource_ref)
        cursor = result.next_cursor
    assert cursor is None
    assert found == ["application:alpha", "application:beta", "application:managed", "application:trial_app"]
    assert calls == [(0, None), (0, "alpha"), (0, "beta"), (0, "managed")]
    assert aggregate_page(r, offset=1).status == "invalid"


@pytest.mark.parametrize(("profile", "expected"), [
    ("installed_only", "application:trial_app"),
    ("catalog_only", "application:beta"),
])
def test_filtered_snapshot_continues_across_commits_outside_its_membership(reader, profile, expected):
    if profile == "catalog_only":
        beta = reader.store.get_application("beta")
        stable = reader.store.get_installation("beta").installed_release_digest
        reader.store.set_channel("beta", "stable", stable, expected_release_digest=None)
        reader.store.save_application(replace(beta, visibility="public", revision=2), expected_revision=1)

    filters = {profile: True}
    first = aggregate_page(reader, limit=1, **filters)
    assert first.status == "ready" and first.next_cursor

    private = reader.store.get_application("managed")
    reader.store.save_application(replace(private, revision=2), expected_revision=1)
    continued = aggregate_page(reader, limit=1, cursor=first.next_cursor, **filters)
    assert continued.status == "ready" and continued.cut == first.cut
    assert [item.resource_ref for item in continued.records] == [expected]
    empty = reader.provider.changes(after=continued.cut, actor=reader.actor, scope=reader.scope, limit=1)
    assert empty.status == "ready" and not empty.changes and empty.next_cut != continued.cut

    alpha = reader.store.get_application("alpha")
    reader.store.save_application(replace(alpha, revision=2, display={"title": "Alpha updated"}), expected_revision=1)
    changed = aggregate_page(reader, limit=1, cursor=first.next_cursor, **filters)
    assert changed.status == "resync_required" and not changed.records


def test_committed_aggregate_changes_are_ordered_bounded_and_resume_from_exact_cut(reader):
    r = reader
    first = aggregate_page(r)
    assert first.status == "ready" and first.cut.collection_ref == "applications:aggregate_catalog"
    exact = aggregate_page(r, read=RegistryReadConstraint("exact", first.cut))
    assert exact.status == "ready" and exact.cut == first.cut
    assert all(record.resource_ref.startswith("application:") for record in first.records)
    app = r.store.get_application("alpha")
    r.store.save_application(replace(app, revision=2), expected_revision=1)
    created = application("new_aggregate", "new_screen")
    r.store.save_application(created, expected_revision=0)
    r.store.delete_unpublished_application(created.application_id, expected_revision=1)
    changes = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=1)
    assert changes.status == "ready" and changes.has_more
    assert [(item.resource_ref, item.kind, item.revision) for item in changes.changes] == [("application:alpha", "upsert", 2)]
    final = r.provider.changes(after=changes.next_cut, actor=r.actor, scope=r.scope, limit=10)
    assert final.status == "ready" and not final.has_more
    assert [(item.resource_ref, item.kind) for item in final.changes] == [
        ("application:new_aggregate", "upsert"), ("application:new_aggregate", "remove"),
    ]
    assert len({item.event_ref for item in (*changes.changes, *final.changes)}) == 3
    empty = r.provider.changes(after=final.next_cut, actor=r.actor, scope=r.scope, limit=10)
    assert empty.status == "ready" and not empty.changes and empty.next_cut == final.next_cut
    current = aggregate_page(r, read=RegistryReadConstraint("at_least", first.cut))
    assert current.status == "ready" and current.cut == final.next_cut
    stale_exact = aggregate_page(r, read=RegistryReadConstraint("exact", first.cut))
    assert stale_exact.status == "resync_required" and not stale_exact.records


def test_installed_aggregate_changes_remove_uninstalled_apps_and_keep_local_beta_members(reader, monkeypatch):
    r = reader
    installed = aggregate_page(r, installed_only=True)
    all_apps = aggregate_page(r)
    assert installed.status == "ready" and installed.cut.collection_ref == "applications:installed_aggregate_catalog"
    assert {record.resource_ref for record in installed.records} == {"application:alpha", "application:trial_app"}
    assert {record.resource_ref for record in all_apps.records} == {
        "application:alpha", "application:beta", "application:managed", "application:trial_app",
    }
    assert aggregate_page(r, installed_only=True, read=RegistryReadConstraint("exact", all_apps.cut)).status == "resync_required"
    assert r.provider.changes(after=replace(all_apps.cut, collection_ref=installed.cut.collection_ref),
                              actor=r.actor, scope=r.scope, limit=1).status == "resync_required"

    beta = r.store.get_application("beta")
    for _ in range(5):
        beta = r.store.save_application(replace(beta, revision=beta.revision + 1), expected_revision=beta.revision)
    alpha_installation = r.store.get_installation("alpha")
    r.store.save_installation(replace(alpha_installation, status="removed", revision=2), expected_revision=1)
    managed = r.store.get_application("managed")
    r.store.save_application(replace(managed, revision=2), expected_revision=1)
    beta_installation = r.store.get_installation("beta")
    r.store.save_installation(replace(beta_installation, status="active", revision=2), expected_revision=1)

    def changes(cut):
        return r.provider.changes(after=cut, actor=r.actor, scope=r.scope, limit=1)

    with monkeypatch.context() as patch:
        patch.setattr(r.provider, "read_page", lambda **_: pytest.fail("incremental changes hydrated a snapshot"))
        first = changes(installed.cut)
        assert first.status == "ready" and first.has_more and first.next_cut != installed.cut
        assert [(row.resource_ref, row.kind) for row in first.changes] == [("application:alpha", "remove")]
        second = changes(first.next_cut)
        assert [(row.resource_ref, row.kind) for row in second.changes] == [("application:beta", "upsert")]
        assert not second.has_more
    current = aggregate_page(r, installed_only=True, read=RegistryReadConstraint("at_least", installed.cut))
    assert current.cut == second.next_cut
    assert {record.resource_ref for record in current.records} == {"application:beta", "application:trial_app"}
    assert "application:alpha" in {record.resource_ref for record in aggregate_page(r).records}
    r.policy["revision"] = "new-visibility"
    hidden = changes(current.cut)
    assert hidden.status == "resync_required" and not hidden.changes


def test_public_aggregate_changes_follow_confirmed_catalog_membership(reader, monkeypatch):
    r = reader
    snapshot = aggregate_page(r, catalog_only=True)
    complete = aggregate_page(r)
    assert snapshot.status == "ready" and snapshot.cut.collection_ref == "applications:public_aggregate_catalog"
    assert [row.resource_ref for row in snapshot.records] == ["application:alpha"]
    assert aggregate_page(r, catalog_only=True, installed_only=True).status == "unsupported"
    assert aggregate_page(r, catalog_only=True, read=RegistryReadConstraint("exact", complete.cut)).status == "resync_required"
    other_cut = replace(complete.cut, collection_ref=snapshot.cut.collection_ref)
    assert r.provider.changes(after=other_cut, actor=r.actor, scope=r.scope, limit=1).status == "resync_required"

    beta = r.store.get_application("beta")
    release_digest = r.store.get_installation("beta").installed_release_digest
    r.store.set_channel("beta", "stable", release_digest, expected_release_digest=None)
    r.store.save_application(replace(beta, visibility="public", revision=2), expected_revision=1)
    alpha = r.store.get_application("alpha")
    r.store.save_application(replace(alpha, visibility="private", revision=2), expected_revision=1)

    def changes(cut):
        return r.provider.changes(after=cut, actor=r.actor, scope=r.scope, limit=1)

    with monkeypatch.context() as patch:
        patch.setattr(r.provider, "read_page", lambda **_: pytest.fail("incremental changes hydrated a snapshot"))
        joined = changes(snapshot.cut)
        assert joined.status == "ready" and joined.has_more and joined.next_cut != snapshot.cut
        assert [(row.resource_ref, row.kind, row.revision) for row in joined.changes] == [
            ("application:beta", "upsert", 2),
        ]
        left = changes(joined.next_cut)
        assert not left.has_more
        assert [(row.resource_ref, row.kind, row.revision) for row in left.changes] == [
            ("application:alpha", "remove", 2),
        ]
    current = aggregate_page(r, catalog_only=True, read=RegistryReadConstraint("at_least", snapshot.cut))
    assert current.cut == left.next_cut
    assert [row.resource_ref for row in current.records] == ["application:beta"]
    assert "application:alpha" in {row.resource_ref for row in aggregate_page(r).records}
    r.policy["revision"] = "new-visibility"
    refused = changes(current.cut)
    assert refused.status == "resync_required" and not refused.changes and refused.next_cut is None


@pytest.mark.parametrize(("membership_filter", "membership_table"), [
    ("installed_only", "application_catalog_installed_membership"),
    ("catalog_only", "application_catalog_public_membership"),
])
@pytest.mark.parametrize("missing_table", (False, True), ids=("missing-row", "missing-table"))
def test_change_gap_after_old_writer_requires_resync_only_for_that_profile(
    reader, membership_filter, membership_table, missing_table,
):
    import sqlite3

    r = reader
    scoped = aggregate_page(r, **{membership_filter: True})
    complete = aggregate_page(r)
    managed = r.store.get_application("managed")
    r.store.save_application(replace(managed, revision=2), expected_revision=1)
    unrelated_sequence = r.projection.navigation.diagnostics()["change_sequence"]
    alpha = r.store.get_application("alpha")
    r.store.save_application(replace(alpha, revision=2), expected_revision=1)
    # An older writer preserves the aggregate event and has no scoped membership witness.
    with sqlite3.connect(r.projection.db_path) as con:
        if missing_table:
            con.execute(f"DROP TABLE {membership_table}")
        else:
            con.execute(f"DELETE FROM {membership_table} WHERE sequence=?", (unrelated_sequence,))
    missing = r.provider.changes(after=scoped.cut, actor=r.actor, scope=r.scope, limit=4)
    assert missing.status == "resync_required" and not missing.changes and missing.next_cut is None
    aggregate = r.provider.changes(after=complete.cut, actor=r.actor, scope=r.scope, limit=4)
    assert [(row.resource_ref, row.kind) for row in aggregate.changes] == [
        ("application:managed", "upsert"), ("application:alpha", "upsert"),
    ]

    fresh = aggregate_page(r, **{membership_filter: True})
    assert r.provider.changes(after=fresh.cut, actor=r.actor, scope=r.scope, limit=4).status == "ready"
    r.store.save_application(replace(alpha, revision=3), expected_revision=2)
    restored = r.provider.changes(after=fresh.cut, actor=r.actor, scope=r.scope, limit=4)
    assert [(row.resource_ref, row.revision) for row in restored.changes] == [("application:alpha", 3)]


def test_installed_catalog_fences_pending_membership_and_edits_to_its_members(reader, monkeypatch):
    r = reader
    installed = aggregate_page(r, limit=1, installed_only=True)
    complete = aggregate_page(r)
    assert installed.status == "ready" and installed.next_cursor

    navigation = r.projection.navigation
    outside = r.store.get_application("beta")
    with monkeypatch.context() as pending_write:
        pending_write.setattr(type(navigation), "finish_definition", lambda *_args, **_kwargs: False)
        r.store.save_application(replace(outside, revision=2), expected_revision=1)
    assert r.store.get_application(outside.application_id).revision == 2
    assert aggregate_page(r).status == "unavailable"
    assert r.provider.changes(after=complete.cut, actor=r.actor, scope=r.scope, limit=4).status == "unavailable"
    continued = aggregate_page(r, limit=1, installed_only=True, cursor=installed.next_cursor,
                               read=RegistryReadConstraint("exact", installed.cut))
    assert continued.status == "ready" and continued.cut == installed.cut
    assert [record.resource_ref for record in continued.records] == ["application:trial_app"]

    def changes():
        return r.provider.changes(after=installed.cut, actor=r.actor, scope=r.scope, limit=4)

    while_pending = changes()
    assert while_pending.status == "ready" and not while_pending.changes and while_pending.next_cut == installed.cut
    navigation.begin_channels("trial_app")
    assert aggregate_page(r, installed_only=True).status == "unavailable"
    assert changes().status == "unavailable"
    assert navigation.recover_pending(r.store, older_than_seconds=0)["recovered"] == 2

    outside_installation = r.store.get_installation(outside.application_id)
    navigation.begin_installation(replace(outside_installation, status="active", revision=2))
    assert aggregate_page(r, installed_only=True).status == "unavailable"
    assert changes().status == "unavailable"
    assert navigation.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    recovered = changes()
    assert recovered.status == "ready" and not recovered.changes and recovered.next_cut != installed.cut


def test_change_obligation_before_effect_does_not_emit_a_false_event(reader):
    r = reader
    first = aggregate_page(r)
    value = r.store.get_application("alpha")
    r.projection.navigation.begin_definition("alpha", replace(value, revision=2))
    pending = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=4)
    assert pending.status == "unavailable" and not pending.changes and pending.next_cut is None
    assert r.projection.navigation.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    empty = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=4)
    assert empty.status == "ready" and not empty.changes and empty.next_cut == first.cut


def test_change_and_projection_apply_share_one_commit_after_owner_effect(reader, monkeypatch):
    from adaos.services import application_launcher_events
    from adaos.services.applications import registry_changes
    from test_application_registry_operations import operation

    r = reader
    first = aggregate_page(r)
    notifications = []

    def observe_commit(_state_dir, views):
        committed = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=4)
        notifications.append((views, committed.status, [item.revision for item in committed.changes]))

    monkeypatch.setattr(application_launcher_events, "publish_application_catalog_changed", observe_commit)
    value = r.store.get_application("alpha")
    with monkeypatch.context() as patch:
        patch.setattr(registry_changes, "append_catalog_change",
                      lambda *_: (_ for _ in ()).throw(RuntimeError("fixture interrupted projection append")))
        assert r.store.save_application(replace(value, revision=2), expected_revision=1).revision == 2
    assert r.store.get_application("alpha").revision == 2
    assert notifications == []
    assert r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=4).status == "unavailable"
    assert r.projection.navigation.recover_pending(r.store, older_than_seconds=0)["recovered"] == 1
    batch = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=4)
    assert batch.status == "ready" and [(item.resource_ref, item.revision) for item in batch.changes] == [("application:alpha", 2)]
    assert notifications == [(('installed', 'marketplace'), 'ready', [2])]
    # Operation status is a different owner observation, not catalog
    # membership invalidation or a second acceptance effect.
    r.store.put_operation(operation("fixture-operation", app_id="alpha", day=1))
    empty = r.provider.changes(after=batch.next_cut, actor=r.actor, scope=r.scope, limit=4)
    assert empty.status == "ready" and not empty.changes and empty.next_cut == batch.next_cut
    assert len(notifications) == 1


def test_change_retention_epoch_and_policy_require_resync_without_leaking_events(reader, monkeypatch):
    from adaos.services.applications import registry_changes

    r = reader
    first = aggregate_page(r)
    monkeypatch.setattr(registry_changes, "CHANGE_RETENTION", 2)
    for revision in range(2, 5):
        value = r.store.get_application("alpha")
        r.store.save_application(replace(value, revision=revision), expected_revision=revision - 1)
    expired = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=10)
    assert expired.status == "resync_required" and not expired.changes and expired.next_cut is None
    current = aggregate_page(r)
    r.policy["revision"] = "visibility-changed"
    assert r.provider.changes(after=current.cut, actor=r.actor, scope=r.scope, limit=10).status == "resync_required"
    r.policy["allowed"] = False
    assert r.provider.changes(after=current.cut, actor=r.actor, scope=r.scope, limit=10).status == "denied"
    r.policy["allowed"] = True
    latest = aggregate_page(r)
    r.projection.navigation.rebuild(r.store)
    assert r.provider.changes(after=latest.cut, actor=r.actor, scope=r.scope, limit=10).status == "resync_required"
    assert aggregate_page(r, query="alpha").status == "unsupported"


def _mcp_fixture(catalog, monkeypatch):
    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    monkeypatch.setattr(mcp_service, "append_audit_event", lambda *_: None)
    monkeypatch.setattr(sdk, "list_applications", lambda **_: pytest.fail("verified current MCP read used legacy adapter"))


def test_real_mcp_dispatch_uses_verified_provider_and_refuses_wrong_scope(catalog, monkeypatch):
    _mcp_fixture(catalog, monkeypatch)
    auth = {"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture"}
    kwargs = {"actor": "owner:fixture", "auth_method": "owner_token", "auth_context": auth,
              "arguments": {"view": "summary", "limit": 1}}
    assert current_application_registry_reader() is None
    allowed = mcp_service.invoke_tool("applications.list", scope={"subnet_id": "publisher"}, **kwargs)
    assert allowed.ok, allowed.to_dict()
    assert allowed.result["applications"][0]["application"]["application_id"] == "alpha"
    assert allowed.result["page"]["has_more"]
    assert current_application_registry_reader() is None
    denied = mcp_service.invoke_tool("applications.list", scope={"subnet_id": "other"}, **kwargs)
    assert not denied.ok and denied.error.code == "forbidden"
    assert not denied.result


def test_mcp_native_current_cursor_preserves_scope_cut_and_requires_resync(catalog, monkeypatch):
    store, projection, _ = catalog
    _mcp_fixture(catalog, monkeypatch)
    def call(cursor, owner="fixture"):
        actor = f"owner:{owner}"
        return mcp_service.invoke_tool("applications.list", actor=actor, auth_method="owner_token",
            auth_context={"method": "owner_token", "actor": actor, "owner_id": owner},
            scope={"subnet_id": "publisher"}, arguments={"limit": 1, "cursor": cursor})
    first = call("")
    assert first.ok, first.to_dict()
    page1 = first.result["page"]
    assert page1["offset"] == 0 and page1["consistency"] == "current" and page1["next_cursor"]
    second = call(page1["next_cursor"])
    assert second.ok, second.to_dict()
    assert second.result["page"]["offset"] == 1
    assert second.result["page"]["cut"] == page1["cut"]
    assert second.result["applications"][0]["application"]["application_id"] != "alpha"
    different_actor = call(page1["next_cursor"], owner="other-reader")
    assert not different_actor.ok and different_actor.error.code == "registry_resync_required"
    app = store.get_application("alpha")
    store.save_application(replace(app, revision=2), expected_revision=1)
    changed = call(page1["next_cursor"])
    assert not changed.ok and changed.error.code == "registry_resync_required" and not changed.result


def test_mcp_list_and_show_apply_explicit_read_constraints(catalog, monkeypatch):
    store, projection, _ = catalog
    _mcp_fixture(catalog, monkeypatch)
    auth = {"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture"}

    def call(tool, arguments):
        return mcp_service.invoke_tool(
            tool,
            actor=auth["actor"],
            auth_method=auth["method"],
            auth_context=auth,
            scope={"subnet_id": "publisher"},
            arguments=arguments,
        )

    first_list = call("applications.list", {"limit": 1, "read": {"mode": "current"}})
    assert first_list.ok, first_list.to_dict()
    list_cut = first_list.result["page"]["cut"]
    assert first_list.result["page"]["read_mode"] == "current"
    alpha = store.get_application("alpha")
    store.save_application(replace(alpha, revision=2), expected_revision=1)

    newer_list = call("applications.list", {
        "limit": 1,
        "read": {"mode": "at_least", "cut": list_cut},
    })
    assert newer_list.ok, newer_list.to_dict()
    assert newer_list.result["applications"][0]["application"]["revision"] == 2
    assert newer_list.result["page"]["read_mode"] == "at_least"
    assert newer_list.result["page"]["cut"] != list_cut
    stale_list = call("applications.list", {
        "limit": 1,
        "read": {"mode": "exact", "cut": list_cut},
    })
    assert not stale_list.ok and stale_list.error.code == "registry_resync_required"

    first_show = call("applications.show", {
        "application_id": "beta",
        "view": "summary",
        "read": {"mode": "current"},
    })
    assert first_show.ok, first_show.to_dict()
    show_cut = first_show.result["registry"]["cut"]
    assert first_show.result["registry"]["read_mode"] == "current"
    alpha = store.get_application("alpha")
    store.save_application(replace(alpha, revision=3), expected_revision=2)
    unchanged_show = call("applications.show", {
        "application_id": "beta",
        "view": "summary",
        "read": {"mode": "exact", "cut": show_cut},
    })
    assert unchanged_show.ok, unchanged_show.to_dict()
    assert unchanged_show.result["registry"]["cut"] == show_cut
    beta = store.get_application("beta")
    store.save_application(replace(beta, revision=2), expected_revision=1)
    newer_show = call("applications.show", {
        "application_id": "beta",
        "view": "summary",
        "read": {"mode": "at_least", "cut": show_cut},
    })
    assert newer_show.ok, newer_show.to_dict()
    assert newer_show.result["registry"]["resource_revision"] == 2
    assert newer_show.result["registry"]["read_mode"] == "at_least"
    stale_show = call("applications.show", {
        "application_id": "beta",
        "view": "summary",
        "read": {"mode": "exact", "cut": show_cut},
    })
    assert not stale_show.ok and stale_show.error.code == "registry_resync_required"
    projection.navigation.rebuild(store)
    rebuilt_show = call("applications.show", {
        "application_id": "beta",
        "view": "summary",
        "read": {"mode": "exact", "cut": newer_show.result["registry"]["cut"]},
    })
    assert not rebuilt_show.ok and rebuilt_show.error.code == "registry_resync_required"


@pytest.mark.parametrize(("membership_filter", "collection"), [
    (None, "applications:aggregate_catalog"),
    ("installed_only", "applications:installed_aggregate_catalog"),
    ("catalog_only", "applications:public_aggregate_catalog"),
])
def test_mcp_native_change_tool_consumes_the_same_authorized_aggregate_cut(catalog, monkeypatch, membership_filter, collection):
    store, projection, _ = catalog
    _mcp_fixture(catalog, monkeypatch)
    auth = {"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture"}
    def call(tool, arguments):
        return mcp_service.invoke_tool(tool, actor=auth["actor"], auth_method=auth["method"],
            auth_context=auth, scope={"subnet_id": "publisher"}, arguments=arguments)
    filters = {membership_filter: True} if membership_filter is not None else {}
    snapshot = call("applications.list", {"cursor": "", "aggregate_only": True, "include_projects": True,
                                          "limit": 100, **filters})
    assert snapshot.ok, snapshot.to_dict()
    cut = snapshot.result["page"]["cut"]
    assert cut["collection_ref"] == collection
    assert not snapshot.result["page"]["has_more"]
    if membership_filter == "installed_only":
        installation = store.get_installation("alpha")
        store.save_installation(replace(installation, status="removed", revision=2), expected_revision=1)
        expected = ("application:alpha", "remove", 1)
    elif membership_filter == "catalog_only":
        digest = store.get_channels("alpha")["channels"]["stable"]
        store.set_channel("alpha", "stable", None, expected_release_digest=digest)
        expected = ("application:alpha", "remove", 1)
    else:
        app = store.get_application("alpha")
        store.save_application(replace(app, revision=2), expected_revision=1)
        expected = ("application:alpha", "upsert", 2)
    batch = call("applications.changes", {"after": cut, "limit": 10})
    assert batch.ok, batch.to_dict()
    assert [(row["resource_ref"], row["kind"], row["revision"]) for row in batch.result["changes"]] == [expected]
    assert not batch.result["has_more"]
    empty = call("applications.changes", {"after": batch.result["next_cut"], "limit": 10})
    assert empty.ok and empty.result["changes"] == []
    projection.navigation.rebuild(store)
    stale = call("applications.changes", {"after": batch.result["next_cut"], "limit": 10})
    assert not stale.ok and stale.error.code == "registry_resync_required"


def test_mcp_and_sdk_exact_summary_get_use_addressed_current_aggregate(catalog, monkeypatch):
    store, projection, _ = catalog
    _mcp_fixture(catalog, monkeypatch)
    auth = {"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture"}
    beta = store.get_application("beta")
    projection.navigation.begin_definition("beta", replace(beta, revision=2))
    monkeypatch.setattr(store, "list_applications", lambda: pytest.fail("summary get scanned definitions"))

    def call(identity, **options):
        return mcp_service.invoke_tool("applications.show", actor=auth["actor"], auth_method=auth["method"],
            auth_context=auth, scope={"subnet_id": "publisher"},
            arguments={"application_id": identity, "view": "summary", **options})

    result = call("alpha")
    assert result.ok, result.to_dict()
    assert result.result["application"]["view"] == "summary"
    assert result.result["registry"]["resource_ref"] == "application:alpha"
    assert result.result["registry"]["resource_revision"] == 1
    assert result.result["application"] == sdk.get_application("alpha", view="summary")
    pending = call("beta")
    assert not pending.ok and pending.error.code == "application_registry_unavailable" and not pending.result
    explicit_webspace = call("alpha", webspace_id="desktop")
    assert not explicit_webspace.ok and explicit_webspace.error.code == "registry_read_unsupported"


def test_sdk_registry_reads_cross_authenticated_local_root_ingress(catalog, monkeypatch):
    store, _, _ = catalog
    _mcp_fixture(catalog, monkeypatch)
    actor = "skill:mail_reader"
    auth = {
        "method": "root_token",
        "actor": actor,
        "local_control_authenticated": True,
        "capabilities": ["applications.read"],
        "capability_profile": "ApplicationsCatalogReader",
        "grant_source": "local_capability_profile",
        "allowed_target_ids": ["hub:publisher"],
        "subnet_id": "publisher",
    }
    context = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="mail_reader"))
    )
    capability_checks = []
    calls = []
    monkeypatch.setattr(sdk, "require_ctx", lambda *_args: context)
    monkeypatch.setattr(
        sdk,
        "require_skill_capability",
        lambda _ctx, capability: capability_checks.append(capability),
    )

    def local_bridge(tool_id, *, arguments, capability_profile, actor, **_kwargs):
        assert capability_profile == "ApplicationsCatalogReader"
        calls.append((tool_id, dict(arguments), actor))
        response = mcp_service.invoke_tool(
            tool_id,
            actor=actor,
            auth_method="root_token",
            auth_context=dict(auth),
            scope={"subnet_id": "publisher", "target_id": "hub:publisher"},
            arguments=dict(arguments),
        )
        return {"ok": response.ok, "response": response.to_dict()}

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", local_bridge)

    page = sdk.read_application_catalog_page(limit=1)

    assert page["ok"] is True
    assert page["result"]["applications"][0]["application"]["application_id"] == "alpha"
    cut = page["result"]["page"]["cut"]
    assert page["result"]["page"]["read_mode"] == "current"
    assert calls[0][0] == "applications.list"
    assert calls[0][2] == actor

    alpha = store.get_application("alpha")
    store.save_application(replace(alpha, revision=2), expected_revision=1)
    stale = sdk.read_application_catalog_entry(
        "alpha", read={"mode": "exact", "cut": cut}
    )
    assert stale["ok"] is False
    assert stale["error"]["code"] == "registry_resync_required"
    assert calls[1][0] == "applications.show"

    auth["capabilities"] = ["applications.plan"]
    denied = sdk.read_application_catalog_page(limit=1)
    assert denied["ok"] is False
    assert denied["error"]["code"] == "forbidden"
    assert capability_checks == ["applications.read"] * 3

    auth["capabilities"] = ["applications.read"]
    auth["local_control_authenticated"] = False
    unverified = mcp_service.invoke_tool(
        "applications.list",
        actor=actor,
        auth_method="root_token",
        auth_context=dict(auth),
        scope={"subnet_id": "publisher"},
        arguments={"view": "summary", "read": {"mode": "current"}, "limit": 1},
    )
    assert unverified.ok is False
    assert unverified.error.code == "registry_read_unsupported"
    assert not unverified.result


@pytest.mark.parametrize(("membership_filter", "collection"), [
    (None, "applications:aggregate_catalog"),
    ("installed_only", "applications:installed_aggregate_catalog"),
    ("catalog_only", "applications:public_aggregate_catalog"),
])
def test_sdk_application_read_crosses_local_http_and_root_dispatcher(
    catalog, monkeypatch, membership_filter, collection,
):
    from fastapi.testclient import TestClient

    from adaos.apps.api import server as api_server
    from adaos.services import runtime_executor

    store, projection, _ = catalog
    _mcp_fixture(catalog, monkeypatch)
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(
        api_server,
        "get_ctx",
        lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="publisher")),
    )
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", mcp_service.invoke_tool)

    async def dispatch_interactively(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch_interactively)
    context = SimpleNamespace(
        skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="mail_reader"))
    )
    monkeypatch.setattr(sdk, "require_ctx", lambda *_args: context)
    monkeypatch.setattr(sdk, "require_skill_capability", lambda *_args: None)

    client = TestClient(api_server.app)
    requests = []

    def local_http_bridge(
        tool_id, *, arguments, capability_profile, actor, **_kwargs
    ):
        requests.append((tool_id, capability_profile, actor))
        response = client.post(
            "/api/admin/root_mcp/call",
            headers={"X-AdaOS-Token": "fixture-local-token"},
            json={
                "tool_id": tool_id,
                "arguments": dict(arguments),
                "capability_profile": capability_profile,
                "actor": actor,
            },
        )
        assert response.status_code == 200, response.text
        return response.json()

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", local_http_bridge)

    page = sdk.read_application_catalog_page(limit=1)

    assert page["ok"] is True
    assert page["result"]["applications"][0]["application"]["application_id"] == "alpha"
    cut = page["result"]["page"]["cut"]
    assert requests == [
        ("applications.list", "ApplicationsCatalogReader", "skill:mail_reader")
    ]

    installed_only = membership_filter == "installed_only"
    catalog_only = membership_filter == "catalog_only"
    snapshot = sdk.read_application_catalog_change_snapshot(limit=1, installed_only=installed_only, catalog_only=catalog_only)
    assert snapshot["ok"] is True
    snapshot_cut = snapshot["result"]["page"]["cut"]
    assert snapshot_cut["collection_ref"] == collection
    assert requests[1] == (
        "applications.list",
        "ApplicationsCatalogReader",
        "skill:mail_reader",
    )
    snapshot_ids = [
        item["application"]["application_id"]
        for item in snapshot["result"]["applications"]
    ]
    if installed_only:
        outside = store.get_application("beta")
        projection.navigation.begin_definition(outside.application_id, replace(outside, revision=2))
    while snapshot["result"]["page"]["has_more"]:
        next_cursor = snapshot["result"]["page"]["next_cursor"]
        assert next_cursor
        snapshot = sdk.read_application_catalog_change_snapshot(
            limit=1,
            cursor=next_cursor,
            read={"mode": "exact", "cut": snapshot_cut},
            installed_only=installed_only,
            catalog_only=catalog_only,
        )
        assert snapshot["ok"] is True
        assert snapshot["result"]["page"]["cut"] == snapshot_cut
        snapshot_ids.extend(
            item["application"]["application_id"]
            for item in snapshot["result"]["applications"]
        )
    expected_ids = {
        None: ["alpha", "beta", "managed", "trial_app"],
        "installed_only": ["alpha", "trial_app"],
        "catalog_only": ["alpha"],
    }[membership_filter]
    assert snapshot_ids == expected_ids

    if membership_filter is not None:
        managed = store.get_application("managed")
        for _ in range(3):
            managed = store.save_application(
                replace(managed, revision=managed.revision + 1), expected_revision=managed.revision,
            )
    if installed_only:
        installation = store.get_installation("alpha")
        store.save_installation(replace(installation, status="removed", revision=2), expected_revision=1)
        expected_change = ("application:alpha", "remove", 1)
    elif catalog_only:
        digest = store.get_channels("alpha")["channels"]["stable"]
        store.set_channel("alpha", "stable", None, expected_release_digest=digest)
        expected_change = ("application:alpha", "remove", 1)
    else:
        alpha = store.get_application("alpha")
        store.save_application(replace(alpha, revision=2), expected_revision=1)
        expected_change = ("application:alpha", "upsert", 2)
    changes = sdk.read_application_catalog_changes(snapshot_cut, limit=1)
    assert changes["ok"] is True
    assert [
        (item["resource_ref"], item["kind"], item["revision"])
        for item in changes["result"]["changes"]
    ] == [expected_change]
    assert changes["result"]["has_more"] is False
    assert requests[-1] == (
        "applications.changes",
        "ApplicationsCatalogReader",
        "skill:mail_reader",
    )

    stale = sdk.read_application_catalog_entry(
        "alpha", read={"mode": "exact", "cut": cut}
    )

    assert stale["ok"] is False
    assert stale["error"]["code"] == "registry_resync_required"
    assert requests[-1] == (
        "applications.show",
        "ApplicationsCatalogReader",
        "skill:mail_reader",
    )


def test_federated_release_read_uses_authenticated_mcp_and_sdk(catalog, tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator

    from adaos.apps.api import server as api_server
    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services import runtime_executor
    from adaos.services.root_mcp.applications_plane import contracts
    from test_application_trusted_metadata import (
        NOW, _authority, _component_disclosure, _permission_disclosure, _records, _target, _target_with_confirmed_stable,
    )

    store, projection, _ = catalog
    original_applications = store.list_applications()
    original_installations = store.list_installations()
    _mcp_fixture(catalog, monkeypatch)
    authority = _authority(tmp_path, publisher_ref="subnet:publisher")
    root = authority.signers["root"].key_id
    application, release = _records()
    now = datetime.now(timezone.utc)
    private = dict(_target(authority), application_id="private_foreign", visibility="private")
    disclosure = _permission_disclosure()
    components = _component_disclosure()
    public = _target_with_confirmed_stable(authority) | {
        "permission_profile_summary": disclosure, "component_summary": components,
    }
    projection.federation.import_catalog(root, authority.publish((public, private), now=now), now=now)

    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(api_server, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="publisher")))
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", mcp_service.invoke_tool)

    async def dispatch(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch)
    context = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="mail_reader")),
                              paths=SimpleNamespace(workspace_dir=lambda: tmp_path))
    monkeypatch.setattr(sdk, "require_ctx", lambda *_args: context)
    capabilities = []
    monkeypatch.setattr(sdk, "require_skill_capability", lambda _ctx, capability: capabilities.append(capability))
    client = TestClient(api_server.app)
    tool_id = "applications.observe_federated_release"
    arguments = {"application_id": application.application_id, "release_digest": release.release_digest,
                 "metadata_root_key_id": root}

    def call_http(tool_id, *, arguments, capability_profile, actor, **_kwargs):
        response = client.post("/api/admin/root_mcp/call", headers={"X-AdaOS-Token": "fixture-local-token"},
                               json={"tool_id": tool_id, "arguments": dict(arguments),
                                     "capability_profile": capability_profile, "actor": actor})
        assert response.status_code == 200
        return response.json()

    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", call_http)
    current = call_http(tool_id, arguments=arguments, capability_profile="ApplicationsCatalogReader",
                        actor="skill:mail_reader")
    assert current["response"]["ok"] is True
    contract = next(item for item in contracts() if item.id == tool_id)
    Draft202012Validator(contract.output_schema).validate(current["response"])
    result = current["response"]["result"]
    assert result["observation"]["release"] == {
        "application_id": application.application_id, "release_digest": release.release_digest,
        "publisher_ref": application.publisher_ref, "version": release.project_release.version,
        "declared_channels": ["stable"], "status": "active", "channel_pointers": [{
            "channel": "stable", "pointer_digest": canonical_payload_digest(public["channel_pointers"][0]),
            "published_at": NOW.isoformat(),
        }], "permission_profile_summary": disclosure, "component_summary": components,
    }
    cut = result["registry"]["cut"]
    observed = sdk.read_federated_application_release(
        application.application_id, release.release_digest, metadata_root_key_id=root,
        read={"mode": "exact", "cut": cut})
    assert observed["ok"] and observed["result"]["registry"]["cut"] == cut
    assert observed["result"]["observation"] == result["observation"]
    assert capabilities == ["applications.read"]
    assert store.list_installations() == original_installations
    assert store.list_applications() == original_applications

    cbs = call_http("applications.observe_cbs", arguments={"application_id": "alpha"},
                    capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader")["response"]
    assert cbs["ok"] and cbs["result"]["summary"]["stages"]["activation"]["status"] == "active"
    cbs_exact = sdk.read_application_cbs_summary("alpha", read={"mode": "exact", "cut": cbs["result"]["registry"]["cut"]})
    assert cbs_exact["ok"] and cbs_exact["result"]["summary"] == cbs["result"]["summary"]
    assert capabilities == ["applications.read", "applications.read"]

    missing = call_http(tool_id, arguments=arguments | {"application_id": "private_foreign"},
                        capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader")
    assert missing["response"]["error"]["code"] == "not_found"
    assert not missing["response"].get("result")
    expired_authority = _authority(tmp_path / "expired")
    expired_root = expired_authority.signers["root"].key_id
    projection.federation.import_catalog(
        expired_root, expired_authority.publish((_target(expired_authority),), now=NOW), now=NOW)
    expired = call_http(tool_id, arguments=arguments | {"metadata_root_key_id": expired_root},
                        capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader")
    assert expired["response"]["error"]["details"] == {
        "reason_code": "federated_release_expired", "read_status": "stale", "retryable": False,
    }
    assert not expired["response"].get("result")
    expired_absence = call_http(tool_id, arguments=arguments | {"metadata_root_key_id": expired_root,
                        "application_id": "uncatalogued_application"},
                        capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader")
    assert expired_absence["response"]["error"]["details"] == {
        "reason_code": "federated_catalog_expired", "read_status": "stale", "retryable": False,
    }

    updated = authority.publish((_target(authority, status="yanked"),), now=now)
    projection.federation.metadata_client(root).verify_catalog(updated, now=now)
    pending = call_http(tool_id, arguments=arguments, capability_profile="ApplicationsCatalogReader",
                        actor="skill:mail_reader")["response"]
    assert not pending["ok"] and pending["error"]["details"] == {
        "reason_code": "federated_catalog_projection_pending", "read_status": "unavailable", "retryable": True,
    }
    sdk_pending = sdk.read_federated_application_release(application.application_id, release.release_digest, metadata_root_key_id=root)
    assert sdk_pending["error"] == pending["error"]
    projection.federation.import_catalog(root, updated, now=now)
    changed = call_http(tool_id, arguments=arguments | {"read": {"mode": "exact", "cut": cut}},
                        capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader")
    assert changed["response"]["error"]["code"] == "registry_resync_required"
    latest = call_http(tool_id, arguments=arguments, capability_profile="ApplicationsCatalogReader",
                       actor="skill:mail_reader")
    assert latest["response"]["result"]["observation"]["release"]["status"] == "yanked"
    denied = client.post("/api/admin/root_mcp/call", headers={"X-AdaOS-Token": "invalid"},
                         json={"tool_id": tool_id, "arguments": arguments,
                               "capability_profile": "ApplicationsCatalogReader"})
    assert denied.status_code == 401


@pytest.mark.parametrize("operation_id", (None, "metric.inspect"))
def test_root_and_sdk_read_one_release_tool_through_the_verified_registry(catalog, tmp_path, monkeypatch, operation_id):
    from fastapi.testclient import TestClient
    from jsonschema import Draft202012Validator
    from adaos.apps.api import server as api_server
    from adaos.domain.artifact_release import canonical_payload_digest
    from adaos.services import runtime_executor
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
    from adaos.services.root_mcp.applications_plane import contracts
    from test_application_registry_navigation import release_with_tool, tool_package

    _mcp_fixture(catalog, monkeypatch)
    store, _, _ = catalog
    built = tool_package(tmp_path / "qualified_skill", operation_id=operation_id)
    ContentAddressedPackageStore(store.state_dir / "artifact_pipeline" / "packages").put(built.archive_bytes)
    sealed = store.put_release(release_with_tool(store.get_application("alpha"), built.ref))
    arguments = {"application_id": sealed.application_id, "release_digest": sealed.release_digest,
                 "component_ref": built.ref.key, "tool_name": "inspect"}
    tool_id = "applications.observe_tool_interface"
    auth = {"method": "owner_token", "actor": "owner:fixture", "owner_id": "fixture"}

    def invoke(tool=tool_id, *, args=arguments, scope="publisher", owner=auth):
        return mcp_service.invoke_tool(tool, actor=owner["actor"], auth_method=owner["method"], auth_context=owner,
                                       scope={"subnet_id": scope}, arguments=args).to_dict()

    current = invoke()
    assert current["ok"], current
    contract = next(item for item in contracts() if item.id == tool_id)
    Draft202012Validator(contract.output_schema).validate(current)
    observation = current["result"]["observation"]
    assert observation["package_digest"] == built.ref.digest
    assert observation["output_schema_digest"] == canonical_payload_digest({"type": "integer"})
    assert observation["read_only"] and "policy" not in observation and "input_schema" not in observation
    if operation_id:
        assert observation["logical_operation"]["operation_id"] == operation_id
        assert observation["logical_operation"]["capability_ref"] == "capability:metrics.manage"
        assert observation["logical_operation"]["binding_delivery_digest"] == built.binding_deliveries[0].digest
    else:
        assert "logical_operation" not in observation
    assert invoke(scope="another_subnet")["error"]["code"] == "forbidden"
    assert invoke(args=arguments | {"tool_name": "absent"})["error"]["code"] == "not_found"
    assert invoke(args=arguments | {"release_digest": "sha256:" + "b" * 64})["error"]["code"] == "not_found"

    sdk_scope = SimpleNamespace(skill_ctx=SimpleNamespace(get=lambda: SimpleNamespace(name="mail_reader")),
                                paths=SimpleNamespace(workspace_dir=lambda: tmp_path))
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-local-token")
    monkeypatch.setattr(api_server, "get_ctx", lambda: SimpleNamespace(config=SimpleNamespace(subnet_id="publisher")))
    monkeypatch.setattr(api_server, "invoke_root_mcp_tool", mcp_service.invoke_tool)

    async def dispatch(function, *args, **kwargs):
        return function(*args, **kwargs)

    monkeypatch.setattr(runtime_executor, "run_runtime_interactive", dispatch)
    client = TestClient(api_server.app)

    def call_http(tool, *, arguments, capability_profile, actor, **options):
        response = client.post("/api/admin/root_mcp/call", headers={"X-AdaOS-Token": "fixture-local-token"}, json={
            "tool_id": tool, "arguments": dict(arguments), "capability_profile": capability_profile, "actor": actor,
        })
        assert response.status_code == 200, response.text
        return response.json()

    http = call_http(tool_id, arguments=arguments, capability_profile="ApplicationsCatalogReader", actor="skill:mail_reader")
    assert http["ok"] and http["response"]["result"]["observation"] == observation
    cut = http["response"]["result"]["registry"]["cut"]
    assert cut != current["result"]["registry"]["cut"]
    monkeypatch.setattr(sdk, "require_ctx", lambda *args: sdk_scope)
    capabilities = []
    monkeypatch.setattr(sdk, "require_skill_capability", lambda _ctx, capability: capabilities.append(capability))
    monkeypatch.setattr(sdk_root_mcp, "call_local_root_mcp_tool", call_http)
    exact = sdk.read_application_tool_interface(**arguments, read={"mode": "exact", "cut": cut})
    assert exact["ok"] and exact["result"]["observation"] == observation
    assert exact["result"]["registry"]["cut"] == cut and capabilities == ["applications.read"]

    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    from adaos.services.root_mcp import tokens

    issued = {"token_id": "fixture-token", "status": "active", "capabilities": ["applications.read"],
              "expires_at": expires, "subnet_id": "publisher", "zone": "lo", "target_ids": []}
    monkeypatch.setattr(tokens, "get_access_token_record", lambda _: dict(issued))
    delegated = {"method": "mcp_access_token", "actor": "mcp_access_token:fixture-token", "verified": True,
                 "access_token_id": "fixture-token", "capabilities": ["applications.read"], "subnet_id": "publisher",
                 "zone": "lo", "grant_source": "issued_access_token"}
    original = sdk._get_application_tool_interface

    def revoke_during_read(address):
        result = original(address)
        issued["status"] = "revoked"
        return result

    monkeypatch.setattr(sdk, "_get_application_tool_interface", revoke_during_read)
    denied = invoke(owner=delegated)
    assert not denied["ok"] and denied["error"]["code"] == "forbidden" and not denied.get("result")
    assert issued["status"] == "revoked"


@pytest.mark.parametrize("tool_id,read_owner,arguments", [
    ("applications.list", "_indexed_summary_page", {"limit": 1}),
    ("applications.observe_cbs", "_get_application_cbs_summary", {"application_id": "alpha"}),
])
@pytest.mark.parametrize("source_pending", [False, True], ids=["ready", "pending"])
def test_issued_root_grant_revocation_during_hydration_does_not_return_records(catalog, tmp_path, monkeypatch,
                                                                             tool_id, read_owner, arguments, source_pending):
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.root_mcp import tokens

    _mcp_fixture(catalog, monkeypatch)
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    record = {"token_id": "fixture-token", "status": "active", "capabilities": ["applications.read"],
              "expires_at": expires, "subnet_id": "publisher", "zone": "lo", "target_ids": []}
    monkeypatch.setattr(tokens, "get_access_token_record", lambda _: dict(record))
    auth = {"method": "mcp_access_token", "actor": "mcp_access_token:fixture-token", "verified": True,
            "access_token_id": "fixture-token", "capabilities": ["applications.read"],
            "subnet_id": "publisher", "zone": "lo", "grant_source": "issued_access_token"}
    monkeypatch.setattr(sdk, "require_ctx", lambda *_: SimpleNamespace(paths=SimpleNamespace(workspace_dir=lambda: tmp_path)))
    original = getattr(sdk, read_owner)
    def revoke(*args, **kwargs):
        result = original(*args, **kwargs)
        record["status"] = "revoked"
        if source_pending:
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        return result
    monkeypatch.setattr(sdk, read_owner, revoke)
    response = mcp_service.invoke_tool(tool_id, actor=auth["actor"], auth_method=auth["method"],
        auth_context=auth, scope={"subnet_id": "publisher", "zone": "lo"}, arguments=arguments)
    assert not response.ok and response.error.code == "forbidden"
    assert not response.result
