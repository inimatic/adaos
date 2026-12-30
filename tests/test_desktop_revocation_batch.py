import asyncio
from contextlib import contextmanager
import logging
import sqlite3
import threading
import time

import pytest

from adaos.domain.personalization_access import SubjectRef
from adaos.services import desktop_access as desktop
from adaos.services import personalization_runtime, runtime_executor
from adaos.services.personalization_access import (
    PersonalizationAccessError, PersonalizationAccessService, PersonalizationAccessStore,
)
from adaos.services.policy.caller import CallerAccessDenied
from adaos.services.workspaces import index


@pytest.fixture
def policy(tmp_path, monkeypatch):
    access = PersonalizationAccessService(
        PersonalizationAccessStore(tmp_path / "policy.json"), owner=SubjectRef("user", "owner"),
    )
    monkeypatch.setattr(personalization_runtime, "personalization_access_service", lambda *_: access)
    monkeypatch.setattr(personalization_runtime, "current_subnet_id", lambda *_: "subnet")
    monkeypatch.setattr(index, "existing_workspace_ids", lambda ids: set(ids))
    return desktop.DesktopAccessService(access, subnet_id="subnet")


def test_same_observation_is_coalesced_without_caching_later_allow(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    original = desktop._check_desktop_access_batch
    batches = []

    def measured(checks):
        batches.append(len(checks))
        return original(checks)

    monkeypatch.setattr(desktop, "_check_desktop_access_batch", measured)

    async def run():
        await asyncio.gather(*(desktop.observe_desktop_access(owner, "desktop") for _ in range(4)))
        await desktop.observe_desktop_access(owner, "desktop")

    asyncio.run(run())
    assert batches == [1, 1]


def test_revocation_dispatches_when_queue_wait_has_used_the_coalescing_window(policy, monkeypatch):
    check = desktop._DesktopAccessCheck(desktop.DesktopPrincipal(policy.access.owner), "desktop", False)
    clock = [1.0]
    monkeypatch.setattr(desktop.time, "perf_counter", lambda: clock[0])
    dispatched = []

    async def run():
        coordinator = desktop._DesktopRevocationCoordinator()

        async def native(checks, _stamps):
            dispatched.extend(checks)
            return dict.fromkeys(checks)

        monkeypatch.setattr(coordinator, "_observe_native", native)
        waiter = asyncio.create_task(coordinator.observe(check))
        await asyncio.sleep(0)  # waiter queued, worker ready to take its turn
        clock[0] += 1.0
        await asyncio.sleep(0)
        assert dispatched == [check]
        await waiter

    asyncio.run(run())


def test_revocation_phase_observation_separates_native_work_from_delivery(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    observations = []
    original = desktop._check_desktop_access_batch
    native_checks = []

    def checked(checks):
        native_checks.append(len(checks))
        return original(checks)

    async def separated_lane(fn, checks):
        await asyncio.sleep(0.025)  # admitted native queue, not policy work
        result = await asyncio.to_thread(fn, checks)
        await asyncio.sleep(0.035)  # delayed delivery on the owner loop
        return result

    monkeypatch.setattr(desktop, "_check_desktop_access_batch", checked)
    monkeypatch.setattr(runtime_executor, "run_runtime_revocation_control", separated_lane)
    monkeypatch.setattr(desktop._DesktopRevocationCoordinator, "_record_batch",
                        lambda self, **row: observations.append(row))

    timing = desktop._DesktopAccessObservationTiming()

    async def run():
        await desktop.observe_desktop_access(owner, "desktop", timing=timing)
        coordinator = asyncio.get_running_loop()._adaos_desktop_revocation
        assert coordinator.waiter_count == 0 and not coordinator._waiter_times

    asyncio.run(run())
    assert native_checks == [1]
    assert len(observations) == 1
    row = observations[0]
    phases = row["phases"]
    assert row["cancelled"] == 0 and row["failed"] is False
    assert phases["native_queue_ms"] >= 20
    assert phases["completion_delivery_ms"] >= 30
    assert phases["native_execution_ms"] >= 0
    assert phases["enqueue_to_delivery_max_ms"] >= phases["native_queue_ms"] + phases["completion_delivery_ms"]
    timeline = timing.offsets_ms(timing.enqueued_at)
    assert timeline["enqueued"] == 0
    assert timeline["native_finished"] - timeline["submitted"] >= 20
    assert timeline["result_delivered"] - timeline["native_finished"] >= 30
    assert timing.native.decision[1] == {desktop._DesktopAccessCheck(owner, "desktop", False): None}


@pytest.mark.asyncio
@pytest.mark.parametrize("case, checked_offset, expected", [
    ("allow", -0.01, None),
    ("revoked", -0.01, CallerAccessDenied),
    ("other_desktop", -0.01, TimeoutError),
    ("unfinished", 0, TimeoutError),
    ("past_deadline", 0.01, TimeoutError),
    ("stale", -3.0, TimeoutError),
])
async def test_idle_access_waiter_accepts_only_its_current_in_budget_native_decision(
    policy, monkeypatch, case, checked_offset, expected,
):
    principal = desktop.DesktopPrincipal(policy.access.owner)
    timing = desktop._DesktopAccessObservationTiming()
    deadline = asyncio.get_running_loop().time()

    async def pending_delivery(*args, **kwargs):
        observation = desktop._DesktopAccessBatchObservation({})
        if case != "unfinished":
            room = "other_desktop" if case == "other_desktop" else "desktop"
            error = CallerAccessDenied("desktop_access_revoked") if case == "revoked" else None
            observation.decision = (deadline + checked_offset, {desktop._DesktopAccessCheck(principal, room, False): error})
        timing.native = observation
        await asyncio.get_running_loop().create_future()

    monkeypatch.setattr(desktop, "observe_desktop_access", pending_delivery)
    wait = desktop._watch_desktop_access_once(principal, "desktop", administer=False, deadline=deadline, timing=timing)
    if expected is None:
        assert await wait is True
    else:
        with pytest.raises(expected):
            await wait


def test_native_access_phases_distinguish_policy_snapshot_from_workspace_read(policy, monkeypatch, caplog):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    checks = tuple(desktop._DesktopAccessCheck(owner, room, False)
                   for room in ("desktop", "missing-private-room"))
    clock = [0.0]
    monkeypatch.setattr(desktop.time, "perf_counter", lambda: clock[0])
    read_batch = policy.access.read_batch
    active = [0]
    catalog_reads = []

    @contextmanager
    def measured_snapshot():
        if active[0] == 0:
            clock[0] += 0.3
        active[0] += 1
        try:
            with read_batch():
                yield
        finally:
            active[0] -= 1

    def measured_catalog(ids):
        catalog_reads.append(set(ids))
        clock[0] += 2.1
        return {"desktop"}

    monkeypatch.setattr(policy.access, "read_batch", measured_snapshot)
    monkeypatch.setattr(index, "existing_workspace_ids", measured_catalog)
    logger = logging.getLogger(desktop.__name__)
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, caplog.handler])
    with caplog.at_level(logging.INFO, logger=desktop.__name__):
        result = desktop._check_desktop_access_batch(checks)
        frame = desktop._check_desktop_frame_access_batch(checks)

    # Existing policy and attachment semantics, including a missing address.
    assert result[checks[0]] is None and isinstance(result[checks[1]], CallerAccessDenied)
    assert all(error is None for error in frame.values())
    assert catalog_reads == [{"desktop", "missing-private-room"}]
    native = [r for r in caplog.records if "Desktop native access observation" in r.msg]
    assert len(native) == 2
    assert native[0].args[1] is True and native[0].args[3] is None
    assert native[0].args[-1]["policy_snapshot"] == 300
    assert native[0].args[-1]["workspace_existence"] == 2100
    assert native[1].args[1] is False and native[1].args[3] is None
    assert native[1].args[-1]["policy_snapshot"] == 300
    assert "workspace_existence" not in native[1].args[-1]
    assert "missing-private-room" not in caplog.text


