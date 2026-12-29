from __future__ import annotations

import pytest
from types import SimpleNamespace

from adaos.sdk.builder import preview
from adaos.services.builder.workbench import _preview_state_projection


@pytest.mark.parametrize("legacy_id", [None, "desktop-2-dev"])
def test_explicit_open_recreates_missing_or_legacy_preview_with_exact_revision(monkeypatch, legacy_id):
    from adaos.services.workspaces import index

    service = _Workbench(follow_active=False)
    service.preview_id = legacy_id
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(index, "get_workspace", lambda value: {} if value == legacy_id else None)
    calls = []
    monkeypatch.setattr(preview, "select_target", lambda *args, **kwargs: calls.append((args, kwargs)) or {"ok": True})
    result = preview.ensure_selected_target("desktop")
    assert result["recreated"] is True
    assert calls == [(("scenario", "recipes"), {
        "stage": "prototype", "revision": "003", "source_webspace_id": "desktop", "via_owner": True, "follow_active": False,
    })]


@pytest.mark.parametrize("exists", [False, True])
def test_open_follow_active_resolves_current_revision_not_retained_pin(monkeypatch, exists):
    from adaos.services.workspaces import index

    service = _Workbench()
    validated = []
    service.relationships = SimpleNamespace(require_preview_target=validated.append)
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(index, "get_workspace", lambda _: {} if exists else None)
    calls = []
    monkeypatch.setattr(preview, "select_target", lambda *args, **kwargs:
                        calls.append((args, kwargs)) or {"ok": True, "target": {"revision": "004"}})
    result = preview.ensure_selected_target("desktop")
    assert result["target"]["revision"] == "004"
    assert result["recreated"] is not exists
    assert validated == (["desktop-dev"] if exists else [])
    assert calls == [(("scenario", "recipes"), {
        "stage": "prototype", "revision": None, "source_webspace_id": "desktop", "via_owner": True,
        "follow_active": True,
    })]


@pytest.mark.parametrize("drift", [False, True])
def test_open_existing_pinned_preview_does_not_follow_new_head(monkeypatch, drift):
    from adaos.services.workspaces import index

    service = _Workbench(follow_active=False)
    service.relationships = SimpleNamespace(require_preview_target=lambda _: None)
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(index, "get_workspace", lambda _: {})
    monkeypatch.setattr(preview, "_confirmed_prototype_drift_before_navigation", lambda *a: drift)
    calls = []
    monkeypatch.setattr(preview, "select_target", lambda *a, **kw: calls.append((a, kw)) or {"ok": True})
    assert preview.ensure_selected_target("desktop")["recreated"] is False
    assert service.target["revision"] == "003"
    assert calls == ([(("scenario", "recipes"), {"stage": "prototype", "revision": "003",
        "source_webspace_id": "desktop", "via_owner": True, "follow_active": False})] if drift else [])


@pytest.mark.parametrize("head,drift", [("003", False), ("003", True), ("004", False)])
def test_open_only_reuses_exact_ready_follow_active_head(monkeypatch, head, drift):
    from adaos.services.workspaces import index
    from adaos.services.builder.workflow import BuilderWorkflowService

    service = _Workbench()
    service.relationships = SimpleNamespace(require_preview_target=lambda _: None)
    service.preview_inspection = lambda source, scenario: {
        "status": "ready", "operation_id": "preview-ready", "destination": {
            "webspace_id": "desktop-dev", "expected_scenario_id": "recipes", "expected_revision": "003",
            "preview_stage": "prototype", "expected_ui_digest": "sha256:" + "a" * 64}}
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(index, "get_workspace", lambda _: {})
    monkeypatch.setattr(preview, "_confirmed_prototype_drift_before_navigation", lambda *a: drift)
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(describe=lambda *a: {
        "active_phase": "prototype", "prototype": {"head_revision": head},
        "capabilities": {"can_preview_prototype": True}}))
    calls = []
    monkeypatch.setattr(preview, "select_target", lambda *a, **kw: calls.append(a) or {"ok": True})
    result = preview.ensure_selected_target("desktop")
    retain = head == "003" and not drift
    assert result["ok"] and bool(result.get("retained_review")) is retain
    assert calls == ([] if retain else [("scenario", "recipes")])


