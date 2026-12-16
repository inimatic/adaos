"""Private durable receipt for one deferred Workspace selector per address."""

from __future__ import annotations

from dataclasses import dataclass, replace
from hashlib import sha256
import math
from pathlib import Path
import re
from typing import Any, TYPE_CHECKING
from uuid import uuid4

from adaos.services.agent_context import get_ctx
from adaos.services.artifact_pipeline.storage import atomic_write_json, read_atomic_json

if TYPE_CHECKING:
    from adaos.services.yjs.projection_convergence import NavigationSelectorReceipt


_SCHEMA = "adaos.workspace.deferred_selection.v1"


@dataclass(frozen=True, slots=True)
class DeferredWorkspaceSelection:
    receipt: NavigationSelectorReceipt
    expected_revision: str
    next_revision: str


def _selection_path(workspace_id: str) -> Path:
    key = sha256(workspace_id.encode("utf-8")).hexdigest()
    return Path(get_ctx().paths.state_dir()) / "private_recovery" / "workspace-selection" / f"{key}.json"


def _revision(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-f0-9]{32}", value) is None:
        raise ValueError("workspace_selection_revision_invalid")
    return value


def _validate_application(application_id: Any, release_digest: Any, authority_digest: Any) -> None:
    if application_id is None and release_digest is None and authority_digest is None:
        return
    if not isinstance(application_id, str) or not application_id or len(application_id) > 200:
        raise ValueError("deferred_selection_application_invalid")
    for digest in (release_digest, authority_digest):
        if not isinstance(digest, str) or re.fullmatch(r"sha256:[a-f0-9]{64}", digest) is None:
            raise ValueError("deferred_selection_authority_invalid")


def _validate_target(request_id: Any, scenario_id: Any) -> None:
    if (not isinstance(request_id, str) or not 1 <= len(request_id) <= 256
            or not isinstance(scenario_id, str) or not 1 <= len(scenario_id) <= 512):
        raise ValueError("deferred_selection_target_invalid")


def stage_deferred_selection(receipt: NavigationSelectorReceipt, expected_revision: str) -> DeferredWorkspaceSelection:
    revision = _revision(expected_revision)
    next_revision = uuid4().hex
    _validate_target(receipt.request_id, receipt.target.scenario_id)
    _validate_application(receipt.application_id, receipt.application_release_digest, receipt.runtime_authority_digest)
    access = receipt.target.desktop_access
    encoded_access = None if access is None else {
        "actor": access.principal.actor.to_dict(),
        "session_id": access.principal.session_id,
        "expires_at": access.principal.expires_at,
        "subjects": [subject.to_dict() for subject in access.subjects],
        "administer": access.administer,
    }
    atomic_write_json(_selection_path(receipt.webspace_id), {
        "schema": _SCHEMA,
        "workspace_id": receipt.webspace_id,
        "expected_revision": revision,
        "next_revision": next_revision,
        "request_id": receipt.request_id,
        "scenario_id": receipt.target.scenario_id,
        "home_navigation": receipt.target.home_navigation,
        "set_home": receipt.target.set_home,
        "application_id": receipt.application_id,
        "application_release_digest": receipt.application_release_digest,
        "runtime_authority_digest": receipt.runtime_authority_digest,
        "desktop_access": encoded_access,
    })
    return DeferredWorkspaceSelection(receipt, revision, next_revision)


def read_deferred_selection(workspace_id: str) -> DeferredWorkspaceSelection | None:
    path = _selection_path(workspace_id)
    try:
        if path.stat().st_size > 32_768:
            raise ValueError("deferred_selection_too_large")
        data = read_atomic_json(path)
    except FileNotFoundError:
        return None
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA or data.get("workspace_id") != workspace_id:
        raise ValueError("deferred_selection_scope_invalid")
    revision = _revision(data.get("expected_revision"))
    next_revision = _revision(data.get("next_revision"))
    if next_revision == revision:
        raise ValueError("deferred_selection_revision_unchanged")
    request_id, scenario_id = data.get("request_id"), data.get("scenario_id")
    _validate_target(request_id, scenario_id)
    home_navigation, set_home = data.get("home_navigation"), data.get("set_home")
    if type(home_navigation) is not bool or type(set_home) is not bool:
        raise ValueError("deferred_selection_home_invalid")
    application_id = data.get("application_id")
    release_digest = data.get("application_release_digest")
    authority_digest = data.get("runtime_authority_digest")
    _validate_application(application_id, release_digest, authority_digest)

    from adaos.services.yjs.projection_convergence import NavigationSelectorReceipt, NavigationTarget

    access = data.get("desktop_access")
    binding = None
    if access is not None:
        from adaos.domain.personalization_access import SubjectRef
        from adaos.services.desktop_access import DesktopNavigationAccess, DesktopPrincipal

        if not isinstance(access, dict) or access.get("administer") is not set_home:
            raise ValueError("deferred_selection_access_invalid")
        session_id, expires_at = access.get("session_id"), access.get("expires_at")
        if session_id is not None and (not isinstance(session_id, str) or not 1 <= len(session_id) <= 256):
            raise ValueError("deferred_selection_session_invalid")
        if expires_at is not None and (type(expires_at) not in (int, float) or not math.isfinite(expires_at)):
            raise ValueError("deferred_selection_session_invalid")
        subjects = access.get("subjects")
        if not isinstance(subjects, list) or not 1 <= len(subjects) <= 2:
            raise ValueError("deferred_selection_subjects_invalid")
        principal = DesktopPrincipal(SubjectRef(**access["actor"]), session_id, expires_at)
        binding = DesktopNavigationAccess(principal, tuple(SubjectRef(**value) for value in subjects), set_home)
    target = NavigationTarget(scenario_id, home_navigation=home_navigation, set_home=set_home, desktop_access=binding)
    return DeferredWorkspaceSelection(NavigationSelectorReceipt(
        workspace_id, request_id, target, application_id, release_digest, authority_digest,
    ), revision, next_revision)


def clear_deferred_selection(selection: DeferredWorkspaceSelection) -> None:
    """Clear only the handled receipt while the caller owns the selection fence."""
    receipt = selection.receipt
    pending = read_deferred_selection(receipt.webspace_id)
    # The file stores the actual verified Application identity. The caller's
    # pre-effect release expectation is no longer needed for this comparison.
    exact = replace(receipt, target=replace(receipt.target, release_expectation=None))
    if pending == replace(selection, receipt=exact):
        _selection_path(receipt.webspace_id).unlink(missing_ok=True)
