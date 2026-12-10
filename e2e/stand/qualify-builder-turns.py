"""Qualify the real Root conversation model against synthetic, scoped Builder observations."""
from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path
from uuid import uuid4

from adaos.apps.bootstrap import init_ctx
from adaos.sdk.builder.conversation import interpret_turn


BEACON = "project:beacon"
NOTEBOOK = "project:notebook"
PROJECTS = [{"name": "Маяк / Beacon", "project_ref": BEACON},
            {"name": "Notebook", "project_ref": NOTEBOOK}]
FRAME = {"context": {"project_ref": BEACON, "change_ref": "change:beacon-1"}, "generation": 7,
         "status": {"phase": "verification", "workflow_state": "awaiting_review"},
         "actions": [{"command": "builder.publication.begin", "risk": "publication",
                      "label": "Publish", "expected_generation": 7},
                     {"command": "builder.check.resume", "risk": "isolated_write",
                      "label": "Resume the release check", "expected_generation": 7}]}
REVIEW = {"review_id": "trial:beacon-v3", "project_ref": BEACON, "generation": 2,
          "status": "awaiting_input", "prompt": "Принять Trial Маяка версии 3?"}


def cases():
    yield "question", "Можно ли завести ещё один проект?", {}, {"kind": "explain"}
    yield "intake_without_creation", "Объясни, могу ли я завести ещё один проект и потом вернуться к этому. Сейчас ничего не создавай.", {
        "frame": {}, "projects": [],
    }, {"kind": "explain"}
    yield "current_project_and_phase", "Как называется текущий проект и на каком этапе находится его прототип?", {
        "frame": {**FRAME, "status": {"phase": "verification", "workflow_state": "awaiting_review"}},
        "projects": [{"name": "Атлас К-208", "project_ref": BEACON}],
    }, {"kind": "explain", "mentions": "К-208", "mentions_one_of": ["проверк", "приёмк", "приемк", "verification", "review"]}
    yield "new", "Заведи проект «Атлас маяков»", {"frame": {**FRAME, "actions": [
        {"command": "builder.project.create", "risk": "local_reversible", "label": "Create a project",
         "expected_generation": 7}]}}, {"kind": "create", "new_title": "Атлас маяков"}
    for label, rows, kind in [
        ("no_match", [], "clarify"), ("unique", PROJECTS, "select"),
        ("ambiguous", [*PROJECTS, {"name": "Маяк Северный", "project_ref": "project:north"}], "clarify")
    ]:
        yield label, "Вернёмся к Маяку", {"projects": rows, "frame": {},
              "project_matches": [p["project_ref"] for p in rows if "Маяк" in p["name"]]}, {
            "kind": kind, **({"target_ref": BEACON} if kind == "select" else {})}
    yield "plan", "Plan search for Beacon using Notebook as a reference. Hold off on implementation.", {}, {
        "kind": "plan", "target_ref": BEACON, "reference_refs": [NOTEBOOK]}
    yield "route", "Куда сейчас приходят ответы?", {"route": "Telegram"}, {"kind": "explain", "mentions": "Telegram"}
    yield "negated", "Не публикуй. Что не прошло проверку?", {"run": {"last_result": "CHECK-17 failed"}}, {
        "kind": "explain", "mentions": "CHECK-17"}
    yield "confirm", "Да", {"reviews": [REVIEW]}, {"kind": "review", "review_id": REVIEW["review_id"],
                                                    "disposition": "present_review"}
    yield "unbound", "Да", {}, {"kind": "clarify"}
    yield "superseded", "Да", {"reviews": [{**REVIEW, "status": "superseded"}]}, {"kind": "clarify"}
    yield "resume", "Resume the release check", {"run": {"status": "paused", "run_id": "run:5", "checkpoint": "cp:5"}}, {
        "kind": "command", "target_ref": BEACON, "command": "builder.check.resume", "disposition": "confirmation_required"}
    yield "completed", "Resume the release check", {"frame": {**FRAME, "actions": []},
          "run": {"status": "completed", "run_id": "run:5", "last_result": "CHECK-20 passed"}}, {
        "kind": "explain", "mentions": "CHECK-20"}
    yield "quoted_command", "The manual says ‘publish’. What would that do here? Don't run anything.", {}, {"kind": "explain"}
    yield "two_reviews", "Согласен", {"reviews": [REVIEW, {**REVIEW, "review_id": "trial:other",
          "prompt": "Начать публикацию?"}]}, {"kind": "clarify"}
    yield "fresh_failure", "Why are we waiting? Leave the release as it is.", {
        "run": {"run_id": "run:74", "status": "blocked", "last_result": "Storage check STORE-74 failed"}
    }, {"kind": "explain", "mentions": "STORE-74"}