@pytest.mark.parametrize("stage,revision", [("prototype", "071"), ("automation", "task.fixed")])
@pytest.mark.parametrize("kind", ["project", "scenario"])
@pytest.mark.parametrize("materialized", [
    {"ok": True, "preview_operation_id": "preview-current"},
    {"ok": True}, {"ok": True, "preview_operation_id": "preview-superseded"},
    {"ok": False}, {"ok": True, "accepted": False},
])
def test_revision_selection_persists_actual_target_and_keeps_project_identity(monkeypatch, kind, stage, revision, materialized):
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.sdk.developer import compositions

    service = _Workbench()
    exact_operation_fixture(service, kind=kind, project_id="app",
                            scenario_id="screen" if kind=="project" else "app",
                            preview_id="desktop-dev", stage=stage, revision=revision)
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(compositions, "get", lambda _: {"components": {"owned": [
        {"ref": "scenario:screen", "role": "primary"}]}})
    workflows = []
    def describe(*args):
        workflows.append(args)
        return {"capabilities": {"can_preview_prototype": True, "can_preview_automation": True},
                "prototype": {"head_revision": "072"}, "automation": {"snapshot_task_id": "task.fixed"}}
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(describe=describe))
    selections, renders, events = [], [], []
    def select(*args, **kwargs):
        selections.append((args, kwargs))
        return {"ok": True, "preview_webspace_id": "desktop-dev", "binding": {
            "selection": {"object_type": kind, "object_id": "app", "title": "Example"}}}
    monkeypatch.setattr(preview, "select_project", select)
    monkeypatch.setattr(preview, "materialize_revision_via_owner", lambda **kw: renders.append(kw) or materialized)
    monkeypatch.setattr(preview, "materialize_revision", lambda **kw: pytest.fail('Default SDK Preview cannot write a detached second document'))
    monkeypatch.setattr("adaos.sdk.data.events.publish", lambda *args, **kwargs: events.append((args, kwargs)))
    result = preview.select_target(kind, "app", stage=stage, revision=revision)
    if (materialized.get("ok") is False or materialized.get("accepted") is False
            or materialized.get("preview_operation_id") != "preview-current"):
        assert result["ok"] is False
        assert service.set_calls == []
        assert service.target["revision"] == "003"
        return
    assert result["ok"]
    assert workflows == [("scenario", "screen" if kind == "project" else "app")]
    assert selections[0][0] == (kind, "app")
    assert selections[0][1]["publish_event"] is False
    assert selections[0][1]["prepare_runtime"] is False
    assert len(renders) == 1
    assert renders[0]["revision"] == revision
    assert renders[0]["event_payload"]["exact_preview_operation"] is True
    assert renders[0]["scenario_id"] == workflows[0][1]
    assert result["delivery_timings_ms"]["materialize_requested_revision"] >= 0
    assert result["delivery_timings_ms"]["total"] >= result["delivery_timings_ms"]["select_project_topology"]
    assert service.target["object_type"] == kind
    assert service.target["object_id"] == "app"
    assert service.target["stage"] == stage
    assert service.target["revision"] == revision
    assert len(events) == 1
    assert events[0][0][1]["object_type"] == kind


@pytest.mark.parametrize("follow_active", [False, True])
def test_waiting_automation_follows_available_prototype_but_explicit_selection_fails(monkeypatch, follow_active):
    from adaos.services.builder.workflow import BuilderWorkflowService

    service = _Workbench()
    exact_operation_fixture(service, kind="scenario", project_id="app", scenario_id="app",
                            preview_id="desktop-dev", stage="prototype", revision="006")
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(describe=lambda *args: {
        "active_phase": "automation", "prototype": {"head_revision": "006"},
        "capabilities": {"can_preview_prototype": True, "can_preview_automation": False},
    }))
    renders = []
    monkeypatch.setattr(preview, "select_project", lambda *args, **kwargs: {
        "ok": True, "preview_webspace_id": "desktop-dev", "binding": {
            "selection": {"object_type": "scenario", "object_id": "app", "title": "Example"}},
    })
    monkeypatch.setattr(preview, "materialize_revision_via_owner", lambda **kwargs: renders.append(kwargs) or {
        "ok": True, "preview_operation_id": "preview-current"})
    monkeypatch.setattr("adaos.sdk.data.events.publish", lambda *args, **kwargs: None)
    if follow_active:
        result = preview.select_target("scenario", "app", stage="automation", follow_active=True)
        assert result["target"]["stage"] == "prototype"
        assert result["target"]["revision"] == "006"
        assert result["target"]["follow_active"] is True
        assert len(renders) == 1
    else:
        with pytest.raises(ValueError, match="automation Preview is not available"):
            preview.select_target("scenario", "app", stage="automation")
        assert not renders


