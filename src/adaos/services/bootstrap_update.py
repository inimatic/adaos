from __future__ import annotations

# Files in these lists affect root-launched bootstrap, supervisor, and sidecar
# behavior and therefore require root promotion only after the prepared slot has
# already been validated.
SUPERVISOR_BOOTSTRAP_PATHS: tuple[str, ...] = (
    "pyproject.toml",
    "src/adaos/build_info.py",
    "src/adaos/apps/supervisor.py",
    "src/adaos/services/process_resource_policy.py",
    "src/adaos/services/runtime_boot_progress.py",
    "src/adaos/adapters/db/access_link_store.py",
    "src/adaos/apps/supervisor_runtime/__init__.py",
    "src/adaos/apps/supervisor_runtime/api.py",
    "src/adaos/apps/supervisor_runtime/config.py",
    "src/adaos/apps/supervisor_runtime/event_publisher.py",
    "src/adaos/apps/supervisor_runtime/memory.py",
    "src/adaos/apps/supervisor_runtime/monitoring.py",
    "src/adaos/apps/supervisor_runtime/process.py",
    "src/adaos/apps/supervisor_runtime/recovery.py",
    "src/adaos/apps/supervisor_runtime/routes.py",
    "src/adaos/apps/supervisor_runtime/status.py",
    "src/adaos/apps/supervisor_runtime/update_execution.py",
    "src/adaos/apps/supervisor_runtime/update_reconciliation.py",
    "src/adaos/apps/supervisor_runtime/update_state.py",
    "src/adaos/apps/supervisor_runtime/watchdog_status.py",
    "src/adaos/apps/api/server.py",
    "src/adaos/apps/api/node_api.py",
    "src/adaos/apps/api/auth.py",
    "src/adaos/apps/bootstrap.py",
    "src/adaos/apps/cli/commands/api.py",
    "src/adaos/services/agent_context.py",
    "src/adaos/services/bootstrap.py",
    "src/adaos/services/bootstrap_runtime/__init__.py",
    "src/adaos/services/bootstrap_runtime/boot_sequence.py",
    "src/adaos/services/bootstrap_runtime/hub_route_proxy.py",
    "src/adaos/services/bootstrap_runtime/lifecycle.py",
    "src/adaos/services/bootstrap_runtime/nats_bridge.py",
    "src/adaos/services/bootstrap_runtime/nats_credentials.py",
    "src/adaos/services/bootstrap_runtime/nats_root_runtime.py",
    "src/adaos/services/bootstrap_runtime/nats_transport_runtime.py",
    "src/adaos/services/bootstrap_runtime/route_tunnel_runtime.py",
    "src/adaos/services/bootstrap_runtime/root_transport.py",
    "src/adaos/services/bootstrap_runtime/status_policy.py",
    "src/adaos/services/bootstrap_runtime/status_watchdog.py",
    "src/adaos/services/bootstrap_runtime/transport_cleanup.py",
    "src/adaos/services/bounded_io.py",
    "src/adaos/services/browser_assets.py",
    "src/adaos/services/core_slots.py",
    "src/adaos/services/core_update.py",
    "src/adaos/services/core_update_admission.py",
    "src/adaos/services/source_policy.py",
    "src/adaos/services/release_compatibility.py",
    "src/adaos/services/core_update_policy.py",
    "src/adaos/services/media_core.py",
    "src/adaos/services/node_config.py",
    "src/adaos/services/realtime_sidecar.py",
    "src/adaos/services/realtime_rtc.py",
    "src/adaos/services/realtime_root_route.py",
    "src/adaos/services/realtime_companion_launcher.py",
    "src/adaos/services/realtime_runtime_binding.py",
    "src/adaos/services/realtime_ingress.py",
    "src/adaos/services/realtime_rtc_control.py",
    "src/adaos/services/yjs/sidecar_authority.py",
    "src/adaos/services/yjs/sidecar_authority_checkpoint.py",
    "src/adaos/services/isolated_media_reader.py",
    "src/adaos/services/bootstrap_runtime/media_reader_worker.py",
    "src/adaos/services/root/memory_profile_sync.py",
    "src/adaos/services/runtime_environment.py",
    "src/adaos/services/runtime_paths.py",
    "src/adaos/services/supervisor_memory.py",
    "src/adaos/services/webui_contract.py",
    "src/adaos/services/scenario/webspace_components/__init__.py",
    "src/adaos/services/scenario/webspace_components/cache.py",
    "src/adaos/services/scenario/webspace_components/builder_publication.py",
    "src/adaos/services/scenario/webspace_components/materialization.py",
    "src/adaos/services/scenario/webspace_components/materialization_runtime.py",
    "src/adaos/services/scenario/webspace_components/projections.py",
    "src/adaos/services/scenario/webspace_components/rebuild.py",
    "src/adaos/services/scenario/webspace_components/resolution.py",
    "src/adaos/services/scenario/webspace_components/recovery.py",
    "src/adaos/services/scenario/webspace_components/scenario_switching.py",
    "src/adaos/services/scenario/webspace_components/skill_catalog.py",
    "src/adaos/services/scenario/webspace_components/state.py",
    "src/adaos/services/scenario/webspace_components/task_scheduling.py",
)

