"""Generate both reviewed workspace archetypes via a signed-in subscription.

Use the ordinary native registry prompt assembly, Core TaskSpec interpretation,
PersonalBuilderJobs input admission and durable AI attempts, with an explicit
qualification-only AIProvider for the already signed-in Codex CLI. No account
credentials are read/exported, no paid API fallback, tools, external owner
commands, product installation or publication. The reviewed input contains
requirements and layout, not a retained semantic candidate. Preserve actual
model output and compiler/admission failures, including unsuccessful attempts.

Run only with authorization to use the existing ChatGPT subscription. Output
must be beneath a managed task directory, separate from the normal runtime.
"""
from __future__ import annotations

import argparse
import copy
import hashlib
import ipaddress
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import traceback
from pathlib import Path

from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

# The acceptance oracle is specified independently of the generated candidate.
# Stable identifiers are part of the reviewed task, not a JSON payload to copy.
TASKS = {
    "builder": {
        "instruction": "Create a fixture-only Builder review workspace for a conference translation application, with conversation, exact edition inspection, observed verification and a clearly unavailable external approval.",
        "acceptance": [
            ("conversation", "In dialogue use builder-dialogue, with two messages (user asks for conference translation, assistant says Private Alpha is being checked and no release made). Preserve a locally editable unsent draft."),
            ("edition-summary", "In result use builder-authority. Distinguish Working revision:work-r2, Desktop revision:old-r1, Public Beta v0.1.0 and Public Stable v0.1.1. These are illustrative fixture facts, not deployment."),
            ("editions", "In result, editions is a List with exact Details: artifact-old-r1 (Private Beta v0.1.0, Desktop, trial completed, eligible but not current, revision:old-r1, trial verdict evidence); artifact-work-r2 (Private Alpha v0.2.0, working, verification running, eligible and current, revision:work-r2, check receipt); artifact-future-r3 (Private Stable unavailable, neither eligible nor current, revision:future-r3, no evidence). Initially inspect artifact-work-r2. Inspecting old must not change current."),
            ("verification", "In result use builder-operation: operation-work-r2 revision 2, running, 1 of 3 checks; compile completed, verify running, review pending. builder-metric shows 1 check completed of 3, not revenue."),
            ("professional", "In inspector use builder-pro with illustrative source and permission evidence and unavailable Preview/Trial bindings. In commands use builder-next with honest unavailable real owner acceptance and invitation. No executable owner command."),
        ],
        "inspection": "editions", "presentation": "list",
        "records": {
            "artifact-old-r1": ("revision:old-r1", False, True),
            "artifact-work-r2": ("revision:work-r2", True, True),
            "artifact-future-r3": ("revision:future-r3", False, False),
        },
        "initial": "artifact-work-r2", "followup": "artifact-old-r1",
        "operations": {"builder-operation": ("operation-work-r2", 2, "running")},
        "metric": ("builder-metric", 1),
        "other": {"builder-dialogue": ("ui.chat", "dialogue"), "builder-authority": ("static.markdown", "result"),
                  "builder-pro": ("static.markdown", "inspector"), "builder-next": ("static.markdown", "commands")},
    },
    "pm": {
        "instruction": "Create a fixture-only product manager workspace coordinating independent application and site creation toward the first qualified user, with persistent dialogue, exact result inspection, parallel operation observation and unavailable external acceptance.",
        "acceptance": [
            ("conversation", "In dialogue use pm-dialogue, with two messages (user asks for a first-customer demonstration, assistant says Builder and Site Studio run independently and video marketing is optional). Preserve a locally editable unsent draft."),
            ("goal", "In goal use pm-goal: a first qualified user, demonstration not commercial revenue."),
            ("executors", "In result, executors is Cards with exact Details: executor-site (Site Studio, ready for review, eligible not current, site:landing/rev-12, criterion offer and contact); executor-app (Builder, running, eligible and current, application:demo/rev-9, criterion multilingual workflow); executor-video (optional Video marketing, input required, neither eligible nor current, video:not-bound, no evidence). Initially inspect executor-app. Inspecting Site Studio cannot change Builder's operation."),
            ("parallel", "In result use pm-operation for operation-build-9 revision 9 running, pm-site-operation for operation-site-12 revision 12 completed; independent observations, not one combined executor. pm-metric shows 3 observed executors, not revenue."),
            ("review", "In commands use pm-next as feedback.taskProgress (id external-acceptance-unbound, revision 0, status unknown, no progress or stages). Message: External acceptance unavailable; no owner decision is bound; payment and publication unavailable. Bind the representative state to this distinct fixture observation, not Markdown or an active executor. No executable owner command."),
        ],
        "inspection": "executors", "presentation": "cards",
        "records": {
            "executor-site": ("site:landing/rev-12", False, True),
            "executor-app": ("application:demo/rev-9", True, True),
            "executor-video": ("video:not-bound", False, False),
        },
        "initial": "executor-app", "followup": "executor-site",
        "operations": {"pm-operation": ("operation-build-9", 9, "running"),
                       "pm-site-operation": ("operation-site-12", 12, "completed")},
        "metric": ("pm-metric", 3),
        "other": {"pm-dialogue": ("ui.chat", "dialogue"), "pm-goal": ("static.markdown", "goal"),
                  "pm-next": ("feedback.taskProgress", "commands")},
        "unbound_decision": ("pm-next", "external-acceptance-unbound"),
    },
    "museum": {
        "instruction": "Create an isolated exhibit-installation readiness workspace for a small museum. The conservator coordinates mounting, lighting, crate inspection and an unavailable audio-guide check before handoff. Show independent exact evidence and a clearly unavailable external handoff decision.",
        "acceptance": [
            ("notes", "In dialogue use museum-dialogue with two bilingual messages: preparator asks to review the gallery installation; conservator says mounting continues independently of lighting repair. Keep a locally editable unsent draft."),
            ("exhibits", "In result use exhibits as Cards with exact Details and four records: crate-intake (eligible, not current, crate:sealed/r1, intake receipt); gallery-plan (eligible, current, gallery:layout/r3, signed plan); light-test (eligible, not current, lighting:test/r4, failed test evidence); audio-guide (unavailable, not eligible/current, audio:unbound, no evidence). Initially inspect gallery-plan; inspect light-test without changing current."),
            ("conditions", "In result show two independent TaskProgress fixtures: museum-mount, id mounting-17, revision 17, running; museum-light, id lighting-4, revision 4, failed. museum-metric reports 2 observed readiness checks, not sales. No real external operation."),
            ("handoff", "In goal use museum-goal to summarize the opening handoff and independent conservator verification. In commands use museum-next TaskProgress id handoff-unbound revision 0 unknown, no progress/stages. Its message says external handoff decision unavailable. Bind any representative state to this distinct typed fixture, not a fake owner. No executable command."),
        ],
        "inspection": "exhibits", "presentation": "cards",
        "records": {
            "crate-intake": ("crate:sealed/r1", False, True),
            "gallery-plan": ("gallery:layout/r3", True, True),
            "light-test": ("lighting:test/r4", False, True),
            "audio-guide": ("audio:unbound", False, False),
        },
        "initial": "gallery-plan", "followup": "light-test",
        "operations": {"museum-mount": ("mounting-17", 17, "running"), "museum-light": ("lighting-4", 4, "failed")},
        "metric": ("museum-metric", 2),
        "other": {"museum-dialogue": ("ui.chat", "dialogue"), "museum-goal": ("static.markdown", "goal"),
                  "museum-next": ("feedback.taskProgress", "commands")},
        "unbound_decision": ("museum-next", "handoff-unbound"),
        "include_preview": False,
    },
}

def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

def read(path):
    return json.loads(path.read_text(encoding="utf-8"))

def sha(value):
    return hashlib.sha256(value).hexdigest()

def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

def require(value, message):
    if not value:
        raise ValueError(message)