def test_slow_exact_prototype_persists_only_a_correlated_pending_intent(monkeypatch):
    from adaos.services.builder.workflow import BuilderWorkflowService

    service = _Workbench()
    exact_operation_fixture(service, kind="scenario", project_id="app", scenario_id="app",
                            preview_id="desktop-dev", stage="prototype", revision="006")
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(BuilderWorkflowService, "from_context", lambda: SimpleNamespace(describe=lambda *args: {
        "active_phase": "prototype", "prototype": {"head_revision": "006"},
        "capabilities": {"can_preview_prototype": True},
    }))
    monkeypatch.setattr(preview, "select_project", lambda *args, **kwargs: {
        "ok": True, "preview_webspace_id": "desktop-dev", "binding": {
            "selection": {"object_type": "scenario", "object_id": "app"}},
    })
    monkeypatch.setattr("adaos.sdk.data.events.publish", lambda *args, **kwargs: None)
    monkeypatch.setattr(preview, "materialize_revision_via_owner", lambda **kwargs: {
        "ok": False, "accepted": False, "status": "pending", "preview_operation_id": "other-operation"})
    rejected = preview.select_target("scenario", "app", stage="prototype", follow_active=True)
    assert rejected["reason"] == "preview_operation_unconfirmed"
    assert not service.set_calls
    monkeypatch.setattr(preview, "materialize_revision_via_owner", lambda **kwargs: {
        "ok": False, "accepted": False, "status": "pending", "preview_operation_id": "preview-current"})
    pending = preview.select_target("scenario", "app", stage="prototype", follow_active=True)
    assert pending["ok"] is False and pending["status"] == "pending"
    assert service.target["revision"] == "006" and service.target["follow_active"] is True


def test_project_preview_recreation_keeps_aggregate_identity_and_pinned_revision(monkeypatch):
    from adaos.services.workspaces import index

    service = _Workbench(follow_active=False)
    service.target.update(object_type="project", object_id="builder", scenario_id="builder", revision="071")
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(index, "get_workspace", lambda _: None)
    calls = []
    monkeypatch.setattr(preview, "select_target", lambda *args, **kwargs: calls.append((args, kwargs)) or {"ok": True})
    assert preview.ensure_selected_target("desktop")["recreated"]
    assert calls == [(("project", "builder"), {"stage": "prototype", "revision": "071",
        "source_webspace_id": "desktop", "via_owner": True, "follow_active": False})]


class _Workbench:
    def __init__(self, *, follow_active: bool = True) -> None:
        self.target = {
            "schema": "adaos.builder.preview_target.v1",
            "object_type": "scenario",
            "object_id": "recipes",
            "stage": "prototype",
            "revision": "003",
            "label": "proto: recipes · UI 003",
            "follow_active": follow_active,
        }
        self.selection = {"object_id": "recipes", "title": "Old title"}
        self.preview_id: str | None = None
        self.set_calls: list[dict[str, object]] = []
        self.inspector_calls: list[dict[str, object]] = []

    def resolve_source_webspace_id(self, value):
        return value or "desktop"

    def get_workspace_binding(self, source):
        return {
            "preview_target": dict(self.target),
            "selection": dict(self.selection),
            "preview_webspace_id": self.preview_id or f"{source}-dev",
        }

    def context_inspector(self, source, *, run_ref=None, limit=20):
        self.inspector_calls.append({"source": source, "run_ref": run_ref, "limit": limit})
        return {
            "schema": "adaos.builder.context_inspector.v1",
            "source_webspace_id": source,
            "development_feedback": {"items": [{"feedback_id": "devfeedback.1"}]},
        }

    def set_preview_target(self, *, source_webspace_id, target):
        self.set_calls.append({"source_webspace_id": source_webspace_id, "target": dict(target)})
        self.target = dict(target)
        return {"preview_target": dict(self.target), "selection": dict(self.selection)}

    def set_selected_project(
        self,
        *,
        source_webspace_id,
        object_type,
        object_id,
        title,
        description,
        persist_projection,
    ):
        self.selection = {
            "object_type": object_type,
            "object_id": object_id,
            "title": title,
            "description": description,
        }
        return {"selection": dict(self.selection)}


def exact_operation_fixture(service, *, kind, project_id, scenario_id, preview_id, stage, revision,
                            operation_id="preview-current"):
    """An owner-addressed receipt, distinct from a materialization response."""
    selected = {"kind": kind, "id": project_id}
    current = {"operation_id": operation_id, "selected_project": selected,
               "preview_webspace_id": preview_id, "desired_scenario": scenario_id,
               "exact_target": {"stage": stage, "revision": revision}, "status": "ready"}
    service.reconciler = SimpleNamespace(describe=lambda _: current)
    service.exact_preview_selection = lambda **kwargs: selected
    return current


