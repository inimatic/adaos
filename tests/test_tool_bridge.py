from __future__ import annotations

import asyncio
import json
import os
import sys
import threading
import time
import types
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException, Response
from adaos.domain.personalization_access import SubjectRef

if "y_py" not in sys.modules:
    sys.modules["y_py"] = types.SimpleNamespace(YDoc=object)
if "ypy_websocket" not in sys.modules:
    ystore_mod = types.SimpleNamespace(BaseYStore=object, YDocNotFound=RuntimeError)
    sys.modules["ypy_websocket"] = types.SimpleNamespace(ystore=ystore_mod)
    sys.modules["ypy_websocket.ystore"] = ystore_mod

from adaos.apps.api import tool_bridge as tool_bridge_module
from adaos.apps.api import response_work


def _patch_tool_execution_worker(monkeypatch, fake) -> None:
    # These fixtures describe the tool execution lane, not response encoding.
    # Preserve the independent, bounded response worker (including its limiter).
    real = tool_bridge_module.anyio.to_thread.run_sync

    async def run_sync(function, *args, **kwargs):
        if kwargs.get("limiter") is response_work._RESPONSE_WORK:
            return await real(function, *args, **kwargs)
        return await fake(function, *args, **kwargs)

    monkeypatch.setattr(tool_bridge_module.anyio.to_thread, "run_sync", run_sync)


class _BinaryRequest:
    def __init__(self, content: bytes, *, content_type: str = "image/png") -> None:
        self.headers = {
            "content-length": str(len(content)),
            "content-type": content_type,
        }
        self.state = SimpleNamespace(
            adaos_verified_caller=None,
            adaos_verified_caller_scope=None,
        )
        self._content = content

    async def stream(self):
        yield self._content


@pytest.fixture(autouse=True)
def _reset_tool_bridge_runtime_guards(monkeypatch) -> None:
    from adaos.services.applications import runtime_selection

    monkeypatch.setattr(runtime_selection, "selected_trial", lambda *args: None)
    monkeypatch.setattr(runtime_selection, "selected_trial_exact", lambda *args: None)
    monkeypatch.setattr(tool_bridge_module, "_existing_trial_preview_target", lambda *args: None)
    if hasattr(tool_bridge_module, "_WORKSPACE_RUNTIME_LAST_SYNC_AT"):
        tool_bridge_module._WORKSPACE_RUNTIME_LAST_SYNC_AT.clear()
    if hasattr(tool_bridge_module, "_WORKSPACE_RUNTIME_LOCKS"):
        tool_bridge_module._WORKSPACE_RUNTIME_LOCKS.clear()
    if hasattr(tool_bridge_module, "_TOOL_CALL_IDEMPOTENCY_CACHE"):
        tool_bridge_module._TOOL_CALL_IDEMPOTENCY_CACHE.clear()
    if hasattr(tool_bridge_module, "_EXACT_TRIAL_ASYNC_INFLIGHT"):
        tool_bridge_module._EXACT_TRIAL_ASYNC_INFLIGHT.clear()
    if hasattr(tool_bridge_module, "_EXACT_TRIAL_MANAGER_CACHE"):
        tool_bridge_module._EXACT_TRIAL_MANAGER_CACHE.clear()
    if hasattr(tool_bridge_module, "_EXACT_TRIAL_MANAGER_INFLIGHT"):
        tool_bridge_module._EXACT_TRIAL_MANAGER_INFLIGHT.clear()
    for cache_name in (
        "_APPLICATION_RUNTIME_ASYNC_INFLIGHT",
        "_APPLICATION_ACCESS_ASYNC_CACHE",
        "_APPLICATION_ACCESS_ASYNC_INFLIGHT",
        "_DEV_CONTRACT_ASYNC_CACHE",
        "_DEV_CONTRACT_ASYNC_INFLIGHT",
        "_DEV_APPLICATION_AUTHORITY_ASYNC_CACHE",
        "_DEV_APPLICATION_AUTHORITY_ASYNC_INFLIGHT",
    ):
        cache = getattr(tool_bridge_module, cache_name, None)
        if cache is not None:
            cache.clear()
    yield


def test_dev_contract_resolution_collapses_concurrent_first_paint(monkeypatch) -> None:
    calls = 0

    def resolve(_manager, **kwargs):
        nonlocal calls
        calls += 1
        time.sleep(0.05)
        return {"side_effects": "none", "tool": kwargs["public_tool"]}

    monkeypatch.setattr(tool_bridge_module, "_declared_tool_contract", resolve)

    async def run() -> list[dict[str, object]]:
        manager = object()
        return await asyncio.gather(
            *(
                tool_bridge_module._dev_declared_tool_contract_singleflight(
                    manager,
                    skill_name="media_center_skill",
                    public_tool="home",
                )
                for _ in range(6)
            )
        )

    results = asyncio.run(run())

    assert calls == 1
    assert results == [{"side_effects": "none", "tool": "home"}] * 6


def test_dev_application_authority_collapses_concurrent_first_paint(
    monkeypatch, tmp_path
) -> None:
    from adaos.services.builder import application_permissions as permissions_module

    calls = 0

    def resolve(**kwargs):
        nonlocal calls
        calls += 1
        time.sleep(0.05)
        return {
            "status": "present",
            "project_ref": kwargs["requested_project_ref"],
        }

    monkeypatch.setattr(permissions_module, "application_permissions_context", resolve)

    async def run() -> list[dict[str, object]]:
        return await asyncio.gather(
            *(
                tool_bridge_module._dev_application_permissions_context_singleflight(
                    component_ref="skill:media_center_skill",
                    requested_project_ref="project:media_center",
                    dev_projects_root=tmp_path / "projects",
                    dev_skills_root=tmp_path / "skills",
                )
                for _ in range(6)
            )
        )

    results = asyncio.run(run())

    assert calls == 1
    assert results == [
        {"status": "present", "project_ref": "project:media_center"}
    ] * 6


def test_on_demand_service_start_only_targets_discovered_service(monkeypatch) -> None:
    from adaos.services.skill import service_supervisor as supervisor_module

    started: list[str] = []
    refreshed: list[bool] = []

    class _Supervisor:
        _specs = {"service_skill": object()}

        async def refresh_discovered(self) -> None:
            refreshed.append(True)

        async def start(self, name: str) -> None:
            started.append(name)

    monkeypatch.setattr(
        supervisor_module,
        "get_service_supervisor",
        lambda: _Supervisor(),
    )

    assert asyncio.run(
        tool_bridge_module._ensure_on_demand_service_started("ordinary_skill")
    ) is False
    assert asyncio.run(
        tool_bridge_module._ensure_on_demand_service_started("service_skill")
    ) is True
    assert started == ["service_skill"]
    assert refreshed == [True]


def test_skill_manager_registry_initialization_runs_off_event_loop(monkeypatch) -> None:
    main_thread_id = threading.get_ident()
    constructor_threads: list[int] = []
    registry = object()
    manager = object()

    def _registry_factory(_sql):
        constructor_threads.append(threading.get_ident())
        return registry

    def _manager_factory(**kwargs):
        assert kwargs["registry"] is registry
        return manager

    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", _registry_factory)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _manager_factory)
    ctx = SimpleNamespace(
        sql=object(),
        skills_repo=None,
        git=None,
        paths=None,
        bus=None,
        caps=None,
        settings=None,
    )

    result = asyncio.run(tool_bridge_module._skill_manager_for_context(ctx))

    assert result is manager
    assert constructor_threads and constructor_threads[0] != main_thread_id
    if hasattr(tool_bridge_module, "_WORKSPACE_RUNTIME_LAST_SYNC_AT"):
        tool_bridge_module._WORKSPACE_RUNTIME_LAST_SYNC_AT.clear()
    if hasattr(tool_bridge_module, "_WORKSPACE_RUNTIME_LOCKS"):
        tool_bridge_module._WORKSPACE_RUNTIME_LOCKS.clear()
    if hasattr(tool_bridge_module, "_TOOL_CALL_IDEMPOTENCY_CACHE"):
        tool_bridge_module._TOOL_CALL_IDEMPOTENCY_CACHE.clear()


def test_skill_manager_reuses_the_registry_for_its_current_runtime_sql(monkeypatch) -> None:
    from dataclasses import replace
    from adaos.services.agent_context import AgentContext

    openings = []

    def open_registry(sql):
        openings.append(sql)
        return SimpleNamespace(sql=sql)

    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", open_registry)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", lambda **kwargs: SimpleNamespace(registry=kwargs["registry"]))
    primary_sql, trial_sql, next_sql = object(), object(), object()
    primary = AgentContext(settings=None, paths=None, bus=None, proc=None, caps=None, devices=None, kv=None,
                           sql=primary_sql, secrets=None, net=None, updates=None, git=None, fs=None, sandbox=None)
    primary._skills_repo = object()

    async def open_managers():
        first = await tool_bridge_module._skill_manager_for_context(primary)
        repeated = await tool_bridge_module._skill_manager_for_context(primary)
        assert repeated.registry is first.registry

        trial = replace(primary, sql=trial_sql)
        trial._skills_repo = object()
        isolated = await tool_bridge_module._skill_manager_for_context(trial)
        assert isolated.registry.sql is trial_sql
        assert (await tool_bridge_module._skill_manager_for_context(primary)).registry is first.registry

        primary.sql = next_sql
        moved = await tool_bridge_module._skill_manager_for_context(primary)
        assert moved.registry.sql is next_sql
        assert (await tool_bridge_module._skill_manager_for_context(trial)).registry is isolated.registry

    asyncio.run(open_managers())
    assert openings == [primary_sql, trial_sql, next_sql]


@pytest.mark.parametrize("side_effects", ["none", "local_write"])
def test_long_tool_keeps_owner_loop_responsive_and_fences_only_obsolete_reads(monkeypatch, side_effects) -> None:
    import time
    from adaos.services.yjs import projection_convergence as convergence

    duration = max(0.2, min(120.0, float(os.environ.get("ADAOS_TEST_LONG_TOOL_SECONDS", "0.2"))))
    started = threading.Event()
    threads: list[int] = []

    class Manager:
        def __init__(self, **kwargs):
            pass

        def run_dev_tool(self, *_args, **_kwargs):
            threads.append(threading.get_ident())
            started.set()
            time.sleep(duration)
            return {"ok": True, "operation_completed": True}

    async def allow(**kwargs):
        return {"risk_class": "read_only" if side_effects == "none" else "local", "approval_required": False}

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", Manager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *args, **kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda *args: "long-tool-qualification")
    monkeypatch.setattr(tool_bridge_module, "_declared_tool_contract", lambda *args, **kwargs: {"side_effects": side_effects})
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", allow)
    webspace = "isolated-long-tool-" + side_effects
    contract = {"generation": "old", "scenario_id": "automation", "payload_hash": "hash", "complete": True}
    convergence.publish(webspace, contract)
    owner_thread = threading.get_ident()

    async def exercise():
        task = asyncio.create_task(tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="automation_skill:qualification", dev=True, timeout=duration + 30,
                context={"webspace_id": webspace, "projection_generation": "old"}),
            SimpleNamespace(headers={}), Response(), ctx=_fake_ctx()))
        beats = 0
        max_gap = 0.0
        previous = time.perf_counter()
        changed = False
        while not task.done():
            await asyncio.sleep(0.02)
            now = time.perf_counter()
            max_gap = max(max_gap, now - previous)
            previous = now
            beats += 1
            if started.is_set() and not changed:
                convergence.publish(webspace, contract | {"generation": "new"})
                changed = True
        assert changed and beats >= 5
        assert threads == [threads[0]] and threads[0] != owner_thread
        assert max_gap < 1.0
        if duration >= 1.0:
            print(json.dumps({"qualification": "long_tool", "side_effects": side_effects,
                "duration_seconds": duration, "owner_heartbeat_count": beats,
                "owner_heartbeat_max_gap_ms": round(max_gap * 1000, 3)}))
        if side_effects == "none":
            with pytest.raises(HTTPException) as failure:
                await task
            assert failure.value.status_code == 409
            assert failure.value.detail["code"] == "obsolete_projection_read"
        else:
            assert (await task)["ok"] is True

    asyncio.run(exercise())


def test_root_routed_tool_call_binds_public_ingress_materialization(monkeypatch) -> None:
    from adaos.services.integrations.ingress import broker_from_context

    class _Vault:
        def get(self, _key, *, default=None, scope="profile"):
            return default

        def put(self, _key, _value, *, scope="profile", meta=None):
            return None

        def delete(self, _key, *, scope="profile"):
            return None

    ctx = SimpleNamespace(
        credential_vault=_Vault(),
        config=SimpleNamespace(
            zone_id="ru",
            subnet_id="sn_test",
            root_settings=SimpleNamespace(
                base_url="https://ru.api.inimatic.com",
                token="root-token",
            ),
        ),
        settings=SimpleNamespace(
            api_base="https://ru.api.inimatic.com",
            root_token="root-token",
            subnet_id="sn_test",
        ),
    )

    async def _call(_body, _request, _response, _ctx):
        return await asyncio.to_thread(
            lambda: broker_from_context(ctx).endpoint.callback_uri
        )

    monkeypatch.setattr(tool_bridge_module, "_call_tool_with_identity", _call)
    request = SimpleNamespace(
        headers={"x-adaos-route": "root-routed"},
        state=SimpleNamespace(
            adaos_verified_caller=None,
            adaos_verified_caller_scope=None,
        ),
    )
    routed = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="gmail:test", arguments={}),
            request,
            Response(),
            ctx=ctx,
        )
    )
    local = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="gmail:test", arguments={}),
            SimpleNamespace(headers={}, state=request.state),
            Response(),
            ctx=ctx,
        )
    )

    assert routed.startswith("https://ru.integrations.inimatic.com/")
    assert local.startswith("http://127.0.0.1:8777/")


def _fake_ctx() -> SimpleNamespace:
    return SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
    )


@pytest.mark.parametrize("size", [11, 25 * 1024 * 1024], ids=["small", "large-original"])
def test_binary_attachment_upload_runs_inside_the_normal_tool_ingress(monkeypatch, size) -> None:
    from adaos.services.storage.upload_context import consume_verified_tool_upload

    content = b"x" * size
    observed: dict[str, object] = {}

    async def execute(body, _request, _response, _ctx):
        from adaos.services.policy.invocation import current_invocation

        upload = consume_verified_tool_upload()
        observed["body"] = body
        observed["metadata"] = upload.metadata()
        observed["invocation"] = current_invocation()
        return {
            "ok": True,
            "result": {
                "schema": "adaos.storage.blob.object.v1",
                "owner_ref": "skill:roster_skill",
                "ref": f"adaos-blob:binding:{upload.digest}",
                "digest": upload.digest,
                "size_bytes": upload.size_bytes,
                "logical_name": "portraits",
            },
        }

    monkeypatch.setattr(tool_bridge_module, "_call_tool_with_identity", execute)
    response = Response()
    result = asyncio.run(
        tool_bridge_module.upload_tool_attachment(
            "roster_skill",
            "upload_attachment",
            _BinaryRequest(content),
            response,
            field_id="photo",
            filename="portrait.png",
            read_tool="read_attachment",
            webspace_id="desktop",
            dev=False,
            ctx=_fake_ctx(),
        )
    )

    body = observed["body"]
    assert body.tool == "roster_skill:upload_attachment"
    assert body.intent == "mutation"
    assert observed["invocation"]["webspace_id"] == "desktop"
    assert observed["metadata"] == {
        "filename": "portrait.png",
        "field_id": "photo",
        "media_type": "image/png",
        "size_bytes": len(content),
        "digest": result["blob_ref"].rsplit(":", 2)[-2] + ":" + result["blob_ref"].rsplit(":", 1)[-1],
    }
    assert result["ref"].startswith(
        "/api/tools/roster_skill/read_attachment/attachments/portraits/"
    )
    assert result["ref"].endswith("/portrait.png?webspace_id=desktop")


def test_binary_attachment_body_rejects_oversized_header_and_chunked_stream(monkeypatch) -> None:
    from adaos.services.storage import upload_context
    monkeypatch.setattr(upload_context, "MAX_TOOL_ATTACHMENT_BYTES", 8)
    for headers in ({"content-length": "9"}, {}):
        request = _BinaryRequest(b"123456789")
        request.headers = headers
        with pytest.raises(HTTPException) as error:
            asyncio.run(tool_bridge_module._read_tool_attachment_body(request))
        assert error.value.status_code == 413


def test_large_attachment_is_staged_only_for_an_admitted_development_tool(tmp_path, monkeypatch) -> None:
    from hashlib import sha256
    from adaos.services.storage import upload_context

    content = b"local recording"
    request = _BinaryRequest(content)
    request.headers["content-length"] = str(len(content))
    request.state.adaos_owner_node_credential = True
    stage = tmp_path / "attachment_ingress"

    async def manager(_ctx):
        return object()

    monkeypatch.setattr(upload_context, "MAX_TOOL_ATTACHMENT_BYTES", 8)
    monkeypatch.setattr(tool_bridge_module, "_skill_manager_for_context", manager)
    monkeypatch.setattr(tool_bridge_module, "_development_attachment_stage", lambda *_args: stage)
    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda payload: payload["webspace_id"] == "desktop-dev")
    monkeypatch.setattr(tool_bridge_module.shutil, "disk_usage", lambda _stage: SimpleNamespace(free=10 * 1024**3))

    async def receive(webspace):
        async with tool_bridge_module._admit_tool_attachment(
            request, _fake_ctx(), "meeting_skill", "upload_media", webspace, "recording.mp4", "attachment",
        ) as admitted:
            assert isinstance(admitted.content, upload_context.StagedToolUpload)
            assert admitted.content.path.read_bytes() == content
            assert admitted.digest == f"sha256:{sha256(content).hexdigest()}"
            return admitted.content.path

    with pytest.raises(HTTPException) as unavailable:
        asyncio.run(receive("desktop"))
    assert unavailable.value.status_code == 413
    path = asyncio.run(receive("desktop-dev"))
    assert not path.exists()

    request = _BinaryRequest(content)
    request.headers["content-length"] = str(len(content) + 1)
    request.state.adaos_owner_node_credential = True
    with pytest.raises(HTTPException) as incomplete:
        asyncio.run(receive("desktop-dev"))
    assert incomplete.value.status_code == 400
    assert list(stage.iterdir()) == []


