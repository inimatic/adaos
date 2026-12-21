"""Core-owned, bounded receipts for delivered application projections."""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import threading
import time
import weakref
from contextlib import asynccontextmanager, contextmanager
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation
from adaos.domain.invocation import InvocationAdmissionError
from adaos.services.scenario.invocation_surfaces import MaterializedLauncher, MAX_LAUNCH_SURFACES

if TYPE_CHECKING:
    from adaos.services.desktop_access import DesktopNavigationAccess

_lock = threading.RLock()
_projections: OrderedDict[str, dict[str, Any]] = OrderedDict()
_origin_recoveries: dict[str, _RestoredProjectionOrigin] = {}
_repairs: OrderedDict[tuple[str, str, str], float] = OrderedDict()
_navigations: OrderedDict[str, str] = OrderedDict()
_navigation_requests: OrderedDict[tuple[str, str], _NavigationRequest] = OrderedDict()
_invocation_publication_waiters: dict[asyncio.Future[bool], InvocationPublicationCut] = {}
_selector_commits: OrderedDict[str, _SelectorCommitState] = OrderedDict()
_browser_navigation_sequences: OrderedDict[tuple[str, str], int] = OrderedDict()
_BROWSER_NAVIGATION_ID = re.compile(r"nav:browser:([0-9a-f]{32}):([1-9][0-9]{0,15})")
_MAX_NAVIGATION_REQUESTS = 1024
_MAX_WEBSPACES = 256
_MAX_CLIENTS = 32
_MAX_INVOCATION_PUBLICATION_WAITERS = 64
_navigation_gates: weakref.WeakValueDictionary = weakref.WeakValueDictionary()
_UNOBSERVED = object()
_NULLABLE_IDENTITY_FINGERPRINT_FIELDS = frozenset({
    "revision", "source_fingerprint", "policy_fingerprint", "dependencies_fingerprint",
})
_log = logging.getLogger(__name__)


class NavigationSuperseded(RuntimeError):
    code = "navigation_superseded"

    def __init__(self) -> None:
        super().__init__(self.code)


class NavigationIntentConflict(ValueError):
    def __init__(self) -> None:
        super().__init__("navigation_request_identity_conflict")


@dataclass(frozen=True, slots=True)
class _NavigationFailure:
    reason: str
    retained_scenario: str | None


@dataclass(frozen=True, slots=True)
class NavigationTarget:
    scenario_id: str
    home_navigation: bool = False
    set_home: bool = False
    release_expectation: ApplicationReleaseExpectation | None = None
    # Trusted ingress binds this private current-subject witness. It neither
    # enters the public projection nor substitutes for an effect-time check.
    desktop_access: DesktopNavigationAccess | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class _StagedProjection:
    generation: str
    payload_hash: str


@dataclass(frozen=True, slots=True)
class InvocationPublicationCut:
    webspace_id: str
    request_id: str
    scenario_id: str
    stage: _StagedProjection

    def _published(self) -> bool:
        # Called under the convergence lock, after the owning publish step.
        current = _projections.get(self.webspace_id) or {}
        record = _navigation_requests.get((self.webspace_id, self.request_id))
        return (
            _navigations.get(self.webspace_id) == self.request_id
            and record is not None and record.projected and not isinstance(record.settlement, _NavigationFailure)
            and current.get("navigation_id") == self.request_id
            and current.get("scenario_id") == self.scenario_id
            and current.get("generation") == self.stage.generation
            and current.get("payload_hash") == self.stage.payload_hash
            and current.get("complete") is True
            and current.get("_launch_surfaces") is not None
        )

    async def wait(self, *, timeout: float) -> bool:
        """Wait outside the control lane for this exact owner publication."""
        with _lock:
            if self._published():
                return True
            record = _navigation_requests.get((self.webspace_id, self.request_id))
            if (_navigations.get(self.webspace_id) != self.request_id
                    or record is None or record.projected or record.settlement is not None
                    or record.staged_projection != self.stage
                    or len(_invocation_publication_waiters) >= _MAX_INVOCATION_PUBLICATION_WAITERS):
                return False
            future = asyncio.get_running_loop().create_future()
            _invocation_publication_waiters[future] = self
        try:
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            return False
        finally:
            with _lock:
                _invocation_publication_waiters.pop(future, None)


class InvocationPublicationPending(InvocationAdmissionError):
    def __init__(self, publication: InvocationPublicationCut) -> None:
        super().__init__("context_stale", "materialization_rebuilding")
        self.publication = publication


def _resolve_publication_wait(future: asyncio.Future[bool], published: bool) -> None:
    if not future.done():
        future.set_result(published)


def _finish_invocation_publication_waits(webspace: str, request_id: str) -> None:
    """Notify this request's bounded waiters after the committed owner change."""
    for future, cut in tuple(_invocation_publication_waiters.items()):
        if (webspace, request_id) == (cut.webspace_id, cut.request_id):
            _invocation_publication_waiters.pop(future, None)
            try:
                future.get_loop().call_soon_threadsafe(_resolve_publication_wait, future, cut._published())
            except RuntimeError:
                # The requesting loop can close during runtime shutdown.
                pass


@dataclass(frozen=True, slots=True)
class _NavigationRequest:
    target: NavigationTarget | None = None
    settlement: str | _NavigationFailure | None = None
    projected: bool = False
    # The admitted actual runtime witness is distinct from the immutable
    # caller intent (which may have named a not-yet-placed logical edition).
    runtime_authority_digest: str | None = None
    # The immutable request may retain its successful discovery cut. It is
    # useful only for a fresh native recheck under that same registry epoch.
    runtime_authority_component_cut: tuple[int, str] | None = None
    # Exact resolver generation already applied to the live/private document
    # before the owner append and post-append checks. A retry explanation,
    # never a projection publication, selector, or launch authority.
    staged_projection: _StagedProjection | None = None


