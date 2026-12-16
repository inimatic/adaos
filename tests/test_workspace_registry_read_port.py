"""Filtered RegistryReadPort over the actual Workspace and access owners."""

from dataclasses import asdict
import json
import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from jsonschema import validate

from adaos.apps.api import node_api
from adaos.apps.api.desktop_access import require_desktop_caller
from adaos.domain.personalization_access import ActorContext, ScopeRef, SessionKey, SubjectRef
from adaos.ports.resource_registry import RegistryCursorCodec, RegistryReadConstraint
from adaos.services import personalization_runtime
from adaos.services.applications.trusted_metadata import MetadataSigner
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
from adaos.services.root_mcp import opaque_cursor
from adaos.services.root_mcp.registry_read_schema import registry_read_profile_schema
from adaos.services.workspaces import index, registry_read
from adaos.services.workspaces.relations import BUILDER_PROJECT_PREVIEW, WebspaceRelationshipRegistry


@pytest.fixture
def readers(tmp_path, monkeypatch):
    for room in ("visible-a1", "visible-a2", "visible-b", "hidden"):
        index.ensure_workspace(room)
    index.set_workspace_manifest("visible-a1", owner_scope="private-owner",
            profile_scope="private-profile", device_binding="private-device")
    WebspaceRelationshipRegistry().ensure("visible-a2", purpose=BUILDER_PROJECT_PREVIEW)
    index.ensure_workspace("visible-a2-dev")
    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    scope = ScopeRef("subnet", "fixture-subnet")
    owner = SubjectRef("user", "registry-owner")
    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / "access.json"), owner=owner)
    policy = DesktopAccessService(access, subnet_id=scope.id)
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda *_: access)
    monkeypatch.setattr(personalization_runtime, "current_user_id", lambda *_: owner.id)
    monkeypatch.setattr(personalization_runtime, "current_subnet_id", lambda *_: scope.id)
    monkeypatch.setattr(node_api, "load_config", lambda: SimpleNamespace(role="hub"))
    monkeypatch.setenv("ADAOS_TOKEN", "fixture-owner-token")
    codec = RegistryCursorCodec(opaque_cursor.encode_opaque_cursor, opaque_cursor.decode_opaque_cursor)
    principals = {"owner": DesktopPrincipal(owner)}
    tokens = {"owner": {"X-AdaOS-Token": "fixture-owner-token"}}
    grants = {}
    for label, rooms in (("a", ("visible-a1", "visible-a2")), ("b", ("visible-b",))):
        user = SubjectRef("user", "registry-user-" + label)
        session = "registry-session-" + label
        for room in rooms:
            grants[room] = policy.share(principals["owner"], room, user)["grant_id"]
        access.put_session(SessionKey(session_id=session, key_id="fixture", subject=user,
                                      expires_at=time.time() + 3600))
        principal = DesktopPrincipal(SubjectRef("session", session), session)
        principals[label] = principal
        tokens[label] = {"X-AdaOS-Desktop-Credential": policy.issue_credential(principal)["access_token"]}
    providers = {label: registry_read.WorkspaceRegistryReadProvider(
        principal=principal, scope=scope, policy=policy, cursor_codec=codec,
    ) for label, principal in principals.items()}
    return SimpleNamespace(policy=policy, access=access, principals=principals, grants=grants,
                           providers=providers, scope=scope, tokens=tokens)


def query(provider, *, limit=1, cursor=None, read=None):
    return provider.query({"limit": limit, "cursor": cursor}, actor=provider.actor, scope=provider.scope,
                          read=read or RegistryReadConstraint())


def get(provider, room, *, read=None):
    return provider.get("webspace:" + room, actor=provider.actor, scope=provider.scope,
                        read=read or RegistryReadConstraint())


