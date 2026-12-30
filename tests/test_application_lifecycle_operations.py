from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
from types import SimpleNamespace

import pytest

from test_native_trial_runtime import activation_record, native_paths  # shared synthetic immutable runtime
from adaos.domain.application import Application, ApplicationRelease, RuntimeSelection
from adaos.apps.cli.commands.applications import _apply_capability
from adaos.services.agent_context import get_ctx
from adaos.services.applications.lifecycle_operations import (
    ApplicationLifecycleOperations, cancel_planned_operation,
)
from adaos.services.applications.local_beta_admission import admission_path
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
from adaos.services.applications.trial_runtime import NativeTrialRuntime, TrialRuntimeUnavailable
from adaos.services.artifact_pipeline.candidates import CandidateRecord, CandidateStore
from adaos.services.artifact_pipeline.trial_activation import trial_workspace_root


def test_cli_apply_uses_recovery_authority_for_runtime_recovery_plan():
    assert _apply_capability(SimpleNamespace(plan={"action": "recover_runtime"})) == (
        "applications.recover"
    )
    assert _apply_capability(SimpleNamespace(plan={"action": "renew_beta"})) == (
        "applications.apply"
    )


@pytest.mark.parametrize(('status_code', 'retryable', 'failure_code'), [
    (0, True, 'ReleaseServiceUnavailable'),
    (403, False, 'ReleaseServiceRejected'),
])
def test_finalize_uses_the_root_failure_wrapped_by_attestation_verification(status_code, retryable, failure_code):
    from adaos.services.applications.finalization_runtime import finalization_failure, retryable_finalization_error
    from adaos.services.artifact_pipeline.attestations import ArtifactAttestationVerificationError
    from adaos.services.root.client import RootHttpError

    error = ArtifactAttestationVerificationError('release attestation binding verification failed')
    assert retryable_finalization_error(error) is False
    error.__cause__ = RootHttpError('attestation fetch failed', status_code=status_code)
    assert retryable_finalization_error(error) is retryable
    assert finalization_failure(error) == {'code': failure_code, 'status_code': status_code}


@pytest.mark.asyncio
async def test_lifecycle_observation_runs_while_a_confirmed_operation_is_executing(tmp_path, monkeypatch):
    import asyncio
    from contextlib import suppress
    from threading import Event

    from adaos.services.applications import finalization_runtime, lifecycle_runtime, promotion_reconciliation

    release_operation = Event()
    started = Event()
    event_loop = asyncio.get_running_loop()
    observed_during_operation = asyncio.Event()

    def run_operation(_owner):
        started.set()
        release_operation.wait(timeout=10)

    def observe(_owner, *, observation):
        if started.wait(timeout=5) and not release_operation.is_set():
            event_loop.call_soon_threadsafe(observed_during_operation.set)

    monkeypatch.setattr(promotion_reconciliation, "reconcile_completed_workspace_promotions", lambda _: None)
    monkeypatch.setattr(finalization_runtime, "reconcile_finalizations", run_operation)
    monkeypatch.setattr(lifecycle_runtime, "observe_lifecycle_leases", observe)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    task = asyncio.create_task(lifecycle_runtime._run(owner, "test-observer"))
    try:
        await asyncio.wait_for(observed_during_operation.wait(), timeout=6)
    finally:
        task.cancel()
        release_operation.set()
        with suppress(asyncio.CancelledError):
            await task


@pytest.fixture
def operations(activation_record, monkeypatch):
    activations, release, package = activation_record
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore

    has = ContentAddressedPackageStore.has
    monkeypatch.setattr(ContentAddressedPackageStore, "has", lambda store, digest: digest == package.digest or has(store, digest))
    owner = get_ctx()
    monkeypatch.setattr(owner, "config", SimpleNamespace(subnet_id_value="sn_lifecycle"))
    ops = ApplicationLifecycleOperations(owner)
    config = owner.config
    subnet = str(config.subnet_id_value if hasattr(config, "subnet_id_value") else config.subnet_id)
    subnet = subnet if subnet.startswith("subnet:") else "subnet:" + subnet
    app = Application(application_id="example", legacy_project_id="example", publisher_ref=subnet,
        slug="example", display={"title": "Synthetic lifecycle"}, visibility="private",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "skill:example"},),
        publisher={"publisher_ref": subnet, "display_name": "Synthetic", "subnet_short_ref": "sn_lifecycle",
            "release_key_ref": "subnet-key:release-signing:1", "release_key_fingerprint": package.digest,
            "home_zone": "local-dev", "trust_relation": "local"})
    ops.service.register(app)
    envelope = ApplicationRelease(application_id="example", publisher_ref=subnet,
        project_release=release, accepted_candidate_id="candidate-example", lifecycle="trial",
        acceptance_evidence=({"status": "passed"},), provenance_refs=(release.release_digest,))
    ops.service.register_release(envelope)
    source = release.source_ref
    candidate = CandidateRecord(candidate_id="candidate-example", project_id="example", version="0.1.0",
        source_ref=source, base_release="genesis", base_release_digest="sha256:" + "0" * 64,
        base_source_ref=source, package_digest=package.digest, release_digest=release.release_digest,
        change_ids=("synthetic-lifecycle",), created_at="2026-01-01T00:00:00+00:00",
        updated_at="2026-01-01T00:00:00+00:00", status="accepted")
    CandidateStore(ops.state / "artifact_pipeline/candidates").save(candidate)
    activations.update("candidate-example", health_evidence={"status": "passed"},
                       candidate_ref={"candidate_id": candidate.candidate_id,
                           "release_digest": candidate.release_digest, "package_digest": candidate.package_digest},
                       expires_at="2040-01-01T00:00:00+00:00")
    ops.store.save_runtime_selection(RuntimeSelection(webspace_id="desktop", application_id="example",
        source="local_trial", release_digest=release.release_digest, runtime_root_ref="trial:candidate-example", revision=1),
        expected_revision=0)
    return ops, subnet, activations, candidate


def plan(ops, subnet, action, **extra):
    return ops.plan("example", action, actor_ref="user:owner", subnet_ref=subnet,
        capability="applications.plan", idempotency_key=extra.pop("idempotency_key", "test:" + action),
        expected_revision=extra.pop("expected_revision", ops.observer.snapshot("example")["revision"]), **extra)


def apply(ops, subnet, planned, **extra):
    return ops.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
                     subnet_ref=subnet, capability="applications.apply", **extra)


@pytest.fixture
def verified_operations(operations, monkeypatch):
    # activation_record deliberately uses synthetic package digests. Native
    # package-byte verification has separate fixtures; keep this boundary
    # explicit while testing the reviewed lifecycle transaction itself.
    monkeypatch.setattr(NativeTrialRuntime, "verified_source", lambda runtime, package:
        runtime.root / f"{package.kind}s" / package.artifact_id)
    monkeypatch.setattr(ApplicationLifecycleOperations, "_verify_workspace_admission", lambda *_: None)
    from adaos.services.applications import test_acceptance

    monkeypatch.setattr(test_acceptance, "require_candidate_test_acceptance", lambda *_: {"status": "passed"})
    return operations


@pytest.mark.parametrize("change", ["none", "additional_placement", "changed_placement", "promotion_journal"])
def test_legacy_publication_error_can_only_release_proven_preflight_fence(verified_operations, monkeypatch, change):
    from adaos.services.applications.finalization_recovery import settle_recovered_finalization
    from adaos.services.applications.transition_observation import operation_task_action, operation_task

    ops, subnet, _, candidate = verified_operations
    planned = plan(ops, subnet, "promote_stable")
    operation = ops.store.get_operation(planned["operation_id"])
    confirmation = {"confirmed": True, "plan_digest": operation.plan_digest,
                    "actor_ref": operation.actor_ref, "subnet_ref": operation.subnet_ref}
    applying = ops.service._transition_operation(operation, "applying", result={"confirmation": confirmation})
    blocked = ops.service._transition_operation(applying, "unknown", recovery_reason="PublicationError", result={
        "confirmation": confirmation, "execution": {"status": "blocked", "attempts": 1,
                                                    "failure": {"code": "FinalizationBlocked"}}})
    action = operation_task_action(blocked.to_dict())
    assert action == {"type": "recover_lifecycle", "operation_id": operation.operation_id,
                      "plan_digest": operation.plan_digest, "idempotency_key": operation.idempotency_key}
    assert operation_task_action({**blocked.to_dict(), "result": {"execution": blocked.result["execution"]}}) is None
    assert operation_task_action({**blocked.to_dict(), "status": "applying"}) is None
    selected = ops.store.get_runtime_selection("desktop", "example")
    if change == "additional_placement":
        ops.store.save_runtime_selection(replace(selected, webspace_id="extra", revision=1), expected_revision=0,
                                         join_existing=True)
    elif change == "changed_placement":
        ops.store.save_runtime_selection(replace(selected, revision=selected.revision + 1), expected_revision=selected.revision)
    elif change == "promotion_journal":
        path = ops.state / "artifact_pipeline/promotions" / CandidateStore(ops.state / "artifact_pipeline/candidates").path(candidate.candidate_id).name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{}", encoding="utf-8")
    placements = ops.store.list_application_runtime_selections("example")
    channels = ops.store.get_channels("example")
    monkeypatch.setattr(ops, "_effect", lambda *_: pytest.fail("preflight settlement must not execute publication"))
    if change in {"none", "additional_placement"}:
        result = ops.apply(operation.operation_id, plan_digest=operation.plan_digest, actor_ref="user:owner",
                           subnet_ref=subnet, capability="applications.recover", recover=True)
        assert result["status"] == "failed"
        assert result["recovery_reason"] == "PublicationPreflightRejected"
        assert result["result"]["execution"]["effects_started"] is False
        assert "retained Beta can be reviewed again" in operation_task(result)["error"]
        assert operation_task_action(result) is None
    else:
        assert settle_recovered_finalization(ops, blocked) is None
        assert ops.store.get_operation(operation.operation_id).status == "unknown"
    assert ops.store.list_application_runtime_selections("example") == placements
    assert ops.store.get_channels("example") == channels


@pytest.mark.parametrize("promotion_started", [False, True])
def test_stale_stable_review_releases_only_an_unstarted_cutover(verified_operations, monkeypatch, promotion_started):
    from adaos.services.applications.data_lifecycle import LocalApplicationDataLifecycle
    from adaos.services.applications.finalization_recovery import settle_recovered_finalization
    from adaos.services.applications.publication_attempts import StableAdoptionAttempts, reviewed_publication
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    ops, subnet, activations, candidate = verified_operations
    channel = ApplicationRuntimeChannel(ops.state, "example")
    channel_before = channel.read_snapshot()
    shared = channel_before.selected_edition.place("shared")
    channel.select(shared, expected_revision=0, join_existing=True,
                   expected_edition_revision=channel_before.edition_revision)

    def confirm(key):
        return ops.finalize("example", candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
                            expected_revision=ops.observer.snapshot("example")["revision"], actor_ref="user:owner",
                            subnet_ref=subnet, capability="applications.publish", idempotency_key=key)

    original = confirm("original-finalize")
    plan = original["plan"]
    lifecycle = LocalApplicationDataLifecycle(state_root=ops.state, private_root=ops.workspace.parent,
        application_id="example", candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
        stable_digest=plan["stable_release_digest"], components=())
    attempts = StableAdoptionAttempts(lifecycle)
    with reviewed_publication({**original, "action": "promote_stable"}):
        reservation = attempts.select()
    cut = channel.read_snapshot()
    assert channel.detach_placement(cut.placement("shared"), expected_channel=cut.review_payload()) == "detached"
    op = ops.store.get_operation(original["operation_id"])
    blocked = ops.service._transition_operation(op, "unknown", recovery_reason="RuntimeChannelConflict", result={
        **op.result, "execution": {"attempts": 5, "status": "blocked", "effects_started": True,
                                   "failure": {"code": "FinalizationBlocked"}}})
    if promotion_started:
        candidate_path = CandidateStore(ops.state / "artifact_pipeline/candidates").path(candidate.candidate_id)
        atomic_write_json(ops.state / "artifact_pipeline/promotions" / candidate_path.name, {"phase": "channel_moved"})
        assert settle_recovered_finalization(ops, blocked) is None
        assert ops.store.get_operation(op.operation_id).status == "unknown"
        assert attempts.current() == reservation
        return

    retained_beta = activations.load(candidate.candidate_id)
    retained_cut = channel.read_snapshot()
    retained_channels = ops.store.get_channels("example")
    monkeypatch.setattr(ops, "_effect", lambda *_: pytest.fail("A stale review must never execute publication"))
    result = ops.apply(op.operation_id, plan_digest=op.plan_digest, actor_ref="user:owner",
                       subnet_ref=subnet, capability="applications.recover", recover=True)
    assert result["status"] == "failed"
    assert result["result"]["execution"]["failure"] == {"code": "SelectedTrialChanged", "stage": "preflight"}
    assert channel.read_snapshot() == retained_cut
    assert activations.load(candidate.candidate_id) == retained_beta
    assert ops.store.get_channels("example") == retained_channels
    fresh = confirm("fresh-finalize")
    with reviewed_publication({**fresh, "action": "promote_stable"}):
        assert attempts.select()["review_id"] == fresh["operation_id"]
    assert attempts.current()["review_id"] == fresh["operation_id"]
    assert channel.pending_transitions() == ()


