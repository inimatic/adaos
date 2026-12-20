"""Qualify the production Application switcher against a local exact Core.

The caller supplies an existing task-owned Webspace and two exact release
identities. This driver uses the ordinary Open command for warmup; it never
mirrors placements, changes editions, modifies another Webspace, or creates
an isolated source checkout. A static build is served on loopback only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from functools import partial
import hashlib
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from urllib.parse import urlparse
import uuid

import psutil
import requests

from adaos.apps.cli.active_control import resolve_control_token
from adaos.domain.application import ApplicationReleaseExpectation

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import scenario_switch_benchmark as benchmark  # noqa: E402


class LocalBuildHandler(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def end_headers(self) -> None:
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def log_message(self, *_args) -> None:
        pass


class LocalBuildServer(ThreadingHTTPServer):
    # This is the private static artifact carrier, not the Core/browser
    # workload. A burst of module requests must not fail at the default small
    # Python accept queue before the actual navigation can be measured.
    request_queue_size = 128


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--hub", default="http://127.0.0.1:8777")
    parser.add_argument("--port", type=int, default=8100)
    parser.add_argument("--webspace", required=True)
    parser.add_argument("--subnet-id", required=True)
    parser.add_argument("--core-sha", required=True)
    parser.add_argument("--client-sha", required=True)
    parser.add_argument("--cases-json", type=Path, required=True)
    parser.add_argument("--build-root", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--pairs", type=int, default=20)
    parser.add_argument("--warmup-pairs", type=int, default=2)
    parser.add_argument("--compact", action="store_true")
    parser.add_argument("--require-runtime-authority", action="store_true",
                        help="Require the exact prepared native authority witness on every measured Open")
    parser.add_argument("--require-bound-runtime", action="store_true",
                        help="Prove the current menu precondition, actual Open wire and bound owner receipt")
    parser.add_argument("--prepare-only", action="store_true")
    parser.add_argument("--transport-republish-probe", action="store_true",
                        help="Verify a transport-only repair after the warmup, before measured switches")
    parser.add_argument("--qualify-presentation", action="store_true",
                        help="Require every measured target to render with current declared data")
    parser.add_argument("--max-warm-useful-data-p95-ms", type=float,
                        help="Fail if trusted browser input to exact current data exceeds the warm p95 limit")
    parser.add_argument("--trace-exact-provider-wire", action="store_true",
                        help="Retain redacted issue/tool HTTP outcomes and timings for the exact target scenarios")
    parser.add_argument("--cold-launcher-probe", action="store_true",
                        help="Click a task-owned Home launcher once; any supplied authority digest must match GET and Open")
    args = parser.parse_args()
    if args.require_bound_runtime:
        args.require_runtime_authority = True
    latency_limit = args.max_warm_useful_data_p95_ms
    if latency_limit is not None and (not math.isfinite(latency_limit) or latency_limit <= 0
            or not args.require_bound_runtime or not args.qualify_presentation
            or args.cold_launcher_probe or args.prepare_only):
        parser.error("warm latency qualification requires a positive limit, --require-bound-runtime and --qualify-presentation")
    if urlparse(args.hub).hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("this qualification profile is local-only")
    if not args.webspace.startswith("desktop-codex-"):
        parser.error("an explicit task-owned desktop-codex- Webspace is required")
    if args.cold_launcher_probe and (not args.webspace.startswith("desktop-codex-rcp-cold-")
            or args.require_runtime_authority or args.prepare_only or args.transport_republish_probe):
        parser.error("cold launcher needs a distinct cold task room and no pre-opening/repair")
    if not 1 <= args.pairs <= 100 or not 1 <= args.warmup_pairs <= 10:
        parser.error("invalid sample count")
    output = args.output.resolve()
    if not output.is_relative_to((ROOT / "e2e/artifacts").resolve()) or output == (ROOT / "e2e/artifacts").resolve():
        parser.error("output must be a separate E2E artifact directory")
    if output.exists():
        parser.error("retain previous evidence; choose a new output directory")
    build = args.build_root.resolve()
    index = build / "index.html"
    if not index.is_file():
        parser.error("build-root must contain the actual Client entry HTML")
    cases = json.loads(args.cases_json.read_text(encoding="utf-8"))
    if not isinstance(cases, list) or len(cases) != (1 if args.cold_launcher_probe else 2):
        parser.error("one exact cold target or two exact warm Application cases are required")
    for case in cases:
        required = {"application_id", "scenario_id", "release_digest"}
        allowed = required | ({"runtime_authority_digest"} if args.cold_launcher_probe else set())
        if not isinstance(case, dict) or not required <= set(case) <= allowed:
            parser.error("each case must contain Application, scenario and release identity")
        ApplicationReleaseExpectation(case["application_id"], case["release_digest"], case.get("runtime_authority_digest"))
    if len({case["scenario_id"] for case in cases}) != len(cases):
        parser.error("distinct target scenarios are required")

    base = args.hub.rstrip("/")
    token = resolve_control_token(base_url=base)
    session = requests.Session()
    session.trust_env = False
    session.headers["X-AdaOS-Token"] = token
    ping = session.get(base + "/api/ping", timeout=10)
    ping.raise_for_status()
    identity = ping.json()["runtime"]
    if identity["source"].get("commit") != args.core_sha or identity["source"].get("source_dirty") is not False:
        raise RuntimeError("Core does not report the expected clean source revision")
    room_path = f"/api/node/yjs/webspaces/{args.webspace}"
    materialization = session.get(base + room_path + "/materialization?include_runtime=0", timeout=15)
    materialization.raise_for_status()  # never create an absent/denied room here
    output.mkdir(parents=True)
    report = {
        "schema": ("adaos.rcp.live_cold_launcher_preparation.v1" if args.cold_launcher_probe
                   else "adaos.rcp.live_switcher_preparation.v1"),
        "started_at": datetime.now(timezone.utc).isoformat(),
        "runtime": identity["source"], "runtime_instance_id": identity["runtime_instance_id"],
        "webspace_id": args.webspace, "client_commit": args.client_sha,
        "client_entry_html_digest": hashlib.sha256(index.read_bytes()).hexdigest(),
        "cases": cases, "actions": [], "switch_reads": [], "ok": False,
        "qualify_presentation": args.qualify_presentation,
        "trace_exact_provider_wire": args.trace_exact_provider_wire,
        "cold_launcher_probe": args.cold_launcher_probe,
    }
    receipt = output / "preparation.json"

    def persist() -> None:
        receipt.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    def observation() -> dict:
        # Preparation follows the same bounded re-observation law as the UI.
        # Keep every actual read outcome. No Open/effect is ever retried.
        deadline = time.monotonic() + 10
        for attempt in range(3):
            started = time.perf_counter()
            response = session.get(base + room_path + "/application-switches",
                                   timeout=max(.01, deadline - time.monotonic()))
            response.raise_for_status()
            body = response.json()
            report["switch_reads"].append({"state": body.get("state"), "reason": body.get("reason"),
                "condition": body.get("condition"), "entries": len(body.get("entries", ())),
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 3)})
            persist()
            if body.get("state") != "changing" or attempt == 2:
                return body
            delay = (.15, .35)[attempt]
            if time.monotonic() + delay >= deadline:
                return body
            time.sleep(delay)
        raise AssertionError("unreachable bounded observation")

    sampler_stop = threading.Event()
    load_samples: list[dict] = []

    def sample_load() -> None:
        while not sampler_stop.is_set():
            load_samples.append({"at": time.time(), "cpu_percent": psutil.cpu_percent(interval=1),
                                 "memory_percent": psutil.virtual_memory().percent})

    sampler = threading.Thread(target=sample_load, daemon=True)
    sampler.start()
    server = None

    def launch_browser() -> int:
        nonlocal server
        server = LocalBuildServer(("127.0.0.1", args.port), partial(LocalBuildHandler, directory=str(build)))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        env = {**os.environ, "ADAOS_E2E_API": base, "ADAOS_E2E_CLIENT": f"http://127.0.0.1:{args.port}",
               "ADAOS_E2E_HUB_TOKEN": token, "ADAOS_E2E_WEBSPACE": args.webspace,
               "ADAOS_E2E_SUBNET_ID": args.subnet_id, "ADAOS_E2E_CORE_SHA": args.core_sha,
               "ADAOS_E2E_CLIENT_SHA": args.client_sha, "ADAOS_E2E_CLIENT_BUILD_DIGEST": report["client_entry_html_digest"],
               "ADAOS_E2E_ARTIFACT_DIR": str(output), "ADAOS_E2E_PROJECTION_CASES": json.dumps(cases),
               "ADAOS_E2E_MEASURED_PAIRS": str(args.pairs), "ADAOS_E2E_WARMUP_PAIRS": str(args.warmup_pairs),
               "ADAOS_E2E_COMPACT": "1" if args.compact else "0",
               "ADAOS_E2E_REQUIRE_BOUND_RUNTIME": "1" if args.require_bound_runtime else "0",
               "ADAOS_E2E_QUALIFY_PRESENTATION": "1" if args.qualify_presentation else "0",
               "ADAOS_E2E_MAX_WARM_USEFUL_DATA_P95_MS": "" if latency_limit is None else str(latency_limit),
               "ADAOS_E2E_TRACE_EXACT_PROVIDER_WIRE": "1" if args.trace_exact_provider_wire else "0",
               "ADAOS_E2E_TRANSPORT_REPUBLISH_PROBE": "1" if args.transport_republish_probe else "0",
               "ADAOS_E2E_COLD_LAUNCHER_PROBE": "1" if args.cold_launcher_probe else "0"}
        with (output / "browser.log").open("wb") as log:
            result = subprocess.run(["node", str(ROOT / "e2e/stand/browser/application-switcher-qualification.mjs")],
                                    cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
        report["browser_exit_code"] = result.returncode
        browser_receipt = output / "results.json"
        if latency_limit is not None and browser_receipt.is_file():
            observed = json.loads(browser_receipt.read_text(encoding="utf-8"))
            report["warm_useful_data_qualification"] = observed.get("warmUsefulDataQualification")
        report["ok"] = result.returncode == 0
        return result.returncode

    try:
        if args.cold_launcher_probe:
            before = materialization.json().get("materialization") or {}
            if before.get("ready") is not True or before.get("current_scenario") != "web_desktop":
                raise RuntimeError("cold launch must start at the already prepared task Home")
            # The task runner owns the normal pin operation and native
            # before/after attachment witnesses. This path sends no Open.
            return launch_browser()
        initial = observation()
        if initial.get("state") != "ready":
            raise RuntimeError("current registry/switch observation is not ready")
        for case in cases:
            target = case["scenario_id"]
            request_id = f"nav:rcp-qualification:{uuid.uuid4().hex}"
            row = {"target": target, "request_id": request_id, "ok": False}
            report["actions"].append(row)
            precondition = {}
            if args.require_bound_runtime:
                current = initial if len(report["actions"]) == 1 else observation()
                if current.get("state") != "ready" or current.get("runtime_authority_precondition") != "application_runtime_authority.v1":
                    raise RuntimeError("current runtime precondition profile unavailable")
                entry = next((entry for entry in current.get("entries", ())
                              if entry.get("scenario_id") == target), None)
                if entry is not None:
                    ApplicationReleaseExpectation(entry["application_id"], entry["release_digest"], entry["runtime_authority_digest"])
                    if (entry["application_id"], entry["release_digest"]) != (case["application_id"], case["release_digest"]):
                        raise RuntimeError("observed preparation destination changed")
                    precondition["expected_runtime_authority_digest"] = entry["runtime_authority_digest"]
                    row["precondition"] = {"runtime_authority_digest": entry["runtime_authority_digest"],
                                           "view_state": entry["view_state"]}
            start, epoch = time.perf_counter(), time.time()
            post = benchmark._request(
                base, token, "POST", room_path + "/scenario", {
                    "scenario_id": target, "expected_application_id": case["application_id"],
                    "expected_release_digest": case["release_digest"], "navigation_id": request_id,
                    **precondition,
                    "request_source": "rcp.live_switcher.preparation", "wait_for_rebuild": False,
                    "include_rebuild": True, "include_runtime": False,
                }, timeout=30,
            )
            row.update(post=post, post_duration_ms=(time.perf_counter()-start)*1000)
            persist()
            if post.get("accepted") is not True:
                raise RuntimeError("exact preparation Open rejected")
            ready = benchmark._wait_ready(
                base, token, webspace=args.webspace, target=target, request_id=request_id,
                since_epoch=epoch, timeout_s=90, poll_interval_s=.2,
            )
            row["ready_wait"] = ready
            convergence = ready.get("convergence") or {}
            actual = convergence.get("identity") or {}
            row["ok"] = not (ready.get("timeout") or ready.get("failed")) and (
                actual.get("application_id"), actual.get("application_release_digest"),
                convergence.get("navigation_id"),
            ) == (case["application_id"], case["release_digest"], request_id)
            if args.require_runtime_authority:
                witness = actual.get("runtime_authority_digest")
                if (not isinstance(witness, str) or len(witness) != 71
                        or not witness.startswith("sha256:")
                        or any(char not in "0123456789abcdef" for char in witness[7:])):
                    row["ok"] = False
                else:
                    case["runtime_authority_digest"] = witness
            if args.require_bound_runtime:
                row["bound_runtime_authority_digest"] = post.get("runtime_authority_digest")
                row["logical_attachment"] = bool(precondition and precondition["expected_runtime_authority_digest"]
                                                 != row["bound_runtime_authority_digest"])
                if not row["bound_runtime_authority_digest"] or row["bound_runtime_authority_digest"] != actual.get("runtime_authority_digest"):
                    row["ok"] = False
            persist()
            print(json.dumps({"target": target, "ok": row["ok"], **benchmark._compact_action(row)}), flush=True)
            if not row["ok"]:
                raise RuntimeError("exact preparation owner receipt missing")
        final_observation = observation()
        report["switch_observation"] = final_observation
        if final_observation.get("state") != "ready" or not all(
            any((entry["scenario_id"], entry["application_id"], entry["release_digest"]) ==
                (case["scenario_id"], case["application_id"], case["release_digest"])
                for entry in final_observation.get("entries", ()))
            for case in cases
        ):
            raise RuntimeError("prepared cases are not present in the actual switch observation")
        if args.require_bound_runtime and (
            final_observation.get("runtime_authority_precondition") != "application_runtime_authority.v1"
            or not all(any(entry.get("scenario_id") == case["scenario_id"] and
                           entry.get("runtime_authority_digest") == case["runtime_authority_digest"]
                           for entry in final_observation["entries"]) for case in cases)
        ):
            raise RuntimeError("prepared menu does not carry the actual runtime authority")
        if args.prepare_only:
            report["ok"] = True
            return 0

        return launch_browser()
    except Exception as exc:
        report["error_type"] = type(exc).__name__
        print(f"qualification stopped: {type(exc).__name__}", file=sys.stderr)
        return 1
    finally:
        if server is not None:
            server.shutdown()
            server.server_close()
        sampler_stop.set()
        sampler.join(timeout=2)
        report["host_load"] = load_samples
        report["finished_at"] = datetime.now(timezone.utc).isoformat()
        persist()
        print("receipt:", output, flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
