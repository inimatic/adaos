"""Notify the initiating user after an exact Development Report release arrives."""

import hashlib

from adaos.domain.notifications import ProducerBinding
from adaos.services.notifications.runtime import NotificationService


CATEGORY = "development.report_release"
LOCAL_CATEGORY = "development.ticket_review"
ORIGIN = "core.development_report.release_available.v1"
_MANIFEST = {
    "schema": "adaos.notifications.manifest.v1",
    "categories": [{
        "id": CATEGORY,
        "title_key": "applications.report.release_available.title",
        "purpose_key": "applications.report.release_available.purpose",
        "source_event": ORIGIN,
        "recipient_policy": "current_user",
        "default_mode": "center_only",
        "maximum_urgency": "normal",
        "sensitivity": "private",
        "lifetime_seconds": 30 * 86400,
        "payload_schema": {
            "type": "object", "required": ["application", "version", "summary"], "additionalProperties": False,
            "properties": {"application": {"type": "string", "maxLength": 180},
                           "version": {"type": "string", "maxLength": 80},
                           "summary": {"type": "string", "maxLength": 500}},
        },
        "template": {
            "en": "{application} {version} addresses your report: {summary}. Open Reports in Applications to verify the fix.",
        },
    }, {
        "id": LOCAL_CATEGORY,
        "title_key": "applications.report.ticket_review.title",
        "purpose_key": "applications.report.ticket_review.purpose",
        "source_event": "core.development_ticket.ready_for_review.v1",
        "recipient_policy": "current_user",
        "default_mode": "center_only",
        "maximum_urgency": "normal",
        "sensitivity": "private",
        "lifetime_seconds": 30 * 86400,
        "payload_schema": {
            "type": "object", "required": ["ticket", "summary"], "additionalProperties": False,
            "properties": {"ticket": {"type": "string", "maxLength": 180},
                           "summary": {"type": "string", "maxLength": 500}},
        },
        "template": {"en": "Ready for review: {summary}. Open Dev tickets to check {ticket}."},
    }],
}


def publish_notice(ctx, *, principal_ref, subnet_ref, notice_id, report, release, application_title):
    binding = ProducerBinding("applications", "development-reports", "reports", ORIGIN,
                              principal_ref, subnet_ref, "core:development-reports", "Applications")
    service = NotificationService(ctx)
    service.admit_catalog(binding, _MANIFEST)
    service.emit(binding, category_id=CATEGORY, event_id=notice_id, source_id=notice_id,
                 source_revision=1, payload={"application": application_title[:180],
                                             "version": release.project_release.version[:80],
                                             "summary": report.summary[:500]})


def publish_local_ticket_reviews(ctx, *, subnet_ref, tickets):
    service = NotificationService(ctx)
    for ticket in tickets:
        origin = ticket.get("origin_scope") or {}
        principal = origin.get("verified_reporter_ref")
        closure = ticket.get("closure") or {}
        if (not isinstance(principal, str) or not principal.startswith("user:") or not closure.get("recorded_at")
                or not closure.get("capability_works") or not closure.get("regression_free")
                or closure.get("reduced_scope_accepted") or (ticket.get("metadata") or {}).get("development_report")):
            continue
        ticket_id = ticket["ticket_id"]
        notice_id = "ticket_review." + hashlib.sha256(f"{ticket_id}:{closure['recorded_at']}".encode()).hexdigest()
        binding = ProducerBinding("applications", "development-reports", "reports",
                                  "core.development_ticket.ready_for_review.v1", principal, subnet_ref,
                                  "core:development-reports", "Applications")
        service.admit_catalog(binding, _MANIFEST)
        service.emit(binding, category_id=LOCAL_CATEGORY, event_id=notice_id, source_id=notice_id, source_revision=1,
                     payload={"ticket": ticket_id, "summary": ticket["summary"][:500]})
