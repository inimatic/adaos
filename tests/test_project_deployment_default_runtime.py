from __future__ import annotations

import asyncio
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.services.agent_context import get_ctx
from adaos.services.distributed_runtime import (
    SkillToolTopologyAdapter,
    get_distributed_runtime,
    register_distributed_runtime,
    register_service_invocation_receiver,
    register_topology_phase_receiver,
)
from adaos.services.project_deployment import (
    get_project_deployment_runtime,
    register_local_deployment_receiver,
    register_project_deployment_authority,
    register_project_deployment_runtime,
)
from adaos.services.project_deployment import default_runtime
from adaos.services.project_deployment.default_runtime import (
    AdaOSComponentLifecycleHooks,
    CachedReleaseProvider,
    LazyReleaseProvider,
    configure_default_distributed_runtimes,
    deployment_runtime_inventory_payload,
    local_node_inventory_record,
)


@pytest.mark.parametrize("reason", ["deleted", "revoked", "denied", "expired"])
def test_addressed_member_inventory_observes_existing_link_access_owner(monkeypatch, reason):
    from adaos.services import access_links
    from adaos.services.subnet import link_manager

    ctx = get_ctx()
    calls = []
    def denied(kind, node_id):
        calls.append((kind, node_id))
        return False, reason
    monkeypatch.setattr(access_links, "authorize_link", denied)
    monkeypatch.setattr(link_manager, "peek_member_deployment_snapshot",
        lambda *_: pytest.fail("departed member must not be a route candidate"))
    assert default_runtime._addressed_member_snapshot(ctx, "departed-node") is None
    assert calls == [("member", "departed-node")]
    witness = {"node_id": "current-node", "node_snapshot": {}}
    monkeypatch.setattr(access_links, "authorize_link", lambda kind, node_id: (True, None))
    monkeypatch.setattr(link_manager, "peek_member_deployment_snapshot", lambda _: witness)
    assert default_runtime._addressed_member_snapshot(ctx, "current-node") is witness


def test_cached_release_provider_fetches_and_verifies_missing_packages() -> None:
    package = SimpleNamespace(digest="sha256:" + "a" * 64, key="skill:demo")
    plan = SimpleNamespace(packages=(package,))

    class Repository:
        cached = None

        def get_release(self, _project_id: str, _release_digest: str):
            if self.cached is None:
                raise FileNotFoundError
            return self.cached

        def put_release(self, value):
            self.cached = value

    class PackageStore:
        data = None

        def read(self, _digest: str) -> bytes:
            if self.data is None:
                raise FileNotFoundError
            return self.data

        def put(self, data: bytes, *, expected_digest: str):
            assert expected_digest == package.digest
            self.data = data
            return SimpleNamespace(ref=package)

    class Remote:
        def get_release(self, _project_id: str, _release_digest: str):
            return plan

        def fetch_package(self, requested):
            assert requested is package
            return b"verified-package"

    provider = CachedReleaseProvider(
        Repository(), fallback=Remote(), package_store=PackageStore()
    )

    assert provider.get_release("demo", "sha256:" + "b" * 64) is plan
    assert provider.read_package(package.digest) == b"verified-package"
    assert provider.fetch_package(package) == b"verified-package"


def test_lazy_release_provider_retries_factory_after_startup_failure() -> None:
    attempts = 0
    remote = SimpleNamespace(
        get_release=lambda project_id, digest: (project_id, digest),
        fetch_package=lambda package: package,
    )

    def factory():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("credentials are not ready")
        return remote

    provider = LazyReleaseProvider(factory)

    with pytest.raises(RuntimeError, match="credentials are not ready"):
        provider.get_release("demo", "sha256:" + "b" * 64)

    assert provider.get_release("demo", "sha256:" + "b" * 64) == (
        "demo",
        "sha256:" + "b" * 64,
    )
    assert attempts == 2