def test_filtered_cut_and_cursor_are_visible_only_and_owner_read_is_addressed(readers, monkeypatch):
    a = readers.providers["a"]
    b = readers.providers["b"]
    hydrated = []
    original = index._row_from_db
    def observe(row, **kwargs):
        hydrated.append(row[0])
        # The stable view does not even select excluded owner values.
        assert row[1] == "" and tuple(row[7:11]) == (None, None, None, None)
        return original(row, **kwargs)
    def unexpected(*args, **kwargs):
        pytest.fail("passive registry entered the mutation owner")
    with monkeypatch.context() as guard:
        guard.setattr(index, "_row_from_db", observe)
        guard.setattr(index, "_ensure_schema", unexpected)
        first = query(a)
        assert first.status == "ready" and first.next_cursor
        assert [r.resource_ref for r in first.records] == ["webspace:visible-a1"]
        assert hydrated == ["visible-a1", "visible-a2"]
        assert asdict(first.records[0].value) == {
            "id": "visible-a1", "title": "visible-a1", "created_at": first.records[0].value.created_at,
            "kind": "workspace", "home_scenario": "web_desktop", "source_mode": "workspace",
        }
        assert first.records[0].revision.startswith("sha256:")
        hydrated.clear()
        assert get(a, "hidden") == get(a, "nonexistent")
        assert get(a, "hidden").status == "not_found" and not hydrated
        assert query(b, cursor=first.next_cursor).status == "resync_required"
        assert not hydrated
        second = query(a, cursor=first.next_cursor)
        assert second.cut == first.cut and second.position == 1
        assert [r.resource_ref for r in second.records] == ["webspace:visible-a2"] and not second.next_cursor
        assert hydrated == ["visible-a1", "visible-a2"]

    # A different subject's visible mutation and a hidden addition cannot
    # change A's exact visible descriptor continuation or cut.
    index.set_workspace_manifest("visible-b", display_name="Changed by B")
    index.ensure_workspace("hidden-new")
    assert query(a, read=RegistryReadConstraint("exact", first.cut)) == first
    assert query(a, cursor=first.next_cursor).cut == first.cut
    index.set_workspace_manifest("visible-a2", display_name="Changed visible")
    assert query(a, cursor=first.next_cursor).status == "resync_required"
    assert query(a, read=RegistryReadConstraint("exact", first.cut)).status == "resync_required"


def test_addressed_descriptor_cut_excludes_runtime_and_unrelated_visible_facts(readers):
    a = readers.providers["a"]
    first = get(a, "visible-a1")
    assert first.status == "ready" and first.cut
    index.set_workspace_current_scenario_overlay("visible-a1", "changed-runtime")
    index.set_workspace_manifest("visible-a2", display_name="Other visible title")
    assert get(a, "visible-a1", read=RegistryReadConstraint("exact", first.cut)) == first
    index.set_workspace_manifest("visible-a1", display_name="New title")
    assert get(a, "visible-a1", read=RegistryReadConstraint("exact", first.cut)).status == "resync_required"
    updated = get(a, "visible-a1")
    assert updated.records[0].value.title == "New title"
    assert updated.records[0].revision != first.records[0].revision
    assert updated.cut != first.cut


def test_revocation_during_native_read_discloses_no_stale_rows(readers, monkeypatch):
    a = readers.providers["a"]
    original = index.observe_catalog_descriptors
    def revoke(ids, **kwargs):
        observed = original(ids, **kwargs)
        readers.policy.revoke(readers.principals["owner"], "visible-a2", readers.grants["visible-a2"])
        return observed
    with monkeypatch.context() as guard:
        guard.setattr(index, "observe_catalog_descriptors", revoke)
        result = query(a)
    assert result.status == "resync_required" and result.reason_code == "registry_visibility_changed"
    assert not result.records and result.next_cursor is None and result.cut is None

    def revoke_target(ids, **kwargs):
        observed = original(ids, **kwargs)
        readers.policy.revoke(readers.principals["owner"], "visible-a1", readers.grants["visible-a1"])
        return observed
    with monkeypatch.context() as guard:
        guard.setattr(index, "observe_catalog_descriptors", revoke_target)
        result = get(a, "visible-a1")
    assert result.status == "not_found" and not result.records
    assert query(a).status == "ready" and query(a).records == ()


