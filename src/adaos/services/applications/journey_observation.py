"""Bounded observations of the Site Studio entry journey in a selected runtime."""

from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache
import json
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field, model_validator

from adaos.build_info import BUILD_INFO
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.yjs.projection_convergence import snapshot as current_projection

from .store import ApplicationStore


SITE_STUDIO = "site_studio_test_20261003_e2eadc45d49732_26215830"
PROFILE = "strict"
HISTORY_LIMIT = 16


class SiteStudioObservation(BaseModel):
    observation_id: UUID
    release_digest: str = Field(pattern=r"^sha256:[a-f0-9]{64}$")
    generation: str = Field(min_length=1, max_length=256)
    client_build: str = Field(min_length=1, max_length=128)
    elapsed_ms: int = Field(ge=0, le=120_000)
    editor_rendered_ms: int | None = Field(default=None, ge=0, le=120_000)
    preview_mount_ms: int | None = Field(default=None, ge=0, le=120_000)
    outcome: Literal["verified_preview", "preview_unavailable"]
    projection_cache: Literal["retained", "unknown"]
    renderer: Literal["local", "published", "unknown"]
    failure: Literal["client_error", "handshake_timeout", "data_unavailable", "bundle_rejected"] | None = None

    @model_validator(mode="after")
    def validate_result(self):
        if any(mark is not None and mark > self.elapsed_ms for mark in (self.editor_rendered_ms, self.preview_mount_ms)):
            raise ValueError("An intermediate mark is later than the reported result")
        if (self.outcome == "preview_unavailable") != bool(self.failure):
            raise ValueError("The failure reason must match the preview result")
        return self


@lru_cache(maxsize=1)
def first_useful_budget_ms() -> int:
    path = Path(__file__).resolve().parents[2] / "abi/browser-performance-profiles.v1.json"
    return int(json.loads(path.read_text(encoding="utf-8"))[PROFILE]["firstUsefulBudgetMs"])


def _path(state_dir: Path, webspace_id: str) -> Path:
    # The caller supplies a validated, normalized Webspace identifier.
    return state_dir / "applications" / "site-studio-observations" / f"{webspace_id}.json"


