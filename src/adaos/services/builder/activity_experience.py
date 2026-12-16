"""Human-readable Builder content, projected from one exact owner snapshot.

Unlike the activity cursor, these sections contain the facts a person needs to
make a decision. They add no requirements, executable references, success
criteria, access grants or transitions. Missing evidence stays missing.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .activity_projection import project_builder_activity
from .issue_applicability import project_phase_issues
from .task_spec import verify_identity


SCHEMA = "adaos.builder.activity_experience.v1"


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _text(value: Any) -> str:
    return value if isinstance(value, str) and value.strip() else ""


def _copy(target: dict[str, Any], key: str, en: str, ru: str, *, paths=None, **params) -> None:
    """Keep fixed language in the UI copy port, actual values in parameters."""
    target[key] = en.format(**params)
    spec: dict[str, Any] = {"translations": {"en": en, "ru": ru}}
    if params:
        spec["dataParams"] = {
            name: {"source": "record", "path": paths[name], "fallback": value}
            if name in (paths or {}) else {"source": "literal", "value": value}
            for name, value in params.items()}
    target[key + "_i18n"] = spec


def project_automation_recovery_copy(observation: Mapping[str, Any]) -> dict[str, Any]:
    """Explain an observed failure without claiming any particular retry is available.

    Do not copy raw errors or infer a cause from their text. The attended
    Automation dialog still obtains and verifies any exact retry offer.
    """
    if observation.get("status") != "failed":
        return {}
    stage = _text(observation.get("failure_stage"))
    summary = {
        "deterministic_validation": ("Builder stopped at the checks for the new version.",
                                     "Builder остановился на проверках новой версии."),
        "model_execution": ("Builder could not finish generating the new version.",
                            "Builder не смог завершить генерацию новой версии."),
    }.get(stage, ("Builder could not finish preparing the new version.",
                   "Builder не смог завершить подготовку новой версии."))
    result: dict[str, Any] = {}
    _copy(result, "recovery_summary", *summary)
    return result


_ISSUE_STATUS = {
    "open": ("In the plan", "В плане"),
    "in_progress": ("In progress", "В работе"),
    "resolved": ("Issue closed", "Задача закрыта"),
    "deferred": ("Deferred", "Отложено"),
}


def _issue_rows(issues) -> list[dict[str, Any]]:
    rows = []
    for issue in issues:
        if not isinstance(issue, Mapping) or issue.get("structural_status", "active") != "active":
            continue
        if issue.get("owner") == "core" or issue.get("kind") == "platform_obligation":
            continue
        identity, title = _text(issue.get("issue_id")), _text(issue.get("title"))
        if not identity or not title:
            continue
        criteria = [text for item in issue.get("acceptance_criteria") or () if (text := _text(item))]
        status = str(issue.get("status") or "unknown")
        row = {"id": identity, "title": title, "criteria": criteria,
               "subtitle": "\n".join(criteria), "status": status,
               "lane": issue.get("lane"), "source_ref": "issue:" + identity}
        # An accepted prototype requirement is not implementation evidence.
        # Keep its actual lane visible even in the later implementation plan.
        label = (("Closed in Prototype", "Закрыто в прототипе") if status == "resolved" and issue.get("lane") == "prototype"
                 else _ISSUE_STATUS.get(status, ("Not observed", "Нет наблюдения")))
        _copy(row, "status_label", *label)
        rows.append(row)
    return rows


def _reviewed_brief(workflow: Mapping[str, Any], publication: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Accept the Brief only from this change's committed, exact Prototype."""
    if not isinstance(publication, Mapping):
        return {}
    head = _mapping(workflow.get("prototype"))
    seed = _mapping(publication.get("seed"))
    change = _mapping(workflow.get("change") or workflow.get("change_set"))
    change_id = change.get("change_id") or change.get("change_set_id")
    owner = f"{workflow.get('object_type')}:{workflow.get('object_id')}"
    brief = _mapping(publication.get("brief"))
    document = _mapping(publication.get("document"))
    if (not head.get("publication_ref") or publication.get("publication_ref") != head["publication_ref"]
            or not head.get("preparation_ref") or publication.get("preparation_ref") != head["preparation_ref"]
            or not change_id or seed.get("change_id") != change_id
            or seed.get("revision") != head.get("head_revision") or seed.get("project_ref") != owner
            or not brief or document.get("brief_ref") != brief.get("brief_id")
            or document.get("brief_digest") != brief.get("digest")):
        return {}
    try:
        verify_identity(brief, id_key="brief_id", prefix="brief:")
    except (ValueError, TypeError):
        return {}
    return brief


def _known_text(brief, field) -> str:
    observation = _mapping(brief.get(field))
    if observation.get("state") != "known" or not observation.get("evidence"):
        return ""
    value = observation.get("value")
    if isinstance(value, list) and all(_text(item) for item in value):
        return ", ".join(value)
    return _text(value)


def _dependencies(composition, packet, *, owner_ref, change_id):
    """Declared composition is not a proof that a capability is connected."""
    rows: dict[str, dict[str, Any]] = {}
    components = _mapping(_mapping(composition).get("components"))
    declared = [(entry, "composition") for entry in components.get("dependencies") or ()]
    packet = _mapping(packet)
    if (_mapping(packet.get("project")).get("ref") == owner_ref and change_id
            and (_mapping(packet.get("change")).get("change_id") or
                 _mapping(packet.get("change")).get("change_set_id")) == change_id):
        declared.extend((entry, "context") for entry in packet.get("dependencies") or ())
    for entry, source in declared:
        ref = _text(entry.get("ref")) if isinstance(entry, Mapping) else _text(entry)
        if not ref or ref in rows:
            continue
        row = {"id": ref, "title": ref, "status": "declared", "source": source}
        _copy(row, "status_label", "Declared", "Заявлено")
        rows[ref] = row
    return list(rows.values())