def test_profile_and_bounds_do_not_claim_ordered_or_retained_visibility(readers, monkeypatch):
    a = readers.providers["a"]
    owner = readers.providers["owner"]
    profile = registry_read.workspace_registry_read_profile()
    validate(profile, registry_read_profile_schema())
    assert profile["read_modes"] == ["current", "exact"] and profile["at_least"] == "unsupported"
    assert profile["visibility"] == "filtered_before_owner_read"
    assert profile["changes"]["supported"] is False and profile["entitlement"] is False
    first = query(a)
    assert first.cut
    assert query(a, read=RegistryReadConstraint("at_least", first.cut)).status == "unsupported"
    assert query(a, read=RegistryReadConstraint("last_known")).status == "unsupported"
    changes = a.changes(after=first.cut, actor=a.actor, scope=a.scope, limit=1)
    assert changes.status == "unsupported" and not changes.changes and changes.next_cut is None
    visible = query(owner, limit=100)
    assert "webspace:visible-a2-dev" in {r.resource_ref for r in visible.records}
    WebspaceRelationshipRegistry().remove_outgoing("visible-a2")
    assert get(owner, "visible-a2-dev").status == "not_found"
    with monkeypatch.context() as guard:
        guard.setattr(registry_read, "MAX_WORKSPACE_DESCRIPTOR_ADDRESSES", 1)
        result = query(a)
        assert result.status == "unavailable" and not result.records
        assert get(a, "visible-a1").status == "ready"
    def no_owner(*args, **kwargs):
        pytest.fail("unbound context reached owner")
    with monkeypatch.context() as guard:
        guard.setattr(index, "observe_catalog_descriptors", no_owner)
        assert a.query({}, actor=owner.actor, scope=a.scope, read=RegistryReadConstraint()).status == "denied"
        assert a.query({}, actor=a.actor, scope=ScopeRef("subnet", "other"),
                       read=RegistryReadConstraint()).status == "denied"
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError("fixture owner unavailable")
    monkeypatch.setattr(index, "observe_catalog_descriptors", unavailable)
    assert query(a).status == "unavailable"


def test_http_uses_verified_sessions_for_the_same_provider(readers):
    app = FastAPI()
    app.add_api_route("/api/node/yjs/workspace-registry", node_api.node_yjs_workspace_registry,
                      dependencies=[Depends(require_desktop_caller)])
    path = "/api/node/yjs/workspace-registry"
    with TestClient(app) as client:
        assert client.get(path).status_code == 401
        response = client.get(path, params={"limit": 1}, headers=readers.tokens["a"])
        assert response.headers["Cache-Control"] == "private, no-store"
        first = response.json()
        assert first["status"] == "ready" and first["next_cursor"]
        assert [r["resource_ref"] for r in first["records"]] == ["webspace:visible-a1"]
        validate(first["profile"], registry_read_profile_schema())
        assert client.get(path, params={"resource_ref": "webspace:hidden"}, headers=readers.tokens["a"]).json() == (
            client.get(path, params={"resource_ref": "webspace:absent"}, headers=readers.tokens["a"]).json()
        )
        foreign = client.get(path, params={"limit": 1, "cursor": first["next_cursor"]},
                             headers=readers.tokens["b"]).json()
        assert foreign["status"] == "resync_required" and not foreign["records"]
        exact = client.get(path, params={"limit": 1, "read": json.dumps({"mode": "exact", "cut": first["cut"]})},
                           headers=readers.tokens["a"]).json()
        assert exact["status"] == "ready" and exact["records"] == first["records"]
        readers.policy.revoke(readers.principals["owner"], "visible-a1", readers.grants["visible-a1"])
        assert client.get(path, params={"resource_ref": "webspace:visible-a1"},
                          headers=readers.tokens["a"]).json()["status"] == "not_found"
        readers.access.store.update_session(readers.principals["a"].session_id, {"expires_at": time.time() - 1})
        assert client.get(path, headers=readers.tokens["a"]).status_code == 403