def _read(path: Path) -> list[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []


def _selection(state_dir: Path, webspace_id: str):
    try:
        return ApplicationStore(state_dir).get_runtime_selection(webspace_id, SITE_STUDIO)
    except FileNotFoundError:
        return None


def _matches(row: dict, selection, client_build: str) -> bool:
    return bool(
        selection
        and row.get("release_digest") == selection.release_digest
        and row.get("runtime_root_ref") == selection.runtime_root_ref
        and row.get("selection_revision") == selection.revision
        and row.get("core_commit") == BUILD_INFO.git_commit
        and row.get("core_version") == BUILD_INFO.version
        and row.get("client_build") == client_build
    )


def _trial_expiry(state_dir: Path, selection) -> float | None:
    if not selection or not selection.runtime_root_ref.startswith("trial:"):
        return None
    from .lifecycle import observe_runtime_admission

    admission = observe_runtime_admission(state_dir, selection)
    expires_at = admission.get("expires_at")
    if admission["admission"] not in {"admitted", "expiring"} or not expires_at:
        return None
    return datetime.fromisoformat(expires_at).timestamp()


def read_site_studio_observation(state_dir: Path, webspace_id: str, client_build: str) -> dict:
    selection = _selection(state_dir, webspace_id)
    rows = _read(_path(state_dir, webspace_id))
    latest = next((row for row in reversed(rows) if _matches(row, selection, client_build)), None)
    return {
        "status": "observed" if latest else "stale" if rows else "observation_required",
        "release_digest": selection.release_digest if selection else None,
        "runtime_root_ref": selection.runtime_root_ref if selection else None,
        "observation": latest,
        "can_request_allowance": bool(latest and latest["budget_exceeded"] and _trial_expiry(state_dir, selection)),
    }


def record_site_studio_observation(state_dir: Path, webspace_id: str, sample: SiteStudioObservation) -> dict:
    path = _path(state_dir, webspace_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with mutation_lock(path.with_suffix(".lock"), timeout_s=5):
        selection = _selection(state_dir, webspace_id)
        projection = current_projection(webspace_id)
        if (
            not selection
            or selection.release_digest != sample.release_digest
            or projection.get("scenario_id") != SITE_STUDIO
            or projection.get("generation") != sample.generation
        ):
            raise ValueError("The selected release or active projection changed")
        rows = _read(path)
        payload = sample.model_dump(mode="json")
        previous = next((row for row in rows if row["observation_id"] == payload["observation_id"]), None)
        if previous is not None:
            if any(previous[key] != value for key, value in payload.items()):
                raise ValueError("Observation identity was already used")
            return previous
        budget = first_useful_budget_ms()
        record = {
            **payload,
            "application_id": SITE_STUDIO,
            "webspace_id": webspace_id,
            "runtime_root_ref": selection.runtime_root_ref,
            "selection_revision": selection.revision,
            "core_commit": BUILD_INFO.git_commit,
            "core_version": BUILD_INFO.version,
            "profile": PROFILE,
            "budget_ms": budget,
            "budget_exceeded": sample.outcome == "verified_preview" and sample.elapsed_ms > budget,
            "observed_at": datetime.now(timezone.utc).isoformat(),
        }
        atomic_write_json(path, (rows + [record])[-HISTORY_LIMIT:])
        return record


def _applicable_observation(state_dir: Path, webspace_id: str, observation_id: UUID, client_build: str):
    selection = _selection(state_dir, webspace_id)
    record = next(
        (row for row in _read(_path(state_dir, webspace_id))
         if row["observation_id"] == str(observation_id) and _matches(row, selection, client_build)),
        None,
    )
    if record is None:
        raise ValueError("The observation is unavailable for this runtime")
    return selection, record


async def request_site_studio_allowance(
    state_dir: Path, webspace_id: str, observation_id: UUID, client_build: str,
) -> dict:
    from asyncio import to_thread
    from adaos.services.pending_actions import publish_pending_action_async

    selection, record = await to_thread(_applicable_observation, state_dir, webspace_id, observation_id, client_build)
    if not record["budget_exceeded"]:
        raise ValueError("A successful preview over the budget is required")
    expiry = await to_thread(_trial_expiry, state_dir, selection)
    if expiry is None or expiry <= datetime.now(timezone.utc).timestamp():
        raise ValueError("The selected Trial requires an active review lease")
    measured = record["elapsed_ms"]
    budget = record["budget_ms"]
    labels = {
        "en": f"Verified preview took {measured} ms against {budget} ms. Allow up to {measured} ms for this Trial and run profile.",
        "ru": f"Превью подтверждено за {measured} мс при бюджете {budget} мс. Согласуйте до {measured} мс для этого Trial и профиля.",
    }
    action = await publish_pending_action_async(
        webspace_id=webspace_id,
        action_id=f"site-studio-performance-{observation_id}",
        kind="site_studio_beta_performance",
        title="Review Site Studio Trial timing",
        title_i18n={"en": "Review Site Studio Trial timing", "ru": "Время открытия Site Studio в Trial"},
        summary=labels["en"],
        summary_i18n=labels,
        owner_scope={"type": "webspace", "id": webspace_id},
        domain_ref={"kind": "site_studio_observation", "id": str(observation_id)},
        allowed_actions=["approve", "refuse"],
        response_topic="site_studio.beta_performance.responded",
        expires_at=expiry,
        metadata={"observation": record, "max_elapsed_ms": measured},
        retain_existing=True,
    )
    return {"action_id": action["id"], "status": action["status"]}


def site_studio_beta_evidence(state_dir: Path, candidate_id: str, release_digest: str) -> str:
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
    from adaos.services.pending_actions import list_pending_actions

    activation = TrialActivationStore(state_dir / "artifact_pipeline" / "trial-activations").load(candidate_id)
    webspace_id = ((activation or {}).get("target") or {}).get("webspace_id")
    if not webspace_id:
        raise ValueError("The Site Studio Trial has no review Webspace")
    selection = _selection(state_dir, webspace_id)
    expiry = _trial_expiry(state_dir, selection)
    if (not expiry or expiry <= datetime.now(timezone.utc).timestamp()
            or selection.runtime_root_ref != f"trial:{candidate_id}" or selection.release_digest != release_digest):
        raise ValueError("Select the exact Site Studio Trial before reviewing its journey")
    rows = _read(_path(state_dir, webspace_id))
    record = next((row for row in reversed(rows) if _matches(row, selection, row["client_build"])), None)
    if record is None or record["outcome"] != "verified_preview":
        raise ValueError("Open the selected Site Studio Trial and verify its required preview before acceptance")
    evidence = f"site-studio-observation:{webspace_id}:{record['observation_id']}"
    if not record["budget_exceeded"]:
        return evidence

    actions = list_pending_actions(webspace_id=webspace_id)["by_id"]
    for action_id, action in actions.items():
        if action.get("kind") != "site_studio_beta_performance" or action.get("status") != "responded":
            continue
        metadata = action.get("metadata") or {}
        basis = metadata.get("observation") or {}
        response = action.get("response") or {}
        if (basis.get("profile") == record["profile"]
                and basis.get("projection_cache") == record["projection_cache"]
                and basis.get("renderer") == record["renderer"]
                and basis in rows
                and action_id == f"site-studio-performance-{basis.get('observation_id')}"
                and _matches(basis, selection, record["client_build"])
                and response.get("response_action_id") == "approve"
                and min(action.get("expires_at") or 0, expiry) > datetime.now(timezone.utc).timestamp()
                and record["elapsed_ms"] <= (metadata.get("max_elapsed_ms") or 0)):
            return f"{evidence}:allowance:{action_id}"
    raise ValueError("Review the Site Studio timing allowance in Pending Actions or request changes")


def create_site_studio_ticket(
    state_dir: Path, webspace_id: str, observation_id: UUID, client_build: str,
) -> dict:
    from adaos.services.development_tickets import DevelopmentTicketService

    _, record = _applicable_observation(state_dir, webspace_id, observation_id, client_build)
    if record["outcome"] == "verified_preview" and not record["budget_exceeded"]:
        raise ValueError("The observation met the journey requirements")
    title = ("Investigate unavailable Site Studio preview"
             if record["outcome"] == "preview_unavailable"
             else "Investigate slow Site Studio preview")
    key = f"site-studio-observation:{webspace_id}:{observation_id}"
    service = DevelopmentTicketService(state_dir=state_dir)
    signal = service.capture_signal(
        kind="runtime_failure",
        summary=title,
        source="runtime_observation",
        dedup_key=key,
        target_scope={"type": "application", "id": SITE_STUDIO, "release_digest": record["release_digest"]},
        origin_scope={"type": "runtime", "id": webspace_id},
        evidence_refs=[{"kind": "site_studio_observation", "id": str(observation_id)}],
        metadata={
            "observation": record,
            "reproduction": "Open Site Studio from Desktop for the same project and wait for a verified preview.",
        },
    )["signal"]
    return service.ensure_ticket_for_signal(
        signal,
        kind="development_request",
        status="proposed",
        source="runtime_observation",
        dedup_key=key,
    )["ticket"]
