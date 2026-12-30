"""Run the Product Manager rehearsal against an existing AdaOS Client build."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import os
from pathlib import Path
import socket
import subprocess
import sys
from threading import Thread
import time
from urllib.request import urlopen
from uuid import uuid4

from adaos.services.storage_hygiene import managed_storage_run


ROOT = Path(__file__).resolve().parents[2]


class ClientServer(ThreadingHTTPServer):
    request_queue_size = 128


class ClientAssets(SimpleHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        super().end_headers()


@contextmanager
def serve_client(client_dist: Path):
    with ClientServer(("127.0.0.1", 0), partial(ClientAssets, directory=str(client_dist))) as server:
        listener = Thread(target=server.serve_forever, daemon=True)
        listener.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            listener.join()


def wait_for_core(url: str, process: subprocess.Popen) -> None:
    until = time.monotonic() + 55
    while time.monotonic() < until:
        if process.poll() is not None:
            raise RuntimeError(f"Isolated Core exited with status {process.returncode}")
        try:
            with urlopen(f"{url}/api/ping", timeout=1) as response:
                if response.status == 200:
                    return
        except OSError:
            time.sleep(0.25)
    raise TimeoutError("Isolated PM Core did not become ready")


def run_rehearsal(task: Path, client_url: str, output: Path, *, interactive: bool) -> None:
    scratch = task / "process-temp"
    scratch.mkdir()
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", "TEMP": str(scratch), "TMP": str(scratch)}
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        core_port = reservation.getsockname()[1]
    core_url = f"http://127.0.0.1:{core_port}"
    command = [sys.executable, "-B", str(ROOT / "e2e/stand/fixtures/workspace-preview-core.py"),
               "--runtime-dir", str(task / "runtime"), "--port", str(core_port), "--client-origin", client_url,
               "--browser-runtime-port", "8778", "--pm-rehearsal"]
    log_path = task / "core.log"
    print(f"PM rehearsal Core log: {log_path}", flush=True)
    with log_path.open("wb") as log:
        process = subprocess.Popen(command, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        try:
            wait_for_core(core_url, process)
            env.update(ADAOS_CW_PREVIEW_APP_URL=f"{client_url}/", ADAOS_CW_PREVIEW_CORE_URL=f"{core_url}/",
                       ADAOS_CW_PREVIEW_RUNTIME_AUTHORITY="http://127.0.0.1:8778/", ADAOS_CW_PREVIEW_OUTPUT=str(output),
                       ADAOS_CW_BOUND_DECISION="1", ADAOS_CW_BOUND_PREVIEW="1", ADAOS_CW_PM_REHEARSAL="1",
                       ADAOS_CW_PM_INTERACTIVE="1" if interactive else "0")
            subprocess.run(["node", "workspace-preview-conformance.mjs"], cwd=ROOT / "e2e/stand/browser",
                           env=env, check=True, timeout=None if interactive else 180)
        finally:
            if process.poll() is None:
                process.terminate()
                process.wait(timeout=10)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--client-dist", type=Path, required=True)
    parser.add_argument("--interactive", action="store_true", help="Open a local rehearsal window for manual use")
    args = parser.parse_args()
    client_dist = args.client_dist.resolve()
    if not (client_dist / "index.html").is_file():
        parser.error("--client-dist must point at an existing Client build containing index.html")

    run_id = f"pm-rehearsal-{datetime.now():%Y%m%d}-{uuid4().hex[:8]}"
    output = ROOT / "e2e/artifacts" / run_id
    with managed_storage_run(ROOT / ".tmp" / run_id, owner="e2e.pm-rehearsal", retention_class="test-run") as task:
        with serve_client(client_dist) as origin:
            run_rehearsal(task, origin, output, interactive=args.interactive)
    print(f"PM rehearsal browser evidence: {output}")


if __name__ == "__main__":
    main()
