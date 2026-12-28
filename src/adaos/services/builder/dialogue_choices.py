"""Present a model proposal using actions from the current Builder owner, in its original topic."""
from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import hashlib
import json

from adaos.services import conversation_interactions as interactions
from adaos.services.conversation_links import BUILDER_CHANNEL_ID, BUILDER_OWNER
from adaos.services.builder.action_contracts import builder_action_risk_policy
from adaos.services.builder.surface import (
    builder_action_label,
    builder_action_label_ref,
    builder_input_prompt,
    builder_surface_locale_context,
    builder_turn_decision,
)


INPUT_COMMANDS = {"builder.project.create", "builder.change.plan", "builder.change.extend", "builder.prototype.edit",
                  "builder.implementation.iterate", "builder.publication.place", "builder.trial.reject", "builder.clarification.answer"}


def _reference(token):
    kind, separator, identifier = token.partition(":")
    if not separator or not identifier:
        raise ValueError("A Builder action needs a qualified target")
    return {"schema": "adaos.workflow.ref.v1", "kind": kind, "id": identifier}


def _intake_menu(turn, frame):
    actions = []
    for index, row in enumerate(frame["actions"]):
        command = row["command"]
        actions.append({"action_id": f"builder:{index}:{command}", "value": command, "command": command,
                        "label": row["label"], "target_ref": _reference(row["target_ref"]), "risk": row["risk"],
                        "expected_generation": frame["generation"], "command_context_ref": _reference("view:" + turn["thread_id"]),
                        "confirmation_required": builder_action_risk_policy(row["risk"])["confirmation_required"]})
    return {"metadata": {"frame_generation": frame["generation"]}, "actions": actions, "workflow_ref": None}


def _current_menu(turn, requirements, *, clarification=False, replan=False):
    if turn["scope"] == "projectless":
        return _intake_menu(turn, turn["frame"])
    from adaos.services.builder.workflow import BuilderWorkflowService

    kind, _, identity = turn["project_ref"].partition(":")
    menu = BuilderWorkflowService.from_context().conversation_interaction(
        kind, identity, conversation_id=turn["conversation_id"], principal_id=BUILDER_OWNER,
        command_context_id=turn["thread_id"], locale=turn["locale"], persist=False, reviewed_requirements=requirements)
    if turn.get("portfolio_frame"):
        menu["actions"].extend(_intake_menu(turn, turn["portfolio_frame"])["actions"])
    if clarification:
        from . import dialogue_clarification
        record = dialogue_clarification.current(turn["project_ref"], menu["metadata"].get("change_ref"),
                                               turn.get("user_ref") or turn["actor_ref"])
        if record:
            generation = menu["metadata"]["frame_generation"]
            offer = dialogue_clarification.offered(record, generation, turn["locale"])
            action, = _intake_menu(turn, {"generation": generation, "actions": [offer]})["actions"]
            menu["actions"] = [row for row in menu["actions"] if row["command"] != "retry_automation"]
            menu["actions"].append({**action, "command": offer["workflow_command"]})
            menu["metadata"]["clarification"] = record
    if replan and turn.get("scope") == "application":
        from adaos.sdk import development_tickets
        from . import discussion_recovery

        plans = development_tickets._publisher_plans("applications.develop")
        app = plans.publisher_application(turn["application_id"])
        _, record = discussion_recovery.observe(plans, app, turn["project_ref"], menu["metadata"].get("change_ref"))
        if record:
            generation = menu["metadata"]["frame_generation"]
            offer = discussion_recovery.offered(record, generation, turn["locale"])
            action, = _intake_menu(turn, {"generation": generation, "actions": [offer]})["actions"]
            menu["actions"].append({**action, "command": offer["workflow_command"]})
            menu["metadata"]["replan"] = record
    return menu


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _presentation_label(action, command, locale):
    # Changing a label alone leaves its older semantic label in the signed
    # presentation. Every transport, not only the raw action, must state the
    # effect that the author is confirming.
    action.pop("label_message", None)
    action.update(label=builder_action_label(command, locale=locale),
                  label_ref=builder_action_label_ref(command))