def test_installed_local_beta_does_not_edit_trial_lease_or_publish(operations):
    ops, subnet, activations, candidate = operations
    before = activations.load(candidate.candidate_id)
    planned = plan(ops, subnet, "retain_local_beta")
    result = apply(ops, subnet, planned)
    assert result["status"] == "succeeded"
    assert activations.load(candidate.candidate_id) == before
    assert ops.observer.snapshot("example")["runtime"]["admission_kind"] == "installed_local_beta"
    assert ops.observer.snapshot("example")["runtime"]["expires_at"] is None
    assert apply(ops, subnet, planned) == result
    # The old temporary lease can expire; explicit installation is now the
    # distinct authority. No application code is invoked by this test.
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    assert NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)


def test_healthy_temporary_beta_can_be_opened_from_another_webspace_without_read_side_effects(operations):
    ops, _, _, candidate = operations
    here = ops.observer.snapshot("example", webspace_id="desktop", runtime_revisions={"status": "aligned"})
    remote = ops.observer.snapshot("example", webspace_id="root-desktop", runtime_revisions={"status": "aligned"})
    assert here["actions"]["open"]["eligible"]
    assert remote["runtime"]["release_digest"] == candidate.release_digest
    assert remote["runtime"]["admission"] == "admitted"
    assert remote["actions"]["open"]["eligible"]
    assert remote["actions"]["open"]["reason"] == here["actions"]["open"]["reason"]
    assert remote["runtime"]["webspace_ids"] == ["desktop"]
    assert [item.webspace_id for item in ops.store.list_application_runtime_selections("example")] == ["desktop"]
    assert remote["actions"]["promote_stable"] == here["actions"]["promote_stable"]


def test_recovery_plan_distinguishes_failed_finalize_from_beta_preparation(operations, monkeypatch):
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep
    from adaos.services.applications import lifecycle_recovery
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.sdk import applications
    from adaos.services.root_mcp import applications_plane
    from adaos.services.root_mcp.model import RootMcpToolError
    ops, subnet, _, candidate = operations
    channel = ApplicationRuntimeChannel(ops.state, 'example')
    selected = channel.read()
    target = selected[0].advance(expected_revision=selected[0].revision, source='stable_installation',
        release_digest=candidate.release_digest, runtime_root_ref='workspace')
    with pytest.raises(RuntimeChannelConflict):
        ApplicationRuntimeTransition(channel).run(f'application-stable:example:{candidate.candidate_id}',
            contract_digest='sha256:' + 'a' * 64, expected=selected, target=target,
            steps=[TransitionStep('publish_verify', lambda _: {'ok': False})])
    projected = ops.observer.snapshot('example')
    assert projected['data']['recovery_candidate_id'] == candidate.candidate_id
    reviewed = plan(ops, subnet, 'recover_runtime')
    assert reviewed['plan']['recovery_mode'] == 'cancel_finalize_before_effects'
    calls = []

    def cancel(owner, candidate_id, **kwargs):
        calls.append((candidate_id, kwargs['release_digest']))
        if len(calls) == 1:
            raise NavigationProjectionUnavailable("addressed_projection_pending")
        return {'ok': True, 'selected_beta_retained': True}

    monkeypatch.setattr(lifecycle_recovery, 'cancel_local_finalize_before_effects', cancel)
    monkeypatch.setattr(applications_plane, "_mcp_mutation_context",
                        lambda arguments, capability: {"actor_ref": "user:owner", "subnet_ref": subnet,
                            "capability": capability, "idempotency_key": arguments["idempotency_key"]})
    args = {key: reviewed[key] for key in ("operation_id", "plan_digest", "idempotency_key")}
    with pytest.raises(RootMcpToolError) as error:
        applications_plane._handle_lifecycle_recover(args, dry_run=False)
    assert error.value.code == "application_registry_unavailable"
    assert error.value.details == {"reason_code": "addressed_projection_pending", "retryable": True}
    operation = applications.get_operation(reviewed["operation_id"])
    assert operation["status"] == "unknown"
    assert operation["recovery_reason"] == "addressed_projection_pending"
    assert channel.read() == selected

    result = applications_plane._handle_lifecycle_recover(args, dry_run=False)["operation"]
    assert result["status"] == "succeeded"
    assert calls == [(candidate.candidate_id, candidate.release_digest)] * 2
    assert channel.read() == selected


def test_recovery_projection_prefers_durable_operation_candidate_over_workspace_target():
    from adaos.services.applications.lifecycle import _recovery_candidate_id
    operation = SimpleNamespace(plan={'candidate_id': 'candidate-reviewed'})
    transition = {'intent': {'target': {'runtime_root_ref': 'workspace'},
        'expected': [{'runtime_root_ref': 'trial:candidate-selected'}]}}
    assert _recovery_candidate_id(operation=operation, transition=transition,
        selected_candidate_id='candidate-selected') == 'candidate-reviewed'


def test_finalize_recovery_delegates_stateful_no_effect_proof_to_data_lifecycle(
    tmp_path, monkeypatch
):
    from adaos.services.applications import lifecycle_recovery
    from adaos.services.applications import local_release_transition
    from adaos.services.artifact_pipeline import trial_activation
    from adaos.services.applications.trial_runtime import NativeTrialRuntime

    stable_digest = 'sha256:' + '1' * 64
    release_digest = 'sha256:' + '2' * 64
    application = SimpleNamespace(
        application_id='example', legacy_project_id='example',
        publisher_ref='subnet:owner')
    store = SimpleNamespace(
        list_source_applications=lambda kind, project_id, *, require_addressed: (
            (application,) if (kind, project_id) == ("project", application.legacy_project_id) else ()
        ),
        get_release=lambda *_: SimpleNamespace(project_release=object()),
        get_installation=lambda *_: SimpleNamespace(
            status='active', installed_release_digest=stable_digest),
        get_channels=lambda *_: {'channels': {'stable': stable_digest}},
    )
    monkeypatch.setattr(lifecycle_recovery, 'ApplicationLifecycleOperations',
        lambda owner: SimpleNamespace(_authorize=lambda *_args: None, owner=owner, service=SimpleNamespace(store=store),
                                      state=owner.paths.state_dir(), workspace=owner.paths.workspace_dir()))
    monkeypatch.setattr(NativeTrialRuntime, '_resolve_immutable',
        lambda *_args, **_kwargs: SimpleNamespace(project_id='example', candidate_id='candidate'))
    monkeypatch.setattr(trial_activation, 'load_workspace_lock', lambda *_:
        SimpleNamespace(slots=(SimpleNamespace(
            project_id='example', release_digest=stable_digest),)))
    monkeypatch.setattr(lifecycle_recovery, 'request_materialization',
        lambda *_args: {'ok': True})

    calls = []
    def abort(*, verify_source, source_guard):
        with source_guard():
            calls.append(verify_source('proof'))
        return {'operation_id': 'application-stable:example:candidate'}
    lifecycle = SimpleNamespace(
        # Stateful ownership must use the journal's receipt/artifact proof,
        # rather than being rejected before that proof can run.
        components=(object(),), stable_digest=stable_digest,
        abort_stable_adoption_before_effects=abort)
    monkeypatch.setattr(local_release_transition, 'bind_local_data_lifecycle',
        lambda *_args, **_kwargs: lifecycle)

    owner = SimpleNamespace(authority_context=None, paths=SimpleNamespace(
        state_dir=lambda: tmp_path / 'state',
        workspace_dir=lambda: tmp_path / 'workspace'))
    result = lifecycle_recovery.cancel_local_finalize_before_effects(
        owner, 'candidate', release_digest=release_digest,
        actor_ref='user:owner', subnet_ref='subnet:owner',
        capability='applications.recover')

    assert calls == [{'ok': True, 'release_digest': stable_digest,
                      'source_verified': True,
                      'workspace_registration_verified': True}]
    assert result['status'] == 'finalize_cancelled'


def test_multi_webspace_admission_compares_exact_identities_not_storage_order(operations):
    ops, subnet, _, candidate = operations
    selected = ops.store.get_runtime_selection("desktop", "example")
    ops.store.save_runtime_selection(replace(selected, webspace_id="another-room", revision=1), expected_revision=0)
    # The raw channel preserves insertion order; the public store is sorted.
    assert ApplicationRuntimeChannel(ops.state, "example").read()[0].webspace_id == "desktop"
    assert apply(ops, subnet, plan(ops, subnet, "retain_local_beta"))["status"] == "succeeded"


def test_sdk_returns_durable_unknown_receipt_but_never_masks_wrong_actor(operations, monkeypatch):
    ops, subnet, _, _ = operations
    from adaos.sdk import applications as sdk
    planned = plan(ops, subnet, "retain_local_beta")

    def interrupted(*_args, **_kwargs):
        raise RuntimeChannelConflict("SyntheticUnconfirmedEffect")

    monkeypatch.setattr(NativeTrialRuntime, "resolve", interrupted)
    result = sdk.apply_lifecycle_operation(planned["operation_id"], plan_digest=planned["plan_digest"],
        actor_ref="user:owner", subnet_ref=subnet, capability="applications.apply", idempotency_key=planned["idempotency_key"])
    assert result["status"] == "unknown"
    with pytest.raises(PermissionError):
        sdk.apply_lifecycle_operation(planned["operation_id"], plan_digest=planned["plan_digest"],
            actor_ref="user:other", subnet_ref=subnet, capability="applications.apply", idempotency_key=planned["idempotency_key"])


def test_accepted_expired_trial_is_not_silently_installed(operations):
    ops, subnet, activations, candidate = operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    with pytest.raises(RuntimeChannelConflict, match="HealthyAccepted"):
        plan(ops, subnet, "retain_local_beta")
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)


def test_expired_beta_renewal_requires_review_and_preserves_identity_data_and_deadline(verified_operations):
    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    before = activations.load(candidate.candidate_id)
    selections = ops.store.list_runtime_selections()
    root = trial_workspace_root(ops.workspace, candidate.candidate_id)
    retained = root / "retained-user-data.txt"
    retained.write_text("keep", encoding="utf-8")
    planned = plan(ops, subnet, "renew_beta")
    assert activations.load(candidate.candidate_id) == before
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)
    result = apply(ops, subnet, planned)
    assert result["status"] == "succeeded"
    renewed = activations.load(candidate.candidate_id)
    assert renewed["expires_at"] == planned["plan"]["renewed_expires_at"]
    assert renewed["runtime_binding"] == before["runtime_binding"]
    assert renewed["candidate_ref"] == before["candidate_ref"]
    assert retained.read_text(encoding="utf-8") == "keep"
    assert ops.store.list_runtime_selections() == selections
    assert NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)
    assert apply(ops, subnet, planned) == result
    assert activations.load(candidate.candidate_id) == renewed
    assert not admission_path(ops.state, candidate.candidate_id).exists()
    action = ops.observer.snapshot("example")["actions"]["renew_beta"]
    assert action["eligible"] is False
    assert action["reason"] == "BetaRenewalNotDue"
    with pytest.raises(RuntimeChannelConflict, match="BetaRenewalNotDue"):
        plan(ops, subnet, "renew_beta", idempotency_key="unnecessary-second-renewal")


@pytest.mark.parametrize("hours, eligible", [(49, False), (48, True), (1, True), (-1, True)])
def test_renewal_is_due_only_when_temporary_beta_is_expiring_or_expired(operations, hours, eligible):
    ops, _, activations, candidate = operations
    observed = datetime(2026, 11, 16, tzinfo=timezone.utc)
    deadline = observed + timedelta(hours=hours)
    activations.update(candidate.candidate_id, expires_at=deadline.isoformat())
    model = ops.observer.snapshot("example", now=observed)
    assert model["actions"]["renew_beta"]["eligible"] is eligible
    assert model["runtime"]["expires_at"] == deadline.isoformat()


def test_expired_beta_renewal_rejects_changed_review(verified_operations):
    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    planned = plan(ops, subnet, "renew_beta")
    CandidateStore(ops.state / "artifact_pipeline/candidates").save(replace(candidate, status="rejected"))
    with pytest.raises(RuntimeChannelConflict, match="LifecycleRevisionChanged"):
        apply(ops, subnet, planned)
    assert activations.load(candidate.candidate_id)["expires_at"] == "2000-01-01T00:00:00+00:00"