def test_default_release_fallback_defers_root_registry_initialization(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []
    remote = SimpleNamespace(
        get_release=lambda project_id, digest: (project_id, digest),
        fetch_package=lambda package: package,
    )

    class RootService:
        def __init__(self, *, ctx):
            calls.append(("service", ctx))

        def artifact_release_repository(self, *, role, config):
            calls.append((role, config))
            return remote

    ctx = SimpleNamespace(config=SimpleNamespace(node_id="node-home"))
    monkeypatch.setattr("adaos.services.root.service.RootDeveloperService", RootService)

    provider = default_runtime._default_release_fallback(ctx)

    assert calls == []
    assert provider.get_release("demo", "sha256:" + "c" * 64) == (
        "demo",
        "sha256:" + "c" * 64,
    )
    assert calls == [("service", ctx), ("hub", ctx.config)]


def test_async_bridge_runs_when_activation_is_called_from_an_event_loop() -> None:
    async def invoke() -> str:
        return default_runtime._run_async_from_sync(asyncio.sleep(0, result="ready"))

    assert asyncio.run(invoke()) == "ready"


@pytest.mark.parametrize("service_only,reason,expected_ok", [
    (True, "service_process_owns_handlers", True),
    (False, "service_process_owns_handlers", False),
    (True, "reactivation_preflight_no_in_process_handlers", False),
])
def test_service_reload_gate_requires_explicit_exact_service_receipt(
    monkeypatch, service_only, reason, expected_ok
) -> None:
    async def reload(_self, _root, name, **kwargs):
        assert name == "isolated_service"
        assert kwargs == {"expected_version": "1.0.1", "expected_slot": "A"}
        return {"ok": False, "service_process_only": service_only, "reason": reason,
                "service_readiness_verified": False, "handlers": []}

    monkeypatch.setattr("adaos.services.skills_loader_importlib.ImportlibSkillsLoader.reload_skill_handlers", reload)
    ctx = SimpleNamespace(paths=SimpleNamespace(skills_dir=lambda: Path("unused")))
    receipt = AdaOSComponentLifecycleHooks(ctx)._reload_skill_handlers(
        "isolated_service", version="1.0.1", slot="A"
    )
    assert receipt["ok"] is expected_ok
    assert receipt["service_readiness_verified"] is False
    assert receipt["handlers"] == []


@pytest.mark.parametrize("readmission", [False, True])
def test_skill_component_activation_reloads_live_handlers(monkeypatch, readmission) -> None:
    events: list[tuple[str, str]] = []
    manifest_digest = "sha256:" + "a" * 64

    class Manager:
        def prepare_runtime(
            self,
            component_id: str,
            *,
            version_override: str,
            run_tests: bool,
            package_digest: str | None,
            package_manifest_digest: str | None,
            allow_deactivated: bool = False,
        ) -> SimpleNamespace:
            events.append(("prepare", f"{component_id}:{version_override}"))
            assert run_tests is False
            assert package_digest == "sha256:" + "b" * 64
            assert package_manifest_digest == manifest_digest
            assert allow_deactivated is readmission
            return SimpleNamespace(slot="B")

        def activate_runtime(
            self,
            component_id: str,
            *,
            version: str,
            slot: str | None = None,
            package_digest: str | None = None,
            package_manifest_digest: str | None = None,
        ) -> str:
            events.append(("slot", f"{component_id}:{version}"))
            assert slot == "B"
            assert package_digest == "sha256:" + "b" * 64
            assert package_manifest_digest == manifest_digest
            return "B"

    monkeypatch.setattr(AdaOSComponentLifecycleHooks, "_skill_manager", lambda _self: Manager())
    monkeypatch.setattr(AdaOSComponentLifecycleHooks, "_reviewed_retirement_readmission", lambda *_args: readmission)
    monkeypatch.setattr(default_runtime, "runtime_mutation_lease", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_reload_skill_handlers",
        lambda _self, component_id, **_kwargs: (
            events.append(("handlers", component_id))
            or {"ok": True, "handlers": ["handlers/main.py"]}
        ),
    )
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_publish_skill_activation",
        lambda _self, component_id, **_kwargs: (
            events.append(("event", component_id)) or {"emitted": True}
        ),
    )
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_converge_skill_service",
        lambda _self, component_id: (
            events.append(("converge", component_id))
            or {"managed": True, "requested": True}
        ),
    )
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_wait_for_skill_service_ready",
        lambda _self, component_id, **_kwargs: (
            events.append(("service", component_id))
            or {"managed": True, "ready": True}
        ),
    )
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(lambda _component_id: {"managed": False, "ready": True}),
    )

    receipt = AdaOSComponentLifecycleHooks(SimpleNamespace()).activate(
        kind="skill",
        component_id="media_center_skill",
        version="0.8.23",
        package_digest="sha256:" + "b" * 64,
        manifest_digest=manifest_digest,
    )

    assert events == [
        ("prepare", "media_center_skill:0.8.23"),
        ("slot", "media_center_skill:0.8.23"),
        ("handlers", "media_center_skill"),
        ("event", "media_center_skill"),
        ("converge", "media_center_skill"),
        ("service", "media_center_skill"),
    ]
    assert receipt["slot"] == "B"
    assert receipt["handler_reload"]["ok"] is True
    assert receipt["activation_event"]["emitted"] is True
    assert receipt["service_convergence"]["requested"] is True
    assert receipt["service"]["ready"] is True
    assert receipt["manifest_digest"] == manifest_digest