class CodexSubscriptionProvider:
    """Closed text/JSON-schema provider, only for an isolated qualification."""
    def __init__(self, series, run_id, model):
        from adaos.e2e.request_budget import RequestBudget
        self.series, self.run_id, self.model = series, run_id, model
        self.budget = RequestBudget(series / "subscription-attempts.sqlite3", maximum=32, limits={"native": 32})
        self.executable = shutil.which("codex")
        if not self.executable:
            raise RuntimeError("Codex CLI not found")
        # Remove API-key and connection overrides, while allowing the existing
        # locally signed-in subscription to be used by the CLI itself.
        self.env = {key: value for key, value in os.environ.items() if not (
            key.upper().startswith("ADAOS_") or key.upper() in {
                "OPENAI_API_KEY", "CODEX_API_KEY", "OPENAI_BASE_URL", "OPENAI_API_BASE",
                "OPENAI_ORGANIZATION", "OPENAI_PROJECT", "ANTHROPIC_API_KEY"
            })}
        status = subprocess.run([self.executable, "login", "status"], env=self.env, capture_output=True, timeout=20)
        require(status.returncode == 0 and b"chatgpt" in (status.stdout + status.stderr).lower(),
                "A signed-in existing ChatGPT subscription is required")
        self.binding = "qualification:existing-codex-subscription:" + run_id

    def binding_ref(self): return self.binding
    def status(self): return {"status": "connected", "binding_ref": self.binding, "transport": "codex_subscription_qualification"}
    def models(self, refresh=False): return [{"id": self.model}]

    def stream(self, model, inputs, instructions, cancelled, **options):
        from adaos.services.ai.chatgpt import AccountError
        require(model == self.model and options.get("expected_binding") == self.binding, "Unexpected provider selection")
        format = (options.get("text") or {}).get("format") or {}
        require(format.get("type") == "json_schema" and format.get("strict") is True and not options.get("web_search"),
                "Qualification requires a strict text schema and no web/tool egress")
        effort = options.get("reasoning_effort") or "low"
        require(effort in {"low", "medium", "high", "xhigh", "max"}, "Unexpected reasoning control")
        if cancelled.is_set(): return
        packet = {"model": model, "instructions": instructions, "inputs": inputs,
                  "reasoning_effort": effort, "text": options["text"]}
        # Explicit role boundaries: this is the actual normalized Core input,
        # delivered as a text-only request through the independent CLI.
        prompt = "\n\n".join([instructions, *(row["content"] for row in inputs)])
        ordinal = self.budget.reserve("native", self.run_id + ":" + sha(canonical(packet)))
        directory = self.series / "attempts" / f"{ordinal:03d}"
        directory.mkdir(parents=True, exist_ok=False)
        write(directory / "normalized-request.json", packet)
        (directory / "delivered-prompt.txt").write_bytes(prompt.encode("utf-8"))
        schema, answer = directory / "candidate-schema.json", directory / "candidate.json"
        write(schema, format["schema"])
        options["on_wire_request"]({"transport": "existing_codex_cli_subscription", "ordinal": ordinal,
            "normalized_input_sha256": sha(canonical(packet)), "prompt_sha256": sha(prompt.encode("utf-8")),
            "schema_sha256": sha(canonical(format["schema"]))})
        command = [self.executable, "-a", "never", "exec", "--ephemeral", "--ignore-user-config",
                   "--skip-git-repo-check", "-s", "read-only", "--disable", "shell_tool", "--disable", "apps",
                   "--disable", "multi_agent", "-m", model, "-c", f'model_reasoning_effort="{effort}"',
                   "-c", 'approval_policy="never"', "-c", 'web_search="disabled"', "--json", "--output-schema", str(schema.resolve()),
                   "-o", str(answer.resolve()), "-"]
        started = time.monotonic()
        print(json.dumps({"provider_attempt": ordinal, "schema": format.get("name"),
                          "model": model, "prompt_bytes": len(prompt.encode("utf-8"))}), flush=True)
        try:
            # No retry on a timeout or ambiguous completion. The durable
            # reservation remains consumed and the exact primary input retained.
            result = subprocess.run(command, input=prompt.encode("utf-8"), cwd=directory, env=self.env,
                                    capture_output=True, timeout=540)
        except subprocess.TimeoutExpired as exc:
            (directory / "events.jsonl").write_bytes(exc.stdout or b"")
            (directory / "provider.stderr").write_bytes(exc.stderr or b"")
            self.budget.observe(ordinal, status="timeout_unknown")
            raise AccountError("qualification_codex_timeout_unknown") from exc
        (directory / "events.jsonl").write_bytes(result.stdout)
        (directory / "provider.stderr").write_bytes(result.stderr)
        events = []
        for line in result.stdout.decode("utf-8", errors="replace").splitlines():
            try: events.append(json.loads(line))
            except ValueError: continue
        completed = [row for row in events if row.get("type") == "turn.completed"]
        thread = next((row.get("thread_id") for row in events if row.get("type") == "thread.started"), None)
        usage = (completed[-1].get("usage") or {}) if completed else {}
        observed = {key: usage[key] for key in ("input_tokens", "output_tokens") if type(usage.get(key)) is int}
        if type(usage.get("cached_input_tokens")) is int:
            observed["input_tokens_details"] = {"cached_tokens": usage["cached_input_tokens"]}
        if type(usage.get("reasoning_output_tokens")) is int:
            observed["output_tokens_details"] = {"reasoning_tokens": usage["reasoning_output_tokens"]}
        if len(observed) >= 2 and all(key in observed for key in ("input_tokens", "output_tokens")):
            observed["total_tokens"] = observed["input_tokens"] + observed["output_tokens"]
        options["on_usage"](observed)
        tools = [row for row in events if str(row.get("type", "")).startswith("item.") and
                 (row.get("item") or {}).get("type") in {"command_execution", "mcp_tool_call", "web_search",
                                                       "file_change", "collab_tool_call"}]
        error_text = (result.stdout + result.stderr).decode("utf-8", errors="replace").lower()
        limit = any(token in error_text for token in ("usage limit", "usage_limit", "rate limit", "rate_limit", "extra credits"))
        ok = result.returncode == 0 and answer.is_file() and bool(completed) and not tools
        outcome = "completed" if ok else ("subscription_limit" if limit else "provider_failed")
        self.budget.observe(ordinal, job_id=thread, status=outcome)
        write(directory / "receipt.json", {"ordinal": ordinal, "status": outcome, "exit_code": result.returncode,
              "model": model, "thread_id": thread, "usage": usage, "elapsed_seconds": round(time.monotonic()-started, 3),
              "unexpected_tool_events": len(tools), "answer_sha256": sha(answer.read_bytes()) if answer.is_file() else None})
        if not ok: raise AccountError("qualification_codex_" + outcome)
        if not cancelled.is_set(): yield answer.read_text(encoding="utf-8")

def museum_interface():
    """Independent held-out layout, written without a reference candidate."""
    def label(en, ru):
        return {"en":en,"ru":ru}
    def region(identity, role, priority, scroll, preferred=None, minimum=None, grow=0):
        return {"id":identity,"role":role,"priority":priority,"scroll":scroll,"wide":"pane","compact":"stack",
                "min_px":minimum,"preferred_px":preferred,"max_px":None,"grow":grow}
    def group(identity, area, title, kind, members, *, columns=None, expanded=None):
        return {"id":identity,"region_ref":area,"title":title,"layout":kind,"gap":"md","columns":columns,
                "expanded":expanded,"members":[{"ref":"surface:"+member,"slot":"body"} for member in members]}
    regions=[region("toolbar","toolbar",60,"none"),region("result","main",100,"region",660,280,1),
             region("dialogue","detail",70,"region",320,245),region("goal","detail",60,"region",300,240),
             region("commands","commands",90,"none")]
    modes=[
        {"id":"setup","label":label("Installation","Монтаж экспозиции"),"region_refs":["toolbar","result","dialogue","commands"]},
        {"id":"handoff","label":label("Handoff review","Проверка готовности к передаче"),"region_refs":["toolbar","result","goal","commands"]},
        {"id":"all","label":label("Full view","Полный вид"),"region_refs":["toolbar","result","dialogue","goal","commands"]},
    ]
    groups=[
        group("exhibit-evidence","result",label("Exhibit evidence","Свидетельства готовности экспозиции"),"section",["exhibits"]),
        group("readiness-checks","result",label("Independent checks","Независимые проверки"),"grid",["museum-mount","museum-light","museum-metric"],columns=2),
        group("handoff-notes","goal",label("Handoff conditions","Условия передачи экспозиции"),"disclosure",["museum-goal"],expanded=False),
    ]
    caps=["feedback.taskProgress","static.markdown","ui.chat","ui.list","visual.metricTile"]
    return {"schema":"adaos.builder.interface_context.v1","authority":"accepted_design_contract","surface":"workspace",
        "viewports":[{"id":"wide","viewport_width_px":1440,"shell_reserved_px":0,"page_gutter_px":16,"usable_width_px":1408,"region_gap_px":8},
                     {"id":"compact","viewport_width_px":390,"shell_reserved_px":0,"page_gutter_px":12,"usable_width_px":366,"region_gap_px":6}],
        "layout":{"pattern":"workbench","density":"comfortable","content_width":"fluid","scroll":"regions","regions":regions,
            "workspace":{"mode_switcher":{"region_ref":"toolbar","initial_mode":"setup","modes":modes},"groups":groups,
                "compact_peers":{"id":"exhibit-work","default_region_ref":"result","members":[
                    {"region_ref":"result","label":label("Checklist","Проверки")},
                    {"region_ref":"dialogue","label":label("Notes","Заметки")},
                    {"region_ref":"goal","label":label("Handoff","Передача")}]}}},
        "initial_selection":None,"capability_refs":caps,"functional_surface_refs":caps,"functional_only":True,"acceptance":[]}