def test_stable_acceptance_requires_publish_authority_and_scopes_expired_admission(verified_operations, monkeypatch):
    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    planned = plan(ops, subnet, "promote_stable")
    with pytest.raises(RuntimeError, match="applications.publish"):
        apply(ops, subnet, planned)
    calls = []
    def accept(owner, app, **kwargs):
        from adaos.services.applications.publication_attempts import _REVIEW
        review = _REVIEW.get()
        assert review["candidate_id"] == candidate.candidate_id
        assert review["recovery_digest"] == planned["plan"]["recovered_adoption_digest"]
        assert review["operation_id"] == planned["operation_id"]
        assert NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)
        calls.append((app, kwargs))
        selected = ops.store.get_runtime_selection("desktop", app)
        ops.store.save_runtime_selection(replace(selected, source="stable_installation", runtime_root_ref="workspace",
            revision=selected.revision + 1), expected_revision=selected.revision)
        return {"ok": True, "release_digest": candidate.release_digest}
    monkeypatch.setattr("adaos.services.applications.candidate_acceptance.accept_selected_candidate", accept)
    from adaos.sdk import applications as sdk
    result = sdk.apply_lifecycle_operation(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
        subnet_ref=subnet, capability="applications.publish", publish=True, idempotency_key="approved-publication")
    assert result["status"] == "succeeded"
    assert calls == [("example", {"webspace_id": "desktop", "candidate_id": candidate.candidate_id,
        "candidate_digest": candidate.package_digest, "actor_ref": "user:owner", "subnet_ref": subnet})]
    assert activations.load(candidate.candidate_id)["expires_at"] == "2000-01-01T00:00:00+00:00"
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)


def test_unconfirmed_publication_does_not_grant_general_expired_beta_admission(verified_operations, monkeypatch):
    ops, subnet, activations, candidate = verified_operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    planned = plan(ops, subnet, "promote_stable")
    def interrupted(*args, **kwargs):
        raise RuntimeError("publication outcome unconfirmed")
    monkeypatch.setattr("adaos.services.applications.candidate_acceptance.accept_selected_candidate", interrupted)
    with pytest.raises(RuntimeError, match="unconfirmed"):
        ops.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
            subnet_ref=subnet, capability="applications.publish")
    assert ops.store.get_operation(planned["operation_id"]).status == "unknown"
    assert ops.observer.snapshot("example")["actions"]["renew_beta"]["eligible"] is False
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)


@pytest.mark.parametrize("authoring", ["missing", "invalid", "ambiguous", "newer"])
def test_core_acceptance_uses_exact_candidate_with_unavailable_authoring(
    verified_operations, monkeypatch, authoring,
):
    """Exercise lifecycle -> Core acceptance with a qualified test-owner boundary."""
    from adaos.sdk.builder import applications, workflow
    from adaos.services.applications import access_management, candidate_acceptance, workspace_adoption
    from adaos.services.root import service as root_service

    ops, subnet, _, candidate = verified_operations
    from adaos.services.applications import publication_readiness
    monkeypatch.setattr(publication_readiness, "verify_candidate_publication_tests",
                        lambda _owner, exact: {"status": "passed", "candidate_id": exact.candidate_id})
    planned = plan(ops, subnet, "promote_stable")
    monkeypatch.setattr(workflow, "get_state", lambda *_args, **_kwargs:
        (_ for _ in ()).throw(AssertionError(f"{authoring} DEV must not govern acceptance")))
    monkeypatch.setattr(applications, "accept_local_trial", lambda *_args, **_kwargs:
        (_ for _ in ()).throw(AssertionError("Core must own acceptance")))
    monkeypatch.setattr(access_management, "ApplicationAccessManagementService", lambda _service:
        SimpleNamespace(promote_trial_verification_for_publication=lambda *_args, **_kwargs:
            {"status": "passed"}, admit_release_stage=lambda *_args, **_kwargs: {"status": "passed"}))
    promotions = []
    def promote(candidate_id, **kwargs):
        assert candidate_id == candidate.candidate_id
        assert kwargs["permission_decision"]["actor"] == "user:owner"
        promotions.append(candidate_id)
        return {"ok": True, "candidate_id": candidate_id,
            "package_digest": candidate.package_digest, "release_digest": candidate.release_digest}
    monkeypatch.setattr(root_service, "RootDeveloperService", lambda **kwargs:
        SimpleNamespace(promote_artifact_candidate=promote))
    monkeypatch.setattr(candidate_acceptance, "finalize_candidate_channel", lambda *_args, **_kwargs:
        {"release_digest": candidate.release_digest})
    def adopt(owner, application_id, **kwargs):
        assert owner is ops.owner
        assert kwargs["candidate_id"] == candidate.candidate_id
        selected = ops.store.get_runtime_selection("desktop", application_id)
        ops.store.save_runtime_selection(replace(selected, source="stable_installation",
            runtime_root_ref="workspace", revision=selected.revision + 1), expected_revision=selected.revision)
        return {"ok": True, "runtime_selection": {"source": "stable_installation"}}
    monkeypatch.setattr(workspace_adoption, "adopt_published_workspace", adopt)
    result = ops.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
        subnet_ref=subnet, capability="applications.publish")
    assert result["status"] == "succeeded"
    assert promotions == [candidate.candidate_id]
    restarted = ApplicationLifecycleOperations(ops.owner)
    assert restarted.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
        subnet_ref=subnet, capability="applications.publish") == result
    assert promotions == [candidate.candidate_id]


def test_healthy_trial_without_complete_test_acceptance_stays_unpublished(verified_operations, monkeypatch):
    from adaos.services.applications import test_acceptance
    from adaos.services.artifact_pipeline.source_validation import SourceValidationError
    from adaos.services.root import service as root_service
    ops, subnet, activations, candidate = verified_operations
    planned = plan(ops, subnet, "promote_stable")
    def failed(*_):
        raise SourceValidationError('The complete Candidate test plan failed')
    monkeypatch.setattr(test_acceptance, 'require_candidate_test_acceptance', failed)
    writes = []
    monkeypatch.setattr(root_service, 'RootDeveloperService', lambda **_: writes.append('external effect'))
    result = ops.apply(planned['operation_id'], plan_digest=planned['plan_digest'],
        actor_ref='user:owner', subnet_ref=subnet, capability='applications.publish')
    assert result['status'] == 'failed'
    assert result['result']['execution']['effects_started'] is False
    failure = result['result']['execution']['failure']
    assert failure['code'] == 'CandidateTestsUnverified' and failure['stage'] == 'preflight'
    assert failure['development_ticket_id'].startswith('dticket.')
    # The real Lifecycle snapshot and selected-release blocker share the
    # prepared current operation owner; neither may enumerate history.
    navigation = ops.store._navigation_projection()
    navigation.rebuild(ops.store)
    navigation.rebuild_operations(ops.store)
    monkeypatch.setattr(ops.owner, "application_registry_profile_required", True, raising=False)
    monkeypatch.setattr(ops.store, "_operation_summaries", lambda: pytest.fail("Lifecycle scanned operation history"))
    snapshot = ops.observer.snapshot('example')
    assert snapshot['operation']['operation_id'] == planned['operation_id']
    assert snapshot['operation']['status'] == 'failed'
    assert snapshot['actions']['deactivate_beta']['eligible']
    assert not writes
    assert ops.store.get_runtime_selection('desktop', 'example').source == 'local_trial'
    assert activations.load(candidate.candidate_id)['status'] == 'active'


def test_changed_release_permissions_refuse_publication_before_effects(verified_operations, monkeypatch):
    from adaos.services.applications import candidate_acceptance

    ops, subnet, activations, candidate = verified_operations
    reviewed = plan(ops, subnet, "promote_stable")
    release = ops.store.get_release("example", candidate.release_digest)
    profile = release.permission_profile.to_dict()
    profile["privacy_labels"] = {**profile["privacy_labels"], "tracking": True}
    changed = replace(release, permission_profile=profile)
    assert changed.release_digest == release.release_digest
    path = ops.store._release_path(release.application_id, release.release_digest)
    path.write_text(json.dumps(changed.to_dict()), encoding="utf-8")
    monkeypatch.setattr(candidate_acceptance, "accept_selected_candidate",
                        lambda *_args, **_kwargs: pytest.fail("a changed permission profile reached publication"))

    result = ops.apply(reviewed["operation_id"], plan_digest=reviewed["plan_digest"],
                       actor_ref="user:owner", subnet_ref=subnet, capability="applications.publish")
    assert result["status"] == "failed"
    assert result["result"]["execution"]["effects_started"] is False
    assert result["result"]["execution"]["failure"]["code"] == "PublicationVerificationRequired"
    assert result["result"]["execution"]["failure"]["reason_code"] == "application_permission_review_changed"
    assert ops.store.get_runtime_selection("desktop", "example").source == "local_trial"
    assert activations.load(candidate.candidate_id)["status"] == "active"


@pytest.mark.parametrize("difference", ["package", "release", "owner", "status"])
def test_immutable_acceptance_rejects_wrong_candidate_before_effects(operations, monkeypatch, difference):
    from adaos.services.applications.candidate_acceptance import accept_selected_candidate
    ops, subnet, _, candidate = operations
    changed = {"package": {"package_digest": "sha256:" + "f" * 64},
        "release": {"release_digest": "sha256:" + "e" * 64},
        "owner": {"project_id": "another"}, "status": {"status": "rejected"}}[difference]
    CandidateStore(ops.state / "artifact_pipeline/candidates").save(replace(candidate, **changed))
    before = ops.store.get_runtime_selection("desktop", "example")
    with pytest.raises(ValueError, match="Exact selected publisher Candidate"):
        accept_selected_candidate(ops.owner, "example", webspace_id="desktop",
            candidate_id=candidate.candidate_id, candidate_digest=candidate.package_digest,
            actor_ref="user:owner", subnet_ref=subnet)
    assert ops.store.get_runtime_selection("desktop", "example") == before


def test_confirmed_acceptance_waits_for_recovery_relocation_and_resumes_original_intent(
    verified_operations, monkeypatch,
):
    from adaos.services.applications.finalization_runtime import reconcile_finalizations
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
    from adaos.services.node_maintenance.migration import gate_paths
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    ops, subnet, _, candidate = verified_operations
    planned = plan(ops, subnet, "promote_stable")
    gate, _ = gate_paths(ops.workspace.parent / "recovery/applications")
    atomic_write_json(gate, {"job_id": "synthetic-relocation", "status": "running"})
    calls = []
    def accept(owner, app, **kwargs):
        calls.append(kwargs["candidate_id"])
        selected = ops.store.get_runtime_selection("desktop", app)
        ops.store.save_runtime_selection(replace(selected, source="stable_installation",
            runtime_root_ref="workspace", revision=selected.revision + 1), expected_revision=selected.revision)
        return {"ok": True, "release_digest": candidate.release_digest}
    monkeypatch.setattr("adaos.services.applications.candidate_acceptance.accept_selected_candidate", accept)
    with pytest.raises(PublicationPreconditionFailed) as interrupted:
        ops.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
            subnet_ref=subnet, capability="applications.publish")
    assert interrupted.value.code == "RecoveryRelocationInProgress"
    waiting = ops.store.get_operation(planned["operation_id"])
    assert waiting.result["execution"]["status"] == "retrying"
    assert waiting.result["execution"]["effects_started"] is False
    assert calls == []
    confirmation = waiting.result["confirmation"]
    atomic_write_json(gate, {"status": "cancelled"})
    result = reconcile_finalizations(ops.owner,
        now=datetime.fromisoformat(waiting.result["execution"]["retry_at"]) + timedelta(seconds=1))
    assert result == [{"operation_id": planned["operation_id"], "status": "succeeded"}]
    assert calls == [candidate.candidate_id]
    assert ops.store.get_operation(planned["operation_id"]).result["confirmation"] == confirmation


def test_interrupted_stable_preflight_can_retry_the_original_confirmation(verified_operations):
    ops, subnet, _, candidate = verified_operations
    submitted = ops.finalize("example", candidate_id=candidate.candidate_id, release_digest=candidate.release_digest,
        expected_revision=ops.observer.snapshot("example")["revision"], actor_ref="user:owner", subnet_ref=subnet,
        capability="applications.publish", idempotency_key="retry-exact")
    op = ops.store.get_operation(submitted["operation_id"])
    failed = ops.service._transition_operation(op, "failed", result={
        **op.result, "execution": {"status": "blocked", "attempts": 1, "effects_started": False,
            "failure": {"code": "CandidateTestExecutionUnavailable"}}})
    resumed = ops.retry_finalization_checks(failed.operation_id, actor_ref="user:owner", subnet_ref=subnet,
        release_digest=candidate.release_digest, candidate_id=candidate.candidate_id)
    assert resumed["operation_id"] == failed.operation_id
    assert resumed["result"]["confirmation"] == failed.result["confirmation"]
    assert resumed["result"]["execution"] == {"status": "queued", "attempts": 0, "effects_started": False}