@pytest.mark.parametrize("marker,locked_digest,expected", [
    ({}, "sha256:exact", False),
    ({"reason": "project_deployment_removed", "source": "project_deployment", "status": "removed", "deactivated": True}, "sha256:exact", True),
    ({"reason": "project_deployment_removed", "source": "project_deployment", "status": "removed", "deactivated": True}, "sha256:other", False),
    ({"reason": "runtime_safety", "source": "project_deployment", "status": "removed", "deactivated": True}, "sha256:exact", False),
    ({"reason": "project_deployment_removed", "source": "user", "status": "removed", "deactivated": True}, "sha256:exact", False),
    ({"reason": "project_deployment_removed", "source": "project_deployment", "status": "removed", "deactivated": True, "transient": True}, "sha256:exact", False),
    ({"reason": "project_deployment_removed", "source": "project_deployment", "status": "quarantined", "deactivated": True}, "sha256:exact", False),
])
def test_retired_runtime_readmission_requires_exact_committed_workspace(monkeypatch, tmp_path, marker, locked_digest, expected):
    from adaos.services.skill.runtime_env import SkillRuntimeEnvironment

    monkeypatch.setattr(SkillRuntimeEnvironment, "read_deactivation", lambda _self: marker)
    monkeypatch.setattr("adaos.services.artifact_pipeline.trial_activation.load_workspace_lock",
                        lambda _path: SimpleNamespace(components=[SimpleNamespace(key="skill:demo", digest=locked_digest)]))
    paths = SimpleNamespace(skills_dir=lambda: tmp_path / "skills", workspace_dir=lambda: tmp_path)
    hooks = AdaOSComponentLifecycleHooks(SimpleNamespace(paths=paths))
    assert hooks._reviewed_retirement_readmission("demo", "sha256:exact") is expected
    assert hooks._reviewed_retirement_readmission("other", "sha256:exact") is False
    assert hooks._reviewed_retirement_readmission("demo", None) is False
    monkeypatch.setattr("adaos.services.artifact_pipeline.trial_activation.load_workspace_lock", lambda _path: None)
    assert hooks._reviewed_retirement_readmission("demo", "sha256:exact") is False


