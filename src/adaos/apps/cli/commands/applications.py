"""Local owner lifecycle control, available even when all app UIs expired."""
import json
from pathlib import Path
from typing import Optional

import typer

from adaos.services.agent_context import get_ctx


app = typer.Typer(help="Core-owned Application lifecycle (local OS-owner authority).")


def _owner():
    ctx = get_ctx()
    return getattr(ctx, "authority_context", None) or ctx


def _authority(capability):
    from adaos.services.personalization_runtime import current_user_id
    config = _owner().config
    subnet = str(config.subnet_id_value if hasattr(config, "subnet_id_value") else config.subnet_id)
    return {"actor_ref": "user:" + current_user_id(_owner()), "subnet_ref": subnet if subnet.startswith("subnet:") else "subnet:" + subnet,
            "capability": capability}


def _print(value):
    typer.echo(json.dumps(value, ensure_ascii=False, indent=2))


def _apply_capability(operation):
    return (
        "applications.recover"
        if operation.plan.get("action") == "recover_runtime"
        else "applications.apply"
    )


@app.command("show")
def show(application_id: str):
    from adaos.services.applications.lifecycle import ApplicationLifecycleService
    _print(ApplicationLifecycleService(_owner()).snapshot(application_id))


@app.command("trials")
def trials(application_id: str, offset: int = 0, limit: int = 20, storage: bool = False):
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations
    _print(ApplicationLifecycleOperations(_owner()).trials(application_id, offset=offset, limit=limit, include_storage=storage))


@app.command("operations")
def operations(application_id: str, limit: int = 20):
    from adaos.services.applications.lifecycle import ApplicationLifecycleService
    _print(ApplicationLifecycleService(_owner()).operations(application_id, limit=limit))


@app.command("plan")
def plan(application_id: str, action: str, expected_revision: str, key: str,
         candidate_id: Optional[str] = None, acknowledge_write_loss: bool = False):
    """Save a plan only. Review its effects and exact digest before apply."""
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations
    _print(ApplicationLifecycleOperations(_owner()).plan(application_id, action,
        expected_revision=expected_revision, idempotency_key=key, candidate_id=candidate_id,
        acknowledge_write_loss=acknowledge_write_loss, **_authority("applications.plan")))


@app.command("apply")
def apply(operation_id: str, plan_digest: str):
    from adaos.services.applications.lifecycle_operations import ApplicationLifecycleOperations, PLAN_SCHEMA
    operations = ApplicationLifecycleOperations(_owner())
    op = operations.store.get_operation(operation_id)
    if op.plan.get("schema") == PLAN_SCHEMA:
        _print(operations.apply(
            operation_id,
            plan_digest=plan_digest,
            **_authority(_apply_capability(op)),
        ))
        return
    # Stable package deployment belongs to the running Core executor, never
    # to a Builder or Management process. The node token preserves the same
    # authenticated owner identity as the local CLI.
    import requests
    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token
    base = resolve_control_base_url(prefer_local=True)
    with requests.Session() as client:
        client.trust_env = False
        response = client.post(base.rstrip("/") + "/api/admin/root_mcp/call",
            headers={"X-AdaOS-Token": resolve_control_token(base_url=base)},
            json={"tool_id": "applications.apply", "arguments": {"operation_id": operation_id,
                "plan_digest": plan_digest, "idempotency_key": op.idempotency_key}, "dry_run": False,
                "scope": {"webspace_id": "desktop"}}, timeout=120)
        response.raise_for_status()
        _print(response.json())


@app.command("cancel")
def cancel(operation_id: str, plan_digest: str):
    from adaos.services.applications.lifecycle_operations import cancel_planned_operation
    _print(cancel_planned_operation(_owner(), operation_id, plan_digest=plan_digest,
        **_authority("applications.plan")))


@app.command("recover")
def recover(operation_id: str, plan_digest: str):
    """Resume a CLI-owned exact intent. Never impersonate another actor."""
    from adaos.services.applications.operation_recovery import recover_core_operation
    _print(recover_core_operation(_owner(), operation_id, plan_digest=plan_digest,
        **_authority("applications.recover")))