def test_beta_renewal_does_not_bypass_package_integrity(operations, monkeypatch):
    ops, subnet, activations, candidate = operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    def changed(*args):
        raise TrialRuntimeUnavailable("Trial source differs from its package")
    monkeypatch.setattr(NativeTrialRuntime, "verified_source", changed)
    with pytest.raises(TrialRuntimeUnavailable, match="differs from its package"):
        plan(ops, subnet, "renew_beta")
    assert activations.load(candidate.candidate_id)["expires_at"] == "2000-01-01T00:00:00+00:00"
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)


def test_missing_trial_archive_blocks_renewal_and_acceptance(operations, monkeypatch):
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore

    ops, subnet, activations, candidate = operations
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    before = ops.observer.snapshot("example")
    assert all(before['actions'][action]['eligible'] for action in ('renew_beta', 'promote_stable'))
    monkeypatch.setattr(ContentAddressedPackageStore, 'has', lambda *_: False)
    snapshot = ops.observer.snapshot("example")
    assert snapshot['revision'] != before['revision']
    assert snapshot['candidate']['missing_package'] == {
        'component_ref': 'skill:example', 'package_digest': candidate.package_digest}
    for action in ('renew_beta', 'promote_stable'):
        observed = snapshot['actions'][action]
        assert not observed['eligible'] and observed['reason'] == 'TrialPackageUnavailable'
        with pytest.raises(PublicationPreconditionFailed, match='exact package required by this Beta'):
            plan(ops, subnet, action)
    assert not ops.store.list_operations('example')


@pytest.mark.parametrize("action", ["renew_beta", "promote_stable"])
def test_beta_change_requires_a_user_actor_even_with_application_capability(operations, action):
    ops, subnet, _, _ = operations
    with pytest.raises(PermissionError, match="RequiresUserDecision"):
        ops.plan("example", action, actor_ref="service:automation", subnet_ref=subnet,
            capability="applications.plan", idempotency_key="unapproved", expected_revision=ops.observer.snapshot("example")["revision"])


def test_admission_rechecks_candidate_and_immutable_runtime(operations):
    ops, subnet, _, candidate = operations
    apply(ops, subnet, plan(ops, subnet, "retain_local_beta"))
    CandidateStore(ops.state / "artifact_pipeline/candidates").save(replace(candidate, status="rejected"))
    with pytest.raises(ValueError, match="accepted Candidate"):
        NativeTrialRuntime.resolve(ops.owner, candidate.candidate_id, candidate.release_digest)
    recovery = NativeTrialRuntime._resolve_immutable(ops.owner, candidate.candidate_id,
                                                    candidate.release_digest, for_data_recovery=True)
    with pytest.raises(TrialRuntimeUnavailable, match="cannot execute"):
        recovery.context()


def test_plans_are_exact_idempotent_and_stale_apply_is_rejected(operations):
    ops, subnet, activations, candidate = operations
    revision = ops.observer.snapshot("example")["revision"]
    first = plan(ops, subnet, "retain_local_beta", expected_revision=revision)
    assert plan(ops, subnet, "retain_local_beta", expected_revision=revision) == first
    with pytest.raises(RuntimeChannelConflict, match="DifferentLifecycleIntent"):
        plan(ops, subnet, "deactivate_beta", idempotency_key="test:retain_local_beta", expected_revision=revision)
    activations.update(candidate.candidate_id, expires_at="2039-01-01T00:00:00+00:00")
    with pytest.raises(RuntimeChannelConflict, match="RevisionChanged"):
        apply(ops, subnet, first)
    assert not admission_path(ops.state, candidate.candidate_id).exists()


def test_cancel_is_durable_and_cannot_cancel_execution(operations):
    ops, subnet, _, _ = operations
    planned = plan(ops, subnet, "retain_local_beta")
    cancelled = cancel_planned_operation(ops.owner, planned["operation_id"], plan_digest=planned["plan_digest"],
        actor_ref="user:owner", subnet_ref=subnet, capability="applications.plan")
    assert cancelled["status"] == "cancelled"
    with pytest.raises(RuntimeChannelConflict):
        apply(ops, subnet, planned)


def test_legacy_apply_cannot_misinterpret_lifecycle_operation_as_remove(operations):
    ops, subnet, _, _ = operations
    planned = plan(ops, subnet, "retain_local_beta")
    from adaos.services.applications.service import ApplicationServiceError
    with pytest.raises(ApplicationServiceError, match="Core lifecycle"):
        ops.service.apply_operation(planned["operation_id"], plan_digest=planned["plan_digest"],
            idempotency_key=planned["idempotency_key"], actor_ref="user:owner", subnet_ref=subnet,
            capability="applications.apply")


def test_selected_trial_cannot_be_deleted_and_actor_cannot_be_substituted(operations):
    ops, subnet, _, _ = operations
    with pytest.raises(RuntimeChannelConflict, match="TrialReferenced"):
        plan(ops, subnet, "delete_trial")
    planned = plan(ops, subnet, "retain_local_beta")
    with pytest.raises(PermissionError):
        ops.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:other",
                  subnet_ref=subnet, capability="applications.apply")


@pytest.mark.parametrize("unplaced", [False, True])
def test_deactivation_retains_candidate_decision_and_beta_data(operations, monkeypatch, unplaced):
    ops, subnet, _, candidate = operations
    from adaos.services.applications.data_lifecycle import LocalApplicationDataLifecycle
    from adaos.services.applications import local_release_transition
    channel = ApplicationRuntimeChannel(ops.state, "example")
    channel.retire()
    data = LocalApplicationDataLifecycle(state_root=ops.state,
        private_root=ops.workspace.parent, application_id="example", candidate_id=candidate.candidate_id,
        release_digest=candidate.release_digest, stable_digest=None, components=())
    data.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    if unplaced:
        current = channel.read_snapshot()
        assert channel.detach_placement(current.placements[0], expected_channel=current.review_payload()) == "detached"
    monkeypatch.setattr(local_release_transition, "bind_local_data_lifecycle", lambda *_, **kw: data)
    root = trial_workspace_root(ops.workspace, candidate.candidate_id)
    (root / ".adaos/data-transition.json").write_text('{"stable_release_digest":null}', encoding="utf-8")
    payload = root / "retained-test-data.json"
    payload.write_text('{"synthetic":true}', encoding="utf-8")
    planned = plan(ops, subnet, "deactivate_beta", acknowledge_write_loss=True)
    reviewed = channel.read_snapshot()
    assert planned["plan"]["expected_channel"] == reviewed.review_payload()
    assert apply(ops, subnet, planned)["status"] == "succeeded"
    retired = channel.read_snapshot()
    assert retired.placements == () and retired.selected_edition is None and payload.is_file()
    assert retired.edition_revision == reviewed.edition_revision + 1
    assert CandidateStore(ops.state / "artifact_pipeline/candidates").load(candidate.candidate_id).status == "accepted"


def test_unused_trial_deletion_is_recoverable_and_keeps_data(operations):
    ops, subnet, activations, candidate = operations
    ApplicationRuntimeChannel(ops.state, "example").retire()
    root = trial_workspace_root(ops.workspace, candidate.candidate_id)
    (root / "retained-test-data.json").write_text('{"synthetic":true}', encoding="utf-8")
    planned = plan(ops, subnet, "delete_trial", candidate_id=candidate.candidate_id)
    assert apply(ops, subnet, planned)["status"] == "succeeded"
    assert not root.exists()
    deletion = activations.load(candidate.candidate_id)["lifecycle_deletion"]
    from pathlib import Path
    assert (Path(deletion["archive"]) / "retained-test-data.json").is_file()


@pytest.mark.parametrize("unplaced", [False, True])
def test_admission_only_preserves_live_execution_and_exact_channel(operations, unplaced):
    ops, subnet, _, candidate = operations
    channel = ApplicationRuntimeChannel(ops.state, "example")
    before = channel.read_snapshot()
    if unplaced:
        assert channel.detach_placement(before.placements[0], expected_channel=before.review_payload()) == "detached"
        before = channel.read_snapshot()
    planned = plan(ops, subnet, "retain_local_beta")
    assert planned["plan"]["expected_channel"] == before.review_payload()
    with channel.execution("trial:candidate-example", candidate.release_digest):
        assert apply(ops, subnet, planned)["status"] == "succeeded"
        assert admission_path(ops.state, candidate.candidate_id).is_file()
    assert channel.read_snapshot() == before


def test_unplaced_selected_trial_renewal_changes_lease_not_placement(verified_operations):
    ops, subnet, activations, candidate = verified_operations
    channel = ApplicationRuntimeChannel(ops.state, "example")
    before = channel.read_snapshot()
    assert channel.detach_placement(before.placements[0], expected_channel=before.review_payload()) == "detached"
    before = channel.read_snapshot()
    activations.update(candidate.candidate_id, expires_at="2000-01-01T00:00:00+00:00")
    reviewed = plan(ops, subnet, "renew_beta")
    assert reviewed["plan"]["expected_channel"] == before.review_payload()
    assert apply(ops, subnet, reviewed)["status"] == "succeeded"
    assert channel.read_snapshot() == before
    assert activations.load(candidate.candidate_id)["expires_at"] == reviewed["plan"]["renewed_expires_at"]


def test_unresolved_generation_jobs_block_trial_deletion(operations):
    ops, subnet, _, candidate = operations
    ApplicationRuntimeChannel(ops.state, "example").retire()
    root = trial_workspace_root(ops.workspace, candidate.candidate_id)
    path = root / ".runtime/state/content-generation" / ("a" * 64) / (("b" * 64) + ".json")
    path.parent.mkdir(parents=True)
    path.write_text('{"status":"queued","request_id":"synthetic"}', encoding="utf-8")
    with pytest.raises(RuntimeChannelConflict, match="UnresolvedGenerationJobs"):
        plan(ops, subnet, "delete_trial", candidate_id=candidate.candidate_id)


def test_lost_deletion_metadata_ack_is_reconciled_without_overwrite(operations, monkeypatch):
    ops, subnet, activations, candidate = operations
    ApplicationRuntimeChannel(ops.state, "example").retire()
    planned = plan(ops, subnet, "delete_trial", candidate_id=candidate.candidate_id)
    original = type(activations).update

    def interrupt(self, candidate_id, **changes):
        if "lifecycle_deletion" in changes:
            raise OSError("synthetic interrupted metadata write")
        return original(self, candidate_id, **changes)

    with monkeypatch.context() as scoped:
        scoped.setattr(type(activations), "update", interrupt)
        with pytest.raises(OSError):
            apply(ops, subnet, planned)
    assert ops.store.get_operation(planned["operation_id"]).status == "unknown"
    result = ops.apply(planned["operation_id"], plan_digest=planned["plan_digest"], actor_ref="user:owner",
                       subnet_ref=subnet, capability="applications.recover", recover=True)
    assert result["status"] == "succeeded"
    assert activations.load(candidate.candidate_id)["lifecycle_deletion"]["operation_id"] == planned["operation_id"]


def test_core_clock_observes_expiry_without_opening_any_application(operations):
    ops, _, _, _ = operations
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    events = LifecycleEvents(ops.state)
    assert observe_lifecycle_leases(ops.owner, now=datetime(2039, 12, 30, tzinfo=timezone.utc))["changed"] == 1
    first = events.poll(limit=1)
    assert first["events"][0]["observation"]["admission"] == "expiring"
    assert observe_lifecycle_leases(ops.owner, now=datetime(2039, 12, 30, 0, 1, tzinfo=timezone.utc))["changed"] == 0
    assert observe_lifecycle_leases(ops.owner, now=datetime(2040, 1, 2, tzinfo=timezone.utc))["changed"] == 1
    resumed = LifecycleEvents(ops.state).poll(cursor=first["cursor"])
    assert len(resumed["events"]) == 1
    assert resumed["events"][0]["observation"]["reason"] == "TrialExpired"


