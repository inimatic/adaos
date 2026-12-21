from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field

from adaos.apps.api.auth import require_token
from adaos.ports.resource_registry import DEFAULT_REGISTRY_PAGE_ITEMS, MAX_REGISTRY_PAGE_ITEMS
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.node_availability import (
    ApplicationAddressId, MetadataRootId, NodeAddressId, NodeAvailabilityAddress, NodeAvailabilityFact, NodeAvailabilityUnavailable,
    observe_node_application_availability,
)


router = APIRouter(tags=["application-registry"], dependencies=[Depends(require_token)])


class FederatedCatalogDiagnostics(BaseModel):
    schema_: Literal["adaos.application.federated_catalog_diagnostics.v1"] = Field(alias="schema")
    authority_ref: str
    metadata_root_key_id: str
    status: Literal["not_observed", "changing", "unavailable", "pending", "receipt_incomplete", "stale", "inconsistent", "current"]
    reason_code: str | None
    accepted_bundle_digest: str | None = None
    projected_bundle_digest: str | None = None
    observed_at: str | None = None
    expires_at: str | None = None
    public_release_count: int | None = None
    projected_public_release_count: int | None = None


class FederatedCatalogDiagnosticsPage(BaseModel):
    schema_: Literal["adaos.application.federated_catalog_diagnostics_page.v1"] = Field(alias="schema")
    as_of: str
    catalogs: list[FederatedCatalogDiagnostics]
    next_after_metadata_root_key_id: str | None


def _service(ctx: AgentContext) -> ApplicationRegistryProjection:
    return ApplicationRegistryProjection(Path(ctx.paths.state_dir()).resolve())


@router.get("/diagnostics")
def get_application_registry_diagnostics(
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    return _service(ctx).diagnostics()


@router.get("/applications/{application_id}/availability", response_model=NodeAvailabilityFact)
def get_application_node_availability(
    application_id: ApplicationAddressId,
    request: Request,
    response: Response,
    node_id: NodeAddressId | None = None,
    metadata_root_key_id: MetadataRootId | None = None,
    ctx: AgentContext = Depends(get_ctx),
) -> NodeAvailabilityFact:
    from adaos.services.applications.federated_node_availability import observe_signed_node_availability
    from adaos.services.applications.trusted_metadata import TrustedMetadataError

    if getattr(request.state, "adaos_owner_node_credential", False) is not True:
        raise HTTPException(status_code=403, detail="node_owner_required")
    try:
        if metadata_root_key_id is None:
            fact = observe_node_application_availability(ctx, application_id, node_id)
        else:
            address = NodeAvailabilityAddress(application_id=application_id, node_id=node_id,
                                              metadata_root_key_id=metadata_root_key_id)
            fact = observe_signed_node_availability(_service(ctx).federation, metadata_root_key_id, address).fact
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="signed_node_availability_not_observed") from exc
    except NodeAvailabilityUnavailable as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except TrustedMetadataError as exc:
        raise HTTPException(status_code=503, detail="signed_node_availability_trust_unavailable") from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="application_availability_address_invalid") from exc
    response.headers["Cache-Control"] = "no-store"
    return fact


@router.get("/diagnostics/federation", response_model=FederatedCatalogDiagnostics, response_model_exclude_unset=True)
def get_federated_catalog_diagnostics(
    metadata_root_key_id: Annotated[str, Query(pattern="^sha256:[0-9a-f]{64}$")],
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    return _service(ctx).federation.catalog_diagnostics(metadata_root_key_id)


@router.get("/diagnostics/federation/catalogs", response_model=FederatedCatalogDiagnosticsPage, response_model_exclude_unset=True)
def get_federated_catalog_diagnostics_page(
    limit: Annotated[int, Query(ge=1, le=MAX_REGISTRY_PAGE_ITEMS)] = DEFAULT_REGISTRY_PAGE_ITEMS,
    after_metadata_root_key_id: Annotated[str | None, Query(pattern="^sha256:[0-9a-f]{64}$")] = None,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        return _service(ctx).federation.catalog_diagnostics_page(limit=limit, after=after_metadata_root_key_id)
    except OSError as exc:
        raise HTTPException(status_code=503, detail="federated_catalog_diagnostics_unavailable") from exc