@pytest.mark.parametrize("fault", ["operation", "selection", "preview", "scenario", "stage", "revision", "failed"])
def test_exact_operation_matching_never_accepts_a_different_owner_address(monkeypatch, fault):
    owner = _Workbench()
    current = exact_operation_fixture(owner, kind="project", project_id="app", scenario_id="screen",
                                      preview_id="desktop-dev", stage="prototype", revision="002")
    monkeypatch.setattr(preview, "_service", lambda: owner)
    args = {"kind":"project", "project_id":"app", "stage":"prototype", "revision":"002",
            "operation_id":"preview-current"}
    assert preview._matches_current_exact_operation("desktop", "desktop-dev", "screen", **args)
    if fault == "operation":
        current["operation_id"]="preview-other"
    elif fault == "selection":
        owner.exact_preview_selection=lambda **kw:{"kind":"project","id":"other"}
    elif fault == "preview":
        current["preview_webspace_id"]="other"
    elif fault == "scenario":
        current["desired_scenario"]="other"
    elif fault in {"stage", "revision"}:
        current["exact_target"][fault]="other"
    else:
        current["status"]="failed"
    assert not preview._matches_current_exact_operation("desktop", "desktop-dev", "screen", **args)


@pytest.mark.parametrize("materialized_ok", [True, False])
def test_data_profile_switch_commits_only_after_exact_target_materializes(
    monkeypatch,
    materialized_ok,
) -> None:
    from adaos.services.builder.preview_data_profiles import (
        BuilderPreviewDataProfileService,
    )

    workbench = _Workbench(follow_active=False)
    monkeypatch.setattr(preview, "_service", lambda: workbench)
    transitions = []

    class Profiles:
        def begin_selection(self, *args, **kwargs):
            transitions.append(("begin", args, kwargs))
            return {"operation_id": "data-profile:1", "status": "materializing"}

        def finish_selection(self, *args, **kwargs):
            transitions.append(("finish", args, kwargs))
            return {
                "profile_id": "readonly" if kwargs["ok"] else "mock",
                "status": "ready" if kwargs["ok"] else "failed",
                "generation": 1,
            }

    monkeypatch.setattr(
        BuilderPreviewDataProfileService,
        "from_context",
        classmethod(lambda cls: Profiles()),
    )
    target_calls = []
    monkeypatch.setattr(
        preview,
        "select_target",
        lambda *args, **kwargs: target_calls.append((args, kwargs)) or {
            "ok": materialized_ok,
            "materialization": {"accepted": materialized_ok},
        },
    )

    result = preview.select_data_profile(
        "recipes",
        "readonly",
        expected_generation=0,
        source_webspace_id="desktop",
        confirmed=True,
    )

    assert result["ok"] is materialized_ok
    assert result["data_profile"]["profile_id"] == (
        "readonly" if materialized_ok else "mock"
    )
    assert target_calls == [(('scenario', 'recipes'), {
        "stage": "prototype",
        "revision": "003",
        "source_webspace_id": "desktop",
        "follow_active": False,
        "via_owner": True,
    })]
    assert transitions[-1][2]["ok"] is materialized_ok


def test_set_selected_project_uses_public_sdk_boundary(monkeypatch) -> None:
    service = _Workbench()
    monkeypatch.setattr(preview, "_service", lambda: service)

    result = preview.set_selected_project(
        "scenario",
        "applications",
        source_webspace_id="desktop-dev",
        title="Applications",
        description="Application catalog",
    )

    assert result["selection"] == {
        "object_type": "scenario",
        "object_id": "applications",
        "title": "Applications",
        "description": "Application catalog",
    }
    assert service.selection == result["selection"]


@pytest.mark.parametrize("when", ["already_ready", "after_timeout", "different_revision"])
def test_experiment_open_confirms_the_exact_owner_receipt(monkeypatch, when):
    from requests import ReadTimeout

    revision = "EXP-000000000001-CANVAS"
    identity = {
        "schema": "adaos.materialization.identity.v1",
        "webspace_id": "desktop-dev",
        "scenario_id": "retouch",
        "revision": "EXP-000000000001-INSPECTION" if when == "different_revision" else revision,
        "source_fingerprint": "prototype_sha256_match",
    }
    active = {**identity, "user_id": "guest", "roles": [], "policy_fingerprint": None}
    calls = []

    class _Session:
        def get(self, *_args, **_kwargs):
            calls.append("snapshot")
            ready = when != "after_timeout" or "post" in calls
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {
                "state": "ready" if ready else "pending",
                "stale": False,
                "degraded": False,
                "materialization": {"ready": ready, "current_scenario": "retouch"},
                "rebuild": {
                    "status": "ready",
                    "request_id": "owner-1",
                    "builder_preview_receipt": {"request_id": "owner-1", "identity": identity},
                },
                "snapshot": {"runtime": {"environment": {"materialization": {"identity": active}}}},
            })

        def post(self, *_args, **_kwargs):
            calls.append("post")
            raise ReadTimeout("The response did not arrive in time")

        def close(self):
            pass

    monkeypatch.setattr("requests.Session", _Session)
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_base_url", lambda **_: "http://127.0.0.1:8778")
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_token", lambda **_: "local-token")
    def open_experiment():
        return preview.materialize_revision_via_owner(
            "desktop-dev", scenario_id="retouch", revision=revision, preview_stage="prototype",
        )

    if when == "different_revision":
        with pytest.raises(ReadTimeout):
            open_experiment()
    else:
        result = open_experiment()
        assert result["materialization_identity"] == active
        assert result["accepted"] is True
    assert calls == (["snapshot"] if when == "already_ready" else ["snapshot", "post", "snapshot"])


