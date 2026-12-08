"""Black-box qualification of the signed-in personal model with synthetic, read-only MCP."""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from adaos.services.builder import dialogue
from adaos.services.builder.conversation_turn import turn_view


def serve(spec: Path) -> None:
    tools = dialogue.DialogueTools(**json.loads(spec.read_text(encoding="utf-8")))
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            continue
        method = message["method"]
        response = {"jsonrpc": "2.0", "id": message["id"]}
        if method == "initialize":
            result = {"protocolVersion": message["params"]["protocolVersion"], "capabilities": {"tools": {}},
                      "serverInfo": {"name": "builder-dialogue-probe", "version": "1"}}
        elif method == "tools/list":
            hints = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False, "idempotentHint": True}
            result = {"tools": [{"name": t["name"], "description": t["description"],
                                 "inputSchema": t["parameters"], "annotations": hints} for t in tools.definitions]}
        elif method == "tools/call":
            params = message["params"]
            try:
                facts = tools.execute(params["name"], params["arguments"])
                with spec.with_suffix(".reads").open("a", encoding="utf-8") as log:
                    print(json.dumps({"name": params["name"], **params["arguments"]}, ensure_ascii=False), file=log)
                result = {"content": [{"type": "text", "text": json.dumps(facts, ensure_ascii=False)}]}
            except (KeyError, ValueError, TypeError) as error:
                result = {"isError": True, "content": [{"type": "text", "text": type(error).__name__}]}
        elif method == "ping":
            result = {}
        else:
            response["error"] = {"code": -32601, "message": "Unknown method"}
            print(json.dumps(response), flush=True)
            continue
        print(json.dumps({**response, "result": result}, ensure_ascii=False), flush=True)


def respond_personal(text, *, model, scope, frame, conversation_context, request_id, locale,
                     conversation_id, thread_id, projects=(), reviews=(), run=None, evidence=()):
    history = dialogue.previous_exchange(conversation_context, conversation_id=conversation_id,
                                         thread_id=thread_id, source_id=request_id)
    view = turn_view(frame, projects=projects, reviews=reviews, run=run)
    tools = dialogue.DialogueTools(view, history, evidence)
    output, reads = infer_personal(text, model=model, scope=scope, tools=tools)
    result = dialogue.inspect_reply(output, tools, locale=locale)
    return {**result, "transport": "personal-codex", "model": model, "context_read": {"reads": reads}}


def _signed_in_codex():
    executable = shutil.which("codex")
    if not executable:
        raise RuntimeError("The personal qualification requires the Codex CLI")
    status = subprocess.run([executable, "login", "status"], capture_output=True, timeout=15)
    if status.returncode or b"chatgpt" not in (status.stdout + status.stderr).lower():
        raise RuntimeError("Sign in to Codex with the selected ChatGPT account")
    return executable


def infer_personal(text, *, model, scope, tools):
    """Run the read-only qualification transport with the caller's exact MCP context."""
    executable = _signed_in_codex()
    with TemporaryDirectory(prefix="dialogue-", dir=scope) as work:
        directory = Path(work).resolve()
        spec = directory / "view.json"
        spec.write_text(json.dumps({"view": tools.view, "history": tools.history, "evidence": tools.evidence},
                                   ensure_ascii=False), encoding="utf-8")
        schema = directory / "response.json"
        schema.write_text(json.dumps(tools.reply_format()["format"]["schema"]), encoding="utf-8")
        answer = directory / "answer.json"
        cli = [executable, "-a", "never", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
               "--skip-git-repo-check", "-s", "read-only", "--disable", "shell_tool", "--disable", "apps",
               "--disable", "multi_agent", "-m", model, "-c", 'model_reasoning_effort="low"',
               "-c", "mcp_servers.builder.command=" + json.dumps(Path(sys.executable).as_posix()),
               "-c", "mcp_servers.builder.args=" + json.dumps(["-B", "-X", "utf8", Path(__file__).resolve().as_posix(), spec.as_posix()]),
               "--output-schema", str(schema), "-o", str(answer), "-"]
        prompt = dialogue.INSTRUCTIONS + "\nUse the registered Builder MCP tools.\n" + text
        subprocess.run(cli, input=prompt.encode("utf-8"), cwd=directory, capture_output=True, check=True, timeout=150)
        calls = spec.with_suffix(".reads")
        reads = [json.loads(row) for row in calls.read_text(encoding="utf-8").splitlines()] if calls.exists() else []
        if not reads or reads[0]["name"] != dialogue.READ["name"] or len(reads) > tools.max_tool_calls:
            names = [entry["name"] for entry in reads]
            raise RuntimeError(f"Expected {dialogue.READ['name']} first and at most {tools.max_tool_calls} reads; got {names}")
        return answer.read_text(encoding="utf-8"), reads


def generate_personal_prototype(request, *, directory):
    """Qualify the native generation input independently with the signed-in Codex CLI."""
    executable = _signed_in_codex()
    directory.mkdir()
    schema, answer = directory / "candidate-schema.json", directory / "candidate.json"
    schema.write_text(json.dumps(request["text"]["format"]["schema"]), encoding="utf-8")
    prompt = "\n\n".join([request.get("instructions") or "", *(part["content"] for part in request["inputs"])])
    command = [executable, "-a", "never", "exec", "--ephemeral", "--ignore-user-config", "--ignore-rules",
               "--skip-git-repo-check", "-s", "read-only", "--disable", "shell_tool", "--disable", "apps",
               "--disable", "multi_agent", "-m", request["model"], "-c", 'model_reasoning_effort="low"',
               "--output-schema", str(schema.resolve()), "-o", str(answer.resolve()), "-"]
    run = subprocess.run(command, input=prompt.encode("utf-8"), cwd=directory, capture_output=True, timeout=300)
    if run.returncode or not answer.is_file():
        (directory / "provider.stderr").write_bytes(run.stderr)
        raise RuntimeError(f"The independent subscription generation exited {run.returncode}")
    return answer.read_text(encoding="utf-8")


if __name__ == "__main__":
    serve(Path(sys.argv[1]))
