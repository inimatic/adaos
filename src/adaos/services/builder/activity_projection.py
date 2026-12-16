"""Read-only Builder owner's projection onto a human journey.

The five moments do not create workflow gates. They summarize the exact
currently addressed change and its existing process-stage facts. In particular
an Idea acknowledgement, prototype acceptance, implementation completion,
Trial verdict and publication are never inferred from their ordinal position.
"""
from __future__ import annotations

import json
from collections.abc import Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator

from .process_stages import process_stages


BUILDER_MOMENTS = ("idea", "prototype", "build", "try", "release")
_STAGE_TO_MOMENT = {"change": "idea", "prototype": "prototype", "automation": "build",
                    "verification": "try", "trial": "try", "stable": "release"}
_ACCEPTED_CHANGE = {"approved", "implemented", "checkpointed", "trial_waiting", "trial",
                    "accepted", "publication_waiting", "published"}


@lru_cache(maxsize=1)
def _validator():
    source = Path(__file__).resolve().parents[2] / "abi/ui.activity_observation.v1.schema.json"
    return Draft202012Validator(json.loads(source.read_text(encoding="utf-8")))


def validate_activity_observation(value: Mapping[str, Any]) -> None:
    _validator().validate(value)
    moments = value["moments"]
    currents = [identity for identity, row in moments.items() if row["current"]]
    if value["state"] == "ready":
        if value["generation"] is None or not value["current_ref"] or currents != [value["current_ref"]]:
            raise ValueError("Ready activity observation requires one exact current moment and owner generation")
        if moments[value["current_ref"]]["disabled"]:
            raise ValueError("Current moment must remain inspectable")
    elif value["generation"] is not None or value["current_ref"] is not None or currents or any(not row["disabled"] or row["completed"] or row["status"] != "unknown" for row in moments.values()):
        raise ValueError("Unavailable activity observation cannot assert current, completion or eligibility")
    if any(row["completed"] != (row["status"] == "completed") for row in moments.values()):
        raise ValueError("Completion must be an explicit projected owner fact")


def _status(status: str, en: str, ru: str, *, current: bool, eligible: bool) -> dict[str, Any]:
    return {"status": status, "status_label": en, "status_label_i18n": {"translations": {"en": en, "ru": ru}},
            "current": current, "completed": status == "completed", "disabled": not eligible}