def test_core_wakes_at_trial_admission_boundaries_between_watchdog_ticks(operations, monkeypatch):
    import asyncio
    import time

    from adaos.services.applications import lifecycle_runtime
    from adaos.services.applications.lifecycle import EXPIRING_SECONDS
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application

    ops, _, _, _ = operations
    ops.store.save_application(application("neighbor"), expected_revision=0)
    channel = ApplicationRuntimeChannel(ops.state, "example")
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    navigation = ops.store._navigation_projection()
    navigation.rebuild(ops.store)
    navigation.rebuild_operations(ops.store)
    expiry = datetime(2040, 1, 1, tzinfo=timezone.utc)
    warning = expiry - timedelta(seconds=EXPIRING_SECONDS)
    before_boundary = timedelta(milliseconds=400)
    now = warning - before_boundary
    monotonic = 0.0
    sleeps = []
    inventory_passes = []
    addressed_channels = []
    original_inventory = ApplicationStore.runtime_channel_catalog_snapshot
    original_addressed = ApplicationStore.observe_application_runtime_channel

    def inventory(store, **kwargs):
        inventory_passes.append(now)
        return original_inventory(store, **kwargs)

    def addressed(store, application_id, **kwargs):
        addressed_channels.append(application_id)
        return original_addressed(store, application_id, **kwargs)

    class TrialClock(datetime):
        @classmethod
        def now(cls, tz):
            return now.astimezone(tz)

    async def sleep(seconds):
        nonlocal now, monotonic
        sleeps.append(seconds)
        monotonic += seconds
        if len(sleeps) in {1, 3}:
            now += timedelta(seconds=seconds)
        elif len(sleeps) == 2:
            now = expiry - before_boundary
        else:
            raise asyncio.CancelledError

    monkeypatch.setattr(lifecycle_runtime, "datetime", TrialClock)
    monkeypatch.setattr(lifecycle_runtime, "time", SimpleNamespace(monotonic=lambda: monotonic,
                                                                  perf_counter=time.perf_counter))
    monkeypatch.setattr(lifecycle_runtime, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=sleep))
    monkeypatch.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", inventory)
    monkeypatch.setattr(ApplicationStore, "observe_application_runtime_channel", addressed)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(lifecycle_runtime._observe(ops.owner))

    assert sleeps == pytest.approx([0.4, 14.6, 0.4, 14.6])
    assert inventory_passes == [warning - before_boundary, expiry - before_boundary]
    assert addressed_channels == ["example", "example"]
    events = LifecycleEvents(ops.state).poll(application_id="example")["events"]
    assert [(event["observed_at"], event["observation"]["reason"]) for event in events] == [
        ((warning - before_boundary).isoformat(), "TrialActive"),
        (warning.isoformat(), "TrialExpiring"),
        (expiry.isoformat(), "TrialExpired"),
    ]
    assert all(event["observation"]["selected_edition"] == snapshot.selected_edition.to_dict()
               and event["observation"]["webspace_ids"] == [] for event in events)
    assert len(LifecycleEvents(ops.state).poll(application_id="neighbor")["events"]) == 1


def test_trial_deadline_observes_renewed_admission_from_the_owner(operations):
    from adaos.services.applications.lifecycle import EXPIRING_SECONDS
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.lifecycle_runtime import LifecycleObservation, observe_lifecycle_leases

    ops, _, activations, candidate = operations
    navigation = ops.store._navigation_projection()
    navigation.rebuild(ops.store)
    navigation.rebuild_operations(ops.store)
    observation = LifecycleObservation()
    original_expiry = datetime(2040, 1, 1, tzinfo=timezone.utc)
    warning_period = timedelta(seconds=EXPIRING_SECONDS)
    before_warning = original_expiry - warning_period - timedelta(milliseconds=400)
    observe_lifecycle_leases(ops.owner, now=before_warning, observation=observation)
    assert observation.admission_deadlines == {"example": original_expiry - warning_period}

    renewed_expiry = original_expiry + timedelta(days=7)
    activations.update(candidate.candidate_id, expires_at=renewed_expiry.isoformat())
    assert observe_lifecycle_leases(ops.owner, now=original_expiry, observation=observation,
                                    due_applications=("example",)) == {"applications": 1, "changed": 1}
    facts = [entry["observation"] for entry in LifecycleEvents(ops.state).poll(application_id="example")["events"]]
    assert [fact["reason"] for fact in facts] == ["TrialActive", "TrialActive"]
    assert facts[-1]["expires_at"] == renewed_expiry.isoformat()
    assert facts[-1]["selected_edition"] == facts[0]["selected_edition"]
    assert observation.admission_deadlines == {"example": renewed_expiry - warning_period}


def test_core_clock_observes_unplaced_edition_without_reopening_channel_for_pending_fence(operations, monkeypatch):
    ops, _, _, _ = operations
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    channel = ApplicationRuntimeChannel(ops.state, "example")
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions",
                        lambda *_: pytest.fail("observer reopened an already observed native fence"))
    assert observe_lifecycle_leases(ops.owner, now=datetime(2039, 12, 30, tzinfo=timezone.utc))["changed"] == 1
    events = LifecycleEvents(ops.state).poll(application_id="example")
    fact = events["events"][-1]["observation"]
    assert fact["selected_edition"] == snapshot.selected_edition.to_dict()
    assert fact["webspace_ids"] == [] and fact["selections"] == []
    assert fact["admission"] == "expiring"
    assert observe_lifecycle_leases(ops.owner, now=datetime(2039, 12, 30, 0, 1, tzinfo=timezone.utc))["changed"] == 0
    assert observe_lifecycle_leases(ops.owner, now=datetime(2040, 1, 2, tzinfo=timezone.utc))["changed"] == 1
    assert LifecycleEvents(ops.state).poll(application_id="example", cursor=events["cursor"])["events"][-1]["observation"]["reason"] == "TrialExpired"


def test_candidate_acceptance_is_core_owned_and_has_no_scenario_or_root_dependency(operations):
    ops, subnet, _, candidate = operations
    from adaos.services.applications.candidate_decisions import decide_local_candidate
    from adaos.services.artifact_pipeline.candidates import begin_trial
    running = begin_trial(replace(candidate, status="validated"), trial_id="synthetic-running",
        audience="owner", data_mode="empty", lock_digest=candidate.package_digest,
        now="2026-01-01T00:00:00+00:00", health_receipt={"status": "passed"})
    CandidateStore(ops.state / "artifact_pipeline/candidates").save(running)
    result = decide_local_candidate(ops.owner, "example", candidate.candidate_id, accepted=True,
        expected_candidate_digest=running.digest, actor_ref="user:owner", subnet_ref=subnet,
        capability="applications.develop", idempotency_key="core-accept-synthetic")
    assert result["candidate"]["status"] == "accepted"
    assert ops.observer.snapshot("example")["candidate"]["accepted"]


def test_candidate_decision_recovers_lost_activation_ack_without_new_trial(operations, monkeypatch):
    ops, subnet, activations, candidate = operations
    from adaos.services.applications.candidate_decisions import decide_local_candidate, recover_local_candidate_decision
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.artifact_pipeline.candidates import begin_trial
    running = begin_trial(replace(candidate, status="validated"), trial_id="lost-ack",
        audience="owner", data_mode="empty", lock_digest=candidate.package_digest,
        now="2026-01-01T00:00:00+00:00", health_receipt={"status": "passed"})
    CandidateStore(ops.state / "artifact_pipeline/candidates").save(running)
    original = type(activations).update

    def interrupted(self, candidate_id, **changes):
        if changes.get("status") == "completed":
            raise OSError("synthetic activation acknowledgement lost")
        return original(self, candidate_id, **changes)

    with monkeypatch.context() as scoped:
        scoped.setattr(type(activations), "update", interrupted)
        with pytest.raises(OSError):
            decide_local_candidate(ops.owner, "example", candidate.candidate_id, accepted=True,
                expected_candidate_digest=running.digest, actor_ref="user:owner", subnet_ref=subnet,
                capability="applications.develop", idempotency_key="lost-ack")
    op = ApplicationDevelopmentCoordinator(ops.state).list("example")[0]
    assert op["status"] == "unknown"
    result = recover_local_candidate_decision(ops.owner, op["operation_id"], actor_ref="user:owner",
        subnet_ref=subnet, capability="applications.recover")
    assert result["ok"] and activations.load(candidate.candidate_id)["status"] == "completed"
    assert len(CandidateStore(ops.state / "artifact_pipeline/candidates").load(candidate.candidate_id).trials) == 1


def test_inventory_protects_retained_sources_and_explicit_holds(operations):
    ops, _, activations, candidate = operations
    ApplicationRuntimeChannel(ops.state, "example").retire()
    activations.update(candidate.candidate_id, retention_holds=["synthetic-retain"])
    inventory = ops.trials("example", limit=1, include_storage=True)
    row = inventory["trials"][0]
    assert not row["deletion_review_available"]
    assert "explicit_retention_hold" in row["references"]
    assert row["storage_complete"] and row["storage_bytes"] > 0
    assert "archive" not in row


def test_inventory_batches_reference_scans_and_skips_jobs_for_referenced_trials(operations, monkeypatch):
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
    import adaos.services.applications.lifecycle_operations as lifecycle_operations
    ops, _, activations, candidate = operations
    counts = {"activations": 0, "operations": 0}
    original = TrialActivationStore.list_all
    original_operations = ops.store.list_operations
    def list_all(store):
        counts["activations"] += 1
        return original(store)
    def list_operations(*args, **kwargs):
        counts["operations"] += 1
        return original_operations(*args, **kwargs)
    def forbidden(*args):
        raise AssertionError("A selected Trial cannot become deletable by inspecting jobs")
    monkeypatch.setattr(TrialActivationStore, "list_all", list_all)
    monkeypatch.setattr(ops.store, "list_operations", list_operations)
    monkeypatch.setattr(lifecycle_operations, "assert_idle_jobs", forbidden)
    result = ops.trials("example")
    assert counts == {"activations": 1, "operations": 1}
    assert not result["trials"][0]["deletion_review_available"]


def test_archived_trial_keeps_its_retained_data_source_protected(operations):
    ops, subnet, activations, candidate = operations
    ApplicationRuntimeChannel(ops.state, "example").retire()
    other = activations.load(candidate.candidate_id)
    other_id = "candidate-archived-dependent"
    other["candidate_ref"]["candidate_id"] = other_id
    operation_id = "applifecycle." + "f" * 32
    archive = ops.state / "artifact_pipeline/trial-deletions" / operation_id / "runtime"
    binding = archive / ".adaos/data-transition.json"
    binding.parent.mkdir(parents=True)
    binding.write_text(json.dumps({"beta_source": {"runtime_root_ref": "trial:" + candidate.candidate_id}}), encoding="utf-8")
    other["lifecycle_deletion"] = {"operation_id": operation_id, "archive": str(archive), "data_policy": "retain"}
    activations.save(other)
    assert "retained_data_source:" + other_id in ops._references("example", candidate.candidate_id)
    with pytest.raises(RuntimeChannelConflict, match="TrialReferenced"):
        plan(ops, subnet, "delete_trial", candidate_id=candidate.candidate_id)
    assert trial_workspace_root(ops.workspace, candidate.candidate_id).is_dir()


def test_unknown_archived_reference_fails_closed_without_reading_marker_paths(operations):
    ops, _, activations, candidate = operations
    other = activations.load(candidate.candidate_id)
    other["candidate_ref"]["candidate_id"] = "candidate-unknown-archive"
    other["lifecycle_deletion"] = {"operation_id": "../../outside", "archive": "C:/private", "data_policy": "retain"}
    activations.save(other)
    assert "unresolved_archive:candidate-unknown-archive" in ops._references("example", candidate.candidate_id)


def test_core_ai_skill_consumer_blocks_lifecycle_effects(operations):
    import sqlite3
    ops, subnet, _, candidate = operations
    path = ops.state / "ai/local/ai.sqlite3"
    path.parent.mkdir(parents=True)
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE attempts(consumer TEXT,status TEXT)")
        db.execute("INSERT INTO attempts VALUES('skill:example','running')")
    ApplicationRuntimeChannel(ops.state, "example").retire()
    with pytest.raises(RuntimeChannelConflict, match="ActiveCoreJobs"):
        plan(ops, subnet, "delete_trial", candidate_id=candidate.candidate_id)


def test_core_clock_observes_retirement_and_reuses_durable_cursor(operations):
    ops, _, _, _ = operations
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    observe_lifecycle_leases(ops.owner)
    events = LifecycleEvents(ops.state).poll()
    ApplicationRuntimeChannel(ops.state, "example").retire()
    assert observe_lifecycle_leases(ops.owner)["changed"] == 1
    latest = LifecycleEvents(ops.state).poll(cursor=events["cursor"])
    assert latest["events"][0]["observation"]["admission"] == "not_selected"


def test_projection_cursor_coalesces_history_and_invalidates_only_changed_facts(operations):
    ops, _, _, _ = operations
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    events = LifecycleEvents(ops.state)
    for revision in range(5):
        events.record("example", {"revision": revision}, observed_at="2026-11-02T00:00:00+00:00")
    first = events.poll(application_id="example", limit=1)
    assert len(first["events"]) == 1
    assert "applications.detail" in first["invalidates"]
    assert len(events.poll(application_id="example", cursor=first["cursor"])["events"]) == 4
    empty = events.poll(application_id="example", cursor=first["observation_cursor"])
    assert empty["events"] == empty["invalidates"] == []
    events.record("example", {"revision": 5}, observed_at="2026-11-02T00:01:00+00:00")
    assert len(events.poll(application_id="example", cursor=empty["observation_cursor"])["events"]) == 1