@dataclass(frozen=True, slots=True)
class NavigationSelectorReceipt:
    """The last confirmed owner selection, separate from the latest intent."""

    webspace_id: str
    request_id: str
    target: NavigationTarget
    # Actual resolved Application identity for a later secondary write.
    # It is not a grant and is not emitted as a public selector status.
    application_id: str | None = None
    application_release_digest: str | None = None
    runtime_authority_digest: str | None = None

    @property
    def overlay_scenario_id(self) -> str | None:
        return None if self.target.home_navigation else self.target.scenario_id


@dataclass(frozen=True, slots=True)
class _SelectorCommitState:
    receipt: NavigationSelectorReceipt
    state: str = "awaiting_write"
    reason: str | None = None
    expected_selection_revision: str | None = None


def _navigation_gate(webspace: str):
    with _lock:
        gate = _navigation_gates.get(webspace)
        if gate is None:
            gate = threading.RLock()
            _navigation_gates[webspace] = gate
        return gate


@contextmanager
def navigation_commit(webspace: str, request_id: str | None):
    """Fence a synchronous durable commit against newer admission on this desktop."""
    if not request_id:
        yield
        return
    with _navigation_gate(webspace):
        if not navigation_can_commit(webspace, request_id):
            raise NavigationSuperseded()
        yield


@asynccontextmanager
async def navigation_gate_async(webspace: str, *, required: bool = True):
    """Acquire the existing native-owner fence without parking the room loop.

    The critical section must remain synchronous: the same thread owns the
    reentrant gate for both the sync owner and its loop callers. Only waiting
    for another thread (e.g. a confirmed selector's SQLite writer) may yield.
    No new lock, admission, grant, or timeout is implied by this adapter.
    """
    if not required:
        yield
        return
    gate = _navigation_gate(webspace)
    started = time.perf_counter()
    while not gate.acquire(blocking=False):
        await asyncio.sleep(0.01)
    waited = (time.perf_counter() - started) * 1000
    try:
        yield
    finally:
        gate.release()
        if waited >= 100:
            _log.info("navigation owner fence wait webspace=%s elapsed_ms=%.3f", webspace, waited)


@asynccontextmanager
async def navigation_commit_async(webspace: str, request_id: str | None):
    """The same commit check after cooperative acquisition on an async owner."""
    async with navigation_gate_async(webspace, required=bool(request_id)):
        if request_id and not navigation_can_commit(webspace, request_id):
            raise NavigationSuperseded()
        yield


async def navigation_fenced_call(webspace: str, operation, /, *args, **kwargs):
    """Execute an existing synchronous, fence-aware receipt/status operation."""
    async with navigation_gate_async(webspace):
        return operation(*args, **kwargs)


def _identity_snapshot(value: Any) -> dict[str, Any]:
    """Detach the small identity receipt while still on its YDoc owner.

    Persisted room bootstrap supplies shallow dicts containing native nested
    YMap/YArray values. Never retain those thread-bound objects in this cache.
    Unknown non-JSON values refuse rather than becoming string identities.
    """
    def native_json(item: Any) -> Any:
        from y_py import YArray, YMap

        if isinstance(item, (YMap, YArray)):
            return json.loads(item.to_json())
        raise TypeError(f"Unsupported projection identity value: {type(item).__name__}")

    return json.loads(json.dumps(dict(value or {}), default=native_json, allow_nan=False))


def detach_projection_contract(contract: Mapping[str, Any]) -> dict[str, Any]:
    """Capture only the strict, JSON-safe fields consumed by publication."""
    result = {key: contract.get(key) for key in (
        "generation", "scenario_id", "complete", "payload_hash", "navigation_id",
    )}
    result["identity"] = _identity_snapshot(contract.get("identity"))
    return json.loads(json.dumps(result, allow_nan=False))


def _matches_room_identity(expected: Mapping[str, Any], observed: Mapping[str, Any]) -> bool:
    # The YMap reconciler skips absent entries whose expected value is null.
    # Accept only those omissions from the private resolver identity.
    omitted = expected.keys() - observed.keys()
    return (
        omitted <= _NULLABLE_IDENTITY_FINGERPRINT_FIELDS
        and all(expected[key] is None for key in omitted)
        and all(expected.get(key, _UNOBSERVED) == value for key, value in observed.items())
    )


def claim_navigation(
    webspace: str, request_id: str, *, target: NavigationTarget | None = None,
) -> bool:
    """Fence at admission, before asynchronous identity or source resolution."""
    with _navigation_gate(webspace), _lock:
        key = (webspace, request_id)
        if key in _navigation_requests and _navigations.get(webspace) != request_id:
            return False
        prior = _navigation_requests.get(key)
        if prior is not None and isinstance(prior.settlement, _NavigationFailure):
            # A terminal attempt must be observed or retried with a new ID.
            return False
        if prior is not None and target is not None and prior.target is not None and prior.target != target:
            raise NavigationIntentConflict()
        browser_intent = _BROWSER_NAVIGATION_ID.fullmatch(request_id)
        if browser_intent:
            stream, sequence_text = browser_intent.groups()
            stream_key = (webspace, stream)
            sequence = int(sequence_text)
            # WS and HTTP can reverse two intents from the same browser document.
            # Older clients and independent documents retain arrival ordering.
            if sequence < _browser_navigation_sequences.get(stream_key, 0):
                return False
            _browser_navigation_sequences[stream_key] = sequence
            _browser_navigation_sequences.move_to_end(stream_key)
            while len(_browser_navigation_sequences) > _MAX_NAVIGATION_REQUESTS:
                _browser_navigation_sequences.popitem(last=False)
        if webspace not in _navigations and len(_navigations) >= _MAX_WEBSPACES:
            # Do not evict an unfinished intent to admit unrelated pressure.
            # Dropped history is never permission for a late worker to commit.
            retired = next((
                space for space, current in _navigations.items()
                if (record := _navigation_requests.get((space, current))) is not None
                and (record.settlement is not None or record.projected)
            ), None)
            if retired is None:
                return False
            _navigations.pop(retired)
        _navigation_requests[key] = (
            replace(prior, target=prior.target or target) if prior is not None
            else _NavigationRequest(target=target)
        )
        _navigation_requests.move_to_end(key)
        previous_request = _navigations.get(webspace)
        _navigations[webspace] = request_id
        _navigations.move_to_end(webspace)
        if previous_request and previous_request != request_id:
            _finish_invocation_publication_waits(webspace, previous_request)
        while len(_navigation_requests) > _MAX_NAVIGATION_REQUESTS:
            retired = next((candidate for candidate in _navigation_requests
                            if _navigations.get(candidate[0]) != candidate[1]), None)
            if retired is None:
                break
            _navigation_requests.pop(retired)
        return True


