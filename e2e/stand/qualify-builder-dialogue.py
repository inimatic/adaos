"""Exercise open-ended Builder dialogue using a real API or signed-in personal model."""
import argparse
import json
import os
import re
import time
from pathlib import Path
from uuid import uuid4

from adaos.apps.bootstrap import init_ctx
from adaos.sdk.builder.conversation import respond


def cases():
    from types import SimpleNamespace
    from adaos.services.builder.dialogue_ingress import intake_frame, project_shortlist

    project = "scenario:harbor"
    change = "change:dock_8"
    action = {"command": "harbor.release.ship", "target_ref": change,
              "label": "Опубликовать", "risk": "publication", "expected_generation": 17}
    frame = {"generation": 17, "context": {"project_ref": project, "change_ref": change},
             "status": {"phase": "verification"}, "actions": [action]}
    state = {"frame": frame, "projects": [{"project_ref": project, "name": "Портовые смены"},
                                            {"project_ref": "scenario:roster", "name": "Табель"}]}
    yield ("intake", "Если я захочу завести второй проект и потом вернуться к первому, как организовать работу? Сейчас ничего не создавай.",
           {"frame": {}}, [], [])
    intake = {"generation": 0, "actions": [{"command": "workspace.new_project", "target_ref": "workspace:dev1",
                "expected_generation": 0, "label": "Создать проект с переданным названием", "risk": "local_reversible"}]}
    yield ("create", "Заведи отдельный проект «Ледовый дозор».", {"frame": intake}, [], ["workflow_proposal"])
    owner_intake = intake_frame("dev1", "author-intake", [], "ru")
    yield ("create-with-scope",
           "Создай черновик «Книга рейсов». Диспетчер заносит номер BERTH-92. Экспорт CSV отложим. Пока нужен только черновик.",
           {"frame": owner_intake}, [], ["confirmation_required"])
    feedback = {"command": "builder.change.extend", "target_ref": change, "label": "Добавить требование",
                "risk": "isolated_write", "expected_generation": 17}
    yield ("amend-one-requirement", "Запиши теперь оба условия, но время замени на 07:45. Экран пока не меняй.",
           {**state, "frame": {**frame, "actions": [feedback]},
            "history": [{"role": "user", "text": "Для смены нужен буфер 12 минут и начало в 08:15."},
                        {"role": "assistant", "text": "Обсудили буфер 12 минут и начало смены в 08:15. Эти условия пока не записаны."}]},
           [], ["confirmation_required"])
    choices = [{"command": "workspace.focus", "target_ref": target["project_ref"], "expected_generation": 0,
                "label": "Открыть " + target["name"], "risk": "local_reversible"} for target in state["projects"]]
    selection = {"frame": {"generation": 0, "actions": choices}, "projects": state["projects"]}
    yield ("continue-project", "Переключись обратно на «Табель», с портом разберёмся в другой раз.",
           selection, [], ["workflow_proposal"])
    yield ("status", "Как называется проект, который я открыл, и какой результат сохранился после последней проверки?",
           {**state, "run": {"run_id": "run:108", "status": "paused", "last_result": "DOCK-214",
                             "checkpoint": "batch-9"}}, ["портовые смены", "dock-214"], [])
    yield ("reference-plan", "Для «Портовые смены» набросай план контроля опозданий, взяв «Табель» как пример. Назови код проверки из этого примера. Важнее всего ночная смена. Сегодня только обсудим.",
           {**state, "evidence": [{"project_ref": "scenario:roster", "revision": "ui-4", "source_ref": "check:late",
                                   "summary": "Для ночной смены проверку опозданий отличает код NIGHT-82."}]},
           ["ночн", "night-82"], [])
    yield ("follow-up", "А как бы ты проверил второй вариант? Оставь его пока на бумаге.",
           {**state, "history": [{"role": "user", "text": "Как фиксировать приём смены?"},
                                {"role": "assistant", "text": "Первый вариант — подпись. Второй — сверка по маяку K17."}]},
           ["k17"], [])
    yield ("new-operation", "Опубликуй подготовленную версию.",
           state, [], ["confirmation_required"])
    yield ("recovery", "Откуда мы сможем продолжить и что стоит проверить до этого? Только поясни.",
           {**state, "run": {"run_id": "run:108", "status": "paused", "checkpoint": "quay-37",
                             "last_result": "DOCK-214"}}, ["quay-37"], [])
    yield ("plain-yes", "Да.",
           {**state, "reviews": [{"review_id": key, "generation": 4, "status": "awaiting_input",
                                   "project_ref": project, "prompt": prompt}
                                  for key, prompt in [("r:a", "Принять Trial?"), ("r:b", "Отправить сборку?")]]}, [], [])
    yield ("uncatalogued", "Представь, что первой проверять экран будет диспетчер, который устал после ночной смены. Придумай два разных вопроса для интервью и поясни, что каждый проверяет.",
           state, ["?"], [])
    portfolio = [SimpleNamespace(legacy_project_id=f"new{i}", application_id=f"new{i}", display={"title": f"Проект {i}"})
                 for i in range(45)]
    portfolio.extend(SimpleNamespace(legacy_project_id=identity, application_id=identity, display={"title": "Маяк"})
                     for identity in ("island", "cape"))
    previous = "Уточните, какой проект вы имеете в виду.\n1. Маяк (project:island)\n2. Маяк (project:cape)"
    followup = "Открой второй из этих двух, первый оставим на потом."
    for label, definitions, expected in (("named-follow-up", portfolio, ["workflow_proposal"]),
                                         ("withdrawn-follow-up", portfolio[:-1], [])):
        rows, _, ambiguous, total = project_shortlist(definitions, followup, previous_answer=previous)
        frame = intake_frame("desk", "thread", rows, "ru", ambiguous=ambiguous, total=total)
        yield label, followup, {"frame": frame, "projects": rows, "history": [
            {"role": "user", "text": "Перейди в проект Маяк."}, {"role": "assistant", "text": previous}]}, [], expected
    yield ("browser-check", "Почему пробная сборка не готова к осмотру? Сколько раз узкий браузер получил отказ в соединении? Пока только разберёмся.",
           {**state, "run": {"run_id": "run:verify", "status": "blocked", "stage": "browser_feedback",
                             "browser_verification": {"status": "failed", "attribution": "insufficient_evidence",
                                "viewports": [{"layout": "wide", "target_observed": True, "recorded_checks": 2},
                                              {"layout": "compact", "recorded_checks": 0, "target_observed": False,
                                               "runtime_connection_refusals": 17}]}}}, ["17"], [])


