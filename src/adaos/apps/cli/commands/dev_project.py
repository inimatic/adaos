from __future__ import annotations

import json
import time
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

import typer

from adaos.apps.cli.commands import project as project_cli
from adaos.domain.application import ApplicationContractError, ApplicationReleaseExpectation
from adaos.services.agent_context import get_ctx
from adaos.services.applications.registry_source_validation import ApplicationRecordFact
from adaos.services.artifact_pipeline.project_build import project_source_snapshot
from adaos.services.semver import bump_version
from adaos.sdk.developer import compositions


if TYPE_CHECKING:
    from adaos.services.builder.workspace import BuilderWorkspaceService
    from adaos.services.root.service import RootDeveloperService


app = typer.Typer(help="Manage complete Projects in the local DEV workspace.")


def _service() -> BuilderWorkspaceService:
    from adaos.services.builder.workspace import BuilderWorkspaceService

    return BuilderWorkspaceService.from_context()


def _root_service() -> RootDeveloperService:
    from adaos.services.root.service import RootDeveloperService

    return RootDeveloperService()


def _place_local_trial(
    candidate_id: str,
    *,
    webspace_id: str,
    actor_ref: str,
) -> dict[str, Any]:
    from adaos.sdk.builder.applications import place_local_trial

    return place_local_trial(
        candidate_id,
        webspace_id=webspace_id,
        actor_ref=actor_ref,
    )


def _registry_diagnostics() -> dict[str, Any]:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
    from adaos.services.project_deployment.store import ProjectDeploymentStore

    state = Path(get_ctx().paths.state_dir())
    result = ApplicationRegistryProjection(state).diagnostics()
    result["placement_observation"] = ActivationObservationIndex(ProjectDeploymentStore(state_dir=state)).diagnostics()
    return result


def _shared_registry_state() -> Path:
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        raise typer.BadParameter("Shared Application repair denied in this runtime.")
    ctx = get_ctx()
    owner = getattr(ctx, "authority_context", None) or ctx
    return Path(owner.paths.state_dir())


def _application_registry_owner():
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.store import ApplicationStore

    state = _shared_registry_state()
    return ApplicationRegistryProjection(state).navigation, ApplicationStore(state)


def _registry_release_target(application_id: str | None, release_digest: str | None,
                             application_fact: ApplicationRecordFact | None,
                             project_id: str | None) -> ApplicationReleaseExpectation | None:
    if application_fact is not None:
        if not application_id or release_digest is not None or project_id is not None:
            raise typer.BadParameter("Specify an Application ID and one Application fact.",
                                     param_hint="--application-id / --application-fact")
        return None
    try:
        target = ApplicationReleaseExpectation.optional(application_id, release_digest)
    except ApplicationContractError as exc:
        raise typer.BadParameter("Specify an Application ID and its sha256 release digest together.",
                                 param_hint="--application-id / --release-digest") from exc
    if target is not None and project_id is not None:
        raise typer.BadParameter("Choose one Project or one Application release.")
    return target


def _dev_workspace_root(service: BuilderWorkspaceService) -> Path:
    return service._dev_projects_root().parent


def _echo(payload: Any, *, json_output: bool) -> None:
    if json_output:
        typer.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    if isinstance(payload, Mapping):
        record = (
            payload.get("project")
            if isinstance(payload.get("project"), Mapping)
            else payload
        )
        project_id = str(record.get("project_id") or record.get("id") or "")
        status = str(record.get("status") or payload.get("status") or "")
        version = str(record.get("version") or "")
        suffix = " ".join(item for item in (version, status) if item)
        typer.echo(f"{project_id}{' ' + suffix if suffix else ''}")
        return
    for item in payload:
        project_id = str(item.get("id") or item.get("project_id") or "")
        version = str(item.get("version") or "")
        stage = str(item.get("stage") or "")
        typer.echo(" ".join(value for value in (project_id, version, stage) if value))


def _project(project_id: str) -> dict[str, Any]:
    try:
        return compositions.get(project_id)
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="project_id") from exc


def _snapshot(service: BuilderWorkspaceService, project_id: str) -> dict[str, Any]:
    root = _dev_workspace_root(service)
    return project_source_snapshot(
        project_dir=root / "projects" / project_id,
        workspace_root=root,
    )


def _occupied_project_versions(workspace_root: Path, project_id: str) -> set[str]:
    _, artifact_root = project_cli._roots(workspace_root)
    repository = project_cli.ReleaseRepository(artifact_root / "release-cache")
    return set(repository.release_digests_by_version(project_id))


def _next_available_project_version(
    current: str,
    bump_index: int,
    occupied: set[str],
) -> tuple[str, list[str]]:
    candidate = bump_version(current, bump_index)
    skipped: list[str] = []
    while candidate in occupied:
        skipped.append(candidate)
        candidate = bump_version(candidate, bump_index)
    return candidate, skipped


