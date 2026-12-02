"""SDK-only recipient controls; deploy only with a reviewed manage grant."""
from adaos.sdk import notifications
from adaos.sdk.core.decorators import tool


def mark_visible_revision_read(notification_id, shown_revision, recipient_revision, operation_key):
    return notifications.mark_read(notification_id, content_revision=shown_revision,
        expected_revision=recipient_revision, operation_key=operation_key)


def snooze(notification_id, until, recipient_revision, operation_key):
    return notifications.snooze(notification_id, until=until, expected_revision=recipient_revision,
        operation_key=operation_key)


def mute_category(application_id, category_id):
    scope = {"purpose": "notification", "application_id": application_id, "category_id": category_id}
    view = notifications.delivery_rule(scope)
    return notifications.set_delivery_rule(scope, {"mode": "off", "endpoint_ids": []},
        expected_revision=view["policy_revision"])


def restore_category(application_id, category_id):
    scope = {"purpose": "notification", "application_id": application_id, "category_id": category_id}
    view = notifications.delivery_rule(scope)
    return notifications.set_delivery_rule(scope, None, expected_revision=view["policy_revision"])


def explain_notice(notification_id):
    return notifications.explain_delivery(notification_id)


@tool(summary="Explain the recipient and delivery for one owned notification.", side_effects="read")
def review_notification(notification_id: str | None = None):
    if not notification_id:
        return {"status": "input_required", "reason": "notification_reference_required"}
    explanation = notifications.explain_delivery(notification_id)
    if explanation is None:
        return {"status": "unavailable", "reason": "notification_unavailable"}
    return {"status": "completed", "explanation": explanation,
            "routing": notifications.delivery_rule(explanation["scope"])}


@tool(summary="Change or reset the rule for an owned notification category.", side_effects="local_write")
def change_notification_routing(notification_id: str | None = None, mode: str | None = None,
                                expected_revision: int | None = None):
    if not notification_id or type(expected_revision) is not int or expected_revision < 0:
        return {"status": "input_required", "reason": "notification_and_revision_required"}
    if mode not in {"off", "center_only", "inherit"}:
        return {"status": "input_required", "reason": "routing_mode_required"}
    explanation = notifications.explain_delivery(notification_id)
    if explanation is None:
        return {"status": "unavailable", "reason": "notification_unavailable"}
    choice = None if mode == "inherit" else {"mode": mode, "endpoint_ids": []}
    return {"status": "completed", "routing": notifications.set_delivery_rule(explanation["scope"], choice,
                                                                        expected_revision=expected_revision)}


def inspect_delivery(endpoint_id):
    """Read factual delivery evidence; this grants no send or fallback."""
    return notifications.inspect_endpoint(endpoint_id, limit=20)


def test_delivery(endpoint_id, endpoint_revision, operation_key, *, allow_quiet=False):
    """Call only for an explicit user test; keep its command's stable key."""
    return notifications.test_endpoint(endpoint_id, expected_revision=endpoint_revision,
        operation_key=operation_key, allow_quiet=allow_quiet)