def test_lifecycle_event_batch_preserves_exact_changed_events_and_one_transaction(tmp_path, monkeypatch):
    from adaos.services.applications import lifecycle_events

    events = lifecycle_events.LifecycleEvents(tmp_path)
    records = [(f"app-{i:03}", {"revision": 1}) for i in range(487)]
    connections = []
    statements = []
    original = lifecycle_events.sqlite3.connect
    def connect(*args, **kwargs):
        connections.append(args[0])
        db = original(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db
    monkeypatch.setattr(lifecycle_events.sqlite3, "connect", connect)
    when = "2026-12-10T00:00:00+00:00"
    assert events.record_batch(records, observed_at=when) == 487
    assert len(connections) == 1
    first = events.poll(limit=1)
    assert first["events"][0]["application_id"] == "app-000"
    statements.clear()
    assert events.record_batch(records, observed_at=when) == 0
    lookups = [statement for statement in statements if statement.startswith("SELECT")]
    assert 0 < len(lookups) <= 3
    assert all("WHERE application_id IN (" in statement for statement in lookups)
    changed = [*records[:-1], (records[-1][0], {"revision": 2})]
    assert events.record_batch(changed, observed_at=when) == 1
    observed = events.poll(cursor=first["observation_cursor"])
    assert [(item["application_id"], item["observation"]) for item in observed["events"]] == [
        ("app-486", {"revision": 2}),
    ]
    assert events.poll(application_id="app-000", cursor=first["observation_cursor"])["events"] == []
    assert events.record_batch([("app-486", {"revision": revision}) for revision in (2, 3, 3, 2)],
                               observed_at=when) == 2
    history = events.poll(application_id="app-486")["events"]
    assert [item["observation"]["revision"] for item in history] == [1, 2, 3, 2]


def test_prepared_lifecycle_observer_reads_retained_placements_by_address(tmp_path, monkeypatch):
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from test_application_registry_navigation import application, release, selection

    store = ApplicationStore(tmp_path)
    app = store.save_application(application(), expected_revision=0)
    frozen = store.put_release(release(app))
    retained = selection(frozen)
    identity = store._selection_identity(retained.webspace_id, app.application_id)
    atomic_write_json(store._current_path("runtime_selections", identity), retained.to_dict())
    navigation = store._navigation_projection()
    navigation.rebuild(store)
    navigation.rebuild_operations(store)
    owner = SimpleNamespace(application_registry_profile_required=True,
                            paths=SimpleNamespace(state_dir=lambda: tmp_path, workspace_dir=lambda: tmp_path / "workspace"))
    list_current = ApplicationStore._list_current

    def forbid_placement_inventory(store, collection, *args, **kwargs):
        assert collection != "runtime_selections"
        return list_current(store, collection, *args, **kwargs)

    monkeypatch.setattr(ApplicationStore, "_list_current", forbid_placement_inventory)
    assert observe_lifecycle_leases(owner) == {"applications": 1, "changed": 1}
    observed, = LifecycleEvents(tmp_path).poll()["events"]
    assert observed["observation"]["release_digest"] == retained.release_digest
    assert observed["observation"]["webspace_ids"] == [retained.webspace_id]


def test_prepared_lifecycle_observer_reads_definition_facts_and_batched_current_owner_collections(tmp_path, monkeypatch):
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.materialization import request_path
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from test_application_registry_navigation import application, installation, release, selection

    store = ApplicationStore(tmp_path)
    definitions = [application(f"app-{i:02}") for i in range(8)]
    for value in definitions:
        store.save_application(value, expected_revision=0)
    placed = release(definitions[0])
    unplaced = release(definitions[1])
    for edition in (placed, unplaced):
        store.put_release(edition)
        store.save_installation(installation(edition), expected_revision=0)
    store.save_runtime_selection(selection(placed, trial=False), expected_revision=0)
    store.set_channel(placed.application_id, "stable", placed.release_digest, expected_release_digest=None)
    retired = release(definitions[3])
    store.put_release(retired)
    store.save_runtime_selection(selection(retired, trial=False), expected_revision=0)
    retired_channel = ApplicationRuntimeChannel(tmp_path, retired.application_id)
    retired_channel.retire()
    retired_snapshot = retired_channel.read_snapshot()
    ApplicationRuntimeChannel(tmp_path, "retired-without-definition").retire()
    navigation = store._navigation_projection()
    navigation.rebuild(store)
    navigation.rebuild_operations(store)
    observed_request = definitions[2].application_id
    request = request_path(tmp_path, observed_request)
    atomic_write_json(request, {"status": "pending", "request_digest": "existing-request"})
    # A retired Application's request must not be loaded or affect the current cut.
    request_path(tmp_path, "retired").write_text("invalid json", encoding="utf-8")
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, workspace_dir=lambda: tmp_path / "workspace"))
    monkeypatch.setattr("adaos.services.publisher_directory.PublisherDirectory",
                        lambda _: SimpleNamespace(resolve=lambda ref, value: {"display_name": ref}))
    def forbidden(*args, **kwargs):
        pytest.fail("prepared lifecycle observer walked per-Application authority files")
    definition_inventory = ApplicationStore.list_applications
    monkeypatch.setattr(ApplicationStore, "list_applications", forbidden)
    monkeypatch.setattr(ApplicationStore, "list_installations", forbidden)
    monkeypatch.setattr(ApplicationStore, "get_installation", forbidden)
    monkeypatch.setattr(ApplicationStore, "list_channel_sets", forbidden)
    monkeypatch.setattr(ApplicationStore, "list_runtime_selections", forbidden)
    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions", forbidden)
    monkeypatch.setattr(LifecycleEvents, "record", forbidden)
    release_reads = []
    read_record = ApplicationStore._verified_release_record
    channel_reads = []
    decode_snapshot = ApplicationRuntimeChannel._decode_snapshot
    publisher_reads = []
    get_channels = ApplicationStore.get_channels

    def observe_release_record(store, application_id, release_digest):
        release_reads.append((application_id, release_digest))
        return read_record(store, application_id, release_digest)

    def observe_channel_snapshot(channel, document):
        channel_reads.append(channel.application_id)
        return decode_snapshot(channel, document)

    def observe_publisher_channel(store, application_id):
        publisher_reads.append(application_id)
        return get_channels(store, application_id)

    monkeypatch.setattr(ApplicationStore, "_verified_release_record", observe_release_record)
    monkeypatch.setattr(ApplicationRuntimeChannel, "_decode_snapshot", observe_channel_snapshot)
    monkeypatch.setattr(ApplicationStore, "get_channels", observe_publisher_channel)
    assert observe_lifecycle_leases(owner) == {"applications": len(definitions), "changed": len(definitions)}
    assert release_reads == [(edition.application_id, edition.release_digest) for edition in (placed, unplaced)]
    assert channel_reads == [placed.application_id]
    assert publisher_reads == [placed.application_id, unplaced.application_id]
    events = LifecycleEvents(tmp_path).poll()
    assert len(events["events"]) == len(definitions)
    facts = {row["application_id"]: row["observation"] for row in events["events"]}
    assert all(fact["application_revision"] == 1 for fact in facts.values())
    assert facts[placed.application_id]["admission_kind"] == "stable"
    assert facts[placed.application_id]["channel_revision"] == 1
    assert facts[unplaced.application_id]["admission_kind"] == "installed_prerelease"
    assert facts[retired.application_id]["edition_revision"] == retired_snapshot.edition_revision
    assert facts[retired.application_id]["placements_revision"] == retired_snapshot.placements_revision
    assert all(facts[item.application_id]["admission"] == "not_selected" for item in definitions[2:])
    assert [(row["application_id"], row["observation"]["materialization"]) for row in events["events"]
            if "materialization" in row["observation"]] == [(observed_request, "pending")]
    assert observe_lifecycle_leases(owner)["changed"] == 0
    # The definition owner still enforces its mutation-time uniqueness
    # invariant. Only the periodic observation must use prepared facts.
    with monkeypatch.context() as mutation:
        mutation.setattr(ApplicationStore, "list_applications", definition_inventory)
        store.save_application(replace(definitions[0], revision=2), expected_revision=1)
    assert observe_lifecycle_leases(owner)["changed"] == 1
    changed = LifecycleEvents(tmp_path).poll(cursor=events["observation_cursor"])
    assert len(changed["events"]) == 1
    assert changed["events"][0]["application_id"] == definitions[0].application_id
    assert changed["events"][0]["observation"]["application_revision"] == 2
    atomic_write_json(request, {"status": "completed", "request_digest": "existing-request"})
    assert observe_lifecycle_leases(owner)["changed"] == 1
    completed = LifecycleEvents(tmp_path).poll(cursor=changed["observation_cursor"])
    assert [(row["application_id"], row["observation"]["materialization"]) for row in completed["events"]] == [
        (observed_request, "completed"),
    ]
    read_channels = ApplicationStore.runtime_channel_catalog_snapshot

    def retire_unrelated_after_cut(store, **kwargs):
        value = read_channels(store, **kwargs)
        ApplicationRuntimeChannel(tmp_path, "unrelated-retirement").retire()
        return value

    with monkeypatch.context() as race:
        race.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", retire_unrelated_after_cut)
        assert observe_lifecycle_leases(owner) == {"applications": len(definitions), "changed": 0}

    def restore_after_cut(store, **kwargs):
        value = read_channels(store, **kwargs)
        retired_channel.select(selection(retired, trial=False), expected_revision=0)
        return value

    with monkeypatch.context() as race:
        race.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", restore_after_cut)
        assert observe_lifecycle_leases(owner) == {"status": "deferred", "reason": "lifecycle_runtime_cut_changed"}
    assert not LifecycleEvents(tmp_path).poll(cursor=completed["observation_cursor"])["events"]
    assert observe_lifecycle_leases(owner)["changed"] == 1
    updated = LifecycleEvents(tmp_path).poll(application_id=retired.application_id)["events"][-1]["observation"]
    assert updated["release_digest"] == retired.release_digest
    assert updated["edition_revision"] == retired_snapshot.edition_revision + 1


def test_lifecycle_observer_keeps_an_interrupted_installation_local_to_its_application(tmp_path, monkeypatch):
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.lifecycle_runtime import LifecycleObservation, observe_lifecycle_leases
    from adaos.services.applications.materialization import request_path
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from test_application_registry_navigation import application, installation, release

    store = ApplicationStore(tmp_path)
    target = store.save_application(application("target"), expected_revision=0)
    neighbor = store.save_application(application("neighbor"), expected_revision=0)
    native_release = store.put_release(release(target))
    installed = store.save_installation(installation(native_release), expected_revision=0)
    navigation = store._navigation_projection()
    navigation.rebuild(store)
    navigation.rebuild_operations(store)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path, workspace_dir=lambda: tmp_path / "workspace"),
                            application_registry_profile_required=True)
    observation = LifecycleObservation()
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 2, "changed": 2}
    journal = LifecycleEvents(tmp_path)
    initial = journal.poll()

    with monkeypatch.context() as interrupted:
        interrupted.setattr(type(navigation), "finish_installation", lambda *_: False)
        store.save_installation(replace(installed, status="removed", revision=2), expected_revision=1)
    assert store.get_installation(target.application_id).status == "removed"
    atomic_write_json(request_path(tmp_path, neighbor.application_id), {"status": "completed", "request_digest": "neighbor"})
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 1, "changed": 1}
    events = journal.poll(cursor=initial["observation_cursor"])
    assert [event["application_id"] for event in events["events"]] == [neighbor.application_id]

    assert navigation.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 2, "changed": 1}
    settled = journal.poll(cursor=events["observation_cursor"])["events"]
    assert [(event["application_id"], event["observation"]["admission"]) for event in settled] == [
        (target.application_id, "not_selected"),
    ]
    assert observe_lifecycle_leases(owner, observation=observation)["changed"] == 0


