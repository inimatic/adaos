from __future__ import annotations

from types import SimpleNamespace

import adaos.services.runtime_action_grants as action_grants
from adaos.services.runtime_action_grants import (
    find_runtime_action_grant,
    remember_runtime_action_grant,
    revoke_runtime_action_grant,
)
from adaos.services.policy.live_input_diagnostics import live_policy_input_commit_counts


def _ctx(tmp_path):
    return SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))


def test_runtime_action_grant_is_resource_scoped_durable_and_revocable(tmp_path):
    ctx = _ctx(tmp_path)
    baseline = live_policy_input_commit_counts()["approval_grant_commit_total"]
    grant = remember_runtime_action_grant(
        ctx,
        subject="controller:phone-1",
        scope="media.playback.control",
        resource="target-tv",
        webspace_id="desktop",
        approval_id="pa.1",
        approved_by="user:owner",
        ttl_seconds=3600,
        now=1000,
    )

    restored = find_runtime_action_grant(
        ctx,
        subject="controller:phone-1",
        scope="media.playback.control",
        resource="target-tv",
        webspace_id="desktop",
        now=1001,
    )
    other_target = find_runtime_action_grant(
        ctx,
        subject="controller:phone-1",
        scope="media.playback.control",
        resource="target-bedroom",
        webspace_id="desktop",
        now=1001,
    )

    assert restored and restored["id"] == grant["id"]
    assert other_target is None
    assert live_policy_input_commit_counts()["approval_grant_commit_total"] == baseline + 1
    assert revoke_runtime_action_grant(ctx, grant["id"]) is True
    assert revoke_runtime_action_grant(ctx, grant["id"]) is False
    assert live_policy_input_commit_counts()["approval_grant_commit_total"] == baseline + 2
    assert find_runtime_action_grant(
        ctx,
        subject="controller:phone-1",
        scope="media.playback.control",
        resource="target-tv",
        webspace_id="desktop",
        now=1002,
    ) is None


def test_runtime_action_grant_expires(tmp_path):
    ctx = _ctx(tmp_path)
    remember_runtime_action_grant(
        ctx,
        subject="profile:default",
        scope="media.playback.control",
        resource="target-tv",
        webspace_id="desktop",
        approval_id="pa.2",
        approved_by="user:owner",
        ttl_seconds=300,
        now=1000,
    )

    assert find_runtime_action_grant(
        ctx,
        subject="profile:default",
        scope="media.playback.control",
        resource="target-tv",
        webspace_id="desktop",
        now=1301,
    ) is None


def test_runtime_action_grant_retries_transient_replace_denial(tmp_path, monkeypatch):
    real_replace = action_grants.os.replace
    attempts = 0

    def flaky_replace(source, target):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            raise PermissionError("temporarily locked")
        return real_replace(source, target)

    monkeypatch.setattr(action_grants.os, "replace", flaky_replace)

    grant = remember_runtime_action_grant(
        _ctx(tmp_path),
        subject="controller:phone-1",
        scope="media.playback.control",
        resource="target-tv",
        webspace_id="desktop",
        approval_id="pa.retry",
        approved_by="user:owner",
        now=1000,
    )

    assert attempts == 3
    assert grant["status"] == "active"


def test_runtime_action_grant_is_bound_to_application_release_profile_and_holder(
    tmp_path,
) -> None:
    ctx = _ctx(tmp_path)
    binding = {
        "application_id": "family_tasks",
        "release_digest": "sha256:" + "a" * 64,
        "permission_profile_digest": "sha256:" + "b" * 64,
        "subject_ref": "user:masha",
        "holder_ref": "device:phone-1",
    }
    grant = remember_runtime_action_grant(
        ctx,
        subject="user:masha",
        scope="tasks.complete",
        resource="task:1",
        webspace_id="desktop",
        approval_id="pa.application.1",
        approved_by="user:owner",
        binding=binding,
        now=1000,
    )

    assert find_runtime_action_grant(
        ctx,
        subject="user:masha",
        scope="tasks.complete",
        resource="task:1",
        webspace_id="desktop",
        binding=binding,
        now=1001,
    )["id"] == grant["id"]
    assert find_runtime_action_grant(
        ctx,
        subject="user:masha",
        scope="tasks.complete",
        resource="task:1",
        webspace_id="desktop",
        binding={**binding, "holder_ref": "device:phone-2"},
        now=1001,
    ) is None
    assert find_runtime_action_grant(
        ctx,
        subject="user:masha",
        scope="tasks.complete",
        resource="task:1",
        webspace_id="desktop",
        binding={**binding, "release_digest": "sha256:" + "c" * 64},
        now=1001,
    ) is None