def unavailable(locale, reason="unavailable"):
    return {"ok": True, "disposition": "context_changed", "message": builder_turn_decision(reason, locale),
            "proposals": [], "effects": []}


def _selected_actions(menu, proposals, actor):
    from .conversation_turn import chat_action_available
    from .dialogue import action_input_limit
    actions, inputs = [], {}
    metadata = menu["metadata"]
    for proposal in proposals:
        binding = proposal["binding"]
        if not chat_action_available(binding.get("command"), metadata.get("prototype_review"), metadata.get("phase")):
            return [], {}
        if (binding.get("expected_generation") != metadata["frame_generation"]
                or binding.get("project_ref") != metadata.get("project_ref")
                or binding.get("change_ref") != metadata.get("change_ref")
                or any(binding[k] != metadata.get(k) for k in ("prototype_revision", "prototype_review_ref", "candidate_id") if k in binding)):
            return [], {}
        target = binding.get("target_ref") or binding.get("project_ref")
        for action in menu["actions"]:
            ref = action.get("target_ref") or {}
            if (action["value"] == binding.get("command") and action["risk"] == binding.get("risk")
                    and f"{ref.get('kind')}:{ref.get('id')}" == target):
                break
        else:
            return [], {}
        if any(row["action_id"] == action["action_id"] for row in actions):
            return [], {}
        value = proposal.get("input_text")
        if value is not None:
            if (action["value"] not in INPUT_COMMANDS or not isinstance(value, str) or not value.strip()
                    or len(value) > action_input_limit(action["value"])):
                return [], {}
            inputs[action["action_id"]] = value
        actions.append({**action, "principal_scope": [actor]})
    return actions, inputs


