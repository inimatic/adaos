from __future__ import annotations

import asyncio
import inspect
import time
from dataclasses import dataclass, replace
from typing import Any, Awaitable, Callable, Mapping, TYPE_CHECKING

from adaos.domain.application import (
    ApplicationContractError, ApplicationReleaseChanged, ApplicationReleaseExpectation, RuntimeSelection,
)
from adaos.services.runtime_executor import run_runtime_interactive

from .state import WebspaceTaskState

if TYPE_CHECKING:
    from adaos.services.applications.runtime_channel import RuntimePlacementReceipt
    from adaos.services.applications.runtime_selection import RuntimeAuthorityObservation
    from adaos.services.desktop_access import DesktopNavigationAccess, DesktopPrincipal


@dataclass(frozen=True)
class ScenarioSwitchRequest:
    webspace_id: str
    scenario_id: str
    set_home: bool
    wait_for_rebuild: bool
    request_id: str | None
    request_source: str | None
    request_client: str | None
    release_expectation: ApplicationReleaseExpectation | None = None


@dataclass(frozen=True)
class ScenarioSwitchDecision:
    action: str
    reason: str | None = None


@dataclass(frozen=True)
class ScenarioSwitchOperations:
    """Explicit runtime dependencies used by one scenario-switch transaction."""

    task_state: WebspaceTaskState
    log: Any
    workspace_index: Any
    describe_operational_state: Callable[..., Any]
    describe_rebuild_state: Callable[..., Any]
    record_timing: Callable[..., Any]
    materialization_scenario_from_rebuild_state: Callable[..., Any]
    read_effective_materialization_scenario: Callable[..., Any]
    scenario_switch_mode: Callable[..., Any]
    copy_timing_map: Callable[..., Any]
    derive_phase_timings: Callable[..., Any]
    finalize_timing_map: Callable[..., Any]
    scenario_exists_for_switch: Callable[..., Any]
    set_rebuild_status: Callable[..., Any]
    set_rebuild_status_if_current: Callable[..., Any]
    sync_webspace_listing_target: Callable[..., Any]
    schedule_scenario_switch_rebuild: Callable[..., Any]
    complete_scenario_switch_rebuild: Callable[..., Any]
    prepare_scenario_runtime: Callable[..., bool] | None = None
    read_switch_snapshot: Callable[..., Any] | None = None
    home_navigation: bool = False
    verify_scenario_release: Callable[..., bool | RuntimeAuthorityObservation] | None = None