def test_project_deployment_converges_service_skill_inline(monkeypatch) -> None:
    calls: list[tuple[str, object]] = []

    class Supervisor:
        def ensure_discovered(self, *, force: bool = False) -> None:
            calls.append(("discover", force))

        def list(self) -> list[str]:
            return ["media_library_agent"]

        async def restart(self, name: str) -> None:
            calls.append(("restart", name))

    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_workspace_skill_requires_service",
        lambda _self, _component_id: True,
    )
    monkeypatch.setattr(
        "adaos.services.skill.service_supervisor.get_service_supervisor",
        lambda: Supervisor(),
    )

    receipt = AdaOSComponentLifecycleHooks(SimpleNamespace())._converge_skill_service(
        "media_library_agent"
    )

    assert calls == [("discover", True), ("restart", "media_library_agent")]
    assert receipt == {
        "managed": True,
        "requested": True,
        "operation": "restart",
        "owner": "project_deployment",
    }


def test_skill_component_activation_fails_when_live_handlers_do_not_activate(monkeypatch) -> None:
    class Manager:
        def activate_runtime(
            self,
            _component_id: str,
            *,
            version: str,
            package_digest: str | None = None,
            package_manifest_digest: str | None = None,
        ) -> str:
            assert package_digest is None
            assert package_manifest_digest is None
            return "A"

    monkeypatch.setattr(AdaOSComponentLifecycleHooks, "_skill_manager", lambda _self: Manager())
    monkeypatch.setattr(default_runtime, "runtime_mutation_lease", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_reload_skill_handlers",
        lambda _self, _component_id, **_kwargs: {
            "ok": False,
            "reason": "runtime_safety_validation_failed",
        },
    )

    with pytest.raises(RuntimeError, match="skill_handler_reload_failed") as error:
        AdaOSComponentLifecycleHooks(SimpleNamespace()).activate(
            kind="skill",
            component_id="media_center_skill",
            version="0.8.23",
        )
    assert isinstance(error.value.__cause__, RuntimeError)
    assert str(error.value.__cause__) == "runtime_safety_validation_failed"


def test_skill_component_activation_reports_runtime_stage(monkeypatch) -> None:
    class Manager:
        def activate_runtime(self, *_args, **_kwargs) -> str:
            raise RuntimeError("candidate smoke import failed")

    monkeypatch.setattr(AdaOSComponentLifecycleHooks, "_skill_manager", lambda _self: Manager())
    monkeypatch.setattr(default_runtime, "runtime_mutation_lease", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(lambda _component_id: {"managed": False, "ready": True}),
    )

    with pytest.raises(RuntimeError, match="skill_runtime_activation_failed") as error:
        AdaOSComponentLifecycleHooks(SimpleNamespace()).activate(
            kind="skill",
            component_id="media_library_agent",
            version="0.6.20",
        )
    assert isinstance(error.value.__cause__, RuntimeError)
    assert str(error.value.__cause__) == "candidate smoke import failed"


def test_skill_component_activation_preserves_specific_runtime_code(monkeypatch) -> None:
    class Manager:
        def activate_runtime(self, *_args, **_kwargs) -> str:
            raise RuntimeError("skill_runtime_dependency_install_failed")

    monkeypatch.setattr(AdaOSComponentLifecycleHooks, "_skill_manager", lambda _self: Manager())
    monkeypatch.setattr(default_runtime, "runtime_mutation_lease", lambda *_args, **_kwargs: nullcontext())
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(lambda _component_id: {"managed": False, "ready": True}),
    )

    with pytest.raises(RuntimeError, match="skill_runtime_dependency_install_failed"):
        AdaOSComponentLifecycleHooks(SimpleNamespace()).activate(
            kind="skill",
            component_id="media_library_agent",
            version="0.6.20",
        )