def reviewed_task(name, project_ref):
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    spec = TASKS[name]
    # Only the previously reviewed interface contract is consumed. The
    # retained candidate and generated artifacts are not supplied to the model.
    design = (museum_interface() if name=="museum" else
        read(ROOT / "tests/fixtures/composable_workspaces" / f"{name}.brief.json")["interface_context"])
    design["acceptance"] = [{"id": identity, "kind": "interaction", "statement": statement}
                            for identity, statement in spec["acceptance"]]
    if spec.get("include_preview",True):
        # A reviewed explicit nonready Preview slot, never real owner readiness.
        identity = f"{name}-preview-slot"
        group = next(row for row in design["layout"]["workspace"]["groups"] if row["region_ref"] == "result")
        group["members"].append({"ref": "surface:" + identity, "slot": "body"})
        design["functional_surface_refs"].append("visual.workspacePreview")
        design["capability_refs"].append("visual.workspacePreview")
        design["acceptance"].append({"id": "preview", "kind": "interaction",
            "statement": f"In result use {identity} as an explicitly not_selected Preview fixture, never invent a target or live readiness. Use bilingual English/Russian text everywhere."})
    intent = capture_intent(spec["instruction"], locale="en", project_ref=project_ref,
        source={"kind": "chat", "ref": "native-workspace-qualification"})
    return intent, compile_prototype_brief(intent, interface_context=design)

def oracle(name, result, brief, *, selected=None):
    spec = TASKS[name]
    doc = result["semantic_document"]
    require(doc["layout"] == brief["interface_context"]["layout"], "Reviewed layout changed")
    require(not any(doc[key] for key in ("resources", "views", "commands", "relationships")), "Fixture gained CRUD or effect authority")
    surfaces = {row["id"]: row for row in doc["capability_surfaces"]}
    expected = {**spec["other"], spec["inspection"]: ("ui.list", "result"),
                **{key: ("feedback.taskProgress", "result") for key in spec["operations"]},
                spec["metric"][0]: ("visual.metricTile", "result")}
    if spec.get("include_preview",True):
        expected[name+"-preview-slot"]=("visual.workspacePreview","result")
    require(set(surfaces) == set(expected), f"Different surface inventory: {sorted(surfaces)}")
    for identity, (capability, region) in expected.items():
        row = surfaces[identity]
        require((row["capability_ref"], row["region_role"], row["binding_mode"]) == (capability, region, "fixture"),
                f"Unexpected binding/region: {identity}")
    collection = surfaces[spec["inspection"]]
    require(collection["presentation"] == spec["presentation"], "Different collection presentation")
    require(collection["fixture"]["initial_selection_ref"] == (selected or spec["initial"]), "Different local selection")
    records = {item["id"]: (item["reference"], item["current"], item["eligible"]) for item in collection["fixture"]["items"]}
    require(records == spec["records"], f"Exact fixture identity/eligibility/current not preserved: {records}")
    require(all((item["evidence"] is not None) == item["eligible"] for item in collection["fixture"]["items"]), "Evidence for unavailable or missing eligible item")
    for identity, observation in spec["operations"].items():
        task = surfaces[identity]["fixture"]
        require((task["id"], task["revision"], task["status"]) == observation, f"Different operation observation: {identity}")
    if "unbound_decision" in spec:
        identity, task_id = spec["unbound_decision"]
        decision = surfaces[identity]["fixture"]
        require((decision["id"], decision["revision"], decision["status"], decision["progress"], decision["stages"]) ==
                (task_id, 0, "unknown", None, []), "Unbound decision falsely claims active/settled owner work")
        require(decision["message"] is not None and "unavailable" in decision["message"]["en"].lower(),
                "Missing explicit unavailable decision")
        from adaos.services.builder.prototype_context import prototype_state_requirements
        for state in prototype_state_requirements(brief):
            if state.get("id"):
                binding = next(row for row in doc["requirement_bindings"] if row["requirement_ref"] == state["id"])
                require("surface:" + identity in binding["semantic_refs"], "Representative state not bound to exact decision observation")
    if name == "builder":
        stages = surfaces["builder-operation"]["fixture"]
        require((stages["progress"]["completed"], stages["progress"]["total"]) == (1, 3), "Different verification progress")
        require({row["id"]: row["status"] for row in stages["stages"]} ==
                {"compile": "completed", "verify": "running", "review": "pending"}, "Different verification stages")
    require(surfaces[spec["metric"][0]]["fixture"]["value"] == spec["metric"][1], "Different fixture metric")
    require(surfaces[name+"-dialogue"]["proof"]["message_count"] == 2, "History differs")
    if spec.get("include_preview",True):
        require(surfaces[name+"-preview-slot"]["fixture"] == {"status": "not_selected"}, "Preview falsely implies authority")
    require(not doc.get("capability_gaps"), "Unresolved reference capability gap")
    return {"status": "passed", "surface_ids": sorted(surfaces), "selection": selected or spec["initial"],
            "current": next(key for key, value in records.items() if value[1]),
            "operation_ids": sorted(spec["operations"]), "preview": "not_selected" if spec.get("include_preview",True) else "not_requested",
            "real_effects": 0}

def isolate_runtime(base):
    # No ambient Root/registry/API connections. The only external process is
    # the separately authorized subscription CLI with a stripped environment.
    for key in ("ADAOS_ROOT_TOKEN", "ADAOS_ROOT_LLM_TOKEN", "ADAOS_LLM_ROOT_TOKEN", "OPENAI_API_KEY",
                "ANTHROPIC_API_KEY", "ADAOS_AI_BRIDGE_URL", "ADAOS_AI_BRIDGE_TOKEN"):
        os.environ.pop(key, None)
    local = "http://127.0.0.1:1"
    os.environ.update(ADAOS_BASE_DIR=str(base), ADAOS_CREDENTIAL_VAULT_BACKEND="file",
        ADAOS_BUILDER_PROTOTYPE_MCP_ENABLED="0", ADAOS_API_BASE=local, ADAOS_ROOT_LLM_BASE_URL=local,
        ADAOS_LLM_ROOT_BASE_URL=local, ADAOS_ZONE_ID="lo", ADAOS_SUBNET_ID="cw-native-qualification",
        ADAOS_RUNTIME_TRANSITION_ROLE="active", ADAOS_RUNTIME_SHARED_STATE_WRITE_AUTHORIZED="1",
        ADAOS_TESTING="1", ENV_TYPE="dev", PIP_NO_INDEX="1", UV_OFFLINE="1")
    def local_address(value):
        if value in (None, "", "localhost", b"localhost"): return True
        try: return ipaddress.ip_address(value).is_loopback
        except ValueError: return False
    connect, connect_ex, resolve = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo
    def guarded_connect(sock, address):
        if isinstance(address, tuple) and not local_address(address[0]): raise OSError("qualification outbound socket denied")
        return connect(sock, address)
    def guarded_connect_ex(sock, address):
        if isinstance(address, tuple) and not local_address(address[0]): raise OSError("qualification outbound socket denied")
        return connect_ex(sock, address)
    def guarded_resolve(host, *args, **kwargs):
        if not local_address(host): raise OSError("qualification outbound DNS denied")
        return resolve(host, *args, **kwargs)
    socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo = guarded_connect, guarded_connect_ex, guarded_resolve
    from adaos.apps.bootstrap import init_ctx
    from adaos.services.settings import Settings
    ctx = init_ctx(Settings(base_dir=base, env_type="dev", profile="test", owner_id="cw-native-owner",
        subnet_id="cw-native-qualification", api_base=local, skills_monorepo_url=None, scenarios_monorepo_url=None))
    require(Path(ctx.paths.state_dir()).resolve().is_relative_to(base.resolve()), "Runtime escaped isolated base")
    return ctx

def authority_workflow(directory, project_ref, name, *, raw_activity=False):
    """Create an isolated editable Change, not an already accepted head."""
    from adaos.services.builder.workflow import BuilderWorkflowService
    identity = project_ref.partition(":")[2]
    scenarios, skills = directory / "authority-scenarios", directory / "authority-skills"
    root = scenarios / identity
    root.mkdir(parents=True)
    skills.mkdir()
    # A minimal ordinary initial canvas, not the target composition and not a
    # source revision. Core will own the first admitted generation publication.
    (root / "scenario.yaml").write_text(f"id: {identity}\nname: {identity}\ntype: desktop\nversion: 0.1.0\nui:\n  manifest: webui.json\ndepends: []\n", encoding="utf-8")
    write(root / "scenario.json", {"id": identity, "version": "0.1.0", "ui": {"manifest": "webui.json"}})
    write(root / "webui.json", {"schema": "adaos.webui.v1", "ui": {"application": {"desktop": {"pageSchema": {
        "id": "initial-canvas", "layout": {"version": 2, "pattern": "document", "regions": [{
            "id": "main", "role": "main", "priority": 100, "scroll": "page", "presentation": {"wide": "pane", "compact": "stack"}}]},
        "widgets": [{"id": "initial-instruction", "type": "static.markdown", "area": "main", "inputs": {"markdown": "Initial canvas. No generated result."}}]}}}}})
    workflow = BuilderWorkflowService(skills, scenarios, state_dir=directory / "authority-state")
    if raw_activity:
        from adaos.e2e.activity_design_conformance import TASK_STATEMENTS
        instruction=TASK_STATEMENTS[name]
        criteria=["The exact source-described local example has no real owner effects or publication."]
    else:
        instruction=TASKS[name]["instruction"]
        criteria=[item[1] for item in TASKS[name]["acceptance"]]
    workflow.transition("scenario", identity, "plan_change_set", metadata={"change_set_id": "cw-native-initial",
        "prototype_acceptance_required": True,
        "request": instruction, "issues": [{"issue_id": "workspace", "title": "Reviewed workbench",
            "lane": "prototype", "acceptance_criteria": criteria}]})
    return workflow

