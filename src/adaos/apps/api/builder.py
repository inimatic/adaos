from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.requests import ClientDisconnect

from adaos.apps.api.auth import require_token
from adaos.apps.api.desktop_access import require_desktop_caller
from adaos.domain.development_validation import MAX_PRESERVED_PYTEST_WALL_SECONDS
from adaos.sdk.developer import artifact_context
from adaos.sdk.developer.projects import DeveloperProjectError
from adaos.services.builder import (
    BuilderAutomationService,
    BuilderProjectCatalogService,
    BuilderProjectSourceService,
    BuilderUIStudioError,
    BuilderUIStudioService,
    BuilderWorkflowError,
    BuilderWorkflowService,
    BuilderWorkbenchService,
    BuilderWorkspaceService,
)


router = APIRouter(dependencies=[Depends(require_token)])


class InterfaceLanguageSettingsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    languages: list[str] = Field(max_length=5)
    user_locale: str = Field(default="en", max_length=24)


class LocalizationApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    change_id: str = Field(min_length=1, max_length=160)
    locale: str = Field(min_length=2, max_length=24)
    expected_delta_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    translations: dict[str, str] = Field(max_length=4096)
    confirmed: bool = False


@router.get("/localization/{scenario_id}/settings", dependencies=[Depends(require_desktop_caller)])
def get_interface_language_settings(scenario_id: str, user_locale: str = "en") -> dict[str, Any]:
    from adaos.sdk.builder import localization

    try:
        return localization.settings(scenario_id, user_locale=user_locale)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.put("/localization/{scenario_id}/settings", dependencies=[Depends(require_desktop_caller)])
def configure_interface_languages(scenario_id: str, body: InterfaceLanguageSettingsRequest) -> dict[str, Any]:
    from adaos.sdk.builder import localization

    try:
        return localization.configure(scenario_id, languages=body.languages, user_locale=body.user_locale)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/localization/{scenario_id}/delta", dependencies=[Depends(require_desktop_caller)])
def read_localization_delta(scenario_id: str, locale: str) -> dict[str, Any]:
    from adaos.sdk.builder import localization

    try:
        return localization.plan(scenario_id, locale=locale)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/localization/{scenario_id}/delta", dependencies=[Depends(require_desktop_caller)])
