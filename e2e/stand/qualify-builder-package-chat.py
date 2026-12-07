"""Verify ordinary packaged Builder chat, signed delivery, owner effects and the next turn."""
from __future__ import annotations

import argparse
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
from tempfile import mkdtemp
from unittest.mock import patch
from uuid import uuid4


def infer_root_file(source: Path, destination: Path):
    from adaos.apps.bootstrap import init_ctx
    from adaos.sdk.builder.conversation import _root_dialogue
    from adaos.services.builder.dialogue import DialogueTools

    packet = json.loads(source.read_text(encoding="utf-8"))
    init_ctx()
    answer, observation = _root_dialogue([{"role": "user", "content": packet["text"]}], model=packet["model"],
        tools=DialogueTools(packet["view"], packet["history"], packet["evidence"]), request_id=packet["request_id"],
        cancelled=None, spend_scope=None, spend_run_id=None)
    destination.write_text(json.dumps({"answer": answer, "reads": observation["reads"]}), encoding="utf-8")


def qualify(args, work, report):
    from adaos.apps.bootstrap import init_ctx
    from adaos.domain.personalization_access import ScopeRef, SubjectRef
    from adaos.sdk import development_tickets
    from adaos.sdk.builder import applications, conversation
    from adaos.sdk.io.context import io_meta
    from adaos.services import conversation_interactions, conversation_links, conversation_store
    from adaos.services.agent_context import get_ctx
    from adaos.services.builder.dialogue_ingress import route_thread
    from adaos.services.conversation_response import _tool_result_response
    from adaos.services.policy.caller import verified_caller
    from adaos.services.policy.invocation import dialog_source_message_id, verified_invocation
    from adaos.services.router.service import _rehydrate_durable_interaction_event
    from adaos.services.runtime_paths import current_authority_state_dir

    init_ctx()
    ctx = get_ctx()
    if not all(Path(p).resolve().is_relative_to(work) for p in (current_authority_state_dir(), ctx.paths.state_dir(),
               ctx.paths.dev_skills_dir(), ctx.paths.dev_scenarios_dir(), ctx.paths.workspace_dir())):
        raise RuntimeError("The qualification publisher requires its own state, DEV and Workspace")
    ctx.settings = replace(ctx.settings, owner_id="builder-qualification-author")
    author = SubjectRef("user", ctx.settings.owner_id)
    owner = ScopeRef("skill", "builder_skill")
    package = args.package.resolve()
    ctx.skill_ctx.set("builder_skill", package)
    sys.path.insert(0, str(package))
    spec = importlib.util.spec_from_file_location("builder_qualification_package", package / "handlers/main.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    ws, cid = "desktop", "qualification." + uuid4().hex
    base = {"conversation_id": cid, "webspace_id": ws, "owner": conversation_links.BUILDER_OWNER}
    meta = {"webspace_id": ws, "io_type": "web", "locale": "ru", "conversation_id": cid}
    conversation_store.upsert_conversation(**base)

    def projects():
        return {"project:" + app.legacy_project_id: app.display.get("title") for app in
                development_tickets._publisher_plans("applications.develop").publisher_applications()}

    title = "Ледовый дозор"
    requested_topic = None
    stage_command = {"record-requirement": "builder.change.extend", "prototype-verdict": "builder.prototype.approve"}.get(args.case)
    goals = {"development": "Проверить ночной причал DOCK-27", "maintenance": "Восстановить связь STABLE-85"}
    if args.case in {"select", "planning"} or stage_command:
        with verified_caller(author, owner):
            app = applications.create_application("harbor_lab", title=title, summary="Локальный проверочный проект",
                    actor_ref=author.ref(), subnet_ref=applications.publisher_context()["publisher_ref"],
                    capability="applications.develop", expected_revision=0, idempotency_key="qualified-seed")
            assert app["decision_receipt"]["selected_project_ref"] == "project:harbor_lab"
            if args.case == "planning" or stage_command:
                from adaos.services.builder.dialogue_decisions import owned_project_topic
                plans = development_tickets._publisher_plans("applications.develop")
                definition, = plans.publisher_applications()
                requested_topic = owned_project_topic("project:harbor_lab", author.ref())
            if args.case == "planning":
                for track, goal in goals.items():
                    plans.command(definition.application_id, track, action="configure", expected_revision=0,
                                  idempotency_key="seed-" + track, actor=author.ref(),
                                  data={"goal": goal, "max_tokens": 40000})
            if stage_command:
                from adaos.services.builder.workflow import BuilderWorkflowService
                workflow = BuilderWorkflowService.from_context()
                workflow.transition("scenario", "harbor_lab", "plan_change_set", actor=author.ref(),
                    metadata={"change_set_id": "CH-harbor", "request": "Показать карточку рейса",
                              "issues": [{"issue_id": "voyage", "title": "Карточка рейса", "lane": "prototype",
                                          "acceptance_criteria": ["Виден рейс"]}]})
    with verified_caller(author, owner):
        baseline = projects()
    turns = report["turns"]

    def infer(messages, *, tools, **kwargs):
        question = messages[0]["content"]
        if args.provider == "root":
            # Only synthetic MCP facts cross into the authenticated model transport. Its
            # Windows process retains its normal profile while the package stays isolated.
            source, response = work / "root-turn.json", work / "root-answer.json"
            source.write_text(json.dumps({"text": question, "model": args.model, "view": tools.view,
                "evidence": tools.evidence, "history": tools.history, "request_id": kwargs["request_id"]}), encoding="utf-8")
            subprocess.run([sys.executable, "-B", "-X", "utf8", __file__, "--root-infer", str(source), str(response)],
                           env=args.transport_environment, capture_output=True, check=True, timeout=220)
            inferred = json.loads(response.read_text(encoding="utf-8"))
            output, reads = inferred["answer"], inferred["reads"]
        elif args.provider == "personal-codex":
            from builder_dialogue_personal_probe import infer_personal
            output, reads = infer_personal(question, tools=tools, model=args.model, scope=work)
        else:
            sections = ["project", "process", "actions", "history"]
            if args.case == "planning":
                sections.append("planning")
            observed = tools.execute("read_builder_context", {"sections": sections})
            reads = [{"name": "read_builder_context", "sections": sections}]
            proposals = []
            if len(turns) == 1 and stage_command:
                action = next(row for row in tools.view["actions"] if row["command"] == stage_command)
                proposals.append({"operation": stage_command, "target_ref": action["target_ref"],
                    "generation": action["expected_generation"], "review_id": None, "project_title": None,
                    "input_text": question if args.case == "record-requirement" else None})
            if len(turns) == 1 and args.case in {"create", "select", "awaiting-handler"}:
                operation = "select" if args.case == "select" else "create"
                action = next(row for row in tools.view["actions"] if row["command"] == "builder.project." + operation)
                proposals.append({"operation": action["command"], "target_ref": action["target_ref"],
                                  "generation": action["expected_generation"], "review_id": None,
                                  "input_text": question if operation == "create" else None,
                                  "project_title": title if operation == "create" else None})
            reply = (" · ".join(t["draft_goal"] for t in observed["planning"]["tracks"])
                     if args.case == "planning" else "Мы можем обсудить проект здесь.")
            output = json.dumps({"reply": reply, "proposals": proposals}, ensure_ascii=False)
        turns[-1].update(reads=reads, observed_project=tools.view["project"].get("project_ref"),
                         observed_actions=tools.view["process"].get("recent_actions", []))
        return output, {"reads": reads}

    def ask(text):
        request = uuid4().hex
        with verified_caller(author, owner), verified_invocation(request_id=request, idempotency_key=request, webspace_id=ws,
                conversation_actor_id=author.ref()), io_meta(meta):
            topic = route_thread(ws, cid, requested_topic, meta)
            source = dialog_source_message_id(ws)
            conversation_store.append_message(**base, thread_id=topic, channel_id="builder", role="user", text=text,
                                              payload={"id": source})
            turns.append({"topic": topic, "source_message_id": source, "question": text})
            result = module.chat(text=text, webspace_id=ws)
            envelope = _tool_result_response(result) or {}
            visible = result.get("message") or "\n".join(str(part.get("text") or "") for part in envelope.get("content") or [])
            turns[-1].update(message=visible[:1000],
                             choices=[a["value"] for a in envelope.get("actions") or []])
            assert "reads" in turns[-1], "The ordinary package entry bypassed the selected model"
            if visible:
                conversation_store.append_message(**base, thread_id=topic, channel_id="builder", role="assistant",
                                                  text=visible, payload={"id": "reply." + source})
            return envelope

    with patch.object(conversation, "_root_dialogue", infer), patch.object(
            conversation, "_dialog_model", lambda project: (args.model, {}, "qualification_transport")):
        question = {"create": "Создай только черновик «Ледовый дозор». Для диспетчера нужен номер BERTH-92; экспорт CSV отложим.",
                    "select": "Вернёмся к существующему проекту «Ледовый дозор».",
                    "planning": "Какие разные задачи мы поставили для основной разработки и поддержки Stable? "
                                "Назови цели и скажи, отправлена ли хоть одна в работу. Только расскажи.",
                    "record-requirement": "Добавь в текущую доработку одно требование: на карточке рейса видно номер PIER-731. "
                                          "Пока ничего не запускай.",
                    "prototype-verdict": "Я проверил показанную карточку рейса. Хочу утвердить только эту ревизию прототипа. "
                                         "Разработку пока не запускай.",
                    "explain": "Как обсудить здесь идею приложения, а потом проверить его самому? Пока только расскажи."}[
                        "create" if args.case == "awaiting-handler" else args.case]
        envelope = ask(question)
        with verified_caller(author, owner):
            assert projects() == baseline, "The model turn changed the publisher before its confirmation"
            if args.case == "planning":
                assert turns[0]["topic"] == requested_topic and not turns[0]["choices"]
                assert all(code in turns[0]["message"] for code in ("DOCK-27", "STABLE-85"))
                assert any("planning" in read.get("sections", []) for read in turns[0]["reads"])
                assert all(row["revision"] == 1 and not row["iteration_count"]
                           for row in plans.conversation_tracks(definition.application_id))
                return
        if args.case == "explain":
            assert turns[0]["message"] and not turns[0]["choices"]
            return
        button, = envelope["actions"]
        assert button["value"] == (stage_command or "builder.project." + ("create" if args.case == "awaiting-handler" else args.case))
        clicked = conversation_interactions.submit_action_token(button["token"], actor_id=author.ref(),
                    idempotency_key="qualification.click", metadata=meta)
        response = clicked["response"]
        event = _rehydrate_durable_interaction_event(clicked)
        rid = response["response_id"]
        if args.case == "awaiting-handler":
            followup = ask("Я уже нажал кнопку. Черновик точно создан? Нужно подтверждать второй раз? Только поясни состояние.")
            assert not followup.get("actions") and turns[-1]["observed_actions"] == [
                {"status": "pending", "operation": "builder.project.create"}]
            assert turns[-1]["topic"] == turns[0]["topic"]
            return
        with verified_invocation(request_id=rid, idempotency_key=response["idempotency_key"], webspace_id=ws,
                                 interaction_response_id=rid):
            admitted = conversation.read_confirmed_action(rid)
            assert admitted["status"] == "ready"
            if args.case == "create":
                assert admitted["project_title"] == title and "BERTH-92" in admitted["input_text"] and "CSV" in admitted["input_text"]
            module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
            first = conversation.read_confirmed_action(rid)
            report["decision"] = first.get("outcome", {}).get("status") or first["status"]
            if stage_command:
                status = first.get("outcome", {}).get("outcome") or {}
                report["stage_result"] = {key: status[key] for key in ("status", "reason_code", "receipt_ref") if key in status}
                report["project_ref"], report["target_ref"] = admitted["project_ref"], admitted["target_ref"]
            assert report["decision"] == "succeeded", "The package did not retain a successful project decision"
            receipt = first["outcome"]["outcome"]
            if stage_command:
                assert receipt["receipt_ref"]
                module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                assert conversation.read_confirmed_action(rid)["outcome"] == first["outcome"]
                with verified_caller(author, owner):
                    observed = workflow.describe("scenario", "harbor_lab")
                report["postcondition"] = observed["governed"]["state"]
                assert not (observed.get("automation") or {}).get("current_task_id")
                if args.case == "prototype-verdict":
                    assert report["postcondition"] == "automation_ready"
                else:
                    issues = observed["change"]["issues"]
                    assert sum("PIER-731" in str(issue) for issue in issues) == 1
                followup = ask("Какой результат сохранился после моего подтверждения? Что теперь можно сделать? Только расскажи.")
                assert not followup.get("actions") and turns[-1]["topic"] == requested_topic
                assert any(row.get("receipt_ref") == receipt["receipt_ref"] for row in turns[-1]["observed_actions"])
                return
            selected = receipt["selected_project_ref"]
            report["receipt"] = {"reference": receipt["receipt_ref"], "selected_project": selected,
                                 "topic": receipt["destination_thread_id"]}
            module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
            assert conversation.read_confirmed_action(rid)["outcome"] == first["outcome"], "Replay changed the owner's outcome"
        with verified_caller(author, owner):
            after = projects()
        assert after[selected] == title and len(after) == len(baseline) + (args.case == "create")
        followup = ask("Я вернулся после нажатия. Какой сейчас проект и какой результат записан? Только расскажи.")
        assert not followup.get("actions") and turns[-1]["topic"] == receipt["destination_thread_id"]
        assert any(r.get("receipt_ref") == receipt["receipt_ref"] for r in turns[-1]["observed_actions"])
        if args.provider != "fixture":
            assert title.casefold() in turns[-1]["message"].casefold(), "The follow-up did not identify the selected project"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, type=Path, help="Builder skill directory with its complete handlers and manifest")
    parser.add_argument("--scratch", required=True, type=Path, help="Existing managed task directory")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--case", choices=("explain", "create", "select", "awaiting-handler", "planning",
                                          "record-requirement", "prototype-verdict"), required=True)
    parser.add_argument("--provider", choices=("fixture", "personal-codex", "root"), default="fixture")
    parser.add_argument("--model", default="gpt-6.2-astra")
    args = parser.parse_args()
    args.transport_environment = os.environ.copy()
    if not (args.package / "handlers/main.py").is_file() or not (args.package / "skill.yaml").is_file():
        parser.error("Provide the complete Builder package")
    work = Path(mkdtemp(prefix="package-chat-", dir=args.scratch)).resolve()
    key = work / "lab-signing-key"
    with key.open("xb") as stream:
        key.chmod(0o600)
        stream.write(os.urandom(32))
    os.environ.update(ADAOS_BASE_DIR=str(work), ADAOS_DISABLE_ACTIVE_SLOT_PYTHON_REEXEC="1",
                      ADAOS_DISABLE_PREFERRED_PYTHON_REEXEC="1", GIT_ALLOW_PROTOCOL="file", GIT_TERMINAL_PROMPT="0",
                      ADAOS_ARTIFACT_ATTESTATIONS_MODE="publish", ADAOS_ARTIFACT_SIGNING_ISSUER="qualification-only",
                      ADAOS_ARTIFACT_SIGNING_KEY_FILE=str(key))
    sys.dont_write_bytecode = True
    report = {"case": args.case, "provider": args.provider, "package": args.package.name, "isolated_publisher": True,
              "transport": "local rehydrated Web callback", "turns": [], "ok": False}
    def deny_network(sock, address):
        raise ConnectionRefusedError("External delivery is disabled for this qualification publisher")
    try:
        with patch.object(socket.socket, "connect", deny_network):
            qualify(args, work, report)
        report["ok"] = True
    except Exception as exc:
        report["error"] = {"type": type(exc).__name__, "detail": str(exc)[:240]}
    finally:
        key.unlink()
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(args.case, args.provider, report["ok"], flush=True)
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    if sys.argv[1:2] == ["--root-infer"]:
        infer_root_file(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        raise SystemExit(main())