def test_binary_attachment_upload_rejects_a_forged_tool_receipt(monkeypatch) -> None:
    async def execute(*_args, **_kwargs):
        return {"ok": True, "result": {"owner_ref": "skill:other", "size_bytes": 1}}

    monkeypatch.setattr(tool_bridge_module, "_call_tool_with_identity", execute)
    with pytest.raises(HTTPException) as error:
        asyncio.run(
            tool_bridge_module.upload_tool_attachment(
                "roster_skill",
                "upload_attachment",
                _BinaryRequest(b"x"),
                Response(),
                field_id="photo",
                filename="portrait.png",
                read_tool="read_attachment",
                ctx=_fake_ctx(),
            )
        )
    assert error.value.status_code == 409


@pytest.mark.parametrize(
    ("grant_allowed", "maximum", "blob_permission", "expected_status"),
    [(True, 16, True, 200), (False, 16, True, 403), (True, 8, True, 413), (True, 16, False, 413)],
    ids=["private-beta", "grant-denied", "tool-limit", "blob-not-declared"],
)
def test_large_application_attachment_checks_launch_and_grant_before_streaming(
    tmp_path, monkeypatch, grant_allowed, maximum, blob_permission, expected_status,
):
    from hashlib import sha256

    from adaos.services.skill import data_paths
    from adaos.services.storage import upload_context

    content = b"recording"
    events = []

    class ObservedRequest(_BinaryRequest):
        async def stream(self):
            events.append("stream")
            yield content[:3]
            yield content[3:]

    request = ObservedRequest(content, content_type="audio/wav")
    request.headers[tool_bridge_module.CONTEXT_HEADER] = "test-launch"
    request.headers["idempotency-key"] = "test-upload"
    permissions = ["workspace.write", "storage.blob"] if blob_permission else ["workspace.write"]
    manifest = {"source": str(tmp_path), "tools": {"upload_media": {
        "schema": {"input": {"properties": {"size_bytes": {"maximum": maximum}}}},
        "permissions": {"required": permissions},
    }}}
    runtime_ctx = object()
    manager = SimpleNamespace(ctx=runtime_ctx, observe_active_runtime=lambda _skill: ({"ready": True}, manifest))
    binding = object()
    prepared = SimpleNamespace(binding=binding, contract={"side_effects": "local_write", "permissions": permissions},
                               request=SimpleNamespace(idempotency_key="test-upload"))

    async def resolve(body, source, _ctx, ref):
        assert source is request and body.context["webspace_id"] == "desktop"
        assert ref == "test-launch" and body.arguments["size_bytes"] == len(content)
        assert "digest" not in body.arguments
        events.append("launch")
        return body, prepared, manager, None, {}

    async def authorize(**kwargs):
        assert kwargs["prepared_invocation"] is prepared and kwargs["manager"] is manager
        events.append("grant")
        return kwargs["body"], {
            "decision": {"decision": "allow" if grant_allowed else "deny", "grant_id": "test-grant"},
            "context": {"grant_revision": 1, "grant_set_digest": "test-revision"},
        }

    def verify(active, exact_binding, *, status, manifest):
        assert active is manager and exact_binding is binding and status["ready"]
        assert manifest["source"] == str(tmp_path)
        events.append("binding")

    def data_root(active, current_skill):
        assert active is runtime_ctx and current_skill.name == "meeting_skill"
        return tmp_path / "trial-data"

    async def execute(body, _request, _response, _ctx):
        verified = upload_context.consume_verified_tool_upload()
        assert verified.content.path.read_bytes() == content
        assert body.arguments["digest"] == f"sha256:{sha256(content).hexdigest()}"
        events.append("tool")
        return {"result": {
            "owner_ref": "skill:meeting_skill", "logical_name": "recordings", **verified.metadata(),
            "ref": f"adaos-blob:binding:{verified.digest}",
        }}

    monkeypatch.setattr(upload_context, "MAX_TOOL_ATTACHMENT_BYTES", 8)
    monkeypatch.setattr(tool_bridge_module, "_prepare_tool_from_launch", resolve)
    monkeypatch.setattr(tool_bridge_module, "_authorize_application_tool_call", authorize)
    monkeypatch.setattr(tool_bridge_module, "verify_component_binding", verify)
    monkeypatch.setattr(data_paths, "resolve_skill_data_root", data_root)
    monkeypatch.setattr(tool_bridge_module, "_call_tool_with_identity", execute)
    monkeypatch.setattr(tool_bridge_module.shutil, "disk_usage", lambda _stage: SimpleNamespace(free=10 * 1024**3))

    async def upload():
        return await tool_bridge_module.upload_tool_attachment(
            "meeting_skill", "upload_media", request, Response(), field_id="attachment",
            filename="recording.wav", read_tool="read_media", webspace_id="desktop", ctx=_fake_ctx(),
        )

    if expected_status == 200:
        result = asyncio.run(upload())
        assert result["size_bytes"] == len(content)
        assert events == ["launch", "grant", "binding", "stream", "tool"]
    else:
        with pytest.raises(HTTPException) as error:
            asyncio.run(upload())
        assert error.value.status_code == expected_status
        assert events == (["launch", "grant", "binding"] if grant_allowed else ["launch", "grant"])
    assert not list((tmp_path / "trial-data" / "attachment_ingress").glob("*.part"))


@pytest.mark.parametrize('download', [False,True])
def test_binary_attachment_download_retains_runtime_provenance(tmp_path, monkeypatch, download) -> None:
    content = tmp_path / "photo.png"
    content.write_bytes(b"image-bytes")
    observed = {}

    async def execute(_body, _request, response, _ctx):
        from adaos.services.policy.invocation import current_invocation

        observed["invocation"] = current_invocation()
        response.headers["X-AdaOS-Runtime-Source"] = "trial"
        response.headers["X-AdaOS-Release-Digest"] = "sha256:" + "a" * 64
        return {"ok": True, "result": {"ok": True, "ref": "sha256:" + "b" * 64}}

    class Broker:
        def materialize_digest(self, _binding, _digest, *, owner_ref):
            assert owner_ref == "skill:roster_skill"
            return content

    async def store(*_args, **_kwargs):
        return Broker(), object()

    monkeypatch.setattr(tool_bridge_module, "_call_tool_with_identity", execute)
    monkeypatch.setattr(tool_bridge_module, "_tool_attachment_store", store)
    response = Response()
    result = asyncio.run(
        tool_bridge_module.download_tool_attachment(
            "roster_skill",
            "read_attachment",
            "portraits",
            "b" * 64,
            "photo.png",
            _BinaryRequest(b""),
            response,
            webspace_id="desktop",
            dev=False,
            download=download,
            ctx=_fake_ctx(),
        )
    )

    assert result.headers["x-adaos-runtime-source"] == "trial"
    assert result.headers["x-adaos-release-digest"] == "sha256:" + "a" * 64
    assert observed["invocation"]["webspace_id"] == "desktop"
    assert result.headers['content-disposition'].startswith('attachment;' if download else 'inline;')


def test_application_runtime_provenance_is_projected_to_http_headers() -> None:
    response = Response()

    tool_bridge_module._apply_application_runtime_headers(
        response,
        {
            "context": {
                "runtime_source": "workspace",
                "release_digest": "sha256:" + "a" * 64,
                "package_digest": "sha256:" + "b" * 64,
            }
        },
    )

    assert response.headers["x-adaos-runtime-source"] == "workspace"
    assert response.headers["x-adaos-release-digest"] == "sha256:" + "a" * 64
    assert response.headers["x-adaos-package-digest"] == "sha256:" + "b" * 64


def test_trial_owned_tool_cannot_fall_back_to_dev_or_workspace(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    monkeypatch.setattr(tool_bridge_module, "_existing_trial_preview_target",
                        lambda *args: {"stage": "trial", "object_id": "example", "revision": "candidate-1"})
    monkeypatch.setattr(TrialActivationStore, "find_for_target", lambda self, **kwargs: {
        "candidate_ref": {"candidate_id": "candidate-1"}, "package_refs": [{"kind": "skill", "artifact_id": "owned"}]})
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    for dev in (False, True):
        body = tool_bridge_module.ToolCall(tool="owned:read", dev=dev, context={"webspace_id": "preview"})
        with pytest.raises(HTTPException) as error:
            tool_bridge_module._reject_unavailable_trial_execution(body, ctx)
        assert error.value.status_code == 409
        assert error.value.detail["error"] == "trial_runtime_unavailable"
    tool_bridge_module._reject_unavailable_trial_execution(tool_bridge_module.ToolCall(tool="shell:read"), ctx)


def test_trial_admission_precedes_idempotency_replay(monkeypatch):
    async def allow(*args):
        pass
    def deny(*args):
        raise HTTPException(status_code=409, detail={"error": "trial_runtime_unavailable"})
    monkeypatch.setattr(tool_bridge_module, "_authorize_scoped_tool_call", allow)
    monkeypatch.setattr(tool_bridge_module, "_reject_unavailable_trial_execution", deny)
    monkeypatch.setattr(tool_bridge_module, "_tool_call_idempotency_begin", lambda *args: pytest.fail("must not replay another runtime"))
    with pytest.raises(HTTPException):
        asyncio.run(tool_bridge_module._call_tool_with_identity(tool_bridge_module.ToolCall(tool="owned:read"), None, Response(), _fake_ctx()))


def test_dev_webspace_does_not_inherit_selected_trial_unavailability(monkeypatch):
    observed: list[str] = []

    async def allow(*_args, **_kwargs):
        return None

    async def execute(*_args, **_kwargs):
        return {"ok": True, "result": {"source": "dev"}}

    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda *_args: True)
    monkeypatch.setattr(tool_bridge_module, "_reject_unavailable_trial_execution", lambda *_args: observed.append("rejected"))
    monkeypatch.setattr(tool_bridge_module, "_authorize_scoped_tool_call", allow)
    monkeypatch.setattr(tool_bridge_module, "_call_tool_impl", execute)

    request = SimpleNamespace(state=SimpleNamespace(
        adaos_root_routed=False,
        adaos_development_access=True,
    ))
    body = tool_bridge_module.ToolCall(
        tool="builder_sdk_control_skill:get_workbench",
        context={"webspace_id": "desktop-dev"},
    )
    result = asyncio.run(
        tool_bridge_module._call_tool_with_identity(body, request, Response(), _fake_ctx())
    )

    assert result["result"]["source"] == "dev"
    assert observed == []


def test_explicit_dev_call_without_webspace_does_not_inherit_selected_trial_unavailability(monkeypatch):
    observed: list[str] = []

    async def allow(*_args, **_kwargs):
        return None

    async def execute(*_args, **_kwargs):
        return {"ok": True, "result": {"source": "dev"}}

    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda *_args: False)
    monkeypatch.setattr(
        tool_bridge_module,
        "_reject_unavailable_trial_execution",
        lambda *_args: observed.append("rejected"),
    )
    monkeypatch.setattr(tool_bridge_module, "_authorize_scoped_tool_call", allow)
    monkeypatch.setattr(tool_bridge_module, "_call_tool_impl", execute)

    request = SimpleNamespace(state=SimpleNamespace(
        adaos_root_routed=False,
        adaos_development_access=True,
    ))
    body = tool_bridge_module.ToolCall(
        tool="builder_sdk_control_skill:get_workbench",
        dev=True,
    )
    result = asyncio.run(
        tool_bridge_module._call_tool_with_identity(body, request, Response(), _fake_ctx())
    )

    assert result["result"]["source"] == "dev"
    assert observed == []


def test_trial_admission_uses_exact_candidate_not_same_version(tmp_path, monkeypatch):
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    monkeypatch.setattr(tool_bridge_module, "_existing_trial_preview_target", lambda *args: {
        "stage": "trial", "object_id": "example", "revision": "0.1.0", "candidate_id": "candidate-1",
    })
    def lookup(self, **kwargs):
        assert kwargs == {"scenario_id": "example", "candidate_id": "candidate-1"}
        return None
    monkeypatch.setattr(TrialActivationStore, "find_for_target", lookup)
    with pytest.raises(HTTPException) as error:
        tool_bridge_module._reject_unavailable_trial_execution(
            tool_bridge_module.ToolCall(tool="owned:read"), SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)),
        )
    assert error.value.detail["error"] == "trial_runtime_unavailable"


def test_workspace_autosync_skips_project_owned_skill(monkeypatch) -> None:
    updates: list[str] = []
    ctx = _fake_ctx()
    manager = SimpleNamespace(
        runtime_update=lambda skill_name, **_kwargs: updates.append(skill_name)
    )
    monkeypatch.setattr(tool_bridge_module, "_debug_autosync_enabled", lambda: True)
    monkeypatch.setattr(
        tool_bridge_module,
        "_workspace_skill_source_exists",
        lambda *_args: True,
    )
    monkeypatch.setattr(tool_bridge_module, "_runtime_ready", lambda *_args: True)
    monkeypatch.setattr(
        "adaos.services.project_deployment.materialization.active_project_component",
        lambda _ctx, component_ref: component_ref == "skill:media_center_skill",
    )

    tool_bridge_module._maybe_sync_workspace_runtime(
        ctx,
        manager,
        "media_center_skill",
    )

    assert updates == []


def test_workspace_autosync_requires_explicit_opt_in(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_TOOL_BRIDGE_WORKSPACE_AUTOSYNC", raising=False)
    monkeypatch.setenv("ADAOS_LOG_LEVEL", "DEBUG")

    assert tool_bridge_module._debug_autosync_enabled() is False

    monkeypatch.setenv("ADAOS_TOOL_BRIDGE_WORKSPACE_AUTOSYNC", "true")
    assert tool_bridge_module._debug_autosync_enabled() is True

    monkeypatch.setenv("ADAOS_TOOL_BRIDGE_WORKSPACE_AUTOSYNC", "false")
    assert tool_bridge_module._debug_autosync_enabled() is False


def test_workspace_autosync_skips_slideshow_runtime_tools(monkeypatch) -> None:
    monkeypatch.setattr(tool_bridge_module, "_debug_autosync_enabled", lambda: True)

    assert tool_bridge_module._should_autosync_workspace_runtime(
        tool_name="slideshow_skill:control_redevice_slideshow"
    ) is False


def test_workspace_autosync_trusts_declared_read_only_provider_contract(
    monkeypatch,
) -> None:
    monkeypatch.setattr(tool_bridge_module, "_debug_autosync_enabled", lambda: True)

    assert tool_bridge_module._should_autosync_workspace_runtime(
        tool_name="gmail_cbs_cleanroom_skill:portable_list_messages",
        declared_read_only=True,
    ) is False
    assert tool_bridge_module._should_autosync_workspace_runtime(
        tool_name="gmail_cbs_cleanroom_skill:portable_list_messages",
        declared_read_only=False,
    ) is True


def _patch_runtime_approval_pending_actions(monkeypatch) -> list[dict[str, object]]:
    published: list[dict[str, object]] = []

    async def _list_pending_actions(*, webspace_id: str | None = None, include_terminal: bool = True) -> dict[str, object]:
        return {"by_id": {}, "active_items": [], "active": []}

    async def _publish_pending_action(**kwargs) -> dict[str, object]:
        assert asyncio.get_running_loop().is_running()
        published.append(dict(kwargs))
        return {
            "id": kwargs.get("action_id") or "pa.runtime.test",
            "kind": kwargs.get("kind"),
            "status": "pending",
            "webspace_id": kwargs.get("webspace_id"),
            "domain_ref": kwargs.get("domain_ref"),
        }

    monkeypatch.setattr(tool_bridge_module, "list_pending_actions_async", _list_pending_actions)
    monkeypatch.setattr(tool_bridge_module, "publish_pending_action_async", _publish_pending_action)
    return published


def test_call_tool_offloads_local_execution_to_worker(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}:{timeout}")
            return {"skill": skill_name, "tool": tool_name, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="prompt_engineer_skill:prompt_list_project_objects", arguments={}),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert calls[0] == "run_sync"
    assert calls[1] == "prompt_engineer_skill:prompt_list_project_objects:None"
    assert result["ok"] is True
    assert result["trace_id"] == "trace-123"


def test_caller_denial_is_403_and_idempotent_replay_stays_403(monkeypatch):
    calls = []

    class Manager:
        def __init__(self, **_kwargs):
            pass

        def run_tool(self, *_args, **_kwargs):
            calls.append(True)
            raise tool_bridge_module.CallerAccessDenied("caller_access_denied:missing_capability")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", Manager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda *_args: "trace-denied")
    body = tool_bridge_module.ToolCall(tool="sample:get_records", arguments={}, idempotency_key="caller-denied")
    for _ in range(2):
        with pytest.raises(HTTPException) as error:
            asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=_fake_ctx()))
        assert error.value.status_code == 403
        assert error.value.detail["error"] == "caller_access_denied"
    assert calls == [True]


def test_tool_permission_error_is_bounded_403(monkeypatch) -> None:
    class Manager:
        def __init__(self, **_kwargs):
            pass

        def run_tool(self, *_args, **_kwargs):
            raise PermissionError("application_context_missing")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", Manager)
    monkeypatch.setattr(
        tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None
    )
    monkeypatch.setattr(
        tool_bridge_module,
        "attach_http_trace_headers",
        lambda *_args: "trace-denied",
    )

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(tool="sample:get_records", arguments={}),
                SimpleNamespace(headers={}),
                Response(),
                ctx=_fake_ctx(),
            )
        )

    assert error.value.status_code == 403
    assert error.value.detail == {
        "error": "tool_permission_denied",
        "tool": "sample:get_records",
        "reason": "application_context_missing",
        "retryable": False,
    }


def test_read_only_runtime_channel_transition_is_retryable(monkeypatch) -> None:
    from adaos.services.applications.runtime_channel import RuntimeChannelConflict

    class Manager:
        def run_tool(self, *_args, **_kwargs):
            raise RuntimeChannelConflict("Application channel is changing")

    async def _manager(_ctx):
        return Manager()

    async def _authorize(**kwargs):
        return kwargs["body"], {}

    async def _safe_action(**_kwargs):
        return {"risk_class": "none", "approval_required": False}

    async def _not_started(_skill_name):
        return False

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "_skill_manager_for_context", _manager)
    monkeypatch.setattr(
        tool_bridge_module,
        "_declared_tool_contract",
        lambda *_args, **_kwargs: {"side_effects": "none"},
    )
    monkeypatch.setattr(tool_bridge_module, "_authorize_application_tool_call", _authorize)
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _safe_action)
    monkeypatch.setattr(tool_bridge_module, "_ensure_on_demand_service_started", _not_started)
    monkeypatch.setattr(tool_bridge_module, "_should_autosync_workspace_runtime", lambda **_kwargs: False)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda *_args: "trace-read")

    with pytest.raises(HTTPException) as error:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(
                    tool="sample:get_records",
                    arguments={},
                    intent="read",
                ),
                SimpleNamespace(headers={}),
                Response(),
                ctx=_fake_ctx(),
            )
        )

    assert error.value.status_code == 409
    assert error.value.detail["error"] == "application_runtime_inactive"
    assert error.value.detail["retryable"] is True


