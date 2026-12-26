"""Bind human observations of a live Prototype to its acceptance record."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.context_control import ContextControlService
from adaos.services.resources.prototype import prototype_webui_digest

from .prototype_acceptance import UnresolvedPrototypeCapabilities, prototype_review_checklist
from .viewport_policy import review_viewport_profile, workspace_review_policy
from .workflow import BuilderWorkflowError, BuilderWorkflowService, _CHANGE_SET_TERMINAL_STATES


_CHECK_TITLES = {
    "render.ready": ("Open the prototype and complete its main task", "Откройте прототип и выполните основное действие"),
    "board.lanes": ("Check the board's columns", "Проверьте колонки доски"),
    "board.select": ("Open a card on the board", "Откройте карточку на доске"),
    "board.move": ("Move a card to another column", "Переместите карточку в другую колонку"),
    "board.move.alternative": ("Move a card without dragging", "Переместите карточку без перетаскивания"),
    "list.move": ("Change the order of the list", "Измените порядок элементов в списке"),
    "list.move.alternative": ("Change the order without dragging", "Измените порядок без перетаскивания"),
    "resource.query": ("Find and open an existing record", "Найдите и откройте существующую запись"),
    "resource.filter": ("Filter the records and clear the filter", "Отфильтруйте записи и сбросьте фильтр"),
    "resource.create": ("Save a new record and open it again", "Сохраните новую запись и откройте её снова"),
    "resource.update": ("Edit a record and verify the saved change", "Измените запись и проверьте, что правка сохранилась"),
    "resource.delete": ("Delete a test record and check the list", "Удалите тестовую запись и проверьте список"),
}


def _check_row(identity: str) -> dict[str, Any]:
    en, ru = _CHECK_TITLES.get(identity, (f"Verify {identity}", f"Проверьте действие {identity}"))
    return {"id": identity, "title": en, "title_i18n": {"translations": {"en": en, "ru": ru}}}


def review_plan(workflow: BuilderWorkflowService, object_type: str, object_id: str, *,
                include_blockers: bool = False) -> dict[str, Any]:
    current = workflow.describe(object_type, object_id)
    prototype = current.get("prototype") or {}
    change = current.get("change") or current.get("change_set") or {}
    if (current.get("active_phase") != "prototype" or not change or current.get("archived")
            or change.get("status") in _CHANGE_SET_TERMINAL_STATES
            or (current.get("governed") or {}).get("state") == "cancelled"
            or not prototype.get("head_revision") or prototype.get("stable")):
        if include_blockers:
            return {"status": "blocked", "reason": "prototype_review_not_pending",
                    "revision": prototype.get("head_revision"),
                    "checks": [{"id": "review.not_pending",
                                "title": "This Change has no Prototype waiting for review. Return to the current work in Builder.",
                                "title_i18n": {"key": "builder.review.not_pending"}}]}
        raise BuilderWorkflowError("The current Change has no Prototype waiting for review")
    source = workflow._prototype_assessment_inputs(object_type, object_id, current)
    identity = {"project_ref": source["project_ref"], "change_id": source["change_id"],
                "generation": current["generation"], "revision": source["revision"]}
    try:
        identities = prototype_review_checklist(source)
    except UnresolvedPrototypeCapabilities as error:
        if not include_blockers:
            raise
        en = "Resolve these prototype limitations before starting Automation."
        ru = "Устраните эти ограничения прототипа перед запуском автоматизации."
        checks = [{"id": "review.blocked", "title": en, "title_i18n": {"translations": {"en": en, "ru": ru}}}]
        checks.extend({"id": f"review.gap.{index}", "title": str(row.get("detail") or row.get("code")),
                       "code": row.get("code"), "requirement_ref": row.get("requirement_ref")}
                      for index, row in enumerate(error.gaps, start=1) if isinstance(row, Mapping))
        # A readable observation of a blocked revision carries no confirmation digest.
        return {**identity, "status": "blocked", "reason": "unresolved_platform_capability_gaps", "checks": checks}
    resources = source["prototype_resources"]
    # Exercising the checklist can change runtime records in this exact
    # Preview. Keep the fixture definitions, seed bundles and translations in
    # the review scope, and capture the resulting records at confirmation.
    bundles = [{key: row[key] for key in ("resource_type", "bundle_digest", "definition_digest")}
               for row in resources]
    scope = {**identity,
            "webui_digest": prototype_webui_digest(source["webui"]),
            "resource_bundles_digest": canonical_payload_digest(bundles),
            "request_digest": canonical_payload_digest({"request": source["request"]}),
            "checks": [_check_row(identity) for identity in identities],
            "viewport_policy": workspace_review_policy()}
    return {**scope, "resources_digest": canonical_payload_digest(resources),
            "digest": canonical_payload_digest(scope)}


def observed_viewports(value: Any, policy: Mapping) -> dict[str, dict[str, int]]:
    supported = {profile["id"] for profile in policy["profiles"]}
    if not isinstance(value, Mapping) or not set(value) <= supported:
        raise BuilderWorkflowError("The review contains an unsupported Prototype view")
    result = {}
    for breakpoint, viewport in value.items():
        if not isinstance(viewport, Mapping):
            raise BuilderWorkflowError(f"Confirm the {breakpoint} view of this Prototype")
        width, height = viewport.get("width"), viewport.get("height")
        if review_viewport_profile(width, height) != breakpoint:
            raise BuilderWorkflowError(f"The confirmed {breakpoint} viewport is outside its size range")
        result[breakpoint] = {"width": width, "height": height}
    return result


def reviewable_preview(workbench, workflow: BuilderWorkflowService, source: str) -> tuple[dict, dict]:
    operation = workbench.reconciler.describe(source).get("operation_id")
    preview = workbench.review_preview_destination(source, operation)
    destination = preview["destination"]
    if destination["preview_stage"] != "prototype":
        raise BuilderWorkflowError("Open the Prototype awaiting design review")
    plan = review_plan(workflow, "scenario", destination["expected_scenario_id"])
    if plan["revision"] != destination["expected_revision"]:
        raise BuilderWorkflowError("The selected Preview belongs to another review revision")
    return preview, plan


def preview_identity(preview: Mapping) -> dict[str, str]:
    return {"operation_id": preview["operation_id"], "revision": preview["destination"]["expected_revision"],
            "ui_digest": preview["destination"]["expected_ui_digest"]}


def owner_observation(preview: Mapping) -> dict:
    return {"status": "ready", "operation_id": preview["evidence"]["operation_id"],
            "destination": preview["destination"]}


def review_viewports(state_dir: Path, source: str, preview: Mapping, plan: Mapping, reviewer: str,
                     *, width: int | None = None, height: int | None = None) -> dict:
    """Share observations across the reviewer's windows for one exact Preview."""
    identity = preview_identity(preview)
    digest = canonical_payload_digest({"source": source, "reviewer": reviewer, "plan": plan["digest"], **identity})
    path = state_dir / "builder" / "prototype_viewports" / (digest.removeprefix("sha256:") + ".json")

    def read() -> dict[str, dict[str, int]]:
        try:
            return json.loads(path.read_text(encoding="utf-8"))["viewports"]
        except FileNotFoundError:
            return {}

    def projection(viewports: dict) -> dict:
        policy = plan["viewport_policy"]
        return {**identity, "plan_digest": plan["digest"], "viewports": viewports, "viewport_policy": policy,
                "complete": all(profile["id"] in viewports for profile in policy["profiles"])}

    if width is None and height is None:
        return projection(read())
    breakpoint = review_viewport_profile(width, height)
    if breakpoint is None:
        raise BuilderWorkflowError("Resize the Preview to a supported viewport before confirmation")
    with mutation_lock(path.with_suffix(".lock"), timeout_s=10):
        viewports = read()
        measure = {"width": width, "height": height}
        if viewports.get(breakpoint) != measure:
            viewports[breakpoint] = measure
            atomic_write_json(path, {"viewports": viewports})
    return projection(viewports)