def structural_successor(directory, project_ref, prior_case):
    """Retain the ordinary owning Change/Run history before a reviewed re-layout."""
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.generation_authoring import generation_publication_projection
    from adaos.services.builder_intent import capture_intent, compile_prototype_brief
    # Only the isolated qualification's own authority store is copied; the
    # retained primary is read and verified again by Core before the new Run.
    for name in ("authority-scenarios","authority-skills","authority-state"):
        shutil.copytree(prior_case/name,directory/name)
    workflow=BuilderWorkflowService(directory/"authority-skills",directory/"authority-scenarios",state_dir=directory/"authority-state")
    prior=read(prior_case/"authority-projection.json")
    projection=generation_publication_projection(workflow,publication_ref=prior["publication_ref"])
    require(projection==prior and projection["is_current"],"Structural successor needs the exact current retained publication")
    require(projection["project_ref"]==project_ref,"Wrong retained project")
    design=copy.deepcopy(projection["prototype_brief"]["interface_context"])
    layout=design["layout"]["workspace"]
    require(layout["mode_switcher"]["initial_mode"]=="work","Unexpected reviewed baseline")
    layout["mode_switcher"]["initial_mode"]="presentation"
    group=next(row for row in layout["groups"] if row["region_ref"]=="result")
    members=group["members"]
    a=next(i for i,row in enumerate(members) if row["ref"]=="surface:pm-operation")
    b=next(i for i,row in enumerate(members) if row["ref"]=="surface:pm-site-operation")
    members[a],members[b]=members[b],members[a]
    instruction=("Revise only the presentation of the retained product-manager workspace. "
        "Start in Presentation mode and place the Site operation before the Builder operation in Result review. "
        "Keep all existing semantic identities, exact artifact references, bilingual text, fixture values, proofs, "
        "local selection, owner states and every other layout property unchanged.")
    design["acceptance"].append({"id":"reviewed-structural-change","kind":"interaction",
        "statement":"Use the newly reviewed layout exactly; preserve the exact prior surface documents, titles and all fixture facts; only layout and requirement provenance may differ."})
    intent=capture_intent(instruction,locale="en",project_ref=project_ref,source={"kind":"chat","ref":"native-structural-qualification"})
    brief=compile_prototype_brief(intent,interface_context=design)
    return workflow, {"intent":intent,"brief":brief,"previous":projection}


def structural_oracle(before, after, expected_layout):
    require(after["layout"]==expected_layout,"Structural successor differs from reviewed layout")
    # New task/Brief refs and its coverage are independently validated by the
    # ordinary compiler. Every actual owner/fixture semantic node is exact.
    ignored={"layout","brief_ref","brief_digest","requirement_bindings"}
    different=[key for key in sorted(set(before)|set(after)) if key not in ignored and before.get(key)!=after.get(key)]
    require(not different,"Full-candidate structural edit changed protected source: "+", ".join(different))
    return {"exact_protected_source":True,"changed_layout":True,"only_provenance_and_reviewed_layout_changed":True}


def generate(name, directory, project_ref, native, metadata, provider, model, effort, *, authority=None, structural=None, activity_profile=False, activity_copy_profile=False, activity_proposal_profile=False, activity_proposal_version="v2",interpretation_only=False):
    from adaos.services.builder.task_pipeline import prepare_generation_request
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
    from adaos.services.builder_context import canonical as message_json, digest
    from adaos.services.builder.model_controls import reasoning_for_model
    if activity_proposal_profile:
        from adaos.e2e.activity_design_conformance import raw_activity_task, PROFILE, PROFILE_V1, PROFILE_V3, PROFILE_V4, PROFILE_RESOURCE, PROFILE_RESOURCE_V2, PROFILE_AUTO
        intent, brief = raw_activity_task(name, project_ref)
        metadata = {**metadata, "builder_activity_design_profile": {"v1":PROFILE_V1,"v2":PROFILE,"v3":PROFILE_V3,"v4":PROFILE_V4,
                    "resource-v1":PROFILE_RESOURCE,"resource-v2":PROFILE_RESOURCE_V2,"auto-v1":PROFILE_AUTO}[activity_proposal_version]}
        if authority is not None:
            from adaos.services.builder.generation_profiles import profile_metadata
            profiles={"v3":"s2-inline-activity-observation-v3", "resource-v1":"s2-inline-activity-resource-focus-v1",
                      "resource-v2":"s2-inline-activity-resource-focus-v2","auto-v1":"s2-inline-activity-auto-v1"}
            require(activity_proposal_version in profiles,"Owner-bound activity qualification must use an explicit DEV project profile")
            metadata={**metadata,**profile_metadata(profiles[activity_proposal_version])}
    elif activity_profile:
        from adaos.e2e.activity_experience_conformance import reviewed_activity_native_task
        intent, brief = reviewed_activity_native_task(ROOT, name, project_ref, parameterized=activity_copy_profile)
    else:
        intent, brief = (structural["intent"],structural["brief"]) if structural else reviewed_task(name, project_ref)
    write(directory / "reviewed-intent.json", intent)
    write(directory / "reviewed-brief.json", brief)
    dynamic = {"scenario_id": project_ref.partition(":")[2], "title": name + " workspace",
               "instruction": intent["statement"], "context_policy": {"mode": "replace",
                    "accepted_brief": "authoritative", "prior_semantic_baseline": "omitted"}}
    previous_brief=None
    if structural:
        from adaos.sdk.builder import prototype as sdk
        before=structural["previous"]
        previous_brief=before["prototype_brief"]
        dynamic.pop("context_policy")
        dynamic["current_semantic"]=sdk.semantic_revision_context(before["semantic_document"],brief,
            source_ref=before["publication_ref"],revision=before["revision"])
        write(directory/"retained-baseline.json",dynamic["current_semantic"])
    stable = native._semantic_prototype_stable_context(version="v2")
    system = native._builder_llm_system_prompt(output_mode="semantic_v2", prompt_profile={"id": "qualification"})
    request = {"output_mode": "semantic_v2", "base_request": {**stable, **dynamic}, "dynamic_request": dynamic,
        "system_prompt": system, "stable_user_prompt": message_json({"stable_builder_context": stable}),
        "capability_user_prompt": message_json({"semantic_capability_context": {}}),
        "user_prompt": message_json({"builder_request": dynamic}), "task_source": {"intent": intent, "brief": brief}}
    reasoning = reasoning_for_model(model, effort)
    journal = directory / "generation"
    run_options = {}
    if authority is not None:
        from adaos.services.builder.generation_journals import GenerationJournals
        from adaos.services.builder.interpretation_runs import InterpretationRuns
        from adaos.services.builder.generation_runs import GenerationRuns
        journals = GenerationJournals(authority)
        owner = journals.prepare(project_ref)
        journal = journals.resolve(owner["journal_ref"])
        write(directory / "generation-journal-owner.json", owner)
        run_options = {"run_observer": InterpretationRuns(authority), "generation_run_observer": GenerationRuns(authority)}
        metadata = {**metadata, "builder_generation_run_protocol": "v1"}
    prepared = prepare_generation_request(request, metadata=metadata, model=model, reasoning=reasoning,
        provider=provider, journal_dir=journal, previous_brief=previous_brief, timeout=600, **run_options)
    if activity_proposal_profile:
        design = prepared["prototype_brief"].get("interface_context")
        if activity_proposal_version == "auto-v1":
            from adaos.e2e.activity_design_conformance import expected_automatic_branch
            from adaos.services.builder.activity_design_proposal import validate_selection_receipt
            selection=validate_selection_receipt(prepared["prototype_brief"])
            require(selection and selection["kind"]==expected_automatic_branch(name),
                    "Automatic interpretation did not select the independently expected branch")
            if selection["kind"] == "ordinary":
                require(design is None and "layout" in prepared["provider_output_schema"]["required"],
                        "Ordinary composition acquired an activity override")
        if activity_proposal_version != "auto-v1" or design is not None:
            require("interface_context" not in brief and design["authority"] == "admitted_prototype_design"
                    and design["design_candidate"]["source_digest"] == intent["digest"]
                    and design["design_candidate"]["review_state"] == "proposal", "Native task did not create a fresh source-bound proposal")
    else:
        require(prepared["prototype_brief"]["interface_context"] == brief["interface_context"], "Native task lost reviewed interface")
    write(directory / "prepared.json", prepared)
    if interpretation_only:
        from adaos.e2e.activity_design_conformance import advisory_interpretation_oracle
        verdict=advisory_interpretation_oracle(prepared["prototype_brief"])
        write(directory/"interpretation-oracle.json",verdict)
        return None,prepared,{"oracle":verdict,"generation_plan":prepared["generation_plan"]["digest"],
            "candidate_wire_digest":digest(prepared["provider_output_schema"]),"candidate_submitted":False}
    messages, purposes = native._builder_llm_messages(prepared, prepared["user_prompt"])
    text = {"verbosity": "low", "format": {"type": "json_schema", "name": "adaos_builder_semantic_prototype_candidate",
                                          "strict": True, "schema": prepared["provider_output_schema"]}}
    request_id = "cw-native-candidate:" + digest({"plan": prepared["generation_plan"], "messages": messages})[7:39]
    if authority is not None:
        from adaos.services.builder.provider_jobs import PlannedBuilderJobs
        provider = PlannedBuilderJobs(provider, prepared["generation_plan"], journal_dir=journal,
                                       run_observer=run_options["generation_run_observer"])
    submitted = provider.submit(messages, model=model, reasoning=reasoning, text=text, request_id=request_id,
        generation_plan=prepared["generation_plan"], tools=[], tool_choice="none", profile_scope="development",
        provider_max_attempts=1)
    write(directory / "generation-submitted.json", submitted)
    job = provider.wait(submitted["job_id"], base_url=submitted.get("_client", {}).get("base_url"), timeout_s=600)
    write(directory / "generation-job.json", job)
    require(job["status"] == "succeeded", "Candidate provider failed: " + str(job.get("error")))
    candidate = json.loads(job["output_text"])
    write(directory / "actual-candidate.json", candidate)
    Draft202012Validator(prepared["provider_output_schema"]).validate(candidate)
    result = compile_semantic_prototype_candidate(candidate, brief=prepared["prototype_brief"], project_ref="project:"+project_ref.partition(":")[2])
    write(directory / "compiled.json", result)
    if activity_proposal_profile:
        from adaos.e2e.activity_design_conformance import proposed_activity_oracle
        verdict = proposed_activity_oracle(name, result, prepared["prototype_brief"])
    elif activity_profile:
        from adaos.e2e.activity_experience_conformance import native_activity_oracle
        verdict = native_activity_oracle(ROOT, name, result, prepared["prototype_brief"])
    else:
        verdict = oracle(name, result, prepared["prototype_brief"])
    if structural:
        verdict["structural"]=structural_oracle(structural["previous"]["semantic_document"],result["semantic_document"],brief["interface_context"]["layout"])
    write(directory / "primary-oracle.json", verdict)
    evidence = {"job_id": job["job_id"], "usage": job["usage"], "semantic_digest": result["semantic_digest"],
        "webui_digest": digest(result["webui"]), "candidate_sha256": sha(canonical(candidate)), "oracle": verdict,
        "input_admission": submitted.get("context_admission"), "generation_plan": prepared["generation_plan"]["digest"]}
    if authority is not None:
        # All original inputs, durable attempt observation and retained output
        # are checked by the ordinary Core authority protocol; no synthetic
        # output envelope or acceptance is constructed in the witness.
        from adaos.services.builder.generation_authoring import (
            prepare_generation_publication, commit_generation_publication, generation_publication_projection)
        output = job.get("generation_output") or {}
        require(output.get("output_ref"), "Actual generation job did not retain its output")
        publication = prepare_generation_publication(authority, journal_dir=journal, request_id=request_id,
                                                     output_ref=output["output_ref"])
        write(directory / "authority-preparation.json", publication)
        ref = publication["publication_ref"]
        args = {"journal_dir": journal, "request_id": request_id, "output_ref": output["output_ref"], "publication_ref": ref}
        committed = commit_generation_publication(authority, **args)
        write(directory / "authority-commit.json", committed)
        projection = generation_publication_projection(authority, publication_ref=ref)
        write(directory / "authority-projection.json", projection)
        require(projection["is_current"] and projection["semantic_document"] == result["semantic_document"],
                "Committed native source differs from the independently checked candidate")
        require(commit_generation_publication(authority, **args).get("duplicate") is True,
                "Generation authority replay did not observe the original publication")
        if structural:
            prior=structural["previous"]
            historical=generation_publication_projection(authority,publication_ref=prior["publication_ref"])
            require(projection["revision"]=="002" and historical=={**prior,"is_current":False},
                    "Native structural successor did not retain the exact original authority")
            write(directory/"prior-publication-after-successor.json",historical)
            evidence["structural"]={"previous_publication_ref":prior["publication_ref"],"previous_revision":prior["revision"],
                "successor_revision":projection["revision"],"historical_exact":True}
        evidence["authority"] = {"output_ref": output["output_ref"], "publication_ref": ref,
            "revision": projection["revision"], "webui_digest": projection["webui_digest"],
            "exact_semantic_digest": projection["semantic_digest"], "generation_run": prepared["execution_run_binding"],
            "duplicate_replay": True, "human_acceptance": False, "production_publication": False}
    return result, prepared, evidence

