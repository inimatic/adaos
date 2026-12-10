from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.adapters.db.sqlite_store import SQLite
from adaos.domain.personalization_access import ActorContext, ScopeRef, SubjectRef
from adaos.ports.resource_registry import (
    MAX_REGISTRY_EVENT_REF_LENGTH,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_RESOURCE_REF_LENGTH,
    RegistryCursorCodec,
    RegistryPolicyObservation,
    RegistryReadConstraint,
)
from adaos.services.applications.trusted_metadata import MetadataSigner
from adaos.services.registry.subnet_node_registry_read import SubnetNodeRegistryReadProvider
from adaos.services.registry.subnet_repo import SubnetRepo
from adaos.services.root_mcp import opaque_cursor


class _FakePaths:
    def __init__(self, root: Path) -> None:
        self._root = root

    def state_dir(self) -> Path:
        return self._root


@pytest.fixture
def reader(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    signer = MetadataSigner.generate("root")
    monkeypatch.setattr(opaque_cursor, "_signer", lambda: signer)
    actor = ActorContext(SubjectRef("external", "subnet-reader"))
    scope = ScopeRef("subnet", "alpha")
    policy_state = {"allowed": True, "visibility": "alpha-owner-v1"}
    policy_calls: list[tuple[ActorContext, ScopeRef]] = []

    def authorize(requested_actor: ActorContext, requested_scope: ScopeRef) -> RegistryPolicyObservation:
        policy_calls.append((requested_actor, requested_scope))
        return RegistryPolicyObservation(
            policy_state["allowed"] and requested_actor == actor and requested_scope == scope,
            policy_state["visibility"] if policy_state["allowed"] else "",
        )

    repo = SubnetRepo(SQLite(_FakePaths(tmp_path)))
    provider = SubnetNodeRegistryReadProvider(
        repo=repo,
        subnet_id="alpha",
        authorize=authorize,
        cursor_codec=RegistryCursorCodec(
            opaque_cursor.encode_opaque_cursor,
            opaque_cursor.decode_opaque_cursor,
            opaque_cursor.decode_opaque_cursor_position,
        ),
    )
    return SimpleNamespace(
        repo=repo,
        provider=provider,
        actor=actor,
        scope=scope,
        policy_state=policy_state,
        policy_calls=policy_calls,
    )


def _node(node_id: str, subnet_id: str = "alpha", *, roles: list[str] | None = None) -> dict:
    return {
        "node_id": node_id,
        "subnet_id": subnet_id,
        "roles": roles or ["member"],
        "hostname": f"{node_id}.local",
        "base_url": f"http://{node_id}.local",
        "node_state": "ready",
        "last_seen": 10.0,
    }


def _page(reader, *, limit: int = 1, cursor: str | None = None, read=None):
    return reader.provider.query(
        {"limit": limit, **({"cursor": cursor} if cursor is not None else {})},
        actor=reader.actor,
        scope=reader.scope,
        read=read or RegistryReadConstraint(),
    )


def test_query_is_bounded_scoped_and_uses_cut_pinned_keyset_cursor(reader):
    r = reader
    r.repo.upsert_node(_node("member-a"))
    r.repo.upsert_node(_node("member-b", roles=["worker", "member"]))
    r.repo.upsert_node(_node("foreign-c", "beta"))

    first = _page(r)
    assert first.status == "ready" and first.cut and first.next_cursor
    assert first.cut.authority_ref == "subnet:alpha"
    assert first.cut.collection_ref == "subnet.nodes"
    assert [(item.resource_ref, item.revision) for item in first.records] == [
        ("subnet.node:member-a", 1),
    ]
    assert first.records[0].value == {
        "node_id": "member-a",
        "subnet_id": "alpha",
        "roles": ("member",),
        "hostname": "member-a.local",
    }
    assert "base_url" not in first.records[0].value
    assert "node_state" not in first.records[0].value

    second = _page(r, cursor=first.next_cursor)
    assert second.status == "ready" and second.cut == first.cut
    assert [item.resource_ref for item in second.records] == ["subnet.node:member-b"]
    assert second.next_cursor is None

    with r.repo.sql.connect(read_only=True) as con:
        plan = con.execute(
            "EXPLAIN QUERY PLAN SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
            "FROM subnet_nodes WHERE subnet_id=? AND node_id>? ORDER BY node_id LIMIT ?",
            ("alpha", "", 2),
        ).fetchall()
    assert any("idx_subnet_nodes_subnet_node_id" in str(row[3]) for row in plan)


def test_addressed_get_and_exact_at_least_cut_semantics(reader):
    r = reader
    r.repo.upsert_node(_node("member-a"))
    found = r.provider.get(
        "subnet.node:member-a", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    )
    assert found.status == "ready" and found.cut
    assert len(found.records) == 1 and found.records[0].revision == 1
    assert r.provider.get(
        "subnet.node:member-a", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint("exact", found.cut),
    ).status == "ready"
    assert r.provider.get(
        "subnet.node:foreign-b", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    ).status == "not_found"

    r.repo.upsert_node(_node("member-a", roles=["member", "worker"]))
    exact = r.provider.get(
        "subnet.node:member-a", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint("exact", found.cut),
    )
    assert exact.status == "resync_required" and not exact.records
    at_least = r.provider.get(
        "subnet.node:member-a", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint("at_least", found.cut),
    )
    assert at_least.status == "ready" and at_least.records[0].revision == 2
    assert at_least.cut != found.cut


def test_maximum_node_id_fits_common_resource_and_event_reference_bounds(reader):
    r = reader
    node_id = "n" * 300
    r.repo.upsert_node(_node(node_id))
    found = r.provider.get(
        f"subnet.node:{node_id}", actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    )
    assert found.status == "ready" and found.cut
    assert found.records[0].resource_ref == f"subnet.node:{node_id}"
    assert len(found.records[0].resource_ref) <= MAX_REGISTRY_RESOURCE_REF_LENGTH

    r.repo.upsert_node(_node(node_id, roles=["member", "worker"]))
    changes = r.provider.changes(after=found.cut, actor=r.actor, scope=r.scope, limit=1)
    assert changes.status == "ready" and len(changes.changes) == 1
    assert changes.changes[0].resource_ref == f"subnet.node:{node_id}"
    assert len(changes.changes[0].resource_ref) <= MAX_REGISTRY_RESOURCE_REF_LENGTH
    assert len(changes.changes[0].event_ref) <= MAX_REGISTRY_EVENT_REF_LENGTH


def test_query_cut_modes_and_continuation_resync_after_owner_change(reader):
    r = reader
    r.repo.upsert_node(_node("member-a"))
    r.repo.upsert_node(_node("member-b"))
    first = _page(r)
    assert first.status == "ready" and first.cut and first.next_cursor
    same = _page(r, read=RegistryReadConstraint("exact", first.cut))
    assert same.status == "ready" and same.cut == first.cut
    resized = _page(r, limit=2, read=RegistryReadConstraint("exact", first.cut))
    assert resized.status == "ready" and len(resized.records) == 2

    r.repo.upsert_node(_node("member-b", roles=["member", "worker"]))
    assert _page(r, cursor=first.next_cursor).status == "resync_required"
    exact = _page(r, read=RegistryReadConstraint("exact", first.cut))
    assert exact.status == "resync_required" and not exact.records
    newer = _page(r, read=RegistryReadConstraint("at_least", first.cut))
    assert newer.status == "ready" and newer.cut != first.cut


def test_policy_is_rechecked_and_wrong_scope_never_reaches_owner(reader, monkeypatch):
    r = reader
    r.repo.upsert_node(_node("member-a"))
    original_page = r.repo.node_registry_scoped_page

    def revoke_during_read(*args, **kwargs):
        result = original_page(*args, **kwargs)
        r.policy_state["allowed"] = False
        return result

    monkeypatch.setattr(r.repo, "node_registry_scoped_page", revoke_during_read)
    denied = _page(r)
    assert denied.status == "denied" and denied.cut is None and not denied.records

    r.policy_state["allowed"] = True
    other_scope = ScopeRef("subnet", "beta")
    monkeypatch.setattr(
        r.repo,
        "node_registry_scoped_page",
        lambda *args, **kwargs: pytest.fail("wrong scope reached subnet owner"),
    )
    denied = r.provider.query(
        {"limit": 1}, actor=r.actor, scope=other_scope,
        read=RegistryReadConstraint(),
    )
    assert denied.status == "denied" and not denied.records


def test_changes_rechecks_policy_before_exposing_delta(reader, monkeypatch):
    r = reader
    r.repo.upsert_node(_node("member-a"))
    first = _page(r)
    assert first.cut
    r.repo.upsert_node(_node("member-a", roles=["member", "worker"]))
    original_changes = r.repo.node_registry_scoped_changes

    def revoke_during_read(*args, **kwargs):
        result = original_changes(*args, **kwargs)
        r.policy_state["allowed"] = False
        return result

    monkeypatch.setattr(r.repo, "node_registry_scoped_changes", revoke_during_read)
    result = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=10)
    assert result.status == "denied" and result.changes == () and result.next_cut is None


