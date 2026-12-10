"""Project an owner's Trial verdict into Pending Actions and selected notification channels."""
from __future__ import annotations

from datetime import datetime
import hashlib
import logging
import re

from adaos.domain.notifications import ProducerBinding
from adaos.sdk import navigation
from adaos.services import conversation_interactions as interactions, conversation_store
from adaos.services.notifications.runtime import NotificationService
from adaos.services.personalization_runtime import current_subnet_id
from adaos.services.trial_permission_actions import owner_ref


KIND = "builder.trial.result_review"
OWNER = "core:builder-review"
CATEGORY = "builder.trial_review"
APPLICATION = "adaos.pending-actions"
_TERMINAL = {"completed", "cancelled", "superseded", "expired"}
_UNAVAILABLE = "The reviewed Trial is no longer active on its admitted desktop"
_VERDICTS = {"accept_result", "accept", "accepted", "publishing", "revise", "changes_requested", "rollback", "rolled_back"}
_MANIFEST = {"schema": "adaos.notifications.manifest.v1", "categories": [{
    "id": CATEGORY, "title_key": "pending_actions.trial_review.title", "purpose_key": "pending_actions.trial_review.purpose",
    "source_event": KIND, "payload_schema": {"type": "object", "additionalProperties": False,
        "required": ["message", "interaction_id"], "properties": {"message": {"type": "string", "maxLength": 3000},
            "interaction_id": {"type": "string", "maxLength": 160}}},
    "actions": [{"kind": "interaction", "target": "{interaction_id}"}],
    "recipient_policy": "current_user", "default_mode": "center_only", "maximum_urgency": "normal",
    "sensitivity": "private", "lifetime_seconds": 30 * 86400, "template": {"en": "{message}", "ru": "{message}"},
}]}


def notice_authority(record):
    binding = record.get("producer_binding") or {}
    source = binding.get("authority") or {}
    if (record.get("application_id") == APPLICATION and record.get("category_id") == CATEGORY
            and record.get("author_ref") == OWNER and source.get("origin") == KIND
            and binding.get("principal_ref") == record.get("principal_ref") and source.get("notice_id") == record.get("source_id")):
        return source
    return None


def notice_is_current(record, ctx):
    from adaos.services.component_updates import ComponentUpdateService
    source = notice_authority(record)
    if not source or record["principal_ref"] != owner_ref(ctx) or record["subnet_ref"] != "subnet:" + current_subnet_id(ctx):
        return False
    review = ComponentUpdateService().trial_review(source["notice_id"])
    return bool(review and review["candidate_ref"] == source["candidate_ref"] and review["application_id"] == source["application_id"])


def read_result_sources():
    from adaos.services.component_updates import ComponentUpdateService

    service = ComponentUpdateService()
    return service.root.parent, service._read()