def test_lifecycle_journal_uses_current_publisher_revisions_without_a_native_inventory(tmp_path, monkeypatch):
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.lifecycle_runtime import LifecycleObservation, observe_lifecycle_leases
    from adaos.services.applications.materialization import request_path
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.artifact_pipeline.storage import atomic_write_json
    from test_application_registry_navigation import application, release

    store = ApplicationStore(tmp_path)
    target = store.save_application(application("target"), expected_revision=0)
    sibling = store.save_application(application("sibling"), expected_revision=0)
    previous = store.put_release(release(target))
    candidate = store.put_release(release(target, version="2.0.0"))
    store.set_channel(target.application_id, "stable", previous.release_digest, expected_release_digest=None)
    nav = store._navigation_projection()
    nav.rebuild(store)
    nav.rebuild_operations(store)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True)
    observation = LifecycleObservation()
    journal = LifecycleEvents(tmp_path)
    monkeypatch.setattr(ApplicationStore, "list_channel_sets", lambda *_: pytest.fail("publisher inventory traversed"))
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 2, "changed": 2}
    first = journal.poll()

    native_runtime_cut = ApplicationStore.runtime_channel_catalog_snapshot

    def publish_after_cut(store, **kwargs):
        store.set_channel(target.application_id, "stable", candidate.release_digest, expected_release_digest=previous.release_digest)
        return native_runtime_cut(store, **kwargs)

    with monkeypatch.context() as race:
        race.setattr(ApplicationStore, "runtime_channel_catalog_snapshot", publish_after_cut)
        assert observe_lifecycle_leases(owner, observation=observation) == {
            "status": "deferred", "reason": "lifecycle_runtime_cut_changed",
        }
    assert journal.poll(cursor=first["observation_cursor"])["events"] == []
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 2, "changed": 1}
    second = journal.poll(cursor=first["observation_cursor"])
    assert [(event["application_id"], event["observation"]["channel_revision"]) for event in second["events"]] == [
        (target.application_id, 2),
    ]

    with monkeypatch.context() as interrupted:
        interrupted.setattr(type(nav), "finish_channels", lambda *_: None)
        store.set_channel(target.application_id, "stable", previous.release_digest, expected_release_digest=candidate.release_digest)
    atomic_write_json(request_path(tmp_path, sibling.application_id), {"status": "completed", "request_digest": "sibling"})
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 1, "changed": 1}
    pending = journal.poll(cursor=second["observation_cursor"])
    assert [event["application_id"] for event in pending["events"]] == [sibling.application_id]
    assert nav.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert observe_lifecycle_leases(owner, observation=observation) == {"applications": 2, "changed": 1}
    settled = journal.poll(cursor=pending["observation_cursor"])["events"]
    assert [(event["application_id"], event["observation"]["channel_revision"]) for event in settled] == [
        (target.application_id, 3),
    ]


def test_periodic_lifecycle_observer_applies_the_committed_catalog_changes(tmp_path, monkeypatch):
    import asyncio
    from adaos.services.applications import lifecycle_runtime, registry_catalog
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application

    store = ApplicationStore(tmp_path)
    definitions = [application(f"lifecycle-{index}") for index in range(8)]
    for definition in definitions:
        store.save_application(definition, expected_revision=0)
    navigation = store._navigation_projection()
    navigation.rebuild(store)
    navigation.rebuild_operations(store)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True)
    monkeypatch.setattr("adaos.services.publisher_directory.PublisherDirectory",
                        lambda _: SimpleNamespace(resolve=lambda ref, value: {"display_name": ref}))

    reads = []
    read_definitions = registry_catalog.lifecycle_definition_facts

    def track(con, *args, **kwargs):
        result = read_definitions(con, *args, **kwargs)
        reads.append(tuple(fact.application_id for fact in result))
        return result

    monkeypatch.setattr(registry_catalog, "lifecycle_definition_facts", track)
    tick = 0

    async def next_tick(_seconds):
        nonlocal tick
        tick += 1
        if tick == 2:
            store.save_application(replace(definitions[1], revision=2), expected_revision=1)
        elif tick == 3:
            store.delete_unpublished_application(definitions[2].application_id, expected_revision=1)
        elif tick == 4:
            navigation.rebuild(store)
            navigation.rebuild_operations(store)
        elif tick == 5:
            raise asyncio.CancelledError

    monkeypatch.setattr(lifecycle_runtime, "asyncio", SimpleNamespace(to_thread=asyncio.to_thread, sleep=next_tick))
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(lifecycle_runtime._observe(owner))

    all_ids = tuple(definition.application_id for definition in definitions)
    assert reads == [all_ids, (all_ids[1],), tuple(app_id for app_id in all_ids if app_id != all_ids[2])]
    history = LifecycleEvents(tmp_path).poll()["events"]
    assert len(history) == len(definitions) + 1
    assert history[-1]["application_id"] == all_ids[1]
    assert history[-1]["observation"]["application_revision"] == 2


def test_periodic_lifecycle_journal_checks_the_current_cut_before_reusing_observations(tmp_path, monkeypatch):
    from adaos.services.applications import lifecycle_events
    from adaos.services.applications.lifecycle_runtime import LifecycleObservation, observe_lifecycle_leases
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application

    store = ApplicationStore(tmp_path)
    definitions = [application(f"lifecycle-{index}") for index in range(8)]
    for definition in definitions:
        store.save_application(definition, expected_revision=0)
    navigation = store._navigation_projection()
    navigation.rebuild(store)
    navigation.rebuild_operations(store)
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path), application_registry_profile_required=True)
    monkeypatch.setattr("adaos.services.publisher_directory.PublisherDirectory",
                        lambda _: SimpleNamespace(resolve=lambda ref, value: {"display_name": ref}))
    hashes = []
    digest = lifecycle_events.canonical_payload_digest

    def track(value):
        hashes.append(value["application_revision"])
        return digest(value)

    monkeypatch.setattr(lifecycle_events, "canonical_payload_digest", track)
    observation = LifecycleObservation()
    assert observe_lifecycle_leases(owner, observation=observation)["changed"] == 8
    assert hashes == [1] * 8
    hashes.clear()

    assert observe_lifecycle_leases(owner, observation=observation)["changed"] == 0
    assert hashes == []
    store.save_application(replace(definitions[1], revision=2), expected_revision=1)
    assert observe_lifecycle_leases(owner, observation=observation)["changed"] == 1
    assert hashes == [2]

    journal = lifecycle_events.LifecycleEvents(tmp_path)
    assert journal.record(definitions[0].application_id, {"application_revision": 99}, observed_at="2026-12-14T18:43:00Z")
    before = journal.poll()
    hashes.clear()
    assert observe_lifecycle_leases(owner, observation=observation)["changed"] == 1
    assert len(hashes) == 8
    recovered = journal.poll(cursor=before["observation_cursor"])["events"]
    assert len(recovered) == 1
    assert recovered[0]["application_id"] == definitions[0].application_id
    assert recovered[0]["observation"]["application_revision"] == 1


def test_serving_lifecycle_observer_defers_until_both_owner_profiles_are_ready(tmp_path, monkeypatch):
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications.lifecycle_events import LifecycleEvents
    from adaos.services.applications.store import ApplicationStore
    from test_application_registry_navigation import application

    store = ApplicationStore(tmp_path)
    value = application("sample")
    store.save_application(value, expected_revision=0)
    nav = store._navigation_projection()
    owner = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path),
                            application_registry_profile_required=True)
    events = LifecycleEvents(tmp_path)
    monkeypatch.setattr("adaos.services.publisher_directory.PublisherDirectory",
                        lambda _: SimpleNamespace(resolve=lambda ref, value: {"display_name": ref}))

    def forbidden(*_args, **_kwargs):
        pytest.fail("serving observation must not compete with its own owner preparation")

    with monkeypatch.context() as guard:
        guard.setattr(ApplicationStore, "list_applications", forbidden)
        guard.setattr(ApplicationStore, "_operation_summaries", forbidden)
        guard.setattr(ApplicationStore, "list_installations", forbidden)
        assert observe_lifecycle_leases(owner) == {"status": "deferred", "reason": "definition_profile_unprepared"}
    assert events.poll()["events"] == []
    nav.rebuild(store)
    with monkeypatch.context() as guard:
        guard.setattr(ApplicationStore, "list_applications", forbidden)
        guard.setattr(ApplicationStore, "_operation_summaries", forbidden)
        guard.setattr(ApplicationStore, "list_installations", forbidden)
        assert observe_lifecycle_leases(owner) == {"status": "deferred", "reason": "operation_profile_unprepared"}
    assert events.poll()["events"] == []
    nav.rebuild_operations(store)
    monkeypatch.setattr(ApplicationStore, "list_applications", forbidden)
    monkeypatch.setattr(ApplicationStore, "_operation_summaries", forbidden)
    assert observe_lifecycle_leases(owner) == {"applications": 1, "changed": 1}
    previous = events.poll()
    assert len(previous["events"]) == 1
    # An unsettled mutable definition cannot be projected as absent or
    # trigger a second inventory walk by the serving observer.
    nav.begin_definition(value.application_id, replace(value, revision=2))
    assert observe_lifecycle_leases(owner)["status"] == "deferred"
    assert events.poll(cursor=previous["observation_cursor"])["events"] == []


def test_core_clock_observes_stable_package_identity_adoption(operations, monkeypatch):
    ops, _, _, candidate = operations
    from adaos.services.applications.lifecycle_runtime import observe_lifecycle_leases
    from adaos.services.applications import runtime_integrity
    selection = ops.store.get_runtime_selection("desktop", "example")
    ops.store.save_runtime_selection(replace(selection, source="stable_installation", runtime_root_ref="workspace",
        revision=selection.revision + 1), expected_revision=selection.revision)
    observed = {"version": candidate.version, "ready": True, "active": True, "active_slot": "A"}
    monkeypatch.setattr(runtime_integrity, "runtime_slot_observation", lambda *args: dict(observed))
    assert observe_lifecycle_leases(ops.owner)["changed"] == 1
    assert observe_lifecycle_leases(ops.owner)["changed"] == 0
    observed["package_digest"] = candidate.package_digest
    assert observe_lifecycle_leases(ops.owner)["changed"] == 1
    assert observe_lifecycle_leases(ops.owner)["changed"] == 0


def test_source_resolution_and_history_are_core_owned_and_redacted(operations):
    ops, subnet, _, _ = operations
    assert ops.observer.for_source("project", "example")["application_id"] == "example"
    assert ops.observer.for_source("skill", "example")["application_id"] == "example"
    assert ops.observer.for_source("project", "missing")["reason"] == "ApplicationNotRegistered"
    planned = plan(ops, subnet, "retain_local_beta")
    ops.service._transition_operation(ops.store.get_operation(planned["operation_id"]), "unknown",
                                      recovery_reason="exception contains private synthetic secret")
    history = ops.observer.operations("example")
    assert history["operations"][0]["recoverable"]
    assert "synthetic secret" not in json.dumps(history)


def test_history_reads_only_recent_owner_records_and_keeps_the_merged_total(operations, monkeypatch):
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications import lifecycle
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.applications.distribution_journal import DistributionOperationJournal
    from adaos.services.artifact_pipeline.storage import mutation_lock

    ops, subnet, *_ = operations
    first = ops.store.get_operation(plan(ops, subnet, "retain_local_beta")["operation_id"])
    newer_id = "later-created-operation"
    ops.store.save_operation(replace(first, operation_id=newer_id, idempotency_key=newer_id,
                                    created_at="2039-01-01T00:00:00Z", updated_at="2039-01-01T00:00:00Z"),
                             expected_revision=0)
    updated = replace(first, updated_at="2040-01-01T00:00:00Z", revision=first.revision + 1)
    ops.store.save_operation(updated, expected_revision=first.revision)
    coordinator = ApplicationDevelopmentCoordinator(ops.state)
    publication = DistributionOperationJournal(ops.state)
    channel = ApplicationRuntimeChannel(ops.state, "example")
    for version, stamp in (("older", "2038-01-01T00:00:00Z"), ("recent", "2041-01-01T00:00:00Z")):
        op = coordinator.execute("publish_to_registry", "example", actor_ref="user:owner", subnet_ref=subnet,
            capability="applications.publish", expected_revision=1, idempotency_key="author-" + version,
            intent={"source_webspace_id": "desktop"}, callback=lambda: {"private": "retained result"})
        with mutation_lock(coordinator.lock_path):
            coordinator._persist(coordinator._path(op["operation_id"]),
                                 {**op, "revision": op["revision"] + 1, "updated_at": stamp})
        with mutation_lock(publication.lock_path):
            publication.save({
                "schema": "adaos.application.distribution_operation.v1", "application_id": "example",
                "candidate_id": "candidate-" + version, "release_digest": "release:" + version,
                "operation_id": "publication-" + version, "created_at": stamp, "updated_at": stamp,
            })
        with channel._connection() as db:
            db.execute("CREATE TABLE IF NOT EXISTS transitions (operation_id TEXT PRIMARY KEY, completed INTEGER, document TEXT)")
            document = {"operation_id": "runtime-" + version, "completed": True,
                        "intent": {"target": {"updated_at": stamp}}}
            db.execute("INSERT INTO transitions VALUES(?,1,?)", (document["operation_id"], json.dumps(document)))
    expected = ops.observer.operations("example", limit=200)
    assert expected["total"] == 8
    assert expected["operations"][0]["operation_id"] == "runtime-recent"

    nav = ApplicationRegistryProjection(ops.state).navigation
    nav.rebuild(ops.store)
    nav.rebuild_operations(ops.store)
    for family in ("authoring", "distribution"):
        nav.rebuild_owner_operations(ops.store, family)
    monkeypatch.setattr(ops.owner, "application_registry_profile_required", True)
    reads = {"application": [], "authoring": [], "runtime": []}
    application_get = ops.store.get_operation
    authoring_get = ApplicationDevelopmentCoordinator.get
    transition_projection = lifecycle.observe_transition

    def get_operation(identity):
        reads["application"].append(identity)
        return application_get(identity)

    def get_authoring(self, identity):
        reads["authoring"].append(identity)
        return authoring_get(self, identity)

    def project_transition(document):
        reads["runtime"].append(document["operation_id"])
        return transition_projection(document)

    monkeypatch.setattr(ops.store, "get_operation", get_operation)
    monkeypatch.setattr(ApplicationDevelopmentCoordinator, "get", get_authoring)
    monkeypatch.setattr(lifecycle, "observe_transition", project_transition)
    assert ops.observer.operations("example", limit=1) == {**expected, "operations": expected["operations"][:1]}
    assert reads == {"application": [first.operation_id], "authoring": [op["operation_id"]],
                     "runtime": ["runtime-recent"]}


