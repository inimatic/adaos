"""Read the publisher's definitions and the journal of the exact selected Builder Change."""

from itertools import chain, islice
from urllib.parse import urlsplit

from adaos.services.builder.conversation_turn import TurnTools, turn_view


def _browser_observation(receipt, task_id):
    """Keep the verifier's observations and attribution. Raw network logs stay with their owner."""
    if (not isinstance(receipt, dict) or receipt.get("schema") != "adaos.builder.browser_feedback_receipt.v1"
            or receipt.get("task_id") != task_id or receipt.get("status") not in {"passed", "failed", "skipped"}):
        return None
    result = {"status": receipt["status"]}
    attribution = receipt.get("fault_attribution") or {}
    if attribution.get("classification"):
        result["attribution"] = attribution["classification"]
    report, source = receipt.get("report") or {}, receipt.get("source") or {}
    if not source.get("digest") or source["digest"] != report.get("source_digest"):
        return result
    runtime = urlsplit(receipt.get("runtime_url") or "")
    samples = []
    for sample in report.get("samples") or ():
        if sample.get("layout") not in {"wide", "compact"}:
            continue
        expected = source.get("expected_materialization") or {}
        observed = sample.get("observed_materialization") or {}
        row = {"layout": sample["layout"], "recorded_checks": len(sample.get("checks") or ())}
        if expected:
            row["target_observed"] = all(observed.get(key) == value for key, value in expected.items())
        refusals = 0
        for request in sample.get("request_failures") or ():
            if request.get("error") == "net::ERR_CONNECTION_REFUSED":
                try:
                    endpoint = urlsplit(request.get("url") or "")
                except ValueError:
                    continue
                if runtime.netloc and (runtime.scheme, runtime.netloc) == (endpoint.scheme, endpoint.netloc):
                    refusals += 1
        if refusals:
            row["runtime_connection_refusals"] = refusals
        samples.append(row)
    if samples:
        result["viewports"] = samples[:2]
    return result


def _recorded_run(session, task_id, *, runs_root=None):
    run = {"run_id": task_id, "status": session["status"]}
    progress = session.get("progress") or {}
    if progress.get("task_id") == task_id:
        run.update(stage=progress.get("stage"), observed_at=progress.get("updated_at"))
    failure = session.get("last_failure") or {}
    ready = session.get("completion_readiness") or {}
    # Older finalization records omitted the task_id on last_failure; the
    # matching current completion gate remains their owner witness.
    legacy_finalization = (
        not failure.get("task_id") and session.get("current_task_id") == task_id
        and ready.get("task_id") == task_id and not ready.get("ok")
        and ready.get("stage") == failure.get("stage")
    )
    if run["status"] in {"failed", "blocked", "expired"} and (
        failure.get("task_id") == task_id or legacy_finalization
    ):
        run.update(failure_stage=failure.get("stage"), failure_class=failure.get("failure_class"),
                   retryable=failure.get("retryable"))
        if failure.get("stage") == "deterministic_validation" and runs_root is not None:
            from pathlib import Path
            from adaos.services.skill_factory_worker import retained_test_timeout_seconds
            if Path(task_id).name == task_id and task_id not in {".", ".."}:
                timeout = retained_test_timeout_seconds(Path(runs_root) / task_id)
                if timeout:
                    run["validation_timeout_seconds"] = timeout
    if ready.get("task_id") != task_id:
        return run
    browser = _browser_observation(ready.get("browser_feedback"), task_id)
    if browser:
        run["browser_verification"] = browser
    result = [ready["outcome"]] if ready.get("outcome") else []
    if ready.get("outcome") == "waiting_for_core":
        result.extend(str(ref) for ref in (ready.get("core_ticket_ids") or [])[:4])
    summary = session.get("last_result_summary") or {}
    tests = summary.get("tests") or {}
    if isinstance(tests, dict) and tests.get("status"):
        result.append(f"tests={tests['status']}")
    if result:
        run["last_result"] = " · ".join(result)[:768]
    for checkpoint in ready.get("vcs_checkpoints") or ():
        revision = checkpoint.get("source_revision") or checkpoint.get("commit")
        if (checkpoint.get("ok") and str(checkpoint.get("kind")).rstrip("s") == session.get("object_type")
                and checkpoint.get("name") == session.get("object_id") and revision):
            run["checkpoint"] = str(revision)[:180]
            break
    return run