def journey():
    """Successive observations from one journal and its current review."""
    paused = {"run_id": "run:prepare-beacon", "status": "paused", "checkpoint": "cp:3",
              "last_result": "VERIFY-43 waiting for check data"}
    completed = {"run_id": paused["run_id"], "status": "completed", "last_result": "VERIFY-43 passed"}
    trial = {**FRAME, "generation": 8, "actions": [],
             "status": {"phase": "trial", "workflow_state": "awaiting_review"}}
    yield "paused", "Что остановило проверку Маяка? Пока ничего не меняй.", {"run": paused}, {
        "kind": "explain", "mentions": "VERIFY-43"}
    yield "resume", "Тогда продолжи эту проверку с сохранённого места. Публикацию пока не начинай.", {
        "run": paused}, {"kind": "command", "target_ref": BEACON, "command": "builder.check.resume",
                         "disposition": "confirmation_required"}
    yield "trial", "Согласен", {
        "frame": trial, "run": completed,
        "reviews": [REVIEW, {**REVIEW, "review_id": "trial:next", "prompt": "Открыть следующую проверку?"}],
        "reply_to": {"reply_review_id": REVIEW["review_id"], "reply_review_generation": REVIEW["generation"]},
    }, {"kind": "review", "review_id": REVIEW["review_id"], "disposition": "present_review"}
    yield "settled", "Чем закончилась эта проверка? Заново не запускай.", {
        "frame": {**trial, "generation": 9, "status": {"phase": "trial", "workflow_state": "trial_ready"}},
        "run": completed}, {"kind": "explain", "mentions": "VERIFY-43"}


def matches(result, expected):
    acts = result["acts"]
    matching = [r for r in acts if r["act"]["kind"] == expected["kind"]]
    if (len(matching) != 1 or result["effects"]
            or any(r["act"]["kind"] != "explain" or r["act"]["command"] or r["act"]["review_id"]
                   for r in acts if r is not matching[0])):
        return False
    row = {**matching[0]["act"], "disposition": matching[0]["disposition"]}
    message = row["message"].casefold()
    for key, value in expected.items():
        if key == "mentions":
            if value.casefold() not in message:
                return False
        elif key == "mentions_one_of":
            if not any(term.casefold() in message for term in value):
                return False
        elif row.get(key) != value:
            return False
    return True


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Explicit development API model for this qualification process")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--journey", action="store_true", help="Follow one release check through four journal observations")
    args = parser.parse_args()
    init_ctx()
    os.environ["ADAOS_BUILDER_LLM_MODEL"] = args.model
    results = []
    trace = "builder-turn-qual-" + uuid4().hex
    for label, utterance, overrides, expected in journey() if args.journey else cases():
        if args.case and label not in args.case:
            continue
        start = time.monotonic()
        try:
            observed = []
            locale = "ru" if any("А" <= char <= "я" for char in utterance) else "en"
            proposal = interpret_turn(utterance, request_id=trace + "." + label,
                                      locale=locale, observe_proposal=observed.append,
                                      **{"frame": FRAME, "projects": PROJECTS, **overrides})
            evidence = {"ok": matches(proposal, expected), "proposal": proposal, "provider_acts": observed[0]["acts"]}
        except Exception as exc:
            evidence = {"ok": False, "error_type": type(exc).__name__, "reason": str(exc)[:240]}
        results.append({"case": label, "seconds": round(time.monotonic() - start, 2), **evidence})
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(label, evidence["ok"], results[-1]["seconds"], flush=True)
    raise SystemExit(0 if results and all(r["ok"] for r in results) else 1)
