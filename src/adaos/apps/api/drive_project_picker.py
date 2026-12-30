"""Desktop access to AdaOS Drive project archive selection."""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from adaos.apps.api.desktop_access import require_desktop_caller
from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
from adaos.services.drive_project_picker import DriveProjectPicker, DriveProjectPickerError
from adaos.services.policy.caller import CallerAccessDenied

router = APIRouter(prefix="/drive/project-picker", dependencies=[Depends(require_desktop_caller)])


def _scope(request: Request, webspace_id: str, scenario_id: str) -> tuple[str, str | None]:
    actor = request.state.adaos_verified_caller
    principal = getattr(request.state, "adaos_desktop_principal", None) or DesktopPrincipal(actor)
    if actor.kind != "user":
        raise HTTPException(403, "drive_picker_desktop_owner_required")
    try:
        access = DesktopAccessService()
        access.require(principal, webspace_id, administer=True)
        manifest = access.require_attachment_manifest(principal, webspace_id)
        if manifest.current_scenario_overlay != scenario_id:
            raise CallerAccessDenied("drive_picker_scenario_changed")
    except CallerAccessDenied as exc:
        raise HTTPException(403, "drive_picker_access_denied") from exc
    return actor.id, manifest.selection_revision


@router.get("")
def browse(request: Request, webspace_id: str, scenario_id: str, source_id: str | None = None,
           relative: str = ""):
    _scope(request, webspace_id, scenario_id)
    try:
        return DriveProjectPicker.from_context().browse(source_id, relative)
    except (OSError, DriveProjectPickerError) as exc:
        raise HTTPException(409, "drive_picker_location_unavailable") from exc


class DriveSelectionRequest(BaseModel):
    webspace_id: str = Field(min_length=1, max_length=128)
    scenario_id: str = Field(min_length=1, max_length=128)
    source_id: str = Field(min_length=1, max_length=128)
    relative: str = Field(max_length=1024)
    mode: Literal["import", "export"]


@router.post("")
def select(request: Request, body: DriveSelectionRequest):
    actor, selection_revision = _scope(request, body.webspace_id, body.scenario_id)
    try:
        return {"selection": DriveProjectPicker.from_context().select(
            user=actor, selection_revision=selection_revision, **body.model_dump(),
        )}
    except (OSError, DriveProjectPickerError) as exc:
        raise HTTPException(409, "drive_picker_location_unavailable") from exc