ACTIVITY_FOLLOWUP_TITLE={"en":"Conference interpreting · first-user demo",
                         "ru":"Синхронный перевод · демонстрация для первого пользователя"}


def activity_followup_oracle(name, result, prepared, after, runtime, transaction, identity):
    from adaos.e2e.activity_design_conformance import proposed_activity_oracle
    from adaos.sdk.builder import semantic_ui as sdk
    from adaos.services.builder.semantic_prototype import compile_semantic_prototype
    from adaos.services.builder.semantic_graph import digest
    from adaos.services.ui_widget_inputs import flatten_widgets
    spec=proposed_activity_oracle(name,result,prepared["prototype_brief"])
    before=result["semantic_document"]
    expected=copy.deepcopy(before)
    ref=spec["copy_witness"]["parameter"]["surface_ref"]
    surface=next(row for row in expected["capability_surfaces"] if row["id"]==spec["inspection"])
    surface["fixture"]["initial_selection_ref"]=surface["proof"]["selected_ref"]=spec["followup"]
    next(row for row in expected["capability_surfaces"] if row["id"]==ref.partition(":")[2])["title"].update(ACTIVITY_FOLLOWUP_TITLE)
    require(expected==after,"Managed successor changed a protected semantic property")
    require(set(transaction["write_refs"])=={"surface:"+spec["inspection"],ref}
            and sdk.replay(after,transaction["inverse_ops"],write_refs=transaction["write_refs"])["semantic_document"]==before,
            "Managed successor does not have its exact inverse/write scope")
    successor=compile_semantic_prototype(after,brief=prepared["prototype_brief"],project_ref="project:"+identity)
    # The ordinary transaction adds exact revision and locale resource
    # envelopes; they are not authored by the model and must be checked, not
    # confused with a different compiler realization or silently ignored.
    expected_runtime=copy.deepcopy(successor["webui"])
    app=expected_runtime["ui"]["application"]
    page=app["desktop"]["pageSchema"]
    for key in ("proto","ui_revision"):
        page["meta"]["builder"][key]=transaction["revision"]
    resources=copy.deepcopy(result["webui"]["ui"]["application"].get("resources",{}))
    for locale in successor["locale_dictionaries"]:
        resources[f"{page['id']}.i18n.{locale}"]={"kind":"data","role":"i18n","locale":locale,
                "path":f"assets/i18n/{locale}.json","mime":"application/json","delivery":"core"}
    app["resources"]=resources
    require(expected_runtime==runtime and digest(runtime)==transaction["artifact_digest"],
            "Managed successor runtime differs from exact compiler output plus its revision/locale envelopes")
    def message_specs(compiled):
        rows=flatten_widgets(compiled["webui"]["ui"]["application"]["desktop"]["pageSchema"]["widgets"])
        values=[]
        def collect(value):
            if isinstance(value,dict):
                if "dataParams" in value and spec["copy_witness"]["parameter"]["name"] in value["dataParams"]:
                    values.append(value)
                for child in value.values():collect(child)
            elif isinstance(value,list):
                for child in value:collect(child)
        for row in rows:
            collect({k:v for k,v in row.items() if k!="children"})
        return values
    original,updated=message_specs(result),message_specs(successor)
    require(original and len(original)==len(updated),"Contextual message dependency disappeared")
    expected_specs=copy.deepcopy(original)
    parameter_name=spec["copy_witness"]["parameter"]["name"]
    for value in expected_specs:
        value["dataParams"][parameter_name]["value"]["translations"]=ACTIVITY_FOLLOWUP_TITLE
    require(updated==expected_specs,"A contextual display edit rewrote a message template or binding")
    require(not successor["automation_requirements"],"A display change acquired Automation obligations")
    verdict={"status":"passed","exact_owner_and_layout_preservation":True,"copy_template_unchanged":True,
        "contextual_value":ACTIVITY_FOLLOWUP_TITLE,"contextual_parameter":spec["copy_witness"]["parameter"],
        "inspection":spec["followup"],"automation_requirements":[],"semantic_digest":successor["semantic_digest"],
        "runtime_revision_and_locale_envelopes_exact":True,"artifact_digest":transaction["artifact_digest"]}
    return successor,verdict


