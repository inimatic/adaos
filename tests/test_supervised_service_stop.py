import os
from pathlib import Path
import sys
import time

import pytest

from adaos.sdk.skills.lifecycle import supervisor_stop_event
from adaos.services.skill.service_supervisor import _resolve_service_spec, _spawn_service_process, _stop_service_cooperatively


def test_owned_service_observes_request_and_parent_pipe_loss(tmp_path, monkeypatch):
    manifest = {"runtime": {"kind": "service"}, "service": {"port": 37899, "stop_channel": "stdin-eof-v1"}}
    assert _resolve_service_spec("demo", tmp_path, manifest).stop_channel == "stdin-eof-v1"
    monkeypatch.delenv("ADAOS_SERVICE_STOP_CHANNEL", raising=False)
    with pytest.raises(RuntimeError, match="stop_channel"):
        supervisor_stop_event()
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src"),
           "ADAOS_SERVICE_STOP_CHANNEL": "stdin-eof-v1"}
    script = """from pathlib import Path
from adaos.sdk.skills.lifecycle import supervisor_stop_event
event = supervisor_stop_event()
assert event is supervisor_stop_event()
Path("ready").touch()
assert event.wait(12)
Path("journal").write_text("committed")
"""
    for stop in ("requested", "parent_eof"):
        target = tmp_path / stop
        target.mkdir()
        proc = _spawn_service_process([sys.executable, "-c", script], cwd=target, env=env, log_path=target / "log")
        try:
            end = time.monotonic() + 10
            while not (target / "ready").exists() and proc.poll() is None and time.monotonic() < end:
                time.sleep(0.03)
            assert (target / "ready").exists(), (target / "log").read_text()
            if stop == "requested":
                assert _stop_service_cooperatively(proc, 3) == 0
            else:
                proc.stdin.close()
                assert proc.wait(3) == 0
            assert (target / "journal").read_text() == "committed"
        finally:
            proc.stdin.close()
            if proc.poll() is None:
                proc.kill()
                proc.wait(3)


def test_cooperative_deadline_remains_bounded(tmp_path):
    env = {**os.environ, "ADAOS_SERVICE_STOP_CHANNEL": "stdin-eof-v1"}
    proc = _spawn_service_process([sys.executable, "-c", "import time; time.sleep(20)"], cwd=tmp_path, env=env,
                                  log_path=tmp_path / "log")
    try:
        assert _stop_service_cooperatively(proc, 0.1) is None
    finally:
        proc.kill()
        proc.wait(3)