def test_dev_read_like_tool_loads_application_contract(monkeypatch) -> None:
    """DEV reads must not bypass the Application/CBS authority contract."""

    contracts: list[tuple[str, str, bool]] = []
    authorized: list[dict[str, object]] = []

    class Manager:
        def run_dev_tool(
            self,
            skill_name: str,
            tool_name: str,
            payload: dict[str, object],
            timeout: float | None = None,
        ) -> dict[str, object]:
            return {"ok": True}

    async def _manager(_ctx):
        return Manager()

    def _contract(_manager, *, skill_name: str, public_tool: str, dev: bool):
        contracts.append((skill_name, public_tool, dev))
        return {
            "side_effects": "none",
            "permissions": ["providers.google.gmail"],
            "application_access": {
                "permission": "providers.google.gmail",
                "capability": "mail.read",
            },
        }

    async def _authorize(**kwargs):
        authorized.append(dict(kwargs))
        return kwargs["body"], {"context": {"application_id": "mail_client"}}

    async def _gate(**_kwargs):
        return {"risk_class": "read_only"}

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "_skill_manager_for_context", _manager)
    monkeypatch.setattr(tool_bridge_module, "_declared_tool_contract", _contract)
    monkeypatch.setattr(tool_bridge_module, "_authorize_application_tool_call", _authorize)
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _gate)
    monkeypatch.setattr(
        tool_bridge_module,
        "attach_http_trace_headers",
        lambda *_args: "trace-dev-read",
    )

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="gmail_provider:list_messages",
                arguments={"webspace_id": "desktop-dev"},
                dev=True,
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert contracts == [("gmail_provider", "list_messages", True)]
    assert authorized[0]["application_contract"] == {
        "permission": "providers.google.gmail",
        "capability": "mail.read",
    }
    assert authorized[0]["component_capabilities"] == (
        "providers.google.gmail",
    )


def test_call_tool_rejects_read_intent_for_trusted_mutating_tool(monkeypatch) -> None:
    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def runtime_status(self, _name: str) -> dict[str, object]:
            return {"version": "1.4.2", "active_slot": "B", "ready": True}

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        tool_bridge_module,
        "_declared_tool_contract",
        lambda *_args, **_kwargs: {"side_effects": "local_write"},
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="notes:save", arguments={}, intent="read"),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        ))

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["error"] == "tool_intent_mismatch"
    assert excinfo.value.detail["declared_side_effects"] == "local_write"
    assert excinfo.value.detail["runtime_space"] == "workspace"
    assert excinfo.value.detail["runtime_version"] == "1.4.2"
    assert excinfo.value.detail["runtime_slot"] == "B"
    assert excinfo.value.detail["runtime_status"] == "ready"


def test_preview_data_binding_is_core_resolved_and_owner_scoped(
    monkeypatch, tmp_path: Path
) -> None:
    from adaos.services.builder import dev_dependencies

    monkeypatch.setattr(
        dev_dependencies,
        "selected_data_binding",
        lambda scenario_id, *, webspace_id: {
            "profile_id": "fixture",
            "mode": "fixture",
            "source_webspace_id": "desktop",
            "source_ref": "fixture:sample",
            "read_policy": "fixture",
            "write_policy": "none",
            "ready": True,
            "implementation_mappings": [
                {
                    "logical_ref": "sample.read",
                    "implementation_ref": "skill:sample_skill:fixture",
                    "status": "fixture_only",
                }
            ],
        },
    )
    body = tool_bridge_module.ToolCall(
        tool="sample_skill:list",
        dev=True,
        context={"webspace_id": "desktop-dev", "scenario_id": "sample"},
    )
    ctx = SimpleNamespace(
        authority_state_dir=None,
        paths=SimpleNamespace(state_dir=lambda: tmp_path),
    )

    binding = tool_bridge_module._verified_preview_data_binding(
        body=body,
        ctx=ctx,
        skill_name="sample_skill",
    )

    assert binding is not None
    assert binding["runtime_source"] == "isolated_preview"
    assert binding["provider_opened"] is False
    root = Path(binding["_data_root"])
    assert root.is_relative_to(tmp_path / "builder" / "preview-data" / "v1")
    assert "desktop-dev" not in str(root)


def test_readonly_preview_profile_rejects_declared_mutation() -> None:
    binding = {"profile_id": "live", "read_policy": "scoped_live", "write_policy": "none"}

    tool_bridge_module._enforce_preview_data_binding_access(
        binding,
        tool="sample_skill:list",
        read_only=True,
    )
    with pytest.raises(HTTPException) as excinfo:
        tool_bridge_module._enforce_preview_data_binding_access(
            binding,
            tool="sample_skill:save",
            read_only=False,
        )

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error"] == "preview_data_profile_readonly"


def test_call_tool_allows_trusted_reads_but_rejects_mutations_while_draining(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"items": []}

    async def _safe_action(**_kwargs):
        return {"risk_class": "none", "approval_required": False}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: False)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-read")
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _safe_action)
    monkeypatch.setattr(tool_bridge_module, "_should_autosync_workspace_runtime", lambda **_kwargs: False)
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(
        tool_bridge_module,
        "_declared_tool_contract",
        lambda _manager, *, public_tool, **_kwargs: {
            "side_effects": "none" if public_tool == "list" else "local_write"
        },
    )

    result = asyncio.run(tool_bridge_module.call_tool(
        tool_bridge_module.ToolCall(tool="notes:list", arguments={}, intent="read"),
        SimpleNamespace(headers={}),
        Response(),
        ctx=_fake_ctx(),
    ))
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="notes:save", arguments={}),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        ))

    assert result["ok"] is True
    assert calls == ["notes:list"]
    assert excinfo.value.status_code == 503
    assert excinfo.value.detail["error"] == "node_draining"


def test_call_tool_replays_idempotent_result_without_reexecuting(monkeypatch) -> None:
    from adaos.services.policy import invocation as invocation_policy

    messages = []
    monkeypatch.setattr(invocation_policy, "_COMPATIBILITY_COUNTS", {})
    monkeypatch.setattr(invocation_policy._compatibility_log, "log",
                        lambda _level, message, *args: messages.append(message % args))
    calls: list[str] = []
    invocation_contexts: list[dict[str, object] | None] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            from adaos.sdk.access import invocation

            calls.append(f"{skill_name}:{tool_name}")
            invocation_contexts.append(invocation())
            return {"count": len(calls), "payload": payload}

    async def _allow_action(**_kwargs):
        return {"risk_class": "local_write", "approval_required": False}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _allow_action)
    monkeypatch.setattr(tool_bridge_module, "_should_autosync_workspace_runtime", lambda **_kwargs: False)
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    body = tool_bridge_module.ToolCall(
        tool="notebook_skill:save_note",
        arguments={"side_effect_class": "local_write", "note_id": "note-1", "content": "a"},
        idempotency_key="idem-1",
        request_id="req-1",
    )
    first_response = Response()
    second_response = Response()

    first = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), first_response, ctx=_fake_ctx()))
    second = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), second_response, ctx=_fake_ctx()))

    assert calls == ["run_sync", "notebook_skill:save_note"]
    assert first == second
    assert second_response.headers["x-adaos-idempotency-replay"] == "1"
    assert first["result"]["payload"]["_meta"]["idempotency_key"] == "idem-1"
    assert first["result"]["payload"]["_meta"]["request_id"] == "req-1"
    assert invocation_contexts == [
        {
            "request_id": "req-1",
            "idempotency_key": "idem-1",
            "webspace_id": "desktop",
        }
    ]
    legacy = invocation_policy.tool_compatibility_snapshot()
    assert legacy["scope"] == "runtime_process"
    assert legacy["counts"] == [
        {"route": "ambient", "stage": "dispatch_ready", "effect": "may_mutate", "count": 1},
        {"route": "ambient", "stage": "entered", "effect": "unknown", "count": 2},
        {"route": "ambient", "stage": "local_result", "effect": "may_mutate", "count": 1},
        {"route": "ambient", "stage": "transport_replay", "effect": "unknown", "count": 1},
    ]
    assert len(messages) == 5
    assert all(value not in repr((legacy, messages)) for value in ("idem-1", "req-1", "note-1", "save_note"))


def test_call_tool_rejects_reused_idempotency_key_with_different_payload(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _allow_action(**_kwargs):
        return {"risk_class": "local_write", "approval_required": False}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _allow_action)
    monkeypatch.setattr(tool_bridge_module, "_should_autosync_workspace_runtime", lambda **_kwargs: False)
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="notebook_skill:save_note",
                arguments={"side_effect_class": "local_write", "note_id": "note-1", "content": "a"},
                idempotency_key="idem-conflict",
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(
                    tool="notebook_skill:save_note",
                    arguments={"side_effect_class": "local_write", "note_id": "note-1", "content": "b"},
                    idempotency_key="idem-conflict",
                ),
                SimpleNamespace(headers={}),
                Response(),
                ctx=_fake_ctx(),
            )
        )

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["error"] == "tool_call_idempotency_conflict"
    assert excinfo.value.detail["retryable"] is False
    assert calls == ["notebook_skill:save_note"]


def test_tool_idempotency_separates_verified_callers_even_with_spoofed_argument_identity(monkeypatch):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import current_caller

    calls = []
    async def execute(*_args, **_kwargs):
        caller = current_caller()
        calls.append(caller.ref())
        if caller.kind == "session":
            raise HTTPException(status_code=403, detail="reader cannot mutate")
        return {"private_result": caller.ref()}

    monkeypatch.setattr(tool_bridge_module, "_call_tool_impl", execute)
    body = tool_bridge_module.ToolCall(tool="sample:save", idempotency_key="same-request",
        arguments={"actor": {"id": "owner", "role": "owner"}, "_meta": {"caller": "user:owner"}})
    def request(actor):
        return SimpleNamespace(headers={}, state=SimpleNamespace(adaos_verified_caller=actor))

    for actor in (SubjectRef("user", "owner"), SubjectRef("session", "reader-1"), SubjectRef("session", "reader-2")):
        for replay in (False, True):
            response = Response()
            if actor.kind == "session":
                with pytest.raises(HTTPException) as error:
                    asyncio.run(tool_bridge_module.call_tool(body, request(actor), response, ctx=_fake_ctx()))
                assert error.value.status_code == 403
            else:
                result = asyncio.run(tool_bridge_module.call_tool(body, request(actor), response, ctx=_fake_ctx()))
                assert result == {"private_result": "user:owner"}
                assert bool(response.headers.get("X-AdaOS-Idempotency-Replay")) == replay
    assert calls == ["user:owner", "session:reader-1", "session:reader-2"]


def test_tool_idempotency_does_not_coalesce_concurrent_distinct_callers(monkeypatch):
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import current_caller

    async def check():
        entered = []
        both_entered = asyncio.Event()
        async def execute(*_args, **_kwargs):
            identity = current_caller().ref()
            entered.append(identity)
            if len(entered) == 2:
                both_entered.set()
            await asyncio.wait_for(both_entered.wait(), timeout=2)
            return {"caller": identity}
        monkeypatch.setattr(tool_bridge_module, "_call_tool_impl", execute)
        body = tool_bridge_module.ToolCall(tool="sample:list", idempotency_key="same-inflight")
        requests = [SimpleNamespace(headers={}, state=SimpleNamespace(adaos_verified_caller=SubjectRef("session", name)))
                    for name in ("a", "b")]
        results = await asyncio.gather(*(tool_bridge_module.call_tool(body, request, Response(), ctx=_fake_ctx()) for request in requests))
        assert results == [{"caller": "session:a"}, {"caller": "session:b"}]
    asyncio.run(check())


def test_call_tool_replays_idempotent_http_errors_with_replay_header(monkeypatch) -> None:
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)

    body = tool_bridge_module.ToolCall(
        tool="bad",
        arguments={},
        idempotency_key="idem-http-error",
        request_id="req-http-error",
    )

    with pytest.raises(HTTPException) as first_exc:
        asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=_fake_ctx()))
    with pytest.raises(HTTPException) as second_exc:
        asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=_fake_ctx()))

    assert first_exc.value.status_code == 400
    assert first_exc.value.headers["X-AdaOS-Idempotency-Key"] == "idem-http-error"
    assert second_exc.value.status_code == 400
    assert second_exc.value.headers["X-AdaOS-Idempotency-Replay"] == "1"
    assert second_exc.value.detail == first_exc.value.detail


def test_call_tool_prepares_workspace_runtime_before_single_mutation(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            calls.append("run")
            return {"ok": True}

    def _prepare(*_args, **_kwargs) -> bool:
        calls.append("prepare")
        return True

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_workspace_skill_source_exists", lambda *_args: True)
    monkeypatch.setattr(tool_bridge_module, "_runtime_ready", lambda *_args: False)
    monkeypatch.setattr(tool_bridge_module, "_repair_workspace_runtime", _prepare)
    monkeypatch.setattr(tool_bridge_module, "_should_autosync_workspace_runtime", lambda **_kwargs: False)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="notes_skill:save_note",
                arguments={"side_effect_class": "local_write", "note_id": "note-1"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls == ["prepare", "run"]


@pytest.mark.parametrize(("failure", "error_code"), [
    ("write", "tool_execution_failed_no_retry"),
    ("channel", "application_runtime_inactive"),
    ("existing_file", "tool_target_exists"),
])
def test_call_tool_does_not_repeat_or_proxy_failed_mutation(monkeypatch, failure, error_code) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            calls.append("run")
            if failure == "channel":
                from adaos.services.applications.runtime_channel import RuntimeChannelConflict
                raise RuntimeChannelConflict("Application runtime is inactive")
            if failure == "existing_file":
                raise FileExistsError("Target name already exists")
            raise RuntimeError("write failed")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_workspace_skill_source_exists", lambda *_args: False)
    monkeypatch.setattr(
        tool_bridge_module,
        "get_directory",
        lambda: (_ for _ in ()).throw(AssertionError("failed mutation must not be proxied")),
    )
    ctx = _fake_ctx()
    ctx.config = SimpleNamespace(role="hub", node_id="hub-1", token="hub-token")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(
                    tool="notes_skill:save_note",
                    arguments={"side_effect_class": "local_write", "note_id": "note-1"},
                ),
                SimpleNamespace(headers={}),
                Response(),
                ctx=ctx,
            )
        )

    assert excinfo.value.status_code == 409
    assert excinfo.value.detail["error"] == error_code
    assert excinfo.value.detail["retryable"] is False
    assert calls == ["run"]


def test_call_tool_does_not_proxy_domain_failure_from_ready_read_runtime(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            calls.append("run")
            raise KeyError("missing-experiment")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(
        tool_bridge_module,
        "_declared_tool_contract",
        lambda *_args, **_kwargs: {"side_effects": "read_only"},
    )
    monkeypatch.setattr(tool_bridge_module, "_runtime_ready", lambda *_args: True)
    monkeypatch.setattr(
        tool_bridge_module,
        "get_directory",
        lambda: (_ for _ in ()).throw(AssertionError("resolved local read failure must not be proxied")),
    )
    ctx = _fake_ctx()
    ctx.config = SimpleNamespace(role="hub", node_id="hub-1", token="hub-token")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(
                    tool="research_manager_skill:get_experiment",
                    arguments={"experiment_id": "missing-experiment"},
                    intent="read",
                ),
                SimpleNamespace(headers={}),
                Response(),
                ctx=ctx,
            )
        )

    assert excinfo.value.status_code == 404
    assert excinfo.value.detail["error"] == "tool_domain_value_not_found"
    assert excinfo.value.detail["retryable"] is False
    assert calls == ["run"]


def test_builder_chat_is_dispatched_to_builder_skill_owner(monkeypatch) -> None:
    calls: list[dict[str, object]] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name, tool_name, payload, timeout=None):
            calls.append(
                {
                    "skill": skill_name,
                    "tool": tool_name,
                    "payload": payload,
                    "timeout": timeout,
                }
            )
            return {"ok": True, "status": "automation_queued"}

    async def _allow_action(**_kwargs):
        return None

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _allow_action)
    monkeypatch.setattr(tool_bridge_module, "_should_autosync_workspace_runtime", lambda **_kwargs: False)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="builder_skill:chat",
                arguments={"text": "Add a favorites filter", "webspace_id": "prompt-dev"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert calls[0]["skill"] == "builder_skill"
    assert calls[0]["tool"] == "chat"
    assert calls[0]["payload"]["text"] == "Add a favorites filter"
    assert result["result"]["status"] == "automation_queued"


def test_call_tool_blocks_high_risk_runtime_action_without_approval(monkeypatch) -> None:
    published = _patch_runtime_approval_pending_actions(monkeypatch)

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("high-risk tool must be blocked before execution")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(
                    tool="files_skill:delete_file",
                    arguments={"path": "C:/private/report.txt", "side_effect_class": "filesystem"},
                ),
                SimpleNamespace(headers={}),
                Response(),
                ctx=_fake_ctx(),
            )
        )

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error"] == "action_approval_required"
    assert excinfo.value.detail["action_risk"]["risk_class"] == "filesystem"
    assert excinfo.value.detail["pending_action_id"] == published[0]["action_id"]
    assert published[0]["kind"] == "runtime.action_approval"
    assert published[0]["allowed_actions"] == ["approve", "refuse", "postpone"]
    assert published[0]["domain_ref"]["tool"] == "files_skill:delete_file"


