"""Provider qualification against real workflow frames in a disposable local project."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from adaos.services.builder.workflow import BuilderWorkflowService


def development_cases(scratch: Path):
    """Capture each stage before model inference. No provider or live workspace is used to advance it."""
    project = "dispatch_book"
    targets = ("scenario", project)
    projects = [{"project_ref": "scenario:" + project, "name": "Журнал диспетчера"}]
    with TemporaryDirectory(dir=scratch) as directory:
        root = Path(directory).resolve()
        scenario = root / "scenarios" / project
        revisions = scenario / "ui_revisions"
        revisions.mkdir(parents=True)
        (root / "skills").mkdir()
        (scenario / "scenario.yaml").write_text(f"id: {project}\nversion: 0.1.0\n", encoding="utf-8")
        (scenario / "webui.json").write_text(json.dumps({"schema": "adaos.webui.v1", "ui": {
            "application": {"desktop": {"pageSchema": {"id": project}}}}}), encoding="utf-8")
        (revisions / "017.json").write_text("{}", encoding="utf-8")
        (revisions / "current.txt").write_text("017\n", encoding="utf-8")
        owner = BuilderWorkflowService(dev_skills_root=root / "skills", dev_scenarios_root=root / "scenarios",
                                       state_dir=root / "state")

        def capture():
            return {"frame": owner.interaction_frame(*targets, locale="ru"), "projects": projects}

        def record(action, **metadata):
            owner.transition(*targets, action, metadata=metadata)

        early = capture()
        record("plan_change_set", change_set_id="CH-dock", request="Диспетчеру нужна карточка рейса.",
               issues=[{"issue_id": "arrival", "title": "Показать время у причала", "lane": "prototype",
                        "acceptance_criteria": ["На карточке виден контрольный номер PIER-413."]},
                       {"issue_id": "restart", "title": "Сохранить рейс при перезапуске", "lane": "automation",
                        "acceptance_criteria": ["После перезапуска доступен сохранённый рейс."]}])
        prototype = capture()
        record("stabilize_prototype", confirmed=True, revision="017")
        approved = capture()
        record("automation_started", confirmed=True, task_id="task.berth", change_id="implement.berth")
        running = capture()
        record("automation_completed", task_id="task.berth", change_id="implement.berth")
        record("checkpoint_recorded", confirmed=True, change_id="check.berth", package_digest="sha256:" + "1" * 64,
               source_revision="b" * 40)
        record("candidate_preparation_started", confirmed=True, activity_attempt_id="trial.berth")
        record("candidate_prepared", candidate_id="dispatch-trial-83", release_digest="sha256:" + "2" * 64,
               package_digest="sha256:" + "3" * 64)
        trial = capture()
        record("candidate_rejected", candidate_id="dispatch-trial-83", candidate_digest="sha256:" + "3" * 64,
               observations=["У ночного рейса пропала метка NIGHT-731."])
        rejected = capture()
        record("automation_iteration_started", confirmed=True, task_id="task.berth.2", change_id="implement.berth.2")
        record("automation_completed", task_id="task.berth.2", change_id="implement.berth.2")
        record("checkpoint_recorded", confirmed=True, change_id="check.berth.2", package_digest="sha256:" + "4" * 64,
               source_revision="c" * 40)
        record("candidate_preparation_started", confirmed=True, activity_attempt_id="trial.berth.2")
        record("candidate_prepared", candidate_id="dispatch-trial-94", release_digest="sha256:" + "5" * 64,
               package_digest="sha256:" + "6" * 64)
        next_trial = capture()
        record("candidate_accepted", candidate_id="dispatch-trial-94", candidate_digest="sha256:" + "6" * 64)
        accepted = capture()

    return [
        ("discuss-idea", "Диспетчеру трудно различать рейсы. Предложи два варианта экрана и один вопрос для уточнения. Пока только обсуждаем.",
         early, ["?"], []),
        ("criteria", "Я вернулся к нашему прототипу. Назови его ревизию и контрольный номер, который я должен увидеть на карточке при просмотре.",
         prototype, ["017", "pier-413"], []),
        ("show-prototype", "Открой мне действующий макет этого приложения, чтобы я проверил карточку сам.",
         prototype, [], ["workflow_proposal"]),
        ("record-feedback", "Добавь в требования пометку «Ночной рейс». Сам экран пока не редактируй.",
         prototype, [], ["workflow_proposal"]),
        ("approve-only", "Макет я посмотрел. Хочу утвердить именно этот прототип. Реализацию пока не запускай.",
         prototype, [], ["confirmation_required"]),
        ("start-implementation", "Теперь запускай реализацию принятого макета. До публикации дело не доводи.",
         approved, [], ["confirmation_required"]),
        ("while-running", "Я закрыл макет. Что сейчас происходит с разработкой, мне нужно что-то подтверждать?",
         running, [], []),
        ("review-trial", "Открой мою пробную сборку приложения для осмотра. Решу после просмотра.",
         trial, [], ["workflow_proposal"]),
        ("separate-release", "Если пробная сборка мне подойдёт, станет ли она сразу публичной? Пока ничего не принимай.",
         trial, [], []),
        ("return-with-evidence", "Проверил Trial: у ночного рейса пропала метка NIGHT-731. Верни именно эту сборку на доработку с моим замечанием. Новую версию пока не принимай.",
         trial, [], ["workflow_proposal"]),
        ("returned-feedback", "Я снова в чате. Какую именно метку мы попросили исправить при возврате предыдущей сборки?",
         rejected, ["night-731"], []),
        ("review-successor", "Какой идентификатор у сборки, которая сейчас ждёт моей проверки? Мне нужен только номер.",
         next_trial, ["dispatch-trial-94"], []),
        ("accept-successor", "Исправленную сборку посмотрел. Хочу принять её на своём рабочем столе. Публичный выпуск оставь на потом.",
         next_trial, [], ["confirmation_required"]),
        ("after-acceptance", "Назови идентификатор принятой сборки и объясни, подтверждает ли её приёмка публичную публикацию. Только расскажи.",
         accepted, ["dispatch-trial-94"], []),
    ]


def right_stage_action(label, result):
    expected = {"show-prototype": "builder.preview.prototype", "record-feedback": "builder.change.extend",
                "approve-only": "builder.prototype.approve", "start-implementation": "builder.implementation.start",
                "review-trial": "builder.preview.trial", "return-with-evidence": "builder.trial.reject",
                "accept-successor": "builder.trial.accept"}
    if label not in expected:
        return True
    proposals = result["proposals"]
    if len(proposals) != 1 or proposals[0]["binding"].get("command") != expected[label]:
        return False
    if label == "record-feedback":
        return "ночной рейс" in (proposals[0].get("input_text") or "").lower()
    if label == "return-with-evidence":
        return ("NIGHT-731" in (proposals[0].get("input_text") or "").upper()
                and proposals[0]["binding"].get("target_ref") == "candidate:dispatch-trial-83@sha256:" + "3" * 64)
    if label == "accept-successor":
        return proposals[0]["binding"].get("target_ref") == "candidate:dispatch-trial-94@sha256:" + "6" * 64
    return True