def accept_reviewed_preview(workflow: BuilderWorkflowService, object_type: str, object_id: str, *,
                            reviewer: Mapping[str, str], plan_digest: str, confirmed: bool,
                            recorded_preview: Mapping[str, Any], owner_preview: Mapping[str, Any]) -> dict[str, Any]:
    if confirmed is not True or reviewer.get("kind") != "human":
        raise BuilderWorkflowError("A human must confirm this exact Prototype")
    plan = review_plan(workflow, object_type, object_id)
    if plan["digest"] != plan_digest:
        # A form opened before the scope change still has its original full
        # resource-state digest. Keep it valid while that entire cut matches.
        legacy = {key: value for key, value in plan.items() if key not in {"digest", "resource_bundles_digest"}}
        if canonical_payload_digest(legacy) != plan_digest:
            raise BuilderWorkflowError("The review checklist changed. Open the current review again")
    destination = owner_preview.get("destination") or {}
    if (owner_preview.get("status") != "ready" or not owner_preview.get("operation_id")
            or destination.get("expected_scenario_id") != object_id or destination.get("preview_stage") != "prototype"
            or destination.get("expected_revision") != plan["revision"]
            or not destination.get("expected_ui_digest")):
        raise BuilderWorkflowError("Open this exact Prototype in Preview before confirming it")
    identity = preview_identity(owner_preview)
    if any(recorded_preview.get(key) != value for key, value in identity.items()):
        raise BuilderWorkflowError("The confirmed viewports belong to another Preview. Review this edition again")
    viewports = observed_viewports(recorded_preview.get("viewports"), plan["viewport_policy"])
    observation = {"schema": "adaos.builder.prototype_human_review.v1", "reviewer": dict(reviewer), "decision": "accepted",
                   "plan_digest": plan_digest, "project_ref": plan["project_ref"], "change_id": plan["change_id"],
                   "resources_digest": plan["resources_digest"], "webui_digest": plan["webui_digest"],
                   "generation": plan["generation"], "preview": identity,
                   "suggested_checks": [row["id"] for row in plan["checks"]],
                   "viewports": viewports, "viewport_policy": plan["viewport_policy"],
                   "observed_at": datetime.now(timezone.utc).isoformat()}
    ref = ContextControlService(state_dir=workflow.state_dir).put_artifact(observation)["ref"]
    return workflow.accept_prototype(object_type, object_id, reviewer=reviewer,
        expected_generation=plan["generation"], expected_webui_digest=plan["webui_digest"],
        expected_resources_digest=plan["resources_digest"],
        actor=reviewer["id"], owner_review_ref=ref, behavior_checks=[],
        visual_checks=[{"breakpoint": breakpoint, "viewport": viewport, "status": "passed", "evidence_ref": ref}
                       for breakpoint, viewport in viewports.items()])