def _federation():
    from adaos.services.application_registry_projection import ApplicationRegistryProjection

    return ApplicationRegistryProjection(Path(_owner().paths.state_dir())).federation


@app.command("import-federated-catalog")
def import_federated_catalog(
    metadata_root_key_id: str = typer.Option(..., "--metadata-root-key-id", help="Pinned metadata authority key digest."),
    bundle_path: Optional[Path] = typer.Option(None, "--bundle", exists=True, dir_okay=False, readable=True,
                                              help="Signed catalog bundle or exact-base delta from this metadata authority."),
    publisher_ref: Optional[str] = typer.Option(None, "--publisher-ref", help="Expected publisher scope of this metadata authority."),
    repair: bool = typer.Option(False, "--repair", help="Rebuild the projection from a supplied bundle or the retained accepted input."),
):
    """Admit public release observations from a pinned metadata authority."""
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.applications.trusted_metadata import TrustedMetadataError
    from adaos.services.applications.trusted_metadata_delta import CatalogDeltaBaseUnavailable
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        _print({"status": "denied", "reason_code": "application_registry_owner_required"})
        raise typer.Exit(1)
    if bundle_path is None and not repair:
        raise typer.BadParameter("Supply a signed bundle or use --repair to reuse the accepted input.", param_hint="--bundle")
    federation = _federation()
    try:
        if bundle_path is None:
            submitted, count = federation.repair_catalog(metadata_root_key_id, publisher_ref=publisher_ref)
        else:
            with bundle_path.open(encoding="utf-8-sig") as stream:
                bundle = json.load(stream)
            if not isinstance(bundle, dict):
                raise ValueError("The signed catalog bundle must contain an object.")
            submitted, count = federation.import_catalog_exchange(
                metadata_root_key_id, bundle, repair=repair, publisher_ref=publisher_ref,
            )
        diagnostic = federation.catalog_diagnostics(metadata_root_key_id)
    except CatalogDeltaBaseUnavailable as exc:
        _print({"status": "resync_required", "reason_code": "federated_catalog_base_unavailable"})
        raise typer.Exit(1) from exc
    except (OSError, ValueError, TrustedMetadataError, NavigationProjectionUnavailable) as exc:
        _print({"status": "rejected", "detail": str(exc)[:280]})
        raise typer.Exit(1) from exc
    _print({**diagnostic, "submitted_bundle_digest": submitted, "submitted_public_release_count": count})
    if diagnostic["status"] != "current" or diagnostic.get("projected_bundle_digest") != submitted:
        raise typer.Exit(1)


@app.command("export-federated-catalog")
def export_federated_catalog(
    bundle_path: Path = typer.Option(..., "--bundle", dir_okay=False, help="Destination for the signed publisher catalog."),
    delta_from_generation: Optional[int] = typer.Option(None, "--delta-from-generation", min=1,
                                                       help="Use this published generation as a base for compact exchange."),
):
    """Export the local publisher's verified public Root channels."""
    from functools import cache
    from adaos.services.applications.federated_catalog_publisher import export_federated_catalog as export
    from adaos.services.applications.public_editions import public_catalog_reader, read_public_stable
    from adaos.services.applications.runtime import resolve_application_distribution_service
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized
    from adaos.services.source_policy import source_policy

    if not runtime_shared_state_write_authorized():
        _print({"status": "denied", "reason_code": "application_registry_owner_required"})
        raise typer.Exit(1)
    try:
        publisher_ref = _authority("applications.publish")["subnet_ref"]
        owner = _owner()
        distribution = resolve_application_distribution_service(owner)
        branch = str(source_policy(owner.config)["branch"])

        @cache
        def registry_reader():
            return public_catalog_reader(owner, branch)

        receipt = export(distribution, publisher_ref=publisher_ref, bundle_path=bundle_path,
                         read_stable=lambda application: read_public_stable(
                             application.to_dict(), branch, read_file=registry_reader()),
                         delta_from_generation=delta_from_generation)
    except (OSError, RuntimeError, ValueError) as exc:
        _print({"status": "rejected", "detail": str(exc)[:280]})
        raise typer.Exit(1) from exc
    _print(receipt)