def test_declared_local_write_does_not_treat_stored_url_as_network(tmp_path) -> None:
    manifest_path = tmp_path / "resolved.manifest.json"
    manifest_path.write_text(
        json.dumps({"tools": {"add_recipe": {"side_effects": "local_write"}}}),
        encoding="utf-8",
    )

    class _Manager:
        def dev_runtime_status(self, _name: str) -> dict[str, object]:
            return {"resolved_manifest": str(manifest_path)}

    declared = tool_bridge_module._declared_tool_side_effects(
        _Manager(),
        skill_name="recipe_skill",
        public_tool="add_recipe",
        dev=True,
    )
    body = tool_bridge_module.ToolCall(
        tool="recipe_skill:add_recipe",
        dev=True,
        arguments={"image": "https://example.test/pudding.jpg", "title": "Pudding"},
    )
    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="recipe_skill",
        public_tool="add_recipe",
        payload=dict(body.arguments or {}),
        forced_side_effect_class=declared,
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_declared_runtime_write_does_not_treat_skill_name_as_cross_node() -> None:
    body = tool_bridge_module.ToolCall(
        tool="subnet_env:refresh_snapshot",
        arguments={"webspace_id": "desktop"},
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="subnet_env",
        public_tool="refresh_snapshot",
        payload=dict(body.arguments or {}),
        forced_side_effect_class="runtime_write",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False
    assert {reason["risk_class"] for reason in risk["reasons"]} == {"local_write"}


def test_declared_external_write_requires_network_approval_without_keyword_hints() -> None:
    body = tool_bridge_module.ToolCall(
        tool="publisher_skill:publish",
        arguments={"entry_id": "entry-1"},
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="publisher_skill",
        public_tool="publish",
        payload=dict(body.arguments or {}),
        forced_side_effect_class="external_write",
    )

    assert risk["risk_class"] == "network"
    assert risk["approval_required"] is True
    assert {reason["risk_class"] for reason in risk["reasons"]} == {"network"}


def test_webspace_runtime_resolution_uses_registered_kind(monkeypatch) -> None:
    from adaos.services.workspaces import index as workspace_index

    monkeypatch.setattr(
        workspace_index,
        "get_workspace",
        lambda webspace_id: SimpleNamespace(is_dev=webspace_id == "dev2-dev"),
    )

    assert tool_bridge_module._webspace_uses_dev_runtime({"webspace_id": "dev2-dev"}) is True
    assert tool_bridge_module._webspace_uses_dev_runtime({"webspace_id": "desktop"}) is False
    assert tool_bridge_module._webspace_uses_dev_runtime(
        {"webspace_id": "desktop", "_meta": {"current_scenario": "builder"}}
    ) is False


def test_webspace_runtime_resolution_uses_http_context(monkeypatch) -> None:
    from adaos.services.workspaces import index as workspace_index

    requested: list[str] = []

    def _get_workspace(webspace_id: str):
        requested.append(webspace_id)
        return SimpleNamespace(is_dev=webspace_id == "builder-sdk-control-dev")

    monkeypatch.setattr(workspace_index, "get_workspace", _get_workspace)

    assert tool_bridge_module._webspace_uses_dev_runtime(
        {"webspace_id": "desktop"},
        {"webspace_id": "builder-sdk-control-dev"},
    ) is True
    assert requested == ["builder-sdk-control-dev"]


def test_call_tool_infers_dev_runtime_from_registered_webspace(monkeypatch) -> None:
    calls: list[str] = []
    owner_thread_id = threading.get_ident()
    preflight_thread_ids: list[int] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def dev_runtime_status(self, _name: str) -> dict[str, object]:
            preflight_thread_ids.append(threading.get_ident())
            raise RuntimeError("metadata is optional for this legacy test skill")

        def run_dev_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout=None):
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("registered DEV webspace must not use the installed runtime")

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    def _webspace_uses_dev_runtime(_payload, _context=None) -> bool:
        preflight_thread_ids.append(threading.get_ident())
        return True

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", _webspace_uses_dev_runtime)
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="recipe_skill:list_recipes",
                arguments={"webspace_id": "dev2-dev"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls == ["recipe_skill:list_recipes"]
    # The authoritative DEV classification is carried into the implementation
    # instead of reopening the workspace catalog for the same request.
    assert len(preflight_thread_ids) == 3
    assert all(thread_id != owner_thread_id for thread_id in preflight_thread_ids)


def test_call_tool_infers_dev_runtime_from_http_context(monkeypatch) -> None:
    calls: list[tuple[str, str, dict[str, object]]] = []
    trial_selections: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def dev_runtime_status(self, _name: str) -> dict[str, object]:
            return {"ready": True}

        def run_dev_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout=None):
            calls.append((skill_name, tool_name, payload))
            return {"ok": True}

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("registered DEV webspace must not use the installed runtime")

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(
        tool_bridge_module,
        "_webspace_uses_dev_runtime",
        lambda payload: payload.get("webspace_id") == "builder-sdk-control-dev",
    )
    from adaos.services.applications import runtime_selection

    monkeypatch.setattr(
        runtime_selection,
        "selected_trial",
        lambda _ctx, webspace_id, *_args: trial_selections.append(webspace_id),
    )
    monkeypatch.setattr(tool_bridge_module, "_maybe_sync_dev_runtime", lambda *_args: None)
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="builder_sdk_control_skill:list_projects",
                arguments={},
                context={"webspace_id": "builder-sdk-control-dev"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls[0][:2] == ("builder_sdk_control_skill", "list_projects")
    assert calls[0][2]["_meta"]["webspace_id"] == "builder-sdk-control-dev"
    assert trial_selections == []


def test_exact_application_authority_uses_direct_trial_resolution(
    monkeypatch,
) -> None:
    from adaos.services.applications import runtime_selection

    monkeypatch.setattr(
        runtime_selection,
        "selected_trial",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("exact Application authority must bypass selected_trial")
        ),
    )
    exact_calls = []
    monkeypatch.setattr(
        runtime_selection,
        "selected_trial_exact",
        lambda *args: exact_calls.append(args) or None,
    )
    monkeypatch.setattr(
        tool_bridge_module,
        "_webspace_uses_dev_runtime",
        lambda *_args, **_kwargs: False,
    )

    async def fake_impl(*_args, **_kwargs):
        return {"ok": True}

    monkeypatch.setattr(tool_bridge_module, "_call_tool_impl", fake_impl)

    result = asyncio.run(
        tool_bridge_module._call_tool_with_identity(
            tool_bridge_module.ToolCall(
                tool="browsers_skill:get_device_settings",
                arguments={"webspace_id": "desktop"},
                context={
                    "webspace_id": "desktop",
                    "application_id": "web_desktop",
                    "application_release_digest": "sha256:" + "a" * 64,
                },
            ),
            SimpleNamespace(headers={}, state=SimpleNamespace()),
            Response(),
            _fake_ctx(),
        )
    )

    assert result == {"ok": True}
    assert exact_calls and exact_calls[0][1:] == (
        "desktop",
        "web_desktop",
        "sha256:" + "a" * 64,
        "skill",
        "browsers_skill",
        True,
    )


@pytest.mark.parametrize("provider_effects", ("none", "external_write", "missing"))
def test_shared_provider_rebinds_executor_and_rechecks_contract(monkeypatch, provider_effects):
    ctx = _fake_ctx()
    calls = []
    contracts = []
    authorization = []

    class Manager:
        def __init__(self, name):
            self.name, self.ctx = name, ctx

        def run_tool(self, *_args, **_kwargs):
            assert self.name == "provider", "never execute the stale Workspace package"
            calls.append(self.name)
            return {"ok": True}

    workspace, provider = Manager("workspace"), Manager("provider")
    trial = SimpleNamespace(release_digest="sha256:" + "b" * 64,
        identity=lambda _skill: {"release_digest": "sha256:" + "b" * 64, "package_digest": "exact-package"})

    async def manager(_ctx):
        return workspace

    async def exact(*args):
        assert args[1:4] == ("desktop", "provider_app", trial.release_digest)
        return None if provider_effects == "missing" else trial

    async def ready(runtime, skill):
        assert runtime is trial and skill == "shared_skill"
        return provider

    async def authorize(**kwargs):
        authorization.append(kwargs["manager"].name)
        return kwargs["body"], {"context": {
            "application_id": "provider_app", "release_digest": trial.release_digest,
            "runtime_root_ref": "trial:provider", "package_digest": "exact-package",
        }}

    async def scope(*_args, **kwargs):
        assert kwargs["resolved_manager"] is provider

    async def gate(**_kwargs):
        return {"risk_class": "none", "approval_required": False}

    def contract(manager, **_kwargs):
        contracts.append(manager.name)
        return {"side_effects": provider_effects if manager is provider else "none"}

    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda *_args: False)
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "_skill_manager_for_context", manager)
    monkeypatch.setattr(tool_bridge_module, "_selected_trial_exact_singleflight", exact)
    monkeypatch.setattr(tool_bridge_module, "_ready_trial_manager_singleflight", ready)
    monkeypatch.setattr(tool_bridge_module, "_authorize_application_tool_call", authorize)
    monkeypatch.setattr(tool_bridge_module, "_authorize_scoped_tool_call", scope)
    monkeypatch.setattr(tool_bridge_module, "_declared_tool_contract", contract)
    monkeypatch.setattr(tool_bridge_module, "_runtime_contract_diagnostics", lambda *_args, **_kw: {})
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", gate)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda *_args: "trace-shared")
    body = tool_bridge_module.ToolCall(tool="shared_skill:get_status", intent="read",
        arguments={"webspace_id": "desktop"}, context={"application_id": "embedding_app"})
    invoke = lambda: asyncio.run(tool_bridge_module._call_tool_impl(body,
        SimpleNamespace(headers={}), Response(), ctx))
    if provider_effects == "none":
        assert invoke()["ok"] is True
        assert calls == ["provider"]
        assert authorization == ["workspace", "provider"]
        assert contracts == ["workspace", "provider"]
    else:
        with pytest.raises(HTTPException) as error:
            invoke()
        assert error.value.detail["error"] == ("trial_runtime_unavailable" if provider_effects == "missing" else "tool_intent_mismatch")
        assert not calls


@pytest.mark.parametrize("case", ["read", "write", "undeclared", "unshared", "scope_denied", "application_denied",
                                  "changed", "provider_missing", "package_changed"])
def test_hosted_shared_trial_uses_its_own_effects_from_first_admission(monkeypatch, tmp_path, case):
    ctx = _fake_ctx()
    ctx.paths = SimpleNamespace(state_dir=lambda: tmp_path)
    executed, scoped, authorized = [], [], []
    host_release, provider_release, package = "sha256:host", "sha256:provider", "sha256:package"
    address = ("provider_app", provider_release, package)
    runtime = SimpleNamespace(release_digest=provider_release,
        identity=lambda _: {"release_digest": provider_release, "package_digest": "other" if case == "package_changed" else package})
    workspace = SimpleNamespace(ctx=ctx)
    provider = SimpleNamespace(ctx=ctx, run_tool=lambda *_, **__: executed.append("provider") or {"ok": True})

    async def exact(_ctx, room, app, digest, kind, skill, classified):
        assert (room, kind, skill, classified) == ("desktop", "skill", "shared_skill", True)
        if app == "embedding_app":
            assert digest == host_release
            return None
        assert (app, digest) == address[:2]
        return None if case == "provider_missing" else runtime

    async def scope(body, _ctx, trial, *, resolved_manager):
        assert trial is runtime and resolved_manager is provider
        scoped.append("provider")
        if case == "scope_denied":
            raise HTTPException(403, detail="scoped_permission_denied")

    async def admission(**args):
        assert args["manager"] is provider and args["declared_side_effects"] == "read_only"
        authorized.append("provider")
        if case == "application_denied":
            raise HTTPException(403, detail="application_permission_denied")
        return args["body"], {"context": {
            "application_id": "provider_app", "release_digest": provider_release, "webspace_id": "desktop",
            "runtime_root_ref": "trial:provider", "package_digest": "replaced" if case == "changed" else package,
        }}

    def contract(manager, **_kwargs):
        if manager is workspace:
            return {"side_effects": "local_write"}
        return {"side_effects": {"write": "external_write", "undeclared": ""}.get(case, "read_only")}

    async def ready(*_args):
        return provider

    async def manager(_ctx):
        return workspace

    async def gate(**args):
        assert args["forced_side_effect_class"] == "read_only"
        return {"risk_class": "none", "approval_required": False}

    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda *_args: False)
    monkeypatch.setattr(tool_bridge_module, "_skill_manager_for_context", manager)
    monkeypatch.setattr(tool_bridge_module, "_shared_skill_trial_address", lambda *_: address)
    monkeypatch.setattr(tool_bridge_module, "_selected_trial_exact_singleflight", exact)
    monkeypatch.setattr(tool_bridge_module, "_ready_trial_manager_singleflight", ready)
    monkeypatch.setattr(tool_bridge_module, "_declared_skill_webui_owner",
                        lambda *_, **__: "node" if case == "unshared" else "shared")
    monkeypatch.setattr(tool_bridge_module, "_authorize_scoped_tool_call", scope)
    monkeypatch.setattr(tool_bridge_module, "_authorize_application_tool_call", admission)
    monkeypatch.setattr(tool_bridge_module, "_declared_tool_contract", contract)
    monkeypatch.setattr(tool_bridge_module, "_runtime_contract_diagnostics", lambda *_, **__: {})
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", gate)
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    body = tool_bridge_module.ToolCall(tool="shared_skill:get_status", intent="read",
        arguments={"webspace_id": "desktop"}, context={"webspace_id": "desktop", "scenario_id": "host",
        "application_id": "embedding_app", "application_release_digest": host_release})
    response = Response()
    call = tool_bridge_module._call_tool_with_identity(body, SimpleNamespace(headers={}, state=SimpleNamespace()), response, ctx)
    if case == "read":
        assert asyncio.run(call)["ok"]
        assert executed == scoped == authorized == ["provider"]
        assert response.headers["X-AdaOS-Package-Digest"] == package
    else:
        with pytest.raises(HTTPException) as error:
            asyncio.run(call)
        if case in {"write", "undeclared"}:
            assert error.value.detail["error"] == "tool_intent_mismatch"
        elif case in {"scope_denied", "application_denied"}:
            assert error.value.status_code == 403
        else:
            assert error.value.detail["error"] == "trial_runtime_unavailable"
        assert not executed


@pytest.mark.parametrize("case", ["selected", "compat_host", "owned", "node_skill", "other_room",
                                  "stale_host", "unknown_host", "replaced_host", "ambiguous", "stable_provider"])
def test_shared_provider_discovery_preserves_host_membership_and_room(monkeypatch, tmp_path, case):
    from adaos.services.applications import access_management, runtime
    from adaos.services.applications.access import ApplicationAccessError
    from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable

    def host_selection(room, app):
        assert (room, app) == ("desktop", "host")
        if case in {"compat_host", "unknown_host"}:
            raise FileNotFoundError(app)
        return SimpleNamespace(release_digest="current" if case == "stale_host" else "host-release")

    def installation(_app):
        if case == "unknown_host":
            raise FileNotFoundError(_app)
        return SimpleNamespace(status="active", installed_release_digest="host-release")

    def resolve(*, skill_name, webspace_id):
        assert skill_name == "shared_skill" and webspace_id == "desktop"
        assert case not in {"owned", "node_skill", "unknown_host"}, "do not resolve an alternate provider"
        if case == "ambiguous":
            raise ApplicationAccessError("ambiguous Application")
        provider_id = "host" if case == "replaced_host" else "provider"
        picked = {"application_id": provider_id, "release_digest": "release",
                  "runtime_root_ref": "workspace" if case == "stable_provider" else "trial:candidate",
                  "webspace_id": "other" if case == "other_room" else "desktop"}
        component = SimpleNamespace(kind="skill", artifact_id=skill_name, digest="package")
        release = SimpleNamespace(project_release=SimpleNamespace(components=[component]))
        return {"runtime_selection": picked, "application_id": provider_id, "release_digest": "release", "release": release}

    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    store = SimpleNamespace(get_runtime_selection=host_selection, get_installation=installation,
                            release_component_keys=lambda *_: [("skill", "shared_skill")] if case == "owned" else [])
    monkeypatch.setattr(runtime, "get_application_service", lambda _: None)
    monkeypatch.setattr(access_management, "ApplicationAccessManagementService",
                        lambda _: SimpleNamespace(store=store, resolve_runtime_context=resolve))
    monkeypatch.setattr(tool_bridge_module, "_declared_skill_webui_owner",
                        lambda *_, **__: "node" if case == "node_skill" else "shared")
    args = ctx, object(), "desktop", "host", "host-release", "shared_skill"
    if case in {"ambiguous", "stale_host", "other_room", "replaced_host"}:
        with pytest.raises(TrialRuntimeUnavailable):
            tool_bridge_module._shared_skill_trial_address(*args)
    else:
        expected = ("provider", "release", "package") if case in {"selected", "compat_host"} else None
        assert tool_bridge_module._shared_skill_trial_address(*args) == expected


def test_exact_stable_application_authority_does_not_inherit_selected_trial_unavailability(
    monkeypatch,
) -> None:
    observed: list[str] = []

    async def allow(*_args, **_kwargs):
        return None

    async def execute(*_args, **_kwargs):
        return {"ok": True, "result": {"source": "stable_application"}}

    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda *_args: False)
    monkeypatch.setattr(
        tool_bridge_module,
        "_reject_unavailable_trial_execution",
        lambda *_args: observed.append("rejected"),
    )
    monkeypatch.setattr(tool_bridge_module, "_authorize_scoped_tool_call", allow)
    monkeypatch.setattr(tool_bridge_module, "_call_tool_impl", execute)

    body = tool_bridge_module.ToolCall(
        tool="builder_sdk_control_skill:get_workbench",
        context={
            "webspace_id": "desktop",
            "application_id": "adaos_builder",
            "application_release_digest": "sha256:" + "a" * 64,
        },
    )
    result = asyncio.run(
        tool_bridge_module._call_tool_with_identity(
            body,
            SimpleNamespace(state=SimpleNamespace()),
            Response(),
            _fake_ctx(),
        )
    )

    assert result["result"]["source"] == "stable_application"
    assert observed == []