class WebspaceScenarioSwitchingService:
    """Own request normalization and transition policy for scenario switches."""

    def __init__(self) -> None:
        self._admissions: dict[tuple[str, str], tuple[tuple[str, bool, bool, ApplicationReleaseExpectation | None, DesktopNavigationAccess | None], asyncio.Task]] = {}

    @staticmethod
    def mode() -> str:
        return "pointer_only"

    @staticmethod
    def normalize_request(
        webspace_id: Any,
        scenario_id: Any,
        *,
        set_home: bool | None,
        wait_for_rebuild: bool,
        request_id: str | None,
        request_source: str | None,
        request_client: str | None,
        expected_application_id: str | None = None,
        expected_release_digest: str | None = None,
        expected_runtime_authority_digest: str | None = None,
    ) -> ScenarioSwitchRequest:
        normalized_webspace_id = str(webspace_id or "").strip()
        normalized_scenario_id = str(scenario_id or "").strip()
        if not normalized_webspace_id:
            raise ValueError("webspace_id is required")
        if not normalized_scenario_id:
            raise ValueError("scenario_id is required")
        return ScenarioSwitchRequest(
            webspace_id=normalized_webspace_id,
            scenario_id=normalized_scenario_id,
            set_home=bool(set_home) if set_home is not None else False,
            wait_for_rebuild=bool(wait_for_rebuild),
            request_id=str(request_id or "").strip() or None,
            request_source=str(request_source or "").strip() or None,
            request_client=str(request_client or "").strip() or None,
            release_expectation=ApplicationReleaseExpectation.optional(expected_application_id, expected_release_digest,
                                                                       expected_runtime_authority_digest),
        )

    @staticmethod
    def decide(
        *,
        current_scenario: Any,
        target_scenario: str,
        rebuild_state: Mapping[str, Any],
        materialization_matches_target: bool | None,
        request_id: str | None = None,
    ) -> ScenarioSwitchDecision:
        current_matches = str(current_scenario or "").strip() == target_scenario
        rebuild_matches = str(rebuild_state.get("scenario_id") or "").strip() == target_scenario
        pending = bool(rebuild_state.get("pending"))
        status = str(rebuild_state.get("status") or "").strip().lower()
        if (pending and rebuild_matches and request_id
                and str(rebuild_state.get("request_id") or "") == request_id):
            return ScenarioSwitchDecision(action="join", reason="already_pending_rebuild")
        if rebuild_matches and status in {"failed", "cancelled", "invalidated"}:
            # A pending snapshot names the requested target too. It is not a
            # successful commit, even if the durable desired selector or an
            # unqualified YDoc marker happens to name that same target.
            return ScenarioSwitchDecision(action="switch")
        # Rebuild status is process-local diagnostic state.  After a Core
        # restart it can be empty even though the persisted YDoc carries a
        # ready materialization marker for the requested scenario.  Requiring
        # both made every cold desktop open perform a redundant semantic
        # rebuild.  The persisted marker is the durable authority; an active
        # matching rebuild is still joined below.
        ready_runtime_witness = status == "ready" and rebuild_matches
        if current_matches and not pending and (
            materialization_matches_target is True
            or (
                materialization_matches_target is None
                and ready_runtime_witness
            )
        ):
            return ScenarioSwitchDecision(action="skip", reason="already_current_ready")
        if current_matches and pending and rebuild_matches:
            if request_id and str(rebuild_state.get("request_id") or "") != request_id:
                return ScenarioSwitchDecision(action="switch")
            return ScenarioSwitchDecision(action="join", reason="already_pending_rebuild")
        return ScenarioSwitchDecision(action="switch")

    @staticmethod
    def loader_space(row: Any) -> str:
        try:
            return str(row.effective_source_mode or "").strip() or "workspace"
        except Exception:
            return "workspace"

    @staticmethod
    async def _notify(
        callback: Callable[..., Any] | None,
        *args: Any,
    ) -> None:
        if callback is None:
            return
        result = callback(*args)
        if inspect.isawaitable(result):
            await result

    def schedule_rebuild(
        self,
        *,
        task_state: WebspaceTaskState,
        webspace_id: str,
        scenario_id: str,
        operation: Callable[[], Awaitable[Any]],
        timeout_s: float | None = None,
        on_cancel: Callable[[], Any] | None = None,
        on_error: Callable[[Exception], Any] | None = None,
    ) -> asyncio.Task[Any]:
        """Own replacement, completion cleanup, and failure boundaries."""

        async def _runner() -> None:
            try:
                if timeout_s is not None and timeout_s > 0:
                    # ``wait_for`` schedules the operation in a second Task,
                    # adding an avoidable event-loop turn before a background
                    # rebuild can even mark itself running. Keep the timeout
                    # boundary in this owner task so control-plane feedback is
                    # immediate under event-loop pressure.
                    async with asyncio.timeout(timeout_s):
                        await operation()
                else:
                    await operation()
            except asyncio.CancelledError:
                await self._notify(on_cancel)
                raise
            except Exception as exc:
                await self._notify(on_error, exc)
            finally:
                task_state.pop_task(
                    task_state.SCENARIO_SWITCH,
                    webspace_id,
                    expected=task,
                )

        task = asyncio.create_task(
            _runner(),
            name=f"webspace-scenario-switch:{webspace_id}:{scenario_id}",
        )
        task_state.put_task(
            task_state.SCENARIO_SWITCH,
            webspace_id,
            task,
            cancel_existing=True,
        )
        return task

    @staticmethod
    async def await_existing_rebuild(
        task_state: WebspaceTaskState,
        webspace_id: str,
    ) -> bool:
        task = task_state.active_task(task_state.SCENARIO_SWITCH, webspace_id)
        if task is None:
            return False
        try:
            await asyncio.shield(task)
        except Exception:
            pass
        return True

    @staticmethod
    async def _workspace_row(operations: ScenarioSwitchOperations, webspace_id: str) -> Any:
        def _read_or_create() -> Any:
            return operations.workspace_index.get_workspace(webspace_id) or operations.workspace_index.ensure_workspace(
                webspace_id
            )

        return await run_runtime_interactive(_read_or_create)

    async def switch(
        self,
        operations: ScenarioSwitchOperations,
        webspace_id: str,
        scenario_id: str,
        *,
        set_home: bool | None = None,
        wait_for_rebuild: bool = True,
        request_id: str | None = None,
        request_source: str | None = None,
        request_client: str | None = None,
        expected_application_id: str | None = None,
        expected_release_digest: str | None = None,
        expected_runtime_authority_digest: str | None = None,
        desktop_principal: DesktopPrincipal | None = None,
    ) -> dict[str, Any]:
        if not request_id:
            from uuid import uuid4
            request_id = f"nav:core:{uuid4().hex}"
        try:
            request = self.normalize_request(webspace_id, scenario_id, set_home=set_home,
                wait_for_rebuild=wait_for_rebuild, request_id=request_id,
                request_source=request_source, request_client=request_client,
                expected_application_id=expected_application_id, expected_release_digest=expected_release_digest,
                expected_runtime_authority_digest=expected_runtime_authority_digest)
        except ApplicationContractError as exc:
            return {"ok": False, "accepted": False, "error": str(exc), "request_id": request_id,
                    "webspace_id": webspace_id, "scenario_id": scenario_id}
        desktop_access = None
        access_started = None
        access_admission_ms = None
        if desktop_principal is not None:
            from adaos.services.desktop_applications import require_desktop_navigation_access

            expectation = request.release_expectation
            access_started = time.perf_counter()
            desktop_access = await run_runtime_interactive(
                require_desktop_navigation_access, request.webspace_id, desktop_principal,
                administer=request.set_home,
                application_id=expectation.application_id if expectation else None,
                release_digest=expectation.release_digest if expectation else None,
            )
            access_admission_ms = round((time.perf_counter() - access_started) * 1000, 3)
        options = dict(set_home=set_home, wait_for_rebuild=wait_for_rebuild,
            request_id=request_id, request_source=request_source, request_client=request_client,
            expected_application_id=expected_application_id, expected_release_digest=expected_release_digest,
            expected_runtime_authority_digest=expected_runtime_authority_digest)
        if desktop_access is not None:
            options.update(desktop_access=desktop_access, access_started=access_started,
                           access_admission_ms=access_admission_ms)

        async def admitted() -> dict[str, Any]:
            from adaos.services.yjs.projection_convergence import (
                NavigationIntentConflict, NavigationSuperseded, fail_navigation_commit, navigation_fenced_call,
                navigation_request_projected,
            )
            try:
                return await self._switch_impl(operations, webspace_id, scenario_id, **options)
            except (NavigationSuperseded, NavigationIntentConflict):
                # A stale or conflicting duplicate cannot settle the current
                # legitimate attempt belonging to that same request ID.
                raise
            except (asyncio.CancelledError, Exception):
                if request.request_id:
                    def fail_unpublished_admission() -> None:
                        # A lost-ACK observation cannot retroactively fail
                        # an earlier owner publication. Actual commit failures
                        # are settled by the materialization owner.
                        if not navigation_request_projected(request.webspace_id, request.request_id):
                            fail_navigation_commit(request.webspace_id, request.request_id)

                    await navigation_fenced_call(
                        request.webspace_id, fail_unpublished_admission,
                    )
                raise

        if not request.request_id or wait_for_rebuild:
            return await admitted()
        key = (request.webspace_id, request.request_id)
        intent = (request.scenario_id, request.set_home, bool(getattr(operations, "home_navigation", False)),
                  request.release_expectation, desktop_access)
        existing = self._admissions.get(key)
        if existing is not None:
            if existing[0] != intent:
                raise ValueError("navigation_request_identity_conflict")
            result = await asyncio.shield(existing[1])
            if desktop_access is not None:
                # A coalesced waiter is a fresh disclosure, not a retained
                # allow decision from the first request's policy cut.
                expectation = request.release_expectation
                from adaos.services.yjs.projection_convergence import snapshot
                projected = snapshot(request.webspace_id)
                identity = projected.get("identity") if projected.get("scenario_id") == request.scenario_id else None
                identity = identity if isinstance(identity, Mapping) else {}
                await run_runtime_interactive(
                    require_desktop_navigation_access, request.webspace_id, desktop_access.principal,
                    administer=request.set_home, bound=desktop_access,
                    application_id=expectation.application_id if expectation else identity.get("application_id"),
                    release_digest=expectation.release_digest if expectation else identity.get("application_release_digest"),
                )
            return result
        if len(self._admissions) >= 256:
            raise RuntimeError("navigation_admission_busy")
        task = asyncio.create_task(admitted())
        self._admissions[key] = (intent, task)

        def finished(done: asyncio.Task) -> None:
            if self._admissions.get(key) == (intent, done):
                self._admissions.pop(key, None)
            if not done.cancelled():
                done.exception()  # Receipt waiters still receive the original exception.

        task.add_done_callback(finished)
        return await asyncio.shield(task)

    async def _switch_impl(
        self,
        operations: ScenarioSwitchOperations,
        webspace_id: str,
        scenario_id: str,
        *,
        set_home: bool | None = None,
        wait_for_rebuild: bool = True,
        request_id: str | None = None,
        request_source: str | None = None,
        request_client: str | None = None,
        expected_application_id: str | None = None,
        expected_release_digest: str | None = None,
        expected_runtime_authority_digest: str | None = None,
        desktop_access: DesktopNavigationAccess | None = None,
        access_started: float | None = None,
        access_admission_ms: float | None = None,
    ) -> dict[str, Any]:
        request = self.normalize_request(
            webspace_id,
            scenario_id,
            set_home=set_home,
            wait_for_rebuild=wait_for_rebuild,
            request_id=request_id,
            request_source=request_source,
            request_client=request_client,
            expected_application_id=expected_application_id,
            expected_release_digest=expected_release_digest,
            expected_runtime_authority_digest=expected_runtime_authority_digest,
        )
        webspace_id = request.webspace_id
        scenario_id = request.scenario_id
        wait_for_rebuild = request.wait_for_rebuild
        request_id = request.request_id
        request_source = request.request_source
        request_client = request.request_client
        from adaos.services.yjs.projection_convergence import (
            NavigationSuperseded, NavigationTarget, claim_navigation, complete_retained_navigation,
            bind_navigation_runtime_authority, navigation_runtime_authority_digest,
            confirm_navigation_selection, mark_navigation_selector_persistence,
            navigation_can_commit, navigation_commit_async, navigation_fenced_call, navigation_selector_persistence,
            committed_navigation_contract, navigation_request_projected,
            reject_navigation_before_materialization, require_navigation_release_identity, retained_projection_contract,
            snapshot as projection_snapshot,
        )

        home_navigation = bool(getattr(operations, "home_navigation", False))
        if request_id and not await navigation_fenced_call(webspace_id, claim_navigation, webspace_id, request_id, target=NavigationTarget(
            scenario_id, home_navigation=home_navigation,
            set_home=request.set_home,
            release_expectation=request.release_expectation,
            desktop_access=desktop_access,
        )):
            raise NavigationSuperseded()

        def assert_current_navigation() -> None:
            if request_id and not navigation_can_commit(webspace_id, request_id):
                raise NavigationSuperseded()

        async def recheck_navigation_access(identity: Mapping[str, Any] | None = None) -> None:
            if desktop_access is None:
                return
            from adaos.services.desktop_applications import require_desktop_navigation_access

            expectation = request.release_expectation
            # Unbound compatibility can disclose an actual retained
            # Application only under that actual release's current law.
            started = time.perf_counter()
            try:
                await run_runtime_interactive(
                    require_desktop_navigation_access, webspace_id, desktop_access.principal,
                    administer=request.set_home, bound=desktop_access,
                    application_id=(expectation.application_id if expectation else (identity or {}).get("application_id")),
                    release_digest=(expectation.release_digest if expectation else (identity or {}).get("application_release_digest")),
                )
            finally:
                timings_ms["desktop_access_recheck"] = round(
                    timings_ms.get("desktop_access_recheck", 0.0) + (time.perf_counter() - started) * 1000, 3,
                )
            assert_current_navigation()

        overlay_persistence: dict[str, Any] = {
            "state": "awaiting_materialization", "pending": True, "request_id": request_id,
            "scenario_id": scenario_id, "home_navigation": home_navigation, "set_home": request.set_home,
        }

        switch_started = access_started if access_started is not None else time.perf_counter()
        timings_ms: dict[str, float] = {}
        if access_admission_ms is not None:
            timings_ms["desktop_access_admission"] = access_admission_ms
        stage_started = time.perf_counter()
        snapshot_reader = getattr(operations, "read_switch_snapshot", None)
        if snapshot_reader is not None:
            state_before, row = await snapshot_reader(webspace_id)
            assert_current_navigation()
            operations.record_timing(timings_ms, "describe_state_before", stage_started)
            timings_ms["resolve_manifest_policy"] = 0.0  # same committed manifest observation
        else:
            state_before = await operations.describe_operational_state(webspace_id)
            assert_current_navigation()
            operations.record_timing(timings_ms, "describe_state_before", stage_started)
            stage_started = time.perf_counter()
            row = await self._workspace_row(operations, webspace_id)
            assert_current_navigation()
            operations.record_timing(timings_ms, "resolve_manifest_policy", stage_started)
        resolved_set_home = request.set_home
        from adaos.services.applications.runtime_channel import RuntimeChannelConflict
        from adaos.services.applications.runtime_selection import RuntimeAuthorityObservation
        from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

        placement_changed = False
        placement_error = None
        switch_mode = operations.scenario_switch_mode()

        async def reject_preflight(
            error: str, detail: str | None = None, *, registry_unavailable: bool = False,
        ) -> dict[str, Any]:
            finalized = operations.finalize_timing_map(timings_ms, started_at=switch_started)
            previous_scenario = str(state_before.current_scenario or "").strip() or None
            if (previous_scenario == scenario_id or placement_changed
                    or operations.describe_rebuild_state(webspace_id).get("pending")):
                # A failed reopen, changed placement or displaced worker does
                # not certify the previous publication as current.
                previous_scenario = None
            phases = operations.derive_phase_timings(switch_timings_ms=finalized, switch_mode=switch_mode)
            async with navigation_commit_async(webspace_id, request_id):
                if not navigation_request_projected(webspace_id, request_id):
                    if request_id:
                        reject_navigation_before_materialization(
                            webspace_id, request_id, previous_scenario=previous_scenario,
                            registry_unavailable=registry_unavailable,
                        )
                    operations.set_rebuild_status(
                        webspace_id, request_id=request_id, request_source=request_source, request_client=request_client,
                        status="failed", pending=False, background=not wait_for_rebuild,
                        action="scenario_switch_rebuild", source_of_truth="scenario_switch", scenario_id=scenario_id,
                        scenario_resolution="explicit", switch_mode=switch_mode,
                        requested_at=time.time(), finished_at=time.time(), error=error, error_detail=detail,
                        projection_refresh=None, registry_summary=None, resolver=None, apply_summary=None,
                        timings_ms=finalized, phase_timings_ms=phases,
                    )
            return {"ok": False, "accepted": False, "error": error,
                    **({"error_detail": detail} if detail else {}), "request_id": request_id,
                    "webspace_id": webspace_id, "scenario_id": scenario_id, "scenario_switch_mode": switch_mode,
                    "timings_ms": finalized, "phase_timings_ms": phases}

        registry_readiness = getattr(state_before, "application_registry_readiness", None)
        if registry_readiness in {"preparing", "unavailable"}:
            # A startup/repair in progress is not a missing scenario or a
            # changed release. Reject before placement/discovery, with no
            # compatibility inventory scan or target selector side effect.
            return await reject_preflight("application_registry_" + registry_readiness, registry_unavailable=True)

        expectation = request.release_expectation
        open_observation: RuntimeAuthorityObservation | None = None
        bound_runtime_authority = navigation_runtime_authority_digest(webspace_id, request_id)
        open_digest = None
        if expectation is not None:
            stage_started = time.perf_counter()
            verify = operations.verify_scenario_release
            verified = await run_runtime_interactive(verify, webspace_id, scenario_id, expectation) if verify is not None else False
            matches = bool(verified)
            if isinstance(verified, RuntimeAuthorityObservation):
                open_observation = verified
                open_digest = verified.digest
                requested_runtime_authority = bound_runtime_authority or expectation.runtime_authority_digest
                if requested_runtime_authority is not None and open_digest != requested_runtime_authority:
                    matches = (bound_runtime_authority is None
                               and verified.matches_legacy_logical_digest(requested_runtime_authority))
            elif expectation.runtime_authority_digest is not None or bound_runtime_authority is not None:
                matches = False  # no typed owner observation can certify this precondition
            assert_current_navigation()
            operations.record_timing(timings_ms, "verify_application_release", stage_started)
            if not matches:
                return await reject_preflight(ApplicationReleaseChanged.code)

        def observe_committed_request() -> dict[str, Any] | None:
            # The same immutable request can arrive through HTTP after its
            # WS receipt was lost. Qualify the existing owner result against
            # this request's freshly observed authority; never manufacture
            # a second placement, selector write, or projection generation.
            if not request_id or not navigation_request_projected(webspace_id, request_id):
                return None
            committed = committed_navigation_contract(webspace_id, request_id, scenario_id)
            observed_overlay = navigation_selector_persistence(webspace_id, request_id)
            rebuild = operations.describe_rebuild_state(webspace_id)
            error = None
            if committed is None or observed_overlay is None:
                error = "navigation_observation_unavailable"
            elif observed_overlay.get("state") == "failed":
                error = "navigation_selector_persistence_failed"
            elif rebuild.get("request_id") == request_id and rebuild.get("status") in {"failed", "cancelled", "invalidated"}:
                error = "navigation_observation_unavailable"
            else:
                try:
                    require_navigation_release_identity(webspace_id, request_id, scenario_id, committed["identity"])
                except ApplicationReleaseChanged:
                    error = ApplicationReleaseChanged.code
            finalized = operations.finalize_timing_map(timings_ms, started_at=switch_started)
            if error is not None:
                return {"ok": False, "accepted": False, "error": error, "request_id": request_id,
                        "webspace_id": webspace_id, "scenario_id": scenario_id,
                        "committed_request_observed": True, "timings_ms": finalized}
            return {
                "ok": True, "accepted": True, "webspace_id": webspace_id, "scenario_id": scenario_id,
                "request_id": request_id, "request_source": request_source, "request_client": request_client,
                **({"runtime_authority_digest": bound_runtime_authority} if bound_runtime_authority else {}),
                "kind": row.effective_kind, "source_mode": row.effective_source_mode,
                "current_scenario_before": state_before.current_scenario,
                "home_scenario_before": state_before.effective_home_scenario,
                "home_scenario": row.effective_home_scenario, "set_home": resolved_set_home,
                "background_rebuild": bool(rebuild.get("pending") and rebuild.get("request_id") == request_id),
                "scenario_switch_mode": switch_mode, "selector_commit_mode": "unchanged",
                "overlay_persistence": observed_overlay, "switch_skipped": True,
                "skip_reason": "committed_navigation_observed", "committed_request_observed": True,
                "projection_generation": committed["generation"], "timings_ms": finalized,
                "phase_timings_ms": operations.derive_phase_timings(switch_timings_ms=finalized, switch_mode="noop"),
            }

        async def observe_committed_current() -> dict[str, Any] | None:
            if not request_id:
                return None
            async with navigation_commit_async(webspace_id, request_id):
                observed = observe_committed_request()
                retained = committed_navigation_contract(webspace_id, request_id, scenario_id) if observed is not None else None
            if observed is not None:
                await recheck_navigation_access(retained.get("identity") if retained else None)
            return observed

        observed = await observe_committed_current()
        if observed is not None:
            return observed

        prepare_runtime = getattr(operations, "prepare_scenario_runtime", None)
        placement_receipts: list[RuntimePlacementReceipt] = []
        if prepare_runtime is not None and self.loader_space(row) != "dev":
            stage_started = time.perf_counter()
            try:
                effect_expectation = (replace(expectation, runtime_authority_digest=open_digest)
                                      if open_observation is not None else expectation)
                placement_changed = await run_runtime_interactive(
                    prepare_runtime, webspace_id, scenario_id, workspace=row,
                    **({"release_expectation": effect_expectation} if effect_expectation is not None else {}),
                    **({"open_observation": open_observation, "placement_receipts": placement_receipts}
                       if open_observation is not None else {}),
                    **({"desktop_access": desktop_access} if desktop_access is not None else {}),
                )
            except ApplicationReleaseChanged:
                assert_current_navigation()
                operations.record_timing(timings_ms, "prepare_scenario_runtime", stage_started)
                return await reject_preflight(ApplicationReleaseChanged.code)
            except (TrialRuntimeUnavailable, RuntimeChannelConflict) as exc:
                placement_error = exc
            assert_current_navigation()
            operations.record_timing(timings_ms, "prepare_scenario_runtime", stage_started)
        if open_observation is not None and placement_error is None:
            if placement_changed:
                stage_started = time.perf_counter()
                post = await run_runtime_interactive(operations.verify_scenario_release,
                                                     webspace_id, scenario_id, expectation)
                assert_current_navigation()
                operations.record_timing(timings_ms, "verify_attached_runtime_authority", stage_started)
                if (len(placement_receipts) != 1 or not isinstance(post, RuntimeAuthorityObservation)
                        or not open_observation.matches_attachment(post, placement_receipts[0])):
                    return await reject_preflight(ApplicationReleaseChanged.code)
                open_observation = post
                open_digest = post.digest
            from adaos.domain.application import SelectedRuntimeEdition
            if isinstance(open_observation.authority, SelectedRuntimeEdition):
                # A logical edition is not the actual materialized placement.
                return await reject_preflight(ApplicationReleaseChanged.code)
            if request_id:
                try:
                    bound_runtime_authority = await navigation_fenced_call(
                        webspace_id, bind_navigation_runtime_authority,
                        webspace_id, request_id, scenario_id, open_digest,
                        component_cut=open_observation.component_cut,
                    )
                except ApplicationReleaseChanged:
                    return await reject_preflight(ApplicationReleaseChanged.code)
        stage_started = time.perf_counter()
        rebuild_state_before = operations.describe_rebuild_state(webspace_id)
        operations.record_timing(timings_ms, "describe_rebuild_before", stage_started)
        materialized_scenario_before: str | None = None
        materialization_matches_target: bool | None = None
        retained_projection = None
        if str(state_before.current_scenario or "").strip() == scenario_id:
            stage_started = time.perf_counter()
            if desktop_access is not None:
                retained_projection = retained_projection_contract(webspace_id, scenario_id)
            if desktop_access is not None and retained_projection is None:
                # The durable selector and YDoc can recover structure. The
                # Desktop's data also needs a fresh private resolver receipt.
                materialization_matches_target = False
            else:
                materialized_scenario_before = operations.materialization_scenario_from_rebuild_state(rebuild_state_before)
                if materialized_scenario_before is None:
                    materialized_scenario_before = await operations.read_effective_materialization_scenario(webspace_id)
            operations.record_timing(timings_ms, "read_materialization_scenario_before", stage_started)
            if materialized_scenario_before is not None:
                materialization_matches_target = (
                    str(materialized_scenario_before or "").strip() == scenario_id
                )
            if materialized_scenario_before and not materialization_matches_target:
                operations.log.warning(
                    "desktop.scenario.set forcing rebuild for materialization mismatch webspace=%s current_scenario=%s materialized_scenario=%s target_scenario=%s",
                    webspace_id,
                    state_before.current_scenario,
                    materialized_scenario_before,
                    scenario_id,
                )

        operations.log.info(
            "desktop.scenario.set webspace=%s scenario=%s requested_set_home=%s resolved_set_home=%s request_source=%s request_id=%s request_client=%s",
            webspace_id,
            scenario_id,
            set_home,
            resolved_set_home,
            str(request_source or "").strip() or "-",
            str(request_id or "").strip() or "-",
            str(request_client or "").strip() or "-",
        )
        selector_commit_mode = "materialization_transaction"
        loader_space = self.loader_space(row)
        def _build_switch_skip_result(*, skip_reason: str, rebuild_state: Mapping[str, Any], background_rebuild: bool) -> dict[str, Any]:
            phase_timings = operations.copy_timing_map(rebuild_state.get("phase_timings_ms"))
            if not phase_timings:
                phase_timings = operations.derive_phase_timings(
                    switch_timings_ms=finalized_timings,
                    rebuild_timings_ms=operations.copy_timing_map(rebuild_state.get("timings_ms")),
                    semantic_rebuild_timings_ms=operations.copy_timing_map(rebuild_state.get("semantic_rebuild_timings_ms")),
                    switch_mode="noop",
                )
            return {
                "ok": True,
                "accepted": True,
                "webspace_id": webspace_id,
                "scenario_id": scenario_id,
                "request_id": request_id,
                "request_source": request_source,
                "request_client": request_client,
                **({"runtime_authority_digest": bound_runtime_authority} if bound_runtime_authority else {}),
                "kind": row.effective_kind,
                "source_mode": row.effective_source_mode,
                "current_scenario_before": state_before.current_scenario,
                "home_scenario_before": state_before.effective_home_scenario,
                "home_scenario": scenario_id if resolved_set_home and overlay_persistence.get("state") == "ready"
                else row.effective_home_scenario,
                "set_home": resolved_set_home,
                "background_rebuild": background_rebuild,
                "scenario_switch_mode": switch_mode,
                "selector_commit_mode": "unchanged",
                "overlay_persistence": dict(overlay_persistence),
                "switch_skipped": True,
                "skip_reason": skip_reason,
                "timings_ms": finalized_timings,
                "rebuild_timings_ms": operations.copy_timing_map(rebuild_state.get("timings_ms")),
                "semantic_rebuild_timings_ms": operations.copy_timing_map(rebuild_state.get("semantic_rebuild_timings_ms")),
                "resolver": dict(rebuild_state.get("resolver") or {})
                if isinstance(rebuild_state.get("resolver"), Mapping)
                else None,
                "apply_summary": dict(rebuild_state.get("apply_summary") or {})
                if isinstance(rebuild_state.get("apply_summary"), Mapping)
                else None,
                "phase_timings_ms": phase_timings,
            }

        observed = await observe_committed_current()
        if observed is not None:
            return observed

        switch_decision = self.decide(
            current_scenario=state_before.current_scenario,
            target_scenario=scenario_id,
            rebuild_state=rebuild_state_before,
            materialization_matches_target=materialization_matches_target,
            request_id=request_id,
        )
        if placement_changed or placement_error is not None:
            # A matching scenario ID can still carry the old Stable UI. A new
            # exact placement requires rebuilding it from the selected Beta.
            switch_decision = ScenarioSwitchDecision(action="switch")
        if expectation is not None and switch_decision.action == "skip":
            # The legacy scenario-only no-op witness is insufficient for a
            # release-bound Open. Use the exact owner path (including resident
            # payload reuse) rather than marking an old release ready.
            switch_decision = ScenarioSwitchDecision(action="switch")
        if switch_decision.action == "skip":
            current_projection = retained_projection if retained_projection is not None else projection_snapshot(webspace_id)
            await recheck_navigation_access(current_projection.get("identity") if current_projection.get("scenario_id") == scenario_id else None)
            if request_id:
                retained = await navigation_fenced_call(
                    webspace_id, complete_retained_navigation, webspace_id, request_id, scenario_id,
                    expected_projection=retained_projection,
                )
                if retained is False:
                    raise NavigationSuperseded()
                if retained is None:
                    switch_decision = ScenarioSwitchDecision(action="switch")
        if switch_decision.action == "skip":
            if request_id:
                receipt = await navigation_fenced_call(
                    webspace_id, confirm_navigation_selection, webspace_id, request_id, scenario_id,
                    **({"identity": current_projection["identity"]}
                       if current_projection.get("scenario_id") == scenario_id and isinstance(current_projection.get("identity"), Mapping)
                       else {}),
                )
                if receipt is not None:
                    home_changed = resolved_set_home and row.effective_home_scenario != scenario_id
                    needs_write = home_navigation or home_changed or (
                        getattr(row, "current_scenario_overlay", scenario_id) != scenario_id
                    )
                    unchanged_revision = None if needs_write else getattr(row, "selection_revision", None)
                    if needs_write or unchanged_revision is not None:
                        stage_started = time.perf_counter()
                        overlay_persistence = await run_runtime_interactive(
                            operations.workspace_index.apply_navigation_selector_receipt, receipt,
                            **({"unchanged_revision": unchanged_revision} if unchanged_revision is not None else {}),
                        )
                        operations.record_timing(timings_ms, "persist_current_scenario", stage_started)
                        assert_current_navigation()
                    else:
                        # A selector with no native revision predates durable
                        # deferral and cannot have a revision-bound repair.
                        await navigation_fenced_call(webspace_id, mark_navigation_selector_persistence, receipt, "ready")
                        overlay_persistence = navigation_selector_persistence(webspace_id, request_id) or overlay_persistence
                    if overlay_persistence.get("state") == "failed":
                        return {
                            "ok": False, "accepted": False, "error": "navigation_selector_persistence_failed",
                            "request_id": request_id, "webspace_id": webspace_id, "scenario_id": scenario_id,
                            "overlay_persistence": overlay_persistence,
                        }
                    if home_changed and overlay_persistence.get("state") == "ready":
                        stage_started = time.perf_counter()
                        await operations.sync_webspace_listing_target(webspace_id)
                        operations.record_timing(timings_ms, "sync_listing", stage_started)

            finalized_timings = operations.finalize_timing_map(timings_ms, started_at=switch_started)
            operations.log.info(
                "desktop.scenario.set skipped webspace=%s scenario=%s mode=%s timings_ms=%s",
                webspace_id,
                scenario_id,
                switch_mode,
                finalized_timings,
            )
            return _build_switch_skip_result(
                skip_reason=str(switch_decision.reason or "already_current_ready"),
                rebuild_state=rebuild_state_before,
                background_rebuild=False,
            )

        if switch_decision.action == "join":
            if wait_for_rebuild:
                stage_started = time.perf_counter()
                if await self.await_existing_rebuild(operations.task_state, webspace_id):
                    operations.record_timing(timings_ms, "wait_existing_rebuild", stage_started)
                    rebuild_state_before = operations.describe_rebuild_state(webspace_id)
            current_projection = projection_snapshot(webspace_id)
            await recheck_navigation_access(current_projection.get("identity") if current_projection.get("scenario_id") == scenario_id else None)
            overlay_persistence = navigation_selector_persistence(webspace_id, request_id) or overlay_persistence
            if rebuild_state_before.get("status") in {"failed", "cancelled"}:
                return {
                    "ok": False, "accepted": False, "error": rebuild_state_before.get("error"),
                    "request_id": request_id, "webspace_id": webspace_id, "scenario_id": scenario_id,
                    "overlay_persistence": overlay_persistence,
                }

            finalized_timings = operations.finalize_timing_map(timings_ms, started_at=switch_started)
            operations.log.info(
                "desktop.scenario.set deduplicated webspace=%s scenario=%s mode=%s pending=%s timings_ms=%s",
                webspace_id,
                scenario_id,
                switch_mode,
                bool(rebuild_state_before.get("pending")),
                finalized_timings,
            )
            return _build_switch_skip_result(
                skip_reason=str(switch_decision.reason or "already_pending_rebuild"),
                rebuild_state=rebuild_state_before,
                background_rebuild=bool(rebuild_state_before.get("pending") or (not wait_for_rebuild and rebuild_state_before.get("background"))),
            )

        stage_started = time.perf_counter()
        validation_error = "scenario_not_found"
        validation_detail = None
        try:
            if placement_error is not None:
                raise placement_error
            if (open_observation is not None and open_observation.release.member
                    and open_observation.authority.runtime_root_ref == "workspace"):
                # The current exact Workspace authority already verified
                # this component and installation before attachment. The
                # old existence check repeated that same owner lookup.
                # Trial package/source verification remains separate.
                scenario_exists = True
            else:
                bound_selection = open_observation.authority if open_observation is not None else None
                trial_options = ({"bound_trial": open_observation}
                                 if isinstance(bound_selection, RuntimeSelection)
                                 and bound_selection.runtime_root_ref.startswith("trial:") else {})
                scenario_exists = await run_runtime_interactive(
                    operations.scenario_exists_for_switch,
                    scenario_id,
                    space=loader_space,
                    **trial_options,
                )
        except (TrialRuntimeUnavailable, RuntimeChannelConflict) as exc:
            scenario_exists = False
            validation_error = "scenario_runtime_unavailable"
            validation_detail = f"{type(exc).__name__}: {exc}"
        operations.record_timing(timings_ms, "validate_scenario", stage_started)
        assert_current_navigation()
        if not scenario_exists:
            return await reject_preflight(validation_error, validation_detail)

        # The selector and optional Home change are durable consequences of
        # the confirmed materialization, not preconditions for admission.
        # There is no separate pointer-first mutation path.
        timings_ms["defer_switch_pointer"] = 0.0
        assert_current_navigation()

        if not wait_for_rebuild:
            scheduled_switch_timings = operations.finalize_timing_map(dict(timings_ms), started_at=switch_started)
            stage_started = time.perf_counter()
            async with navigation_commit_async(webspace_id, request_id):
                observed = observe_committed_request()
                if observed is None:
                    operations.schedule_scenario_switch_rebuild(
                        webspace_id,
                        scenario_id=scenario_id,
                        scenario_resolution="explicit",
                        skill_source_mode=loader_space,
                        switch_mode=switch_mode,
                        switch_timings_ms=scheduled_switch_timings,
                        request_id=request_id,
                        request_source=request_source,
                        request_client=request_client,
                    )
            if observed is not None:
                retained = committed_navigation_contract(webspace_id, request_id, scenario_id)
                await recheck_navigation_access(retained.get("identity") if retained else None)
                return observed
            operations.record_timing(timings_ms, "schedule_background_rebuild", stage_started)
            finalized_timings = operations.finalize_timing_map(timings_ms, started_at=switch_started)
            current_status = operations.describe_rebuild_state(webspace_id)
            await navigation_fenced_call(
                webspace_id, operations.set_rebuild_status_if_current,
                webspace_id,
                request_id,
                switch_timings_ms=finalized_timings,
                phase_timings_ms=operations.derive_phase_timings(
                    switch_timings_ms=finalized_timings,
                    switch_mode=switch_mode,
                ),
            )
            operations.log.info(
                "desktop.scenario.set accepted webspace=%s scenario=%s mode=%s background=%s timings_ms=%s",
                webspace_id,
                scenario_id,
                switch_mode,
                True,
                finalized_timings,
            )
            return {
                "ok": True,
                "accepted": True,
                "webspace_id": webspace_id,
                "scenario_id": scenario_id,
                "request_id": str(request_id or "").strip() or str(current_status.get("request_id") or "").strip() or None,
                "request_source": str(request_source or "").strip() or None,
                "request_client": str(request_client or "").strip() or None,
                **({"runtime_authority_digest": bound_runtime_authority} if bound_runtime_authority else {}),
                "kind": row.effective_kind,
                "source_mode": row.effective_source_mode,
                "current_scenario_before": state_before.current_scenario,
                "home_scenario_before": state_before.effective_home_scenario,
                "home_scenario": row.effective_home_scenario,
                "set_home": resolved_set_home,
                "background_rebuild": True,
                "scenario_switch_mode": switch_mode,
                "selector_commit_mode": selector_commit_mode,
                "overlay_persistence": dict(overlay_persistence),
                "timings_ms": finalized_timings,
                "phase_timings_ms": operations.derive_phase_timings(
                    switch_timings_ms=finalized_timings,
                    switch_mode=switch_mode,
                ),
            }

        stage_started = time.perf_counter()
        rebuild_result = await operations.complete_scenario_switch_rebuild(
            webspace_id,
            scenario_id=scenario_id,
            scenario_resolution="explicit",
            skill_source_mode=loader_space,
            switch_mode=switch_mode,
            switch_timings_ms=operations.finalize_timing_map(dict(timings_ms), started_at=switch_started),
            **({"request_id": request_id} if request_id else {}),
        )
        operations.record_timing(timings_ms, "wait_rebuild", stage_started)
        overlay_persistence = (
            rebuild_result.get("overlay_persistence")
            or navigation_selector_persistence(webspace_id, request_id)
            or overlay_persistence
        )
        if not bool(rebuild_result.get("accepted")) or rebuild_result.get("ok") is False:
            final_switch_timings = operations.finalize_timing_map(timings_ms, started_at=switch_started)
            rebuild_result["switch_timings_ms"] = final_switch_timings
            rebuild_result["phase_timings_ms"] = None
            rebuild_result["overlay_persistence"] = dict(overlay_persistence)
            return rebuild_result

        finalized_timings = operations.finalize_timing_map(timings_ms, started_at=switch_started)
        phase_timings = operations.derive_phase_timings(
            switch_timings_ms=finalized_timings,
            rebuild_timings_ms=rebuild_result.get("timings_ms"),
            semantic_rebuild_timings_ms=rebuild_result.get("semantic_rebuild_timings_ms"),
            switch_mode=switch_mode,
        )
        operations.log.info(
            "desktop.scenario.set completed webspace=%s scenario=%s mode=%s background=%s timings_ms=%s rebuild_timings_ms=%s",
            webspace_id,
            scenario_id,
            switch_mode,
            False,
            finalized_timings,
            rebuild_result.get("timings_ms"),
        )
        return {
            "ok": True,
            "accepted": True,
            "webspace_id": webspace_id,
            "scenario_id": scenario_id,
            "request_id": request_id,
            "request_source": request_source,
            "request_client": request_client,
            **({"runtime_authority_digest": bound_runtime_authority} if bound_runtime_authority else {}),
            "kind": row.effective_kind,
            "source_mode": row.effective_source_mode,
            "current_scenario_before": state_before.current_scenario,
            "home_scenario_before": state_before.effective_home_scenario,
            "home_scenario": scenario_id if resolved_set_home and overlay_persistence.get("state") == "ready"
            else row.effective_home_scenario,
            "set_home": resolved_set_home,
            "background_rebuild": False,
            "scenario_switch_mode": switch_mode,
            "selector_commit_mode": selector_commit_mode,
            "overlay_persistence": dict(overlay_persistence),
            "timings_ms": finalized_timings,
            "rebuild_timings_ms": operations.copy_timing_map(rebuild_result.get("timings_ms")),
            "semantic_rebuild_timings_ms": operations.copy_timing_map(rebuild_result.get("semantic_rebuild_timings_ms")),
            "live_room_publish": rebuild_result.get("live_room_publish"),
            "live_room_refresh": rebuild_result.get("live_room_refresh"),
            "fresh_doc_rebuild": rebuild_result.get("fresh_doc_rebuild"),
            "resolver": dict(rebuild_result.get("resolver") or {})
            if isinstance(rebuild_result.get("resolver"), Mapping)
            else None,
            "apply_summary": dict(rebuild_result.get("apply_summary") or {})
            if isinstance(rebuild_result.get("apply_summary"), Mapping)
            else None,
            "phase_timings_ms": phase_timings,
        }