def test_local_sdk_uses_same_current_descriptor_contract_without_inventing_ingress_authority(readers, monkeypatch):
    from adaos.sdk.web import webspace_registry_get, webspace_registry_query
    from adaos.services import node_config
    from adaos.services.policy import invocation
    from adaos.services.policy.caller import verified_caller

    monkeypatch.setattr(node_config, "load_config", lambda: SimpleNamespace(role="hub"))
    app = FastAPI()
    app.add_api_route("/api/node/yjs/workspace-registry", node_api.node_yjs_workspace_registry,
                      dependencies=[Depends(require_desktop_caller)])
    path = "/api/node/yjs/workspace-registry"
    principal = readers.principals["a"]

    with TestClient(app) as client:
        http = client.get(path, params={"limit": 1}, headers=readers.tokens["a"]).json()
        assert http["status"] == "ready" and http["next_cursor"]
        with verified_caller(principal.actor, readers.scope):
            sdk = webspace_registry_query(limit=1)
            assert sdk["status"] == "ready" and sdk["schema"] == http["schema"]
            assert sdk["cut"] == http["cut"] and sdk["records"] == http["records"]
            assert json.loads(json.dumps(sdk["profile"])) == http["profile"]
            exact = webspace_registry_query(limit=1, read={"mode": "exact", "cut": http["cut"]})
            assert exact["cut"] == http["cut"] and exact["records"] == http["records"]
            second = webspace_registry_query(limit=1, cursor=http["next_cursor"])
            assert second["status"] == "ready" and second["cut"] == http["cut"]
            sdk_cursor = sdk["next_cursor"]
            hidden = webspace_registry_get("webspace:hidden")
            assert hidden == webspace_registry_get("webspace:absent")
            assert hidden["status"] == "not_found" and hidden["records"] == []
            assert webspace_registry_get("webspace:visible-a1") == client.get(
                path, params={"resource_ref": "webspace:visible-a1"}, headers=readers.tokens["a"]).json()
            with pytest.raises(ValueError):
                webspace_registry_query(read=[])
        http_second = client.get(path, params={"limit": 1, "cursor": sdk_cursor},
                                 headers=readers.tokens["a"]).json()
        assert second["records"] == http_second["records"] and second["cut"] == http_second["cut"]
        with verified_caller(readers.principals["b"].actor, readers.scope):
            assert webspace_registry_query(limit=1, cursor=sdk_cursor)["status"] == "resync_required"

    with monkeypatch.context() as guard:
        guard.setattr(index, "observe_catalog_descriptors",
                      lambda *_a, **_kw: pytest.fail("unqualified identity reached Workspace owner"))
        assert webspace_registry_query()["status"] == "denied"
        for scope in (None, ScopeRef("webspace", "visible-a1"), ScopeRef("subnet", "other")):
            with verified_caller(principal.actor, scope):
                assert webspace_registry_query()["status"] == "denied"
                assert webspace_registry_get("webspace:visible-a1")["status"] == "denied"
        with verified_caller(SubjectRef("external", "root-mcp.fixture"), readers.scope):
            assert webspace_registry_query()["status"] == "denied"
        with verified_caller(principal.actor, readers.scope):
            guard.setattr(invocation, "current_envelope", lambda: object())
            assert webspace_registry_get("webspace:visible-a1")["status"] == "denied"

    with verified_caller(principal.actor, readers.scope):
        readers.policy.revoke(readers.principals["owner"], "visible-a1", readers.grants["visible-a1"])
        assert webspace_registry_get("webspace:visible-a1")["status"] == "not_found"
        readers.access.store.update_session(principal.session_id, {"expires_at": time.time() - 1})
        assert webspace_registry_query()["status"] == "denied"


def test_workspace_registry_sdk_contract_is_discoverable_and_bounded():
    from adaos.sdk.core.exporter import _public_facade_symbols

    symbols = {item["name"]: item for item in _public_facade_symbols("compact")}
    query_symbol = symbols["adaos.sdk.web.webspace_registry_query"]
    get_symbol = symbols["adaos.sdk.web.webspace_registry_get"]
    assert query_symbol["meta"]["boundedness"]["maximum_items"] == 100
    assert get_symbol["meta"]["boundedness"]["maximum_items"] == 1
    support = query_symbol["meta"]["runtime_support"]
    assert support["sdk_ingress"] == "verified_local_desktop_subnet"
    assert support["application_invocation_mapping"] == "unsupported"
    assert support["root_mcp_personalization_mapping"] == "unsupported"
    assert support["registry_read_profile"]["read_modes"] == ["current", "exact"]