@app.command("federation-diagnostics")
def federation_diagnostics(
    metadata_root_key_id: str = typer.Option(..., "--metadata-root-key-id", help="Pinned metadata authority key digest."),
):
    """Observe the accepted and projected catalog for one metadata authority."""
    from adaos.services.applications.trusted_metadata import TrustedMetadataError

    try:
        _print(_federation().catalog_diagnostics(metadata_root_key_id))
    except TrustedMetadataError as exc:
        raise typer.BadParameter(str(exc), param_hint="--metadata-root-key-id") from exc


def _catalog_delivery_command(action):
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        _print({"status": "denied", "reason_code": "application_registry_owner_required"})
        raise typer.Exit(1)
    try:
        _print(action(_owner()))
    except (OSError, RuntimeError, ValueError) as exc:
        _print({"status": "rejected", "detail": str(exc)[:280]})
        raise typer.Exit(1) from exc


@app.command("publish-federated-catalog-to-root")
def publish_federated_catalog_to_root():
    """Deliver this Hub's exported public catalog through its registered Root."""
    from adaos.services.applications.federated_catalog_sync import publish_root_catalog

    _catalog_delivery_command(publish_root_catalog)


@app.command("follow-federated-catalog")
def follow_federated_catalog(
    publisher_ref: str = typer.Option(..., "--publisher-ref", help="Exact publisher subnet, for example subnet:publisher."),
    metadata_root_key_id: str = typer.Option(..., "--metadata-root-key-id", help="Independently verified publisher root key digest."),
):
    """Accept the pinned public catalog and refresh future generations from Root."""
    from adaos.services.applications.federated_catalog_sync import RootCatalogSource, follow_root_catalog

    _catalog_delivery_command(lambda ctx: follow_root_catalog(ctx, RootCatalogSource(publisher_ref, metadata_root_key_id)))


@app.command("unfollow-federated-catalog")
def unfollow_federated_catalog(
    publisher_ref: str = typer.Option(..., "--publisher-ref", help="Exact publisher subnet."),
    metadata_root_key_id: str = typer.Option(..., "--metadata-root-key-id", help="Root key digest used when following the publisher."),
):
    """Stop receiving new generations for the exact Root catalog subscription."""
    from adaos.services.applications.federated_catalog_sync import RootCatalogSource, unfollow_root_catalog

    _catalog_delivery_command(lambda ctx: unfollow_root_catalog(ctx, RootCatalogSource(publisher_ref, metadata_root_key_id)))


@app.command("export-node-availability")
def export_node_availability(
    application_id: str = typer.Argument(..., help="Exact Application identity at this node."),
    statement: Path = typer.Option(..., "--statement", dir_okay=False, help="Destination for the signed observation."),
):
    """Export a signed observation from the current node for operator exchange."""
    from adaos.services.applications.federated_node_availability import export_local_node_availability
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        _print({"status": "denied", "reason_code": "application_registry_owner_required"})
        raise typer.Exit(1)
    try:
        _print(export_local_node_availability(_owner(), application_id, statement))
    except (OSError, RuntimeError, ValueError) as exc:
        _print({"status": "rejected", "detail": str(exc)[:280]})
        raise typer.Exit(1) from exc


@app.command("import-node-availability")
def import_node_availability(
    metadata_root_key_id: str = typer.Option(..., "--metadata-root-key-id", help="Previously admitted root key digest."),
    statement: Path = typer.Option(..., "--statement", exists=True, dir_okay=False, readable=True,
                                   help="Signed availability observation from the producing subnet."),
):
    """Admit an observation at an existing trusted metadata root."""
    from adaos.services.applications.federated_node_availability import import_node_availability as admit
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        _print({"status": "denied", "reason_code": "application_registry_owner_required"})
        raise typer.Exit(1)
    try:
        with statement.open(encoding="utf-8-sig") as stream:
            contents = stream.read(32769)
        if len(contents) > 32768:
            raise ValueError("The signed node availability statement exceeds its size limit.")
        fact = admit(_federation(), metadata_root_key_id, json.loads(contents))
    except (OSError, RuntimeError, ValueError) as exc:
        _print({"status": "rejected", "detail": str(exc)[:280]})
        raise typer.Exit(1) from exc
    _print({"status": "current", "observation": fact.model_dump(by_alias=True)})