def apply_localization_delta(scenario_id: str, body: LocalizationApplyRequest) -> dict[str, Any]:
    from adaos.sdk.builder import localization

    if not body.confirmed:
        raise HTTPException(status_code=409, detail="Confirm the exact localization delta first")
    try:
        return localization.apply(scenario_id, change_id=body.change_id, locale=body.locale,
                                  expected_delta_digest=body.expected_delta_digest, translations=body.translations)
    except (ValueError, FileNotFoundError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class ProjectSourceCheckpointRequest(BaseModel):
    change_id: str = Field(min_length=1, max_length=128)
    operation_id: str = Field(min_length=1, max_length=128)


@router.post('/projects/{project_id}/source/checkpoint')
def checkpoint_project_source(project_id: str, body: ProjectSourceCheckpointRequest) -> dict[str, Any]:
    from adaos.sdk.builder.artifacts import checkpoint_project
    from adaos.services.artifact_pipeline.project_source_sync import SourceSyncError
    from adaos.services.artifact_pipeline.source_snapshots import SourceSnapshotError
    from adaos.services.development_source_admission import SourceAdmissionError
    from adaos.services.root.client import RootHttpError
    try:
        return checkpoint_project(project_id=project_id, change_id=body.change_id, operation_id=body.operation_id)
    except (SourceSyncError, SourceSnapshotError, SourceAdmissionError, RootHttpError) as exc:
        raise HTTPException(status_code=409, detail={'code': getattr(exc, 'code', 'source_delivery_unverified'),
                                                   'message': str(exc)}) from exc


@router.get('/projects/{project_id}/source/status')
def project_source_status(project_id: str, change_id: str) -> dict[str, Any]:
    from adaos.sdk.builder.artifacts import project_source_status as observe
    from adaos.services.artifact_pipeline.project_source_sync import SourceSyncError
    from adaos.services.artifact_pipeline.source_snapshots import SourceSnapshotError
    from adaos.services.development_source_admission import SourceAdmissionError
    try:
        return observe(project_id=project_id, change_id=change_id)
    except (SourceSyncError, SourceSnapshotError, SourceAdmissionError) as exc:
        raise HTTPException(status_code=409, detail={'code': getattr(exc, 'code', 'source_snapshot_invalid'), 'message': str(exc)}) from exc


class ModalSettingsRequest(BaseModel):
    kind: str = Field(pattern="^(skill|scenario)$")
    object_id: str = Field(min_length=1)
    modal_id: str = Field(min_length=1)
    width: float = Field(ge=25, le=100)
    height: float = Field(ge=25, le=100)
    expected_digest: str = Field(min_length=1)
    confirmed: bool = False


@router.get("/modal-settings")
def read_modal_settings(kind: str, object_id: str, modal_id: str) -> dict[str, Any]:
    from adaos.sdk.developer import modal_settings
    try:
        return modal_settings.read(kind, object_id, modal_id)
    except (ValueError, OSError, DeveloperProjectError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.patch("/modal-settings")
def save_modal_settings(body: ModalSettingsRequest) -> dict[str, Any]:
    from adaos.sdk.developer import modal_settings
    if not body.confirmed:
        raise HTTPException(status_code=409, detail="Confirm the DEV source edit first")
    try:
        return modal_settings.write(body.kind, body.object_id, body.modal_id, width=body.width,
                                    height=body.height, expected_digest=body.expected_digest)
    except (ValueError, OSError, DeveloperProjectError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


def _get_service() -> BuilderWorkspaceService:
    return BuilderWorkspaceService.from_context()


def _get_workbench_service() -> BuilderWorkbenchService:
    return BuilderWorkbenchService.from_context()


def _get_automation_service() -> BuilderAutomationService:
    return BuilderAutomationService.from_context()


def _get_project_catalog_service() -> BuilderProjectCatalogService:
    return BuilderProjectCatalogService.from_context()


def _get_project_source_service() -> BuilderProjectSourceService:
    return BuilderProjectSourceService.from_context()


def _get_workflow_service() -> BuilderWorkflowService:
    return BuilderWorkflowService.from_context()


def _get_ui_studio_service() -> BuilderUIStudioService:
    return BuilderUIStudioService.from_context()


class BuilderUIStudioCreateRequest(BaseModel):
    intent: dict[str, Any]


class BuilderUIStudioProposeRequest(BaseModel):
    object_type: str = Field(pattern="^(project|scenario)$")
    object_id: str = Field(min_length=1, max_length=128)
    prompt: str = Field(min_length=1, max_length=8000)
    model: str = Field(min_length=1, max_length=160)
    reasoning_effort: str = Field(default="medium", pattern="^(low|medium|high|xhigh)$")
    max_tokens: int = Field(default=8192, ge=1024, le=16384)
    timeout_s: float = Field(default=300, ge=10, le=900)


class BuilderUIStudioSelectRequest(BaseModel):
    option_id: str = Field(min_length=1, max_length=128)


class BuilderUIStudioStageRequest(BaseModel):
    option_id: str | None = Field(default=None, min_length=1, max_length=128)


class BuilderUIStudioPreviewRequest(BaseModel):
    option_id: str | None = Field(default=None, min_length=1, max_length=128)
    source_webspace_id: str = Field(default="desktop", min_length=1, max_length=160)


class BuilderUIStudioLinkRequest(BaseModel):
    revision: str = Field(min_length=1, max_length=64)
    source_webspace_id: str = Field(default="desktop", min_length=1, max_length=160)


class BuilderDraftRequest(BaseModel):
    kind: str = Field(default="skill", description="skill, scenario, or descriptor_fix")
    artifact_id: str = Field(..., min_length=1)
    source_idea: str = Field(..., min_length=1)
    webspace_id: str | None = None
    task_id: str | None = None
    source: dict[str, Any] | None = None
    template_id: str | None = None
    target_kind: str | None = None
    target_root: str | None = None
    descriptor_changes: dict[str, Any] | None = None
    links: dict[str, Any] | None = None


class BuilderPreviewRequest(BaseModel):
    draft_id: str = Field(..., min_length=1)
    approval_profile: str | None = Field(default=None, description="Builder approval profile id.")
    webspace_id: str | None = None


class BuilderRealizeRequest(BaseModel):
    draft_id: str | None = Field(default=None, min_length=1)
    target: dict[str, Any] | None = None
    artifacts: dict[str, Any] | None = None
    repo: dict[str, Any] | None = None
    constraints: dict[str, Any] | None = None
    mcp: dict[str, Any] | None = None
    acceptance: dict[str, Any] | None = None
    links: dict[str, Any] | None = None
    source_session_id: str | None = None
    source_conversation_id: str | None = None
    user_subnet_id: str | None = None
    submit_remote: bool = False
    create_pending_action: bool = True


class BuilderWorkbenchEnsureRequest(BaseModel):
    webspace_id: str | None = None
    active_draft_id: str | None = None
    runtime_scenario_id: str | None = None
    prototype_review_revision: str | None = Field(default=None, min_length=1, max_length=80)


class BuilderActiveDraftRequest(BaseModel):
    webspace_id: str | None = None
    draft_id: str | None = None
    runtime_scenario_id: str | None = None


class BuilderAutomationStartRequest(BaseModel):
    object_type: str = Field(..., pattern="^(skill|scenario|project)$")
    object_id: str = Field(..., min_length=1)
    implementation_brief: str = Field(..., min_length=1)
    confirmed_technical_application_id: str | None = Field(
        default=None,
        pattern="^[a-z0-9][a-z0-9_.-]{0,127}$",
    )
    webspace_id: str = "desktop"
    conversation_id: str | None = None
    brief_path: str | None = None
    change_set_id: str | None = None
    prototype_handoff: dict[str, Any] | None = None
    development_session_id: str | None = None
    links: dict[str, Any] | None = None
    execution_budget: dict[str, Any] | None = None
    agent_profile: dict[str, Any] | None = None
    mcp: dict[str, Any] | None = None


class BuilderAutomationTurnRequest(BaseModel):
    text: str = Field(..., min_length=1)
    object_type: str | None = Field(default=None, pattern="^(skill|scenario|project)$")
    object_id: str | None = None
    webspace_id: str | None = None
    execution_budget: dict[str, Any] | None = None


class BuilderAutomationRecoveryRequest(BaseModel):
    object_type: str = Field(..., pattern="^(skill|scenario|project)$")
    object_id: str = Field(..., min_length=1)
    permission_decision: dict[str, Any] | None = None


class BuilderAutomationPreservedCandidateRequest(BuilderAutomationRecoveryRequest):
    source_task_id: str | None = Field(default=None, min_length=1)


class BuilderAutomationPreservedValidationRequest(BuilderAutomationPreservedCandidateRequest):
    validation_timeout_seconds: int | None = Field(
        default=None, strict=True, ge=1, le=MAX_PRESERVED_PYTEST_WALL_SECONDS
    )
    reviewed_manifest_preflight: str | None = Field(default=None, pattern=r"^sha256:[a-f0-9]{64}$")


class BuilderAutomationRepackageRequest(BuilderAutomationRecoveryRequest):
    publication_project_ref: str = Field(..., pattern="^project:[a-z0-9][a-z0-9_.-]{0,127}$")
    actor: str = Field(default="user:owner", min_length=1)
    idempotency_key: str = Field(..., min_length=1)
    reason: str = ""


class BuilderWorkflowTransitionRequest(BaseModel):
    object_type: str = Field(..., pattern="^(skill|scenario|project)$")
    object_id: str = Field(..., min_length=1)
    action: str = Field(..., min_length=1)
    actor: str = "builder.api"
    reason: str | None = None
    metadata: dict[str, Any] | None = None
    expected_generation: int | None = Field(default=None, ge=0)


class BuilderWorkflowCommandRequest(BaseModel):
    object_type: str = Field(..., pattern="^(skill|scenario|project)$")
    object_id: str = Field(..., min_length=1)
    command: str = Field(..., min_length=1)
    actor: str = Field(default="builder.api", min_length=1)
    idempotency_key: str = Field(..., min_length=1)
    input: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class BuilderTrialDecisionRequest(BaseModel):
    object_type: str = Field(..., pattern="^(skill|scenario|project)$")
    object_id: str = Field(..., min_length=1)
    decision: str = Field(..., pattern="^(accept|revise|rollback)$")
    actor: str = Field(default="user:owner", min_length=1)
    reason: str = ""
    rejection_class: str | None = Field(
        default=None,
        pattern="^(requirement_ambiguity|builder_misread_user|sdk_doc_ambiguity|sdk_capability_gap|weak_patch|insufficient_validation)$",
    )
    expected_candidate_id: str = Field(..., min_length=1)
    expected_candidate_digest: str = Field(..., pattern="^sha256:[0-9a-f]{64}$")


class BuilderSourceRecoveryApplyRequest(BaseModel):
    kind: str = Field(..., pattern="^(skill|scenario|project)$")
    artifact_id: str = Field(..., min_length=1)
    expected_plan_digest: str = Field(..., pattern="^sha256:[0-9a-f]{64}$")
    decisions: dict[str, str] = Field(default_factory=dict)
    project_id: str | None = None
    actor: str = Field(default="builder.api", min_length=1)


class BuilderLocalSourceForkRequest(BaseModel):
    kind: str = Field(..., pattern="^(skill|scenario)$")
    artifact_id: str = Field(..., min_length=1)
    project_id: str | None = None
    actor: str = Field(default="builder.api", min_length=1)


@router.get("/approval-profiles")
def approval_profiles(service: BuilderWorkspaceService = Depends(_get_service)) -> dict[str, Any]:
    return {"ok": True, "profiles": service.approval_profiles()}


@router.get("/source-recovery/plan")
def source_recovery_plan(
    kind: str,
    artifact_id: str,
    project_id: str | None = None,
    service: BuilderWorkspaceService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        plan = service.development_source_recovery_plan(
            kind=kind,
            artifact_id=artifact_id,
            project_id=project_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "plan": plan}


@router.post("/source-recovery/apply")
def apply_source_recovery(
    body: BuilderSourceRecoveryApplyRequest,
    service: BuilderWorkspaceService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        receipt = service.apply_development_source_recovery(
            kind=body.kind,
            artifact_id=body.artifact_id,
            expected_plan_digest=body.expected_plan_digest,
            decisions=body.decisions,
            project_id=body.project_id,
            actor=body.actor,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "receipt": receipt}


@router.post("/source-recovery/local-fork")
def create_local_source_fork(
    body: BuilderLocalSourceForkRequest,
    service: BuilderWorkspaceService = Depends(_get_service),
) -> dict[str, Any]:
    try:
        receipt = service.create_local_fork(
            kind=body.kind,
            artifact_id=body.artifact_id,
            project_id=body.project_id,
            actor=body.actor,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"ok": True, "receipt": receipt}


@router.put("/projects/{kind}/{project_id}/sources/{filename:path}")
async def add_project_source(
    kind: str,
    project_id: str,
    filename: str,
    request: Request,
    role: str = "source",
    expected_size_bytes: int | None = None,
    service: BuilderProjectSourceService = Depends(_get_project_source_service),
) -> dict[str, Any]:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > service.max_source_bytes:
                raise HTTPException(status_code=413, detail=f"source exceeds max size: {service.max_source_bytes} bytes")
        except ValueError:
            raise HTTPException(status_code=400, detail="invalid content-length") from None
    chunks: list[bytes] = []
    size = 0
    try:
        async for chunk in request.stream():
            size += len(chunk)
            if size > service.max_source_bytes:
                raise HTTPException(status_code=413, detail=f"source exceeds max size: {service.max_source_bytes} bytes")
            chunks.append(bytes(chunk))
    except ClientDisconnect as exc:
        raise HTTPException(status_code=499, detail="upload client disconnected") from exc
    if expected_size_bytes is not None and size != int(expected_size_bytes):
        raise HTTPException(
            status_code=400,
            detail=f"upload size mismatch: expected {int(expected_size_bytes)} bytes, received {size} bytes",
        )
    try:
        return service.add_bytes(
            kind=kind,
            project_id=project_id,
            name=filename,
            payload=b"".join(chunks),
            media_type=request.headers.get("content-type"),
            role=role,
            origin={"kind": "builder_upload"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{kind}/{project_id}/sources")
def get_project_sources(
    kind: str,
    project_id: str,
    service: BuilderProjectSourceService = Depends(_get_project_source_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "state": service.get_state(kind, project_id), "bundle": service.current_bundle(kind, project_id)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/{kind}/{project_id}/sources/{digest}/content")
def get_project_source_content(
    kind: str,
    project_id: str,
    digest: str,
    service: BuilderProjectSourceService = Depends(_get_project_source_service),
) -> Response:
    normalized = digest if digest.startswith("sha256:") else f"sha256:{digest}"
    try:
        bundle = service.current_bundle(kind, project_id)
        source = next((item for item in bundle.get("sources") or [] if item.get("digest") == normalized), None)
        if source is None:
            raise FileNotFoundError("source is not a member of the current project SourceBundle")
        return Response(content=service.read_source(normalized), media_type=str(source.get("media_type") or "application/octet-stream"))
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/projects/skill/{skill_id}/artifacts/{group_id}/{artifact_id}/content")
def get_skill_artifact_content(
    skill_id: str,
    group_id: str,
    artifact_id: str,
    download: bool = False,
) -> FileResponse:
    """Stream one manifest-admitted DEV artifact without exposing a native path."""

    try:
        resolved = artifact_context.resolve(skill_id, group_id, artifact_id)
    except artifact_context.ArtifactContextError as exc:
        message = str(exc)
        status = 404 if "was not found" in message or "is missing" in message else 400
        raise HTTPException(status_code=status, detail=message) from exc
    filename = str(resolved.get("path") or artifact_id)
    media_type = artifact_context.media_type_for_name(filename, str(resolved.get("media_type") or ""))
    return FileResponse(
        str(resolved["native_path"]),
        media_type=media_type,
        filename=filename if download else None,
        content_disposition_type="attachment" if download else "inline",
    )


@router.post("/draft")
def create_draft(body: BuilderDraftRequest, service: BuilderWorkspaceService = Depends(_get_service)) -> dict[str, Any]:
    try:
        return service.create_draft(
            kind=body.kind,
            artifact_id=body.artifact_id,
            source_idea=body.source_idea,
            task_id=body.task_id,
            source=body.source,
            template_id=body.template_id,
            target_kind=body.target_kind,
            target_root=body.target_root,
            descriptor_changes=body.descriptor_changes,
            links=body.links,
            webspace_id=body.webspace_id,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: str, service: BuilderWorkspaceService = Depends(_get_service)) -> dict[str, Any]:
    try:
        return {"ok": True, "draft": service.load_draft(draft_id)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/preview")
def preview(body: BuilderPreviewRequest, service: BuilderWorkspaceService = Depends(_get_service)) -> dict[str, Any]:
    try:
        return service.preview(draft_id=body.draft_id, approval_profile=body.approval_profile, webspace_id=body.webspace_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/realize")
def create_realize_request(body: BuilderRealizeRequest, service: BuilderWorkspaceService = Depends(_get_service)) -> dict[str, Any]:
    try:
        return service.create_realize_request(
            draft_id=body.draft_id,
            target=body.target,
            artifacts=body.artifacts,
            repo=body.repo,
            constraints=body.constraints,
            mcp=body.mcp,
            acceptance=body.acceptance,
            links=body.links,
            source_session_id=body.source_session_id,
            source_conversation_id=body.source_conversation_id,
            user_subnet_id=body.user_subnet_id,
            submit_remote=body.submit_remote,
            create_pending_action=body.create_pending_action,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/automation/start")
def start_automation(
    body: BuilderAutomationStartRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    try:
        return service.start_from_execute(
            object_type=body.object_type,
            object_id=body.object_id,
            implementation_brief=body.implementation_brief,
            confirmed_technical_application_id=body.confirmed_technical_application_id,
            webspace_id=body.webspace_id,
            conversation_id=body.conversation_id,
            brief_path=body.brief_path,
            change_set_id=body.change_set_id,
            prototype_handoff=body.prototype_handoff,
            development_session_id=body.development_session_id,
            links=body.links,
            execution_budget=body.execution_budget,
            agent_profile=body.agent_profile,
            mcp=body.mcp,
        )
    except (FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/automation/turn")
def submit_automation_turn(
    body: BuilderAutomationTurnRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    try:
        return service.submit_turn(
            text=body.text,
            object_type=body.object_type,
            object_id=body.object_id,
            webspace_id=body.webspace_id,
            execution_budget=body.execution_budget,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/automation/status")
def automation_status(
    object_type: str,
    object_id: str,
    details: bool = False,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    return service.status(
        object_type=object_type,
        object_id=object_id,
        include_session=details,
    )


class BuilderUsdBudgetRequest(BaseModel):
    scope: str = Field(min_length=1, max_length=300)
    limit_usd: float = Field(gt=0, allow_inf_nan=False)
    default_reserve_usd: float = Field(gt=0, allow_inf_nan=False)
    authorization_ref: str = Field(min_length=1, max_length=500)


@router.post('/spend/configure')
def configure_spend(body: BuilderUsdBudgetRequest) -> dict[str, Any]:
    from adaos.services.builder.spend_ledger import BuilderSpendLedger
    try:
        return BuilderSpendLedger().configure(**body.model_dump())
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get('/spend')
def read_spend(scope: str, run_id: str | None = None) -> dict[str, Any]:
    from adaos.services.builder.spend_ledger import BuilderSpendLedger
    return BuilderSpendLedger().snapshot(scope, run_id=run_id)


@router.post("/automation/recover-validated")
def recover_validated_automation(
    body: BuilderAutomationRecoveryRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    """Resume validated post-Codex work inside the initialized node context."""

    try:
        return service.recover_validated_result(
            object_type=body.object_type,
            object_id=body.object_id,
            permission_decision=body.permission_decision,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/automation/preserved-candidate/preflight")
def preflight_preserved_automation_candidate(
    body: BuilderAutomationPreservedCandidateRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    """Inspect a retained candidate without creating a task or starting Codex."""

    try:
        return service.preflight_preserved_candidate(
            object_type=body.object_type,
            object_id=body.object_id,
            source_task_id=body.source_task_id,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/automation/preserved-candidate/validate")
def validate_preserved_automation_candidate(
    body: BuilderAutomationPreservedValidationRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    """Create a successor validation task whose model policy is fail-closed."""

    try:
        return service.validate_preserved_candidate(
            object_type=body.object_type,
            object_id=body.object_id,
            source_task_id=body.source_task_id,
            validation_timeout_seconds=body.validation_timeout_seconds,
            **({"reviewed_manifest_preflight": body.reviewed_manifest_preflight}
               if body.reviewed_manifest_preflight is not None else {}),
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/automation/reconcile-checkpoint")
def reconcile_automation_checkpoint(
    body: BuilderAutomationRecoveryRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    """Retry failed Forge checkpoints without submitting another Codex task."""

    try:
        return service.reconcile_checkpoint(
            object_type=body.object_type,
            object_id=body.object_id,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/automation/repackage-checkpoint")
def repackage_automation_checkpoint(
    body: BuilderAutomationRepackageRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    """Allocate a new Project version for exact already-validated source."""

    try:
        return service.repackage_checkpoint(
            object_type=body.object_type,
            object_id=body.object_id,
            publication_project_ref=body.publication_project_ref,
            actor=body.actor,
            idempotency_key=body.idempotency_key,
            reason=body.reason,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/trial/decision")
def decide_trial(
    body: BuilderTrialDecisionRequest,
    service: BuilderAutomationService = Depends(_get_automation_service),
) -> dict[str, Any]:
    try:
        return service.decide_aprobation(
            object_type=body.object_type,
            object_id=body.object_id,
            decision=body.decision,
            actor=body.actor,
            reason=body.reason,
            rejection_class=body.rejection_class,
            expected_candidate_id=body.expected_candidate_id,
            expected_candidate_digest=body.expected_candidate_digest,
        )
    except (FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/workflow")
def workflow_state(
    object_type: str,
    object_id: str,
    service: BuilderWorkflowService = Depends(_get_workflow_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "workflow": service.describe(object_type, object_id)}
    except (FileNotFoundError, BuilderWorkflowError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/workflow/command")
def invoke_workflow_command(
    body: BuilderWorkflowCommandRequest,
    service: BuilderWorkflowService = Depends(_get_workflow_service),
) -> dict[str, Any]:
    """Invoke a canonical Builder command through the same ingress as chat."""

    try:
        return service.invoke_command(
            body.object_type,
            body.object_id,
            body.command,
            actor=body.actor,
            idempotency_key=body.idempotency_key,
            input_value=body.input,
            metadata=body.metadata,
        )
    except (FileNotFoundError, BuilderWorkflowError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/workflow/transition")
def transition_workflow(
    body: BuilderWorkflowTransitionRequest,
    service: BuilderWorkflowService = Depends(_get_workflow_service),
) -> dict[str, Any]:
    try:
        return service.transition(
            body.object_type,
            body.object_id,
            body.action,
            actor=body.actor,
            reason=body.reason,
            metadata=body.metadata,
            expected_generation=body.expected_generation,
        )
    except (FileNotFoundError, BuilderWorkflowError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/previews/{preview_id}")
def get_preview(preview_id: str, service: BuilderWorkspaceService = Depends(_get_service)) -> dict[str, Any]:
    try:
        return {"ok": True, "preview": service.load_preview(preview_id)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/workbench/ensure")
async def ensure_workbench(
    body: BuilderWorkbenchEnsureRequest,
    request: Request,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    try:
        if body.prototype_review_revision is not None:
            if not body.webspace_id or not body.runtime_scenario_id or body.active_draft_id:
                raise ValueError("Provide the source desktop, scenario and exact prototype revision")
            await service.ensure_dev_webspace(body.webspace_id, runtime_scenario_id=body.runtime_scenario_id,
                prototype_review_revision=body.prototype_review_revision, wait_for_rebuild=False)
            review = service.observed_prototype_preview(body.webspace_id, body.runtime_scenario_id, body.prototype_review_revision)
            if review["status"] == "ready":
                from adaos.services.builder.prototype_visual_review import enqueue_review

                preview = review["evidence"]["preview_webspace_id"]
                try:
                    _require_prototype_preview_access(request, preview)
                    await asyncio.to_thread(enqueue_review, service, source=body.webspace_id, preview=preview,
                        scenario=body.runtime_scenario_id, revision=body.prototype_review_revision,
                        operation_id=review["operation_id"], retry=True)
                except (HTTPException, OSError, RuntimeError, ValueError) as exc:
                    logging.getLogger(__name__).debug('Visual review could not resume: %s', type(exc).__name__)
            return {"ok": bool(review.get("operation_id") and review["status"] not in {"failed", "drifted"}), "review": review}
        binding = await service.ensure_dev_webspace(body.webspace_id, active_draft_id=body.active_draft_id,
                                                    runtime_scenario_id=body.runtime_scenario_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "binding": binding}


@router.get("/workbench/binding")
def get_workbench_binding(
    webspace_id: str | None = None,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    return {"ok": True, "binding": service.get_workspace_binding(webspace_id)}


@router.get("/workbench/review-preview")
def get_review_preview(
    request: Request, source_webspace_id: str, operation_id: str,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    """Read the exact selected Preview; scoped credentials confer no new grant."""
    from adaos.services.desktop_access import DesktopAccessService
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.builder.errors import PreviewOperationSuperseded

    principal = getattr(request.state, "adaos_desktop_principal", None)
    policy = DesktopAccessService() if principal is not None else None
    try:
        if policy is not None:
            policy.require(principal, source_webspace_id, administer=True)
            policy.require_attachment(principal, source_webspace_id)
        result = service.review_preview_destination(source_webspace_id, operation_id)
        if policy is not None:
            policy.require_attachment(principal, result["preview_webspace_id"])
        return {"ok": True, **result}
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail="review_preview_access_denied") from exc
    except PreviewOperationSuperseded as exc:
        raise HTTPException(status_code=409, detail={"code": "review_preview_superseded", "message": str(exc)}) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail={"code": "review_preview_unavailable", "message": str(exc)}) from exc


class PrototypeViewportRequest(BaseModel):
    preview_webspace_id: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=1, max_length=128)
    ui_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    operation_id: str | None = Field(default=None, max_length=128)
    width: int = Field(strict=True, ge=240, le=10000)
    height: int = Field(strict=True, ge=240, le=10000)


def _prototype_views(request: Request, preview_webspace_id: str, revision: str, ui_digest: str,
                     operation_id: str | None, *, width: int | None = None, height: int | None = None) -> dict:
    from adaos.services.builder.human_review import owner_observation, review_viewports, reviewable_preview
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.policy.caller import CallerAccessDenied

    actor = request.state.adaos_verified_caller
    if actor.kind != "user":
        raise HTTPException(status_code=403, detail="prototype_reviewer_required")
    principal = getattr(request.state, "adaos_desktop_principal", None) or DesktopPrincipal(actor)
    workbench, workflow = _get_workbench_service(), _get_workflow_service()
    try:
        policy = DesktopAccessService()
        relation = workbench.relationships.require_preview_target(preview_webspace_id)
        source = relation.source_webspace_id
        policy.require(principal, source, administer=True)
        policy.require_attachment(principal, source)
        policy.require_attachment(principal, preview_webspace_id)
        preview, plan = reviewable_preview(workbench, workflow, source)
        evidence = preview["evidence"]
        if (preview["preview_webspace_id"] != preview_webspace_id or evidence["revision"] != revision
                or evidence["ui_digest"] != ui_digest or operation_id and evidence["operation_id"] != operation_id):
            raise ValueError("The Prototype Preview changed. Open the reviewed edition again")
        observations = review_viewports(workflow.state_dir, source, owner_observation(preview), plan, actor.ref(),
                                        width=width, height=height)
        return {"ok": True, "review": observations}
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail="prototype_review_access_denied") from exc
    except (ValueError, BuilderWorkflowError) as exc:
        raise HTTPException(status_code=409, detail={"code": "prototype_review_unavailable", "message": str(exc)}) from exc


@router.get("/workbench/prototype-views")
def get_reviewed_prototype_views(request: Request, preview_webspace_id: str, revision: str,
                                 ui_digest: str, operation_id: str | None = None) -> dict:
    return _prototype_views(request, preview_webspace_id, revision, ui_digest, operation_id)


@router.post("/workbench/prototype-views")
def record_reviewed_prototype_view(request: Request, body: PrototypeViewportRequest) -> dict:
    return _prototype_views(request, **body.model_dump())


def _require_prototype_preview_access(request: Request, preview_webspace_id: str) -> BuilderWorkbenchService:
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.policy.caller import CallerAccessDenied

    actor = request.state.adaos_verified_caller
    if actor.kind != "user":
        raise HTTPException(status_code=403, detail="prototype_reviewer_required")
    principal = getattr(request.state, "adaos_desktop_principal", None) or DesktopPrincipal(actor)
    workbench = _get_workbench_service()
    try:
        source = workbench.relationships.require_preview_target(preview_webspace_id).source_webspace_id
        access = DesktopAccessService()
        access.require(principal, source, administer=True)
        access.require_attachment(principal, source)
        access.require_attachment(principal, preview_webspace_id)
        return workbench
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail="prototype_review_access_denied") from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="prototype_preview_unavailable") from exc


@router.get("/workbench/prototype-visual-review", dependencies=[Depends(require_desktop_caller)])
def get_prototype_visual_review(request: Request, preview_webspace_id: str, scenario_id: str,
                                revision: str, ui_digest: str) -> dict[str, Any]:
    from adaos.services.builder.prototype_visual_review import review_status

    workbench = _require_prototype_preview_access(request, preview_webspace_id)
    try:
        if not revision.isdigit() or len(revision) > 6 or not re.fullmatch(r"sha256:[a-f0-9]{64}", ui_digest):
            raise ValueError("Invalid Prototype review identity")
        status = review_status(workbench.state_dir, preview_webspace_id, scenario_id, revision, ui_digest)
        return {"ok": True, "review": status}
    except ValueError as exc:
        raise HTTPException(status_code=409, detail="prototype_review_unavailable") from exc


class BuilderStyleReviewRequest(BaseModel):
    preview_webspace_id: str = Field(min_length=1, max_length=128)
    revision: str = Field(min_length=1, max_length=128)
    experiment_id: str = Field(pattern=r"^UIX-[A-F0-9]{12}$")


@router.post("/ui-studio/approve-style", dependencies=[Depends(require_desktop_caller)])
def approve_reviewed_style(request: Request, body: BuilderStyleReviewRequest) -> dict[str, Any]:
    from adaos.services.builder.ui_studio import STAGED_REVISION
    from adaos.services.yjs.gateway_ws import live_webspace_materialization_identity

    _require_prototype_preview_access(request, body.preview_webspace_id)
    studio = _get_ui_studio_service()
    try:
        match = STAGED_REVISION.fullmatch(body.revision)
        if match is None or body.experiment_id != f"UIX-{match[1]}":
            raise ValueError("Open the staged style in Preview")
        experiment = studio.inspect(body.experiment_id)
        scenario = experiment["project_ref"].removeprefix("scenario:")
        identity = live_webspace_materialization_identity(body.preview_webspace_id)
        if (not identity or identity.get("scenario_id") != scenario
                or identity.get("revision") != body.revision):
            raise ValueError("The style preview has changed")
        return {"ok": True, "projection": studio.approve_projection(
            body.experiment_id, "style", option_id=match[2].lower(), source_revision=body.revision,
        )}
    except (ValueError, BuilderUIStudioError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/workbench/context-inspector")
def get_workbench_context_inspector(
    webspace_id: str | None = None,
    run_ref: str | None = None,
    limit: int = 20,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    return {
        "ok": True,
        "inspector": service.context_inspector(
            webspace_id,
            run_ref=run_ref,
            limit=max(1, min(int(limit), 100)),
        ),
    }


@router.get("/workbench/projects")
def list_workbench_projects(
    kind: str | None = None,
    query: str | None = None,
    limit: int = 200,
    selected_object_type: str | None = None,
    selected_object_id: str | None = None,
    webspace_id: str | None = None,
    include_archived: bool = False,
    service: BuilderProjectCatalogService = Depends(_get_project_catalog_service),
) -> list[dict[str, Any]]:
    from adaos.services.application_registry_projection import DevelopmentCatalogPreparing

    try:
        return service.list_projects(
            kind=kind,
            query=query,
            limit=limit,
            selected_object_type=selected_object_type,
            selected_object_id=selected_object_id,
            webspace_id=webspace_id,
            include_archived=include_archived,
        )
    except DevelopmentCatalogPreparing as exc:
        raise HTTPException(
            status_code=409, detail={"code": exc.reason_code, "retryable": True},
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/workbench/open")
async def open_workbench_dev_webspace(
    webspace_id: str | None = None,
    base_url: str | None = None,
    surface: str = "preview",
    runtime_scenario_id: str | None = None,
    ticket_id: str | None = None,
    selected_object_type: str | None = None,
    selected_object_id: str | None = None,
    expected_alpha_version: str | None = Query(default=None, min_length=1, max_length=128),
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    try:
        return await service.open_workbench_ready(
            webspace_id,
            base_url=base_url,
            surface=surface,
            runtime_scenario_id=runtime_scenario_id,
            ticket_id=ticket_id,
            selected_object_type=selected_object_type,
            selected_object_id=selected_object_id,
            **({"expected_alpha_version": expected_alpha_version} if expected_alpha_version is not None else {}),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.get("/workbench/dialog-widget")
def get_workbench_dialog_widget(
    webspace_id: str | None = None,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    binding = service.get_workspace_binding(webspace_id)
    widget = binding.get("dialog") if isinstance(binding.get("dialog"), dict) else service.dialog_widget_config(webspace_id)
    return {"ok": True, "widget": widget, "binding": binding}


@router.post("/workbench/active-draft")
async def set_workbench_active_draft(
    body: BuilderActiveDraftRequest,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    return {
        "ok": True,
        "binding": await service.ensure_dev_webspace(
            body.webspace_id,
            active_draft_id=body.draft_id,
            runtime_scenario_id=body.runtime_scenario_id,
        ),
    }


@router.get("/workbench/development-skills")
def list_workbench_development_skills(
    webspace_id: str | None = None,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    return service.list_development_skills(webspace_id)


@router.delete("/workbench/development-skills/{draft_id}")
def delete_workbench_development_skill(
    draft_id: str,
    webspace_id: str | None = None,
    service: BuilderWorkbenchService = Depends(_get_workbench_service),
) -> dict[str, Any]:
    result = service.delete_development_skill(draft_id, webspace_id)
    if not result.get("ok") and result.get("error") == "draft_not_found":
        raise HTTPException(status_code=404, detail=f"Builder draft not found: {draft_id}")
    return result


@router.get("/ui-studio/profiles")
def ui_studio_profiles(
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    return {"ok": True, **service.profiles()}


@router.get("/ui-studio/inventory")
def ui_studio_inventory(
    object_type: str,
    object_id: str,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {
            "ok": True,
            **service.inventory(f"{object_type.rstrip('s')}:{object_id}"),
        }
    except (BuilderUIStudioError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


class BuilderUIStudioActivityAddress(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_ref: str = Field(pattern=r"^scenario:[A-Za-z0-9_.-]{1,128}$")
    publication_ref: str = Field(pattern=r"^prototype-publication:[0-9a-f]{24}$")
    revision: str = Field(min_length=1, max_length=128)
    semantic_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    webui_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


@router.get("/ui-studio/activity-layout")
def ui_studio_activity_layout_offer(
    object_type: str, object_id: str, service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "offer": service.activity_layout_offer(f"{object_type.rstrip('s')}:{object_id}")}
    except (BuilderWorkflowError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/ui-studio/activity-layout/experiments")
def create_ui_studio_activity_layout_experiment(
    address: BuilderUIStudioActivityAddress, service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "experiment": service.create_activity_layout_experiment(address.model_dump()), "model_calls": 0}
    except (BuilderWorkflowError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/ui-studio/state")
def ui_studio_state(
    object_type: str,
    object_id: str,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {
            "ok": True,
            **service.latest(f"{object_type.rstrip('s')}:{object_id}"),
        }
    except (BuilderUIStudioError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/ui-studio/experiments")
def create_ui_studio_experiment(
    body: BuilderUIStudioCreateRequest,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "experiment": service.create_experiment(body.intent)}
    except (BuilderUIStudioError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get("/ui-studio/experiments/{experiment_id}")
def inspect_ui_studio_experiment(
    experiment_id: str,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "experiment": service.inspect(experiment_id)}
    except (BuilderUIStudioError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.post("/ui-studio/propose")
def propose_ui_studio_experiment(
    body: BuilderUIStudioProposeRequest,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return service.propose(
            project_ref=f"{body.object_type}:{body.object_id}",
            prompt=body.prompt,
            model=body.model,
            reasoning_effort=body.reasoning_effort,
            max_tokens=body.max_tokens,
            timeout_s=body.timeout_s,
        )
    except (BuilderUIStudioError, FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/ui-studio/experiments/{experiment_id}/select")
def select_ui_studio_option(
    experiment_id: str,
    body: BuilderUIStudioSelectRequest,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return {"ok": True, "experiment": service.select(experiment_id, body.option_id)}
    except (BuilderUIStudioError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/ui-studio/experiments/{experiment_id}/stage")
def stage_ui_studio_option(
    experiment_id: str,
    body: BuilderUIStudioStageRequest,
    service: BuilderUIStudioService = Depends(_get_ui_studio_service),
) -> dict[str, Any]:
    try:
        return service.stage(experiment_id, body.option_id)
    except (BuilderUIStudioError, FileNotFoundError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/ui-studio/experiments/{experiment_id}/preview")
def preview_ui_studio_option(
    experiment_id: str,
    body: BuilderUIStudioPreviewRequest,
) -> dict[str, Any]:
    from adaos.sdk.builder import ui_studio

    try:
        return ui_studio.preview(
            experiment_id,
            body.option_id,
            source_webspace_id=body.source_webspace_id,
        )
    except (BuilderUIStudioError, FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/ui-studio/experiments/{experiment_id}/open", dependencies=[Depends(require_desktop_caller)])
def open_ui_studio_preview_link(experiment_id: str, body: BuilderUIStudioLinkRequest) -> dict[str, Any]:
    from requests import Timeout

    from adaos.sdk.builder import ui_studio

    try:
        return ui_studio.open_preview_link(
            experiment_id, body.revision, source_webspace_id=body.source_webspace_id,
        )
    except Timeout as exc:
        raise HTTPException(status_code=504, detail="UI Studio Preview materialization was not confirmed") from exc
    except (BuilderUIStudioError, FileNotFoundError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