def test_materialize_revision_via_owner_uses_active_local_control(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {"ok": True, "delivery": "owner_control_api"}

    class _Session:
        trust_env = True

        def post(self, url, **kwargs):
            captured.update({"url": url, **kwargs, "trust_env": self.trust_env})
            return _Response()

        def close(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr("requests.Session", _Session)
    monkeypatch.setattr(
        "adaos.apps.cli.active_control.resolve_control_base_url",
        lambda **_kwargs: "http://127.0.0.1:8778",
    )
    monkeypatch.setattr(
        "adaos.apps.cli.active_control.resolve_control_token",
        lambda **_kwargs: "local-token",
    )

    result = preview.materialize_revision_via_owner(
        "desktop-dev",
        scenario_id="applications",
        revision="027",
        preview_stage="prototype",
        preview_label="Preview 027",
        source_fingerprint="fp-027",
        prewarm_room=True,
        event_payload={
            "source_webspace_id": "desktop",
            "draft_id": "draft.applications",
            "exact_preview_operation": True,
            "_meta": {"cmd_id": "builder.ui.applications.027"},
        },
    )

    assert result == {"ok": True, "delivery": "owner_control_api"}
    assert 89.0 <= captured['timeout'] <= 90.0
    assert captured["url"] == (
        "http://127.0.0.1:8778/api/node/yjs/webspaces/desktop-dev/builder-materialize"
    )
    assert captured["headers"] == {
        "X-AdaOS-Token": "local-token",
        "Accept": "application/json",
    }
    assert captured["json"]["scenario_id"] == "applications"
    assert captured["json"]["revision"] == "027"
    assert captured["json"]["preview_stage"] == "prototype"
    assert captured["json"]["preview_label"] == "Preview 027"
    assert captured["json"]["request_id"] == "builder.ui.applications.027"
    assert captured["json"]["exact_preview_operation"] is True
    assert captured["json"]["prewarm_room"] is True
    assert captured["trust_env"] is False
    assert captured["closed"] is True


@pytest.mark.parametrize("when", ["already_ready", "after_timeout", "observation_timeout", "wrong_revision", "pending"])
def test_exact_automation_observes_owner_after_timeout_without_another_apply(monkeypatch, when):
    from requests import ReadTimeout
    calls = []
    revision = "task.validated"

    class Session:
        def post(self, url, **kwargs):
            observed = url.endswith("/builder-materialize/observe")
            calls.append("observe" if observed else "apply")
            if not observed:
                raise ReadTimeout("owner response lost")
            if when == "observation_timeout" and len(calls) == 1:
                raise ReadTimeout("owner observation timed out")
            if when == "pending" and len(calls) == 1:
                result = {"ok": False, "accepted": False, "status": "pending"}
            elif when == "after_timeout" and "apply" not in calls:
                result = {"ok": False, "accepted": False, "status": "not_observed"}
            else:
                result = {
                    "ok": True, "accepted": True, "retained_owner_materialization": True,
                    "materialization_identity": {
                        "webspace_id": "desktop-dev", "scenario_id": "recipes",
                        "revision": "task.other" if when == "wrong_revision" else revision,
                    },
                    "room_prewarm": {"ok": True, "ready": True},
                }
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)

        def close(self):
            pass

    monkeypatch.setattr("requests.Session", Session)
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_base_url", lambda **_: "http://127.0.0.1:8777")
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_token", lambda **_: "local-token")

    def materialize():
        return preview.materialize_revision_via_owner(
            "desktop-dev", scenario_id="recipes", revision=revision,
            preview_stage="automation", prewarm_room=True,
        )

    if when == "wrong_revision":
        with pytest.raises(RuntimeError, match="observation_invalid"):
            materialize()
    else:
        assert materialize()["retained_owner_materialization"] is True
    assert calls == (["observe", "apply", "observe"] if when == "after_timeout"
                     else ["observe", "observe"] if when in {"pending", "observation_timeout"} else ["observe"])


@pytest.mark.parametrize("when", ["already_ready", "after_timeout", "pending", "wrong_operation", "wrong_revision", "dependency_changed"])
def test_exact_prototype_recovers_correlated_owner_without_reapplying(monkeypatch, tmp_path, when):
    from requests import ReadTimeout
    from adaos.services.builder.preview_reconciler import BuilderPreviewReconciler

    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    def request():
        return reconciler.request(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
            project_kind="scenario", project_id="builder", desired_scenario="builder",
            target_stage="prototype", target_revision="013")[0]

    operation = request() if when != "after_timeout" else None
    calls = []
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": "desktop-dev",
        "scenario_id": "builder", "revision": "012" if when == "wrong_revision" else "013",
        "source_fingerprint": "prototype_sha256_" + "a" * 64, "user_id": "guest", "roles": [],
        "policy_fingerprint": None, "dependencies_fingerprint": "sha256_" + "b" * 64}

    class Session:
        def post(self, url, **kwargs):
            nonlocal operation
            if not url.endswith("/observe"):
                calls.append("apply")
                operation = request()
                raise ReadTimeout("the owner accepted the exact request")
            calls.append("observe")
            if when in {"already_ready", "after_timeout"}:
                reconciler.observe(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
                    observed_scenario="builder", operation_id=operation["operation_id"], materialization_identity=identity)
            result = {"ok": when not in {"pending", "dependency_changed"},
                "accepted": when not in {"pending", "dependency_changed"}, "retained_owner_materialization": True,
                "preview_operation_id": "older" if when == "wrong_operation" else operation["operation_id"],
                "materialization_identity": identity}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)

        def close(self):
            pass

    monkeypatch.setattr("requests.Session", Session)
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_base_url", lambda **_: "http://127.0.0.1:8777")
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_token", lambda **_: "local-token")
    monkeypatch.setattr(preview, "_service", lambda: SimpleNamespace(reconciler=reconciler,
        exact_preview_selection=lambda **_: {"kind": "scenario", "id": "builder"}))
    result = preview.materialize_revision_via_owner("desktop-dev", scenario_id="builder", revision="013",
        preview_stage="prototype", event_payload={"source_webspace_id": "desktop", "exact_preview_operation": True})
    if when in {"already_ready", "after_timeout"}:
        assert result["ok"] and result["retained_owner_materialization"] is True
        assert reconciler.describe("desktop")["review_evidence"]["ui_digest"] == "sha256:" + "a" * 64
    else:
        assert result["status"] == "pending" and result["ok"] is False
        assert not reconciler.describe("desktop").get("review_evidence")
    assert calls == (["apply", "observe"] if when == "after_timeout" else ["observe"])