def test_exact_application_authority_collapses_concurrent_first_paint(monkeypatch) -> None:
    from adaos.services.applications import runtime_selection

    calls: list[tuple] = []

    def resolve(*args):
        calls.append(args)
        # Keep the first worker alive long enough for the second request to
        # observe and join the same in-flight authority lookup.
        time.sleep(0.03)
        return f"runtime-{len(calls)}"

    monkeypatch.setattr(runtime_selection, "selected_trial_exact", resolve)
    ctx = _fake_ctx()

    async def run():
        values = await asyncio.gather(
            tool_bridge_module._selected_trial_exact_singleflight(
                ctx, "desktop", "web_desktop", "sha256:test", "skill", "management", True
            ),
            tool_bridge_module._selected_trial_exact_singleflight(
                ctx, "desktop", "web_desktop", "sha256:test", "skill", "management", True
            ),
        )
        current = await tool_bridge_module._selected_trial_exact_singleflight(
            ctx, "desktop", "web_desktop", "sha256:test", "skill", "management", True
        )
        return values, current

    values, current = asyncio.run(run())

    assert values == ["runtime-1", "runtime-1"]
    assert current == "runtime-2"
    assert len(calls) == 2


def test_exact_trial_manager_cache_is_release_and_package_scoped() -> None:
    calls: list[tuple[str, str]] = []

    class Runtime:
        root = "shared-runtime-root"

        def __init__(self, release: str, package: str) -> None:
            self.release = release
            self.package = package

        def identity(self, _skill: str) -> dict[str, str]:
            return {
                "release_digest": self.release,
                "package_digest": self.package,
            }

        def ready_manager(self, _skill: str) -> object:
            calls.append((self.release, self.package))
            return object()

    async def run():
        first_runtime = Runtime("sha256:release-one", "sha256:package-one")
        next_release = Runtime("sha256:release-two", "sha256:package-two")
        changed_package = Runtime("sha256:release-two", "sha256:package-three")
        first = await tool_bridge_module._ready_trial_manager_singleflight(
            first_runtime, "example_skill"
        )
        repeated = await tool_bridge_module._ready_trial_manager_singleflight(
            first_runtime, "example_skill"
        )
        second = await tool_bridge_module._ready_trial_manager_singleflight(
            next_release, "example_skill"
        )
        third = await tool_bridge_module._ready_trial_manager_singleflight(
            changed_package, "example_skill"
        )
        return first, repeated, second, third

    first, repeated, second, third = asyncio.run(run())

    assert repeated is first
    assert second is not first
    assert third is not second
    assert calls == [
        ("sha256:release-one", "sha256:package-one"),
        ("sha256:release-two", "sha256:package-two"),
        ("sha256:release-two", "sha256:package-three"),
    ]


def test_call_tool_syncs_dev_runtime_before_read_contract_preflight(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    owner_thread_id = threading.get_ident()
    worker_thread_ids: list[int] = []
    dev_skill = tmp_path / "dev" / "research_orchestrator_skill"
    dev_skill.mkdir(parents=True)
    (dev_skill / "skill.yaml").write_text(
        "name: research_orchestrator_skill\nversion: 0.2.5\n",
        encoding="utf-8",
    )
    manifest_path = tmp_path / "runtime" / "resolved.manifest.json"
    manifest_path.parent.mkdir(parents=True)
    manifest_path.write_text(
        json.dumps({"tools": {"list_directions": {}}, "version": "0.2.5"}),
        encoding="utf-8",
    )

    class _Paths:
        def dev_skills_dir(self):
            return tmp_path / "dev"

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=_Paths(),
        caps=None,
        settings=None,
        bus=None,
    )

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def dev_runtime_status(self, _name: str) -> dict[str, object]:
            return {
                "version": "0.2.5",
                "active_slot": "A",
                "ready": True,
                "resolved_manifest": str(manifest_path),
            }

        def runtime_update(
            self,
            name: str,
            *,
            space: str = "workspace",
            notify_unchanged: bool = True,
        ) -> dict[str, object]:
            worker_thread_ids.append(threading.get_ident())
            calls.append(f"update:{name}:{space}:{notify_unchanged}")
            manifest_path.write_text(
                json.dumps(
                    {
                        "version": "0.2.5",
                        "tools": {"list_directions": {"side_effects": "none"}},
                    }
                ),
                encoding="utf-8",
            )
            return {
                "ok": True,
                "changed": True,
                "version": "0.2.5",
                "slot": "A",
                "files": ["skill.yaml"],
                "tools_added": ["list_directions"],
            }

        def run_dev_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout=None):
            calls.append(f"run:{skill_name}:{tool_name}")
            return {"ok": True, "items": [], "payload": payload}

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda _payload: True)

    body = tool_bridge_module.ToolCall(
        tool="research_orchestrator_skill:list_directions",
        arguments={"webspace_id": "desktop-dev"},
        intent="read",
    )
    first = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=ctx))
    second = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=ctx))

    assert first["ok"] is True
    assert second["ok"] is True
    assert calls.count("update:research_orchestrator_skill:dev:False") == 1
    assert calls.count("run:research_orchestrator_skill:list_directions") == 2
    assert worker_thread_ids and all(thread_id != owner_thread_id for thread_id in worker_thread_ids)


def test_application_owner_contract_resolution_does_not_block_event_loop(tmp_path, monkeypatch):
    import threading
    from adaos.services.applications.access_management import ApplicationAccessManagementService

    loop_thread = threading.get_ident()
    observed_threads = []
    def owner(*args, **kwargs):
        observed_threads.append(threading.get_ident())
        return "application"
    monkeypatch.setattr(tool_bridge_module, "_declared_skill_webui_owner", owner)
    monkeypatch.setattr(ApplicationAccessManagementService, "resolve_runtime_context", lambda *a, **kw: None)
    body = tool_bridge_module.ToolCall(tool="owner_probe:read", context={"application_id": "owner_probe"})
    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(tool_bridge_module._authorize_application_tool_call(
            body=body, request=SimpleNamespace(headers={}),
            ctx=SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)),
            skill_name="owner_probe", public_tool="read", manager=object(),
            declared_side_effects="none", component_capabilities=("workspace.read",),
            application_contract={"permission": "workspace.read"},
        ))
    assert excinfo.value.status_code == 403
    assert observed_threads and all(thread != loop_thread for thread in observed_threads)


def test_dev_application_context_is_derived_from_unique_project_ownership(
    tmp_path,
) -> None:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.application import clear_application
    from adaos.services.policy.caller import verified_caller

    projects = tmp_path / "projects"
    skills = tmp_path / "skills"
    (projects / "mail_client").mkdir(parents=True)
    (skills / "mail_provider").mkdir(parents=True)
    (projects / "mail_client" / "project.yaml").write_text(
        """
id: mail_client
components:
  owned:
    - ref: scenario:mail_client
    - ref: skill:mail_provider
permission_profile:
  schema: adaos.application.permission_profile.v1
  required:
    - id: workspace.read
      purpose: Read application records.
    - id: providers.google.gmail
      purpose: Use the connected Gmail account.
  optional: []
  external_providers:
    - id: google.gmail
      account_id: google.gmail
      purpose: Read mail requested by the user.
      required: true
      destination: gmail.googleapis.com
      account_modes: [delegated_user]
      scopes: [https://www.googleapis.com/auth/gmail.modify]
""".lstrip(),
        encoding="utf-8",
    )
    (skills / "mail_provider" / "skill.yaml").write_text(
        """
name: mail_provider
version: 0.1.0
capabilities:
  - workspace.read
  - providers.google.gmail
""".lstrip(),
        encoding="utf-8",
    )

    class _Paths:
        def dev_projects_dir(self):
            return projects

        def dev_skills_dir(self):
            return skills

    body = tool_bridge_module.ToolCall(
        tool="mail_provider:list_messages",
        arguments={"webspace_id": "desktop-dev"},
        dev=True,
    )
    ctx = SimpleNamespace(paths=_Paths())
    actor = SubjectRef("user", "owner")
    clear_application()
    try:
        with verified_caller(actor):
            updated, access = asyncio.run(
                tool_bridge_module._authorize_application_tool_call(
                    body=body,
                    request=SimpleNamespace(headers={}),
                    ctx=ctx,
                    skill_name="mail_provider",
                    public_tool="list_messages",
                    manager=object(),
                    declared_side_effects="none",
                    component_capabilities=(
                        "workspace.read",
                        "providers.google.gmail",
                    ),
                    application_contract={
                        "permission": "providers.google.gmail",
                        "capability": "providers.google.gmail",
                    },
                )
            )
        assert access is not None
        verified = access["context"]
        assert verified["application_id"] == "mail_client"
        assert verified["runtime_source"] == "dev"
        assert verified["subject_ref"] == "user:owner"
        assert verified["release_digest"].startswith("sha256:")
        assert verified["external_provider_declarations"] == [
            {
                "id": "google.gmail",
                "account_id": "google.gmail",
                "purpose": "Read mail requested by the user.",
                "required": True,
                "destination": "gmail.googleapis.com",
                "account_modes": ["delegated_user"],
                "scopes": ["https://www.googleapis.com/auth/gmail.modify"],
            }
        ]
        assert "decision" not in access
        assert updated.context["_verified_application_access"] == verified
    finally:
        clear_application()


def test_dev_application_context_uses_server_owned_webspace_project(
    tmp_path, monkeypatch
) -> None:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import verified_caller

    projects = tmp_path / "projects"
    skills = tmp_path / "skills"
    (projects / "mail_client").mkdir(parents=True)
    (skills / "mail_provider").mkdir(parents=True)
    (projects / "mail_client" / "project.yaml").write_text(
        """
id: mail_client
components:
  owned:
    - ref: scenario:mail_client
    - ref: skill:mail_provider
permission_profile:
  schema: adaos.application.permission_profile.v1
  required:
    - id: providers.google.gmail
      purpose: Use Gmail.
  optional: []
""".lstrip(),
        encoding="utf-8",
    )
    (skills / "mail_provider" / "skill.yaml").write_text(
        "name: mail_provider\ncapabilities: [providers.google.gmail]\n",
        encoding="utf-8",
    )

    class _Paths:
        def dev_projects_dir(self):
            return projects

        def dev_skills_dir(self):
            return skills

    monkeypatch.setattr(
        "adaos.services.workspaces.index.get_workspace",
        lambda _webspace_id: SimpleNamespace(
            is_dev=True,
            current_scenario_overlay="mail_client",
            home_scenario="web_desktop",
        ),
    )
    body = tool_bridge_module.ToolCall(
        tool="mail_provider:list_messages",
        arguments={"webspace_id": "desktop-dev"},
        context={"application_id": "caller-controlled-project"},
        dev=True,
    )
    with verified_caller(SubjectRef("user", "owner")):
        _, access = asyncio.run(
            tool_bridge_module._authorize_application_tool_call(
                body=body,
                request=SimpleNamespace(headers={}),
                ctx=SimpleNamespace(paths=_Paths()),
                skill_name="mail_provider",
                public_tool="list_messages",
                manager=object(),
                declared_side_effects="none",
                component_capabilities=("providers.google.gmail",),
                application_contract={
                    "permission": "providers.google.gmail",
                    "capability": "mail.read",
                },
            )
        )

    assert access is not None
    assert access["context"]["application_id"] == "mail_client"


def test_dev_application_context_recovers_from_stale_webspace_project(
    tmp_path, monkeypatch
) -> None:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import verified_caller

    projects = tmp_path / "projects"
    skills = tmp_path / "skills"
    (projects / "mail_client").mkdir(parents=True)
    (projects / "previous_app").mkdir(parents=True)
    (skills / "mail_provider").mkdir(parents=True)
    (projects / "mail_client" / "project.yaml").write_text(
        """
id: mail_client
components:
  owned:
    - ref: scenario:mail_client
    - ref: skill:mail_provider
permission_profile:
  schema: adaos.application.permission_profile.v1
  required:
    - id: providers.google.gmail
      purpose: Use Gmail.
  optional: []
""".lstrip(),
        encoding="utf-8",
    )
    (projects / "previous_app" / "project.yaml").write_text(
        """
id: previous_app
components:
  owned:
    - ref: scenario:previous_app
permission_profile:
  schema: adaos.application.permission_profile.v1
  required: []
  optional: []
""".lstrip(),
        encoding="utf-8",
    )
    (skills / "mail_provider" / "skill.yaml").write_text(
        "name: mail_provider\ncapabilities: [providers.google.gmail]\n",
        encoding="utf-8",
    )

    class _Paths:
        def dev_projects_dir(self):
            return projects

        def dev_skills_dir(self):
            return skills

    monkeypatch.setattr(
        "adaos.services.workspaces.index.get_workspace",
        lambda _webspace_id: SimpleNamespace(
            is_dev=True,
            current_scenario_overlay="previous_app",
            home_scenario="previous_app",
        ),
    )
    body = tool_bridge_module.ToolCall(
        tool="mail_provider:list_messages",
        arguments={"webspace_id": "desktop-dev"},
        dev=True,
    )
    with verified_caller(SubjectRef("user", "owner")):
        _, access = asyncio.run(
            tool_bridge_module._authorize_application_tool_call(
                body=body,
                request=SimpleNamespace(headers={}),
                ctx=SimpleNamespace(paths=_Paths()),
                skill_name="mail_provider",
                public_tool="list_messages",
                manager=object(),
                declared_side_effects="none",
                component_capabilities=("providers.google.gmail",),
                application_contract={
                    "permission": "providers.google.gmail",
                    "capability": "mail.read",
                },
            )
        )

    assert access is not None
    assert access["context"]["application_id"] == "mail_client"


def test_dev_application_context_authorizes_shared_project_dependency(
    tmp_path, monkeypatch
) -> None:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.application import clear_application
    from adaos.services.policy.caller import verified_caller

    projects = tmp_path / "projects"
    skills = tmp_path / "skills"
    (projects / "mail_manager").mkdir(parents=True)
    (skills / "gmail_provider").mkdir(parents=True)
    (projects / "mail_manager" / "project.yaml").write_text(
        """
id: mail_manager
components:
  owned:
    - ref: scenario:mail_manager
  dependencies:
    - ref: skill:gmail_provider
      version: ==1.0.0
      lifecycle: shared
      relations: [realizes, uses]
permission_profile:
  schema: adaos.application.permission_profile.v1
  required:
    - id: workspace.read
      purpose: Read provider results.
    - id: providers.google.gmail
      purpose: Use an explicitly attached Gmail account.
  optional: []
""".lstrip(),
        encoding="utf-8",
    )
    (skills / "gmail_provider" / "skill.yaml").write_text(
        "name: gmail_provider\nversion: 1.0.0\ncapabilities: [workspace.read, providers.google.gmail]\n",
        encoding="utf-8",
    )

    class _Paths:
        def dev_projects_dir(self):
            return projects

        def dev_skills_dir(self):
            return skills

    monkeypatch.setattr(
        "adaos.services.workspaces.index.get_workspace",
        lambda _webspace_id: SimpleNamespace(
            is_dev=True,
            current_scenario_overlay="mail_manager",
            home_scenario="web_desktop",
        ),
    )
    body = tool_bridge_module.ToolCall(
        tool="gmail_provider:list_messages",
        arguments={"webspace_id": "desktop-dev"},
        dev=True,
    )
    clear_application()
    try:
        with verified_caller(SubjectRef("user", "owner")):
            updated, access = asyncio.run(
                tool_bridge_module._authorize_application_tool_call(
                    body=body,
                    request=SimpleNamespace(headers={}),
                    ctx=SimpleNamespace(paths=_Paths()),
                    skill_name="gmail_provider",
                    public_tool="list_messages",
                    manager=object(),
                    declared_side_effects="none",
                    component_capabilities=(
                        "workspace.read",
                        "providers.google.gmail",
                    ),
                    application_contract={
                        "permission": "providers.google.gmail",
                        "capability": "mail.read",
                    },
                )
            )
        assert access is not None
        assert access["context"]["application_id"] == "mail_manager"
        assert access["context"]["component_ref"] == "skill:gmail_provider"
        assert updated.context["_verified_application_access"] == access["context"]
    finally:
        clear_application()


def test_dev_application_context_rejects_undeclared_tool_permission(
    tmp_path,
) -> None:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.policy.caller import verified_caller

    projects = tmp_path / "projects"
    skills = tmp_path / "skills"
    (projects / "mail_client").mkdir(parents=True)
    (skills / "mail_provider").mkdir(parents=True)
    (projects / "mail_client" / "project.yaml").write_text(
        """
id: mail_client
components:
  owned:
    - ref: skill:mail_provider
permission_profile:
  schema: adaos.application.permission_profile.v1
  required:
    - id: workspace.read
      purpose: Read application records.
  optional: []
""".lstrip(),
        encoding="utf-8",
    )
    (skills / "mail_provider" / "skill.yaml").write_text(
        "name: mail_provider\nversion: 0.1.0\ncapabilities: [workspace.read]\n",
        encoding="utf-8",
    )

    class _Paths:
        def dev_projects_dir(self):
            return projects

        def dev_skills_dir(self):
            return skills

    with verified_caller(SubjectRef("user", "owner")):
        with pytest.raises(HTTPException) as excinfo:
            asyncio.run(
                tool_bridge_module._authorize_application_tool_call(
                    body=tool_bridge_module.ToolCall(
                        tool="mail_provider:list_messages", dev=True
                    ),
                    request=SimpleNamespace(headers={}),
                    ctx=SimpleNamespace(paths=_Paths()),
                    skill_name="mail_provider",
                    public_tool="list_messages",
                    manager=object(),
                    declared_side_effects="none",
                    component_capabilities=(
                        "workspace.read",
                        "providers.google.gmail",
                    ),
                    application_contract={
                        "permission": "providers.google.gmail",
                        "capability": "providers.google.gmail",
                    },
                )
            )

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error"] == "dev_application_permission_not_declared"
    assert excinfo.value.detail["technical_detail"]["undeclared_permissions"] == [
        "providers.google.gmail"
    ]


@pytest.mark.parametrize("profile_preparing", [False, True])
def test_production_application_context_reports_conflict_or_retryable_preparation(
    tmp_path, monkeypatch, profile_preparing,
) -> None:
    from adaos.services.applications.access import ApplicationAccessError
    from adaos.services.applications.access_management import (
        ApplicationAccessManagementService,
    )

    if profile_preparing:
        from adaos.services.applications.store import ApplicationStore
        from test_application_registry_navigation import application

        ApplicationStore(tmp_path).save_application(application(), expected_revision=0)
    else:
        def ambiguous(*args, **kwargs):
            raise ApplicationAccessError("Application runtime context is ambiguous")

        monkeypatch.setattr(ApplicationAccessManagementService, "resolve_runtime_context", ambiguous)
    ctx = SimpleNamespace(authority_state_dir=tmp_path, paths=None)

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module._authorize_application_tool_call(
                body=tool_bridge_module.ToolCall(
                    tool="gmail_provider:list_messages",
                    arguments={"webspace_id": "desktop"},
                ),
                request=SimpleNamespace(headers={}),
                ctx=ctx,
                skill_name="gmail_provider",
                public_tool="list_messages",
                manager=object(),
                declared_side_effects="none",
                component_capabilities=("providers.google.gmail",),
                application_contract={
                    "permission": "providers.google.gmail",
                    "capability": "mail.read",
                },
            )
        )

    if profile_preparing:
        assert excinfo.value.status_code == 503
        assert excinfo.value.detail == {"error": "application_authority_unavailable", "retryable": True}
        return
    assert excinfo.value.status_code == 409
    assert excinfo.value.detail == {
        "error": "application_context_ambiguous",
        "retryable": False,
        "technical_detail": {
            "tool": "gmail_provider:list_messages",
            "requested_application_id": None,
            "requested_scenario_id": None,
        },
    }


