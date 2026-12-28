"""Select bounded, qualified Dev Tickets for a publisher's next Builder Change."""

from .discussion import MAX_ITEMS


_ELIGIBLE = {"accepted", "ready_for_builder"}
_PRIORITY = {"must": 0, "should": 1, "could": 2}
_MAX_TICKETS = 3


def review_tickets(plans, application, state, *, remaining_items, retained=None):
    """Revalidate a reviewed selection without admitting tickets that arrived later."""
    if state.get("include_dev_tickets", True) is False:
        return []
    capacity = min(_MAX_TICKETS, remaining_items)
    if capacity <= 0 or retained == []:
        return []
    in_packages = {
        card["ticket_id"]
        for iteration in state["iterations"]
        if not iteration.get("conversation") and plans._active(iteration)
        for package in iteration["packages"]
        for card in package["cards"]
    }
    in_packages.update(card["ticket_id"] for card in state["draft"]["cards"])
    included = {
        (ticket["item_ref"], ticket["ticket_revision"])
        for iteration in state["iterations"]
        if iteration["state"] != "withdrawn" and iteration.get("conversation")
        and plans._conversation_status(iteration)["status"] not in {"rejected", "superseded"}
        for ticket in iteration["conversation"].get("ticket_items", ())
    }
    if retained is None:
        rows = plans.tickets.list_tickets(project_ids=[application.application_id, application.legacy_project_id],
                                         status_group="triage")
        rows.sort(key=lambda ticket: (_PRIORITY.get(ticket.get("priority"), 3),
                                     ticket["created_at"], ticket["ticket_id"]))
    else:
        rows = [plans.tickets.get_ticket(ticket["item_ref"]) for ticket in retained]
    chosen = []
    for ticket in rows:
        if (not ticket or ticket["status"] not in _ELIGIBLE or ticket.get("priority") == "deferred"
                or ticket.get("release_obligations") or ticket["ticket_id"] in in_packages
                or (ticket["ticket_id"], ticket["revision"]) in included):
            continue
        report = (ticket.get("metadata") or {}).get("development_report") or {}
        if report.get("status") == "verified" and (ticket.get("reopened_at") or "") <= (report.get("updated_at") or ""):
            continue
        scope = plans.tickets.planning_scope_for_ticket(ticket, resolve_target=False)
        qualification = scope["qualification"]
        checks = qualification["acceptance_checks"]
        if (scope["project_id"] not in {application.application_id, application.legacy_project_id}
                or not qualification["ready"] or qualification["execution_route"] != "bounded_patch_agent"
                or not 1 <= len(checks) <= 4 or plans.tickets._builder_core_blockers([ticket])):
            continue
        chosen.append({"item_ref": ticket["ticket_id"], "ticket_revision": ticket["revision"],
                       "title": ticket["summary"][:240], "lane": "automation", "state": "agreed",
                       "acceptance_criteria": list(checks)})
        if len(chosen) == capacity:
            break
    return chosen


def execution_items(review):
    return [*review["items"], *review.get("ticket_items", ())]