def test_skill_service_activation_waits_for_new_process_spec(monkeypatch) -> None:
    hooks = AdaOSComponentLifecycleHooks(SimpleNamespace())
    observations = iter(
        (
            {
                "managed": True,
                "ready": False,
                "running": True,
                "process_spec_matches": False,
                "pid": 10,
                "process_observed_at": 2.0,
            },
            {
                "managed": True,
                "ready": True,
                "running": True,
                "process_spec_matches": True,
                "health_ok": True,
                "pid": 11,
                "process_observed_at": 3.0,
            },
        )
    )
    monkeypatch.setenv("ADAOS_PROJECT_SERVICE_ACTIVATION_TIMEOUT_S", "5")
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(lambda _component_id: next(observations)),
    )
    monkeypatch.setattr(default_runtime, "_sleep", lambda _seconds: None)

    receipt = hooks._wait_for_skill_service_ready(
        "media_library_agent",
        previous={
            "managed": True,
            "ready": True,
            "running": True,
            "pid": 10,
            "process_observed_at": 1.0,
        },
    )

    assert receipt["ready"] is True
    assert receipt["process_spec_matches"] is True
    assert receipt["restart_required"] is True
    assert receipt["restart_observed"] is True


def test_skill_service_activation_does_not_accept_old_ready_process(monkeypatch) -> None:
    hooks = AdaOSComponentLifecycleHooks(SimpleNamespace())
    observations = iter(
        (
            {
                "managed": True,
                "ready": True,
                "running": True,
                "process_spec_matches": True,
                "health_ok": True,
                "pid": 10,
                "process_observed_at": 1.0,
            },
            {
                "managed": True,
                "ready": True,
                "running": True,
                "process_spec_matches": True,
                "health_ok": True,
                "pid": 12,
                "process_observed_at": 2.0,
            },
        )
    )
    monkeypatch.setenv("ADAOS_PROJECT_SERVICE_ACTIVATION_TIMEOUT_S", "5")
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(lambda _component_id: next(observations)),
    )
    monkeypatch.setattr(default_runtime, "_sleep", lambda _seconds: None)

    receipt = hooks._wait_for_skill_service_ready(
        "media_library_agent",
        previous={
            "managed": True,
            "ready": True,
            "running": True,
            "pid": 10,
            "process_observed_at": 1.0,
        },
    )

    assert receipt["pid"] == 12
    assert receipt["restart_observed"] is True


def test_skill_service_activation_ignores_poll_timestamp_as_process_identity(monkeypatch) -> None:
    hooks = AdaOSComponentLifecycleHooks(SimpleNamespace())
    observations = iter(
        (
            {
                "managed": True,
                "ready": True,
                "running": True,
                "process_spec_matches": True,
                "health_ok": True,
                "pid": 10,
                "process_observed_at": 2.0,
            },
            {
                "managed": True,
                "ready": True,
                "running": True,
                "process_spec_matches": True,
                "health_ok": True,
                "pid": 11,
                "process_observed_at": 3.0,
            },
        )
    )
    monkeypatch.setenv("ADAOS_PROJECT_SERVICE_ACTIVATION_TIMEOUT_S", "5")
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(lambda _component_id: next(observations)),
    )
    monkeypatch.setattr(default_runtime, "_sleep", lambda _seconds: None)

    receipt = hooks._wait_for_skill_service_ready(
        "media_library_agent",
        previous={
            "managed": True,
            "ready": True,
            "running": True,
            "pid": 10,
            "process_observed_at": 1.0,
        },
    )

    assert receipt["pid"] == 11
    assert receipt["restart_observed"] is True


def test_skill_service_activation_requires_identity_when_running_pid_is_missing() -> None:
    assert (
        AdaOSComponentLifecycleHooks._service_restart_observed(
            {"managed": True, "running": True, "pid": None},
            {"managed": True, "running": True, "pid": 11},
        )
        is False
    )