def test_dev_runtime_sync_skips_source_older_than_active_marker(tmp_path) -> None:
    updates: list[str] = []
    dev_root = tmp_path / "dev"
    skill_root = dev_root / "builder_skill"
    skill_root.mkdir(parents=True)
    source = skill_root / "skill.yaml"
    source.write_text("name: builder_skill\nversion: 0.3.0\n", encoding="utf-8")
    marker = dev_root / ".runtime" / "builder_skill" / "current_runtime.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"version":"0.3.0"}', encoding="utf-8")
    marker_time = source.stat().st_mtime + 10.0
    os.utime(marker, (marker_time, marker_time))
    ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))
    manager = SimpleNamespace(
        runtime_update=lambda name, **_kwargs: updates.append(name) or {"ok": True}
    )

    tool_bridge_module._maybe_sync_dev_runtime(ctx, manager, "builder_skill")

    assert updates == []


def test_dev_runtime_sync_updates_source_newer_than_active_marker(tmp_path) -> None:
    updates: list[str] = []
    dev_root = tmp_path / "dev"
    skill_root = dev_root / "builder_skill"
    skill_root.mkdir(parents=True)
    source = skill_root / "skill.yaml"
    source.write_text("name: builder_skill\nversion: 0.3.0\n", encoding="utf-8")
    marker = dev_root / ".runtime" / "builder_skill" / "current_runtime.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"version":"0.3.0"}', encoding="utf-8")
    source_time = marker.stat().st_mtime + 10.0
    os.utime(source, (source_time, source_time))
    ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))
    manager = SimpleNamespace(
        runtime_update=lambda name, **kwargs: updates.append(
            f"{name}:{kwargs.get('space')}:{kwargs.get('notify_unchanged')}"
        )
        or {"ok": True, "changed": True}
    )

    tool_bridge_module._maybe_sync_dev_runtime(ctx, manager, "builder_skill")

    assert updates == ["builder_skill:dev:False"]


def test_dev_runtime_sync_activates_declared_source_when_no_slot_exists(tmp_path) -> None:
    calls: list[str] = []
    dev_root = tmp_path / "dev"
    skill_root = dev_root / "infra_ops_skill"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        "name: infra_ops_skill\nversion: 0.1.6\n", encoding="utf-8"
    )
    ctx = SimpleNamespace(paths=SimpleNamespace(dev_skills_dir=lambda: dev_root))

    class _Manager:
        def dev_runtime_status(self, _name: str) -> dict[str, object]:
            raise RuntimeError("no versions installed")

        def activate_dev_runtime(self, name: str) -> str:
            calls.append(f"activate:{name}")
            return "B"

        def runtime_update(self, *_args, **_kwargs):
            raise AssertionError("initial activation must precede runtime_update")

    tool_bridge_module._maybe_sync_dev_runtime(ctx, _Manager(), "infra_ops_skill")

    assert calls == ["activate:infra_ops_skill"]


def test_call_tool_uses_installed_runtime_for_dev_webspace_without_dev_skill(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def dev_runtime_status(self, _name: str) -> dict[str, object]:
            raise RuntimeError("no versions installed")

        def run_dev_tool(self, *_args, **_kwargs):
            raise AssertionError("missing DEV skill must not hide the installed runtime")

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout=None):
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "_webspace_uses_dev_runtime", lambda payload: True)
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="slideshow_skill:refresh_redevice_slideshow_state",
                arguments={"webspace_id": "dev1-dev"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls == ["slideshow_skill:refresh_redevice_slideshow_state"]


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("slideshow_skill:control_redevice_slideshow", {"action": "start"}),
        ("browsers_skill:identify_device", {"device_ref": "browser:dev-phone"}),
    ],
)
def test_call_tool_allows_operator_ui_device_control_without_pending_action(
    monkeypatch,
    tool: str,
    arguments: dict[str, object],
) -> None:
    calls: list[str] = []
    skill_name, public_tool = tool.split(":", 1)

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    def _publish_pending_action(**_kwargs):
        raise AssertionError("operator UI device controls should not create a pending action")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "publish_pending_action_async", _publish_pending_action)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool=tool,
                arguments={
                    **arguments,
                    "_meta": {
                        "action_source": "operator_ui",
                        "action_context": {
                            "widgetId": "slideshow-main-actions",
                            "widgetType": "input.commandBar",
                            "eventId": "play",
                        },
                    },
                },
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert result["trace_id"] == "trace-123"
    assert calls == ["run_sync", f"{skill_name}:{public_tool}"]


def test_runtime_action_risk_ignores_local_write_freeform_content() -> None:
    body = tool_bridge_module.ToolCall(
        tool="notebook_skill:save_note",
        arguments={
            "note_id": "note-1",
            "content": "Title\nBody mentioning subnet should stay user text.",
            "source": "editor_change",
            "side_effect_class": "local_write",
            "webspace_id": "desktop-dev",
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="notebook_skill",
        public_tool="save_note",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_runtime_action_risk_allows_builder_email_field_request() -> None:
    body = tool_bridge_module.ToolCall(
        tool="builder_skill:update_current_scenario",
        arguments={
            "instruction": "Добавь поле email для связи.",
            "webspace_id": "desktop",
            "auto_apply": True,
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="builder_skill",
        public_tool="update_current_scenario",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_runtime_action_risk_allows_bounded_builder_application_metadata() -> None:
    body = tool_bridge_module.ToolCall(
        tool="builder_skill:update_application_metadata",
        arguments={
            "title": "Applications",
            "summary": "Manage installed applications and available releases.",
            "categories": ["System", "Management"],
            "webspace_id": "desktop",
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="builder_skill",
        public_tool="update_application_metadata",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_runtime_action_risk_allows_notebook_upload_attachment_paths() -> None:
    body = tool_bridge_module.ToolCall(
        tool="notebook_skill:attach_note_upload",
        arguments={
            "note_id": "note-1",
            "kind": "photo",
            "side_effect_class": "local_write",
            "artifact_ref": {
                "id": "skill_file:notebook_skill:photos:abcdef0123456789",
                "artifact_id": "skill_file:notebook_skill:photos:abcdef0123456789",
                "kind": "skill_file",
                "skill": "notebook_skill",
                "purpose": "photos",
                "name": "photo.jpg",
                "relative_path": "uploads/photos/photo.jpg",
                "path": r"D:\git\inimatic\adaos\.adaos\workspace\skills\.runtime\notebook_skill\v0.1\data\files\uploads\photos\photo.jpg",
                "local_path": r"D:\git\inimatic\adaos\.adaos\workspace\skills\.runtime\notebook_skill\v0.1\data\files\uploads\photos\photo.jpg",
                "stored_path": r"D:\git\inimatic\adaos\.adaos\workspace\skills\.runtime\notebook_skill\v0.1\data\files\uploads\photos\photo.jpg",
                "uri": "file:///D:/git/inimatic/adaos/.adaos/workspace/skills/.runtime/notebook_skill/v0.1/data/files/uploads/photos/photo.jpg",
                "size_bytes": 5606,
                "sha256": "abcdef0123456789",
                "mime": "image/jpeg",
            },
            "upload": {
                "name": "photo.jpg",
                "mime": "image/jpeg",
                "size_bytes": 5606,
                "sha256": "abcdef0123456789",
                "purpose": "photos",
            },
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="notebook_skill",
        public_tool="attach_note_upload",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_call_tool_allows_notebook_upload_attachment_without_approval(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "publish_pending_action_async", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("notebook uploads must not require approval")))

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="notebook_skill:attach_note_upload",
                arguments={
                    "note_id": "note-1",
                    "kind": "photo",
                    "side_effect_class": "local_write",
                    "artifact_ref": {
                        "artifact_id": "skill_file:notebook_skill:photos:abcdef0123456789",
                        "relative_path": "uploads/photos/photo.jpg",
                        "path": r"D:\git\inimatic\adaos\.adaos\workspace\skills\.runtime\notebook_skill\v0.1\data\files\uploads\photos\photo.jpg",
                    },
                    "upload": {
                        "name": "photo.jpg",
                        "mime": "image/jpeg",
                        "size_bytes": 5606,
                        "sha256": "abcdef0123456789",
                        "purpose": "photos",
                    },
                },
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls == ["run_sync", "notebook_skill:attach_note_upload"]


def test_runtime_action_risk_allows_prompt_project_file_save_with_markdown_memory() -> None:
    body = tool_bridge_module.ToolCall(
        tool="prompt_engineer_skill:prompt_save_project_file",
        arguments={
            "object_type": "scenario",
            "object_id": "todo_list_5b9319fa",
            "path": "tz/base_tz.md",
            "text": (
                "# To-Do List\n\n"
                "No external network, device-control, or credential access is requested.\n"
                "Validation and human review are still required before activation.\n"
            ),
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="prompt_engineer_skill",
        public_tool="prompt_save_project_file",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_runtime_action_risk_allows_cv_descriptor_capture_payload() -> None:
    body = tool_bridge_module.ToolCall(
        tool="cv_descriptor:cv_descriptor_save_descriptor",
        arguments={
            "vector": [0.1, 0.2, 0.3],
            "thumbnail": "data:image/jpeg;base64,/9j/test",
            "title": "Object 1",
            "description": "Captured from the phone camera",
            "model_signature": "tfjs-mobilenet-v2",
            "metadata": {
                "session_id": "cv_descriptor.setup",
                "mode": "setup",
                "camera": "phone",
            },
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="cv_descriptor",
        public_tool="cv_descriptor_save_descriptor",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_runtime_action_risk_allows_slideshow_redevice_refresh_tick() -> None:
    body = tool_bridge_module.ToolCall(
        tool="slideshow_skill:refresh_redevice_slideshow_state",
        arguments={"code": "", "webspace_id": "desktop"},
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="slideshow_skill",
        public_tool="refresh_redevice_slideshow_state",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("slideshow_skill:select_redevice_endpoint", {"code": "TV-1"}),
        ("redevice_settings:refresh_redevice_settings_state", {"webspace_id": "desktop"}),
        ("browsers_skill:select_browser", {"browser_device_id": "dev_phone"}),
        ("browsers_skill:rename_selected_browser", {"name": "Chrome"}),
        ("browsers_skill:rename_device", {"device_id": "dev_phone", "name": "Chrome"}),
        ("browsers_skill:rename_browser_device_name", {"browser_device_id": "dev_phone", "name": "My phone"}),
        ("browsers_skill:set_browser_media_control", {"browser_device_id": "dev_phone", "volume": 0.5}),
    ],
)
def test_runtime_action_risk_allows_local_ui_state_tools(tool: str, arguments: dict[str, object]) -> None:
    public_tool = tool.split(":", 1)[1]
    body = tool_bridge_module.ToolCall(tool=tool, arguments=arguments)

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name=tool.split(":", 1)[0],
        public_tool=public_tool,
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "local_write"
    assert risk["approval_required"] is False


def test_runtime_action_risk_treats_prompt_read_tools_as_readonly() -> None:
    body = tool_bridge_module.ToolCall(
        tool="prompt_engineer_skill:prompt_read_project_file",
        arguments={
            "object_type": "scenario",
            "object_id": "todo_list_5b9319fa",
            "path": "scenario.json",
        },
    )

    risk = tool_bridge_module._runtime_action_risk(
        body=body,
        skill_name="prompt_engineer_skill",
        public_tool="prompt_read_project_file",
        payload=dict(body.arguments or {}),
        local_node_id="hub-1",
    )

    assert risk["risk_class"] == "safe"
    assert risk["approval_required"] is False


def test_call_tool_allows_high_risk_runtime_action_with_approval(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="files_skill:write_file",
                arguments={
                    "path": "C:/private/report.txt",
                    "text": "approved",
                    "_meta": {
                        "action_approval": {
                            "status": "approve",
                            "pending_action_id": "pa.runtime.fs",
                            "approved_by": "user:owner",
                            "risk_class": "filesystem",
                        }
                    },
                },
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls == ["run_sync", "files_skill:write_file"]


def test_call_tool_allows_approved_runtime_pending_action_retry(monkeypatch) -> None:
    calls: list[str] = []
    pending_by_id: dict[str, dict[str, object]] = {}

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    async def _list_pending_actions(*, webspace_id: str | None = None, include_terminal: bool = True) -> dict[str, object]:
        return {"by_id": pending_by_id, "active_items": [], "active": []}

    async def _publish_pending_action(**kwargs) -> dict[str, object]:
        action = {
            "id": kwargs.get("action_id") or "pa.runtime.test",
            "kind": kwargs.get("kind"),
            "status": "pending",
            "webspace_id": kwargs.get("webspace_id"),
            "domain_ref": kwargs.get("domain_ref"),
        }
        pending_by_id[str(action["id"])] = action
        return action

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "list_pending_actions_async", _list_pending_actions)
    monkeypatch.setattr(tool_bridge_module, "publish_pending_action_async", _publish_pending_action)

    body = tool_bridge_module.ToolCall(
        tool="files_skill:write_file",
        arguments={"path": "C:/private/report.txt", "text": "approved", "side_effect_class": "filesystem"},
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=_fake_ctx()))

    pending_id = excinfo.value.detail["pending_action_id"]
    pending_by_id[pending_id]["status"] = "responded"
    pending_by_id[pending_id]["response"] = {
        "response_action_id": "approve",
        "responder": {"type": "user", "user_id": "owner"},
    }

    result = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=_fake_ctx()))

    assert result["ok"] is True
    assert calls[-1] == "files_skill:write_file"
    assert calls.count("files_skill:write_file") == 1


def test_application_pending_approval_materializes_access_grant(monkeypatch) -> None:
    pending_by_id: dict[str, dict[str, object]] = {}
    materialized: list[dict[str, object]] = []

    async def _list_pending_actions(
        *, webspace_id: str | None = None, include_terminal: bool = True
    ) -> dict[str, object]:
        return {"by_id": pending_by_id, "active_items": [], "active": []}

    async def _publish_pending_action(**kwargs) -> dict[str, object]:
        action = {
            "id": kwargs.get("action_id"),
            "kind": kwargs.get("kind"),
            "status": "pending",
            "webspace_id": kwargs.get("webspace_id"),
            "domain_ref": kwargs.get("domain_ref"),
        }
        pending_by_id[str(action["id"])] = action
        return action

    async def _materialize(**kwargs) -> dict[str, object]:
        materialized.append(dict(kwargs))
        return {"grant_id": "appgrant.approved"}

    monkeypatch.setattr(
        tool_bridge_module, "list_pending_actions_async", _list_pending_actions
    )
    monkeypatch.setattr(
        tool_bridge_module, "publish_pending_action_async", _publish_pending_action
    )
    monkeypatch.setattr(
        tool_bridge_module, "_materialize_approved_application_grant", _materialize
    )
    verified = {
        "application_id": "mail_focus_reader",
        "application_title": "Mail Focus Reader",
        "release_digest": "sha256:" + "a" * 64,
        "permission_profile_digest": "sha256:" + "b" * 64,
        "subject_ref": "user:owner",
        "holder_ref": "user:owner",
        "permission_id": "providers.google.gmail",
        "app_capability": "mail.messages.manage",
    }
    body = tool_bridge_module.ToolCall(
        tool="gmail_provider:list_labels",
        arguments={},
        context={
            "webspace_id": "desktop",
            "_verified_application_access": verified,
        },
    )
    application_gate = {
        "decision": {
            **verified,
            "decision": "pending_action",
            "reason_code": "application_grant_missing",
        },
        "context": verified,
    }

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module._enforce_runtime_action_gate(
                body=body,
                skill_name="gmail_provider",
                public_tool="list_labels",
                payload=dict(body.arguments),
                application_access=application_gate,
                ctx=_fake_ctx(),
            )
        )

    pending_id = excinfo.value.detail["pending_action_id"]
    assert pending_by_id[pending_id]["webspace_id"] == "desktop"
    pending_by_id[pending_id]["status"] = "responded"
    pending_by_id[pending_id]["response"] = {
        "response_action_id": "approve",
        "responder": {"type": "user", "user_id": "owner"},
    }
    accepted = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="gmail_provider",
            public_tool="list_labels",
            payload=dict(body.arguments),
            application_access=application_gate,
            ctx=_fake_ctx(),
        )
    )

    assert accepted["approval"]["source"] == "application_pending_action"
    assert accepted["approval"]["application_grant_id"] == "appgrant.approved"
    assert len(materialized) == 1


def test_scoped_runtime_action_approval_becomes_a_durable_target_grant(
    monkeypatch, tmp_path
) -> None:
    pending_by_id: dict[str, dict[str, object]] = {}
    monkeypatch.setenv(
        "ADAOS_RUNTIME_ACTION_GRANTS_PATH", str(tmp_path / "runtime-grants.json")
    )

    async def _list_pending_actions(
        *, webspace_id: str | None = None, include_terminal: bool = True
    ) -> dict[str, object]:
        return {"by_id": pending_by_id, "active_items": [], "active": []}

    async def _publish_pending_action(**kwargs) -> dict[str, object]:
        action = {
            "id": kwargs.get("action_id") or "pa.runtime.media",
            "kind": kwargs.get("kind"),
            "status": "pending",
            "webspace_id": kwargs.get("webspace_id"),
            "domain_ref": kwargs.get("domain_ref"),
        }
        pending_by_id[str(action["id"])] = action
        return action

    monkeypatch.setattr(
        tool_bridge_module, "list_pending_actions_async", _list_pending_actions
    )
    monkeypatch.setattr(
        tool_bridge_module, "publish_pending_action_async", _publish_pending_action
    )
    body = tool_bridge_module.ToolCall(
        tool="media_center_skill:play_on",
        arguments={
            "target_id": "target-tv",
            "webspace_id": "homepoint",
            "_meta": {
                "action_source": "operator_ui",
                "controller_device_id": "device-phone",
            },
        },
    )
    scope = {
        "name": "media.playback.control",
        "resource_argument": "target_id",
        "principal_meta_key": "controller_device_id",
        "ttl_seconds": 3600,
    }

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module._enforce_runtime_action_gate(
                body=body,
                skill_name="media_center_skill",
                public_tool="play_on",
                payload=dict(body.arguments),
                forced_side_effect_class="external_write",
                approval_scope=scope,
                ctx=_fake_ctx(),
            )
        )

    pending_id = excinfo.value.detail["pending_action_id"]
    pending_by_id[pending_id]["status"] = "responded"
    pending_by_id[pending_id]["response"] = {
        "response_action_id": "approve",
        "responder": {"type": "user", "user_id": "owner"},
    }
    accepted = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="media_center_skill",
            public_tool="play_on",
            payload=dict(body.arguments),
            forced_side_effect_class="external_write",
            approval_scope=scope,
            ctx=_fake_ctx(),
        )
    )
    pending_by_id.clear()
    reused = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="media_center_skill",
            public_tool="play_on",
            payload=dict(body.arguments),
            forced_side_effect_class="external_write",
            approval_scope=scope,
            ctx=_fake_ctx(),
        )
    )

    assert accepted["approval"]["durable_grant_id"].startswith("grant.runtime.")
    assert reused["approval"]["source"] == "durable_grant"


