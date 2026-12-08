"""Expose the automation owner's current question and its separate continuation in project chat."""
from __future__ import annotations

import hashlib
import json

from .automation import BuilderAutomationService
from .clarification import BuilderClarificationService


ANSWER = "builder.clarification.answer"
RESUME = "builder.clarification.resume"


def current(project_ref, change_ref, user_ref, *, automation=None, session=None):
    kind, _, identity = project_ref.partition(":")
    if not identity or not change_ref or not user_ref:
        return None
    automation = automation or BuilderAutomationService.from_context()
    session = session if session is not None else automation.get_session(kind, identity)
    if (not session or (session.get("last_failure") or {}).get("failure_class") != "user_input_required"
            or change_ref != "change:" + str(session.get("canonical_change_id") or session.get("change_set_id") or "")):
        return None
    form = BuilderClarificationService(automation.state_dir).observe(session, user_ref)
    if not form:
        return None
    questions = form["questions"]
    question = next((q for q in questions if not q["answer"]), None)
    if not question and not form["can_resume"]:
        return None
    question_id = question["id"] if question else None
    identity = [form["interaction_id"], form["generation"], form["response_id"], question_id]
    target = "clarification:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest()
    facts = {"total": len(questions), "answered": sum(bool(q["answer"]) for q in questions),
             "can_resume": form["can_resume"]}
    if question:
        facts.update(question=question["question"], reason=question["reason"], options=question["options"])
    return {"target_ref": target, "operation": ANSWER if question else RESUME, "question_id": question_id,
            "interaction_id": form["interaction_id"], "generation": form["generation"],
            "run_id": form["binding"]["run_id"], "facts": facts}


def offered(record, frame_generation, locale):
    answering = record["operation"] == ANSWER
    if locale == "ru":
        label = "Сохранить ответ" if answering else "Продолжить работу с сохранёнными ответами"
    else:
        label = "Save answer" if answering else "Continue work with the saved answers"
    return {"command": record["operation"], "label": label, "target_ref": record["target_ref"],
            "risk": "local_reversible" if answering else "isolated_write", "expected_generation": frame_generation,
            "workflow_command": "answer_clarification" if answering else "resume_clarification"}


def execute(choice):
    service = BuilderAutomationService.from_context()
    record = current(choice["project_ref"], choice["change_ref"], choice["user_ref"], automation=service)
    target = choice["target_ref"]
    if (not record or record["operation"] != choice["operation"]
            or record["target_ref"] != f"{target['kind']}:{target['id']}"):
        return {"status": "rejected", "reason_code": "clarification_changed"}
    kind, _, identity = choice["project_ref"].partition(":")
    scope = {"object_type": kind, "object_id": identity, "interaction_id": record["interaction_id"],
             "expected_generation": record["generation"]}
    if choice["operation"] == ANSWER:
        text = choice.get("input_text")
        if not isinstance(text, str) or not text.strip():
            return {"status": "input_required", "reason_code": "clarification_answer_required",
                    "message": record["facts"]["question"]}
        result = service.answer_clarification(**scope, answers={record["question_id"]: text},
                                              idempotency_key=choice["response_id"])
        ref = (result.get("clarification") or {}).get("response_id")
        if ref:
            return {"status": "succeeded", "receipt_ref": ref}
    else:
        result = service.resume_clarification(**scope, confirmed=True)
        task = (result.get("session") or {}).get("current_task_id")
        if task and task != record["run_id"]:
            return {"status": "dispatched", "attempt_id": task}
    return {"status": "outcome_unknown", "reason_code": "inspect_clarification_receipt"}