def test_native_access_incomplete_workspace_observation_retains_fail_closed_error(policy, monkeypatch, caplog):
    check = desktop._DesktopAccessCheck(desktop.DesktopPrincipal(policy.access.owner), "desktop", False)

    def unavailable(_ids):
        raise sqlite3.OperationalError("private owner error")

    monkeypatch.setattr(index, "existing_workspace_ids", unavailable)
    logger = logging.getLogger(desktop.__name__)
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, caplog.handler])
    with caplog.at_level(logging.INFO, logger=desktop.__name__):
        with pytest.raises(PersonalizationAccessError, match="workspace_catalog_unavailable"):
            desktop._check_desktop_access_batch((check,))
    native = [r for r in caplog.records if "Desktop native access observation" in r.msg]
    assert len(native) == 1 and native[0].args[3] == "workspace_existence"
    assert "workspace_existence" in native[0].args[-1]
    assert "private owner error" not in caplog.text


def test_cancelled_dispatched_revocation_waiter_is_observed_without_late_allow(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    observations = []

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def held_lane(fn, checks):
            entered.set()
            await release.wait()
            return await asyncio.to_thread(fn, checks)

        monkeypatch.setattr(runtime_executor, "run_runtime_revocation_control", held_lane)
        monkeypatch.setattr(desktop._DesktopRevocationCoordinator, "_record_batch",
                            lambda self, **row: observations.append(row))
        waiter = asyncio.create_task(desktop.observe_desktop_access(owner, "desktop"))
        await asyncio.wait_for(entered.wait(), 5)
        coordinator = asyncio.get_running_loop()._adaos_desktop_revocation
        worker = coordinator.worker
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        release.set()
        await asyncio.wait_for(worker, 5)
        assert coordinator.waiter_count == 0 and not coordinator.pending and not coordinator._waiter_times

    asyncio.run(run())
    assert len(observations) == 1 and observations[0]["cancelled"] == 1
    assert observations[0]["phases"]["completion_delivery_ms"] >= 0


def test_four_distinct_attachments_share_one_fresh_catalog_observation(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    principals = [desktop.DesktopPrincipal(SubjectRef("user", f"guest-{n}")) for n in range(4)]
    for principal in principals:
        policy.share(owner, "desktop", principal.actor)
    reads = []

    def narrow_catalog(ids):
        reads.append(set(ids))
        # The previous per-attachment synchronous catalog observation could
        # exceed the shared two-second deadline despite each call fitting.
        time.sleep(0.7)
        return set(ids)

    monkeypatch.setattr(index, "existing_workspace_ids", narrow_catalog)

    async def run():
        await asyncio.gather(*(asyncio.wait_for(
            desktop.observe_desktop_access(principal, "desktop"), timeout=2.0,
        ) for principal in principals))

    asyncio.run(run())
    assert reads == [{"desktop"}]


def test_later_request_never_joins_already_read_policy_generation(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    visitor = desktop.DesktopPrincipal(SubjectRef("user", "guest"))
    grant = policy.share(owner, "desktop", visitor.actor)
    first_read = threading.Event()
    release = threading.Event()
    original = desktop._check_desktop_access_batch
    batches = []

    def gated(checks):
        result = original(checks)
        batches.append(len(checks))
        if len(batches) == 1:
            first_read.set()
            assert release.wait(3), "fixture did not release the observation"
        return result

    monkeypatch.setattr(desktop, "_check_desktop_access_batch", gated)

    async def run():
        first = asyncio.create_task(desktop.observe_desktop_access(visitor, "desktop"))
        try:
            assert await asyncio.to_thread(first_read.wait, 3)
            policy.revoke(owner, "desktop", grant["grant_id"])
            second = asyncio.create_task(desktop.observe_desktop_access(visitor, "desktop"))
            await asyncio.sleep(0)
            release.set()
            await asyncio.wait_for(first, 3)
            with pytest.raises(CallerAccessDenied):
                await asyncio.wait_for(second, 3)
        finally:
            release.set()

    asyncio.run(run())
    assert batches == [1, 1]


def test_cancelled_waiters_are_removed_before_native_submission(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    submitted = []

    async def run_native(*args):
        submitted.append(args)
        raise AssertionError("cancelled requests must not run")

    monkeypatch.setattr(runtime_executor, "run_runtime_revocation_control", run_native)
    monkeypatch.setattr(desktop._DesktopRevocationCoordinator, "_COALESCE_SECONDS", 0.05)

    async def run():
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(desktop.observe_desktop_access(owner, "desktop"), 0.001)
        await asyncio.sleep(0.1)
        coordinator = asyncio.get_running_loop()._adaos_desktop_revocation
        assert coordinator.waiter_count == 0 and not coordinator.pending

    asyncio.run(run())
    assert submitted == []


def test_deleted_catalog_entry_cannot_be_allowed_by_batch(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    monkeypatch.setattr(index, "existing_workspace_ids", lambda _: set())
    with pytest.raises(CallerAccessDenied):
        asyncio.run(desktop.observe_desktop_access(owner, "desktop"))


def test_existence_observation_does_not_normalize_or_create_catalog(monkeypatch):
    assert not index.workspace_exists("absent")
    assert not index.existing_workspace_ids(("absent",))
    index.ensure_workspace("desktop")
    monkeypatch.setattr(index, "_ensure_schema", lambda *_: pytest.fail("read must not apply schema"))
    monkeypatch.setattr(index, "get_workspace", lambda *_: pytest.fail("read must not load a manifest"))
    assert index.existing_workspace_ids(("desktop", "absent")) == {"desktop"}


def test_batch_reader_observes_committed_deletion_and_normalized_aliases(monkeypatch):
    index.ensure_workspace("desktop")
    index.ensure_workspace("access-probe")
    sql = index.get_ctx().sql
    reads = []
    fetch = sql.fetch_readonly

    def observe(statement, ids):
        reads.append(ids)
        return fetch(statement, ids)

    monkeypatch.setattr(sql, "fetch_readonly", observe)
    requested = ("default", "desktop", "access-probe", "absent")
    assert index.existing_workspace_ids(requested) == {"default", "desktop", "access-probe"}
    with sql.connect() as con:
        con.execute("DELETE FROM y_workspaces WHERE workspace_id=?", ("access-probe",))
    assert index.existing_workspace_ids(requested) == {"default", "desktop"}
    assert reads == [("desktop", "access-probe", "absent")] * 2


@pytest.mark.parametrize("count, has_reader", [(3, False), (130, True)])
def test_batch_reader_keeps_one_connection_for_fallback_and_large_sets(monkeypatch, count, has_reader):
    ids = tuple(f"access-probe-{i}" for i in range(count))
    index.ensure_workspace(ids[0])
    index.ensure_workspace(ids[-1])
    sql = index.get_ctx().sql
    connect = sql.connect
    opened = []

    def observe(*, read_only=False):
        opened.append(read_only)
        return connect(read_only=read_only)

    if not has_reader:
        monkeypatch.setattr(sql, "fetch_readonly", None)
    monkeypatch.setattr(sql, "connect", observe)
    assert index.existing_workspace_ids(ids) == {ids[0], ids[-1]}
    assert opened == [True]


def test_frame_burst_shares_one_admitted_control_read_not_revocation_reserve(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    original = desktop._check_desktop_frame_access_batch
    batches = []

    def measured(checks):
        batches.append(len(checks))
        return original(checks)

    monkeypatch.setattr(desktop, "_check_desktop_frame_access_batch", measured)
    monkeypatch.setattr(runtime_executor, "run_runtime_revocation_control",
                        lambda *_: pytest.fail("frames must not occupy the revocation reserve"))

    async def run():
        await asyncio.gather(*(desktop.observe_desktop_frame_access(owner, "desktop") for _ in range(100)))
        await desktop.observe_desktop_frame_access(owner, "desktop")

    asyncio.run(run())
    assert batches == [1, 1]


def test_frame_admission_never_reuses_an_already_dispatched_allow(policy, monkeypatch):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    visitor = desktop.DesktopPrincipal(SubjectRef("user", "guest"))
    grant = policy.share(owner, "desktop", visitor.actor)
    first_read = threading.Event()
    release = threading.Event()
    original = desktop._check_desktop_frame_access_batch
    batches = []

    def gated(checks):
        result = original(checks)
        batches.append(len(checks))
        if len(batches) == 1:
            first_read.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(desktop, "_check_desktop_frame_access_batch", gated)

    async def run():
        first = asyncio.create_task(desktop.observe_desktop_frame_access(visitor, "desktop"))
        try:
            assert await asyncio.to_thread(first_read.wait, 5)
            policy.revoke(owner, "desktop", grant["grant_id"])
            second = asyncio.create_task(desktop.observe_desktop_frame_access(visitor, "desktop"))
            await asyncio.sleep(0)
            release.set()
            await first
            with pytest.raises(CallerAccessDenied):
                await second
        finally:
            release.set()

    asyncio.run(run())
    assert batches == [1, 1]


def test_frame_batch_preserves_distinct_subject_and_room_decisions(policy):
    owner = desktop.DesktopPrincipal(policy.access.owner)
    visitor = desktop.DesktopPrincipal(SubjectRef("user", "guest"))
    policy.share(owner, "desktop", visitor.actor)

    async def run():
        return await asyncio.gather(
            desktop.observe_desktop_frame_access(owner, "other"),
            desktop.observe_desktop_frame_access(visitor, "desktop"),
            desktop.observe_desktop_frame_access(visitor, "other"),
            return_exceptions=True,
        )

    results = asyncio.run(run())
    assert results[:2] == [None, None]
    assert isinstance(results[2], CallerAccessDenied)


def test_frame_batch_does_not_mix_authority_contexts(policy, monkeypatch):
    from types import SimpleNamespace
    from adaos.services.agent_context import get_ctx, use_ctx

    owner = desktop.DesktopPrincipal(policy.access.owner)
    contexts = [SimpleNamespace(marker="one"), SimpleNamespace(marker="two")]
    observed = []

    def measured(checks):
        observed.append((get_ctx().marker, len(checks)))
        return dict.fromkeys(checks)

    monkeypatch.setattr(desktop, "_check_desktop_frame_access_batch", measured)

    async def submit(context):
        with use_ctx(context):
            await desktop.observe_desktop_frame_access(owner, "desktop")

    async def run():
        await asyncio.gather(*(submit(context) for context in contexts for _ in range(4)))

    asyncio.run(run())
    assert sorted(observed) == [("one", 1), ("two", 1)]