def _file_revision(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_ino, info.st_mtime_ns, info.st_size


def checked_result_sources(record):
    """Capture the inputs to this exact review once for the final provider check."""
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    from adaos.services.applications.store import ApplicationStore
    from adaos.services.component_updates import ComponentUpdateService

    authority = notice_authority(record)
    if not authority:
        return None, {}
    service = ComponentUpdateService()
    revisions = {service.state_path: _file_revision(service.state_path)}
    root, state = service.root.parent, service._read()
    ref = authority["candidate_ref"]
    source = state.get("review_sources", {}).get(ref.get("candidate_id")) or {}
    desk = (source.get("target") or {}).get("webspace_id")
    release = ref.get("release_digest") or ""
    app_id = authority["application_id"]
    if desk and isinstance(release, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", release):
        store = ApplicationStore(root)
        channel = ApplicationRuntimeChannel(root, app_id).path
        paths = (store._current_path("definitions", app_id), store._current_path("installations", app_id),
                 store._release_path(app_id, release), channel, channel.with_name(channel.name + "-wal"),
                 store._current_path("runtime_selections", store._selection_identity(desk, app_id)))
        revisions.update((path, _file_revision(path)) for path in paths)
    return (root, state), revisions


def result_sources_changed(revisions):
    return any(_file_revision(path) != revision for path, revision in revisions.items())


def result_message(record, ctx, *, sources=None):
    """Render the current outcome of the exact Trial originally sent to this owner."""
    from adaos.services.builder.trial_reviews import review_outcome

    authority = notice_authority(record)
    subnet = current_subnet_id(ctx)
    if not authority or record["principal_ref"] != owner_ref(ctx) or record["subnet_ref"] != "subnet:" + subnet:
        return None
    state_dir, state = sources if sources is not None else read_result_sources()
    notice = state["notices"].get(authority["notice_id"])
    ref = authority.get("candidate_ref") or {}
    source = state.get("review_sources", {}).get(ref.get("candidate_id"))
    if not notice or not source or source.get("candidate_ref") != ref:
        return None
    outcome = review_outcome(state_dir, notice, source, subnet_id=subnet)
    if not outcome or outcome["application_id"] != authority["application_id"]:
        return None
    states = {
        "reviewed": ("Вы приняли результат Trial.", "You accepted the Trial result."),
        "publishing": ("Идёт публикация рабочей версии.", "Publication of the working version is in progress."),
        "stable": ("Версия Stable доступна на рабочем столе.", "The Stable version is available on the desktop."),
        "changes_requested": ("Trial возвращён на доработку.", "The Trial was returned for changes."),
        "rolled_back": ("Trial отозван. Выполнен откат.", "The Trial was rolled back."),
        "superseded": ("Этот Trial снят с приёмки.", "This Trial is closed for review."),
        "publication_failed": ("Публикация рабочей версии завершилась ошибкой.", "Publication of the working version failed."),
        "publication_unknown": ("Результат публикации ещё уточняется.", "The publication outcome is still being checked."),
    }
    # Older review records carry their localized title in the original message.
    russian = authority.get("locale") == "ru" if authority.get("locale") else record["text"].startswith("Проверить ")
    text = f"{outcome['title']} {outcome['version']}\n{states[outcome['state']][0 if russian else 1]}"
    if destination := outcome.get("stable_destination"):
        label = "Открыть Stable" if russian else "Open Stable"
    else:
        target = outcome["target"]
        destination = navigation.webspace_destination(zone=target["zone"], subnet_id=target["subnet_id"],
            webspace_id=target["webspace_id"], space_kind="workspace", expected_scenario_id=target["scenario_id"],
            trial_review_id=outcome["notice_id"])
        label = "Посмотреть решение" if russian else "View decision"
    return f"{text}\n{label}\n{navigation.build_url(destination)}"


def _copy(review, ru):
    title = ("Проверить " if ru else "Review ") + f"{review['title']} {review['version']}"
    lines = [("Builder ждёт вашего решения по Trial на столе " if ru else "Builder is waiting for your Trial verdict on ") +
             review["target"]["webspace_id"] + ".", *review["changes"][:3]]
    if review.get("changed_path_count") is not None:
        lines.append(("Изменено файлов — " if ru else "Files changed — ") + str(review["changed_path_count"]))
    if review.get("tests"):
        lines.append(("Тесты — " if ru else "Tests — ") + str(review["tests"]))
    if review.get("commit_hash"):
        lines.append(("Ревизия — " if ru else "Revision — ") + review["commit_hash"][:12])
    if review["ticket_ids"]:
        lines.append("Dev Tickets · " + ", ".join(review["ticket_ids"][:5]))
    lines.append("Проверьте приложение. Замечания можно включить в план доработки." if ru else
                 "Check the application. You can add findings to the rework plan.")
    return title, "\n".join(lines)


def _interaction(identity, principal, review, locale):
    stored = conversation_store.get_interaction(identity)
    if not stored:
        ru = locale == "ru"
        title, prompt = _copy(review, ru)
        target = {key: review[key] for key in ("notice_id", "application_id", "candidate_ref")}
        target.update(webspace_id=review["target"]["webspace_id"], scenario_id=review["target"]["scenario_id"])
        choices = [("open_trial", "Открыть Trial" if ru else "Open Trial"),
                   ("plan_changes", "План доработки" if ru else "Plan changes")]
        stored = interactions.create_interaction(conversation_id="builder-review:" + review["notice_id"],
            interaction_id=identity, owner=OWNER, prompt=prompt, input_spec={"kind": "choice"},
            task_ref={"id": review["change_set_id"]}, expires_at=review["expires_at"],
            actions=[{"action_id": key, "command": key, "value": key, "label": label, "preset": "open",
                      "principal_scope": [principal], "target_ref": target} for key, label in choices],
            metadata={"interaction_role": "required_decision", "pending_action_kind": KIND, "participants": [principal],
                      "decision_authority": {"kind": "domain_record", "id": review["notice_id"]},
                      "process_title": title, "process_stage": "trial", "evidence_refs": [
                          {"type": "dev_ticket", "id": ticket} for ticket in review["ticket_ids"][:20]]})
    if stored["status"] not in _TERMINAL and not conversation_store.latest_interaction_presentation(identity):
        interactions.negotiate_presentation(stored, interactions.standard_capability_profile("web", locale=locale))
    return stored


def review_url(review):
    target = review["target"]
    return navigation.build_url(navigation.webspace_destination(zone=target["zone"], subnet_id=target["subnet_id"],
        webspace_id=target["webspace_id"], space_kind="workspace", expected_scenario_id=target["scenario_id"],
        trial_review_id=review["notice_id"]))


def _notify(ctx, review, interaction, principal, locale):
    target = review["target"]
    link = review_url(review)
    authority = {key: review[key] for key in ("application_id", "notice_id", "candidate_ref")}
    binding = ProducerBinding(APPLICATION, "builder-trial-reviews:" + target["subnet_id"], "trial-reviews",
        KIND, principal, "subnet:" + target["subnet_id"], OWNER, "Builder", authority={**authority, "origin": KIND, "locale": locale})
    service = NotificationService(ctx)
    service.admit_catalog(binding, _MANIFEST)
    with service.store.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        previous = con.execute("""SELECT notification_id FROM notification_records WHERE principal_ref=? AND subnet_ref=?
            AND application_id=? AND instance_id=? AND namespace=? AND category_id=? AND source_id=?""",
            (principal, binding.subnet_ref, APPLICATION, binding.instance_id, binding.namespace, CATEGORY, review["notice_id"])).fetchone()
        if previous:
            return previous[0]
        text = f"{interaction['metadata']['process_title']}\n{interaction['prompt']}\n{link}"
        receipt = service.emit(binding, category_id=CATEGORY, event_id=interaction["interaction_id"], source_id=review["notice_id"],
            source_revision=1, occurred_at=datetime.fromisoformat(interaction["created_at"]).timestamp(),
            payload={"message": text, "interaction_id": interaction["interaction_id"]}, locale=locale, connection=con)
        return receipt["notification_id"]


def reconcile(service, ctx):
    from adaos.services.artifact_pipeline.storage import mutation_lock
    from adaos.services.builder.trial_reviews import current_review
    from adaos.services.builder.trial_presentation import review_notice_id
    from adaos.services.personalization_runtime import current_user_profile_service

    principal = owner_ref(ctx)
    profile = current_user_profile_service(ctx).get_profile()
    locale = "ru" if str(profile.language or profile.locale or "").lower().startswith("ru") else "en"
    result = []
    with mutation_lock(service.root / ".review-delivery.lock", timeout_s=30):
        state = service._read()
        for source in state.get("review_sources", {}).values():
            if source["target"].get("subnet_id") != current_subnet_id(ctx):
                continue
            nid = review_notice_id(source)
            identity = "trial-review." + hashlib.sha256(f"{principal}|{nid}".encode()).hexdigest()[:36]
            try:
                notice = state["notices"].get(nid)
                if not notice:
                    continue
                review = current_review(service.root.parent, notice, source)
                if review:
                    interaction = _interaction(identity, principal, review, locale)
                    if interaction["status"] not in _TERMINAL:
                        result.append(_notify(ctx, review, interaction, principal, locale))
                else:
                    previous = conversation_store.get_interaction(identity)
                    if not previous:
                        continue
                    verdict = source.get("verdict") or notice["review_state"]
                    if verdict == "reviewed":
                        verdict = "accept_result"
                    # The desktop can retire the presentation before the owner
                    # commits its decision. Reconcile only the very same review.
                    late_verdict = (previous["status"] == "superseded" and source.get("verdict") in _VERDICTS
                                    and previous["metadata"].get("last_transition_reason") == _UNAVAILABLE
                                    and not previous["metadata"].get("superseded_by"))
                    if previous["status"] in _TERMINAL and not late_verdict:
                        continue
                    if verdict in _VERDICTS:
                        finished = interactions.complete_domain_review(identity, owner=OWNER, record_id=nid,
                            verdict=verdict, retired_reason=_UNAVAILABLE)
                    elif source.get("review_intent") and notice["review_state"] == "pending":
                        continue
                    else:
                        finished = interactions.transition_interaction(identity, "supersede",
                            expected_generation=previous["generation"], reason=_UNAVAILABLE)
                    interactions.negotiate_presentation(finished, interactions.standard_capability_profile("web", locale=locale))
            except Exception:
                logging.getLogger(__name__).exception("Trial review reconciliation deferred for %s", nid)
    return result
