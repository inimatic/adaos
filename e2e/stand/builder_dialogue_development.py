"""Provider qualification against real workflow frames in a disposable local project."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory

from adaos.services.builder.workflow import BuilderWorkflowService


def seed_local_trial(workflow, state, *, successor=False):
    """Provide an isolated, validated candidate at the boundary between the executor and the reviewer."""
    from adaos.domain.application import utc_now
    from adaos.domain.artifact_release import ArtifactSourceRef
    from adaos.services.artifact_pipeline.candidates import CandidateRecord, CandidateStore, begin_trial
    from adaos.services.artifact_pipeline.trial_activation import trial_workspace_root

    project = "harbor_lab"
    change = "CH-harbor"
    serial = "94" if successor else "83"
    task = "task.harbor." + serial
    revision = ("c" if successor else "b") * 40
    source = ArtifactSourceRef("git", "qualification/harbor", revision)
    package = "sha256:" + ("6" if successor else "3") * 64
    release = "sha256:" + ("5" if successor else "2") * 64
    def record(action, **metadata):
        workflow.transition("scenario", project, action, actor="qualification.executor", metadata=metadata)
    if not successor:
        record("stabilize_prototype", confirmed=True, revision="001")
    record("automation_iteration_started" if successor else "automation_started", confirmed=True, task_id=task, change_id=change)
    record("automation_completed", task_id=task, change_id=change)
    record("checkpoint_recorded", confirmed=True, change_id=change, package_digest=package, source_revision=revision)
    record("candidate_preparation_started", confirmed=True, activity_attempt_id="trial.harbor." + serial)
    now = utc_now()
    candidate = CandidateRecord(candidate_id="harbor-trial-" + serial, project_id=project, version="0.1." + serial,
        source_ref=source, base_source_ref=source, base_release="0.1.0", base_release_digest="sha256:" + "1" * 64,
        package_digest=package, release_digest=release, change_ids=(change,), created_at=now, updated_at=now, status="validated")
    trial = begin_trial(candidate, trial_id="harbor-review-" + serial, audience="owner", data_mode="mock",
        lock_digest=package, now=now, data_ref="fixture:harbor", isolation_evidence={"status": "verified"},
        health_receipt={"status": "passed", "source": "isolated qualification fixture"})
    CandidateStore(state / "artifact_pipeline" / "candidates").save(trial)
    workspace = trial_workspace_root(state.parent / "workspace", trial.candidate_id)
    workspace.mkdir(parents=True)
    (workspace / "reviewed-version.txt").write_text(candidate.version, encoding="utf-8")
    record("candidate_prepared", candidate_id=trial.candidate_id, release_digest=release, package_digest=package)
    return trial.candidate_id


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