def present(turn, result, *, transport, review_snapshot=None):
    """Revalidate the whole proposal before persisting or exposing a choice. The Router delivers it."""
    from adaos.sdk import chat

    locale = turn["locale"]
    proposals = result["proposals"]
    if (result.get("source_message_id") != turn["source_message_id"] or not 1 <= len(proposals) <= 6
            or any(not isinstance(p, Mapping) or not isinstance(p.get("binding"), Mapping) for p in proposals)):
        return unavailable(locale)
    if any(p.get("disposition") == "present_review" for p in proposals):
        if len(proposals) != 1 or not review_snapshot:
            return unavailable(locale, "changed_review")
        bound = proposals[0]["binding"]
        matches = [r for r in review_snapshot["view"]["reviews"] if r.get("status") == "awaiting_input"
                   and all(r.get(k) == bound.get(k) for k in ("review_id", "generation", "project_ref"))]
        url = (review_snapshot.get("review_destinations") or {}).get(bound.get("review_id"))
        if len(matches) != 1 or not url:
            return unavailable(locale, "changed_review")
        return {"ok": True, "message": f"{matches[0]['prompt']}\n{url}", "effects": []}
    from jsonschema import Draft202012Validator
    from .dialogue import ACTION_INPUT_LIMIT, REQUIREMENTS

    requirements = {}
    proposals = [dict(p) for p in proposals]
    for proposal in proposals:
        command = proposal["binding"].get("command")
        if command == "builder.project.create" and len(proposals) == 1 and turn.get("conversation_context"):
            history = turn["conversation_context"].get("messages") or []
            prior_author = any(m.get("role") == "user" and m.get("id") != turn["source_message_id"] for m in history)
            original = turn.get("text") or ""
            if not prior_author and 0 < len(original.strip()) <= ACTION_INPUT_LIMIT:
                # The title and the author's first brief are independent inputs to project creation.
                proposal["input_text"] = original.strip()
        if command == "builder.prototype.edit" and len(proposals) == 1 and proposal.get("input_text") is None:
            proposal["input_text"] = turn.get("text")
        items = proposal.get("requirements")
        if items is not None:
            if len(proposals) == 1 and proposal.get("input_text") is None:
                # The author already supplied the brief in this authenticated turn.
                # Show it alongside the generated checks before asking them to confirm.
                proposal["input_text"] = turn.get("text")
            if (command not in {"builder.change.plan", "builder.change.extend"} or command in requirements
                    or not isinstance(proposal.get("input_text"), str) or not proposal["input_text"].strip()
                    or not Draft202012Validator(REQUIREMENTS).is_valid(items)
                    or any(not item["title"].strip() or not all(c.strip() for c in item["acceptance_criteria"]) for item in items)):
                return unavailable(locale)
            requirements[command] = items
    needs_form = any(p["binding"].get("command") in {
        "builder.clarification.answer", "builder.clarification.resume", "builder.implementation.iterate"} for p in proposals)
    needs_replan = any(p["binding"].get("command") == "builder.change.replan" for p in proposals)
    menu = _current_menu(turn, requirements, clarification=needs_form, replan=needs_replan)
    actions, inputs = _selected_actions(menu, proposals, turn["actor_ref"])
    if not actions:
        return unavailable(locale)
    recovery = None
    if any(p["binding"].get("model_policy") == "forbid" for p in proposals):
        if len(actions) != 1 or inputs:
            return unavailable(locale)
        from .dialogue_observation import current_retained_recovery
        kind, _, identity = turn["project_ref"].partition(":")
        recovery = current_retained_recovery(kind, identity, menu["metadata"].get("change_ref"))
        binding = proposals[0]["binding"]
        if (not recovery or recovery["command"] != actions[0]["command"]
                or recovery["task_id"] != binding.get("recovery_task_id")
                or recovery["recovery_command"] != binding.get("recovery_command")):
            return unavailable(locale)
    replan = menu["metadata"].get("replan")
    if needs_replan and (not replan or len(actions) != 1):
        return unavailable(locale, "discussion_review_required")
    if "additional_requirements" in menu["metadata"]:
        additions = menu["metadata"]["additional_requirements"]
        if not additions:
            if len(actions) != 1:
                return unavailable(locale)
            return {"ok": True, "message": ("Эти условия приёмки уже записаны в текущем плане."
                      if locale == "ru" else "These acceptance checks are already in the current plan."), "effects": []}
        requirements["builder.change.extend"] = additions
    if len(actions) == 1 and actions[0]["value"] == "builder.preview.prototype":
        from .workbench import BuilderWorkbenchService

        kind, _, identity = turn["project_ref"].partition(":")
        revision = menu["metadata"].get("prototype_revision")
        if kind == "scenario" and revision:
            observed = BuilderWorkbenchService().observed_prototype_preview(turn["webspace_id"], identity, revision)
            if observed["status"] == "ready":
                label = "Открыть прототип" if locale == "ru" else "Open prototype"
                return {"ok": True, "message": f"{label} · {identity} · {revision}\n{observed['url']}", "effects": []}
            if observed["status"] in {"requested", "running", "applying", "accepted", "reconciling"}:
                message = (f"Готовится прототип {identity}, ревизия {revision}. Можно спросить о готовности здесь."
                           if locale == "ru" else f"Preparing {identity} prototype revision {revision}. Ask here when it is ready.")
                return {"ok": True, "message": message, "effects": []}
    titles = {action["action_id"]: proposal["project_title"] for action, proposal in zip(actions, proposals)
              if action["value"] == "builder.project.create" and isinstance(proposal.get("project_title"), str)
              and 1 <= len(proposal["project_title"].strip()) <= 180}
    signed_requirements = {a["action_id"]: requirements[a["value"]] for a in actions if a["value"] in requirements}
    plan_review = None
    launch = any(p.get("launch") for p in proposals)
    if result.get("discussion_plan"):
        from adaos.sdk import development_tickets
        from . import discussion
        if (len(actions) != 1 or actions[0]["value"] != "builder.change.plan" or turn["scope"] != "application"):
            return unavailable(locale, "discussion_review_required")
        try:
            plans = development_tickets._publisher_plans("applications.develop")
            plan_review = plans.review_discussion_plan(turn["application_id"], result["discussion_plan"])
        except (ValueError, OSError, RuntimeError):
            return unavailable(locale, "discussion_review_required")
        if discussion.plan_requirements(plan_review["items"]) != signed_requirements.get(actions[0]["action_id"]):
            return unavailable(locale, "discussion_review_required")
        from .ticket_iteration import execution_items

        signed_requirements[actions[0]["action_id"]] = discussion.plan_requirements(execution_items(plan_review))
    if launch and (not plan_review or len(actions) != 1 or actions[0]["value"] != "builder.change.plan"):
        return unavailable(locale, "discussion_review_required")
    for action in actions:
        if action["command"] == "retry_automation" and action["action_id"] in inputs:
            return {"ok": True, "disposition": "input_required", "effects": [], "proposals": [],
                    "message": ("Повтор продолжает уже согласованное задание. Замечания пока не добавлены и работа не запущена. "
                                "Сначала внесите проверяемые уточнения в текущий план, затем продолжите сохранённую реализацию."
                                if locale == "ru" else "Retry continues the approved task. The feedback has not been added and no work has started. "
                                "Review the technical corrections in the current plan first, then continue the retained implementation.")}
        if action["value"] == "builder.project.create" and action["action_id"] not in titles:
            return {"ok": True, "disposition": "input_required", "message": builder_input_prompt(action["value"], locale=locale),
                    "proposals": [], "effects": []}
        if (action["value"] in INPUT_COMMANDS and action["command"] != "retry_automation"
                and action["action_id"] not in inputs):
            prompt = (menu["metadata"]["clarification"]["facts"]["question"] if action["value"] == "builder.clarification.answer"
                      else builder_input_prompt(action["value"], locale=locale))
            return {"ok": True, "disposition": "input_required", "message": prompt,
                    "proposals": [], "effects": []}
    if any(a["value"] in {"builder.change.plan", "builder.change.extend"} and a["action_id"] not in signed_requirements
           and len(inputs.get(a["action_id"], "")) > 500 for a in actions):
        return {"ok": True, "disposition": "input_required", "effects": [], "proposals": [],
                "message": ("Уточните проверяемые условия приёмки для этой доработки."
                            if locale == "ru" else "Which observable conditions should this change satisfy?")}
    start_identity = None
    if any(a["command"] == "start_automation" for a in actions):
        start_identity = turn.get("technical_application_id")
        if not start_identity:
            return unavailable(locale)
    execution_budget = result.get("execution_budget")
    if execution_budget:
        from adaos.sdk import development_tickets
        plans = development_tickets._publisher_plans("applications.develop")
        change_id = (menu["metadata"].get("change_ref") or "").removeprefix("change:")
        if not start_identity or plans.conversation_execution_budget(turn["application_id"], change_id) != execution_budget:
            return unavailable(locale, "discussion_review_required")
    prompts = []
    lanes = {"prototype": "Прототип", "automation": "Реализация"} if locale == "ru" else {
        "prototype": "Prototype", "automation": "Implementation"}
    if launch:
        # This choice includes an isolated authoring effect, unlike recording
        # an ordinary reversible draft. Show its confirmation details and
        # describe the combined effect before signing the presentation.
        actions[0].update(risk="isolated_write", confirmation_required=True)
        _presentation_label(actions[0], "builder.change.plan_and_start", locale)
    for action in actions:
        if action["value"] == "builder.prototype.edit" and menu["metadata"].get("prototype_review") in {"scaffold_only", "no_revision"}:
            _presentation_label(action, "builder.prototype.create_first", locale)
        if recovery:
            _presentation_label(action, "builder.recovery.coverage" if recovery.get("failed_stage") == "checkpoint_coverage"
                                else "builder.recovery.checkpoint" if recovery["recovery_command"] == "reconcile_checkpoint"
                                else "builder.recovery.finalize", locale)
        label = action["label"]
        value = inputs.get(action["action_id"])
        details = [label]
        if action["value"] in {"builder.change.plan", "builder.change.extend"}:
            if action["command"] in {"plan_prototype_change", "extend_with_prototype_issues"}:
                details.append("Этап · Прототип" if locale == "ru" else "Stage · Prototype")
            elif action["command"] in {"plan_automation_change", "extend_with_automation_issues"}:
                details.append("Этап · Реализация" if locale == "ru" else "Stage · Implementation")
        if action["action_id"] in titles:
            details.append(f"{'Название' if locale == 'ru' else 'Title'} · {titles[action['action_id']]}")
        if action["confirmation_required"]:
            project = menu["metadata"].get("project_ref")
            name = turn.get("project_title") or next((p["name"] for p in turn.get("projects", ()) if p["project_ref"] == project), None)
            if project:
                details.append(f"{'Проект' if locale == 'ru' else 'Project'} · {name or project}")
            if action["command"] == "start_automation":
                details.append(f"{'Идентификатор приложения' if locale == 'ru' else 'Application ID'} · {start_identity}")
            target = action.get("target_ref") or {}
            if target.get("kind") == "candidate":
                details.append(f"Trial · {menu['metadata'].get('candidate_id') or target['id']}")
            elif action["value"] == "builder.prototype.approve" and menu["metadata"].get("prototype_revision"):
                details.append(f"{'Ревизия прототипа' if locale == 'ru' else 'Prototype revision'} · {menu['metadata']['prototype_revision']}")
        if action["value"] == "builder.clarification.answer":
            details.append(menu["metadata"]["clarification"]["facts"]["question"])
        if action["value"] == "builder.clarification.resume":
            details.append(f"{'Задание' if locale == 'ru' else 'Task'} · {menu['metadata']['clarification']['run_id']}")
        if recovery:
            details.append(f"{'Задание' if locale == 'ru' else 'Task'} · {recovery['task_id']}")
            details.append("Проверенный результат сохранён. Продолжение не запускает новый Codex."
                           if locale == "ru" else "The validated result is retained. No new Codex run will start.")
            if recovery.get("failed_stage") == "checkpoint_coverage":
                details.append(("Не хватает сохранённых компонентов: " if locale == "ru" else "Missing checkpoints: ")
                               + ", ".join(recovery["missing_refs"]))
                details.append("Trial ещё не запущен." if locale == "ru" else "Trial has not started yet.")
        if action["value"] == "builder.change.replan":
            details.append(f"{'Неудачная попытка' if locale == 'ru' else 'Failed attempt'} · {replan['attempt_id']}")
            if replan.get("failure_detail"):
                details.append(f"{'Результат проверки' if locale == 'ru' else 'Verification result'} · {replan['failure_detail']}")
            details.append((f"Все {replan['count']} согласованных требований и их критерии будут перенесены в план реализации. "
                            "Неудачная итерация останется в истории. Работа не запустится до утверждения нового плана."
                            if locale == "ru" else
                            f"All {replan['count']} approved requirements and checks will return to the implementation draft. "
                            "The failed iteration remains in history. Review the new plan before starting work."))
        if value is not None:
            details.append(value)
        for issue in signed_requirements.get(action["action_id"], ()):
            details.append(f"{lanes[issue['lane']]} · {issue['title']}")
            details.extend("• " + criterion for criterion in issue["acceptance_criteria"])
        if plan_review:
            details.append("Линия · Разработка" if locale == "ru" else "Track · Development")
            if plan_review.get("ticket_items"):
                details.append("Dev tickets · " + ", ".join(ticket["item_ref"] for ticket in plan_review["ticket_items"]))
            budget = plan_review["max_tokens"]
            details.append((f"Бюджет реализации: {budget:,} токенов (новые + выходные)" if locale == "ru"
                            else f"Implementation budget: {budget:,} fresh + output tokens") if budget else
                           ("Бюджет · действующий профиль Builder; отдельного лимита итерации нет" if locale == "ru"
                            else "Budget · configured Builder profile; no separate iteration cap"))
            if plan_review["other_draft_tickets"]:
                details.append((f"Других тикетов в черновике: {plan_review['other_draft_tickets']}. Они останутся в плане."
                    if locale == "ru" else f"Other draft tickets retained separately: {plan_review['other_draft_tickets']}"))
            if launch:
                details.append("После подтверждения будет запущен первый этап; приёмка результата остаётся отдельным решением."
                               if locale == "ru" else "Confirmation starts the first stage; result acceptance remains separate.")
        prompts.append("\n".join(details))
    if len("\n\n".join(prompts)) > 8000:
        return {"ok": True, "disposition": "input_required", "effects": [], "proposals": [],
                "message": ("Разделите доработку на несколько решений, чтобы можно было проверить все условия."
                            if locale == "ru" else "Split this change into smaller decisions to review every condition.")}
    identity = _digest([BUILDER_OWNER, turn["webspace_id"], turn["conversation_id"], turn["thread_id"],
                        turn["actor_ref"], turn["source_message_id"]])
    if launch:
        actions[0]["value"] = "builder.change.plan_and_start"
    signature = _digest([menu["metadata"]["frame_generation"], actions, inputs, *([titles] if titles else []),
                         *([signed_requirements] if signed_requirements else []), *([start_identity] if start_identity else []),
                         *([plan_review] if plan_review else []), *([execution_budget] if execution_budget else []),
                         *([replan] if replan else []), *([recovery] if recovery else [])])
    ws = turn["webspace_id"]
    decision = {key: menu["metadata"].get(key) for key in
                ("project_ref", "change_ref", "candidate_id", "prototype_revision", "prototype_review_ref", "frame_generation", "workflow_type")}
    if start_identity:
        decision["confirmed_technical_application_id"] = start_identity
    decision.update(source_message_id=turn["source_message_id"], source_webspace_id=ws,
                    thread_id=turn["thread_id"], scope=turn["scope"], focus_ref=turn.get("focus_ref") or turn["actor_ref"],
                    user_ref=turn.get("user_ref") or turn["actor_ref"],
                    principal_route=turn.get("principal_route"), proposal_inputs=inputs, proposal_titles=titles,
                    proposal_requirements=signed_requirements)
    if plan_review:
        decision.update(discussion_plan=plan_review, application_id=turn["application_id"])
    if replan:
        decision["replan"] = replan
    if recovery:
        decision["retained_recovery"] = recovery
    if execution_budget:
        decision["execution_budget"] = execution_budget
    record = interactions.create_interaction(
        interaction_id="interaction.builder." + identity[:40], owner=BUILDER_OWNER, conversation_id=turn["conversation_id"],
        thread_id=turn["thread_id"], prompt="\n\n".join(prompts), locale_context=builder_surface_locale_context(locale),
        workflow_ref=menu.get("workflow_ref"), actions=actions, optional_capabilities=("buttons",),
        input_spec={"kind": "choice", "choices": [{"value": a["value"], "label": a["label"], "description": None}
                                                 for a in actions]},
        metadata={**decision, "decision_context": decision, "domain": "builder", "interaction_role": "action_menu",
                  "dialog_channel_id": BUILDER_CHANNEL_ID, "execution_webspace_id": ws, "reply_webspace_id": ws,
                  "proposal_digest": signature})
    if (record["metadata"].get("proposal_digest") != signature or record["status"] not in {"created", "awaiting_input"}
            or datetime.fromisoformat(record["expires_at"]) <= datetime.now(timezone.utc)):
        return unavailable(locale)
    prepared = chat.prepare_presentation(record, conversation_id=turn["conversation_id"], owner=BUILDER_OWNER,
                                         channel_id=BUILDER_CHANNEL_ID, route_id=transport,
                                         request_id=turn["source_message_id"], meta={"locale": locale, "io_type": transport})
    return {"ok": True, "response_envelope": prepared["response_envelope"], "effects": []}