def test_skill_service_activation_fails_when_new_process_never_converges(monkeypatch) -> None:
    hooks = AdaOSComponentLifecycleHooks(SimpleNamespace())
    clock = iter((0.0, 0.0, 6.0))
    monkeypatch.setenv("ADAOS_PROJECT_SERVICE_ACTIVATION_TIMEOUT_S", "5")
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        staticmethod(
            lambda _component_id: {
                "managed": True,
                "ready": False,
                "running": True,
                "process_spec_matches": False,
            }
        ),
    )
    monkeypatch.setattr(default_runtime, "_monotonic", lambda: next(clock))
    monkeypatch.setattr(default_runtime, "_sleep", lambda _seconds: None)

    with pytest.raises(RuntimeError, match="did not converge"):
        hooks._wait_for_skill_service_ready("media_library_agent")


def test_missing_declared_service_is_not_accepted_as_non_service(
    tmp_path,
    monkeypatch,
) -> None:
    skill_root = tmp_path / "skills" / "media_library_agent"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        "name: media_library_agent\nversion: 1.0.0\nruntime:\n  kind: service\n",
        encoding="utf-8",
    )
    hooks = AdaOSComponentLifecycleHooks(
        SimpleNamespace(paths=SimpleNamespace(skills_dir=lambda: tmp_path / "skills"))
    )

    class Supervisor:
        def ensure_discovered(self, *, force: bool) -> None:
            assert force is False

        def status(self, component_id: str, *, check_health: bool):
            assert component_id == "media_library_agent"
            assert check_health is True
            return None

    from adaos.services.skill import service_supervisor

    monkeypatch.setattr(service_supervisor, "get_service_supervisor", lambda: Supervisor())

    status = hooks._service_activation_status("media_library_agent")

    assert status == {
        "managed": True,
        "ready": False,
        "reason": "service_not_discovered",
    }


def test_in_process_skill_status_does_not_run_service_discovery(
    tmp_path,
    monkeypatch,
) -> None:
    skill_root = tmp_path / "skills" / "media_center_skill"
    skill_root.mkdir(parents=True)
    (skill_root / "skill.yaml").write_text(
        "name: media_center_skill\nversion: 1.0.0\nruntime:\n  python: '3.11'\n",
        encoding="utf-8",
    )
    hooks = AdaOSComponentLifecycleHooks(
        SimpleNamespace(paths=SimpleNamespace(skills_dir=lambda: tmp_path / "skills"))
    )

    from adaos.services.skill import service_supervisor

    monkeypatch.setattr(
        service_supervisor,
        "get_service_supervisor",
        lambda: pytest.fail("in-process skills must not run service discovery"),
    )

    assert hooks._service_activation_status("media_center_skill") == {
        "managed": False,
        "ready": True,
        "reason": "not_a_service_skill",
    }


def test_skill_health_requires_exact_activated_package_manifest(monkeypatch) -> None:
    expected = "sha256:" + "a" * 64

    class Manager:
        def active_runtime_package_identity(self, component_id: str) -> dict[str, str]:
            assert component_id == "media_library_agent"
            return {
                "package_digest": "sha256:" + "c" * 64,
                "package_manifest_digest": "sha256:" + "b" * 64,
            }

    hooks = AdaOSComponentLifecycleHooks(SimpleNamespace())
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_skill_manager",
        lambda _self: Manager(),
    )
    monkeypatch.setattr(
        AdaOSComponentLifecycleHooks,
        "_service_activation_status",
        lambda _self, _component_id: {"ready": True},
    )
    monkeypatch.setattr(
        default_runtime,
        "resolve_active_version",
        lambda _component_id, **_kwargs: "1.0.0",
    )

    health = hooks.health(
        kind="skill",
        component_id="media_library_agent",
        version="1.0.0",
        manifest_digest=expected,
    )

    assert health["ready"] is False
    assert health["exact_runtime"] is False
    assert health["expected_manifest_digest"] == expected