def _stable_uninstall_plan(ops, subnet, candidate):
    from adaos.domain.application import ApplicationInstallation
    ops.store.save_installation(ApplicationInstallation(installation_id="installation:example", application_id="example",
        installed_release_digest=candidate.release_digest,
        component_refs=({"component_ref":"skill:example","package_digest":candidate.package_digest,"lifecycle":"bound"},),
        data_policy="retain", status="active", revision=1),
        expected_revision=0)
    return plan(ops, subnet, "uninstall")


def test_stable_uninstall_fences_before_executor_and_can_recover_before_any_effect(operations):
    ops, subnet, _, candidate = operations
    planned = _stable_uninstall_plan(ops, subnet, candidate)
    calls = []
    ops.service.executor = lambda p: calls.append(p) or {"ok": True, "status": "removed"}
    channel = ApplicationRuntimeChannel(ops.state, "example")
    with channel.execution("trial:" + candidate.candidate_id, candidate.release_digest):
        with pytest.raises(RuntimeChannelConflict):
            ops.service.apply_operation(planned["operation_id"], plan_digest=planned["plan_digest"],
                idempotency_key=planned["idempotency_key"], actor_ref="user:owner", subnet_ref=subnet, capability="applications.apply")
        assert calls == []
    from adaos.services.applications.operation_recovery import recover_core_operation
    recovered = recover_core_operation(ops.owner, planned["operation_id"], plan_digest=planned["plan_digest"],
        actor_ref="user:owner", subnet_ref=subnet, capability="applications.recover")
    assert recovered["status"] == "succeeded" and len(calls) == 1 and channel.read() == ()


def test_stable_uninstall_recovers_metadata_without_repeating_executor(operations, monkeypatch):
    ops, subnet, _, candidate = operations
    planned = _stable_uninstall_plan(ops, subnet, candidate)
    calls = []
    ops.service.executor = lambda p: calls.append(p) or {"ok": True, "status": "removed"}
    original = type(ops.store).save_installation

    def interrupted(self, installation, **kwargs):
        if installation.status == "removed":
            raise OSError("synthetic metadata write interrupted")
        return original(self, installation, **kwargs)

    with monkeypatch.context() as scoped:
        scoped.setattr(type(ops.store), "save_installation", interrupted)
        with pytest.raises(OSError):
            ops.service.apply_operation(planned["operation_id"], plan_digest=planned["plan_digest"],
                idempotency_key=planned["idempotency_key"], actor_ref="user:owner", subnet_ref=subnet, capability="applications.apply")
    from adaos.services.applications.operation_recovery import recover_core_operation
    recovered = recover_core_operation(ops.owner, planned["operation_id"], plan_digest=planned["plan_digest"],
        actor_ref="user:owner", subnet_ref=subnet, capability="applications.recover")
    assert recovered["status"] == "succeeded" and len(calls) == 1


def test_workspace_prerelease_is_not_misrepresented_as_a_stable_baseline(operations):
    ops, subnet, _, candidate = operations
    _stable_uninstall_plan(ops, subnet, candidate)
    selected = ops.store.get_runtime_selection("desktop", "example")
    ops.store.save_runtime_selection(replace(selected, source="stable_installation", runtime_root_ref="workspace",
        revision=selected.revision + 1), expected_revision=selected.revision)
    observed = ops.observer.snapshot("example")
    assert observed["runtime"]["admission_kind"] == "installed_prerelease"
    assert observed["installation"]["workspace_baseline_present"]
    assert not observed["installation"]["stable_baseline_present"]
    assert observed["summary"].startswith("Beta:")


def test_unknown_removal_executor_is_not_replayed_by_core_recovery(operations):
    ops, subnet, _, candidate = operations
    planned = _stable_uninstall_plan(ops, subnet, candidate)
    calls = []

    def executor(_plan):
        calls.append("effect")
        raise TimeoutError("synthetic lost external acknowledgement")

    ops.service.executor = executor
    with pytest.raises(TimeoutError):
        ops.service.apply_operation(planned["operation_id"], plan_digest=planned["plan_digest"],
            idempotency_key=planned["idempotency_key"], actor_ref="user:owner", subnet_ref=subnet, capability="applications.apply")
    from adaos.services.applications.operation_recovery import recover_core_operation
    with pytest.raises(RuntimeChannelConflict, match="ExecutorOutcomeUnknown"):
        recover_core_operation(ops.owner, planned["operation_id"], plan_digest=planned["plan_digest"],
            actor_ref="user:owner", subnet_ref=subnet, capability="applications.recover")
    assert calls == ["effect"]
    assert ApplicationRuntimeChannel(ops.state, "example").pending_transitions()


@pytest.mark.asyncio
async def test_materialization_failure_is_pending_and_recoverable_without_migration(operations, monkeypatch):
    ops = operations[0]
    from adaos.services.applications.materialization import request_materialization, reconcile_materializations, request_path
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.scenario import webspace_runtime
    monkeypatch.setattr(ComponentUpdateService, "reconcile_local_trials", lambda *a, **k: None)
    calls = []

    async def refresh(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            raise TimeoutError("synthetic private transport detail")
        return {"ok": True}

    monkeypatch.setattr(webspace_runtime, "rebuild_webspace_from_sources", refresh)
    request_materialization(ops.owner, "example")
    assert (await reconcile_materializations(ops.owner))[0]["status"] == "pending"
    assert "private transport" not in request_path(ops.state, "example").read_text()
    assert await reconcile_materializations(ops.owner) == []
    assert len(calls) == 1
    assert (await reconcile_materializations(ops.owner, now=datetime.now(timezone.utc) + timedelta(minutes=6)))[0]["status"] == "completed"
    assert ops.observer.snapshot("example")["materialization"]["status"] == "completed"


@pytest.mark.asyncio
async def test_new_materialization_room_keeps_its_own_retry_schedule(operations, monkeypatch):
    ops, *_ = operations
    from adaos.services.applications.materialization import request_materialization, reconcile_materializations
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.scenario import webspace_runtime
    monkeypatch.setattr(ComponentUpdateService, 'reconcile_local_trials', lambda *a, **k: None)
    calls = []
    async def refresh(room, **kwargs):
        calls.append(room)
        return {'ok': len(calls) > 1}
    monkeypatch.setattr(webspace_runtime, 'rebuild_webspace_from_sources', refresh)
    now = datetime.now(timezone.utc)
    request_materialization(ops.owner, 'example')
    assert (await reconcile_materializations(ops.owner, now=now))[0]['status'] == 'pending'
    assert await reconcile_materializations(ops.owner, now=now) == []
    selection = ops.store.get_runtime_selection('desktop', 'example')
    ops.store.save_runtime_selection(replace(selection, webspace_id='another-room', revision=1), expected_revision=0)
    request_materialization(ops.owner, 'example')
    assert (await reconcile_materializations(ops.owner, now=now))[0]['status'] == 'pending'
    assert calls == ['desktop', 'another-room']
    assert (await reconcile_materializations(ops.owner, now=now + timedelta(seconds=31)))[0]['status'] == 'completed'
    assert calls == ['desktop', 'another-room', 'desktop']


@pytest.mark.asyncio
async def test_projection_batches_yield_before_starving_confirmed_operations(operations, monkeypatch):
    ops, *_ = operations
    from adaos.services.applications.materialization import request_materialization, reconcile_materializations
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.scenario import webspace_runtime
    monkeypatch.setattr(ComponentUpdateService, 'reconcile_local_trials', lambda *a, **k: None)
    selection = ops.store.get_runtime_selection('desktop', 'example')
    for index in range(6):
        ops.store.save_runtime_selection(replace(selection, webspace_id=f'extra-room-{index}', revision=1), expected_revision=0)
    calls = []
    async def refresh(room, **kwargs):
        calls.append(room)
        return {'ok': True}
    monkeypatch.setattr(webspace_runtime, 'rebuild_webspace_from_sources', refresh)
    request_materialization(ops.owner, 'example')
    for count in [2, 4, 6]:
        assert (await reconcile_materializations(ops.owner, room_limit=2))[0]['status'] == 'pending'
        assert len(calls) == count
    assert (await reconcile_materializations(ops.owner, room_limit=2))[0]['status'] == 'completed'
    assert len(calls) == len(set(calls)) == 7


def test_operation_read_model_cache_is_defensive_and_revision_sensitive(operations, monkeypatch):
    import adaos.services.applications.store as module

    ops, subnet, *_ = operations
    planned = plan(ops, subnet, "retain_local_beta")
    module._OPERATION_VIEW_CACHE.clear()
    reads = []
    original = module._read

    def read(path):
        if "operations" in path.parts and path.name == "current.json":
            reads.append(path)
        return original(path)

    monkeypatch.setattr(module, "_read", read)
    first = ops.store.list_operations("example")
    assert reads
    count = len(reads)
    first[0].plan["untrusted_view_change"] = True
    second = ops.store.list_operations("example")
    assert "untrusted_view_change" not in second[0].plan
    assert len(reads) == count
    # Actual execution authority does not use the read-model cache.
    assert ops.store.get_operation(planned["operation_id"]).revision == second[0].revision
    assert len(reads) == count + 1
    advanced = replace(second[0], revision=second[0].revision + 1)
    ops.store.save_operation(advanced, expected_revision=second[0].revision)
    assert ops.store.list_operations("example")[0].revision == advanced.revision


def test_status_worker_and_latest_view_do_not_copy_unrelated_history(operations, monkeypatch):
    import adaos.services.applications.store as module
    from adaos.domain.application import ApplicationOperation
    ops, subnet, *_ = operations
    old = plan(ops, subnet, 'retain_local_beta')
    value = ops.store.get_operation(old['operation_id'])
    newer = replace(value, operation_id='newer-operation', idempotency_key='newer-key',
        status='succeeded', created_at='2040-01-01T00:00:00+00:00')
    ops.store.save_operation(newer, expected_revision=0)
    original = module.copy.deepcopy
    copied = []
    def bounded(value, *args, **kwargs):
        if isinstance(value, ApplicationOperation):
            copied.append(value.operation_id)
            assert value.operation_id == newer.operation_id
        return original(value, *args, **kwargs)
    monkeypatch.setattr(module.copy, 'deepcopy', bounded)
    assert ops.store.list_operations(statuses={'applying'}, actions={'promote_stable'}) == ()
    assert copied == []
    assert ops.store.list_operations('example', latest_only=True)[0].operation_id == newer.operation_id
    assert copied == [newer.operation_id]


def test_single_application_selection_read_does_not_scan_catalog_or_resurrect_tombstones(operations, monkeypatch):
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    ops, *_ = operations
    monkeypatch.setattr(ApplicationRuntimeChannel, "read_catalog_snapshot", lambda *_args, **_kwargs:
        pytest.fail("one Application observation must not scan unrelated channels"))
    selected = ops.store.list_application_runtime_selections("example")
    assert len(selected) == 1
    legacy = ops.store._current_path("runtime_selections", ops.store._selection_identity("desktop", "example"))
    atomic_write_json(legacy, selected[0].to_dict())
    channel = ApplicationRuntimeChannel(ops.state, "example")
    with channel._connection() as connection:
        connection.execute("BEGIN EXCLUSIVE")
        connection.execute("UPDATE channel SET document=? WHERE id=1", (channel._encode(()),))
        connection.commit()
    assert ops.store.list_application_runtime_selections("example") == ()