def navigation_is_current(webspace: str, request_id: str) -> bool:
    with _lock:
        return _navigations.get(webspace) == request_id


def navigation_request_known(webspace: str, request_id: str) -> bool:
    with _lock:
        return (webspace, request_id) in _navigation_requests


def navigation_request_projected(webspace: str, request_id: str | None) -> bool:
    """The accepted request already reached an actual owner publication.

    This is not a current ready/authority decision. A later observation must
    still qualify the exact current contract, or report that it cannot.
    """
    with _lock:
        record = _navigation_requests.get((webspace, request_id)) if request_id else None
        return bool(record is not None and record.projected)


def navigation_target(webspace: str, request_id: str | None) -> NavigationTarget | None:
    with _lock:
        record = _navigation_requests.get((webspace, request_id)) if request_id else None
        return record.target if record is not None else None


def navigation_runtime_authority_digest(webspace: str, request_id: str | None) -> str | None:
    with _lock:
        record = _navigation_requests.get((webspace, request_id)) if request_id else None
        return record.runtime_authority_digest if record is not None else None


def navigation_runtime_authority_component_cut(
    webspace: str, request_id: str | None,
) -> tuple[int, str] | None:
    with _lock:
        record = _navigation_requests.get((webspace, request_id)) if request_id else None
        return record.runtime_authority_component_cut if record is not None else None


def stage_navigation_generation(webspace: str, request_id: str, contract: Mapping[str, Any]) -> bool:
    """Remember the exact resolver target only while its bound Open is pending."""
    generation, scenario_id = contract.get("generation"), contract.get("scenario_id")
    payload_hash = contract.get("payload_hash")
    if (not isinstance(generation, str) or not 1 <= len(generation) <= 200
            or contract.get("navigation_id") != request_id or contract.get("complete") is not True
            or not isinstance(payload_hash, str) or not payload_hash):
        return False
    with _lock:
        key = (webspace, request_id)
        record = _navigation_requests.get(key)
        if (_navigations.get(webspace) != request_id or record is None or record.projected
                or record.settlement is not None or record.target is None
                or record.target.release_expectation is None or record.target.scenario_id != scenario_id):
            return False
        try:
            require_navigation_release_identity(webspace, request_id, scenario_id, contract.get("identity"))
        except ApplicationReleaseChanged:
            # The normal owner barriers still reject the changed release.
            # It must not be described as this request's exact pending cut.
            return False
        staged = _StagedProjection(generation, payload_hash)
        if record.staged_projection != staged:
            _navigation_requests[key] = replace(record, staged_projection=staged)
            if record.staged_projection is not None:
                _finish_invocation_publication_waits(webspace, request_id)
        return True


def bind_navigation_runtime_authority(webspace: str, request_id: str, scenario_id: str,
                                      digest: str, *, component_cut: tuple[int, str] | None = None) -> str:
    """Bind the verified post-effect owner cut once, under current admission."""
    with navigation_commit(webspace, request_id), _lock:
        key = (webspace, request_id)
        record = _navigation_requests[key]
        if isinstance(record.settlement, _NavigationFailure):
            raise NavigationSuperseded()
        if (record.target is None or record.target.release_expectation is None
                or record.target.scenario_id != scenario_id or not isinstance(digest, str)
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
                or record.runtime_authority_digest not in (None, digest)):
            raise ApplicationReleaseChanged()
        if component_cut is not None and (
            not isinstance(component_cut, tuple) or len(component_cut) != 2
            or type(component_cut[0]) is not int or component_cut[0] < 0
            or not isinstance(component_cut[1], str) or not component_cut[1]
        ):
            raise ApplicationReleaseChanged()
        _navigation_requests[key] = replace(
            record, runtime_authority_digest=digest,
            runtime_authority_component_cut=component_cut or record.runtime_authority_component_cut,
        )
        return digest


def require_navigation_release_identity(
    webspace: str, request_id: str | None, scenario_id: str | None, identity: Any,
) -> None:
    """Check a bound Open's actual resolver identity, not its caller metadata."""
    with _lock:
        record = _navigation_requests.get((webspace, request_id)) if request_id else None
    target = record.target if record else None
    if target is None or target.release_expectation is None:
        return
    if (scenario_id != target.scenario_id or not isinstance(identity, Mapping)
            or identity.get("schema") != "adaos.materialization.identity.v1"
            or identity.get("webspace_id") != webspace or identity.get("scenario_id") != scenario_id):
        raise ApplicationReleaseChanged()
    target.release_expectation.require(identity.get("application_id"), identity.get("application_release_digest"))
    bound = record.runtime_authority_digest
    if (bound is not None and identity.get("runtime_authority_digest") != bound
            or bound is None and target.release_expectation.runtime_authority_digest is not None):
        raise ApplicationReleaseChanged()