def test_default_runtimes_share_durable_store_and_publish_local_inventory(
    monkeypatch, tmp_path: Path
) -> None:
    ctx = get_ctx()
    object.__setattr__(
        ctx,
        "config",
        SimpleNamespace(
            node_id="node-local",
            subnet_id="subnet-home",
            role="hub",
            token="test-token",
            hub_cert_path=lambda: tmp_path / "hub.crt",
            hub_key_path=lambda: tmp_path / "hub.key",
            ca_cert_path=lambda: tmp_path / "ca.crt",
        ),
    )
    monkeypatch.setenv("ADAOS_NODE_DEPLOYMENT_URL", "http://192.0.2.10:8778")
    release_fallback = SimpleNamespace()
    monkeypatch.setattr(
        default_runtime,
        "_default_release_fallback",
        lambda _ctx: release_fallback,
    )

    configured = configure_default_distributed_runtimes(ctx, authoritative=False)
    deployment = get_project_deployment_runtime()
    distributed = get_distributed_runtime()
    payload = deployment_runtime_inventory_payload(ctx)
    node = local_node_inventory_record(ctx)

    assert configured["configured"] is True
    assert deployment.store.root.parent == distributed.deployment_store.root.parent
    assert node.node_id == "node-local"
    assert node.trust_state == "trusted"
    assert "project.activate" in node.capabilities
    assert node.endpoints[0].role == "deployment"
    assert payload["protocols"]["distributed_topology"] == "1"
    assert isinstance(distributed.topology_adapter, SkillToolTopologyAdapter)
    assert distributed.service_invoker is not None
    assert deployment.admission_policy is not None
    assert deployment.releases.fallback is release_fallback
    from adaos.services.applications import (
        get_application_service,
        get_stable_source_publisher,
        register_application_executor,
        register_application_distribution_service_factory,
        register_application_operation_publisher,
        register_development_report_service_factory,
        register_stable_source_publisher,
    )
    from adaos.services.applications.deployment_executor import ApplicationDeploymentExecutor

    assert isinstance(
        get_application_service(Path(ctx.paths.state_dir())).executor,
        ApplicationDeploymentExecutor,
    )
    assert callable(get_stable_source_publisher())

    register_application_executor(None)
    register_application_operation_publisher(None)
    register_application_distribution_service_factory(None)
    register_development_report_service_factory(None)
    register_stable_source_publisher(None)
    register_project_deployment_authority(None)
    register_project_deployment_runtime(None)
    register_distributed_runtime(None)
    register_local_deployment_receiver(None)
    register_topology_phase_receiver(None)
    register_service_invocation_receiver(None)


def test_node_config_is_loaded_for_cli_context(monkeypatch) -> None:
    ctx = get_ctx()
    previous = getattr(ctx, "config", None)
    loaded = SimpleNamespace(
        node_id="node-cli",
        subnet_id="subnet-cli",
        role="member",
        token="test-token",
    )
    object.__setattr__(ctx, "config", None)
    monkeypatch.setattr("adaos.services.node_config.load_config", lambda *, ctx: loaded)

    try:
        assert default_runtime._node_config(ctx) is loaded
        assert ctx.config is loaded
    finally:
        object.__setattr__(ctx, "config", previous)


def test_inventory_capacity_uses_stable_physical_totals(monkeypatch) -> None:
    ctx = get_ctx()
    disk_samples = iter((
        SimpleNamespace(total=2_000_000_000, free=900_000_000),
        SimpleNamespace(total=2_000_000_000, free=700_000_000),
    ))
    memory_samples = iter((
        SimpleNamespace(total=8 * 1024 * 1024 * 1024, available=5 * 1024 * 1024 * 1024),
        SimpleNamespace(total=8 * 1024 * 1024 * 1024, available=3 * 1024 * 1024 * 1024),
    ))
    monkeypatch.setattr(default_runtime.shutil, "disk_usage", lambda _path: next(disk_samples))

    import psutil

    monkeypatch.setattr(psutil, "virtual_memory", lambda: next(memory_samples))

    first = deployment_runtime_inventory_payload(ctx)["capacity"]
    second = deployment_runtime_inventory_payload(ctx)["capacity"]

    assert first == second
    assert first["storage_bytes"] == 2_000_000_000
    assert first["memory_mb"] == 8 * 1024
