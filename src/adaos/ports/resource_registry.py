"""Provisional internal read contract for domain-owned resource registries.

Application and subnet.node adapters exercise separate owner read paths and
both have additive Root MCP ingress with owner-specific capability and scope
checks. Application reads cover the indexed summary catalog and aggregate
changes; subnet-node reads cover stable local descriptors and their owner
change sequence. Synthetic dispatcher tests qualify those local paths, not a
deployed or remote multi-node surface. This remains a provisional internal
seam, not a universal wire ABI, authorization mechanism or resource store.
Existing domain schemas, authorities and commands remain authoritative.
Qualify live caller provisioning, remote scope, retained history, filtered
visibility and the remaining consistency profiles before stabilizing it.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any, Generic, Literal, Mapping, Protocol, TypeVar

from adaos.domain.personalization_access import ActorContext, ScopeRef


ResourceRevision = str | int
RegistryReadMode = Literal["current", "at_least", "exact", "last_known"]
RegistryChangeKind = Literal["upsert", "remove"]
REGISTRY_READ_MODES = ("current", "at_least", "exact", "last_known")
CURRENT_REGISTRY_READ_MODES = ("current", "at_least", "exact")
REGISTRY_CHANGE_KINDS = ("upsert", "remove")
MAX_REGISTRY_CUT_REF_LENGTH = 200
MAX_REGISTRY_CUT_TOKEN_LENGTH = 4096
MAX_REGISTRY_CURSOR_LENGTH = 4096
MAX_REGISTRY_EVENT_REF_LENGTH = 200
MAX_REGISTRY_RESOURCE_REF_LENGTH = 320
MAX_REGISTRY_REVISION_LENGTH = 200
MAX_REGISTRY_VISIBILITY_REF_LENGTH = 200
MAX_REGISTRY_REASON_CODE_LENGTH = 100
REGISTRY_REASON_CODE_PATTERN = r"^[a-z][a-z0-9_]*$"
MAX_REGISTRY_PAGE_ITEMS = 100
DEFAULT_REGISTRY_PAGE_ITEMS = 100
MAX_REGISTRY_CHANGE_BATCH_ITEMS = 1000
DEFAULT_REGISTRY_CHANGE_BATCH_ITEMS = 100
RegistryReadStatus = Literal[
    "ready", "stale", "partial", "unknown", "unavailable", "invalid",
    "not_found", "denied", "unsupported", "resync_required",
]
RegistryReadFailureStatus = Literal[
    "stale", "partial", "unknown", "unavailable", "invalid", "not_found",
    "denied", "unsupported", "resync_required",
]
T_co = TypeVar("T_co", covariant=True)
_REGISTRY_REASON_CODE = re.compile(REGISTRY_REASON_CODE_PATTERN)


def describe_current_registry_profile(
    *, provider: str, resource_kind: str, capability: str,
    collection: str, change_collection: str | None, snapshot_query: Mapping[str, Any] | None,
    explicit_subnet_scope: bool, cut_binding: str,
    covers: tuple[str, ...], excludes: tuple[str, ...],
    supports_at_least: bool = True, filtered_visibility: bool = False,
    maximum_observed_addresses: int | None = None, supports_query: bool = True,
) -> dict[str, Any]:
    """Describe an implemented local read profile, not a capability grant.

    The provider supplies the owner semantics and snapshot query. This common
    descriptive shape is projected into discovery; it neither creates a new
    reader nor claims that every RegistryReadPort supports these guarantees.
    """
    if ((change_collection is None) != (snapshot_query is None)
            or change_collection is not None and (not change_collection.strip() or not supports_query)):
        raise ValueError("a change profile requires its collection and snapshot query")
    if filtered_visibility and (type(maximum_observed_addresses) is not int or maximum_observed_addresses < 1):
        raise ValueError("a filtered observation profile requires an explicit owner-work bound")
    profile = {
        "schema": "adaos.registry.read_profile.v1",
        "stability": "provisional",
        "provider": provider,
        "resource_kind": resource_kind,
        "required_capability": capability,
        "scope_kind": "subnet",
        "authority_routing": "local_only",
        "explicit_subnet_scope": explicit_subnet_scope,
        "read_modes": list(CURRENT_REGISTRY_READ_MODES if supports_at_least else ("current", "exact")),
        "exact": "current_cut_only",
        "at_least": "same_epoch_current_or_later" if supports_at_least else "unsupported",
        "retained_snapshots": False,
        "cut_binding": cut_binding,
        "page": ({"collection_ref": collection, "maximum_items": MAX_REGISTRY_PAGE_ITEMS,
                  "cursor": "current_cut_opaque"} if supports_query
                 else {"collection_ref": collection, "supported": False, "reason_code": "registry_query_unsupported"}),
        "changes": ({"collection_ref": change_collection, "maximum_items": MAX_REGISTRY_CHANGE_BATCH_ITEMS,
                     "filtered": False, "semantics": "invalidation", "snapshot_query": dict(snapshot_query),
                     "resume": "complete_snapshot_cut"} if change_collection is not None
                    else {"supported": False, "reason_code": "registry_changes_unsupported"}),
        "cut_covers": list(covers),
        "cut_excludes": list(excludes),
        "policy": "verified_ingress_and_current_scope_recheck",
        "entitlement": False,
    }
    if filtered_visibility:
        profile.update(visibility="filtered_before_owner_read",
                       maximum_observed_addresses=maximum_observed_addresses)
    return profile


def _valid_resource_revision(value: Any) -> bool:
    return (
        type(value) is int and value >= 1
    ) or (
        isinstance(value, str)
        and bool(value.strip())
        and len(value) <= MAX_REGISTRY_REVISION_LENGTH
    )


def _valid_reason_code(value: Any) -> bool:
    """Check shared syntax/bounds only; owners choose semantically safe codes."""
    return (
        isinstance(value, str)
        and len(value) <= MAX_REGISTRY_REASON_CODE_LENGTH
        and _REGISTRY_REASON_CODE.fullmatch(value) is not None
    )


@dataclass(frozen=True, slots=True)
class RegistryPolicyObservation:
    """Result from trusted ingress policy; never a credential or allow cache."""

    allowed: bool
    visibility_ref: str = ""

    def __post_init__(self) -> None:
        if type(self.allowed) is not bool:
            raise ValueError("registry policy decision must be boolean")
        if not isinstance(self.visibility_ref, str):
            raise ValueError("registry policy visibility ref must be a string")
        if len(self.visibility_ref) > MAX_REGISTRY_VISIBILITY_REF_LENGTH:
            raise ValueError("registry policy visibility ref exceeds the maximum length")
        if self.allowed and not self.visibility_ref.strip():
            raise ValueError("allowed registry policy requires a visibility ref")


@dataclass(frozen=True, slots=True)
class RegistryCursorPosition:
    """The offset, anchor and source digest verified by the ingress codec."""

    offset: int
    anchor: str
    content_digest: str = ""


@dataclass(frozen=True, slots=True)
class RegistryCursorCodec:
    """Opaque cursor operations owned by trusted ingress infrastructure."""

    encode: Callable[..., str]
    decode: Callable[..., int]
    decode_position: Callable[..., RegistryCursorPosition] | None = None

    def __post_init__(self) -> None:
        if not callable(self.encode) or not callable(self.decode):
            raise ValueError("registry cursor encode/decode operations are required")
        if self.decode_position is not None and not callable(self.decode_position):
            raise ValueError("registry cursor position decoder must be callable")


@dataclass(frozen=True, slots=True)
class RegistryCut:
    """Opaque owner-issued collection checkpoint, not a resource revision.

    The issuing provider binds the token to source epoch, scope, normalized
    query/view and verified caller context. Never compare tokens from different
    sources or infer permissions from one. A provider validates continuity.
    """

    authority_ref: str
    collection_ref: str
    token: str

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> RegistryCut:
        """Parse one strict wire-shaped cut without coercing asserted values."""
        fields = {"authority_ref", "collection_ref", "token"}
        if not isinstance(value, Mapping) or set(value) != fields:
            raise ValueError("registry cut mapping has unsupported fields")
        values = (value["authority_ref"], value["collection_ref"], value["token"])
        if any(not isinstance(item, str) for item in values):
            raise ValueError("registry cut mapping values must be strings")
        return cls(*values)

    def __post_init__(self) -> None:
        for value, maximum in (
            (self.authority_ref, MAX_REGISTRY_CUT_REF_LENGTH),
            (self.collection_ref, MAX_REGISTRY_CUT_REF_LENGTH),
            (self.token, MAX_REGISTRY_CUT_TOKEN_LENGTH),
        ):
            if not isinstance(value, str) or not value.strip() or len(value) > maximum:
                raise ValueError("registry cut requires bounded nonblank owner, collection and token")


@dataclass(frozen=True, slots=True)
class RegistryReadConstraint:
    """A requested guarantee; an adapter must not silently relax it.

    ``exact`` asks for data at the supplied cut. A provider may satisfy this by
    proving that cut is still current or by reading a retained snapshot. The
    mode itself does not promise that historical snapshots are retained.
    """

    mode: RegistryReadMode = "current"
    cut: RegistryCut | None = None

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> RegistryReadConstraint:
        """Parse the bounded public shape without guessing or coercion."""
        if not isinstance(value, Mapping) or set(value) - {"mode", "cut"}:
            raise ValueError("registry read constraint has unsupported fields")
        mode = value.get("mode", "current")
        cut = RegistryCut.from_mapping(value["cut"]) if "cut" in value else None
        return cls(mode, cut)

    def __post_init__(self) -> None:
        if self.mode not in REGISTRY_READ_MODES:
            raise ValueError("unsupported registry read mode")
        if self.cut is not None and not isinstance(self.cut, RegistryCut):
            raise ValueError("invalid registry read cut")
        if (self.mode in ("at_least", "exact")) != (self.cut is not None):
            raise ValueError("at_least/exact require a cut; other modes do not")


@dataclass(frozen=True, slots=True)
class RegistryRecord(Generic[T_co]):
    """An authorized, detached domain representation and its own revision."""

    resource_ref: str
    revision: ResourceRevision
    value: T_co

    def __post_init__(self) -> None:
        if (
            not isinstance(self.resource_ref, str)
            or not self.resource_ref.strip()
            or len(self.resource_ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH
        ):
            raise ValueError("registry record requires a bounded resource reference")
        if not _valid_resource_revision(self.revision):
            raise ValueError("invalid registry resource revision")


@dataclass(frozen=True, slots=True)
class RegistryPage(Generic[T_co]):
    """Bounded query result. A ready empty page differs from unavailable data.

    Payloads retain domain types/provenance. The provider authorizes rows,
    fields, related refs and cursors at every page, including exact snapshots.
    A stale or partial page is not authority for executing a command. A ready
    change-aware page supplies its initial cut; continuation tokens preserve
    the same query, ordering and cut or demand resynchronization.
    """

    status: RegistryReadStatus
    cut: RegistryCut | None = None
    records: tuple[RegistryRecord[T_co], ...] = ()
    next_cursor: str | None = None
    reason_code: str | None = None
    # Optional display position for existing offset-based consumers. This
    # is not a continuation token, resource revision or authority witness.
    position: int | None = None
    # A reader can track invalidations of a visible page before traversing
    # the complete collection. A replica still needs its complete snapshot.
    observation_cut: RegistryCut | None = None

    def __post_init__(self) -> None:
        if self.status not in (
            "ready", "stale", "partial", "unknown", "unavailable", "invalid",
            "not_found", "denied", "unsupported", "resync_required",
        ):
            raise ValueError("unsupported registry read status")
        if self.cut is not None and not isinstance(self.cut, RegistryCut):
            raise ValueError("invalid registry page cut")
        if not isinstance(self.records, tuple) or any(
            not isinstance(item, RegistryRecord) for item in self.records
        ):
            raise ValueError("registry page records must be an immutable record tuple")
        if len(self.records) > MAX_REGISTRY_PAGE_ITEMS:
            raise ValueError("registry page exceeds the maximum item count")
        if self.next_cursor is not None and (
            not isinstance(self.next_cursor, str)
            or not self.next_cursor.strip()
            or len(self.next_cursor) > MAX_REGISTRY_CURSOR_LENGTH
        ):
            raise ValueError("invalid registry continuation")
        if self.reason_code is not None and not _valid_reason_code(self.reason_code):
            raise ValueError("registry read reason must be a bounded lowercase code")
        if self.status not in ("ready", "stale", "partial") and (
            self.records or self.next_cursor is not None
        ):
            raise ValueError("failed/resync read cannot expose records or continuation")
        if self.status != "ready" and self.reason_code is None:
            raise ValueError("non-ready registry page requires a reason code")
        if self.status == "ready" and self.reason_code is not None:
            raise ValueError("ready registry page cannot carry a failure reason code")
        if self.next_cursor is not None and self.cut is None:
            raise ValueError("page continuation requires a collection cut")
        if self.status == "ready" and self.cut is None:
            raise ValueError("ready registry page requires a collection cut")
        if self.observation_cut is not None and (
            self.status != "ready" or not isinstance(self.observation_cut, RegistryCut)
            or self.cut is None or self.observation_cut.authority_ref != self.cut.authority_ref
        ):
            raise ValueError("registry page observation requires a ready cut from the same authority")
        if self.position is not None and (
            type(self.position) is not int or self.position < 0 or self.status not in ("ready", "stale", "partial")
        ):
            raise ValueError("invalid display page position")


@dataclass(frozen=True, slots=True)
class RegistryChange:
    """Authorized invalidation/tombstone, never a grant or a domain command.

    A removal may also mean loss of visibility; do not reveal private owner
    facts in that case. The event reference must support safe deduplication.
    """

    event_ref: str
    resource_ref: str
    kind: RegistryChangeKind
    revision: ResourceRevision | None = None

    def __post_init__(self) -> None:
        if (
            not isinstance(self.event_ref, str)
            or not self.event_ref.strip()
            or len(self.event_ref) > MAX_REGISTRY_EVENT_REF_LENGTH
        ):
            raise ValueError("registry change requires a bounded stable event reference")
        if (
            not isinstance(self.resource_ref, str)
            or not self.resource_ref.strip()
            or len(self.resource_ref) > MAX_REGISTRY_RESOURCE_REF_LENGTH
        ):
            raise ValueError("registry change requires a bounded resource reference")
        if self.kind not in REGISTRY_CHANGE_KINDS:
            raise ValueError("unsupported registry change kind")
        if self.kind == "upsert" and self.revision is None:
            raise ValueError("registry upsert requires a resource revision")
        if self.revision is not None and not _valid_resource_revision(self.revision):
            raise ValueError("invalid registry resource revision")


@dataclass(frozen=True, slots=True)
class RegistryChangeBatch:
    """Ordered, bounded changes since one cut, or an explicit resync/failure.

    No total ordering across owners is implied. Persist the new checkpoint
    only after successful consumer application. Even an empty batch can
    advance a provider-issued cut after authorized filtering/checkpointing.
    """

    status: Literal["ready", "resync_required", "unavailable", "denied", "unsupported"]
    after: RegistryCut
    next_cut: RegistryCut | None = None
    changes: tuple[RegistryChange, ...] = ()
    has_more: bool = False
    reason_code: str | None = None

    def __post_init__(self) -> None:
        if self.status not in ("ready", "resync_required", "unavailable", "denied", "unsupported"):
            raise ValueError("unsupported registry change status")
        if not isinstance(self.after, RegistryCut):
            raise ValueError("registry change batch requires an owner cut")
        if self.next_cut is not None and not isinstance(self.next_cut, RegistryCut):
            raise ValueError("invalid registry change checkpoint")
        if not isinstance(self.changes, tuple) or any(
            not isinstance(item, RegistryChange) for item in self.changes
        ):
            raise ValueError("registry changes must be an immutable change tuple")
        if len(self.changes) > MAX_REGISTRY_CHANGE_BATCH_ITEMS:
            raise ValueError("registry change batch exceeds the maximum item count")
        if type(self.has_more) is not bool:
            raise ValueError("invalid registry change continuation flag")
        if self.reason_code is not None and not _valid_reason_code(self.reason_code):
            raise ValueError("registry change reason must be a bounded lowercase code")
        if self.status == "ready":
            if self.reason_code is not None:
                raise ValueError("ready registry change batch cannot carry a failure reason code")
            if self.next_cut is None:
                raise ValueError("ready change batch requires a checkpoint")
            if (self.after.authority_ref, self.after.collection_ref) != (
                self.next_cut.authority_ref, self.next_cut.collection_ref
            ):
                raise ValueError("change batch cannot cross registry owners/collections")
        elif self.next_cut is not None or self.changes or self.has_more:
            raise ValueError("failed/resync batch cannot advance or expose changes")
        elif self.reason_code is None:
            raise ValueError("non-ready registry change batch requires a reason code")


class RegistryReadPort(Protocol[T_co]):
    """Optional get/query/change profile behind trusted Core ingress.

    Each adapter delegates to an existing domain owner/read model, applies its
    policy and bounds work. ``actor`` is the verified Core context, not an
    untrusted actor supplied in a request. Reject conflicting wire claims.
    Requests use the owning resource.query/domain schema; this port does not
    define an arbitrary query language or mutation API. Providers without a
    change/consistency profile return explicit unsupported results. ``exact``
    means data at the supplied cut; a provider can prove that cut is still
    current or read a retained snapshot. It does not imply snapshot retention.
    """

    def get(
        self, resource_ref: str, *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint, view: str = "summary",
    ) -> RegistryPage[T_co]:
        """Addressed lookup: at most one visible record, or a typed non-ready result."""
        ...

    def query(
        self, request: Mapping[str, Any], *, actor: ActorContext, scope: ScopeRef,
        read: RegistryReadConstraint,
    ) -> RegistryPage[T_co]: ...

    def changes(
        self, *, after: RegistryCut, actor: ActorContext, scope: ScopeRef, limit: int,
    ) -> RegistryChangeBatch: ...