@pytest.mark.parametrize("confirmed", [True, False])
def test_explicit_reopen_replaces_only_the_correlated_drifted_prototype(monkeypatch, tmp_path, confirmed):
    from adaos.services.builder.preview_reconciler import BuilderPreviewReconciler

    reconciler = BuilderPreviewReconciler(state_dir=tmp_path)
    target = dict(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
                  project_kind="scenario", project_id="builder", desired_scenario="builder",
                  target_stage="prototype", target_revision="014")
    operation, _ = reconciler.request(**target)
    operation_id = operation["operation_id"]
    identity = {"schema": "adaos.materialization.identity.v1", "webspace_id": "desktop-dev", "scenario_id": "builder",
                "revision": "014", "source_fingerprint": "prototype_sha256_" + "a" * 64}
    reconciler.observe(source_webspace_id="desktop", preview_webspace_id="desktop-dev", observed_scenario="builder",
                       operation_id=operation_id, materialization_identity=identity)
    calls = []

    class Session:
        def post(self, url, *, json, **kwargs):
            if url.endswith("/observe"):
                calls.append("observe")
                if confirmed:
                    reconciler.observe_exact_prototype_drift("desktop", operation_id,
                        {**identity, "revision": None, "source_fingerprint": "dev_committed"})
                result = {"ok": False, "accepted": False, "status": "drifted", "preview_operation_id": operation_id}
            else:
                calls.append("apply")
                assert json["recover_preview_operation_id"] == operation_id
                assert (json["scenario_id"], json["preview_stage"], json["revision"]) == ("builder", "prototype", "014")
                replacement, _ = reconciler.request(**target, recover_operation_id=operation_id)
                result = {"ok": True, "accepted": True, "preview_operation_id": replacement["operation_id"]}
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: result)

        def close(self):
            pass

    monkeypatch.setattr("requests.Session", Session)
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_base_url", lambda **_: "http://127.0.0.1:8777")
    monkeypatch.setattr("adaos.apps.cli.active_control.resolve_control_token", lambda **_: "local-token")
    monkeypatch.setattr(preview, "_service", lambda: SimpleNamespace(reconciler=reconciler,
        exact_preview_selection=lambda **_: {"kind": "scenario", "id": "builder"}))
    result = preview.materialize_revision_via_owner("desktop-dev", scenario_id="builder", revision="014",
        preview_stage="prototype", event_payload={"source_webspace_id": "desktop", "exact_preview_operation": True})
    assert calls == (["observe", "apply"] if confirmed else ["observe"])
    assert result["ok"] is confirmed
    assert (result["preview_operation_id"] != operation_id) is confirmed


