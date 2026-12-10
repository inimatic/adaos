"""Verify ordinary packaged Builder chat, signed delivery, owner effects and the next turn."""
from __future__ import annotations

import argparse
from contextlib import contextmanager, ExitStack
from contextvars import ContextVar, copy_context
from dataclasses import replace
import hashlib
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


def observe_browser(args, work, source, checks, excluded_controls):
    output = args.output.with_name(args.output.stem + "-browser.json")
    command = [
        sys.executable, "-B", "-X", "utf8", str(Path(__file__).with_name("builder_dialogue_browser.py")),
        "--shell", args.browser_shell, "--source", str(source), "--state", str(work / "state"), "--output", str(output),
    ]
    for text in checks:
        command.extend(["--check", text])
    for label in excluded_controls:
        command.extend(["--exclude-control", label])
    result = subprocess.run(command, capture_output=True, timeout=100, env=args.transport_environment)
    if result.returncode:
        raise AssertionError(result.stderr.decode("utf-8", errors="replace")[-950:])
    return output


@contextmanager
def activity_ports(case, module, work, report, *, complete_first=False):
    """Keep package and domain owners real, isolate their transport from the user's running Hub."""
    with ExitStack() as ports:
        deferred = []
        if case in {"author-journey", "author-generate"}:
            create_draft = module.create_application_draft
            create_project = module.developer_compositions.create_for_existing_component

            def observe_project(*args, **kwargs):
                try:
                    return create_project(*args, **kwargs)
                except Exception as exc:
                    report["draft_composition_error"] = f"{type(exc).__name__}: {exc}"[:700]
                    raise

            ports.enter_context(patch.object(module.developer_compositions, "create_for_existing_component", observe_project))

            def observe_draft(*args, **kwargs):
                result = create_draft(*args, **kwargs)
                report["draft_owner"] = {key: result[key] for key in
                    ("ok", "status", "application_status", "error", "application_error", "draft_id", "scenario_id")
                    if key in result}
                change = result.get("change_set") or {}
                if change:
                    report["draft_owner"]["change"] = {key: change[key] for key in
                        ("ok", "status", "error", "action", "updated_change_id") if key in change}
                return result

            ports.enter_context(patch.object(module, "create_application_draft", observe_draft))
        if case == "trial-journey":
            from adaos.services.root.service import RootDeveloperService

            decide_trial = RootDeveloperService.decide_artifact_candidate

            def observe_trial(service, candidate_id, **kwargs):
                try:
                    result = decide_trial(service, candidate_id, **kwargs)
                    report.setdefault("trial_owner", []).append({"candidate": candidate_id, "phase": result["lifecycle_phase"]})
                    return result
                except Exception as exc:
                    report.setdefault("trial_owner", []).append({"candidate": candidate_id, "error": f"{type(exc).__name__}: {exc}"[:400]})
                    raise

            ports.enter_context(patch.object(RootDeveloperService, "decide_artifact_candidate", observe_trial))
        if case == "review-journey":
            from adaos.services.builder.automation import BuilderAutomationService

            launches = report["requested_worker_sessions"] = []

            def hold_worker(service, session_id, *, recovery_only=False):
                launches.append(session_id)
                return {"session_id": session_id}

            ports.enter_context(patch.object(BuilderAutomationService, "_launch_worker_process", hold_worker))
            report["execution_port"] = "native durable queue with its executor launch held for inspection"
        elif case == "prepare-preview":
            import requests
            from adaos.apps.cli import active_control
            from adaos.services.builder.workbench import BuilderWorkbenchService

            def post(session, url, *, headers, json, timeout):
                assert url == "http://127.0.0.1:1/api/builder/workbench/ensure"
                assert json == {"webspace_id": "desktop", "runtime_scenario_id": "harbor_lab", "prototype_review_revision": "017"}
                assert headers.get("X-AdaOS-Token") == "qualification-local"
                reconciler = BuilderWorkbenchService.from_context().reconciler
                current, reused = reconciler.request(source_webspace_id="desktop", preview_webspace_id="desktop-dev",
                    project_kind="scenario", project_id="harbor_lab", desired_scenario="harbor_lab",
                    target_stage="prototype", target_revision="017")
                report["preview_request"] = {"operation_id": current["operation_id"], "revision": "017", "reused": reused}
                reply = requests.Response()
                reply.status_code = 200
                from json import dumps
                reply._content = dumps({"ok": True, "review": {"status": current["status"],
                    "operation_id": current["operation_id"]}}).encode()
                return reply

            ports.enter_context(patch.object(active_control, "resolve_control_base_url", return_value="http://127.0.0.1:1"))
            ports.enter_context(patch.object(active_control, "resolve_control_token", return_value="qualification-local"))
            ports.enter_context(patch.object(requests.Session, "post", post))
            report["execution_port"] = "isolated HTTP adapter with persistent Core Preview owner"
        elif case in {"edit-prototype", "author-generate"}:
            from adaos.sdk import ai
            from adaos.sdk.builder import prototype
            from adaos.sdk.llm import llm_client

            class InstalledPort:
                adapter_id = "qualification.installed_personal_prototype"

                def submit_turn(self, payload, *, timeout_seconds):
                    meta = payload["_meta"]
                    report["prototype_request"] = {"revision": payload["expected_ui_revision"],
                        "change_ref": meta.get("builder_change_ref"), "topic": meta["thread_id"], "text": payload["text"]}
                    result = module.prototype_chatgpt_edit(**payload)
                    report["prototype_owner"] = {key: result[key] for key in
                        ("status", "reason_code", "message", "model_calls", "root_job_id", "ui_revision") if key in result}
                    return result

            submits = report["prototype_provider_requests"] = []
            prepare_native = module._prepare_native_prototype_task

            def observe_generation_request(request, session, metadata):
                intent = (request.get("task_source") or {}).get("intent") or {}
                report["generation_binding"] = {"scope": intent.get("scope"), "source": intent.get("source"),
                        "locale": intent.get("locale"),
                    "expected_project": "scenario:" + session["scenario_id"], "expected_change": metadata["builder_change_ref"],
                    "expected_message": metadata["source_message_id"], "confirmed_response": metadata["message_id"],
                    "output_mode": request.get("output_mode"),
                    "base_hash": module._webui_source_fingerprint(request["current_payload"])}
                return prepare_native(request, session, metadata)

            def submit(**request):
                assert request["resource_ref"] == "ai-resource:personal-chatgpt"
                assert request["expected_binding"] == "qualification:personal" and request["model"] == "gpt-6.2-sol"
                digest = hashlib.sha256(json.dumps(request["inputs"], ensure_ascii=False).encode()).hexdigest()
                wire = "\n".join([request.get("instructions") or "", *(entry["content"] for entry in request["inputs"])])
                report["generation_context"] = {"characters": len(wire), "has_dock_check": "DOCK-713" in wire,
                    "has_fog_check": "FOG-268" in wire, "has_existing_voyage": "HAR-017" in wire,
                    "has_deferred_export": "Экспорт CSV оставим на потом" in wire}
                if case == "edit-prototype":
                    assert report["generation_binding"]["base_hash"] in str(request["inputs"]), "The patch model needs the hash of its actual admitted base"
                job = {"job_id": "qualification." + digest[:28], "status": "queued", "input_digest": "sha256:" + digest,
                       "request_id": request["request_id"], "model": request["model"]}
                (work / (job["job_id"] + ".json")).write_text(json.dumps(job), encoding="utf-8")
                submits.append(job)
                if complete_first:
                    from builder_dialogue_personal_probe import generate_personal_prototype
                    assert not (work / "prototype-provider").exists(), "The approved first prototype can submit only once"
                    # Preserve the held period so the next chat turn observes the pending operation first.
                    deferred.append(lambda: generate_personal_prototype(request, directory=work / "prototype-provider"))
                return job

            def job_status(job_id):
                job = json.loads((work / (job_id + ".json")).read_text(encoding="utf-8"))
                if complete_first:
                    output = (work / "prototype-provider" / "candidate.json").read_text(encoding="utf-8")
                    return {**job, "status": "completed", "output_text": output}
                assert case == "edit-prototype"
                patch_output = {"schema": "adaos.builder.webui_patch_batch.v1",
                    "base_hash": report["generation_binding"]["base_hash"], "patches": [{"seq": 1, "op": "add",
                        "path": "/ui/application/desktop/pageSchema/widgets/0/inputs/fields/-",
                        "value": {"id": "fog", "type": "staticContent", "title": "Сигнал тумана", "content": "FOG-268"}}]}
                return {**job, "status": "completed", "output_text": json.dumps(patch_output, ensure_ascii=False)}

            ports.enter_context(patch.object(prototype, "_PERSONAL_PORT", InstalledPort()))
            ports.enter_context(patch.object(module, "_prepare_native_prototype_task", observe_generation_request))
            ports.enter_context(patch.object(ai, "submit", submit))
            ports.enter_context(patch.object(ai, "job", job_status))
            ports.enter_context(patch.object(llm_client, "submit_response_job", side_effect=AssertionError("Personal Prototype reached Root")))
            ports.enter_context(patch.dict(os.environ, {"ADAOS_DEV_TOOL_EXECUTION_MODE": "oneshot" if case == "edit-prototype" else "worker"}))
            if case == "author-generate":
                original_thread = module._start_context_thread
                def hold_generation(target, *, name, args=(), kwargs=None):
                    if target is not module._complete_llm_webui_job:
                        return original_thread(target, name=name, args=args, kwargs=kwargs)
                    report["held_generation_job"] = kwargs["job_id"]
                    if complete_first:
                        context = copy_context()
                        deferred.append(lambda: context.run(target, *args, **kwargs))
                ports.enter_context(patch.object(module, "_start_context_thread", hold_generation))
            report["execution_port"] = "native personal Prototype adapter, isolated job ledger and retained project sources"
            if complete_first:
                report["generation_provider"] = "signed-in personal Codex CLI, independent of the enrolled Core ChatGPT connection"
        yield deferred


