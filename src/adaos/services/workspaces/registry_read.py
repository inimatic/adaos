"""Filtered, current Workspace descriptor implementation of RegistryReadPort.

The native manifest/preview owner and Desktop access service remain the only
authorities. No retained snapshot, ordered global generation, business store
or grant is introduced for this observation.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict
import sqlite3
from typing import Any

from adaos.domain.application_access import canonical_payload_digest
from adaos.domain.personalization_access import ActorContext, ScopeRef, SubjectRef
from adaos.ports.resource_registry import (
    DEFAULT_REGISTRY_PAGE_ITEMS, MAX_REGISTRY_CURSOR_LENGTH, MAX_REGISTRY_PAGE_ITEMS,
    MAX_REGISTRY_RESOURCE_REF_LENGTH, RegistryChangeBatch, RegistryCursorCodec, RegistryCut,
    RegistryPage, RegistryReadConstraint, RegistryRecord, describe_current_registry_profile,
)
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.personalization_access import PersonalizationAccessError
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.runtime_identity import runtime_instance_id
from . import index
from .index import WorkspaceDescriptor


_COLLECTION = "workspaces:descriptors"
_NAMESPACE = "workspace.registry.filtered.current.v1"
_MASK = "workspace-descriptor.v1"
MAX_WORKSPACE_DESCRIPTOR_ADDRESSES = 4096


def workspace_registry_read_profile() -> dict[str, Any]:
    return describe_current_registry_profile(
        provider="workspaces", resource_kind="webspace", capability="workspace.read",
        collection=_COLLECTION, change_collection=None, snapshot_query=None,
        explicit_subnet_scope=False, cut_binding="same_runtime_query_actor_visible_descriptors",
        covers=("visible_workspace_descriptors", "discoverable_preview_membership", "descriptor_content_revisions"),
        excludes=("hidden_workspace_membership", "global_catalog_version", "home_scenario_ref",
                  "workspace_overlay", "profile_and_device_bindings", "current_scenario",
                  "system_rights", "execution_and_data_readiness"),
        supports_at_least=False, filtered_visibility=True,
        maximum_observed_addresses=MAX_WORKSPACE_DESCRIPTOR_ADDRESSES,
    )


class WorkspaceRegistryReadProvider:
    """A bounded, ingress-bound view of the actual current Desktop policy.

    The caller of the port supplies the *same* verified ActorContext and
    local subnet scope bound at construction by trusted ingress. A list cut
    binds the visible descriptor values, not a private global generation or
    the number/identity of hidden rows. Exact is current representation only.
    """

    def __init__(self, *, principal: DesktopPrincipal, scope: ScopeRef,
                 policy: DesktopAccessService, cursor_codec: RegistryCursorCodec | None = None):
        if scope.kind != "subnet" or (policy.subnet_id is not None and policy.subnet_id != scope.id):
            raise ValueError("Workspace registry requires the verified local subnet")
        self.principal = principal
        self.scope = scope
        self.authority_ref = scope.ref()
        self.actor = ActorContext(actor=principal.actor,
            session=SubjectRef("session", principal.session_id) if principal.session_id else None)
        self.policy = policy
        self.cursor_codec = cursor_codec
        self.epoch = runtime_instance_id()

    @staticmethod
    def _failure(status, reason: str) -> RegistryPage[WorkspaceDescriptor]:
        return RegistryPage(status=status, reason_code=reason)

    def _bound(self, actor: ActorContext, scope: ScopeRef) -> bool:
        return actor == self.actor and scope == self.scope

    @staticmethod
    def _record(value: WorkspaceDescriptor) -> RegistryRecord[WorkspaceDescriptor]:
        # This is a content revision of the declared descriptor field mask,
        # never a monotonic owner sequence or a mutation CAS token.
        return RegistryRecord(f"webspace:{value.id}", canonical_payload_digest(asdict(value)), value)

    def _read(self, *, actor: ActorContext, scope: ScopeRef, read: RegistryReadConstraint,
              limit: int, cursor: str | None = None,
              target: str | None = None) -> RegistryPage[WorkspaceDescriptor]:
        if not self._bound(actor, scope):
            return self._failure("denied", "registry_scope_denied")
        try:
            initial = self.policy.observe_catalog_policy(self.principal)
        except CallerAccessDenied:
            return self._failure("denied", "registry_scope_denied")
        except (PersonalizationAccessError, OSError, RuntimeError, ValueError):
            return self._failure("unavailable", "registry_policy_unavailable")
        if read.mode not in ("current", "exact"):
            return self._failure("unsupported", "registry_at_least_unsupported" if read.mode == "at_least"
                                 else "registry_retained_snapshot_unavailable")
        if read.cut is not None and (read.cut.authority_ref, read.cut.collection_ref) != (
                self.authority_ref, _COLLECTION):
            return self._failure("resync_required", "registry_cut_mismatch")
        if target is not None:
            if not initial.permits(target):
                # Hidden and absent addresses have the same public result.
                # No SQL owner read is performed for a hidden address.
                return self._failure("not_found", "registry_record_not_found")
            addresses: tuple[str, ...] | None = (target,)
        else:
            addresses = initial.addresses()
        binding = {
            "authority": self.authority_ref, "scope": scope.to_dict(), "actor": actor.to_dict(),
            "query": {"view": "summary", "resource_ref": f"webspace:{target}" if target is not None else None,
                      "limit": limit},
            # A finite scope's addresses are themselves caller-permitted.
            # They are only inputs to a digest, never clear cursor fields.
            "visibility": canonical_payload_digest({"addresses": addresses}),
            "epoch": self.epoch,
        }
        position = 0
        if cursor:
            if self.cursor_codec is None:
                return self._failure("unsupported", "registry_cursor_unavailable")
            try:
                position = self.cursor_codec.decode(cursor, namespace=_NAMESPACE, query=binding,
                                                    field_mask=_MASK, content_digest=None)
                if type(position) is not int or position < 1:
                    raise ValueError("invalid continuation position")
            except (ValueError, TypeError):
                return self._failure("resync_required", "registry_cursor_mismatch")
            except (OSError, RuntimeError):
                return self._failure("unavailable", "registry_cursor_unavailable")
        try:
            descriptors = index.observe_catalog_descriptors(addresses, max_records=MAX_WORKSPACE_DESCRIPTOR_ADDRESSES)
        except index.WorkspaceCatalogBoundExceeded:
            return self._failure("unavailable", "registry_visibility_scope_too_large")
        except (sqlite3.Error, OSError, RuntimeError, ValueError, TypeError, KeyError):
            return self._failure("unavailable", "registry_owner_unavailable")
        try:
            current = self.policy.observe_catalog_policy(self.principal)
        except CallerAccessDenied:
            return self._failure("denied", "registry_scope_denied")
        except (PersonalizationAccessError, OSError, RuntimeError, ValueError):
            return self._failure("unavailable", "registry_policy_unavailable")
        if target is not None:
            if not current.permits(target):
                return self._failure("not_found", "registry_record_not_found")
        elif current.addresses() != addresses:
            return self._failure("resync_required", "registry_visibility_changed")
        try:
            records = tuple(self._record(value) for value in descriptors if current.permits(value.id))
        except (ValueError, TypeError):
            return self._failure("unavailable", "registry_owner_unavailable")
        if target is not None and not records:
            return self._failure("not_found", "registry_record_not_found")
        cut = RegistryCut(self.authority_ref, _COLLECTION, canonical_payload_digest({
            "schema": _NAMESPACE, "binding": binding,
            "records": [(record.resource_ref, record.revision) for record in records],
        }))
        if read.cut is not None and read.cut != cut:
            return self._failure("resync_required", "registry_cut_changed")
        if cursor:
            try:
                decoded = self.cursor_codec.decode(cursor, namespace=_NAMESPACE, query=binding,
                                                  field_mask=_MASK, content_digest=cut.token)
                if decoded != position or position >= len(records):
                    raise ValueError("current continuation changed")
            except (ValueError, TypeError):
                return self._failure("resync_required", "registry_cursor_mismatch")
            except (OSError, RuntimeError):
                return self._failure("unavailable", "registry_cursor_unavailable")
        page = records[position:position + limit]
        next_cursor = None
        if position + len(page) < len(records):
            if self.cursor_codec is None:
                return self._failure("unsupported", "registry_cursor_unavailable")
            try:
                next_cursor = self.cursor_codec.encode(
                    namespace=_NAMESPACE, offset=position + len(page), query=binding,
                    field_mask=_MASK, content_digest=cut.token,
                )
            except (OSError, RuntimeError, ValueError, TypeError):
                return self._failure("unavailable", "registry_cursor_unavailable")
        return RegistryPage("ready", cut=cut, records=page, next_cursor=next_cursor, position=position)

    def query(self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
              read: RegistryReadConstraint) -> RegistryPage[WorkspaceDescriptor]:
        if not isinstance(request, Mapping) or set(request) - {"view", "limit", "cursor"}:
            return self._failure("invalid", "registry_query_invalid")
        if request.get("view", "summary") != "summary":
            return self._failure("unsupported", "registry_view_unsupported")
        limit = request.get("limit", DEFAULT_REGISTRY_PAGE_ITEMS)
        cursor = request.get("cursor")
        if (type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS
                or cursor is not None and (not isinstance(cursor, str) or len(cursor) > MAX_REGISTRY_CURSOR_LENGTH)):
            return self._failure("invalid", "registry_query_invalid")
        return self._read(actor=actor, scope=scope, read=read, limit=limit, cursor=cursor or None)

    def get(self, resource_ref: str, *, actor: ActorContext, scope: ScopeRef,
            read: RegistryReadConstraint, view: str = "summary") -> RegistryPage[WorkspaceDescriptor]:
        if view != "summary":
            return self._failure("unsupported", "registry_view_unsupported")
        if (not isinstance(resource_ref, str) or not resource_ref.startswith("webspace:")
                or len(resource_ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH):
            return self._failure("invalid", "registry_resource_ref_invalid")
        target = resource_ref[len("webspace:"):]
        if not target or target.strip() != target:
            return self._failure("invalid", "registry_resource_ref_invalid")
        return self._read(actor=actor, scope=scope, read=read, limit=1, target=target)

    def changes(self, *, after: RegistryCut, actor: ActorContext, scope: ScopeRef,
                limit: int) -> RegistryChangeBatch:
        # A global sequence, even filtered after reading, would expose
        # invisible changes. No such stream is claimed by this provider.
        if not self._bound(actor, scope):
            return RegistryChangeBatch("denied", after, reason_code="registry_scope_denied")
        try:
            self.policy.observe_catalog_policy(self.principal)
        except CallerAccessDenied:
            return RegistryChangeBatch("denied", after, reason_code="registry_scope_denied")
        except (PersonalizationAccessError, OSError, RuntimeError, ValueError):
            return RegistryChangeBatch("unavailable", after, reason_code="registry_policy_unavailable")
        return RegistryChangeBatch("unsupported", after, reason_code="registry_changes_unsupported")