def project_builder_activity(workflow: Mapping[str, Any], *, subject_ref: str, clarification_pending: bool = False) -> dict[str, Any]:
    """Project only the supplied, exact owner snapshot; perform no read/write."""
    rows = {row["stage"]: row for row in process_stages(workflow)}
    generation = workflow.get("generation")
    current_stages = [stage for stage, row in rows.items() if row["current"]]
    if type(generation) is not int or generation < 0 or len(current_stages) != 1:
        result = {"schema": "adaos.ui.activity_observation.v1", "subject_ref": subject_ref,
                  "generation": None, "state": "unavailable", "current_ref": None,
                  "moments": {identity: _status("unknown", "Observation unavailable", "Нет наблюдения", current=False, eligible=False)
                              for identity in BUILDER_MOMENTS}}
        validate_activity_observation(result)
        return result
    current_stage = current_stages[0]
    current = _STAGE_TO_MOMENT[current_stage]
    change = workflow.get("change") or workflow.get("change_set") or {}
    prototype = workflow.get("prototype") or {}
    moments: dict[str, Any] = {}

    def show(identity, status, en, ru, *stages, available: bool | None = None):
        eligible = current == identity or (available if available is not None else any(not rows[stage]["disabled"] for stage in stages))
        moments[identity] = _status(status, en, ru, current=current == identity, eligible=eligible)

    acceptance = prototype.get("acceptance") or {}
    change_id = change.get("change_id") or change.get("change_set_id")
    # Starting/failing the exact implementation changes the Change's working
    # status to in_progress/blocked. It does not revoke its earlier design
    # agreement. Require the explicit automation gate and exact still-accepted
    # head (not an ordinal step or an unreviewed legacy stable flag).
    retained_agreement = (change.get("status") in {"in_progress", "blocked"}
                          and change.get("gate") == "automation"
                          and rows["prototype"]["status"] == "accepted"
                          and acceptance.get("revision") == prototype.get("head_revision")
                          and bool(acceptance.get("revision"))
                          and (not acceptance.get("change_id") or acceptance["change_id"] == change_id))
    if change.get("status") in _ACCEPTED_CHANGE or retained_agreement:
        show("idea", "completed", "Agreed change", "Изменение согласовано", "change")
    elif change.get("request"):
        show("idea", "ready", "Idea recorded", "Замысел зафиксирован", "change")
    else:
        show("idea", "working" if current == "idea" else "unknown",
             "Clarify the idea", "Уточните замысел", "change")

    prototype_status = rows["prototype"]["status"]
    if prototype_status == "not_required":
        show("prototype", "not_started", "Prototype not required", "Прототип не требуется", "prototype")
    elif prototype_status == "accepted":
        show("prototype", "completed", "Design accepted", "Дизайн принят", "prototype")
    elif prototype.get("head_revision"):
        # A revision exists, but Preview readiness and acceptance are separate.
        show("prototype", "ready", "Revision available for review", "Редакция для согласования", "prototype")
    else:
        show("prototype", "working" if current == "prototype" else "not_started",
             "Design not ready", "Дизайн ещё не готов", "prototype", available=False)

    auto_status = rows["automation"]["status"]
    build_status = {
        "completed": ("completed", "Implementation recorded", "Реализация зафиксирована"),
        "failed": ("failed", "Automation failed", "Ошибка автоматизации"),
        "cancelled": ("blocked", "Automation stopped", "Автоматизация остановлена"),
        "working": ("working", "Creating application", "Создаётся приложение"),
        "running": ("working", "Creating application", "Создаётся приложение"),
        "queued": ("waiting", "Automation queued", "Автоматизация в очереди"),
    }.get(auto_status, ("not_started", "Not started", "Не начато") if auto_status == "not_started"
          else ("unknown", "Status not established", "Состояние не установлено"))
    if current == "build" and auto_status == "not_started":
        if prototype_status == "not_required" and not rows["automation"]["disabled"]:
            build_status = ("ready", "Ready to start", "Можно начать создание")
        elif (prototype_status == "accepted" and change_id and acceptance.get("change_id") == change_id
              and acceptance.get("revision") == prototype.get("head_revision")):
            build_status = ("ready", "Design approved · ready to start", "Прототип согласован · можно запустить автоматизацию")
    if clarification_pending and current == "build" and auto_status not in {"completed", "failed", "cancelled"}:
        build_status = ("waiting", "Needs clarification", "Нужны уточнения")
    show("build", *build_status, "automation")

    trial_status = rows["trial"]["status"]
    if trial_status in {"accepted", "published"} and not rows["trial"]["disabled"]:
        show("try", "completed", "Trial accepted", "Пробная версия принята", "verification", "trial")
    elif trial_status == "trial" and not rows["trial"]["disabled"]:
        show("try", "ready", "Private Beta prepared", "Приватная Beta подготовлена", "verification", "trial")
    elif trial_status == "unknown":
        show("try", "unknown", "Trial result unknown", "Результат проверки неизвестен", "verification", "trial")
    elif trial_status == "checkpoint":
        show("try", "ready", "Ready to prepare Beta", "Можно подготовить Beta", "verification", "trial")
    elif trial_status in {"activating", "prepared"}:
        show("try", "working", "Preparing private Beta", "Готовится приватная Beta", "verification", "trial")
    elif rows["verification"]["status"] == "reviewing":
        show("try", "waiting", "Review verification", "Проверьте результат", "verification", "trial")
    else:
        show("try", "not_started", "No Beta for this change yet", "Beta для этого изменения ещё не готова", "verification", "trial")

    release_status = rows["stable"]["status"]
    if release_status == "published":
        # Do not identify a publication channel or installation from the
        # workflow status; Application edition facts own that distinction.
        show("release", "completed", "Release recorded", "Выпуск зафиксирован", "stable")
    elif release_status == "ready":
        show("release", "ready", "Release decision", "Решение о выпуске", "stable")
    elif release_status == "unknown":
        show("release", "unknown", "Release result unknown", "Результат выпуска неизвестен", "stable")
    elif release_status in {"publishing", "preparing"}:
        show("release", "working", "Preparing release", "Подготовка выпуска", "stable")
    elif release_status == "failed":
        show("release", "failed", "Release failed", "Ошибка выпуска", "stable")
    else:
        show("release", "not_started", "No new release", "Нового выпуска нет", "stable")
    result = {"schema": "adaos.ui.activity_observation.v1", "subject_ref": subject_ref, "generation": generation,
              "state": "ready", "current_ref": current, "moments": moments}
    validate_activity_observation(result)
    return result