@contextmanager
def navigation_status_write(webspace: str, request_id: str):
    """Serialize diagnostic settlement with admission, including failures."""
    with _navigation_gate(webspace):
        yield navigation_is_current(webspace, request_id)


def navigation_can_commit(webspace: str, request_id: str) -> bool:
    with _lock:
        if _navigations.get(webspace) != request_id:
            return False
        record = _navigation_requests.get((webspace, request_id))
        return record is not None and not (
            isinstance(record.settlement, _NavigationFailure)
            and record.settlement.reason in {"navigation_commit_failed", "navigation_registry_unavailable"}
        )


def confirm_navigation_selection(
    webspace: str, request_id: str, scenario_id: str,
    *, identity: Mapping[str, Any] | None = None,
) -> NavigationSelectorReceipt | None:
    """Record the selector only after confirmed owner commit or verified no-op."""
    with navigation_commit(webspace, request_id), _lock:
        record = _navigation_requests[(webspace, request_id)]
        if isinstance(record.settlement, _NavigationFailure):
            raise NavigationSuperseded()
        if record.target is None:
            # Internal unbound legacy callers cannot mint a Workspace selector.
            return None
        if record.target.scenario_id != scenario_id:
            raise NavigationIntentConflict()
        expectation = record.target.release_expectation
        application_id = (identity or {}).get("application_id")
        release_digest = (identity or {}).get("application_release_digest")
        if expectation is not None:
            if identity is not None and not expectation.matches(application_id, release_digest):
                raise ApplicationReleaseChanged()
            application_id, release_digest = expectation.application_id, expectation.release_digest
        if bool(application_id) != bool(release_digest):
            raise ApplicationReleaseChanged()
        receipt = NavigationSelectorReceipt(
            webspace, request_id, record.target, application_id, release_digest,
            (identity or {}).get("runtime_authority_digest") or record.runtime_authority_digest,
        )
        existing = _selector_commits.get(webspace)
        if existing is None or existing.receipt != receipt:
            _selector_commits[webspace] = _SelectorCommitState(receipt)
        _selector_commits.move_to_end(webspace)
        while len(_selector_commits) > _MAX_WEBSPACES:
            _selector_commits.popitem(last=False)
        return receipt


@contextmanager
def navigation_selector_write(receipt: NavigationSelectorReceipt):
    """Fence secondary persistence by the last actual commit, not MRU intent.

    A newer pending/rejected intent does not change the committed selection.
    A newer actual selection invalidates the old persistence receipt.
    """
    with _navigation_gate(receipt.webspace_id):
        with _lock:
            current = _selector_commits.get(receipt.webspace_id)
            if current is None or current.receipt != receipt:
                raise NavigationSuperseded()
        yield


def mark_navigation_selector_persistence(
    receipt: NavigationSelectorReceipt, state: str, *, reason: str | None = None,
    expected_selection_revision: str | None = None,
) -> bool:
    if state not in {"ready", "deferred", "failed"}:
        raise ValueError("invalid navigation selector persistence state")
    with _navigation_gate(receipt.webspace_id), _lock:
        current = _selector_commits.get(receipt.webspace_id)
        if current is None or current.receipt != receipt:
            return False
        _selector_commits[receipt.webspace_id] = replace(
            current, state=state, reason=reason, expected_selection_revision=expected_selection_revision,
        )
        return True


def navigation_selector_persistence(
    webspace: str, request_id: str | None = None, *, workspace_selection_revision: str | None = None,
) -> dict[str, Any] | None:
    with _lock:
        current = _selector_commits.get(webspace)
        if current is None or (request_id is not None and current.receipt.request_id != request_id):
            return None
        if (workspace_selection_revision is not None and current.expected_selection_revision is not None
                and current.expected_selection_revision != workspace_selection_revision):
            return None
        receipt = current.receipt
        return {
            "request_id": receipt.request_id,
            "scenario_id": receipt.target.scenario_id,
            "home_navigation": receipt.target.home_navigation,
            "set_home": receipt.target.set_home,
            "state": current.state,
            "pending": current.state in {"awaiting_write", "deferred"},
            **({"reason": current.reason} if current.reason else {}),
        }


@contextmanager
def navigation_selector_override(webspace: str):
    """An explicit non-navigation owner write supersedes older deferred selectors."""
    with _navigation_gate(webspace):
        yield
        with _lock:
            previous = _selector_commits.pop(webspace, None)
            if previous is not None and _navigations.get(webspace) == previous.receipt.request_id:
                _navigations.pop(webspace, None)


@contextmanager
def navigation_selector_recovery(webspace: str):
    """Reserve addressed recovery before a newer local selector can commit."""
    with _navigation_gate(webspace):
        with _lock:
            current = _selector_commits.get(webspace)
            available = current is None or current.state == "failed"
        yield available


def observed_room_projection(webspace: str, scenario_id: str) -> dict[str, Any] | None:
    """Observe a complete room projection after its transport attaches."""
    with _lock:
        receipt = _projections.get(webspace)
        if receipt is None or receipt.get("scenario_id") != scenario_id or receipt.get("complete") is not True:
            return None
        return detach_projection_contract(receipt)


def retained_projection_contract(webspace: str, scenario_id: str) -> dict[str, Any] | None:
    """Observe the private resolver's current projection for a Desktop reopen."""
    with _lock:
        receipt = _projections.get(webspace)
        if (receipt is None or receipt.get("scenario_id") != scenario_id
                or receipt.get("complete") is not True or receipt.get("_launch_surfaces") is None):
            return None
        return detach_projection_contract(receipt)