SIDECAR_CONTROLLED_PATHS: tuple[str, ...] = (
    "src/adaos/services/process_resource_policy.py",
    "src/adaos/services/realtime_sidecar.py",
    "src/adaos/services/realtime_rtc.py",
    "src/adaos/services/realtime_root_route.py",
    "src/adaos/services/realtime_companion_launcher.py",
    "src/adaos/services/realtime_runtime_binding.py",
    "src/adaos/services/isolated_media_reader.py",
    "src/adaos/services/bootstrap_runtime/media_reader_worker.py",
    "src/adaos/services/bounded_io.py",
    "src/adaos/services/env_policy.py",
    "src/adaos/services/log_redaction.py",
    "src/adaos/services/media_core.py",
    "src/adaos/services/media_indexer_library.py",
    "src/adaos/services/nats_config.py",
    "src/adaos/services/nats_errors.py",
    "src/adaos/services/nats_ws_transport.py",
    "src/adaos/services/node_runtime_state.py",
    "src/adaos/services/runtime_dotenv.py",
    "src/adaos/services/runtime_paths.py",
    "src/adaos/services/runtime_topology.py",
    "src/adaos/services/zone_hosts.py",
)

UPDATE_CONTROL_PATHS: tuple[str, ...] = (
    "src/adaos/adapters/git/process.py",
    "src/adaos/domain/release_source.py",
    "tools/recover-node-update.sh",
    "src/adaos/apps/autostart_runner.py",
    "src/adaos/apps/core_update_apply.py",
    "src/adaos/apps/core_update_root_promote.py",
    "src/adaos/apps/cli/commands/node.py",
    "src/adaos/services/autostart.py",
    "src/adaos/services/bootstrap_update.py",
    "src/adaos/services/node_display.py",
    "src/adaos/services/runtime_refresh.py",
    "src/adaos/services/self_hygiene.py",
    "src/adaos/services/scenario/webspace_runtime.py",
    "src/adaos/services/subnet/link_client.py",
    "src/adaos/services/subnet/link_manager.py",
    "src/adaos/apps/cli/commands/setup.py",
    "src/adaos/apps/cli/commands/skill.py",
)

RUNTIME_SKILL_CONTROL_PATHS: tuple[str, ...] = (
    "src/adaos/domain/__init__.py",
    "src/adaos/domain/application.py",
    "src/adaos/domain/application_setup.py",
    "src/adaos/domain/artifact_release.py",
    "src/adaos/domain/conversation.py",
    "src/adaos/domain/development_report.py",
    "src/adaos/domain/distributed_operations.py",
    "src/adaos/domain/distributed_runtime.py",
    "src/adaos/domain/event_envelope.py",
    "src/adaos/domain/execution.py",
    "src/adaos/domain/ownership.py",
    "src/adaos/domain/personalization_access.py",
    "src/adaos/domain/project_events.py",
    "src/adaos/domain/projection_keys.py",
    "src/adaos/domain/projection_record.py",
    "src/adaos/domain/projection_subscription.py",
    "src/adaos/domain/provider_status.py",
    "src/adaos/domain/project_deployment.py",
    "src/adaos/domain/relational_storage.py",
    "src/adaos/domain/runtime_bindings.py",
    "src/adaos/domain/skill.py",
    "src/adaos/domain/skill_registry.py",
    "src/adaos/domain/types.py",
    "src/adaos/domain/workspace_manifest.py",
    "src/adaos/interpreter_data/rasa_nlu_service_skill/skill.yaml",
    "src/adaos/services/eventbus.py",
    "src/adaos/services/nlu/rasa_skill_installer.py",
    # Installed skill runtimes import SDK/service surfaces from the root
    # environment. If these paths drift from the active slot, skill tools can
    # pass core validation and still fail later with ImportError.
    "src/adaos/adapters/sdk/inproc_skill_context.py",
    "src/adaos/ports/skill_context.py",
    "src/adaos/sdk/core/_ctx.py",
    "src/adaos/sdk/core/decorators.py",
    "src/adaos/sdk/core/errors.py",
    "src/adaos/sdk/data/bus.py",
    "src/adaos/sdk/data/context.py",
    "src/adaos/sdk/data/device_access.py",
    "src/adaos/sdk/io/__init__.py",
    "src/adaos/sdk/io/context.py",
    "src/adaos/sdk/io/endpoint_audio.py",
    "src/adaos/sdk/io/media.py",
    "src/adaos/sdk/redevice.py",
    "src/adaos/services/endpoint_audio.py",
    "src/adaos/services/endpoint_router.py",
    "src/adaos/services/media_core.py",
    "src/adaos/services/skills_loader_importlib.py",
    "src/adaos/services/skill/activation.py",
    "src/adaos/services/skill/context.py",
    "src/adaos/services/skill/manager.py",
    "src/adaos/services/skill/runtime_env.py",
    "src/adaos/services/models/__init__.py",
    "src/adaos/services/models/artifacts.py",
    "src/adaos/services/status/hot_events.py",
    "src/adaos/services/workspace_registry.py",
)