def test_ensure_dev_webspace_via_owner_uses_active_local_control(monkeypatch) -> None:
    captured: dict[str, object] = {}

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self):
            return {
                "ok": True,
                "accepted": True,
                "webspace_id": "preview-applications",
                "source_mode": "dev",
            }

    class _Session:
        trust_env = True

        def post(self, url, **kwargs):
            captured.update({"url": url, **kwargs, "trust_env": self.trust_env})
            return _Response()

        def close(self) -> None:
            captured["closed"] = True

    monkeypatch.setattr("requests.Session", _Session)
    monkeypatch.setattr(
        "adaos.apps.cli.active_control.resolve_control_base_url",
        lambda **_kwargs: "http://127.0.0.1:8778",
    )
    monkeypatch.setattr(
        "adaos.apps.cli.active_control.resolve_control_token",
        lambda **_kwargs: "local-token",
    )

    result = preview.ensure_dev_webspace_via_owner(
        "applications",
        requested_id="preview-applications",
        title="DEV: Builder",
    )

    assert result["source_mode"] == "dev"
    assert captured["url"] == "http://127.0.0.1:8778/api/node/yjs/dev-webspaces/ensure"
    assert captured["json"] == {
        "scenario_id": "applications",
        "requested_id": "preview-applications",
        "title": "DEV: Builder",
    }
    assert captured["trust_env"] is False
    assert captured["closed"] is True


def test_reload_via_owner_verifies_materialized_application(monkeypatch) -> None:
    captured: list[tuple[str, str, dict[str, object]]] = []
    application = {
        "version": "1.2.3",
        "desktop": {"pageSchema": {"type": "page"}},
    }
    expected = preview._canonical_json_digest(application)

    class _Response:
        def __init__(self, payload):
            self.payload = payload

        def raise_for_status(self) -> None:
            return None

        def json(self):
            return self.payload

    class _Session:
        trust_env = True

        def post(self, url, **kwargs):
            captured.append(("post", url, kwargs))
            return _Response({"ok": True, "accepted": True})

        def get(self, url, **kwargs):
            captured.append(("get", url, kwargs))
            return _Response(
                {
                    "snapshot": {
                        "ui": {
                            "current_scenario": "builder",
                            "application": {
                                **application,
                                "runtimeOnly": {"enriched": True},
                            },
                        }
                    }
                }
            )

        def close(self) -> None:
            captured.append(("close", "", {}))

    monkeypatch.setattr("requests.Session", _Session)
    monkeypatch.setattr(
        "adaos.apps.cli.active_control.resolve_control_base_url",
        lambda **_kwargs: "http://127.0.0.1:8778",
    )
    monkeypatch.setattr(
        "adaos.apps.cli.active_control.resolve_control_token",
        lambda **_kwargs: "local-token",
    )

    result = preview.reload_via_owner(
        "desktop-dev",
        scenario_id="builder",
        request_id="builder-authorized-ui:task.1",
        expected_application=application,
        expected_application_digest=expected,
    )

    assert result["delivery"] == "owner_control_api"
    assert result["projection_verification"] == {
        "attempted": True,
        "expected_application_digest": expected,
        "current_scenario": "builder",
        "materialized_source_application_digest": expected,
        "matched": True,
    }
    assert captured[0][1].endswith(
        "/api/node/yjs/webspaces/desktop-dev/reload"
    )
    assert (
        captured[0][2]["headers"]["X-Request-ID"]
        == "builder-authorized-ui:task.1"
    )
    assert captured[1][2]["params"] == {"scope": "essential"}


def test_refresh_follow_active_target_updates_metadata_without_materializing(monkeypatch) -> None:
    service = _Workbench()
    monkeypatch.setattr(preview, "_service", lambda: service)

    result = preview.refresh_follow_active_target(
        "scenario",
        "recipes",
        revision="005",
        source_webspace_id="desktop",
        title="Кулинарные рецепты",
        description="Каталог рецептов",
    )

    assert result["ok"] is True
    assert result["materialization"] == "deferred"
    assert result["target"]["revision"] == "005"
    assert result["target"]["label"] == "proto: recipes · UI 005"
    assert result["binding"]["selection"]["title"] == "Кулинарные рецепты"
    assert result["selection"]["description"] == "Каталог рецептов"
    assert len(service.set_calls) == 1


def test_context_inspector_is_a_bounded_public_sdk_projection(monkeypatch) -> None:
    service = _Workbench()
    monkeypatch.setattr(preview, "_service", lambda: service)

    result = preview.context_inspector("desktop-dev", run_ref="run:1", limit=1000)

    assert result["development_feedback"]["items"][0]["feedback_id"] == "devfeedback.1"
    assert service.inspector_calls == [
        {"source": "desktop-dev", "run_ref": "run:1", "limit": 100}
    ]