def complete_retained_navigation(
    webspace: str, request_id: str, scenario_id: str, *,
    expected_projection: Mapping[str, Any] | None = None,
) -> bool | None:
    """Complete a Core-validated no-op reopen without inventing a new payload.

    A Desktop reopen supplies the qualified projection used for access
    revalidation. A changed projection returns None so the current intent
    can materialize through the ordinary owner path.
    """
    with _navigation_gate(webspace), _lock:
        key = (webspace, request_id)
        record = _navigation_requests.get(key)
        if (not scenario_id or _navigations.get(webspace) != request_id or record is None
                or isinstance(record.settlement, _NavigationFailure)):
            return False
        if record.target is not None and record.target.scenario_id != scenario_id:
            return False
        if (expected_projection is not None
                and retained_projection_contract(webspace, scenario_id) != expected_projection):
            return None
        _navigation_requests[key] = replace(record, settlement=scenario_id)
        _finish_invocation_publication_waits(webspace, request_id)
        return True


def reject_navigation_before_materialization(
    webspace: str, request_id: str, *, previous_scenario: str | None = None,
    registry_unavailable: bool = False,
) -> bool:
    """Settle a rejected preflight without publishing or selecting its target.

    The caller may nominate the unchanged previous selector only before any
    materialization or selector commit. Retention additionally requires the
    Core's complete publication for that selector. A rejection never supplies
    launch metadata or changes the latest navigation fence.
    """
    with _navigation_gate(webspace), _lock:
        if _navigations.get(webspace) != request_id:
            return False
        key = (webspace, request_id)
        record = _navigation_requests.get(key)
        if record is None or (isinstance(record.settlement, _NavigationFailure)
                              and record.settlement.reason == "navigation_commit_failed"):
            return False
        published = _projections.get(webspace) or {}
        retained = (
            previous_scenario if previous_scenario
            and published.get("complete") is True
            and published.get("scenario_id") == previous_scenario else None
        )
        reason = (
            "navigation_registry_unavailable"
            if registry_unavailable and retained is None and record.staged_projection is None and not record.projected
            else "navigation_rejected"
        )
        _navigation_requests[key] = replace(record, settlement=_NavigationFailure(reason, retained), staged_projection=None)
        _finish_invocation_publication_waits(webspace, request_id)
        return True


def fail_navigation_commit(webspace: str, request_id: str) -> bool:
    """A failed/uncertain commit is terminal; late work cannot publish it."""
    with _navigation_gate(webspace), _lock:
        if _navigations.get(webspace) != request_id:
            return False
        key = (webspace, request_id)
        record = _navigation_requests.get(key)
        if record is None:
            return False
        _navigation_requests[key] = replace(
            record, settlement=_NavigationFailure("navigation_commit_failed", None), staged_projection=None,
        )
        _finish_invocation_publication_waits(webspace, request_id)
        return True


def current_navigation_fence(webspace: str) -> str | None:
    """Return the navigation identity a background projection must preserve.

    A live navigation claim wins over the last published projection. The
    published fallback also fences refreshes that began before the first
    navigation command handled after a Core restart.
    """
    with _lock:
        claimed = str(_navigations.get(webspace) or "").strip()
        if claimed:
            return claimed
        published = _projections.get(webspace) or {}
        return str(published.get("navigation_id") or "").strip() or None


def runtime_refresh_basis(webspace: str) -> dict[str, Any]:
    """A background refresh observations cut, not a new navigation admission.

    A persisted navigation ID is still a valid fence after restart, although
    its historical request no longer exists in the current process.
    """
    with _lock:
        current = current_navigation_projection(webspace)
        published = _projections.get(webspace) or {}
        return {
            "ready": current["ready"],
            "reason": current["reason"],
            "scenario_id": current["scenario_id"],
            "navigation_fence": current_navigation_fence(webspace),
            "generation": published.get("generation"),
        }


@dataclass(frozen=True, slots=True)
class _RestoredProjectionOrigin:
    generation: str
    payload_hash: str
    navigation_fence: str | None


@contextmanager
def restore_projection_origin(webspace: str, scenario_id: str):
    """Reserve one resolver refresh for a restored projection's exact cut."""
    recovery = None
    with _lock:
        basis = runtime_refresh_basis(webspace)
        published = _projections.get(webspace) or {}
        if (basis["ready"] and basis["scenario_id"] == scenario_id and basis["generation"]
                and published.get("complete") is True and published.get("payload_hash")
                and published.get("_launch_surfaces") is None and webspace not in _origin_recoveries):
            recovery = _RestoredProjectionOrigin(
                basis["generation"], published["payload_hash"], basis["navigation_fence"],
            )
            _origin_recoveries[webspace] = recovery
    try:
        yield basis if recovery is not None else None
    finally:
        with _lock:
            if recovery is not None and _origin_recoveries.get(webspace) is recovery:
                _origin_recoveries.pop(webspace, None)


@contextmanager
def runtime_refresh_status_write(webspace: str, expected_fence: str | None):
    """Serialize refresh status/apply with a newer navigation claim."""
    with _navigation_gate(webspace):
        yield current_navigation_fence(webspace) == expected_fence


@asynccontextmanager
async def runtime_refresh_status_write_async(webspace: str, expected_fence: str | None):
    """Cooperative acquisition, then the same exact refresh fence observation."""
    async with navigation_gate_async(webspace):
        yield current_navigation_fence(webspace) == expected_fence