def followup(name, directory, project_ref, result, prepared, provider_adapter, model, effort, *, raw_activity=False):
    from adaos.services.ai.service import RESOURCE_REF
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.semantic_graph import SemanticGraphService
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    from adaos.services.builder.semantic_proposer import SemanticProposer
    from adaos.sdk.builder import semantic_ui as sdk
    spec = TASKS[name]
    if raw_activity:
        from adaos.e2e.activity_design_conformance import proposed_activity_oracle
        spec=proposed_activity_oracle(name,result,prepared["prototype_brief"])
    identity = project_ref.partition(":")[2]
    scenarios = directory / "managed-scenarios"
    skills = directory / "managed-skills"
    skills.mkdir()
    root = scenarios / identity
    root.mkdir(parents=True)
    before = result["semantic_document"]
    write(root / "semantic.webui.json", before)
    write(root / "webui.json", result["webui"])
    write(root / "scenario.json", {"id": identity, "version": "0.1.0", "ui": {"manifest": "webui.json"}})
    (root / "scenario.yaml").write_text(f"id: {identity}\nversion: 0.1.0\n", encoding="utf-8")
    write(root / "ui_revisions/001.json", {"schema": "adaos.builder.ui_revision.v1", "revision": "001",
        "scenario_id": identity, "after_webui": result["webui"]})
    (root / "ui_revisions/current.txt").write_text("001\n", encoding="utf-8")
    for locale, messages in result["locale_dictionaries"].items():
        write(root / f"assets/i18n/{locale}.json", messages)
    # This local managed-project seed is exact compiler output, not a claim
    # that a native publication or human acceptance was completed.
    workflow = BuilderWorkflowService(skills, scenarios, state_dir=directory / "managed-state")
    ref = "surface:" + spec["inspection"]
    instruction=f"Initially inspect {spec['followup']} instead of {spec['initial']}, preserving every record, current marker, operation, layout and other property."
    write_refs=[ref]
    write_properties={ref:["fixture.initial_selection_ref"]}
    operation_kinds=["surface.inspection.selection.set"]
    renamed=None
    if raw_activity:
        parameter=spec["copy_witness"]["parameter"]
        require(parameter["field"]=="title", "The retained PM witness needs an existing title-valued parameter")
        title_ref=parameter["surface_ref"]
        require(title_ref!=ref and title_ref.startswith("surface:"),"Expected an independent context surface")
        renamed=ACTIVITY_FOLLOWUP_TITLE
        instruction=(f"Initially inspect {spec['followup']} instead of {spec['initial']}. Change only the displayed context title {title_ref} "
            f"to exactly {renamed['en']} in English and {renamed['ru']} in Russian. Preserve the existing contextual message template, "
            "its parameter reference, application title, all fixture records/current markers, parallel operations, layout and every other property. "
            "This is local display and inspection only, not a change of business state.")
        write_refs.append(title_ref);write_properties[title_ref]=["title.en","title.ru"]
        operation_kinds.append("label.set")
    workflow.transition("scenario", identity, "plan_change_set", metadata={"change_set_id": "workspace-change",
        "request": instruction, "issues": [{"issue_id": "presentation",
            "title": "Local inspection default", "lane": "prototype",
            "acceptance_criteria": ["All owner observations remain unchanged."]}]})
    graph = SemanticGraphService(workflow)
    admission = SemanticAdmissionService(graph)
    packet = admission.begin(project_ref=project_ref,
        instruction=instruction,source_message_id="native-followup",write_refs=write_refs,write_properties=write_properties,
        operation_kinds=operation_kinds,max_ops=3 if raw_activity else 1)
    write(directory / "followup-admission.json", packet)
    proposed = SemanticProposer(admission).propose(project_ref=project_ref, admission_id=packet["admission_id"], model=model,
        reasoning_effort=effort, timeout_s=600, ai_resource_ref=RESOURCE_REF, subscription_output_policy="provider_default",
        ai_expected_binding=provider_adapter.binding_ref())
    write(directory / "followup-proposal.json", proposed)
    require(proposed["status"] == "planned", "Model did not deliver an admitted proposal")
    transaction = graph.apply(proposed["request"])
    write(directory / "followup-transaction.json", transaction)
    after = read(root / "semantic.webui.json")
    expected = copy.deepcopy(before)
    surface = next(row for row in expected["capability_surfaces"] if row["id"] == spec["inspection"])
    surface["fixture"]["initial_selection_ref"] = surface["proof"]["selected_ref"] = spec["followup"]
    if renamed:
        title=next(row["title"] for row in expected["capability_surfaces"] if row["id"]==title_ref.partition(":")[2])
        title.update(renamed)
    require(after == expected, "Follow-up modified a property outside the exact local inspection intent")
    if raw_activity:
        successor,verdict=activity_followup_oracle(name,result,prepared,after,read(root/"webui.json"),transaction,identity)
        write(directory/"followup-compiled.json",successor)
    else:
        verdict = oracle(name, {"semantic_document": after}, prepared["prototype_brief"], selected=spec["followup"])
    require(graph.apply(proposed["request"])["replayed"] is True, "Managed transaction not idempotent")
    require(sdk.replay(after, transaction["inverse_ops"], write_refs=write_refs)["semantic_document"] == before,
            "Exact inverse did not restore semantic source")
    inspected = graph.inspect(project_ref=project_ref)
    require(inspected["status"] == "verified" and transaction["revision"] == "002", "Persisted source/revision is unverified")
    write(directory / "followup-inspection.json", inspected)
    return {"status": "passed", "revision": transaction["revision"], "write_ref": ref, "write_refs":write_refs,"inverse_restored": True,
            "job_id": proposed["provider_job_id"], "usage": proposed.get("execution_metrics"), "oracle": verdict}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--registry-root", type=Path, required=True)
    parser.add_argument("--series-dir", type=Path, required=True)
    parser.add_argument("--run-id", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--reasoning", default="low", choices=("low", "medium", "high"))
    parser.add_argument("--case", action="append", choices=(*TASKS,"workshop","builder_content","builder_fields","builder_advice","loan_returns","loan_returns_context","independent_directories"), required=True)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--primary-only", action="store_true")
    parser.add_argument("--interpretation-only",action="store_true",help="Witness only the actual initial advisory TaskSpec; do not submit a candidate")
    parser.add_argument("--followup-from", help="Run a new bounded follow-up using a prior exact retained primary, not new generation")
    parser.add_argument("--structural-from", help="Create a reviewed structural PM successor of an exact prior v1 authority run")
    parser.add_argument("--authority-run", action="store_true",
                        help="Use the ordinary v1 Core-owned interpretation, generation Run and Prototype publication protocol")
    parser.add_argument("--activity-profile", action="store_true",
                        help="Use the reviewed activity-experience Builder and PM designs; primary fixture authoring only")
    parser.add_argument("--activity-copy-profile", action="store_true",
                        help="Use the opt-in typed localized message/data parameter design")
    parser.add_argument("--activity-proposal-profile", action="store_true",
                        help="Generate the activity design from ordinary raw source in the existing interpretation turn")
    parser.add_argument("--activity-proposal-version",choices=("v1","v2","v3","v4","resource-v1","resource-v2","auto-v1"),default="v2",
                        help="v2 binds exact layout in Core; v3 adds stable field values; resource profiles plan record views/contexts; auto-v1 selects within interpretation")
    parser.add_argument("--recheck-primary-from",
                        help="Recompile and independently recheck an exact retained raw activity primary, without new inference")
    parser.add_argument("--authorized-subscription", action="store_true")
    args = parser.parse_args()
    require(args.run_id.isalnum() or all(part.isalnum() for part in args.run_id.split("-")), "Use a bounded run identity")
    if not args.plan_only and not args.recheck_primary_from: require(args.authorized_subscription, "Explicit subscription authorization is required")
    require(not args.structural_from or (args.authority_run and args.primary_only and not args.followup_from and args.case==["pm"]),
            "Structural qualification is the single exact PM authority successor")
    require(not args.activity_profile or (args.primary_only and not args.followup_from and not args.structural_from
            and not args.authority_run and set(args.case) <= {"builder","pm"}),
            "Activity profile qualification is a separate primary-only fixture authoring series")
    require(not args.activity_copy_profile or args.activity_profile, "Typed copy is an opt-in activity profile")
    require(not args.activity_proposal_profile or ((args.primary_only and not args.followup_from or
            args.case==["pm"] and args.followup_from and not args.primary_only) and not args.activity_profile
            and not args.structural_from and (not args.authority_run or args.primary_only and args.activity_proposal_version in {"v3","resource-v1","resource-v2","auto-v1"})
            and set(args.case) <= {"builder","pm","workshop","builder_content","builder_fields","builder_advice","loan_returns","loan_returns_context","independent_directories"}), "Raw-source activity requires its separate primary-only qualification")
    require(not {"workshop","builder_content","builder_fields","builder_advice","loan_returns","loan_returns_context","independent_directories"}.intersection(args.case) or args.activity_proposal_profile, "These are raw-source activity cases")
    if args.interpretation_only or args.activity_proposal_version=="v4" or "builder_advice" in args.case:
        require(args.interpretation_only and args.activity_proposal_profile and args.activity_proposal_version=="v4"
                and args.case==["builder_advice"] and args.primary_only and not args.authority_run and not args.recheck_primary_from,
                "Advisory native witness is the explicit first-stage-only raw source case")
    require("builder_content" not in args.case or args.activity_proposal_version in {"v2","v3","auto-v1"}, "Structured authoring requires the Core-layout activity profile")
    require("builder_fields" not in args.case or args.activity_proposal_version in {"v3","auto-v1"}, "Field-valued native copy requires the v3 activity profile")
    if args.activity_proposal_version == "auto-v1":
        require(args.activity_proposal_profile and args.primary_only and not args.followup_from,
                "Automatic selection is a separate fresh primary-only qualification")
    else:
        require("independent_directories" not in args.case, "Independent directories qualify the ordinary automatic branch")
        require((args.activity_proposal_version=="resource-v1") == (args.case==["loan_returns"]),
                "The bounded resource profile requires its distinct held-out loan-return case")
        require((args.activity_proposal_version=="resource-v2") == (args.case==["loan_returns_context"]),
                "Selected-record copy requires its distinct contextual loan-return case")
    require(not args.recheck_primary_from or (args.activity_proposal_profile and not args.plan_only),
            "Exact primary recheck is only for the separate raw-source activity profile")
    series = args.series_dir.resolve()
    # The named series is a repository-managed scratch task, not user runtime.
    require(".tmp" in series.parts or "tmp" in series.parts, "Use a managed task scratch directory")
    run = series / "runs" / args.run_id
    run.mkdir(parents=True, exist_ok=False)
    root = args.registry_root.resolve() / "skills/builder_skill"
    source = root / "handlers/main.py"
    receipt = {"schema": "adaos.e2e.composable_workspace_native_qualification.v1", "run_id": args.run_id,
        "model": args.model, "reasoning": args.reasoning, "registry_source_sha256": sha(source.read_bytes()),
        "transport": "qualification_only_existing_signed_in_codex_subscription", "no_paid_api_or_owner_effects": True,
        "activity_profile": args.activity_profile,
        "activity_copy_profile": args.activity_copy_profile,
        "activity_proposal_profile": args.activity_proposal_profile,
        "activity_proposal_version": args.activity_proposal_version if args.activity_proposal_profile else None,
        "cases": []}
    write(run / "receipt.json", receipt)
    if args.recheck_primary_from:
        from adaos.services.builder_context import digest
        from adaos.services.builder.interpretation_delivery import decode_proposal
        from adaos.services.builder.task_interpretation import admit_interpretation
        from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
        from adaos.services.builder.task_spec import verify_identity
        from adaos.e2e.activity_design_conformance import proposed_activity_oracle, raw_activity_task, retained_compiler_payload
        prior=(run.parent/args.recheck_primary_from).resolve()
        require(prior.parent==run.parent.resolve() and prior!=run.resolve(), "Retained primary must be in this managed series")
        prior_receipt=read(prior/"receipt.json")
        require(prior_receipt.get("activity_proposal_profile") is True and prior_receipt["model"]==args.model,
                "Retained primary has a different authoring profile or model")
        receipt["activity_proposal_version"]=prior_receipt.get("activity_proposal_version") or "v1"
        if args.authority_run:
            # Recheck/recover the exact prior Core output on a private copy of
            # its own synthetic authority. No provider adapter or new request.
            ctx=isolate_runtime(run/"runtime")
            from adaos.services.personalization_runtime import current_user_id
            from adaos.services.policy.caller import verified_caller, SubjectRef, ScopeRef
            from adaos.services.policy.invocation import verified_invocation
            from adaos.services.builder.workflow import BuilderWorkflowService
            from adaos.services.builder.generation_journals import GenerationJournals
            from adaos.services.builder.generation_authoring import (prepare_generation_publication,
                commit_generation_publication,generation_publication_projection)
            owner=current_user_id(ctx)
        for name in args.case:
            directory=prior/name
            target=run/name
            project_ref="scenario:cw_native_"+name
            intent,seed=raw_activity_task(name,project_ref)
            require(read(directory/"reviewed-intent.json")==intent and read(directory/"reviewed-brief.json")==seed,
                    "Retained raw source changed")
            prepared=read(directory/"prepared.json")
            brief=prepared["prototype_brief"]
            verify_identity(brief,id_key="brief_id",prefix="brief:")
            journal=directory/"generation"
            if args.authority_run:
                for part in ("authority-scenarios","authority-skills","authority-state"):
                    shutil.copytree(directory/part,target/part)
                workflow=BuilderWorkflowService(target/"authority-skills",target/"authority-scenarios",state_dir=target/"authority-state")
                journal_owner=read(directory/"generation-journal-owner.json")
                require(journal_owner["source_scope"]["project_ref"]==project_ref,"Wrong retained journal owner")
                journals=GenerationJournals(workflow)
                journal=journals.resolve(journal_owner["journal_ref"])
                require(journals.owner_for_directory(journal)==journal_owner,"Retained journal owner changed")
                write(target/"generation-journal-owner.json",journal_owner)
            records=[read(p) for p in journal.glob("builder-interpretation-*.json")]
            matching=[row for row in records if (row.get("admission") or {}).get("status")=="admitted"
                      and (row.get("brief") or {}).get("digest")==brief["digest"]]
            require(len(matching)==1, "No unique exact admitted native interpretation")
            original=matching[0]
            require(original["result"]["status"]=="succeeded", "Retained interpretation did not actually complete")
            task,observed_brief=admit_interpretation(original["task_spec"],decode_proposal(original),intent)
            require(observed_brief==brief and task==original["admitted_task"], "Current interpretation did not re-admit the exact output")
            candidate=read(directory/"actual-candidate.json")
            job=read(directory/"generation-job.json")
            require(job["status"]=="succeeded" and json.loads(job["output_text"])==candidate, "Candidate differs from completed provider result")
            Draft202012Validator(prepared["provider_output_schema"]).validate(candidate)
            compiled=compile_semantic_prototype_candidate(candidate,brief=brief,project_ref="project:"+project_ref.partition(":")[2])
            prior_compiled=read(directory/"compiled.json")
            compatibility=retained_compiler_payload(prior_compiled,compiled)
            verdict=proposed_activity_oracle(name,compiled,brief)
            previous=next(row for row in prior_receipt["cases"] if row["case"]==name)
            for file,value in (("reviewed-intent.json",intent),("reviewed-brief.json",seed),("prepared.json",prepared),
                               ("actual-candidate.json",candidate),("compiled.json",compiled),("primary-oracle.json",verdict)):
                write(target/file,value)
            evidence={"job_id":job["job_id"],"semantic_digest":compiled["semantic_digest"],"webui_digest":digest(compiled["webui"]),
                "candidate_sha256":sha(canonical(candidate)),"oracle":verdict,"model_calls":0,"retained_from":prior.name,
                "prior_status":previous["status"],"prior_failure":previous.get("error"),
                "original_provider_result_sha256":sha((directory/"generation-job.json").read_bytes()),
                "source_recompiled_exact":True,"interpretation_readmitted_exact":True,"compatibility":compatibility}
            if args.authority_run:
                wires=[read(p) for p in journal.glob("wire-*.json")]
                exact=[row for row in wires if row.get("job_id")==job["job_id"]]
                require(len(exact)==1,"Expected one retained exact provider wire")
                wire=exact[0];request_id=wire["request_id"]
                output_ref=(job.get("generation_output") or {}).get("output_ref")
                require(output_ref and request_id.startswith("cw-native-candidate:"), "No completed exact native generation output")
                request=prior_receipt["run_id"]+":"+name
                binding=prepared["execution_run_binding"]
                require(hashlib.sha256(request.encode()).hexdigest()==binding["invocation_scope"],"Prior invocation scope changed")
                write(target/"generation-job.json",job)
                write(target/"generation-submitted.json",read(directory/"generation-submitted.json"))
                with verified_caller(SubjectRef("user",owner),ScopeRef("webspace","desktop")),verified_invocation(
                        request_id=request,idempotency_key=request,webspace_id="desktop"):
                    publication=prepare_generation_publication(workflow,journal_dir=journal,request_id=request_id,output_ref=output_ref)
                    ref=publication["publication_ref"]
                    commit_args={"journal_dir":journal,"request_id":request_id,"output_ref":output_ref,"publication_ref":ref}
                    committed=commit_generation_publication(workflow,**commit_args)
                    projection=generation_publication_projection(workflow,publication_ref=ref)
                    require(projection["is_current"] and projection["semantic_document"]==compiled["semantic_document"],
                            "Retained exact source changed during owner recovery")
                    require(commit_generation_publication(workflow,**commit_args).get("duplicate") is True,"Exact owner replay did not preserve publication")
                previously_committed=(directory/"authority-projection.json").is_file()
                if previously_committed:
                    require(projection==read(directory/"authority-projection.json"),"Original committed owner changed")
                for filename,value in (("authority-preparation.json",publication),("authority-commit.json",committed),
                                       ("authority-projection.json",projection)):
                    write(target/filename,value)
                evidence["authority"]={"output_ref":output_ref,"publication_ref":ref,"revision":projection["revision"],
                    "webui_digest":projection["webui_digest"],"exact_semantic_digest":projection["semantic_digest"],
                    "generation_run":binding,"duplicate_replay":True,"previously_committed":previously_committed,
                    "recovered_without_inference":True,"human_acceptance":False,"production_publication":False}
            receipt["cases"].append({"case":name,"status":"primary_passed","project_ref":project_ref,"primary":evidence})
        receipt["provider_calls"]=0
        receipt["rechecked_from"]=prior.name
        write(run/"receipt.json",receipt)
        return
    if args.plan_only:
        from adaos.services.builder.task_pipeline import admit_task_source
        from adaos.services.builder.source_literals import source_preflight_findings
        for name in args.case:
            design_options = {}
            if args.activity_proposal_profile:
                from adaos.e2e.activity_design_conformance import raw_activity_task, PROFILE, PROFILE_V1, PROFILE_V3, PROFILE_V4, PROFILE_RESOURCE, PROFILE_RESOURCE_V2, PROFILE_AUTO
                intent, brief = raw_activity_task(name, "scenario:cw_native_"+name)
                design_options = {"builder_activity_design_profile": {"v1":PROFILE_V1,"v2":PROFILE,"v3":PROFILE_V3,"v4":PROFILE_V4,
                    "resource-v1":PROFILE_RESOURCE,"resource-v2":PROFILE_RESOURCE_V2,"auto-v1":PROFILE_AUTO}[args.activity_proposal_version]}
            elif args.activity_profile:
                from adaos.e2e.activity_experience_conformance import reviewed_activity_native_task
                intent, brief = reviewed_activity_native_task(ROOT, name, "scenario:cw_native_" + name, parameterized=args.activity_copy_profile)
            else:
                intent, brief = reviewed_task(name, "scenario:cw_native_" + name)
            task = admit_task_source(intent["statement"], metadata={"prototype_intent": intent, "prototype_brief": brief, **design_options})
            require(not source_preflight_findings(task["task_spec"]), "Source preflight rejected reviewed synthetic task")
            write(run / name / "reviewed-task.json", task)
        return
    provider_adapter = CodexSubscriptionProvider(series, args.run_id, args.model)
    ctx = isolate_runtime(run / "runtime")
    from adaos.services.ai import service as ai_service
    from adaos.services.personalization_runtime import current_user_id
    from adaos.services.policy.caller import verified_caller, SubjectRef, ScopeRef
    from adaos.services.policy.invocation import verified_invocation
    from adaos.services.policy.skill_capabilities import require_skill_capability
    from adaos.services.builder.personal_prototype import PersonalBuilderJobs
    from adaos.e2e.prototype_context_ablation import native_builder
    owner = current_user_id(ctx)
    owner_ref = "user:" + owner
    state = Path(getattr(ctx, "authority_state_dir", None) or ctx.paths.state_dir()).resolve()
    srv = ai_service.AIService(state / "ai" / sha(owner_ref.encode()), owner_ref, provider=provider_adapter)
    ai_service._SERVICES[(str(state), owner_ref)] = srv
    ctx.skill_ctx.set_loaded("builder_skill", root)
    require_skill_capability(ctx, "ai.inference")
    native = native_builder(source)
    metadata = {"builder_task_pipeline": True, "builder_interpretation_output_mode": "typed",
        "builder_context_strategy": "full", "builder_context_retrieval": "inline",
        "builder_ai_resource_ref": ai_service.RESOURCE_REF, "builder_subscription_output_policy": "provider_default",
        "builder_ai_expected_binding": provider_adapter.binding_ref(), "builder_llm_model": args.model,
        "builder_provider_call_limit": 3, "builder_candidate_repair_limit": 0}
    jobs = PersonalBuilderJobs(metadata)
    with verified_caller(SubjectRef("user", owner), ScopeRef("webspace", "desktop")):
        for name in args.case:
            directory = run / name
            directory.mkdir(exist_ok=False)
            project_ref = "scenario:cw_native_" + name
            row = {"case": name, "project_ref": project_ref, "status": "started"}
            receipt["cases"].append(row)
            write(run / "receipt.json", receipt)
            try:
                request = args.run_id + ":" + name
                if args.followup_from:
                    prior = run.parent / args.followup_from
                    require(prior.resolve().parent == run.parent.resolve(), "Prior primary must belong to the same managed series")
                    prior_receipt = read(prior / "receipt.json")
                    primary = next((item.get("primary") for item in prior_receipt["cases"] if item["case"] == name), None)
                    require(primary and primary["oracle"]["status"] == "passed", "No qualified primary to reuse")
                    require(prior_receipt["model"] == args.model and prior_receipt["registry_source_sha256"] == receipt["registry_source_sha256"],
                            "Retained primary requires the same registry and model")
                    prepared = read(prior / name / "prepared.json")
                    candidate = read(prior / name / "actual-candidate.json")
                    Draft202012Validator(prepared["provider_output_schema"]).validate(candidate)
                    from adaos.services.builder.semantic_prototype import compile_semantic_prototype_candidate
                    result = compile_semantic_prototype_candidate(candidate, brief=prepared["prototype_brief"],
                        project_ref="project:"+project_ref.partition(":")[2])
                    require(result["webui"] == read(prior / name / "compiled.json")["webui"] and result["semantic_digest"] == primary["semantic_digest"],
                            "Retained primary no longer recompiles exactly")
                    if args.activity_proposal_profile:
                        from adaos.e2e.activity_design_conformance import proposed_activity_oracle
                        require(prior_receipt.get("activity_proposal_profile") is True
                                and prior_receipt.get("activity_proposal_version")==args.activity_proposal_version,
                                "Retained primary has a different raw activity profile")
                        actual_job=read(prior/name/"generation-job.json")
                        require(actual_job["status"]=="succeeded" and json.loads(actual_job["output_text"])==candidate,
                                "Retained primary differs from completed provider result")
                        proposed_activity_oracle(name,result,prepared["prototype_brief"])
                    else:
                        oracle(name, result, prepared["prototype_brief"])
                    row.update(primary=primary, primary_retained_from=args.followup_from)
                    write(directory / "compiled.json", result)
                else:
                    with verified_invocation(request_id=request, idempotency_key=request, webspace_id="desktop"):
                        structural=None
                        if args.structural_from:
                            prior=run.parent/args.structural_from
                            require(prior.resolve().parent==run.parent.resolve(),"Prior authority must belong to this managed series")
                            retained=read(prior/"receipt.json")
                            require(retained["registry_source_sha256"]==receipt["registry_source_sha256"] and retained["model"]==args.model,
                                    "Prior authority requires the same qualified registry/model")
                            authority,structural=structural_successor(directory,project_ref,prior/name)
                        else:
                            authority = authority_workflow(directory, project_ref, name,raw_activity=args.activity_proposal_profile) if args.authority_run else None
                        result, prepared, row["primary"] = generate(name, directory, project_ref, native, metadata, jobs, args.model, args.reasoning,
                                                                    authority=authority,structural=structural,activity_profile=args.activity_profile,
                                                                    activity_copy_profile=args.activity_copy_profile,activity_proposal_profile=args.activity_proposal_profile,
                                                                    activity_proposal_version=args.activity_proposal_version,interpretation_only=args.interpretation_only)
                row["status"] = "interpretation_passed" if args.interpretation_only else "primary_passed"
                if not args.primary_only:
                    request += ":followup"
                    with verified_invocation(request_id=request, idempotency_key=request, webspace_id="desktop"):
                        row["followup"] = followup(name, directory, project_ref, result, prepared, provider_adapter, args.model, args.reasoning,
                            raw_activity=args.activity_proposal_profile)
                    row["status"] = "passed"
            except Exception as exc:
                row.update(status="failed", error_type=type(exc).__name__, error=str(exc))
                (directory / "failure.txt").write_text(traceback.format_exc(), encoding="utf-8")
                if getattr(exc, "findings", None): row["findings"] = exc.findings
            receipt["budget"] = provider_adapter.budget.snapshot()
            write(run / "receipt.json", receipt)
            print(json.dumps({"case": name, "status": row["status"], "error": row.get("error")}, ensure_ascii=False), flush=True)
            if any(item["status"] in {"subscription_limit", "timeout_unknown"} for item in receipt["budget"]["attempts"]):
                break
    if any(row["status"] not in {"passed", "primary_passed", "interpretation_passed"} for row in receipt["cases"]): sys.exit(1)

if __name__ == "__main__":
    main()