def test_scoped_application_action_uses_verified_subject_for_durable_grant(
    monkeypatch, tmp_path
) -> None:
    pending_by_id: dict[str, dict[str, object]] = {}
    monkeypatch.setenv(
        "ADAOS_RUNTIME_ACTION_GRANTS_PATH", str(tmp_path / "runtime-grants.json")
    )

    async def _list_pending_actions(
        *, webspace_id: str | None = None, include_terminal: bool = True
    ) -> dict[str, object]:
        return {"by_id": pending_by_id, "active_items": [], "active": []}

    async def _publish_pending_action(**kwargs) -> dict[str, object]:
        action = {
            "id": kwargs.get("action_id"),
            "kind": kwargs.get("kind"),
            "status": "pending",
            "webspace_id": kwargs.get("webspace_id"),
            "domain_ref": kwargs.get("domain_ref"),
        }
        pending_by_id[str(action["id"])] = action
        return action

    monkeypatch.setattr(
        tool_bridge_module, "list_pending_actions_async", _list_pending_actions
    )
    monkeypatch.setattr(
        tool_bridge_module, "publish_pending_action_async", _publish_pending_action
    )
    verified = {
        "application_id": "natural_retouch",
        "release_digest": "sha256:" + "a" * 64,
        "permission_profile_digest": "sha256:" + "b" * 64,
        "subject_ref": "user:owner",
        "holder_ref": "user:owner",
        "permission_id": "workspace.write",
    }
    body = tool_bridge_module.ToolCall(
        tool="natural_retouch_skill:run_command",
        arguments={"run_id": "run-1", "command": "continue_run"},
        context={
            "webspace_id": "desktop-dev",
            "_verified_application_access": verified,
        },
    )
    scope = {
        "name": "natural_retouch.run",
        "resource_argument": "run_id",
        "ttl_seconds": 3600,
    }

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module._enforce_runtime_action_gate(
                body=body,
                skill_name="natural_retouch_skill",
                public_tool="run_command",
                payload=dict(body.arguments),
                forced_side_effect_class="external_write",
                approval_scope=scope,
                ctx=_fake_ctx(),
            )
        )

    pending_id = excinfo.value.detail["pending_action_id"]
    pending_by_id[pending_id]["status"] = "responded"
    pending_by_id[pending_id]["response"] = {
        "response_action_id": "approve",
        "responder": {"type": "user", "user_id": "owner"},
    }
    accepted = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="natural_retouch_skill",
            public_tool="run_command",
            payload=dict(body.arguments),
            forced_side_effect_class="external_write",
            approval_scope=scope,
            ctx=_fake_ctx(),
        )
    )
    pending_by_id.clear()
    reused = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="natural_retouch_skill",
            public_tool="run_command",
            payload=dict(body.arguments),
            forced_side_effect_class="external_write",
            approval_scope=scope,
            ctx=_fake_ctx(),
        )
    )

    assert accepted["approval"]["durable_grant_id"].startswith("grant.runtime.")
    assert reused["approval"]["source"] == "durable_grant"
    assert reused["approval"]["resource"] == "run-1"


def test_runtime_action_gate_treats_the_controller_surface_as_local() -> None:
    endpoint_id = "browser:device-1:surface:tab-1:webspace:desktop"
    body = tool_bridge_module.ToolCall(
        tool="media_center_skill:play_on",
        arguments={
            "target_id": "target-current-tab",
            "target_endpoint_id": endpoint_id,
            "_meta": {"controller_endpoint_id": endpoint_id},
        },
    )
    result = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="media_center_skill",
            public_tool="play_on",
            payload=dict(body.arguments),
            forced_side_effect_class="device_control",
            approval_scope={
                "name": "media.playback.control",
                "resource_argument": "target_id",
                "principal_meta_key": "controller_device_id",
                "local_resource_argument": "target_endpoint_id",
                "local_principal_meta_key": "controller_endpoint_id",
            },
            ctx=_fake_ctx(),
        )
    )

    assert result["risk_class"] == "local_write"
    assert result["approval_required"] is False


def test_runtime_action_approval_presentation_is_skill_owned() -> None:
    presentation = tool_bridge_module._runtime_action_approval_presentation(
        {
            "presentation": {
                "title": "Allow playback control",
                "summary": "Allow playback on the selected device.",
                "title_i18n_key": "runtime.media_center.approval.play_on.title",
                "summary_i18n_key": "runtime.media_center.approval.play_on.summary",
                "waiting_i18n_key": "runtime.media_center.approval.play_on.waiting",
            }
        },
        {"target_id": "target-tv", "target_label": "Android TV"},
        tool_name="media_center_skill:play_on",
        risk_class="device_control",
    )

    assert presentation["title_i18n"]["key"] == (
        "runtime.media_center.approval.play_on.title"
    )
    assert presentation["waiting_i18n"] == {
        "key": "runtime.media_center.approval.play_on.waiting",
        "params": {
            "tool": "media_center_skill:play_on",
            "risk_class": "device_control",
            "target": "Android TV",
            "target_label": "Android TV",
        },
    }


def _application_gate_payload(decision: str, reason: str = "allowed") -> dict[str, object]:
    return {
        "decision": {
            "decision": decision,
            "reason_code": reason,
            "policy_explanation": "Application access policy evaluated.",
            "application_id": "family_tasks",
            "release_digest": "sha256:" + "a" * 64,
            "permission_profile_digest": "sha256:" + "b" * 64,
            "permission_id": "network.egress",
            "app_capability": "task.sync",
            "subject_ref": "user:masha",
            "grant_id": "appgrant.member",
        },
        "context": {
            "application_id": "family_tasks",
            "application_title": "Family Tasks",
            "release_digest": "sha256:" + "a" * 64,
            "permission_profile_digest": "sha256:" + "b" * 64,
            "permission_id": "network.egress",
            "subject_ref": "user:masha",
            "holder_ref": "device:phone-1",
            "webspace_id": "desktop",
        },
    }


def test_application_grant_prevents_repeated_method_level_prompt(monkeypatch) -> None:
    async def fail_pending_action(**_kwargs):
        raise AssertionError("covered Application action must not create a Pending Action")

    monkeypatch.setattr(
        tool_bridge_module,
        "publish_pending_action_async",
        fail_pending_action,
    )
    body = tool_bridge_module.ToolCall(
        tool="family_tasks_skill:sync_tasks",
        arguments={"webspace_id": "desktop"},
    )

    result = asyncio.run(
        tool_bridge_module._enforce_runtime_action_gate(
            body=body,
            skill_name="family_tasks_skill",
            public_tool="sync_tasks",
            payload=dict(body.arguments),
            forced_side_effect_class="network",
            approval_scope={"name": "tasks.sync"},
            application_access=_application_gate_payload("allow"),
            ctx=_fake_ctx(),
        )
    )

    assert result["approval"]["source"] == "application_grant"
    assert result["approval"]["grant_id"] == "appgrant.member"


def test_application_deny_cannot_fall_back_to_method_approval() -> None:
    body = tool_bridge_module.ToolCall(
        tool="family_tasks_skill:sync_tasks",
        arguments={"webspace_id": "desktop"},
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module._enforce_runtime_action_gate(
                body=body,
                skill_name="family_tasks_skill",
                public_tool="sync_tasks",
                payload=dict(body.arguments),
                forced_side_effect_class="network",
                approval_scope={"name": "tasks.sync"},
                application_access=_application_gate_payload(
                    "deny", "guest_floor_denied"
                ),
                ctx=_fake_ctx(),
            )
        )

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["error"] == "application_access_denied"
    assert excinfo.value.detail["technical_detail"] == {
        "tool": "family_tasks_skill:sync_tasks"
    }


def test_application_pending_action_uses_app_language_and_channel_handoff(
    monkeypatch,
) -> None:
    published = _patch_runtime_approval_pending_actions(monkeypatch)
    context = _application_gate_payload(
        "pending_action", "permission_not_granted"
    )["context"]
    body = tool_bridge_module.ToolCall(
        tool="family_tasks_skill:sync_tasks",
        arguments={"webspace_id": "desktop"},
        context={"_verified_application_access": context},
    )

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module._enforce_runtime_action_gate(
                body=body,
                skill_name="family_tasks_skill",
                public_tool="sync_tasks",
                payload=dict(body.arguments),
                forced_side_effect_class="network",
                approval_scope={"name": "tasks.sync"},
                application_access=_application_gate_payload(
                    "pending_action", "permission_not_granted"
                ),
                ctx=_fake_ctx(),
            )
        )

    assert excinfo.value.detail["error"] == "application_approval_required"
    assert "Family Tasks" in excinfo.value.detail["human_message"]
    assert len(published) == 1
    metadata = published[0]["metadata"]
    assert metadata["routes"]["application"] == "applications://family_tasks/access"
    assert metadata["routes"]["user"] == "applications://users-access/user:masha"
    assert metadata["routes"]["trusted_device"] == "pending-actions://trusted-device"
    assert metadata["channel_affordances"]["chat"] == "keyboard"
    assert metadata["channel_affordances"]["telegram"] == "inline_keyboard"
    assert metadata["channel_affordances"]["voice"] == "trusted_device_handoff"
    assert metadata["channel_affordances"]["voice_text_i18n_key"] == (
        "runtime.application_approval.voice_handoff"
    )


def test_call_tool_keeps_prompt_project_selection_local_and_approval_free(monkeypatch) -> None:
    calls: list[str] = []
    payloads: list[dict[str, object]] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            payloads.append(payload)
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
        config=SimpleNamespace(role="hub", node_id="hub-1", token="hub-token"),
    )

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "publish_pending_action_async", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("selection must not require approval")))

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="prompt_engineer_skill:prompt_select_project",
                arguments={
                    "object_type": "scenario",
                    "object_id": "shopping_list_222d3f0c",
                    "node_id": "member-1",
                    "target_node_id": "member-1",
                },
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert calls == ["run_sync", "prompt_engineer_skill:prompt_select_project"]
    assert payloads[0]["_meta"]["action_source"] == "api_tool_call"
    assert payloads[0]["_meta"]["origin_label"] == "API"
    assert payloads[0]["_meta"]["tool"] == "prompt_engineer_skill:prompt_select_project"


def test_call_tool_projects_bounded_conversation_context_into_meta(monkeypatch) -> None:
    payloads: list[dict[str, object]] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_dev_tool(
            self,
            _skill_name: str,
            _tool_name: str,
            payload: dict[str, object],
            timeout: float | None = None,
        ) -> dict[str, object]:
            payloads.append(payload)
            return {"ok": True}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-context")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="builder_skill:chat",
                arguments={"text": "Show the process", "webspace_id": "dev1"},
                context={
                    "webspace_id": "dev1",
                    "conversation_id": "conv.builder.project",
                    "thread_id": "prompt-project:scenario:workflow_lab_dashboard",
                    "conversation_topic_id": "prompt-project:scenario:workflow_lab_dashboard",
                    "message_id": "message-1",
                    "widgetId": "builder-conversation",
                    "permissions": ["workflow.admin"],
                    "principal": {"id": "forged"},
                    "unbounded": {"secret": "must-not-cross"},
                },
                dev=True,
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    meta = payloads[0]["_meta"]
    assert meta["conversation_id"] == "conv.builder.project"
    assert meta["thread_id"] == "prompt-project:scenario:workflow_lab_dashboard"
    assert meta["conversation_topic_id"] == "prompt-project:scenario:workflow_lab_dashboard"
    assert meta["message_id"] == "message-1"
    assert meta["action_context"] == {"widgetId": "builder-conversation"}
    assert "permissions" not in meta
    assert "principal" not in meta
    assert "unbounded" not in meta


def test_call_tool_uses_timeout_header_for_local_runtime(monkeypatch) -> None:
    timeouts: list[float | None] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(
            self,
            skill_name: str,
            tool_name: str,
            payload: dict[str, object],
            timeout: float | None = None,
        ) -> dict[str, object]:
            timeouts.append(timeout)
            return {"ok": True, "skill": skill_name, "tool": tool_name, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def _allow_action(**_kwargs):
        return {"risk_class": "local", "approval_required": False}

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-timeout")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(
        tool_bridge_module,
        "_declared_tool_contract",
        lambda *_args, **_kwargs: {"side_effects": "local_write"},
    )
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _allow_action)
    monkeypatch.setattr(tool_bridge_module, "_workspace_skill_source_exists", lambda *_args, **_kwargs: False)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="media_center_skill:import_folder",
                arguments={"path": "/mnt/media"},
            ),
            SimpleNamespace(headers={"X-AdaOS-Timeout-Ms": "180000"}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert timeouts == [180.0]


def test_call_tool_allows_prompt_project_file_save_without_approval(monkeypatch) -> None:
    calls: list[str] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"{skill_name}:{tool_name}")
            return {"ok": True, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "publish_pending_action_async", lambda **_kwargs: (_ for _ in ()).throw(AssertionError("file save must not require approval")))

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="prompt_engineer_skill:prompt_save_project_file",
                arguments={
                    "object_type": "scenario",
                    "object_id": "todo_list_5b9319fa",
                    "path": "tz/base_tz.md",
                    "text": "# To-Do List\nNo external network, device-control, or credential access is requested.",
                },
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=_fake_ctx(),
        )
    )

    assert result["ok"] is True
    assert calls == ["run_sync", "prompt_engineer_skill:prompt_save_project_file"]


def test_canonical_local_target_does_not_proxy_from_hub() -> None:
    conf = SimpleNamespace(role="hub")

    assert not tool_bridge_module._should_proxy_tool_call_to_target(
        conf=conf,
        tool_name="weather_skill:get_snapshot",
        target_node_id="hub:node-1",
        local_node_id="node-1",
    )
    assert tool_bridge_module._should_proxy_tool_call_to_target(
        conf=conf,
        tool_name="weather_skill:get_snapshot",
        target_node_id="member:node-2",
        local_node_id="node-1",
    )


@pytest.mark.parametrize(
    "tool_name",
    [
        "web_desktop_runtime_skill:get_system_overview",
        "web_desktop_runtime_skill.list_devices",
        "read_status",
    ],
)
def test_selected_member_read_tools_use_degraded_snapshot_semantics(tool_name: str) -> None:
    assert tool_bridge_module._is_readonly_snapshot_tool(tool_name)


@pytest.mark.parametrize("alias", ["local", "self", "current", "current_node", "home"])
def test_local_target_alias_resolves_to_runtime_node(alias: str) -> None:
    assert tool_bridge_module._resolve_target_node_id(
        {"target_node_id": alias},
        local_node_id="hub-1",
    ) == "hub-1"


def test_call_tool_blocks_cross_node_mutation_without_approval(monkeypatch) -> None:
    published = _patch_runtime_approval_pending_actions(monkeypatch)

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("explicit target node mutation must not run locally")

    class _FakeDirectory:
        def get_node_base_url(self, _node_id: str) -> str | None:
            raise AssertionError("cross-node mutation must be blocked before proxy lookup")

    class _FakeLinkManager:
        def is_connected(self, _node_id: str) -> bool:
            raise AssertionError("cross-node mutation must be blocked before RPC")

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
        config=SimpleNamespace(role="hub", node_id="hub-1", token="hub-token"),
    )

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "get_directory", lambda: _FakeDirectory())
    monkeypatch.setattr(tool_bridge_module, "get_hub_link_manager", lambda: _FakeLinkManager())

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(
                    tool="member_control:restart_service",
                    arguments={"target_node_id": "member-1", "service": "camera"},
                ),
                SimpleNamespace(headers={}),
                Response(),
                ctx=ctx,
            )
        )

    assert excinfo.value.status_code == 403
    assert excinfo.value.detail["action_risk"]["risk_class"] == "cross_node"
    assert excinfo.value.detail["pending_action_id"] == published[0]["action_id"]
    assert published[0]["domain_ref"]["tool"] == "member_control:restart_service"


