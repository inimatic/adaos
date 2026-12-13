"""Bind human observations of a live Prototype to its acceptance record."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.context_control import ContextControlService
from adaos.services.resources.prototype import prototype_webui_digest

from .prototype_acceptance import prototype_review_checklist
from .workflow import BuilderWorkflowError, BuilderWorkflowService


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


def review_plan(workflow: BuilderWorkflowService, object_type: str, object_id: str) -> dict[str, Any]:
    current = workflow.describe(object_type, object_id)
    prototype = current.get("prototype") or {}
    if current.get("active_phase") != "prototype" or not prototype.get("head_revision") or prototype.get("stable"):
        raise BuilderWorkflowError("The current Change has no Prototype waiting for review")
    source = workflow._prototype_assessment_inputs(object_type, object_id, current)
    identities = prototype_review_checklist(source)
    resources = source["prototype_resources"]
    # Exercising the checklist can change runtime records in this exact
    # Preview. Keep the fixture definitions, seed bundles and translations in
    # the review scope, and capture the resulting records at confirmation.
    bundles = [{key: row[key] for key in ("resource_type", "bundle_digest", "definition_digest")}
               for row in resources]
    scope = {"project_ref": source["project_ref"], "change_id": source["change_id"],
            "generation": current["generation"], "revision": source["revision"],
            "webui_digest": prototype_webui_digest(source["webui"]),
            "resource_bundles_digest": canonical_payload_digest(bundles),
            "request_digest": canonical_payload_digest({"request": source["request"]}),
            "checks": [_check_row(identity) for identity in identities]}
    return {**scope, "resources_digest": canonical_payload_digest(resources),
            "digest": canonical_payload_digest(scope)}


def confirmed_viewports(value: Any) -> dict[str, dict[str, int]]:
    if not isinstance(value, Mapping) or set(value) != {"wide", "compact"}:
        raise BuilderWorkflowError("Confirm the compact and wide views of this Prototype")
    result = {}
    for breakpoint, width_range in (("compact", (240, 768)), ("wide", (1024, 10000))):
        viewport = value[breakpoint]
        if not isinstance(viewport, Mapping):
            raise BuilderWorkflowError(f"Confirm the {breakpoint} view of this Prototype")
        width, height = viewport.get("width"), viewport.get("height")
        if (type(width) is not int or type(height) is not int or not width_range[0] <= width <= width_range[1]
                or not 240 <= height <= 10000):
            raise BuilderWorkflowError(f"The confirmed {breakpoint} viewport is outside its size range")
        result[breakpoint] = {"width": width, "height": height}
    return result


def accept_reviewed_preview(workflow: BuilderWorkflowService, object_type: str, object_id: str, *,
                            reviewer: Mapping[str, str], plan_digest: str, confirmed: bool,
                            recorded_preview: Mapping[str, Any], owner_preview: Mapping[str, Any]) -> dict[str, Any]:
    if confirmed is not True or reviewer.get("kind") != "human":
        raise BuilderWorkflowError("A human must confirm all listed checks")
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
    identity = {"operation_id": owner_preview["operation_id"], "revision": plan["revision"],
                "ui_digest": destination["expected_ui_digest"]}
    if any(recorded_preview.get(key) != value for key, value in identity.items()):
        raise BuilderWorkflowError("The confirmed viewports belong to another Preview. Review this edition again")
    viewports = confirmed_viewports(recorded_preview.get("viewports"))
    checks = [row["id"] for row in plan["checks"]]
    observation = {"schema": "adaos.builder.prototype_human_review.v1", "reviewer": dict(reviewer),
                   "plan_digest": plan_digest, "project_ref": plan["project_ref"], "change_id": plan["change_id"],
                   "resources_digest": plan["resources_digest"],
                   "generation": plan["generation"], "preview": identity, "behavior_checks": checks,
                   "viewports": viewports, "observed_at": datetime.now(timezone.utc).isoformat()}
    ref = ContextControlService(state_dir=workflow.state_dir).put_artifact(observation)["ref"]
    return workflow.accept_prototype(object_type, object_id, reviewer=reviewer,
        expected_generation=plan["generation"], expected_webui_digest=plan["webui_digest"],
        expected_resources_digest=plan["resources_digest"],
        actor=reviewer["id"],
        behavior_checks=[{"id": check, "status": "passed", "evidence_refs": [ref]} for check in checks],
        visual_checks=[{"breakpoint": breakpoint, "viewport": viewport, "status": "passed", "evidence_ref": ref}
                       for breakpoint, viewport in viewports.items()])