def project_builder_experience(workflow: Mapping[str, Any], *, subject_ref: str,
                               title: str, composition: Mapping[str, Any] | None = None,
                               publication: Mapping[str, Any] | None = None,
                               clarification_pending: bool = False) -> dict[str, Any]:
    """No owner reads or writes; caller supplies the already addressed snapshot.

    The result is data, never a WebUI program or a new source of authority.
    Owner identity/generation must also match before displaying its sections.
    """
    activity = project_builder_activity(workflow, subject_ref=subject_ref,
                                        clarification_pending=clarification_pending)
    result: dict[str, Any] = {"schema": SCHEMA, "subject_ref": subject_ref,
                              "generation": activity["generation"], "state": activity["state"]}
    if activity["state"] != "ready":
        return result

    change = _mapping(workflow.get("change") or workflow.get("change_set"))
    change_id = change.get("change_id") or change.get("change_set_id")
    prototype = _mapping(workflow.get("prototype"))
    brief = _reviewed_brief(workflow, publication)
    idea: dict[str, Any] = {"title": title, "request": _text(change.get("request")),
                           "audience": _known_text(brief, "actors"), "outcome": _known_text(brief, "outcome"),
                           "brief_ref": brief.get("brief_id")}
    if not idea["audience"]:
        _copy(idea, "audience", "Not separately specified", "Отдельно не указано")
    if not idea["request"]:
        _copy(idea, "request", "Describe the intended result to Builder.", "Опишите Builder, какой результат вам нужен.")
    result["idea"] = idea
    issues = list(change.get("issues") or ())
    result["first_result"] = _issue_rows(issues)

    addenda = [text for item in change.get("request_addenda") or () if (text := _text(item))]
    source_refs = list(dict.fromkeys(ref for item in change.get("source_message_ids") or () if (ref := _text(item))))
    dependencies = _dependencies(composition, workflow.get("context_packet"),
                                 owner_ref=f"{workflow.get('object_type')}:{workflow.get('object_id')}",
                                 change_id=change_id)
    materials: dict[str, Any] = {"source_message_count": len(source_refs), "clarification_count": len(addenda), "clarifications": addenda,
                                "dependency_count": len(dependencies), "declared_dependencies": dependencies}
    _copy(materials, "summary", "{messages} linked messages · {clarifications} clarifications",
          "Связанных сообщений: {messages} · уточнений: {clarifications}",
          paths={"messages": "source_message_count", "clarifications": "clarification_count"},
          messages=len(source_refs), clarifications=len(addenda))
    result["materials"] = materials

    plan: list[dict[str, Any]] = []
    design: dict[str, Any] = {"id": "design", "status": activity["moments"]["prototype"]["status"],
                              "revision": prototype.get("head_revision")}
    _copy(design, "title", "The design", "Согласуемый дизайн")
    if prototype.get("head_revision"):
        _copy(design, "subtitle", "Prototype {revision}", "Прототип {revision}",
              paths={"revision": "revision"}, revision=str(prototype["head_revision"]))
    design["status_label"] = activity["moments"]["prototype"]["status_label"]
    design["status_label_i18n"] = activity["moments"]["prototype"]["status_label_i18n"]
    plan.append(design)
    result["build_plan"] = plan
    try:
        projected = project_phase_issues(issues, phase="automation")
    except (ValueError, KeyError, TypeError):
        # A broken historical phase projection is not a new implementation plan.
        result["implementation_plan_state"] = "unavailable"
        result["implementation_items"] = []
    else:
        result["implementation_plan_state"] = "observed"
        result["implementation_items"] = _issue_rows(projected["issues"])

    # These are the person's review criteria, not a test result. Leave status
    # absent even if the corresponding planning Issue was marked resolved.
    review = []
    for row in result["first_result"]:
        if row["status"] == "deferred":
            continue
        if row["criteria"]:
            review.append({key: row[key] for key in ("id", "title", "subtitle", "criteria", "source_ref")})
    result["review_items"] = review

    own_automation = bool(prototype.get("head_revision") and
                          _mapping(workflow.get("automation")).get("source_prototype_revision") == prototype["head_revision"])
    delivery = _mapping(workflow.get("delivery")) if own_automation else {}
    publication_record = _mapping(workflow.get("publication")) if own_automation else {}
    # Delivery and publication remain separate from Desktop runtime and catalog
    # positions. The Application lifecycle owner supplies those independently.
    candidate_id = delivery.get("candidate_id")
    version = None
    if candidate_id and delivery.get("release_digest"):
        _, separator, recorded_version = _text(delivery.get("release")).rpartition("@")
        version = (_text(delivery.get("candidate_version")) or (recorded_version if separator else "")
                   or _text(delivery.get("version")) or None)
    trial: dict[str, Any] = {"candidate_id": candidate_id, "package_digest": delivery.get("package_digest"),
                            "status": delivery.get("status"), "version": version}
    release: dict[str, Any] = {"status": publication_record.get("status"), "version": publication_record.get("current_version")}
    for row, moment in ((trial, "try"), (release, "release")):
        observation = activity["moments"][moment]
        row["status_label"] = observation["status_label"]
        row["status_label_i18n"] = observation["status_label_i18n"]
    result["trial"] = trial
    result["release"] = release
    return result