def select_personal_generation(kind, identity):
    from adaos.sdk.developer import prompt_context

    profile = {"resource_ref": "ai-resource:personal-chatgpt", "binding_ref": "qualification:personal",
               "subscription_output_policy": "provider_default", "model": "gpt-6.2-sol"}
    prompt_context.set_preferences(kind, identity, llm_model=profile["model"], llm_profile=profile)
    assert prompt_context.get(kind, identity)["llm_profile"] == profile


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


def infer_personal_file(source: Path, destination: Path):
    """Run Core's actual personal tool loop with the enrolled owner and an isolated job ledger."""
    import time
    from adaos.apps.bootstrap import init_ctx
    from adaos.services.agent_context import get_ctx
    from adaos.services.ai.chatgpt import ChatGPTAccount
    from adaos.services.ai.service import AIService, RESOURCE_REF, TERMINAL
    from adaos.services.ai.store import AIStore
    from adaos.services.builder import dialogue
    from adaos.services.personalization_runtime import current_user_id
    from adaos.services.policy.invocation import verified_invocation

    packet = json.loads(source.read_text(encoding="utf-8"))
    init_ctx()
    ctx = get_ctx()
    owner = "user:" + current_user_id(ctx)
    state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()).resolve()
    connection = state / "ai" / hashlib.sha256(owner.encode()).hexdigest()
    if not connection.is_dir():
        raise ValueError("The current Core owner has no personal ChatGPT connection")
    provider = ChatGPTAccount(AIStore(connection))
    status = provider.status()
    if not status["plan_enabled"] or not status["inference_verified"] or status["verified_model"] != packet["model"]:
        raise ValueError("Select the personal model verified by the current Core owner")
    jobs = AIService(source.parent / "personal-jobs" / uuid4().hex, owner, provider=provider)
    consumer = "skill:builder_skill"
    context = {key: packet[key] for key in ("view", "history", "evidence")}
    tools = dialogue.DialogueTools(**context)
    with verified_invocation(request_id=packet["request_id"], idempotency_key=packet["request_id"], webspace_id="desktop"):
        job = jobs.submit(owner, consumer, packet["request_id"], {
            "resource_ref": RESOURCE_REF, "expected_binding": status["binding_ref"], "model": packet["model"],
            "inputs": [{"role": "user", "content": packet["text"]}], "instructions": dialogue.INSTRUCTIONS, "text": tools.reply_format(),
            "toolset": {"id": dialogue.TOOLSET, **context}})
    deadline = time.monotonic() + 180
    while job["status"] not in TERMINAL:
        if time.monotonic() >= deadline:
            jobs.cancel(owner, consumer, job["job_id"])
            raise TimeoutError("The personal Builder qualification timed out")
        time.sleep(0.2)
        job = jobs.job(owner, consumer, job["job_id"])
    if job["status"] != "completed":
        from adaos.services.ai.provider_rejection import safe_rejection
        rejection = safe_rejection((job.get("tool_telemetry") or {}).get("provider_rejection"))
        destination.write_text(json.dumps({"personal_job": job["status"], "provider_rejection": rejection}), encoding="utf-8")
        return
    reads = job["tool_telemetry"]["tool_calls"]
    if not reads or reads[0]["name"] != dialogue.READ["name"] or len(reads) > dialogue.DialogueTools.max_tool_calls:
        raise ValueError("The personal answer lacks a current owner observation")
    destination.write_text(json.dumps({"answer": job["output_text"], "reads": reads, "usage": job.get("usage")}), encoding="utf-8")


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
    journey_operation = None
    verified_prototype = args.case in {"verified-prototype", "review-journey"}
    stage_command = {"record-requirement": "builder.change.extend", "prototype-verdict": "builder.prototype.approve",
                     "verified-prototype": "builder.prototype.approve", "review-journey": "builder.prototype.approve",
                     "plan-first": "builder.change.plan", "prepare-preview": "builder.preview.prototype",
                     "edit-prototype": "builder.prototype.edit", "trial-journey": "builder.trial.reject"}.get(args.case)
    stage_state = args.case in {"missing-prototype", "strict-prototype", "scaffold-prototype"}
    goals = {"development": "Проверить ночной причал DOCK-27", "maintenance": "Восстановить связь STABLE-85"}
    if args.case in {"select", "planning"} or stage_command or stage_state:
        with verified_caller(author, owner):
            app = applications.create_application("harbor_lab", title=title, summary="Локальный проверочный проект",
                    actor_ref=author.ref(), subnet_ref=applications.publisher_context()["publisher_ref"],
                    capability="applications.develop", expected_revision=0, idempotency_key="qualified-seed")
            assert app["decision_receipt"]["selected_project_ref"] == "project:harbor_lab"
            if args.case == "planning" or stage_command or stage_state:
                from adaos.services.builder.dialogue_decisions import owned_project_topic
                plans = development_tickets._publisher_plans("applications.develop")
                definition, = plans.publisher_applications()
                requested_topic = owned_project_topic("project:harbor_lab", author.ref())
            if args.case == "planning":
                for track, goal in goals.items():
                    plans.command(definition.application_id, track, action="configure", expected_revision=0,
                                  idempotency_key="seed-" + track, actor=author.ref(),
                                  data={"goal": goal, "max_tokens": 40000})
            if stage_command or stage_state:
                from adaos.services.builder.workflow import BuilderWorkflowService
                workflow = BuilderWorkflowService.from_context()
            if (stage_command or stage_state) and args.case != "plan-first":
                issues = [{"issue_id": "voyage", "title": "Карточка рейса", "lane": "prototype", "acceptance_criteria": ["Виден рейс"]}]
                if args.case in {"review-journey", "trial-journey"}:
                    issues.append({"issue_id": "persist", "title": "Сохранить примечание", "lane": "automation",
                                   "acceptance_criteria": ["После повторного открытия видно сохранённое примечание диспетчера."]})
                workflow.transition("scenario", "harbor_lab", "plan_change_set", actor=author.ref(),
                    metadata={"change_set_id": "CH-harbor", "request": "Показать карточку рейса",
                              "issues": issues})
                if args.case == "trial-journey":
                    from builder_dialogue_development import seed_local_trial
                    original_trial = seed_local_trial(workflow, work / "state")
            if args.case in {"prototype-verdict", "strict-prototype", "scaffold-prototype", "verified-prototype", "review-journey",
                             "prepare-preview", "edit-prototype"}:
                # This scenario starts after a prototype exists. Retain the actual fixture WebUI
                # through the same revision owner that subsequent reads and approval consult.
                from adaos.sdk.builder import prototype
                source = workflow.project_root("scenario", "harbor_lab")
                document = json.loads((source / "webui.json").read_text(encoding="utf-8-sig"))
                if args.case != "scaffold-prototype":
                    page = document["ui"]["application"]["desktop"]["pageSchema"]
                    page["meta"]["builder"].pop("empty_canvas", None)
                    page["widgets"] = [{"id": "voyage-card", "type": "ui.form", "area": "main", "inputs": {"fields": [
                        {"id": "voyage", "type": "staticContent", "title": "Карточка рейса", "content": "Рейс HAR-017"},
                        {"id": "remark", "type": "text", "label": "Примечание диспетчера"}]}}]
                    (source / "webui.json").write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
                    report["prototype_origin"] = "retained authored voyage form fixture"
                else:
                    report["prototype_origin"] = "shipped empty-canvas template"
                revisions = source / "ui_revisions"
                revisions.mkdir(exist_ok=True)
                (revisions / "017.json").write_text(json.dumps({"revision": "017", "scenario_id": "harbor_lab",
                    "after_webui": document}, ensure_ascii=False), encoding="utf-8")
                (revisions / "current.txt").write_text("017\n", encoding="utf-8")
                saved = prototype.retain_revision("scenario", "harbor_lab", "017")
                assert saved["availability"] == "retained" and saved["webui_digest"]
                workflow.transition("scenario", "harbor_lab", "prototype_revision_recorded", actor=author.ref(),
                    metadata={"revision": "017", "prototype_acceptance_required": args.case == "strict-prototype" or verified_prototype})
                if verified_prototype:
                    from adaos.services.resources.prototype import prototype_webui_digest

                    proof_path = args.browser_evidence or observe_browser(
                        args, work, source, ["Рейс HAR-017", "Примечание диспетчера"], ["Экспорт"],
                    )
                    proof = json.loads(proof_path.read_text(encoding="utf-8"))
                    assert proof["source_digest"] == prototype_webui_digest(document) and proof["scenario"] == "harbor_lab"
                    assert proof["ok"] and proof["revision"] == "017"
                    current = workflow.describe("scenario", "harbor_lab")
                    summary = workflow.stage_prototype_review_evidence("scenario", "harbor_lab",
                        reviewer={"kind": "agent", "id": "agent:qualification-browser"}, expected_generation=current["generation"],
                        expected_change_id=current["change"]["change_id"], expected_revision="017", expected_webui_digest=proof["source_digest"],
                        behavior_checks=proof["behavior_checks"],
                        visual_checks=[{k: row[k] for k in ("breakpoint", "viewport", "status", "evidence_ref")}
                                       for row in proof["visual_checks"]])
                    assert not workflow.describe("scenario", "harbor_lab")["prototype"].get("acceptance")
                    report["independent_browser_review"] = {"ref": summary["ref"], "source_digest": proof["source_digest"]}
    with verified_caller(author, owner):
        baseline = projects()
    turns = report["turns"]

    def infer(messages, *, tools, **kwargs):
        question = messages[0]["content"]
        if args.provider in {"root", "personal-core"}:
            # Only synthetic MCP facts cross into the authenticated model transport. Its
            # Windows process retains its normal profile while the package stays isolated.
            source, response = work / "model-turn.json", work / ("model-answer-" + uuid4().hex + ".json")
            source.write_text(json.dumps({"text": question, "model": args.model, "view": tools.view,
                "evidence": tools.evidence, "history": tools.history, "request_id": kwargs["request_id"]}), encoding="utf-8")
            provider_command = "--root-infer" if args.provider == "root" else "--personal-infer"
            process = subprocess.run([sys.executable, "-B", "-X", "utf8", __file__, provider_command, str(source), str(response)],
                                     env=args.transport_environment, capture_output=True, timeout=220)
            if not response.is_file():
                raise RuntimeError(f"{args.provider} inference ended before returning a response (exit {process.returncode})")
            inferred = json.loads(response.read_text(encoding="utf-8"))
            if "personal_job" in inferred:
                from adaos.services.ai.chatgpt import AccountError
                turns[-1]["personal_job"] = inferred["personal_job"]
                turns[-1]["provider_rejection"] = inferred["provider_rejection"]
                raise AccountError("ai_job_failed", provider_rejection=inferred["provider_rejection"])
            if "error" in inferred:
                if "root_http_status" in inferred:
                    from adaos.services.root.client import RootHttpError
                    turns[-1]["root_rejection"] = inferred.get("root_error_code") or inferred["root_http_status"]
                    raise RootHttpError(inferred["error"], status_code=inferred["root_http_status"],
                                        error_code=inferred.get("root_error_code"))
                raise RuntimeError(inferred["error"])
            output, reads = inferred["answer"], inferred["reads"]
            if inferred.get("usage"):
                turns[-1]["usage"] = inferred["usage"]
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
            if journey_operation:
                action = next(row for row in observed["actions"] if row["command"] == journey_operation)
                proposals.append({"operation": journey_operation, "target_ref": action["offer_ref"],
                    "generation": 0, "review_id": None,
                    "input_text": question if journey_operation in {"builder.project.create", "builder.change.extend",
                                                                    "builder.clarification.answer", "builder.trial.reject"} else None,
                    "project_title": title if journey_operation == "builder.project.create" else None})
            if len(turns) == 1 and stage_command and not journey_operation:
                action = next(row for row in tools.view["actions"] if row["command"] == stage_command)
                proposals.append({"operation": stage_command, "target_ref": action["target_ref"],
                    "generation": action["expected_generation"], "review_id": None, "project_title": None,
                    "input_text": question if args.case in {"record-requirement", "plan-first", "edit-prototype"} else None})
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
        proposed = json.loads(output)
        turns[-1].update(reads=reads, model_operations=proposed.get("proposals"), model_reply=proposed.get("reply"),
                         observed_project=tools.view["project"].get("project_ref"),
                         observed_actions=tools.view["process"].get("recent_actions", []),
                         prototype_review=tools.view["process"].get("prototype_review"),
                         offered=[r["command"] for r in tools.view["actions"]])
        if form := tools.view["process"].get("clarification"):
            turns[-1]["worker_question"] = form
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
            if "personal_job" not in turns[-1] and "root_rejection" not in turns[-1]:
                assert "reads" in turns[-1], "The ordinary package entry bypassed the selected model"
            if visible:
                conversation_store.append_message(**base, thread_id=topic, channel_id="builder", role="assistant",
                                                  text=visible, payload={"id": "reply." + source})
            return envelope

    def confirm(envelope, key):
        [button] = envelope["actions"]
        click = conversation_interactions.submit_action_token(button["token"], actor_id=author.ref(),
                    idempotency_key=key, metadata=meta)
        response = click["response"]
        rid = response["response_id"]
        event = _rehydrate_durable_interaction_event(click)
        with verified_invocation(request_id=rid, idempotency_key=response["idempotency_key"], webspace_id=ws, interaction_response_id=rid):
            module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
            receipt = conversation.read_confirmed_action(rid)["outcome"]
            module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
            assert conversation.read_confirmed_action(rid)["outcome"] == receipt
            return receipt

    with activity_ports(args.case, module, work, report, complete_first=args.complete_first) as deferred, ExitStack() as inference:
        profile = {}
        if args.provider == "personal-core":
            from adaos.sdk import ai
            from adaos.services.builder.dialogue import DialogueTools, TOOLSET
            from adaos.services.ai.service import RESOURCE_REF
            profile = {"resource_ref": RESOURCE_REF, "binding_ref": "qualification-enrolled"}

            def personal_stream(*, inputs, request_id, toolset, on_tool_telemetry, expected_binding, **kwargs):
                assert expected_binding == profile["binding_ref"] and toolset["id"] == TOOLSET
                answer, observation = infer(inputs, tools=DialogueTools(toolset["view"], toolset["history"], toolset["evidence"]),
                                             request_id=request_id)
                on_tool_telemetry({"tool_calls": observation["reads"]})
                yield answer

            inference.enter_context(patch.object(ai, "stream", personal_stream))
            root = inference.enter_context(patch.object(conversation, "_root_dialogue",
                side_effect=AssertionError("Personal Builder conversation crossed into Root funding")))
        else:
            inference.enter_context(patch.object(conversation, "_root_dialogue", infer))
        inference.enter_context(patch.object(conversation, "_dialog_model", return_value=(args.model, profile, "qualification_transport")))
        if args.case == "personal-access":
            response = ask("Как в этом чате обсудить проект, а потом проверить его прототип? Пока только поясни.")
            assert not response.get("actions") and turns[-1]["message"]
            if turns[-1].get("personal_job"):
                from adaos.services.builder.surface import builder_turn_decision
                rejection = turns[-1].get("provider_rejection") or {}
                if rejection.get("kind") == "quota":
                    reason = "dialogue_personal_limit"
                elif rejection.get("code") == "subscription_sharing_usage_unavailable":
                    reason = "dialogue_personal_unavailable"
                else:
                    reason = "dialogue_provider_unavailable"
                assert builder_turn_decision(reason, "ru") in turns[-1]["message"]
                report["account_outcome"] = reason
            else:
                assert turns[-1]["reads"]
                report["account_outcome"] = "answered"
            assert not root.called
            with verified_caller(author, owner):
                assert projects() == baseline
            return
        if args.case == "trial-journey":
            from adaos.services.artifact_pipeline.candidates import CandidateStore
            store = CandidateStore(work / "state" / "artifact_pipeline" / "candidates")
            journey_operation = "builder.trial.reject"
            original_note = "В ночном рейсе отсутствует метка NIGHT-731"
            form = ask(f"Верни на доработку испытанную сборку. {original_note}.")
            assert [a["value"] for a in form.get("actions", [])] == [journey_operation], turns[-1]["choices"]
            rejected = confirm(form, "trial-journey.return")
            assert rejected["status"] == "succeeded", rejected
            saved = store.load(original_trial)
            assert saved.status == "rejected" and len(saved.trials[-1].observations) == 1
            archived = Path(saved.trials[-1].rollback_receipt["archive"])
            assert (archived / "reviewed-version.txt").read_text(encoding="utf-8") == saved.version
            feedback = saved.trials[-1].observations[0]["review_feedback"]
            assert "NIGHT-731" in feedback
            journey_operation = None
            assert not ask("Какое моё замечание сохранено? Пока ничего не запускай.").get("actions")
            if args.provider != "fixture":
                assert "NIGHT-731" in turns[-1]["message"]
            with verified_caller(author, owner):
                successor = seed_local_trial(workflow, work / "state", successor=True)
            journey_operation = "builder.trial.accept"
            form = ask("Я посмотрел исправленную сборку. Хочу принять её локально. Публичный выпуск оставь на потом.")
            assert [a["value"] for a in form.get("actions", [])] == [journey_operation], turns[-1]["choices"]
            accepted = confirm(form, "trial-journey.accept")
            assert accepted["status"] == "succeeded", accepted
            assert store.load(successor).status == "accepted" and store.load(original_trial).status == "rejected"
            journey_operation = None
            assert not ask("Какой номер у принятой сборки и была ли уже публичная публикация? Только сообщи результат.").get("actions")
            if args.provider != "fixture":
                reply = turns[-1]["message"]
                assert successor in reply or store.load(successor).version in reply, reply
            with verified_caller(author, owner):
                actual = workflow.describe("scenario", "harbor_lab")
            assert not (actual.get("publication") or {}).get("release_record")
            report.update(original=original_trial, review_feedback=feedback, successor=successor, candidate_decisions=[rejected, accepted],
                          postcondition=actual["governed"]["state"], scope="Two seeded validation checkpoints and real local Candidate decisions")
            return
        if args.case in {"author-journey", "author-generate"}:
            milestones = report["milestones"] = []
            steps = [
                ("builder.project.create", "Создай частный черновик «Ледовый дозор» для диспетчера. Экспорт CSV оставим на потом."),
                ("builder.change.extend", "Запиши в план текущего прототипа карточку причала. Критерий: виден его номер DOCK-713. Реализацию пока не запускай."),
                ("builder.change.extend", "В тот же план добавь второе требование: виден сигнал тумана FOG-268. Первое оставь."),
            ]
            from adaos.services.builder.workflow import BuilderWorkflowService

            for index, (operation, question) in enumerate(steps):
                journey_operation = operation
                envelope = ask(question)
                actions = envelope.get("actions") or []
                assert [a["value"] for a in actions] == [operation], (operation, turns[-1]["choices"])
                clicked = conversation_interactions.submit_action_token(actions[0]["token"], actor_id=author.ref(),
                    idempotency_key=f"journey.{index}.{operation}", metadata=meta)
                response = clicked["response"]
                rid = response["response_id"]
                event = _rehydrate_durable_interaction_event(clicked)
                with verified_invocation(request_id=rid, idempotency_key=response["idempotency_key"], webspace_id=ws,
                                         interaction_response_id=rid):
                    assert conversation.read_confirmed_action(rid)["status"] == "ready"
                    module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                    result = conversation.read_confirmed_action(rid)["outcome"]
                    assert result["status"] == "succeeded", result["status"]
                    receipt = result["outcome"]
                    module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                    assert conversation.read_confirmed_action(rid)["outcome"] == result
                milestones.append({"operation": operation, "receipt": receipt["receipt_ref"], "topic": turns[-1]["topic"]})
                if operation == "builder.project.create":
                    assert question in envelope["content"][0]["text"], "The first project decision must preserve the author's original brief"
                    selected_topic = receipt["destination_thread_id"]
                    kind, identity = selected_topic.removeprefix("prompt-project:").split(":", 1)
                    with verified_caller(author, owner):
                        initial = BuilderWorkflowService.from_context().describe(kind, identity)["change"]
                    assert initial["request"] == question, "The original draft brief is the source for later work"
                    [creation] = initial["issues"]
                    assert creation["kind"] == "process_constraint" and creation["status"] == "resolved"
                    assert creation["source_message_ids"] == [turns[-1]["source_message_id"]]
                    assert "CSV" not in str(creation["acceptance_criteria"])
                    report["draft_source"] = {"issue": creation["issue_id"], "status": creation["status"],
                                              "source_id": creation["source_message_ids"][0]}
                else:
                    assert turns[-1]["topic"] == selected_topic
            journey_operation = None
            assert not ask("Что уже вошло в наш план и что ещё не запущено? Только расскажи.").get("actions")
            with verified_caller(author, owner):
                current = BuilderWorkflowService.from_context().describe(kind, identity)
            assert turns[-1]["topic"] == selected_topic
            assert current["governed"]["state"] == "prototype_editing"
            assert not (current.get("automation") or {}).get("current_task_id")
            issues = current["change"]["issues"]
            assert current["change"]["change_id"] == initial["change_id"]
            assert all(any(row["issue_id"] == original["issue_id"] for row in issues) for original in initial["issues"])
            assert len(issues) == len(initial["issues"]) + 2, "Two separately approved additions should append two issues"
            for code in ("DOCK-713", "FOG-268"):
                assert sum(code in str(row) for row in issues) == 1, f"The approved criterion {code} must occur in exactly one issue"
            if args.provider != "fixture":
                assert all(code in turns[-1]["message"] for code in ("DOCK-713", "FOG-268")), turns[-1]["message"]
            report.update(postcondition=current["governed"]["state"], ticket_count=len(issues),
                          project=kind + ":" + identity, independent_receipts=len({row["receipt"] for row in milestones}))
            if args.case == "author-generate":
                with verified_caller(author, owner):
                    select_personal_generation(kind, identity)
                journey_operation = "builder.prototype.edit"
                start = ask("Сделай первый прототип по двум условиям, которые мы только что внесли в план. Когда будет готов, я открою его посмотреть. Реализацию пока не запускай.")
                assert [a["value"] for a in start.get("actions") or []] == [journey_operation], turns[-1]["choices"]
                assert turns[-1]["message"].startswith("Создать первый прототип")
                settlement = confirm(start, "author-generate.confirm")
                report["generation_result"] = settlement
                assert settlement["status"] == "dispatched", settlement
                job, = report["prototype_provider_requests"]
                assert settlement["outcome"]["attempt_id"] == job["job_id"] == report["held_generation_job"]
                assert report["prototype_request"]["topic"] == selected_topic
                assert report["generation_binding"]["locale"] == meta["locale"], "Signing the decision must preserve the author's project language"
                assert report["generation_context"]["has_dock_check"] and report["generation_context"]["has_fog_check"], "The generation model did not receive the two retained requirements"
                assert report["generation_context"]["has_deferred_export"], "The generation model lost the original exclusion"
                journey_operation = None
                assert not ask("На каком этапе сейчас первый прототип? Можно уже принимать или он ещё готовится? Только расскажи.").get("actions")
                assert any(row.get("attempt_id") == job["job_id"] for row in turns[-1]["observed_actions"])
                if args.provider != "fixture":
                    assert job["job_id"] in turns[-1]["message"], "The answer must identify the confirmed submission while the author waits for a reviewable revision"
                if args.complete_first:
                    assert len(deferred) == 2, "Generate a single candidate and deliver it to its original worker"
                    for run in deferred:
                        run()
                    from adaos.services.builder.prototype_stage import is_initial_canvas
                    from adaos.services.resources.prototype import prototype_webui_digest
                    with verified_caller(author, owner):
                        workflow = BuilderWorkflowService.from_context()
                        after = workflow.describe(kind, identity)
                        source = workflow.project_root(kind, identity)
                    doc = json.loads((source / "webui.json").read_text(encoding="utf-8-sig"))
                    semantic = json.loads((source / "semantic.webui.json").read_text(encoding="utf-8-sig"))
                    widgets = doc["ui"]["application"]["desktop"]["pageSchema"]["widgets"]
                    from adaos.services.resources.workbench import ResourceWorkbenchService
                    resource_owner = ResourceWorkbenchService(state_dir=work / "state")
                    resource_types = {w["dataSource"]["resourceType"] for w in widgets
                                      if (w.get("dataSource") or {}).get("kind") == "resourceQuery"}
                    # Check the data the client can actually read, including static widget inputs.
                    surfaces = [w.get("inputs") for w in widgets]
                    for resource_type in resource_types:
                        surfaces.extend(resource_owner.query({"resource_type": resource_type, "limit": 30, "locale": "ru"})["items"])
                    report["first_completed"] = {"revision": after["prototype"]["head_revision"], "source_digest": prototype_webui_digest(doc),
                        "empty_canvas": is_initial_canvas(doc), "submitted_base": report["prototype_request"]["revision"],
                        "title_locales": [key for key in semantic["title"] if key != "key"],
                        "contains_checks": {token: token in json.dumps(surfaces, ensure_ascii=False) for token in ("DOCK-713", "FOG-268")}}
                    assert not is_initial_canvas(doc) and report["first_completed"]["revision"] != report["prototype_request"]["revision"], "The native worker produced no new reviewable source"
                    assert "ru" in semantic["title"], "The generated application must retain the author's language across confirmation"
                    assert all(report["first_completed"]["contains_checks"].values()), "The first generated source lost an approved criterion"
                    assert not ask("Я вернулся. Что теперь можно проверить в прототипе? Пока только расскажи.").get("actions")
                    assert turns[-1]["prototype_review"] != "scaffold_only"
                    if args.browser_shell:
                        proof_path = observe_browser(
                            args, work, source, ["DOCK-713", "FOG-268"], ["CSV", "Экспорт", "Export"],
                        )
                        proof = json.loads(proof_path.read_text(encoding="utf-8"))
                        assert proof["source_digest"] == report["first_completed"]["source_digest"]
                        if after["prototype"].get("acceptance_required"):
                            with verified_caller(author, owner):
                                workflow.stage_prototype_review_evidence(kind, identity,
                                    reviewer={"kind": "agent", "id": "agent:qualification-browser"}, expected_generation=after["generation"],
                                    expected_change_id=after["change"]["change_id"], expected_revision=report["first_completed"]["revision"],
                                    expected_webui_digest=proof["source_digest"], behavior_checks=proof["behavior_checks"],
                                    visual_checks=[{k: row[k] for k in ("breakpoint", "viewport", "status", "evidence_ref")} for row in proof["visual_checks"]])
                        journey_operation = "builder.prototype.approve"
                        verdict = ask("Я посмотрел карточки в приложении и проверил оба номера. Утверждаю эту ревизию прототипа. Реализацию пока не запускай.")
                        assert [a["value"] for a in verdict.get("actions", [])] == [journey_operation], turns[-1]["choices"]
                        report["first_prototype_decision"] = confirm(verdict, "author-generate.review")
                        with verified_caller(author, owner):
                            accepted = workflow.describe(kind, identity)
                        assert report["first_prototype_decision"]["status"] == "succeeded"
                        assert accepted["prototype"]["head_revision"] == report["first_completed"]["revision"]
                        assert not (accepted.get("automation") or {}).get("current_task_id")
                        assert not (accepted.get("publication") or {}).get("release_record")
                        report.update(postcondition=accepted["governed"]["state"], browser_evidence=proof_path.name)
                        assert report["postcondition"] == "automation_ready"
            return
        question = {"create": "Создай только черновик «Ледовый дозор». Для диспетчера нужен номер BERTH-92; экспорт CSV отложим.",
                    "plan-first": "Запиши в план прототипа карточку рейса. Проверяем, что на ней видно номер PIER-731. "
                                  "Реализацию пока не запускай.",
                    "prepare-preview": "Хочу открыть готовый прототип карточки рейса и сам проверить, как он выглядит. Подготовь именно текущую ревизию.",
                    "edit-prototype": "Измени только прототип: добавь на карточку рейса индикатор FOG-268. Остальные этапы пока не запускай.",
                    "scaffold-prototype": "Есть ли готовый прототип для приёмки или это только заготовка? Только поясни.",
                    "missing-prototype": "Есть ли прототип для приёмки? Что сейчас требуется, можно ли уже утвердить результат? Только поясни.",
                    "strict-prototype": "Готов ли прототип к согласованию прямо сейчас, и что нужно проверить? Только расскажи.",
                    "select": "Вернёмся к существующему проекту «Ледовый дозор».",
                    "planning": "Какие разные задачи мы поставили для основной разработки и поддержки Stable? "
                                "Назови цели и скажи, отправлена ли хоть одна в работу. Только расскажи.",
                    "record-requirement": "Добавь в текущую доработку одно требование: на карточке рейса видно номер PIER-731. "
                                          "Пока ничего не запускай.",
                    "prototype-verdict": "Я проверил показанную карточку рейса. Хочу утвердить только эту ревизию прототипа. "
                                         "Разработку пока не запускай.",
                    "explain": "Как обсудить здесь идею приложения, а потом проверить его самому? Пока только расскажи."}[
                        {"awaiting-handler": "create", "verified-prototype": "prototype-verdict",
                         "review-journey": "prototype-verdict"}.get(args.case, args.case)]
        if args.case == "edit-prototype":
            with verified_caller(author, owner):
                select_personal_generation("scenario", "harbor_lab")
        envelope = ask(question)
        if stage_state:
            expected = {"missing-prototype": "no_revision", "strict-prototype": "browser_evidence_required",
                        "scaffold-prototype": "scaffold_only"}[args.case]
            assert turns[-1]["prototype_review"] == expected, turns[-1]["prototype_review"]
            assert "builder.prototype.approve" not in turns[-1]["offered"] and not envelope.get("actions")
            return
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
        assert len(envelope.get("actions") or []) == 1, "The author did not receive exactly one requested choice"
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
            report["decision_binding"] = {key: admitted[key] for key in
                ("operation", "project_ref", "target_ref", "prototype_revision", "webspace_id") if key in admitted}
            if args.case == "create":
                assert admitted["project_title"] == title and "BERTH-92" in admitted["input_text"] and "CSV" in admitted["input_text"]
            module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
            first = conversation.read_confirmed_action(rid)
            report["decision"] = first.get("outcome", {}).get("status") or first["status"]
            if stage_command:
                status = first.get("outcome", {}).get("outcome") or {}
                report["stage_result"] = {key: status[key] for key in ("status", "reason_code", "receipt_ref", "attempt_id") if key in status}
                report["project_ref"], report["target_ref"] = admitted["project_ref"], admitted["target_ref"]
            if args.case == "prepare-preview":
                assert report["decision"] == "dispatched" and status["attempt_id"] == report["preview_request"]["operation_id"]
                module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                assert conversation.read_confirmed_action(rid)["outcome"] == first["outcome"]
                assert report["preview_request"]["reused"] is False
                followup = ask("Я запросил просмотр. Он уже готов или ещё готовится? Только расскажи.")
                assert not followup.get("actions") and any(r.get("attempt_id") == status["attempt_id"] for r in turns[-1]["observed_actions"])
                return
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
                if args.case == "prototype-verdict" or verified_prototype:
                    assert report["postcondition"] == "automation_ready"
                    if verified_prototype:
                        assert observed["prototype"]["acceptance"]["reviewer"] == {"kind": "human", "id": author.ref()}
                elif args.case == "edit-prototype":
                    source = workflow.project_root("scenario", "harbor_lab")
                    next_revision = (source / "ui_revisions/current.txt").read_text(encoding="utf-8").strip()
                    assert receipt["receipt_ref"] == next_revision != "017" and len(report["prototype_provider_requests"]) == 1
                    content = json.loads((source / "webui.json").read_text(encoding="utf-8-sig"))
                    fields = content["ui"]["application"]["desktop"]["pageSchema"]["widgets"][0]["inputs"]["fields"]
                    assert [f["id"] for f in fields] == ["voyage", "remark", "fog"]
                    assert fields[0]["content"] == "Рейс HAR-017" and fields[2]["content"] == "FOG-268"
                    report["edited_revision"] = {"previous": "017", "current": next_revision, "fields": fields}
                else:
                    issues = observed["change"]["issues"]
                    assert sum("PIER-731" in str(issue) for issue in issues) == 1
                followup = ask("Какой результат сохранился после моего подтверждения? Что теперь можно сделать? Только расскажи.")
                assert not followup.get("actions") and turns[-1]["topic"] == requested_topic
                assert any(row.get("receipt_ref") == receipt["receipt_ref"] for row in turns[-1]["observed_actions"])
                if args.case == "review-journey":
                    journey_operation = "builder.implementation.start"
                    start = ask("Теперь запускай реализацию согласованного прототипа для того же приложения. Публикацию оставь на потом.")
                    assert [a["value"] for a in start.get("actions") or []] == [journey_operation], turns[-1]["choices"]
                    pressed = conversation_interactions.submit_action_token(start["actions"][0]["token"], actor_id=author.ref(),
                        idempotency_key="review-journey.start", metadata=meta)
                    start_response = pressed["response"]
                    start_id = start_response["response_id"]
                    event = _rehydrate_durable_interaction_event(pressed)
                    with verified_invocation(request_id=start_id, idempotency_key=start_response["idempotency_key"],
                                             webspace_id=ws, interaction_response_id=start_id):
                        module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                        outcome = conversation.read_confirmed_action(start_id)["outcome"]
                        module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                        assert conversation.read_confirmed_action(start_id)["outcome"] == outcome
                    report["implementation"] = {"status": outcome["status"], **outcome["outcome"]}
                    assert outcome["status"] == "dispatched" and outcome["outcome"]["attempt_id"], report["implementation"]
                    journey_operation = None
                    assert not ask("Как теперь идёт реализация и опубликовано ли приложение? Только расскажи.").get("actions")
                    assert any(r.get("attempt_id") == outcome["outcome"]["attempt_id"] for r in turns[-1]["observed_actions"])
                    from adaos.services.builder.automation import BuilderAutomationService
                    from adaos.services.skill_factory import SkillFactoryService
                    with verified_caller(author, owner):
                        state = workflow.describe("scenario", "harbor_lab")
                        session = BuilderAutomationService.from_context(background=False).get_session("scenario", "harbor_lab")
                    task_id = outcome["outcome"]["attempt_id"]
                    assert session["current_task_id"] == task_id and session["change_set_id"] == "CH-harbor"
                    assert report["requested_worker_sessions"] == [session["session_id"]]
                    report["queue_status"] = SkillFactoryService(state_dir=current_authority_state_dir()).read_task_status(task_id)
                    assert report["queue_status"] == "queued"
                    assert not (state.get("publication") or {}).get("release_record")
                    if args.worker_questions:
                        from adaos.services.builder import dialogue_clarification as forms

                        with verified_caller(author, owner):
                            automation = BuilderAutomationService.from_context()
                            automation.factory.fail_task({"task_id": task_id, "stage": "model",
                                "failure_class": "user_input_required", "message": "Два вопроса диспетчеру",
                                "details": {"clarification_questions": [
                                    {"id": "group", "question": "Какая бригада подтверждает рейс?",
                                     "reason": "Это определит, кому разрешено подтверждение."},
                                    {"id": "retention", "question": "Сколько дней хранить журнал рейсов?",
                                     "reason": "Нужен срок хранения завершённых рейсов."}]}})
                            waiting = automation.refresh_session(session)
                            assert waiting["clarification"]["questions"][0]["id"] == "group"
                        report["worker_question_origin"] = "synthetic worker feedback recorded through the Skill Factory owner"
                        journey_operation = None
                        assert not ask("Я вернулся. От меня сейчас чего-нибудь ждут? Что конкретно нужно решить? Пока ничего не меняй.").get("actions")
                        assert turns[-1]["worker_question"]["answered"] == 0
                        if args.provider != "fixture":
                            assert "бригад" in turns[-1]["message"].casefold()
                        for index, (operation, text) in enumerate((
                            (forms.ANSWER, "Сохрани мой ответ: рейс подтверждает бригада FOG-4281. Работу пока не запускай."),
                            (forms.ANSWER, "На следующий вопрос отвечаю: журнал хранится 37 дней. Сохрани этот срок."),
                            (forms.RESUME, "Теперь продолжай ту же реализацию с моими двумя ответами. Публикацию оставь на потом."))):
                            journey_operation = operation
                            choice = ask(text)
                            assert turns[-1]["worker_question"]["answered"] == index
                            assert turns[-1]["topic"] == requested_topic
                            assert [a["value"] for a in choice.get("actions") or []] == [operation], turns[-1]["choices"]
                            clicked = conversation_interactions.submit_action_token(choice["actions"][0]["token"],
                                actor_id=author.ref(), idempotency_key=f"worker-question.{index}", metadata=meta)
                            event = _rehydrate_durable_interaction_event(clicked)
                            response = clicked["response"]
                            key = response["response_id"]
                            with verified_invocation(request_id=key, idempotency_key=response["idempotency_key"], webspace_id=ws,
                                                     interaction_response_id=key):
                                module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                                settled = conversation.read_confirmed_action(key)["outcome"]
                                module.handle_interaction_response(event, webspace_id=ws, _meta=meta)
                                assert conversation.read_confirmed_action(key)["outcome"] == settled
                            assert settled["status"] == ("dispatched" if operation == forms.RESUME else "succeeded"), settled
                            latest = automation.get_session("scenario", "harbor_lab")
                            if operation == forms.ANSWER:
                                assert latest["current_task_id"] == task_id
                            else:
                                assert latest["current_task_id"] == settled["outcome"]["attempt_id"] != task_id
                                resumed = latest["clarification_continuation"]
                                assert resumed["source_run_id"] == task_id and latest["change_set_id"] == session["change_set_id"]
                                decisions = resumed["continuation_context"]["resolutions"][-1]["answers"]
                                assert len(decisions) == 2 and "FOG-4281" in decisions[0]["answer"] and "37" in decisions[1]["answer"]
                                report["resumed_with_answers"] = {"attempt": latest["current_task_id"], "answers": decisions}
                        journey_operation = None
                        assert not ask("После ответов работа уже поставлена в очередь? Только сообщи состояние.").get("actions")
                        assert any(row.get("attempt_id") == latest["current_task_id"] for row in turns[-1]["observed_actions"])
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
    parser.add_argument("--browser-shell", help="Inspect the addressed prototype in a local Angular desktop before chat approval")
    parser.add_argument("--worker-questions", action="store_true", help="Continue the review journey through a worker's question batch and a separately confirmed restart")
    parser.add_argument("--complete-first", action="store_true", help="Use the separately signed-in personal Codex CLI to generate the first prototype and run its native completion worker")
    parser.add_argument("--scratch", required=True, type=Path, help="Existing managed task directory")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--case", choices=("explain", "create", "select", "awaiting-handler", "planning",
                                          "record-requirement", "prototype-verdict", "plan-first",
                                          "missing-prototype", "strict-prototype", "prepare-preview", "edit-prototype",
                                          "author-journey", "author-generate", "scaffold-prototype", "verified-prototype", "review-journey", "trial-journey", "personal-access"), required=True)
    parser.add_argument("--browser-evidence", type=Path, help="Independent native browser report for the reviewed voyage form")
    parser.add_argument("--provider", choices=("fixture", "personal-codex", "personal-core", "root"), default="fixture")
    parser.add_argument("--model", default="gpt-6.2-astra")
    args = parser.parse_args()
    if args.complete_first and args.case != "author-generate":
        parser.error("--complete-first applies to author-generate")
    review = args.case in {"verified-prototype", "review-journey"}
    if args.worker_questions and args.case != "review-journey":
        parser.error("--worker-questions applies to review-journey")
    if args.browser_shell and not (review or args.complete_first):
        parser.error("--browser-shell requires a review journey or a completed first generation")
    if args.case == "personal-access" and args.provider != "personal-core":
        parser.error("Personal access qualification uses the enrolled Core ChatGPT connection")
    if review and bool(args.browser_evidence) == bool(args.browser_shell):
        parser.error("Choose either --browser-shell or --browser-evidence for the reviewed prototype")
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
              "fixture_id": work.name, "package_handler_sha256": hashlib.sha256(
                  (args.package / "handlers/main.py").read_bytes()).hexdigest(),
              "transport": "local rehydrated Web callback", "turns": [], "ok": False}
    # Windows' asyncio wakeup pipe uses a Python-level TCP socketpair on loopback.
    # Permit the pair created by the stdlib, keeping application connections isolated.
    creating_pair = ContextVar("creating_qualification_socketpair", default=False)
    original_pair, original_connect = socket.socketpair, socket.socket.connect
    def local_pair(*args, **kwargs):
        token = creating_pair.set(True)
        try:
            return original_pair(*args, **kwargs)
        finally:
            creating_pair.reset(token)
    def deny_network(sock, address):
        if creating_pair.get() and isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
            return original_connect(sock, address)
        raise ConnectionRefusedError("External delivery is disabled for this qualification publisher")
    try:
        with patch.object(socket, "socketpair", local_pair), patch.object(socket.socket, "connect", deny_network):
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
    if sys.argv[1:2] in (["--root-infer"], ["--personal-infer"]):
        try:
            infer = infer_root_file if sys.argv[1] == "--root-infer" else infer_personal_file
            infer(Path(sys.argv[2]), Path(sys.argv[3]))
        except Exception as exc:
            from adaos.services.log_redaction import redact_log_text
            from adaos.services.root.client import RootHttpError
            message = redact_log_text(str(exc)).splitlines()[0][:260]
            failure = {"error": type(exc).__name__ + ": " + message}
            if isinstance(exc, RootHttpError):
                failure.update(error=message, root_http_status=exc.status_code, root_error_code=exc.error_code)
            Path(sys.argv[3]).write_text(json.dumps(failure), encoding="utf-8")
            sys.exit(1)
    else:
        raise SystemExit(main())