def test_call_tool_skips_workspace_autosync_for_readonly_snapshots(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    (tmp_path / "workspace" / "skills" / "infrastate_skill").mkdir(parents=True, exist_ok=True)

    class _Paths:
        def skills_workspace_dir(self):
            return tmp_path / "workspace" / "skills"

        def repo_root(self):
            return tmp_path

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=_Paths(),
        caps=None,
        settings=None,
        bus=None,
    )

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def runtime_status(self, _name: str) -> dict[str, object]:
            return {"ready": True}

        def runtime_update(self, name: str, *, space: str = "workspace") -> dict[str, object]:
            calls.append(f"update:{name}:{space}")
            return {"ok": True}

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"run:{skill_name}:{tool_name}")
            return {"skill": skill_name, "tool": tool_name, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync")
        return func(*args, **kwargs)

    monkeypatch.setenv("ADAOS_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="infrastate_skill:get_snapshot", arguments={"webspace_id": "desktop"}),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert calls == ["run_sync", "run:infrastate_skill:get_snapshot"]


def test_call_tool_skips_workspace_autosync_for_readonly_tools(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    (tmp_path / "workspace" / "skills" / "prompt_engineer_skill").mkdir(parents=True, exist_ok=True)

    class _Paths:
        def skills_workspace_dir(self):
            return tmp_path / "workspace" / "skills"

        def repo_root(self):
            return tmp_path

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=_Paths(),
        caps=None,
        settings=None,
        bus=None,
    )

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            manifest = tmp_path / "runtime" / "slots" / "A" / "resolved.manifest.json"
            runtime_root = manifest.parent / "src" / "skills" / "prompt_engineer_skill"
            runtime_root.mkdir(parents=True, exist_ok=True)
            (runtime_root / "__init__.py").write_text("", encoding="utf-8")
            manifest.write_text("{}", encoding="utf-8")
            self.manifest = manifest
            return None

        def runtime_status(self, _name: str) -> dict[str, object]:
            calls.append("runtime_status")
            return {"ready": True, "resolved_manifest": str(self.manifest)}

        def runtime_update(self, name: str, *, space: str = "workspace") -> dict[str, object]:
            calls.append(f"update:{name}:{space}")
            return {"ok": True}

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"run:{skill_name}:{tool_name}")
            return {"skill": skill_name, "tool": tool_name, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append("run_sync:start")
        result = func(*args, **kwargs)
        calls.append("run_sync:end")
        return result

    monkeypatch.setenv("ADAOS_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(tool="prompt_engineer_skill:prompt_list_project_objects", arguments={}),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert calls == [
        "run_sync:start",
        "run:prompt_engineer_skill:prompt_list_project_objects",
        "run_sync:end",
    ]


def test_call_tool_keeps_repeated_readonly_calls_outside_workspace_autosync(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    (tmp_path / "workspace" / "skills" / "prompt_engineer_skill").mkdir(parents=True, exist_ok=True)

    class _Paths:
        def skills_workspace_dir(self):
            return tmp_path / "workspace" / "skills"

        def repo_root(self):
            return tmp_path

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=_Paths(),
        caps=None,
        settings=None,
        bus=None,
    )

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            manifest = tmp_path / "runtime" / "slots" / "A" / "resolved.manifest.json"
            runtime_root = manifest.parent / "src" / "skills" / "prompt_engineer_skill"
            runtime_root.mkdir(parents=True, exist_ok=True)
            (runtime_root / "__init__.py").write_text("", encoding="utf-8")
            manifest.write_text("{}", encoding="utf-8")
            self.manifest = manifest

        def runtime_status(self, _name: str) -> dict[str, object]:
            calls.append("runtime_status")
            return {"ready": True, "resolved_manifest": str(self.manifest)}

        def runtime_update(self, name: str, *, space: str = "workspace") -> dict[str, object]:
            calls.append(f"update:{name}:{space}")
            return {"ok": True}

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"run:{skill_name}:{tool_name}")
            return {"skill": skill_name, "tool": tool_name, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    monkeypatch.setenv("ADAOS_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    body = tool_bridge_module.ToolCall(tool="prompt_engineer_skill:prompt_list_project_files", arguments={})
    first = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=ctx))
    second = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=ctx))

    assert first["ok"] is True
    assert second["ok"] is True
    assert calls.count("update:prompt_engineer_skill:workspace") == 0
    assert calls.count("runtime_status") == 0
    assert calls.count("run:prompt_engineer_skill:prompt_list_project_files") == 2


def test_call_tool_prepares_missing_workspace_runtime_before_single_mutation(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    (tmp_path / "workspace" / "skills" / "infrascope_skill").mkdir(parents=True, exist_ok=True)

    class _Paths:
        def skills_workspace_dir(self):
            return tmp_path / "workspace" / "skills"

        def repo_root(self):
            return tmp_path

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=_Paths(),
        caps=None,
        settings=None,
        bus=None,
    )

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            self.ready = False

        def runtime_status(self, _name: str) -> dict[str, object]:
            if not self.ready:
                raise RuntimeError("no versions installed")
            return {"ready": True}

        def runtime_update(self, name: str, *, space: str = "workspace") -> dict[str, object]:
            calls.append(f"update:{name}:{space}")
            return {"ok": False, "reason": "no_active_runtime"}

        def activate_for_space(
            self,
            name: str,
            *,
            space: str = "default",
            webspace_id: str | None = None,
            version: str | None = None,
            slot: str | None = None,
        ) -> str:
            calls.append(f"activate:{name}:{space}:{webspace_id}:{version}:{slot}")
            self.ready = True
            return "A"

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"run:{self.ready}:{skill_name}:{tool_name}:{timeout}")
            if not self.ready:
                raise RuntimeError("no versions installed")
            return {"skill": skill_name, "tool": tool_name, "payload": payload}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def _mutating_action_gate(**_kwargs):
        return {"risk_class": "local_write"}

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "default_webspace_id", lambda: "default")
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _mutating_action_gate)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="infrascope_skill:get_overview_summary",
                arguments={"webspace_id": "ws-1"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert result["trace_id"] == "trace-123"
    assert calls == [
        "update:infrascope_skill:workspace",
        "activate:infrascope_skill:default:ws-1:None:None",
        "run:True:infrascope_skill:get_overview_summary:None",
    ]


def test_call_tool_prepares_broken_workspace_runtime_before_single_mutation(monkeypatch, tmp_path) -> None:
    calls: list[str] = []
    (tmp_path / "workspace" / "skills" / "prompt_engineer_skill").mkdir(parents=True, exist_ok=True)
    broken_manifest = tmp_path / "runtime" / "slots" / "B" / "resolved.manifest.json"
    broken_manifest.parent.mkdir(parents=True)
    broken_manifest.write_text("{}", encoding="utf-8")

    class _Paths:
        def skills_workspace_dir(self):
            return tmp_path / "workspace" / "skills"

        def repo_root(self):
            return tmp_path

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=_Paths(),
        caps=None,
        settings=None,
        bus=None,
    )

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            self.ready = False

        def runtime_status(self, _name: str) -> dict[str, object]:
            if self.ready:
                ready_manifest = tmp_path / "runtime" / "slots" / "A" / "resolved.manifest.json"
                (ready_manifest.parent / "src" / "skills" / "prompt_engineer_skill").mkdir(parents=True)
                ready_manifest.write_text("{}", encoding="utf-8")
                return {"ready": True, "resolved_manifest": str(ready_manifest)}
            return {
                "ready": True,
                "resolved_manifest": str(broken_manifest),
                "pending_version": "0.6.3",
                "pending_slot": "A",
            }

        def runtime_update(self, name: str, *, space: str = "workspace") -> dict[str, object]:
            calls.append(f"update:{name}:{space}")
            return {"ok": False, "reason": "runtime_src_missing", "path": str(broken_manifest.parent / "src" / "skills" / name)}

        def activate_for_space(
            self,
            name: str,
            *,
            space: str = "default",
            webspace_id: str | None = None,
            version: str | None = None,
            slot: str | None = None,
        ) -> str:
            calls.append(f"activate:{name}:{space}:{webspace_id}:{version}:{slot}")
            self.ready = True
            return str(slot)

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(f"run:{self.ready}:{skill_name}:{tool_name}")
            if not self.ready:
                raise RuntimeError("tool unavailable")
            return {"ok": True}

    async def _fake_run_sync(func, *args, **kwargs):
        return func(*args, **kwargs)

    async def _mutating_action_gate(**_kwargs):
        return {"risk_class": "local_write"}

    monkeypatch.setenv("ADAOS_LOG_LEVEL", "DEBUG")
    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "default_webspace_id", lambda: "default")
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", _mutating_action_gate)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="prompt_engineer_skill:prompt_list_project_objects",
                arguments={"webspace_id": "desktop"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert calls == [
        "update:prompt_engineer_skill:workspace",
        "activate:prompt_engineer_skill:default:desktop:0.6.3:A",
        "run:True:prompt_engineer_skill:prompt_list_project_objects",
    ]


def test_call_tool_returns_gateway_timeout_when_worker_times_out(monkeypatch) -> None:
    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

    async def _fake_run_sync(_func, *args, **kwargs):
        raise TimeoutError("tool 'prompt_list_project_objects' timed out after 30 seconds")

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)

    with pytest.raises(HTTPException) as excinfo:
        asyncio.run(
            tool_bridge_module.call_tool(
                tool_bridge_module.ToolCall(tool="prompt_engineer_skill:prompt_list_project_objects", arguments={}),
                SimpleNamespace(headers={}),
                Response(),
                ctx=_fake_ctx(),
            )
        )

    assert excinfo.value.status_code == 504
    assert "timed out" in str(excinfo.value.detail)


def test_call_tool_proxies_to_explicit_target_node_on_hub(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    forwarded: list[dict[str, object]] = []

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("local tool execution should be bypassed for explicit target nodes")

    class _FakeDirectory:
        def get_node_base_url(self, node_id: str) -> str | None:
            calls.append(("base_url", node_id))
            return None

    class _FakeLinkManager:
        def is_connected(self, node_id: str) -> bool:
            calls.append(("is_connected", node_id))
            return True

        async def rpc_tools_call(
            self,
            node_id: str,
            *,
            tool: str,
            arguments: dict[str, object],
            timeout=None,
            dev=False,
            intent=None,
            request_id=None,
            idempotency_key=None,
            caller=None,
        ):
            calls.append(("rpc", node_id))
            forwarded.append({
                "request_id": request_id,
                "idempotency_key": idempotency_key,
                "caller": caller,
            })
            return {"node_id": node_id, "tool": tool, "arguments": arguments, "timeout": timeout, "dev": dev, "intent": intent}

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
        config=SimpleNamespace(role="hub", node_id="hub-1", token="hub-token"),
    )

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "get_directory", lambda: _FakeDirectory())
    monkeypatch.setattr(tool_bridge_module, "get_hub_link_manager", lambda: _FakeLinkManager())
    monkeypatch.setattr(
        tool_bridge_module,
        "_declared_tool_contract",
        lambda *_args, **_kwargs: {"side_effects": "none"},
    )

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="subnet_env:get_snapshot",
                arguments={"webspace_id": "desktop", "target_node_id": "member-1"},
                intent="read",
                request_id="tool-member-1",
                idempotency_key="skill:subnet_env:get_snapshot:tool-member-1",
            ),
            SimpleNamespace(
                headers={},
                state=SimpleNamespace(
                    adaos_verified_caller=SubjectRef("user", "owner"),
                    adaos_verified_caller_scope=None,
                ),
            ),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert result["result"]["node_id"] == "member-1"
    assert result["result"]["timeout"] == 8.0
    assert result["result"]["intent"] == "read"
    assert result["trace_id"] == "trace-123"
    assert ("rpc", "member-1") in calls
    assert forwarded == [{
        "request_id": "tool-member-1",
        "idempotency_key": "skill:subnet_env:get_snapshot:tool-member-1",
        "caller": {"kind": "user", "id": "owner"},
    }]


@pytest.mark.parametrize(
    "tool_name",
    [
        "browsers_skill:rename_link",
        "infra_access_skill:get_snapshot",
        "slideshow_skill:get_slideshow_folders",
        "web_desktop_runtime_skill:unlink_node",
    ],
)
def test_call_tool_keeps_hub_owned_tools_local_on_hub(monkeypatch, tool_name: str) -> None:
    calls: list[tuple[str, str] | tuple[str, str, dict[str, object]]] = []

    async def admitted_action(**kwargs):
        calls.append(("action_gate", kwargs["body"].tool))
        return {"risk_class": "local_write", "approval_required": False}

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, skill_name: str, tool_name: str, payload: dict[str, object], timeout: float | None = None) -> dict[str, object]:
            calls.append(("run_tool", f"{skill_name}:{tool_name}", payload))
            return {"skill": skill_name, "tool": tool_name, "payload": payload, "timeout": timeout}

    class _FakeDirectory:
        def get_node_base_url(self, node_id: str) -> str | None:
            calls.append(("base_url", node_id))
            return "http://127.0.0.1:8779"

    class _FakeLinkManager:
        def is_connected(self, node_id: str) -> bool:
            calls.append(("is_connected", node_id))
            return False

        async def rpc_tools_call(self, node_id: str, *, tool: str, arguments: dict[str, object], timeout=None, dev=False, intent=None):
            calls.append(("rpc", node_id))
            raise AssertionError("hub projection tools should stay local on the hub")

    async def _fake_run_sync(func, *args, **kwargs):
        calls.append(("run_sync", "local"))
        return func(*args, **kwargs)

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
        config=SimpleNamespace(role="hub", node_id="hub-1", token="hub-token"),
    )

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    _patch_tool_execution_worker(monkeypatch, _fake_run_sync)
    monkeypatch.setattr(tool_bridge_module, "get_directory", lambda: _FakeDirectory())
    monkeypatch.setattr(tool_bridge_module, "get_hub_link_manager", lambda: _FakeLinkManager())
    monkeypatch.setattr(tool_bridge_module, "_enforce_runtime_action_gate", admitted_action)

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool=tool_name,
                arguments={
                    "name": "Kitchen display",
                    "node_id": "member-1",
                    "target_node_id": "member-1",
                    "webspace_id": "desktop",
                },
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert result["trace_id"] == "trace-123"
    assert ("action_gate", tool_name) in calls
    assert ("run_sync", "local") in calls
    assert ("base_url", "member-1") not in calls
    assert ("rpc", "member-1") not in calls


def test_call_tool_returns_degraded_snapshot_when_loopback_member_rpc_fails(monkeypatch) -> None:
    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("local tool execution should be bypassed for explicit target nodes")

    class _FakeDirectory:
        def get_node_base_url(self, node_id: str) -> str | None:
            assert node_id == "member-1"
            return "http://127.0.0.1:8779"

    class _FakeLinkManager:
        def is_connected(self, node_id: str) -> bool:
            assert node_id == "member-1"
            return True

        async def rpc_tools_call(self, *_args, **_kwargs):
            raise RuntimeError("remote tool execution failed")

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
        config=SimpleNamespace(role="hub", node_id="hub-1", token="hub-token"),
    )

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "get_directory", lambda: _FakeDirectory())
    monkeypatch.setattr(tool_bridge_module, "get_hub_link_manager", lambda: _FakeLinkManager())
    tool_bridge_module._SNAPSHOT_UNAVAILABLE_CACHE.clear()

    result = asyncio.run(
        tool_bridge_module.call_tool(
            tool_bridge_module.ToolCall(
                tool="subnet_env:get_snapshot",
                arguments={"webspace_id": "desktop", "target_node_id": "member-1"},
            ),
            SimpleNamespace(headers={}),
            Response(),
            ctx=ctx,
        )
    )

    assert result["ok"] is True
    assert result["degraded"] is True
    assert result["result"]["error"] == "target_member_unavailable"
    assert "member link rpc failed" in result["result"]["reason"]


def test_call_tool_uses_cached_snapshot_unavailable_before_connected_rpc(monkeypatch) -> None:
    rpc_calls = 0

    class _FakeSkillManager:
        def __init__(self, **_kwargs) -> None:
            return None

        def run_tool(self, *_args, **_kwargs):
            raise AssertionError("local tool execution should be bypassed for explicit target nodes")

    class _FakeDirectory:
        def get_node_base_url(self, _node_id: str) -> str | None:
            return "http://127.0.0.1:8779"

    class _FakeLinkManager:
        def is_connected(self, _node_id: str) -> bool:
            return True

        async def rpc_tools_call(self, *_args, **_kwargs):
            nonlocal rpc_calls
            rpc_calls += 1
            raise TimeoutError("slow member")

    ctx = SimpleNamespace(
        skills_repo=None,
        sql=None,
        git=None,
        paths=None,
        caps=None,
        settings=None,
        bus=None,
        config=SimpleNamespace(role="hub", node_id="hub-1", token="hub-token"),
    )

    monkeypatch.setattr(tool_bridge_module, "is_accepting_new_work", lambda: True)
    monkeypatch.setattr(tool_bridge_module, "SkillManager", _FakeSkillManager)
    monkeypatch.setattr(tool_bridge_module, "SqliteSkillRegistry", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(tool_bridge_module, "attach_http_trace_headers", lambda _req, _resp: "trace-123")
    monkeypatch.setattr(tool_bridge_module, "get_directory", lambda: _FakeDirectory())
    monkeypatch.setattr(tool_bridge_module, "get_hub_link_manager", lambda: _FakeLinkManager())
    tool_bridge_module._SNAPSHOT_UNAVAILABLE_CACHE.clear()

    body = tool_bridge_module.ToolCall(
        tool="subnet_env:get_snapshot",
        arguments={"webspace_id": "desktop", "target_node_id": "member-1"},
    )
    first = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=ctx))
    second = asyncio.run(tool_bridge_module.call_tool(body, SimpleNamespace(headers={}), Response(), ctx=ctx))

    assert first["ok"] is True
    assert first["degraded"] is True
    assert second["ok"] is True
    assert second["result"]["cached"] is True
    assert rpc_calls == 1


def test_dev_role_simulation_is_admitted_only_for_dev_webspaces() -> None:
    body = tool_bridge_module.ToolCall(
        tool="sample:list",
        context={
            "webspace_id": "desktop-dev",
            "dev_role_simulation": {
                "schema": "adaos.dev_role_simulation.v1",
                "role": "guest",
            },
        },
    )

    admitted = tool_bridge_module._admit_dev_role_simulation(body, dev_webspace=True)

    assert admitted.context["dev_role_simulation"] == {
        "schema": "adaos.dev_role_simulation.v1",
        "role": "guest",
        "verified": True,
    }
    with pytest.raises(HTTPException) as error:
        tool_bridge_module._admit_dev_role_simulation(body, dev_webspace=False)
    assert error.value.status_code == 403


def test_dev_role_simulation_applies_role_permission_ceiling() -> None:
    body = tool_bridge_module.ToolCall(
        tool="sample:save",
        context={
            "dev_role_simulation": {
                "schema": "adaos.dev_role_simulation.v1",
                "role": "guest",
                "verified": True,
            },
        },
    )

    tool_bridge_module._enforce_dev_role_simulation_effects(body, read_only=True)
    with pytest.raises(HTTPException) as error:
        tool_bridge_module._enforce_dev_role_simulation_effects(body, read_only=False)
    assert error.value.detail["error"] == "dev_role_simulation_denied"
