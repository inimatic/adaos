"""Verify ordinary packaged Builder chat, signed delivery, owner effects and the next turn."""
from __future__ import annotations

import argparse
from dataclasses import replace
import importlib.util
import json
import os
from pathlib import Path
import socket
import sys
from tempfile import mkdtemp
from unittest.mock import patch
from uuid import uuid4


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
    if args.case == "select":
        with verified_caller(author, owner):
            app = applications.create_application("harbor_lab", title=title, summary="Локальный проверочный проект",
                    actor_ref=author.ref(), subnet_ref=applications.publisher_context()["publisher_ref"],
                    capability="applications.develop", expected_revision=0, idempotency_key="qualified-seed")
            assert app["decision_receipt"]["selected_project_ref"] == "project:harbor_lab"
    with verified_caller(author, owner):
        baseline = projects()
    turns = report["turns"]

    def infer(messages, *, tools, **kwargs):
        question = messages[0]["content"]
        if args.provider == "personal-codex":
            from builder_dialogue_personal_probe import infer_personal
            output, reads = infer_personal(question, tools=tools, model=args.model, scope=work)
        else:
            sections = ["project", "process", "actions", "history"]
            tools.execute("read_builder_context", {"sections": sections})
            reads = [{"name": "read_builder_context", "sections": sections}]
            proposals = []
            if len(turns) == 1 and args.case in {"create", "select"}:
                action = next(row for row in tools.view["actions"] if row["command"] == "builder.project." + args.case)
                proposals.append({"operation": action["command"], "target_ref": action["target_ref"],
                                  "generation": action["expected_generation"], "review_id": None,
                                  "input_text": question if args.case == "create" else None,
                                  "project_title": title if args.case == "create" else None})
            output = json.dumps({"reply": "Мы можем обсудить проект здесь.", "proposals": proposals}, ensure_ascii=False)
        turns[-1].update(reads=reads, observed_project=tools.view["project"].get("project_ref"),
                         observed_actions=tools.view["process"].get("recent_actions", []))
        return output, {"reads": reads}

    def ask(text):
        request = uuid4().hex
        with verified_caller(author, owner), verified_invocation(request_id=request, idempotency_key=request, webspace_id=ws,
                conversation_actor_id=author.ref()), io_meta(meta):
            topic = route_thread(ws, cid, None, meta)
            source = dialog_source_message_id(ws)
            conversation_store.append_message(**base, thread_id=topic, channel_id="builder", role="user", text=text,
                                              payload={"id": source})
            turns.append({"topic": topic, "source_message_id": source, "question": text})
            result = module.chat(text=text, webspace_id=ws)
            envelope = _tool_result_response(result) or {}
            turns[-1].update(message=str(result.get("message") or "")[:900],
                             choices=[a["value"] for a in envelope.get("actions") or []])
            assert "reads" in turns[-1], "The ordinary package entry bypassed the selected model"
            return envelope

    with patch.object(conversation, "_root_dialogue", infer), patch.object(
            conversation, "_dialog_model", lambda project: (args.model, {}, "qualification_transport")):
        question = {"create": "Создай только черновик «Ледовый дозор». Для диспетчера нужен номер BERTH-92; экспорт CSV отложим.",
                    "select": "Вернёмся к существующему проекту «Ледовый дозор».",
                    "explain": "Как обсудить здесь идею приложения, а потом проверить его самому? Пока только расскажи."}[args.case]
        envelope = ask(question)
        with verified_caller(author, owner):
            assert projects() == baseline, "The model turn changed the publisher before its confirmation"
        if args.case == "explain":
            assert turns[0]["message"] and not turns[0]["choices"]
            return
        button, = envelope["actions"]
        assert button["value"] == "builder.project." + args.case
        clicked = conversation_interactions.submit_action_token(button["token"], actor_id=author.ref(),
                    idempotency_key="qualification.click", metadata=meta)
        response = clicked["response"]
        event = _rehydrate_durable_interaction_event(clicked)
        rid = response["response_id"]
        with verified_invocation(request_id=rid, idempotency_key=response["idempotency_key"], webspace_id=ws,
                                 interaction_response_id=rid):
            admitted = conversation.read_confirmed_action(rid)
            assert admitted["status"] == "ready"
            if args.case == "create":
                assert admitted["project_title"] == title and "BERTH-92" in admitted["input_text"] and "CSV" in admitted["input_text"]
            module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
            first = conversation.read_confirmed_action(rid)
            report["decision"] = first.get("outcome", {}).get("status") or first["status"]
            assert report["decision"] == "succeeded", "The package did not retain a successful project decision"
            receipt = first["outcome"]["outcome"]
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
        if args.provider == "personal-codex":
            assert title.casefold() in turns[-1]["message"].casefold(), "The follow-up did not identify the selected project"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--package", required=True, type=Path, help="Builder skill directory with its complete handlers and manifest")
    parser.add_argument("--scratch", required=True, type=Path, help="Existing managed task directory")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--case", choices=("explain", "create", "select"), required=True)
    parser.add_argument("--provider", choices=("fixture", "personal-codex"), default="fixture")
    parser.add_argument("--model", default="gpt-6.2-astra")
    args = parser.parse_args()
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
    raise SystemExit(main())