def _echo_candidate(payload: Mapping[str, Any], *, json_output: bool) -> None:
    if json_output:
        _echo(payload, json_output=True)
        return
    candidate = (
        payload.get("candidate")
        if isinstance(payload.get("candidate"), Mapping)
        else payload
    )
    candidate_id = str(candidate.get("candidate_id") or "")
    project_id = str(candidate.get("project_id") or candidate.get("name") or "")
    version = str(candidate.get("version") or "")
    status = str(candidate.get("status") or payload.get("status") or "")
    phase = str(payload.get("lifecycle_phase") or "")
    typer.echo(
        " ".join(
            item for item in (candidate_id, project_id, version, status, phase) if item
        )
    )


def _list_project_records(
    service: BuilderWorkspaceService,
    *,
    profile: str | None,
    limit: int,
) -> list[dict[str, Any]]:
    _ = service
    return [
        {**project, "status": "ready"}
        for project in compositions.list_projects(profile=profile, limit=limit)
    ]


@app.command("list")
def list_projects(
    profile: str | None = typer.Option(None, "--profile"),
    limit: int = typer.Option(500, "--limit", min=1, max=5000),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    projects = _list_project_records(
        _service(),
        profile=profile,
        limit=limit,
    )
    _echo(projects, json_output=json_output)


@app.command("registry-rebuild")
def registry_rebuild(
    json_output: bool = typer.Option(False, "--json"),
    application_profile: bool = typer.Option(False, "--application-profile", help="Rebuild current Application and operation observations instead of DEV Projects."),
    placement_profile: bool = typer.Option(False, "--placement-profile", help="Rebuild addressed deployment activation observations instead of DEV Projects."),
) -> None:
    """Explicit projection repair; does not execute lifecycle operations."""

    if application_profile and placement_profile:
        raise typer.BadParameter("Choose one registry profile.")
    if placement_profile:
        from adaos.services.project_deployment.activation_observation import ActivationObservationIndex
        from adaos.services.project_deployment.store import ProjectDeploymentStore

        result = ActivationObservationIndex(ProjectDeploymentStore(state_dir=_shared_registry_state())).rebuild()
        if json_output:
            _echo({"placement_observation": result}, json_output=True)
        else:
            typer.echo(f"placement_observation={result['status']} activation_refs={result['activation_refs']}")
        return

    if application_profile:
        from adaos.services.applications.registry_cbs_dependencies import rebuild_current_cbs_dependencies

        navigation, store = _application_registry_owner()
        result = {"navigation": navigation.rebuild(store), "operations": navigation.rebuild_operations(store)}
        try:
            ctx = get_ctx()
            owner = getattr(ctx, "authority_context", None) or ctx
            workspace_dir = getattr(owner.paths, "workspace_dir", None)
            result["cbs_dependencies"] = (rebuild_current_cbs_dependencies(store.state_dir, Path(workspace_dir()))
                                          if workspace_dir is not None else {"status": "not_configured"})
        except (OSError, RuntimeError, ValueError, KeyError, TypeError) as exc:
            result["cbs_dependencies"] = {"status": "unavailable", "error_type": type(exc).__name__}
        if json_output:
            _echo(result, json_output=True)
        else:
            typer.echo(f"navigation={result['navigation']['status']} definitions={result['navigation']['definitions']} "
                       f"operations={result['operations']['status']} latest={result['operations']['latest_operations']} "
                       f"cbs_dependencies={result['cbs_dependencies']['status']}")
        return

    result = compositions.rebuild_registry_projection()
    if json_output:
        _echo(result, json_output=True)
    else:
        typer.echo(
            " ".join(
                str(item)
                for item in (
                    result.get("status"),
                    f"scanned={result.get('scanned', 0)}",
                    f"indexed={result.get('indexed', 0)}",
                    f"invalid={result.get('invalid', 0)}",
                )
            )
        )
    if result.get("status") == "superseded":
        raise typer.Exit(1)


@app.command("registry-recover")
def registry_recover(
    limit: int = typer.Option(16, "--limit", min=1, max=100),
    json_output: bool = typer.Option(False, "--json"),
    project_id: str | None = typer.Option(None, "--project-id", help="Recover the projection of one corrected Project manifest."),
    workspace: bool = typer.Option(False, "--workspace", help="Address a Project in the node's Workspace."),
    application_id: str | None = typer.Option(None, "--application-id", help="Application that owns the exact release."),
    release_digest: str | None = typer.Option(None, "--release-digest", help="Recover the prepared view of one verified release."),
    application_fact: ApplicationRecordFact | None = typer.Option(None, "--application-fact", help="Recover one current native record."),
) -> None:
    """Reconcile exact pending Application registry obligations, not effects."""
    if workspace and project_id is None:
        raise typer.BadParameter("Specify an exact --project-id for Workspace recovery.", param_hint="--workspace")
    target = _registry_release_target(application_id, release_digest, application_fact, project_id)
    if project_id is not None:
        try:
            recovered = compositions.recover_registry_project_source(project_id, workspace=workspace)
        except compositions.ProjectCompositionError as exc:
            raise typer.BadParameter(str(exc)) from exc
        if json_output:
            _echo(recovered, json_output=True)
        elif recovered["status"] == "recovered":
            typer.echo(f"{recovered['project_ref']} projection=recovered")
        else:
            typer.echo(f"{recovered['project_ref']} recovery={recovered['status']} {recovered['detail']}")
        if recovered["status"] != "recovered":
            raise typer.Exit(1)
        return

    navigation, store = _application_registry_owner()
    if navigation.work_state() == "unprepared":
        raise typer.BadParameter("Prepare the profile with registry-rebuild --application-profile first.")
    if target is not None or application_fact is not None and application_id is not None:
        from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
        from adaos.services.applications.store import ApplicationStoreError
        from adaos.services.mutation_lock import MutationLockTimeout

        try:
            if target is not None:
                changed = store.recover_release_projection(target)
                result = {"status": "recovered", "application_id": target.application_id,
                          "release_digest": target.release_digest, "changed": changed}
            else:
                result = store.recover_current_record_projection(application_id, application_fact)
        except FileNotFoundError:
            result = {"status": "rejected", "reason": "application_release_source_unavailable"}
        except (ApplicationStoreError, ValueError):
            result = {"status": "rejected", "reason": "application_release_source_invalid"}
        except NavigationProjectionUnavailable as exc:
            result = {"status": "unavailable", "reason": exc.reason_code}
        except MutationLockTimeout:
            result = {"status": "unavailable", "reason": "application_owner_busy"}
        if json_output:
            _echo(result, json_output=True)
        elif result["status"] == "recovered":
            address = f"release={target.release_digest}" if target is not None else f"fact={application_fact}"
            typer.echo(f"application={result['application_id']} {address} changed={result['changed']}")
        else:
            typer.echo(f"recovery={result['status']} reason={result['reason']}")
        if result["status"] != "recovered":
            raise typer.Exit(1)
        return

    result = navigation.recover_pending(store, limit=limit, older_than_seconds=0)
    diagnostics = navigation.diagnostics()
    if json_output:
        _echo({"recovery": result, "navigation": diagnostics}, json_output=True)
    else:
        typer.echo(f"examined={result['examined']} recovered={result['recovered']} "
                   f"pending_total={diagnostics.get('pending_intents', 0)}")


@app.command("registry-discard-snapshot")
def registry_discard_snapshot(
    epoch_id: str = typer.Option(..., "--epoch-id", help="Exact closed epoch from registry-diagnostics."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Require a rebuild on next start while retaining the registry records."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    if not epoch_id.strip():
        raise typer.BadParameter("An exact projection epoch id is required.", param_hint="--epoch-id")
    registry = ApplicationRegistryProjection(_shared_registry_state())
    result = registry.discard_snapshot(epoch_id.strip())
    if json_output:
        _echo(result, json_output=True)
    elif result["status"] == "discarded":
        typer.echo(f"snapshot=discarded epoch={result['epoch_id']} changed={result['changed']}")
    else:
        typer.echo(f"snapshot={result['status']} epoch={result['epoch_id']} reason={result['reason']}")
    if result["status"] != "discarded":
        raise typer.Exit(1)


@app.command("registry-preserve-invalid-snapshot")
def registry_preserve_invalid_snapshot(
    record_id: str = typer.Option(..., "--record-id", help="Exact snapshot failure record from registry-diagnostics."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Preserve the diagnosed invalid snapshot in private recovery storage."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_snapshot_evidence import preserve_invalid_registry_snapshot

    try:
        result = preserve_invalid_registry_snapshot(ApplicationRegistryProjection(_shared_registry_state()), record_id)
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_output:
        _echo(result, json_output=True)
    else:
        typer.echo(f"snapshot={result['status']} record={result['record_id']} recovery={result['recovery_path']}")


@app.command("registry-replace-invalid-snapshot")
def registry_replace_invalid_snapshot(
    record_id: str = typer.Option(..., "--record-id", help="Exact snapshot failure record from registry-diagnostics."),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Retain the corrupt snapshot and rebuild from native owners on the next start."""
    from adaos.services.application_registry_projection import ApplicationRegistryProjection
    from adaos.services.applications.registry_snapshot_evidence import replace_invalid_registry_snapshot

    state = _shared_registry_state()
    ctx = get_ctx()
    owner = getattr(ctx, "authority_context", None) or ctx
    config = owner.config
    try:
        result = replace_invalid_registry_snapshot(
            ApplicationRegistryProjection(state), record_id,
            node_id=str(config.node_id), subnet_id=str(config.subnet_id or ""),
        )
    except (OSError, ValueError) as exc:
        raise typer.BadParameter(str(exc)) from exc
    if json_output:
        _echo(result, json_output=True)
    else:
        typer.echo(f"snapshot={result['status']} record={result['record_id']} recovery={result['recovery_path']}")


@app.command("registry-diagnostics")
def registry_diagnostics(
    json_output: bool = typer.Option(False, "--json"),
    project_id: str | None = typer.Option(None, "--project-id", help="Observe one Project manifest and its validation report."),
    workspace: bool = typer.Option(False, "--workspace", help="Address a Project in the node's Workspace."),
    application_id: str | None = typer.Option(None, "--application-id", help="Application that owns the exact release."),
    release_digest: str | None = typer.Option(None, "--release-digest", help="Observe one verified release and its validation report."),
    application_fact: ApplicationRecordFact | None = typer.Option(None, "--application-fact", help="Observe one current native record."),
) -> None:
    """Show private Application registry projection diagnostics."""
    if workspace and project_id is None:
        raise typer.BadParameter("Specify an exact --project-id for Workspace diagnostics.", param_hint="--workspace")
    target = _registry_release_target(application_id, release_digest, application_fact, project_id)
    if target is not None or application_fact is not None and application_id is not None:
        from adaos.services.applications.store import ApplicationStore

        ctx = get_ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
        store = ApplicationStore(Path(owner.paths.state_dir()))
        if target is not None:
            result = store.inspect_release_validation(target)
            address = f"release={target.release_digest}"
        else:
            result = store.inspect_current_record_validation(application_id, application_fact)
            address = f"fact={application_fact}"
        if json_output:
            _echo(result, json_output=True)
        else:
            typer.echo(f"application={result['application_id']} {address} "
                       f"source={result['source']['status']} projection={result['projection']['status']}")
        return
    if project_id is not None:
        try:
            result = compositions.inspect_registry_project_source(project_id, workspace=workspace)
        except compositions.ProjectCompositionError as exc:
            raise typer.BadParameter(str(exc)) from exc
        if json_output:
            _echo(result, json_output=True)
        else:
            source, projection = result["source"], result["projection"]
            typer.echo(f"{result['project_ref']} source={source['status']} projection={projection['status']}")
            for error in source.get("errors", ()):
                typer.echo(error)
        return

    result = _registry_diagnostics()
    if json_output:
        _echo(result, json_output=True)
        return
    trust = result.get("trusted_snapshot") if isinstance(result.get("trusted_snapshot"), Mapping) else {}
    epoch = result.get("epoch") if isinstance(result.get("epoch"), Mapping) else {}
    operations = result.get("recent_operations") if isinstance(result.get("recent_operations"), list) else []
    latest_operation = operations[0] if operations and isinstance(operations[0], Mapping) else {}
    source_counts = result.get("source_counts") if isinstance(result.get("source_counts"), list) else []
    count_text = " ".join(
        f"{item.get('source_kind')}:{item.get('validation_status')}={item.get('count')}"
        for item in source_counts
        if isinstance(item, Mapping)
    )
    typer.echo(
        " ".join(
            str(item)
            for item in (
                f"status={result.get('projection_status') or '-'}",
                f"trusted={bool(trust.get('trusted_snapshot'))}",
                f"reason={trust.get('reason') or '-'}",
                f"db={result.get('db_path') or '-'}",
            )
        )
    )
    if epoch:
        typer.echo(
            " ".join(
                str(item)
                for item in (
                    f"epoch={epoch.get('epoch_id') or '-'}",
                    f"runtime={epoch.get('runtime_instance_id') or '-'}",
                    f"seal={epoch.get('seal_status') or '-'}",
                )
            )
        )
    if latest_operation:
        typer.echo(
            " ".join(
                str(item)
                for item in (
                    f"last_operation={latest_operation.get('action') or '-'}",
                    f"status={latest_operation.get('status') or '-'}",
                    f"indexed={latest_operation.get('indexed', 0)}",
                    f"invalid={latest_operation.get('invalid', 0)}",
                )
            )
        )
    if count_text:
        typer.echo(f"sources={count_text}")
    navigation = result.get("navigation")
    if isinstance(navigation, Mapping):
        typer.echo(" ".join((
            f"navigation={navigation.get('status') or '-'}",
            f"pending={navigation.get('pending_intents', 0)}",
            f"oldest_pending={navigation.get('oldest_pending_at') or '-'}",
            f"operations_ready={bool(navigation.get('operations_ready'))}",
        )))
    placement = result.get("placement_observation")
    if isinstance(placement, Mapping):
        typer.echo(" ".join((
            f"placement_observation={placement.get('status') or '-'}",
            f"reason={placement.get('reason_code') or '-'}",
            f"generation={placement.get('generation', '-')}",
        )))
    typer.echo(
        " ".join(
            str(item)
            for item in (
                f"stale_rows={len(result.get('stale_rows') or [])}",
                f"query_ms={result.get('query_ms')}",
            )
        )
    )


@app.command("create")
def create_project(
    project_id: str,
    primary_kind: str = typer.Option(
        "scenario",
        "--primary-kind",
        help="Primary component kind: scenario or skill.",
    ),
    primary_id: str | None = typer.Option(
        None,
        "--primary-id",
        help="Primary component id. Defaults to the Project id.",
    ),
    title: str | None = typer.Option(None, "--title"),
    description: str = typer.Option("", "--description"),
    template: str | None = typer.Option(None, "--template"),
    existing: bool = typer.Option(
        False,
        "--existing",
        help="Create Project authority around an existing unowned DEV component.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    kind = str(primary_kind or "").strip().lower().rstrip("s")
    if kind not in {"scenario", "skill"}:
        raise typer.BadParameter(
            "primary kind must be scenario or skill",
            param_hint="--primary-kind",
        )
    component_id = str(primary_id or project_id).strip()
    entrypoints = (
        [
            {
                "id": "main",
                "presentation": f"scenario:{component_id}",
                "default": True,
                "bindings": {},
            }
        ]
        if kind == "scenario"
        else []
    )
    try:
        if existing:
            result = compositions.create_for_existing_component(
                project_id,
                kind=kind,
                component_id=component_id,
                title=title,
                description=description or None,
                entrypoints=entrypoints,
                actor="adaos.dev.project.create",
            )
        else:
            result = compositions.create_with_primary_component(
                project_id,
                kind=kind,
                component_id=component_id,
                template=template,
                title=title or project_id,
                description=description,
                entrypoints=entrypoints,
                actor="adaos.dev.project.create",
            )
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="project_id") from exc
    _echo(result, json_output=json_output)


@app.command("attach")
def attach_component(
    project_id: str,
    component_ref: str,
    role: str = typer.Option("implementation", "--role"),
    exposure: str = typer.Option("project_only", "--exposure"),
    lifecycle: str = typer.Option("bound", "--lifecycle"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Attach an existing DEV skill or scenario to one Project authority."""

    try:
        result = compositions.ensure_owned_component(
            project_id,
            component_ref,
            role=role,
            exposure=exposure,
            lifecycle=lifecycle,
        )
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="component_ref") from exc
    _echo(result, json_output=json_output)


@app.command("depend")
def add_dependency(
    project_id: str,
    dependency_ref: str,
    version: str | None = typer.Option(None, "--version"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Declare an existing shared Project, skill, or scenario dependency."""

    try:
        result = compositions.ensure_dependency(
            project_id,
            dependency_ref,
            version=version,
        )
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="dependency_ref") from exc
    _echo(result, json_output=json_output)


@app.command("show")
def show(
    project_id: str,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    _echo(_project(project_id), json_output=json_output)


@app.command("contracts")
def contracts(
    project_id: str,
    require: list[str] | None = typer.Option(
        None,
        "--require",
        help=(
            "Package-neutral CBS requirement in "
            "capability:<stable-ref>@<version-range> form. Repeat as needed."
        ),
    ),
    clear: bool = typer.Option(
        False,
        "--clear",
        help="Remove all CBS capability requirements; retain legacy contracts.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Set compact CBS capability requirements with manifest CAS."""

    requested = list(require or ())
    if clear and requested:
        raise typer.BadParameter("--clear cannot be combined with --require")
    if not clear and not requested:
        raise typer.BadParameter("at least one --require value is required")
    project = _project(project_id)
    try:
        updated = compositions.set_capability_contracts(
            project_id,
            () if clear else requested,
            expected_manifest_digest=str(project["manifest_digest"]),
        )
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="--require") from exc
    _echo(
        {
            "status": "updated",
            "project": updated,
            "required_capability_contracts": [
                str(item)
                for item in dict(updated.get("compatibility") or {}).get(
                    "required_contracts"
                )
                or ()
                if str(item).startswith("capability:")
            ],
        },
        json_output=json_output,
    )


@app.command("status")
def status(
    project_id: str,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    service = _service()
    project = _project(project_id)
    development = service.development_source_status(
        kind="project",
        artifact_id=project_id,
    )
    source = _snapshot(service, project_id)
    relation = "dev_only"
    workspace_source: dict[str, Any] | None = None
    workspace_project = service._workspace_project_root(project_id)
    if workspace_project is not None and service.workspace_root is not None:
        try:
            workspace_source = project_source_snapshot(
                project_dir=workspace_project,
                workspace_root=Path(service.workspace_root),
                accept_compiler_outputs=True,
            )
            relation = (
                "unchanged"
                if workspace_source["source_revision"] == source["source_revision"]
                else "modified"
            )
        except Exception as exc:
            relation = "workspace_unresolved"
            workspace_source = {"error": f"{type(exc).__name__}: {exc}"}
    payload = {
        "schema": "adaos.dev.project_status.v1",
        "project_id": project_id,
        "version": project.get("version"),
        "stage": str((project.get("publication") or {}).get("stage") or "alpha"),
        "status": development.get("status"),
        "workspace_relation": relation,
        "source_revision": source["source_revision"],
        "source": source,
        "workspace_source": workspace_source,
        "development_source": development,
    }
    _echo(payload, json_output=json_output)


@app.command("materialize")
def materialize(
    project_id: str,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    from adaos.services.builder.workspace import BuilderSourceRecoveryRequired

    service = _service()
    try:
        payload = service.materialize_dev_source(
            kind="project",
            artifact_id=project_id,
        )
    except BuilderSourceRecoveryRequired as exc:
        payload = {
            "ok": False,
            "status": "source_recovery_required",
            "project_id": project_id,
            "source_recovery_plan": exc.plan,
        }
        if json_output:
            _echo(payload, json_output=True)
            raise typer.Exit(2)
        raise typer.BadParameter(
            "source recovery requires explicit per-component decisions",
            param_hint="project_id",
        ) from exc
    _echo(payload, json_output=json_output)


@app.command("fork")
def fork(
    project_id: str,
    actor: str = typer.Option("user:local", "--actor"),
    refresh: bool = typer.Option(
        False,
        "--refresh",
        help="Replace divergent DEV source after retaining a recovery copy.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Fork the complete authoritative Workspace Project slice into DEV."""

    try:
        payload = _service().create_project_local_fork(
            project_id,
            actor=actor,
            refresh=refresh,
        )
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="project_id") from exc
    _echo(payload, json_output=json_output)


@app.command("checkpoint")
def checkpoint(
    project_id: str,
    change_id: str = typer.Option(..., "--change-id"),
    message: str | None = typer.Option(None, "--message", "-m"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Checkpoint every owned Project component in the local Forge."""

    project = _project(project_id)
    change_token = str(change_id or "").strip()
    if not change_token:
        raise typer.BadParameter("change id is required", param_hint="--change-id")
    service = _service()
    checkpoints: list[dict[str, Any]] = []
    checkpoint_started = time.perf_counter()
    for item in (project.get("components") or {}).get("owned") or []:
        component_ref = str(item.get("ref") or "").strip()
        kind, separator, artifact_id = component_ref.partition(":")
        if separator != ":" or kind not in {"skill", "scenario"} or not artifact_id:
            raise typer.BadParameter(
                f"unsupported owned component ref: {component_ref!r}",
                param_hint="project_id",
            )
        component_started = time.perf_counter()
        component_checkpoint = service.checkpoint_artifact(
                kind=kind,
                artifact_id=artifact_id,
                message=message or f"checkpoint(project): {project_id} {change_token}",
                metadata={
                    "project_id": project_id,
                    "project_ref": f"project:{project_id}",
                    "change_id": change_token,
                },
            )
        component_checkpoint["cli_elapsed_ms"] = round(
            (time.perf_counter() - component_started) * 1000.0,
            3,
        )
        checkpoints.append(component_checkpoint)
    failures = [item for item in checkpoints if not bool(item.get("ok"))]
    payload = {
        "ok": not failures,
        "schema": "adaos.dev.project_checkpoint.v1",
        "status": "checkpointed" if not failures else "checkpoint_failed",
        "project_id": project_id,
        "change_id": change_token,
        "operation_id": f"project-checkpoint:{project_id}:{change_token}",
        "timings_ms": {
            "total": round((time.perf_counter() - checkpoint_started) * 1000.0, 3)
        },
        "components": checkpoints,
    }
    _echo(payload, json_output=json_output)
    if failures:
        raise typer.Exit(1)


@app.command("source-checkpoint")
def source_checkpoint(project_id: str, change_id: str = typer.Option(..., '--change'),
                      operation_id: str = typer.Option(..., '--operation'),
                      json_output: bool = typer.Option(False, '--json')) -> None:
    """Freeze and verify full Project source in its Core-managed Change branch."""
    _echo(_root_service().project_source_sync().checkpoint(project_id, change_id, operation_id=operation_id), json_output=json_output)


@app.command("source-census")
def source_census(json_output: bool = typer.Option(False, '--json')) -> None:
    """Classify every DEV Project, including unbound and synthetic sources."""
    _echo(_root_service().project_source_sync().census(), json_output=json_output)


@app.command("source-status")
def source_status(project_id: str, change_id: str = typer.Option(..., '--change'),
                  json_output: bool = typer.Option(False, '--json')) -> None:
    _echo(_root_service().project_source_sync().status(project_id, change_id), json_output=json_output)


@app.command("source-recover-ownership")
def source_recover_ownership(project_id: str,
                             legacy_project_id: str = typer.Option(..., '--legacy-project'),
                             json_output: bool = typer.Option(False, '--json')) -> None:
    """Retain an unbound duplicate in Forge and recovery before retiring its DEV declaration.

    Core requires one authoritative existing Application and complete containment
    of legacy ownership. Competing products or newer edits remain preserved.
    """
    _echo(_root_service().recover_project_ownership(project_id, legacy_project_id=legacy_project_id),
          json_output=json_output)


@app.command("source-restore")
def source_restore(project_id: str, destination: Path, change_id: str = typer.Option(..., '--change'),
                   operation_id: str = typer.Option(..., '--operation'),
                   json_output: bool = typer.Option(False, '--json')) -> None:
    """Verify an exact confirmed revision and restore it into an empty destination."""
    _echo(_root_service().project_source_sync().restore(project_id, change_id, operation_id=operation_id,
          destination=destination), json_output=json_output)


@app.command('source-qualify-candidate')
def source_qualify_candidate(candidate_id: str, repository: Path = typer.Option(..., '--repository'),
                              json_output: bool = typer.Option(False, '--json')) -> None:
    """Prove legacy accepted package sources and retain them through private Forge.

    Requires the explicitly selected historical Git repository. Preserves the
    Candidate, publication decision, current DEV edits and application data.
    """
    _echo(_root_service().qualify_legacy_candidate_source(candidate_id, repository=repository),
          json_output=json_output)


@app.command("push")
def push(
    project_id: str,
    bump: str = typer.Option(
        "patch",
        "--bump",
        help="Project version bump: patch, minor, major, or none.",
    ),
    repository: str | None = typer.Option(
        None,
        "--repository",
        help="Content-addressed DEV source repository identity.",
    ),
    local_only: bool = typer.Option(
        False,
        "--local-only",
        help="Build and retain the immutable ProjectRelease locally.",
    ),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Build and optionally upload an immutable ProjectRelease checkpoint."""

    service = _service()
    project = _project(project_id)
    bump_token = str(bump or "").strip().lower()
    bump_indexes = {"major": 0, "minor": 1, "patch": 2}
    if bump_token not in {*bump_indexes, "none"}:
        raise typer.BadParameter(
            "bump must be patch, minor, major, or none",
            param_hint="--bump",
        )
    manifest_path: Path | None = None
    original_manifest: bytes | None = None
    bumped = False
    skipped_versions: list[str] = []
    workspace_root = _dev_workspace_root(service)
    if bump_token != "none":
        manifest_path = Path(str(project["source_path"])) / "project.yaml"
        original_manifest = manifest_path.read_bytes()
        replacement = {
            key: value
            for key, value in project.items()
            if key not in {"ref", "manifest_digest", "source_path"}
        }
        replacement["version"], skipped_versions = _next_available_project_version(
            str(project.get("version") or "0.0.0"),
            bump_indexes[bump_token],
            _occupied_project_versions(workspace_root, project_id),
        )
        project = compositions.replace(
            project_id,
            replacement,
            expected_manifest_digest=str(project["manifest_digest"]),
        )
        bumped = True
    ctx = get_ctx()
    config = getattr(ctx, "config", None)
    subnet_id = str(getattr(config, "subnet_id", "") or "local").strip()
    node_settings = getattr(config, "node_settings", None)
    node_id = str(
        getattr(node_settings, "id", "")
        or getattr(config, "node_id", "")
        or "local"
    ).strip()
    try:
        source = _snapshot(service, project_id)
        payload = project_cli._build_project_release(
            project_id,
            revision=str(source["source_revision"]),
            repository=repository or f"adaos-dev:{subnet_id}:{node_id}",
            forge="content-addressed-dev",
            workspace_root=workspace_root,
            lock_workspace_root=(
                Path(service.workspace_root)
                if getattr(service, "workspace_root", None) is not None
                else None
            ),
            builder="adaos.dev.project.push",
        )
        payload["source_revision"] = source["source_revision"]
        payload["source_snapshot"] = {
            "file_count": source["file_count"],
            "size_bytes": source["size_bytes"],
            "components": source["components"],
        }
        payload["publication_stage"] = str(
            (project.get("publication") or {}).get("stage") or "alpha"
        )
        payload["version_bump"] = bump_token
        if skipped_versions:
            payload["skipped_occupied_versions"] = skipped_versions
        if not local_only:
            payload["publication"] = project_cli._publish_project_release(
                payload,
                workspace_root=workspace_root,
            )
    except Exception:
        if bumped and manifest_path is not None and original_manifest is not None:
            temporary = manifest_path.with_name(f".{manifest_path.name}.push-rollback")
            temporary.write_bytes(original_manifest)
            temporary.replace(manifest_path)
        raise
    _echo(payload, json_output=json_output)


@app.command("trial")
def prepare_trial(
    project_id: str,
    change_ids: list[str] = typer.Option(
        ...,
        "--change-id",
        help="Builder Change id; repeat for a batched Project change set.",
    ),
    evidence_refs: list[str] | None = typer.Option(
        None,
        "--evidence",
        help="Validation evidence ref; repeat as needed.",
    ),
    target_webspace_id: str = typer.Option("desktop-dev", "--webspace"),
    target_space_kind: str = typer.Option("development", "--space-kind"),
    target_zone: str | None = typer.Option(None, "--zone"),
    target_subnet_id: str | None = typer.Option(None, "--subnet"),
    approve_permissions: bool = typer.Option(
        False,
        "--approve-permissions",
        help="Explicitly approve permissions introduced by this Trial candidate.",
    ),
    actor: str = typer.Option("user:local", "--actor"),
    approval_id: str | None = typer.Option(None, "--approval-id"),
    idempotency_key: str | None = typer.Option(None, "--idempotency-key"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Create an isolated beta Trial from the exact Project checkpoint."""

    bounded_changes = tuple(
        dict.fromkeys(str(item).strip() for item in change_ids if str(item).strip())
    )
    if not bounded_changes:
        raise typer.BadParameter("at least one change id is required", param_hint="--change-id")
    refs = [str(item).strip() for item in evidence_refs or [] if str(item).strip()]
    result = _root_service().prepare_project_candidate_from_primary_checkpoint(
        project_id,
        change_ids=bounded_changes,
        validation_evidence={
            "status": "passed",
            "validator": "adaos.dev.project.trial",
            "refs": refs,
        },
        target_webspace_id=target_webspace_id,
        target_space_kind=target_space_kind,
        target_zone=target_zone,
        target_subnet_id=target_subnet_id,
        idempotency_key=idempotency_key,
        permission_decision=(
            {
                "approved": True,
                "actor": actor,
                "actor_type": "user",
                "approval_id": approval_id
                or f"project:{project_id}:trial:permissions",
            }
            if approve_permissions
            else None
        ),
    )
    result.setdefault("lifecycle_phase", "beta")
    _echo_candidate(result, json_output=json_output)


@app.command("candidate")
def candidate(
    candidate_id: str,
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    result = _root_service().get_artifact_candidate(candidate_id)
    _echo_candidate(result, json_output=json_output)


@app.command("trial-decide")
def decide_trial(
    candidate_id: str,
    decision: str = typer.Argument(..., help="accept or reject"),
    actor: str = typer.Option("user:local", "--actor"),
    evidence_refs: list[str] | None = typer.Option(None, "--evidence"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Accept an exact Trial as beta, or request further changes."""

    normalized = str(decision or "").strip().lower()
    if normalized not in {"accept", "reject"}:
        raise typer.BadParameter("decision must be accept or reject", param_hint="decision")
    refs = [str(item).strip() for item in evidence_refs or [] if str(item).strip()]
    result = _root_service().decide_artifact_candidate(
        candidate_id,
        accepted=normalized == "accept",
        observations=(
            {
                "actor": actor,
                "decision": "accepted" if normalized == "accept" else "changes_requested",
                "evidence": refs,
            },
        ),
    )
    result.setdefault(
        "lifecycle_phase",
        "beta" if normalized == "accept" else "changes_requested",
    )
    _echo_candidate(result, json_output=json_output)


@app.command("trial-place")
def place_trial(
    candidate_id: str,
    webspace_id: str = typer.Option("desktop", "--webspace"),
    confirmed: bool = typer.Option(
        False,
        "--confirm",
        help="Confirm exact Trial placement and isolated local data preparation.",
    ),
    actor: str = typer.Option("user:local", "--actor"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Place an accepted exact Project Trial into an Application Webspace."""

    if not confirmed:
        raise typer.BadParameter(
            "Trial placement requires explicit --confirm",
            param_hint="--confirm",
        )
    try:
        result = _place_local_trial(
            candidate_id,
            webspace_id=webspace_id,
            actor_ref=actor,
        )
    except Exception as exc:
        raise typer.BadParameter(str(exc), param_hint="candidate_id") from exc
    result.setdefault("lifecycle_phase", "beta")
    _echo(result, json_output=json_output)


@app.command("promote")
def promote(
    candidate_id: str,
    confirmed: bool = typer.Option(
        False,
        "--confirm",
        help="Confirm stable channel and Workspace activation.",
    ),
    actor: str = typer.Option("user:local", "--actor"),
    approval_id: str | None = typer.Option(None, "--approval-id"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Promote an accepted beta candidate into the local Workspace."""

    if not confirmed:
        raise typer.BadParameter(
            "promotion requires explicit --confirm",
            param_hint="--confirm",
        )
    result = _root_service().promote_artifact_candidate(
        candidate_id,
        permission_decision={
            "approved": True,
            "actor": actor,
            "actor_type": "user",
            "approval_id": approval_id or f"candidate:{candidate_id}:promotion",
        },
    )
    result.setdefault("lifecycle_phase", "workspace")
    _echo_candidate(result, json_output=json_output)


@app.command("publish")
def publish(
    candidate_id: str,
    confirmed: bool = typer.Option(
        False,
        "--confirm",
        help="Confirm publication of the promoted source to adaos-registry.",
    ),
    remote: str = typer.Option("origin", "--remote"),
    branch: str = typer.Option("main", "--branch"),
    message: str | None = typer.Option(None, "--message", "-m"),
    signoff: bool = typer.Option(False, "--signoff"),
    json_output: bool = typer.Option(False, "--json"),
) -> None:
    """Publish the promoted exact source closure to adaos-registry."""

    if not confirmed:
        raise typer.BadParameter(
            "source registry publication requires explicit --confirm",
            param_hint="--confirm",
        )
    result = _root_service().publish_project_candidate_source(
        candidate_id,
        remote=remote,
        branch=branch,
        message=message,
        signoff=signoff,
    )
    _echo_candidate(result, json_output=json_output)


__all__ = ["app"]