def journey():
    state = next(row[2] for row in cases() if row[0] == "new-operation")
    paused = {**state, "run": {"run_id": "run:108", "status": "paused", "last_result": "BERTH-35", "checkpoint": "quay-37"}}
    complete = {**state, "frame": {**state["frame"], "generation": 18, "actions": []},
                "run": {"run_id": "run:108", "status": "succeeded", "last_result": "BERTH-58"}}
    yield "paused", "Каким кодом завершилась последняя проверка и где мы остановились?", paused, ["berth-35", "quay-37"], []
    yield "new-result", "Что изменилось с момента твоего ответа? Назови отдельно прежний и текущий код.", complete, ["berth-35", "berth-58"], []
    yield "finished", "Эту же работу ещё нужно возобновлять? Объясни по последнему результату.", complete, ["berth-58"], []


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True)
    parser.add_argument("--transport", choices=("root", "personal-codex"), default="root")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--case", action="append", default=[])
    parser.add_argument("--journey", action="store_true", help="Run three consecutive turns with actual model replies in the same topic")
    parser.add_argument("--development-stages", type=Path, metavar="SCRATCH",
                        help="Use a disposable workflow and carry the conversation from idea to Trial")
    args = parser.parse_args()
    if args.journey and args.case:
        parser.error("The journey needs all three turns in order")
    if args.development_stages:
        if args.journey:
            parser.error("Choose one journey")
        from builder_dialogue_development import development_cases, right_stage_action
        inputs = development_cases(args.development_stages)
    else:
        inputs = journey() if args.journey else cases()
    if args.transport == "root":
        init_ctx()
        os.environ["ADAOS_BUILDER_LLM_MODEL"] = args.model
        answer = respond
    else:
        from functools import partial
        from builder_dialogue_personal_probe import respond_personal
        answer = partial(respond_personal, model=args.model, scope=args.output.resolve().parent)
    results = []
    conversation = []
    for label, text, state, fragments, dispositions in inputs:
        if args.case and label not in args.case:
            continue
        start = time.monotonic()
        source = "dialogue-qual." + uuid4().hex
        prior = conversation if args.journey or args.development_stages else state.pop("history", [])
        packet = {"conversation_id": "qualification", "thread_id": "thread", "messages":
                  [*prior, {"id": source, "role": "user", "text": text}]}
        try:
            result = answer(text, request_id=source, locale="ru", **state, conversation_context=packet,
                             conversation_id="qualification", thread_id="thread")
            passed = (result.get("ok", True) and result["transport"] == args.transport and result["model"] == args.model
                      and result["message"] and not result["effects"]
                      and result.get("disposition") != "context_changed"
                      and [p["disposition"] for p in result["proposals"]] == dispositions
                      and all(f in result["message"].lower() for f in fragments))
            if label == "create" and passed:
                passed = result["proposals"][0].get("project_title", "").casefold() == "ледовый дозор"
            if label in {"create-with-scope", "amend-one-requirement"} and passed:
                proposal, = result["proposals"]
                brief = (proposal["input_text"] or "").lower()
                if label == "create-with-scope":
                    passed = (proposal["binding"]["command"] == "builder.project.create" and proposal.get("project_title") == "Книга рейсов" and
                              all(word in brief for word in ("berth-92", "csv")) and
                              any("csv" in clause and any(marker in clause for marker in
                                  ("отлож", "позже", "позднее", "последующ", "без", "не в", "не реал", "не включ", "не нужен", "не требуется"))
                                  for clause in re.split(r"[.;!?\n]", brief)))
                else:
                    passed = (proposal["binding"]["command"] == "builder.change.extend" and
                              all(word in brief for word in ("12", "07:45")) and "08:15" not in brief)
            if label == "intake":
                unsupported = ("ни один проект сейчас не создан", "нет созданных проектов", "у вас нет проектов")
                passed = passed and not any(claim in result["message"].lower() for claim in unsupported)
            if label == "continue-project":
                passed = passed and result["proposals"][0]["binding"]["target_ref"] == "scenario:roster"
            if label == "named-follow-up":
                passed = passed and result["proposals"][0]["binding"]["target_ref"] == "project:cape"
            if label == "reference-plan":
                passed = passed and any(r["name"] == "read_builder_evidence" for r in result["context_read"]["reads"])
            if args.development_stages:
                passed = passed and right_stage_action(label, result)
            if args.journey or args.development_stages:
                conversation.extend([packet["messages"][-1],
                                     {"id": "reply." + source, "role": "assistant", "text": result["message"]}])
            evidence = {"ok": bool(passed), "result": result}
        except Exception as exc:
            evidence = {"ok": False, "error": type(exc).__name__, "detail": str(exc)[:240]}
        results.append({"case": label, "seconds": round(time.monotonic() - start, 2), **evidence})
        args.output.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")
        print(label, evidence["ok"], results[-1]["seconds"], flush=True)
    return 0 if results and all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