def recent_confirmed_navigation_targets(webspace: str, *, limit: int = 8) -> tuple[str, ...]:
    """Bounded completed navigation history. Never an execution/readiness fact."""
    if limit <= 0:
        return ()
    result = []
    with _lock:
        for (space, _), record in reversed(_navigation_requests.items()):
            if (space != webspace or record.target is None
                    or isinstance(record.settlement, _NavigationFailure)
                    or not (record.projected or isinstance(record.settlement, str))):
                continue
            scenario = record.target.scenario_id
            if scenario not in result:
                result.append(scenario)
            if len(result) >= min(int(limit), 32):
                break
    return tuple(result)


def current_navigation_projection(webspace: str) -> dict[str, Any]:
    """Snapshot one stable navigation identity and its projected scenario."""
    with _lock:
        claimed = str(_navigations.get(webspace) or "").strip() or None
        published = _projections.get(webspace) or {}
        published_navigation = str(published.get("navigation_id") or "").strip() or None
        scenario_id = str(published.get("scenario_id") or "").strip() or None
        record = _navigation_requests.get((webspace, claimed)) if claimed else None
        settlement = record.settlement if record is not None else None
        if isinstance(settlement, _NavigationFailure):
            retained = (settlement.retained_scenario is not None
                        and settlement.retained_scenario == scenario_id
                        and published.get("complete") is True)
            return {
                "ready": retained,
                "reason": f"{settlement.reason}_retained" if retained else settlement.reason,
                "request_id": claimed,
                "scenario_id": scenario_id if retained else None,
            }
        if claimed and claimed != published_navigation:
            retained_scenario = settlement
            if retained_scenario and (
                not published or (published.get("complete") is True and scenario_id == retained_scenario)
            ):
                return {"ready": True, "reason": "retained_projection", "request_id": claimed,
                        "scenario_id": retained_scenario}
            return {
                "ready": False,
                "reason": "navigation_in_progress",
                "request_id": claimed,
                "scenario_id": None,
            }
        if published and published.get("complete") is not True:
            return {"ready": False, "reason": "projection_incomplete",
                    "request_id": claimed or published_navigation, "scenario_id": None}
        if claimed and record is not None and record.target is not None and scenario_id != record.target.scenario_id:
            return {"ready": False, "reason": "navigation_target_mismatch",
                    "request_id": claimed, "scenario_id": None}
        return {
            "ready": True,
            "reason": "projected_navigation" if scenario_id else "no_projection",
            "request_id": claimed or published_navigation,
            "scenario_id": scenario_id,
        }


def committed_navigation_contract(webspace: str, request_id: str, scenario_id: str) -> dict[str, Any] | None:
    """One exact current convergence cut for transport-only republication.

    A retained previous scenario, pending intent and a complete receipt for
    another navigation are not an exact committed-navigation observation.
    """
    with _lock:
        current = current_navigation_projection(webspace)
        receipt = _projections.get(webspace) or {}
        if (not current.get("ready") or current.get("reason") != "projected_navigation"
                or current.get("request_id") != request_id or current.get("scenario_id") != scenario_id
                or receipt.get("navigation_id") != request_id or receipt.get("scenario_id") != scenario_id
                or receipt.get("complete") is not True or not receipt.get("generation") or not receipt.get("payload_hash")):
            return None
        return detach_projection_contract(receipt)


@dataclass(frozen=True, slots=True)
class MaterializationLaunchObservation:
    webspace_id: str
    scenario_id: str
    generation: str
    materialization_digest: str
    user_id: str
    guest_shared: bool
    application_id: str | None
    application_release_digest: str | None
    launcher: MaterializedLauncher | None
    runtime_authority_digest: str | None = None


def publish(
    webspace: str, contract: Mapping[str, Any], *,
    launch_surfaces: list[dict[str, str]] | None | object = _UNOBSERVED,
    require_launch_surfaces: bool = False,
) -> None:
    generation = str(contract.get("generation") or "")
    if not generation:
        if require_launch_surfaces:
            raise ValueError("materialization_generation_missing")
        return
    identity = _identity_snapshot(contract.get("identity"))
    trusted_surfaces: tuple[MaterializedLauncher, ...] | None = None
    if (
        isinstance(launch_surfaces, list) and len(launch_surfaces) <= MAX_LAUNCH_SURFACES
        and contract.get("complete") is True
        and identity.get("schema") == "adaos.materialization.identity.v1"
        and identity.get("webspace_id") == webspace
        and identity.get("scenario_id") == contract.get("scenario_id")
        and bool(contract.get("payload_hash"))
    ):
        try:
            trusted_surfaces = tuple(MaterializedLauncher.from_mapping(item) for item in launch_surfaces)
        except (TypeError, ValueError):
            # A malformed private receipt cannot be promoted into an
            # invocation authority. Ordinary projection publication remains.
            trusted_surfaces = None
    if require_launch_surfaces and trusted_surfaces is None:
        raise ValueError("materialization_origin_unqualified")
    with _lock:
        navigation_id = contract.get("navigation_id")
        bound = _navigation_requests.get((webspace, navigation_id)) if navigation_id else None
        if (launch_surfaces is _UNOBSERVED and bound is not None and not bound.projected
                and bound.staged_projection is not None and bound.settlement is None
                and _navigations.get(webspace) == navigation_id):
            # A room observer may already see the exact staged YDoc while
            # the owner append/check is still running. Its bootstrap report
            # cannot retire the pending resolver receipt.
            return
        if (bound is not None and not bound.projected and bound.settlement is None
                and contract.get("complete") is True and _navigations.get(webspace) == navigation_id):
            require_navigation_release_identity(webspace, navigation_id, contract.get("scenario_id"), identity)
        previous = _projections.get(webspace, {})
        clients = previous.get("clients", {}) if previous.get("generation") == generation else {}
        prior_surfaces = previous.get("_launch_surfaces")
        superseded_navigation_id = None
        # A persisted room may re-observe the exact receipt. The private
        # identity stays intact so existing launch references keep their digest.
        if (
            launch_surfaces is _UNOBSERVED
            and prior_surfaces is not None
            and contract.get("complete") is True
            and previous.get("generation") == generation
            and previous.get("scenario_id") == contract.get("scenario_id")
            and previous.get("payload_hash") == contract.get("payload_hash")
            and previous.get("navigation_id") == contract.get("navigation_id")
            and _matches_room_identity(previous["identity"], identity)
        ):
            identity = previous["identity"]
            trusted_surfaces = prior_surfaces
            superseded_navigation_id = previous.get("_superseded_navigation_id")
        _projections[webspace] = {
            "generation": generation,
            "scenario_id": contract.get("scenario_id"),
            "complete": contract.get("complete") is True,
            "payload_hash": contract.get("payload_hash"),
            "navigation_id": contract.get("navigation_id"),
            "identity": identity,
            "published_at": previous.get("published_at", time.time()) if previous.get("generation") == generation else time.time(),
            "clients": clients,
            "_launch_surfaces": trusted_surfaces,
            "_superseded_navigation_id": superseded_navigation_id,
        }
        _projections.move_to_end(webspace)
        navigation_id = contract.get("navigation_id")
        if navigation_id and _navigations.get(webspace) == navigation_id and contract.get("complete") is True:
            key = (webspace, navigation_id)
            record = _navigation_requests.get(key)
            if (record is not None and not isinstance(record.settlement, _NavigationFailure)
                    and (record.target is None or record.target.scenario_id == contract.get("scenario_id"))):
                # Retiring completed admission history must not depend on a
                # still-resident projection. Projection and navigation caches
                # have separate eviction lifecycles.
                _navigation_requests[key] = replace(record, projected=True, staged_projection=None)
                _finish_invocation_publication_waits(webspace, navigation_id)
        while len(_projections) > _MAX_WEBSPACES:
            evicted, _ = _projections.popitem(last=False)
            _origin_recoveries.pop(evicted, None)