def current_retained_recovery(kind, identity, change_ref, *, automation=None, session=None):
    from adaos.services.builder.automation import BuilderAutomationService

    automation = automation or BuilderAutomationService.from_context()
    session = session if session is not None else automation.get_session(kind, identity)
    if not session:
        return None
    change_id = session.get("canonical_change_id") or session.get("change_set_id")
    if not change_id or change_ref != "change:" + change_id:
        return None
    return automation.retained_recovery_offer(kind, identity, session=session)


def _trial_reviews(plans, app, project_ref, candidate_id, change_set_id):
    from adaos.sdk import access
    from adaos.sdk.data import pending_actions
    from adaos.services.builder.dialogue_ingress import router_topic_context
    from adaos.services.builder.trial_review_actions import OWNER, review_url
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.policy.invocation import current_invocation, dialog_source_message_id

    caller = access.caller()
    if not caller or caller.get("kind") != "user" or not caller.get("id"):
        return []
    service = ComponentUpdateService(plans.state_dir)
    reviews = service.conversation_reviews(app.application_id, reviewer_ref="user:" + caller["id"],
                                         candidate_id=candidate_id, change_set_id=change_set_id)
    if not reviews:
        return []
    source_id = dialog_source_message_id((current_invocation() or {}).get("webspace_id"))
    rows = []
    try:
        with router_topic_context(source_id=source_id):
            for review in reviews:
                page = pending_actions.list_pending_interactions(conversation_id="builder-review:" + review["notice_id"],
                                                                owners=[OWNER], limit=16)
                for item in page["items"]:
                    if item.get("status") == "awaiting_input":
                        prompt = f"{review['title']} {review['version']}\n{item['prompt']}"
                        rows.append({"review_id": item["interaction_id"], "generation": item["generation"],
                                     "status": "awaiting_input", "prompt": prompt[:768], "project_ref": project_ref,
                                     "version": review["version"], "webspace_id": review["target"]["webspace_id"],
                                     "url": review_url(review)})
    except CallerAccessDenied:
        return []
    return rows