def test_invalid_query_unknown_view_and_scope_local_ordered_changes(reader):
    r = reader
    r.repo.upsert_node(_node("member-a"))
    assert _page(r, limit=101).status == "invalid"
    assert _page(r, cursor="c" * (MAX_REGISTRY_CURSOR_LENGTH + 1)).status == "invalid"
    assert r.provider.query(
        {"limit": 1, "include_capacity": True}, actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    ).status == "unsupported"
    assert r.provider.query(
        {"limit": 1, "view": "runtime"}, actor=r.actor, scope=r.scope,
        read=RegistryReadConstraint(),
    ).status == "unsupported"
    r.repo.upsert_node(_node("member-b", "beta"))
    first = _page(r)
    assert first.cut
    # A Beta mutation must not advance or invalidate Alpha's collection cut.
    r.repo.upsert_node(_node("member-b", "beta", roles=["member", "worker"]))
    beta = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=10)
    assert beta.status == "ready" and not beta.changes and beta.next_cut == first.cut
    alpha_same_cut = _page(r, read=RegistryReadConstraint("exact", first.cut))
    assert alpha_same_cut.status == "ready" and alpha_same_cut.cut == first.cut

    r.repo.upsert_node(_node("member-a", roles=["member", "worker"]))
    r.repo.upsert_node(_node("member-c"))
    first_batch = r.provider.changes(after=first.cut, actor=r.actor, scope=r.scope, limit=1)
    assert first_batch.status == "ready" and first_batch.has_more and first_batch.next_cut
    assert [(item.resource_ref, item.kind, item.revision) for item in first_batch.changes] == [
        ("subnet.node:member-a", "upsert", 2),
    ]
    second_batch = r.provider.changes(
        after=first_batch.next_cut, actor=r.actor, scope=r.scope, limit=10,
    )
    assert second_batch.status == "ready" and not second_batch.has_more
    assert [(item.resource_ref, item.kind, item.revision) for item in second_batch.changes] == [
        ("subnet.node:member-c", "upsert", 1),
    ]
    assert len({item.event_ref for item in (*first_batch.changes, *second_batch.changes)}) == 2

    r.repo.upsert_node(_node("member-a", "beta", roles=["member", "worker"]))
    removed = r.provider.changes(
        after=second_batch.next_cut, actor=r.actor, scope=r.scope, limit=10,
    )
    assert removed.status == "ready"
    assert [(item.resource_ref, item.kind, item.revision) for item in removed.changes] == [
        ("subnet.node:member-a", "remove", 2),
    ]