def workspace_selection_can_retire_navigation(webspace: str, request_id: str) -> bool:
    """A refused selector or a terminal confirmed request cannot still publish."""
    with _lock:
        selector = _selector_commits.get(webspace)
        if _navigations.get(webspace) != request_id:
            return False
        record = _navigation_requests.get((webspace, request_id))
        if selector is None or selector.receipt.request_id != request_id:
            # Registry preflight runs before any selector or placement write.
            # The native Workspace can recover once the registry is prepared.
            return bool(record is not None and isinstance(record.settlement, _NavigationFailure)
                        and record.settlement.reason == "navigation_registry_unavailable"
                        and (selector is None or selector.state in {"ready", "failed"}))
        return selector.state == "failed" or (
            selector.state == "ready" and record is not None
            and (record.projected or record.settlement is not None)
        )


def publish_workspace_selection(
    webspace: str, contract: Mapping[str, Any], *, launch_surfaces: list[dict[str, str]] | None,
    previous_basis: Mapping[str, Any], settled_request: str | None,
) -> None:
    """Publish the native selection after the caller has reserved its owner cut."""
    if contract.get("navigation_id"):
        raise ValueError("invalid_workspace_selection_projection")
    with _navigation_gate(webspace), _lock:
        if runtime_refresh_basis(webspace) != previous_basis or _navigations.get(webspace) != settled_request:
            raise NavigationSuperseded()
        selector = _selector_commits.get(webspace)
        if settled_request is None:
            if not previous_basis["ready"] or (selector is not None and selector.state in {"awaiting_write", "deferred"}):
                raise NavigationSuperseded()
        elif not workspace_selection_can_retire_navigation(webspace, settled_request):
            raise NavigationSuperseded()
        superseded_navigation = settled_request or (_projections.get(webspace) or {}).get("_superseded_navigation_id")
        publish(webspace, contract, launch_surfaces=launch_surfaces, require_launch_surfaces=True)
        _projections[webspace]["_superseded_navigation_id"] = superseded_navigation
        # Retire the older active fence. Its completed request history remains
        # available and the new Workspace projection has no Open request.
        _navigations.pop(webspace, None)
        _selector_commits.pop(webspace, None)


def workspace_selection_replaced_navigation(webspace: str, request_id: str) -> bool:
    with _lock:
        current = _projections.get(webspace) or {}
        return bool(request_id and _navigations.get(webspace) is None and current.get("complete") is True
                    and current.get("_superseded_navigation_id") == request_id)