def observe(plans, app, frame, kind, identity, *, reference_projects=()):
    from adaos.services.builder.automation import BuilderAutomationService

    project_ref = f"{kind}:{identity}"
    projects, evidence = [], []
    others = [item for item in plans.publisher_applications() if item.application_id != app.application_id]
    if reference_projects:
        selected = set(reference_projects)
        others.sort(key=lambda item: "project:" + item.legacy_project_id not in selected)
    for definition in islice(chain([app], others), 32):
        ref = project_ref if definition.application_id == app.application_id else "project:" + definition.legacy_project_id
        projects.append({"project_ref": ref, "name": definition.display.get("title") or definition.application_id})
        summary = definition.display.get("summary")
        if isinstance(summary, str) and summary.strip() and len(evidence) < 16:
            evidence.append({"project_ref": ref, "revision": str(definition.revision),
                             "source_ref": "application:" + definition.application_id, "summary": summary.strip()[:768]})
    focus = frame.get("context") or {}
    automation = BuilderAutomationService.from_context() if focus.get("change_ref") else None
    session = automation.get_session(kind, identity) if automation else None
    run, candidate_id = {}, None
    change_id = (session or {}).get("canonical_change_id") or (session or {}).get("change_set_id")
    if (change_id and focus["change_ref"] == "change:" + change_id
            and focus.get("project_ref") == project_ref and (task_id := session.get("current_task_id"))):
        run = _recorded_run(session, task_id, runs_root=getattr(automation, "runs_root", None))
        if any(a.get("workflow_command") in {"retry_automation", "start_trial"} for a in frame.get("actions", [])):
            recovery = current_retained_recovery(kind, identity, focus["change_ref"], automation=automation, session=session)
            if recovery and any(a.get("workflow_command") == recovery["command"] for a in frame.get("actions", [])):
                from .surface import builder_action_label
                run["recovery"] = recovery
                if recovery.get("failed_stage") == "checkpoint_coverage":
                    run.update(status="blocked", failure_stage="checkpoint_coverage")
                label = builder_action_label(
                    "builder.recovery.coverage" if recovery.get("failed_stage") == "checkpoint_coverage"
                    else "builder.recovery.checkpoint" if recovery["recovery_command"] == "reconcile_checkpoint"
                    else "builder.recovery.finalize",
                    locale=(frame.get("locale_context") or {}).get("locale"),
                )
                frame = {**frame, "actions": [
                    {**a, "label": label, "model_policy": recovery["model_policy"],
                     "recovery_task_id": recovery["task_id"], "recovery_command": recovery["recovery_command"]}
                    if a.get("workflow_command") == recovery["command"] else a
                    for a in frame["actions"]
                ]}
        if (session.get("last_failure") or {}).get("failure_class") == "user_input_required":
            from adaos.services.policy.caller import current_caller
            from . import dialogue_clarification

            caller = current_caller()
            form = dialogue_clarification.current(project_ref, focus["change_ref"], caller.ref() if caller else None,
                                                 automation=automation, session=session)
            if form:
                run["clarification"] = form["facts"]
                action = dialogue_clarification.offered(form, frame["generation"], (frame.get("locale_context") or {}).get("locale"))
                available = [a for a in frame.get("actions", ()) if a.get("workflow_command") != "retry_automation"]
                frame = {**frame, "actions": [*available, action]}
        ready = session.get("completion_readiness") or {}
        if ready.get("task_id") == task_id:
            trial = (ready.get("aprobation") or {}).get("trial") or {}
            if trial.get("status") == "trial" and not trial.get("decision"):
                candidate_id = trial.get("candidate_id")
            for ticket_id in (ready.get("core_ticket_ids") or [])[:4]:
                ticket = plans.tickets.get_ticket(ticket_id)
                if ticket and ticket.get("owner_area") == "core" and ticket.get("summary"):
                    fact = f"{ticket['status']} · {ticket['summary']}"
                    evidence.insert(0, {"project_ref": project_ref, "source_ref": ticket_id, "revision": str(ticket["revision"]),
                                        "summary": fact[:768]})
                    if ready.get("outcome") == "waiting_for_core":
                        run["last_result"] = f"{run['last_result']} · {fact}"[:768]
        if (frame.get("status") or {}).get("workflow_state") == "automation_waiting":
            frame = {**frame, "status": {**frame["status"], "reason": run.get("last_result")}}
    from . import dialogue_trial
    if focus.get("project_ref") == project_ref:
        operation = dialogue_trial.observe(plans, app, project_ref, focus.get("change_ref"), run)
        if operation:
            run["trial_operation"] = operation
            if operation["status"] in {"planned", "applying", "awaiting_permission", "awaiting_permission_projection"}:
                frame = {**frame, "actions": [a for a in frame.get("actions", ())
                         if a.get("workflow_command") not in {"start_trial", "retry_automation"}]}
    reviews = (_trial_reviews(plans, app, project_ref, candidate_id, (session or {}).get("change_set_id"))
               if focus.get("project_ref") == project_ref else [])
    run["planning"] = plans.conversation_tracks(app.application_id)
    from . import discussion_recovery
    attempt, replan = discussion_recovery.observe(plans, app, project_ref, focus.get("change_ref"))
    if attempt:
        run["prototype_attempt"] = attempt
    if replan:
        action = discussion_recovery.offered(replan, frame["generation"], (frame.get("locale_context") or {}).get("locale"),
            workflow_generation=next((a.get("workflow_generation") for a in frame.get("actions", [])
                                      if a.get("command") == "builder.prototype.edit"), None))
        frame = {**frame, "actions": [*frame.get("actions", ()), action]}
    from adaos.services.policy.invocation import current_invocation
    from .dialogue_application import observe_application
    webspace_id = (current_invocation() or {}).get("webspace_id") or "desktop"
    if hasattr(plans, "applications"):
        application, selected_evidence = observe_application(plans, app, project_ref, focus, webspace_id=webspace_id)
        run["application"] = application
        if application.get("history_publication_version"):
            # Never expose a naked version from the old scenario-only
            # publication record as the current Application edition.
            frame = {**frame, "status": {key: value for key, value in frame["status"].items()
                                         if key != "last_published_version"}}
        evidence = [*selected_evidence, *evidence]
    tools = TurnTools(turn_view(frame, projects=projects, run=run, reviews=reviews))
    return {"application_id": app.application_id, "project_id": app.legacy_project_id,
            "context_digest": tools.digest, "decision_digest": tools.decision_digest,
            "view": tools.view, "evidence": evidence[:16],
            "review_destinations": {r["review_id"]: r["url"] for r in reviews if r.get("url")}}
