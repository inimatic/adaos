"""Builder-to-Application API bridge for CBS semantic compilations."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from adaos.apps.api.auth import require_token
from adaos.domain.capability_binding_state import BindingInstance, StateSpace
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.applications.cbs import ApplicationCBSConflict, ApplicationCBSService
from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
from adaos.services.applications.cbs_browser import browser_cbs_admission, browser_cbs_requirement_source
from adaos.services.artifact_pipeline.activation import ActivationError
from adaos.services.artifact_pipeline.channels import ChannelError
from adaos.services.builder.workflow import BuilderWorkflowError
from adaos.services.capability_binding_state import (
    LocalIdentityConflict,
    LocalIdentityStore,
    inspect_state_identity,
)
from adaos.services.capability_binding_state.evidence_reviews import EvidenceReviewConflict


router = APIRouter(tags=["application-cbs"], dependencies=[Depends(require_token)])


class CBSCompilationRequest(BaseModel):
    acceptance: dict[str, Any]
    environment_profile_ref: str = Field(default="profile:local/default", pattern="^profile:")
    allowed_modes: list[str] = Field(default_factory=lambda: ["simulation", "production"])
    expected_previous_digest: str | None = Field(
        default=None,
        pattern="^sha256:[a-f0-9]{64}$",
    )


class CBSSemanticViabilityRequest(BaseModel):
    capability_contracts: list[dict[str, Any]] = Field(default_factory=list, max_length=256)
    evidence_claims: list[dict[str, Any]] = Field(default_factory=list, max_length=256)
    evidence_assessments: list[dict[str, Any]] = Field(default_factory=list, max_length=256)


class CBSEvidenceReviewRequest(BaseModel):
    source_assessment_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    action: Literal["reassess", "revoke"]
    reason: str = Field(default="", max_length=1024)
    expected_review_digest: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


def _service(ctx: AgentContext) -> ApplicationCBSService:
    return ApplicationCBSService(Path(ctx.paths.state_dir()).resolve())


def _identity_store(ctx: AgentContext) -> LocalIdentityStore:
    return LocalIdentityStore(
        Path(ctx.paths.state_dir()).resolve() / "capability-binding-state" / "identities"
    )


@router.post("/v1/applications/{application_ref}/cbs/compilations")
def compile_application_cbs(
    application_ref: str,
    body: CBSCompilationRequest,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        compilation = _service(ctx).compile_and_register(
            application_ref=application_ref,
            acceptance=body.acceptance,
            environment_profile_ref=body.environment_profile_ref,
            allowed_modes=body.allowed_modes,
            expected_previous_digest=body.expected_previous_digest,
        )
    except ApplicationCBSConflict as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except (BuilderWorkflowError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return {"ok": True, "compilation": compilation, "activation_performed": False}


@router.get("/v1/applications/{application_ref}/cbs")
def inspect_application_cbs(
    application_ref: str,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        service = _service(ctx)
        compilation = service.inspect_requirement_source(application_ref)
        admission = service.inspect_admission(application_ref)
    except (ApplicationCBSConflict, BuilderWorkflowError, OSError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="cbs_requirement_source_unavailable") from exc
    if compilation is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CBS compilation not found")
    source = browser_cbs_requirement_source(compilation)
    return {
        "ok": True,
        "compilation": source,
        "requirement_source": source,
        "requirement_source_kind": (
            "builder_compilation"
            if compilation.get("schema") == "adaos.builder.cbs_compilation.v1"
            else "portable_semantic_requirement_set"
        ),
        "admission": browser_cbs_admission(admission),
        "activation_performed": False,
    }


@router.post("/v1/applications/{application_ref}/cbs/semantic-viability")
def assess_application_cbs(
    application_ref: str,
    body: CBSSemanticViabilityRequest,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        return _service(ctx).semantic_viability(
            application_ref,
            capability_contracts=body.capability_contracts,
            evidence_claims=body.evidence_claims,
            evidence_assessments=body.evidence_assessments,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="CBS compilation not found") from exc
    except (ApplicationCBSConflict, BuilderWorkflowError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@router.get("/v1/applications/{application_ref}/cbs/admissions/{admission_digest}/evidence")
def inspect_cbs_evidence(
    application_ref: str,
    admission_digest: str,
    offset: int = Query(default=0, ge=0),
    limit: int = Query(default=50, ge=1, le=100),
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        page = NativeApplicationCBSAdmissionService(Path(ctx.paths.state_dir())).observe_evidence_reviews(
            application_ref, admission_digest, offset=offset, limit=limit,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="CBS admission or evidence unavailable") from exc
    except (OSError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="cbs_evidence_observation_unavailable") from exc
    return {"ok": True, **page}


@router.post("/v1/applications/{application_ref}/cbs/admissions/{admission_digest}/evidence")
def review_cbs_evidence(
    application_ref: str,
    admission_digest: str,
    body: CBSEvidenceReviewRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    actor = getattr(request.state, "adaos_verified_caller", None)
    if actor is None or getattr(request.state, "adaos_owner_node_credential", False) is not True:
        raise HTTPException(status_code=403, detail="node_owner_required")
    try:
        reviewed = NativeApplicationCBSAdmissionService(Path(ctx.paths.state_dir())).review_evidence(
            application_ref, admission_digest, source_assessment_digest=body.source_assessment_digest,
            action=body.action, reason=body.reason.strip(), actor_ref=actor.ref(),
            expected_review_digest=body.expected_review_digest, workspace_root=Path(ctx.paths.workspace_dir()),
        )
    except (FileNotFoundError, KeyError) as exc:
        raise HTTPException(status_code=404, detail="CBS admission or evidence unavailable") from exc
    except EvidenceReviewConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (OSError, ActivationError, ChannelError) as exc:
        raise HTTPException(status_code=503, detail="cbs_evidence_review_unavailable") from exc
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "ok": True, "claim_digest": reviewed["assessment"]["claim_digest"],
        "status": reviewed["assessment"]["status"], "evaluated_at": reviewed["assessment"]["evaluated_at"],
        "review_digest": reviewed["review_digest"],
    }


@router.get("/v1/cbs/state-spaces/inspect")
def inspect_cbs_state_space(
    state_space_ref: str,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    """Inspect local state identity; this endpoint has no mutation authority."""

    store = _identity_store(ctx)
    try:
        state_space = store.latest(state_space_ref, StateSpace)
        if state_space is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="StateSpace not found",
            )
        custodian_ref = str(state_space.to_dict()["custodian_binding_instance_ref"])
        binding = store.latest(custodian_ref, BindingInstance)
        inspection = inspect_state_identity(
            state_space,
            binding_instance=binding,
            observations=store.observations(
                subject_ref=state_space.stable_ref,
                subject_revision_digest=state_space.digest,
            ),
        )
    except HTTPException:
        raise
    except (LocalIdentityConflict, OSError, ValueError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="cbs_state_inspection_unavailable") from exc
    return {"ok": True, "inspection": inspection, "activation_performed": False}


__all__ = ["router"]