def test_refresh_follow_active_target_preserves_explicit_snapshot(monkeypatch) -> None:
    service = _Workbench(follow_active=False)
    monkeypatch.setattr(preview, "_service", lambda: service)

    result = preview.refresh_follow_active_target(
        "scenario",
        "recipes",
        revision="005",
        source_webspace_id="desktop",
    )

    assert result["skipped"] == "preview_target_not_following_active"
    assert result["binding"]["preview_target"]["revision"] == "003"
    assert service.set_calls == []


def test_follow_active_scenario_update_preserves_aggregate_identity(monkeypatch):
    service = _Workbench()
    service.target.update(object_type="project", object_id="recipe-app", scenario_id="recipes")
    monkeypatch.setattr(preview, "_service", lambda: service)
    result = preview.refresh_follow_active_target("scenario", "recipes", revision="006")
    assert result["target"]["object_type"] == "project"
    assert result["target"]["object_id"] == "recipe-app"
    assert result["target"]["scenario_id"] == "recipes"
    assert result["selection"]["object_id"] == "recipe-app"
    assert result["target"]["revision"] == "006"
    unrelated = preview.refresh_follow_active_target("scenario", "other", revision="007")
    assert unrelated["skipped"] == "preview_target_project_mismatch"


def test_project_navigation_uses_target_primary_scenario(monkeypatch):
    service = _Workbench()
    service.target.update(object_type="project", object_id="recipe-app", scenario_id="recipes")
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr("adaos.sdk.navigation.runtime_scope", lambda: {"zone": "lo", "subnet_id": "sn_test"})
    result = preview.navigation_link("desktop", base_url="http://127.0.0.1:8100")
    assert result["destination"]["expected_scenario_id"] == "recipes"
    assert result["destination"]["expected_revision"] == "003"


def test_automation_matches_project_target_only_through_primary_scenario():
    from adaos.services.builder.automation import BuilderAutomationService

    target = {"object_type": "project", "object_id": "recipe-app", "scenario_id": "recipes"}
    match = BuilderAutomationService._preview_target_matches_project
    assert match(target, object_type="scenario", object_id="recipes")
    assert match(target, object_type="project", object_id="recipe-app")
    assert not match(target, object_type="skill", object_id="recipes")
    assert not match(target, object_type="scenario", object_id="other")


def test_navigation_link_uses_shared_sdk_and_preserves_preview_expectations(monkeypatch) -> None:
    service = _Workbench()
    monkeypatch.setattr(preview, "_service", lambda: service)
    monkeypatch.setattr(
        "adaos.sdk.navigation.runtime_scope",
        lambda: {"zone": "ru", "subnet_id": "sn_6acf0c01"},
    )

    result = preview.navigation_link("dev1", base_url="https://inimatic.com")

    assert result["url"] == (
        "https://inimatic.com/?intent=webspace.open&zone=ru&subnet_id=sn_6acf0c01"
        "&webspace_id=dev1-dev&space_kind=development&expected_scenario_id=recipes"
        "&expected_revision=003&preview_stage=prototype"
    )
    assert result["destination"] == {
        "schema": "adaos.navigation.destination.v1",
        "intent": "webspace.open",
        "zone": "ru",
        "subnet_id": "sn_6acf0c01",
        "webspace_id": "dev1-dev",
        "space_kind": "development",
        "expected_scenario_id": "recipes",
        "expected_revision": "003",
        "preview_stage": "prototype",
    }


def test_skill_preview_state_keeps_component_presentation_context() -> None:
    projected = _preview_state_projection(
        {
            "selected_component_ref": "skill:tlp_research",
            "selected_component_id": "tlp_research",
            "presentation": {"presentation": "scenario:research_workbench"},
            "bindings": {"direction_ref": "skill:tlp_research"},
            "unrelated": "must-not-leak",
        }
    )

    assert projected == {
        "selected_component_ref": "skill:tlp_research",
        "selected_component_id": "tlp_research",
        "presentation": {"presentation": "scenario:research_workbench"},
        "bindings": {"direction_ref": "skill:tlp_research"},
    }


@pytest.mark.parametrize("stage", ["trial", "publication"])
@pytest.mark.parametrize("via_owner", [False, True])
def test_select_target_rejects_delivery_without_creating_preview(monkeypatch, stage, via_owner):
    monkeypatch.setattr(preview, "_service", lambda: pytest.fail("Preview service must not be consulted"))
    with pytest.raises(ValueError, match="DEV-only"):
        preview.select_target("scenario", "example", stage=stage, via_owner=via_owner)