def acknowledge(webspace: str, client: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
    with _lock:
        current = _projections.get(webspace)
        if not current or any(not current.get(key) or receipt.get(key) != current[key]
                              for key in ("generation", "scenario_id", "payload_hash")):
            request_id = _navigations.get(webspace)
            pending = (_navigation_requests.get((webspace, request_id))
                       if request_id and receipt.get("navigation_id") == request_id else None)
            staged = pending.staged_projection if pending is not None else None
            if (staged is not None and pending.settlement is None and not pending.projected
                    and pending.target is not None and pending.target.scenario_id == receipt.get("scenario_id")
                    and receipt.get("complete") is True and receipt.get("generation") == staged.generation
                    and receipt.get("payload_hash") == staged.payload_hash):
                return {"ok": False, "error": "materialization_rebuilding", "generation": staged.generation}
            if not current:
                return {"ok": False, "error": "projection_not_published"}
            return {"ok": False, "error": "projection_identity_mismatch", "generation": current["generation"]}
        if receipt.get("complete") is not True:
            return {"ok": False, "error": "projection_incomplete"}
        clients = current["clients"]
        clients[client[:256]] = {"state": "applied", "applied_at": time.time(), "generation": current["generation"]}
        while len(clients) > _MAX_CLIENTS:
            clients.pop(next(iter(clients)))
        return {"ok": True, "state": "applied", "generation": current["generation"]}


def snapshot(webspace: str) -> dict[str, Any]:
    with _lock:
        value = copy.deepcopy({
            key: item for key, item in _projections.get(webspace, {}).items()
            if key not in {"_launch_surfaces", "_superseded_navigation_id"}
        })
    value["state"] = "applied" if value.get("clients") else "awaiting_client" if value else "unpublished"
    return value


def projection_matches_observation(webspace: str, observed: Mapping[str, Any]) -> bool:
    """Compare the published identity without copying client observations."""
    with _lock:
        current = _projections.get(webspace) or {}
        return all(current.get(field) == observed.get(field) for field in
                   ("generation", "scenario_id", "navigation_id", "complete", "payload_hash"))


def invocation_surface(
    webspace: str, generation: str, scenario_id: str, *,
    modal_id: str | None = None, launcher_id: str | None = None,
    committed_navigation_id: str | None = None,
    superseded_rebuild_id: str | None = None,
    expected_publication: InvocationPublicationCut | None = None,
) -> MaterializationLaunchObservation:
    """Read one actual resolver publication, never browser/room metadata.

    A persisted room without a Core resolver receipt remains explicitly
    unqualified for launch admission. The caller must separately verify its
    authenticated principal, actual Application owner and current policy.
    """
    with _lock:
        if expected_publication is not None and (
            (webspace, generation, scenario_id) != (
                expected_publication.webspace_id, expected_publication.stage.generation, expected_publication.scenario_id,
            ) or not expected_publication._published()
        ):
            raise InvocationAdmissionError("context_stale", "materialization_changed")
        current = _projections.get(webspace)
        if current is None or current.get("generation") != generation or current.get("scenario_id") != scenario_id:
            request_id = _navigations.get(webspace)
            pending = _navigation_requests.get((webspace, request_id)) if request_id else None
            if (pending is not None and not pending.projected and pending.settlement is None
                    and pending.staged_projection is not None and pending.staged_projection.generation == generation
                    and pending.target is not None
                    and pending.target.scenario_id == scenario_id
                    and committed_navigation_id in (None, request_id)):
                # The exact observed new render can wait for its own commit.
                # Arbitrary/old generations cannot use this retry condition,
                # and no launch or grant is issued until actual publication.
                raise InvocationPublicationPending(InvocationPublicationCut(
                    webspace, request_id, scenario_id, pending.staged_projection,
                ))
        if current is None:
            raise InvocationAdmissionError("context_missing", "materialization_unpublished")
        if current.get("generation") != generation or current.get("scenario_id") != scenario_id:
            raise InvocationAdmissionError("context_stale", "materialization_changed")
        navigation = current_navigation_projection(webspace)
        if not navigation["ready"] or navigation["scenario_id"] != scenario_id:
            raise InvocationAdmissionError("context_stale", "navigation_pending")
        if committed_navigation_id is not None and (
            navigation["reason"] != "projected_navigation"
            or navigation["request_id"] != committed_navigation_id
            or current.get("navigation_id") != committed_navigation_id
            or current.get("complete") is not True
        ):
            # A scenario switch may still be doing post-publication work.
            # Only its own committed resolver receipt qualifies, not the
            # previous retained scenario or an earlier navigation.
            raise InvocationAdmissionError("context_stale", "materialization_rebuilding")
        if superseded_rebuild_id is not None and not workspace_selection_replaced_navigation(webspace, superseded_rebuild_id):
            raise InvocationAdmissionError("context_stale", "materialization_rebuilding")
        surfaces = current.get("_launch_surfaces")
        if surfaces is None:
            recovery = _origin_recoveries.get(webspace)
            if (recovery is not None and recovery.generation == generation
                    and recovery.payload_hash == current.get("payload_hash")
                    and recovery.navigation_fence == current_navigation_fence(webspace)):
                raise InvocationAdmissionError("context_stale", "materialization_rebuilding")
            raise InvocationAdmissionError("context_missing", "materialization_origin_unqualified")
        identity = current["identity"]
        launcher = None
        if modal_id:
            matches = [
                item for item in surfaces if item.modal_id == modal_id
                and (launcher_id is None or item.launcher_id == launcher_id)
            ]
            if len(matches) != 1:
                raise InvocationAdmissionError(
                    "context_ambiguous" if matches else "context_missing",
                    "modal_launcher_ambiguous" if matches else "modal_launcher_missing",
                )
            launcher = matches[0]
        elif launcher_id is not None:
            raise InvocationAdmissionError("authority_invalid", "modal_identity_missing")
        digest = canonical_payload_digest({
            "generation": generation, "payload_hash": current["payload_hash"],
            "identity": identity, "launcher": launcher.to_dict() if launcher else None,
        })
        user_id = str(identity.get("user_id") or "")
        return MaterializationLaunchObservation(
            webspace_id=webspace, scenario_id=scenario_id, generation=generation,
            materialization_digest=digest, user_id=user_id,
            guest_shared=user_id == "guest" and not identity.get("roles") and not identity.get("data_binding"),
            application_id=identity.get("application_id"),
            application_release_digest=identity.get("application_release_digest"),
            launcher=launcher,
            runtime_authority_digest=identity.get("runtime_authority_digest"),
        )


def admit_repair(webspace: str, client: str, generation: str) -> bool:
    """Permit one recovery per client/generation in a bounded failure window."""
    key = (webspace, client[:256], generation[:256])
    now = time.monotonic()
    with _lock:
        previous = _repairs.get(key)
        if previous is not None and now - previous < 120.0:
            return False
        _repairs[key] = now
        _repairs.move_to_end(key)
        while len(_repairs) > 1024:
            _repairs.popitem(last=False)
    return True