BOOTSTRAP_CRITICAL_PATHS: tuple[str, ...] = tuple(
    dict.fromkeys(
        (
            *SUPERVISOR_BOOTSTRAP_PATHS,
            *SIDECAR_CONTROLLED_PATHS,
            *UPDATE_CONTROL_PATHS,
            *RUNTIME_SKILL_CONTROL_PATHS,
        )
    )
)


def core_runtime_inputs(source, *, include_native_component=False):
    """Enumerate the same Core code/resources for bootstrap and test identity."""
    import os
    import configparser
    from pathlib import Path
    source = Path(source).resolve()
    repo = source.parent.parent
    submodules = set()
    modules = repo / '.gitmodules'
    if modules.is_file():
        config = configparser.ConfigParser(interpolation=None)
        try:
            config.read_string(modules.read_text(encoding='utf-8'))
        except configparser.Error as exc:
            raise ValueError('core_source_integrity_submodule_config_invalid') from exc
        submodules = {(repo / config[section]['path']).absolute()
                      for section in config.sections() if 'path' in config[section]}
    excluded = {'__pycache__', '.git', '.pytest_cache', '.mypy_cache',
                '.ruff_cache', '.venv', 'node_modules'}
    for parent, directories, names in os.walk(source):
        # Android Node is an independently built/delivered native component in
        # this repository. Its Gradle/Kotlin/diagnostic trees are not Core Python
        # inputs; built-in Python integrations such as rhasspy/telegram are.
        if not include_native_component and Path(parent) == source / 'integrations':
            directories[:] = [name for name in directories if name != 'android-node']
        if Path(parent) == source / 'integrations' and any(
                (Path(parent) / name).absolute() not in submodules and (Path(parent) / name / '.git').exists()
                for name in directories):
            raise ValueError('core_source_integrity_submodule_config_required')
        directories[:] = sorted(name for name in directories if name not in excluded
                                and (Path(parent) / name).absolute() not in submodules)
        if any((Path(parent) / name).absolute() != (Path(parent) / name).resolve() for name in directories):
            raise ValueError('core_source_integrity_path_invalid')
        for name in sorted(names):
            if not name.endswith(('.pyc', '.pyo')):
                yield Path(parent) / name


def core_build_inputs(repo):
    from pathlib import Path
    root = Path(repo)
    yield from (root / name for name in ('pyproject.toml', 'uv.lock', '.gitmodules', '.github/release-compatibility.json'))
    yield from sorted((root / 'src/adaos/integrations').glob('*.sha'))


def bootstrap_comparison_paths(*repo_roots) -> tuple[str, ...]:
    """The root Supervisor and SDK must see the complete installed Core inputs.

    Entry-point lists alone miss newly imported helpers and data-driven ABI rules.
    Compare both trees so additions and removals are covered. Source integrations
    and generated interpreter/dependency caches have separate delivery owners.
    """
    from pathlib import Path
    paths = set(BOOTSTRAP_CRITICAL_PATHS) | {'uv.lock'}
    for repo in repo_roots:
        if repo is None:
            continue
        root = Path(repo)
        paths.update(path.relative_to(root).as_posix() for path in core_runtime_inputs(root / 'src/adaos'))
        paths.update(path.relative_to(root).as_posix() for path in core_build_inputs(root))
    return tuple(sorted(paths))
