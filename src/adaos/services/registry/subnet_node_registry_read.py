"""Bounded internal RegistryReadPort adapter for stable subnet.node metadata.

This provider deliberately excludes capacity, liveness, endpoint and runtime
observations. Its policy delegate must come from a trusted Core ingress; this
module does not turn caller-supplied actor or scope values into authority.
Its change profile uses the owner's subnet-local event sequence; it does not
include capacity, liveness or runtime observations.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping
import hashlib
import re
import sqlite3
from typing import Any

from adaos.domain.personalization_access import ActorContext, ScopeRef
from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_CURSOR_LENGTH,
    MAX_REGISTRY_PAGE_ITEMS,
    DEFAULT_REGISTRY_PAGE_ITEMS,
    RegistryChange,
    RegistryChangeBatch,
    RegistryCursorCodec,
    RegistryCut,
    RegistryPage,
    RegistryPolicyObservation,
    RegistryReadConstraint,
    RegistryRecord,
    describe_current_registry_profile,
)
from adaos.services.registry.subnet_repo import SubnetRepo


_COLLECTION = "subnet.nodes"
_CUT_NAMESPACE = "subnet.node.registry.cut.v1"
_PAGE_NAMESPACE = "subnet.node.registry.page.v1"
_FIELD_MASK = "stable-directory-descriptor"
_MAX_LIMIT = MAX_REGISTRY_PAGE_ITEMS
_MAX_CURSOR_LENGTH = MAX_REGISTRY_CURSOR_LENGTH
_NODE_ID = re.compile(r"^[^\x00]{1,300}$")


def subnet_node_registry_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="subnet_nodes", resource_kind="subnet.node", capability="subnet.nodes.read",
        collection=_COLLECTION, change_collection=_COLLECTION,
        snapshot_query={"cursor": ""},
        explicit_subnet_scope=True,
        cut_binding="same_authority_collection_actor_visibility",
        covers=("node_id", "subnet_id", "roles", "hostname"),
        excludes=("liveness", "capacity", "endpoints", "runtime_observations"),
    )


class SubnetNodeRegistryReadProvider:
    """Serve current, cut-pinned node descriptors from the existing SubnetRepo.

    ``exact`` is supported only while the requested owner cut is still current;
    older retained payloads are not stored. ``at_least`` accepts a later
    sequence in the same owner epoch. Epoch changes are incomparable and
    require resynchronization. Continuation uses signed owner-pinned keyset
    cursors, and every result is reauthorized after reading.
    """

    def __init__(
        self,
        *,
        repo: SubnetRepo,
        subnet_id: str,
        authorize: Callable[[ActorContext, ScopeRef], RegistryPolicyObservation],
        cursor_codec: RegistryCursorCodec,
    ) -> None:
        normalized_subnet = str(subnet_id or "").strip().removeprefix("subnet:")
        if not normalized_subnet or not callable(authorize):
            raise ValueError("subnet registry owner and policy delegate are required")
        if not isinstance(repo, SubnetRepo):
            raise ValueError("subnet registry requires the SubnetRepo owner")
        if not isinstance(cursor_codec, RegistryCursorCodec) or not callable(cursor_codec.decode_position):
            raise ValueError("subnet registry requires a signed keyset cursor codec")
        self.repo = repo
        self.subnet_id = normalized_subnet
        self.authority_ref = f"subnet:{normalized_subnet}"
        self.scope = ScopeRef("subnet", normalized_subnet)
        self.authorize = authorize
        self.cursor_codec = cursor_codec

    @staticmethod
    def _failure(status: str, reason: str) -> RegistryPage:
        return RegistryPage(status=status, reason_code=reason)

    def _policy(self, actor: ActorContext, scope: ScopeRef) -> RegistryPolicyObservation:
        if not isinstance(actor, ActorContext) or scope != self.scope:
            return RegistryPolicyObservation(False)
        try:
            decision = self.authorize(actor, scope)
        except (OSError, RuntimeError, ValueError, TypeError):
            return RegistryPolicyObservation(False)
        if (
            not isinstance(decision, RegistryPolicyObservation)
            or not decision.allowed
            or not decision.visibility_ref.strip()
        ):
            return RegistryPolicyObservation(False)
        return decision

    @staticmethod
    def _normalize_query(request: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(request, Mapping) or set(request) - {"limit", "cursor", "view"}:
            raise ValueError("unsupported_registry_query_field")
        if request.get("view", "summary") != "summary":
            raise ValueError("unsupported_registry_view")
        limit = request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS)
        if type(limit) is not int or not 1 <= limit <= _MAX_LIMIT:
            raise ValueError("invalid_registry_page")
        cursor = request.get("cursor")
        if cursor is not None and (
            not isinstance(cursor, str) or not cursor.strip() or len(cursor) > _MAX_CURSOR_LENGTH
        ):
            raise ValueError("invalid_registry_cursor")
        return {"view": "summary", "limit": limit, "cursor": cursor}

    def _binding(
        self,
        *,
        actor: ActorContext,
        scope: ScopeRef,
        visibility_ref: str,
        query: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "profile": _COLLECTION,
            "query": dict(query),
            "actor": actor.to_dict(),
            "scope": scope.to_dict(),
            "visibility": visibility_ref,
            "authority": self.authority_ref,
        }

    def _collection_binding(
        self,
        *,
        actor: ActorContext,
        scope: ScopeRef,
        visibility_ref: str,
    ) -> dict[str, Any]:
        return self._binding(
            actor=actor,
            scope=scope,
            visibility_ref=visibility_ref,
            query={"view": "stable-descriptor"},
        )

    def _cut(self, *, sequence: int, epoch_id: str, binding: Mapping[str, Any]) -> RegistryCut:
        token = self.cursor_codec.encode(
            namespace=_CUT_NAMESPACE,
            offset=sequence,
            query=binding,
            field_mask=_FIELD_MASK,
            content_digest=epoch_id,
        )
        return RegistryCut(self.authority_ref, _COLLECTION, token)

    def _decode_cut(
        self,
        cut: RegistryCut,
        *,
        binding: Mapping[str, Any],
        epoch_id: str,
    ) -> int:
        if (cut.authority_ref, cut.collection_ref) != (self.authority_ref, _COLLECTION):
            raise ValueError("registry_cut_mismatch")
        return self.cursor_codec.decode(
            cut.token,
            namespace=_CUT_NAMESPACE,
            query=binding,
            field_mask=_FIELD_MASK,
            content_digest=epoch_id,
        )

    @staticmethod
    def _valid_node_id(value: Any) -> bool:
        return (
            isinstance(value, str)
            and bool(value.strip())
            and bool(_NODE_ID.fullmatch(value))
        )

    @classmethod
    def _anchor(cls, node_id: str) -> str:
        if not cls._valid_node_id(node_id):
            raise ValueError("invalid_registry_anchor")
        return node_id

    @classmethod
    def _read_anchor(cls, anchor: str) -> str:
        if not cls._valid_node_id(anchor):
            raise ValueError("invalid_registry_anchor")
        return anchor

    def _record(self, value: Mapping[str, Any]) -> RegistryRecord[dict[str, Any]]:
        node_id = str(value.get("node_id") or "")
        if not self._valid_node_id(node_id):
            raise ValueError("invalid_node_registry_identity")
        revision = value.get("resource_revision")
        if type(revision) is not int or revision < 1:
            raise ValueError("invalid_node_registry_revision")
        roles = tuple(sorted(set(str(role) for role in value.get("roles", ()))))
        descriptor = {
            "node_id": node_id,
            "subnet_id": str(value.get("subnet_id") or ""),
            "roles": roles,
            "hostname": str(value.get("hostname") or "").strip() or None,
        }
        if descriptor["subnet_id"] != self.subnet_id:
            raise ValueError("invalid_node_registry_scope")
        return RegistryRecord(f"subnet.node:{node_id}", revision, descriptor)

    def _finish_read(
        self,
        *,
        actor: ActorContext,
        scope: ScopeRef,
        initial_policy: RegistryPolicyObservation,
        result: RegistryPage,
    ) -> RegistryPage:
        current_policy = self._policy(actor, scope)
        if not current_policy.allowed:
            return self._failure("denied", "registry_access_denied")
        if current_policy.visibility_ref != initial_policy.visibility_ref:
            return self._failure("resync_required", "registry_visibility_changed")
        return result

    def query(
        self,
        request: Mapping[str, Any],
        *,
        actor: ActorContext,
        scope: ScopeRef,
        read: RegistryReadConstraint,
    ) -> RegistryPage[dict[str, Any]]:
        policy = self._policy(actor, scope)
        if not policy.allowed:
            return self._failure("denied", "registry_access_denied")
        if read.mode == "last_known":
            return self._failure("unsupported", "registry_retained_snapshot_unavailable")
        try:
            options = self._normalize_query(request)
        except ValueError as exc:
            reason = str(exc)
            status = "unsupported" if reason.startswith("unsupported_") else "invalid"
            return self._failure(status, reason)

        limit = options["limit"]
        cursor = options["cursor"]
        query_binding = {"view": options["view"], "limit": limit}
        binding = self._binding(actor=actor, scope=scope, visibility_ref=policy.visibility_ref,
                                query=query_binding)
        collection_binding = self._collection_binding(
            actor=actor, scope=scope, visibility_ref=policy.visibility_ref,
        )
        epoch_id: str | None = None
        sequence: int | None = None
        after_node_id: str | None = None
        if cursor:
            try:
                position = self.cursor_codec.decode_position(
                    cursor,
                    namespace=_PAGE_NAMESPACE,
                    query=binding,
                    field_mask=_FIELD_MASK,
                    content_digest=None,
                )
                if type(position.offset) is not int or position.offset < 0:
                    raise ValueError("invalid_registry_cursor_sequence")
                after_node_id = self._read_anchor(position.anchor)
                sequence = position.offset
                state = self.repo.node_registry_scope_state(self.subnet_id)
                epoch_id = str(state.get("epoch_id") or "")
                if not epoch_id:
                    raise RuntimeError("subnet registry epoch unavailable")
                cursor_cut = self._cut(sequence=sequence, epoch_id=epoch_id, binding=collection_binding)
                self.cursor_codec.decode_position(
                    cursor,
                    namespace=_PAGE_NAMESPACE,
                    query=binding,
                    field_mask=_FIELD_MASK,
                    content_digest=cursor_cut.token,
                )
                if read.cut is not None:
                    read_sequence = self._decode_cut(read.cut, binding=collection_binding, epoch_id=epoch_id)
                    if read.mode == "exact" and read_sequence != sequence:
                        raise ValueError("registry_cursor_cut_mismatch")
                    if read.mode == "at_least" and read_sequence > sequence:
                        raise ValueError("registry_cursor_cut_mismatch")
            except (ValueError, TypeError):
                return self._failure("resync_required", "registry_cursor_mismatch")
            except (OSError, RuntimeError, sqlite3.Error):
                return self._failure("unavailable", "registry_cursor_unavailable")

        try:
            page = self.repo.node_registry_scoped_page(
                self.subnet_id,
                epoch_id=epoch_id,
                sequence=sequence,
                after_node_id=after_node_id,
                limit=limit,
            )
        except (OSError, RuntimeError, sqlite3.Error):
            return self._failure("unavailable", "node_registry_unavailable")
        except (TypeError, ValueError):
            return self._failure("invalid", "node_registry_request_invalid")
        if page.get("status") != "ready":
            reason = (
                "registry_owner_cut_changed"
                if page.get("status") == "resync_required"
                else "node_registry_read_failed"
            )
            status = "resync_required" if page.get("status") == "resync_required" else "unavailable"
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure(status, reason),
            )

        epoch_id = str(page.get("epoch_id") or "")
        sequence = page.get("sequence")
        if not epoch_id or type(sequence) is not int or sequence < 0:
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("unavailable", "node_registry_cut_unavailable"),
            )
        try:
            cut = self._cut(sequence=sequence, epoch_id=epoch_id, binding=collection_binding)
            if read.cut is not None and not cursor:
                read_sequence = self._decode_cut(read.cut, binding=collection_binding, epoch_id=epoch_id)
                if read.mode == "exact" and read_sequence != sequence:
                    raise ValueError("exact registry cut is not current")
                if read.mode == "at_least" and read_sequence > sequence:
                    raise ValueError("registry source is behind requested cut")
                if read_sequence < 0:
                    raise ValueError("invalid registry cut sequence")
        except (ValueError, TypeError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("resync_required", "registry_cut_mismatch"),
            )
        except (OSError, RuntimeError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("unavailable", "registry_cursor_unavailable"),
            )

        try:
            records = tuple(self._record(item) for item in page.get("records", ()))
            next_cursor = None
            if page.get("has_more"):
                next_anchor = page.get("next_anchor")
                if not self._valid_node_id(next_anchor):
                    raise ValueError("invalid_node_registry_anchor")
                next_cursor = self.cursor_codec.encode(
                    namespace=_PAGE_NAMESPACE,
                    offset=sequence,
                    query=binding,
                    field_mask=_FIELD_MASK,
                    content_digest=cut.token,
                    anchor=self._anchor(next_anchor),
                )
        except (TypeError, ValueError, KeyError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("invalid", "node_registry_record_invalid"),
            )
        except (OSError, RuntimeError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("unavailable", "registry_cursor_unavailable"),
            )
        if next_cursor is not None and len(next_cursor) > _MAX_CURSOR_LENGTH:
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("unavailable", "registry_cursor_unavailable"),
            )
        result = RegistryPage("ready", cut=cut, records=records, next_cursor=next_cursor)
        return self._finish_read(actor=actor, scope=scope, initial_policy=policy, result=result)

    def get(
        self,
        resource_ref: str,
        *,
        actor: ActorContext,
        scope: ScopeRef,
        read: RegistryReadConstraint,
        view: str = "summary",
    ) -> RegistryPage[dict[str, Any]]:
        policy = self._policy(actor, scope)
        if not policy.allowed:
            return self._failure("denied", "registry_access_denied")
        if view != "summary":
            return self._failure("unsupported", "unsupported_registry_view")
        if read.mode == "last_known":
            return self._failure("unsupported", "registry_retained_snapshot_unavailable")
        prefix, separator, node_id = str(resource_ref or "").partition(":")
        if prefix != "subnet.node" or not separator or not self._valid_node_id(node_id):
            return self._failure("unsupported", "unsupported_registry_resource")
        binding = self._collection_binding(actor=actor, scope=scope, visibility_ref=policy.visibility_ref)
        try:
            result = self.repo.node_registry_scoped_get(self.subnet_id, node_id)
        except (OSError, RuntimeError, sqlite3.Error):
            return self._failure("unavailable", "node_registry_unavailable")
        except (TypeError, ValueError):
            return self._failure("invalid", "node_registry_request_invalid")
        if result.get("status") != "ready":
            if result.get("status") == "not_found":
                page = RegistryPage("not_found", reason_code="subnet_node_not_found")
            else:
                page = self._failure("unavailable", "node_registry_read_failed")
            return self._finish_read(actor=actor, scope=scope, initial_policy=policy, result=page)
        epoch_id = str(result.get("epoch_id") or "")
        sequence = result.get("sequence")
        record_value = result.get("record")
        if not epoch_id or type(sequence) is not int or sequence < 0 or not isinstance(record_value, Mapping):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("unavailable", "node_registry_cut_unavailable"),
            )
        try:
            cut = self._cut(sequence=sequence, epoch_id=epoch_id, binding=binding)
            if read.cut is not None:
                read_sequence = self._decode_cut(read.cut, binding=binding, epoch_id=epoch_id)
                if read.mode == "exact" and read_sequence != sequence:
                    raise ValueError("exact registry cut is not current")
                if read.mode == "at_least" and read_sequence > sequence:
                    raise ValueError("registry source is behind requested cut")
        except (ValueError, TypeError, KeyError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("resync_required", "registry_cut_mismatch"),
            )
        except (OSError, RuntimeError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("unavailable", "registry_cursor_unavailable"),
            )
        try:
            record = self._record(record_value)
        except (ValueError, TypeError, KeyError):
            return self._finish_read(
                actor=actor, scope=scope, initial_policy=policy,
                result=self._failure("invalid", "node_registry_record_invalid"),
            )
        page = RegistryPage("ready", cut=cut, records=(record,))
        return self._finish_read(actor=actor, scope=scope, initial_policy=policy, result=page)

    def changes(
        self,
        *,
        after: RegistryCut,
        actor: ActorContext,
        scope: ScopeRef,
        limit: int,
    ) -> RegistryChangeBatch:
        policy = self._policy(actor, scope)
        if not policy.allowed:
            return RegistryChangeBatch("denied", after=after, reason_code="registry_access_denied")
        if (after.authority_ref, after.collection_ref) != (self.authority_ref, _COLLECTION):
            return RegistryChangeBatch("unsupported", after=after, reason_code="registry_change_profile_unsupported")
        if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_CHANGE_BATCH_ITEMS:
            return RegistryChangeBatch("unsupported", after=after, reason_code="registry_change_request_unsupported")
        binding = self._collection_binding(actor=actor, scope=scope, visibility_ref=policy.visibility_ref)
        try:
            state = self.repo.node_registry_scope_state(self.subnet_id)
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            return RegistryChangeBatch("unavailable", after=after, reason_code="subnet_registry_unavailable")
        epoch_id = str(state.get("epoch_id") or "")
        if not epoch_id:
            return RegistryChangeBatch("unavailable", after=after, reason_code="subnet_registry_cut_unavailable")
        try:
            after_sequence = self.cursor_codec.decode(
                after.token,
                namespace=_CUT_NAMESPACE,
                query=binding,
                field_mask=_FIELD_MASK,
                content_digest=epoch_id,
            )
        except (ValueError, TypeError):
            return RegistryChangeBatch("resync_required", after=after, reason_code="registry_cut_mismatch")
        except (OSError, RuntimeError):
            return RegistryChangeBatch("unavailable", after=after, reason_code="registry_cursor_unavailable")
        try:
            batch = self.repo.node_registry_scoped_changes(
                self.subnet_id,
                epoch_id=epoch_id,
                after_sequence=after_sequence,
                limit=limit,
            )
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            return RegistryChangeBatch("unavailable", after=after, reason_code="subnet_registry_change_read_failed")
        if batch.get("status") != "ready":
            return RegistryChangeBatch("resync_required", after=after, reason_code="registry_change_gap")
        current_policy = self._policy(actor, scope)
        if not current_policy.allowed:
            return RegistryChangeBatch("denied", after=after, reason_code="registry_access_denied")
        if current_policy.visibility_ref != policy.visibility_ref:
            return RegistryChangeBatch("resync_required", after=after, reason_code="registry_visibility_changed")
        next_sequence = batch.get("sequence")
        current_sequence = batch.get("current_sequence")
        if type(next_sequence) is not int or type(current_sequence) is not int:
            return RegistryChangeBatch("unavailable", after=after, reason_code="subnet_registry_cut_unavailable")
        try:
            next_cut = self._cut(sequence=next_sequence, epoch_id=epoch_id, binding=binding)
            changes = tuple(
                RegistryChange(
                    event_ref="sha256:" + hashlib.sha256(
                        f"{self.authority_ref}:{epoch_id}:{item['sequence']}".encode("utf-8")
                    ).hexdigest(),
                    resource_ref=f"subnet.node:{item['node_id']}",
                    kind=item["kind"],
                    revision=item["resource_revision"],
                )
                for item in batch.get("changes", ())
            )
        except (KeyError, TypeError, ValueError):
            return RegistryChangeBatch("unavailable", after=after, reason_code="subnet_registry_change_invalid")
        except (OSError, RuntimeError):
            return RegistryChangeBatch("unavailable", after=after, reason_code="registry_cursor_unavailable")
        return RegistryChangeBatch(
            "ready",
            after=after,
            next_cut=next_cut,
            changes=changes,
            has_more=bool(batch.get("has_more", False)),
        )
