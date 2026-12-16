"""Synthetic SQLite and SDK doubles. No Core, model weights or installed data."""
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import hashlib
import sys
import threading

import pytest
import yaml

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL))
from handlers import durable, main, worker, event_tools
from handlers.store import Store
from handlers.segments import Voice, Word


@pytest.fixture
def cpu(tmp_path, monkeypatch):
    store = Store(tmp_path)
    manifest = yaml.safe_load((SKILL / "skill.yaml").read_text(encoding="utf8"))
    migrations = manifest["data_lifecycle"]["databases"][0]["migrations"]
    with store.connect(write=True) as db:
        db.execute("INSERT INTO recordings VALUES (?, 'test', 'test.wav', 48000, 2, 16000, 1, 0)", ("a"*64,))
        for migration in migrations:
            for sql in migration["statements"]:
                db.execute(sql)
    for module in (main, event_tools):
        monkeypatch.setattr(module, "_store", lambda: store)
    monkeypatch.setattr(Store, "recording_path", lambda *args: tmp_path / "test.wav")
    monkeypatch.setattr(main.access, "require", Mock())
    call = {"request_id": "first", "webspace_id": "test"}
    monkeypatch.setattr(main.access, "invocation", lambda: call)
    follow = Mock()
    follow.is_replay.return_value = False
    follow.get.return_value = None
    monkeypatch.setattr(durable, "continuations", follow)
    api = Mock()
    attempts = {}
    api.python_spec.side_effect = lambda key, module, args, **kw: key
    api.submit.side_effect = lambda key, **kw: attempts.setdefault(
        key, SimpleNamespace(attempt_id="physical-"+key, status="running"))
    api.reconcile.side_effect = lambda attempt: attempts[attempt.removeprefix("physical-")]
    monkeypatch.setattr(durable, "execution", api)
    return SimpleNamespace(store=store, api=api, call=call, follow=follow, attempts=attempts)


def enqueue():
    return main.enqueue("a"*64)["job_id"]


def test_replay_between_windows_and_after_result(cpu, monkeypatch):
    job = enqueue()
    token, = cpu.attempts
    cpu.call["request_id"] = "neighbor"
    assert enqueue() == job
    cpu.api.submit.assert_called_once()
    cpu.api.reconcile.assert_called_once_with(cpu.attempts[token].attempt_id)
    cpu.follow.is_replay.return_value = True
    cpu.call["request_id"] = "first"

    class Engine:
        check = Mock()
        diarize = Mock(return_value=[Voice(1000, 1400, 1), Voice(25200, 25600, 2)])
        starts = []

        @contextmanager
        def recognition(self):
            def recognize(path, start, end, channel):
                self.starts.append(start)
                if len(self.starts) == 2:
                    raise SystemExit
                return [Word("test", 1000, 1400)] if not start else [Word("done", 25200, 25600)]
            yield recognize

    engine = Engine()
    def run(key):
        worker.work(Store(cpu.store.root, initialized=True), engine, threading.Event(), job_id=job, token=key)

    with pytest.raises(SystemExit):
        run(token)
    assert cpu.store.completed_windows(job) == {0}
    assert enqueue() == job
    assert len(cpu.attempts) == 1
    cpu.attempts[token].status = "lost"
    assert enqueue() == job
    first, second = cpu.attempts
    run(first)
    run(second)
    assert engine.starts.count(0) == 1
    engine.diarize.assert_called_once()
    assert cpu.store.job(job)["state"] == "succeeded"
    result = cpu.store.transcript(job)
    cpu.attempts[second].status = "failed"
    assert enqueue() == job
    assert cpu.store.transcript(job) == result
    assert len(cpu.attempts) == 2
    cpu.follow.complete.assert_called()
    binding = Mock()
    binding.put_bytes.side_effect = lambda name, data, **kw: {
        "digest": "sha256:" + hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(main.blob, "store", lambda name: binding)
    assert main.export_job(job) == main.export_job(job)
    with cpu.store.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM exports").fetchone()[0] == 1


def test_cancel_lost_and_manual_resume(cpu):
    job = enqueue()
    token, = cpu.attempts
    cpu.store.claim(job)
    main.cancel(job, cpu.store.job(job)["revision"])
    cpu.attempts[token].status = "lost"
    enqueue()
    assert cpu.store.job(job)["state"] == "cancelled"
    enqueue()
    assert len(cpu.attempts) == 1
    rev = cpu.store.job(job)["revision"]
    cpu.call["request_id"] = "manual"
    main.resume(job, rev)
    cpu.follow.is_replay.return_value = True
    main.resume(job, rev)
    assert len(cpu.attempts) == 2
    assert cpu.store.job(job)["state"] == "queued"


def test_rehydrate_without_invocation(cpu, monkeypatch):
    job = enqueue()
    token, = cpu.attempts
    monkeypatch.setattr(main, "_start", Mock())
    cpu.store.claim(job)
    cpu.store.save_window(job, 0, 25000, [])
    cpu.store.on_commit = Mock()
    cpu.follow.reset_mock()
    cpu.api.reset_mock()
    with monkeypatch.context() as hook:
        hook.setattr(main.access, "invocation", lambda: None)
        assert main.rehydrate()["rehydrated"]
        cpu.store.on_commit.assert_called()
        assert worker.current(cpu.store, job, token)
        assert not cpu.follow.mock_calls
        assert not cpu.api.mock_calls
    cpu.follow.is_replay.return_value = True
    assert enqueue() == job
    cpu.api.reconcile.assert_called_once_with(cpu.attempts[token].attempt_id)
    cpu.api.submit.assert_not_called()
    cpu.follow.reset_mock()
    cpu.api.reset_mock()
    cpu.follow.is_replay.return_value = False
    with monkeypatch.context() as hook:
        hook.setattr(main.access, "invocation", lambda: None)
        assert main.drain()["drained"]
        assert not worker.current(cpu.store, job, token)
        assert main.rehydrate()["rehydrated"]
        assert not worker.current(cpu.store, job, token)
        assert not cpu.follow.mock_calls
        assert not cpu.api.mock_calls
    row = cpu.store.job(job)
    assert row["state"] == "cancelled"
    cpu.call["request_id"] = "resume-after-cutover"
    main.resume(job, row["revision"])
    assert cpu.store.completed_windows(job) == {0}
    assert worker.current(cpu.store, job, next(reversed(cpu.attempts)))


def test_manual_generation_after_exhaustion(cpu):
    job = enqueue()
    deliver = enqueue
    generations = set()
    for request in ("first", "manual-one", "manual-two"):
        cpu.call["request_id"] = request
        cpu.follow.is_replay.return_value = False
        if request != "first":
            revision = cpu.store.job(job)["revision"]
            def deliver():
                main.resume(job, revision)
            deliver()
        generation = cpu.api.python_spec.call_args.kwargs["sample_generation"]
        assert generation not in generations
        generations.add(generation)
        cpu.follow.is_replay.return_value = True
        deliver()
        for _ in range(durable.LIMIT):
            spec = cpu.api.python_spec.call_args.kwargs
            assert spec["run_id"] == job
            assert spec["sample_generation"] == generation
            cpu.attempts[next(reversed(cpu.attempts))].status = "lost"
            deliver()
        deliver()
        assert cpu.store.job(job)["state"] == "failed"
        assert cpu.api.submit.call_count == len(generations) * durable.LIMIT


def test_event_replay_uses_original_tracks(cpu, monkeypatch):
    layout = Mock(return_value={"tracks": [{"recording_id": "a"*64}]})
    monkeypatch.setattr(event_tools.Meetings, "layout", layout)
    jobs = event_tools.process_event("test")["jobs"]
    cpu.follow.is_replay.return_value = True
    layout.return_value = {"tracks": []}
    assert event_tools.process_event("test")["jobs"] == jobs
    layout.assert_called_once()


def test_interrupted_receipt_commit(cpu):
    submit = cpu.api.submit.side_effect

    def interrupt(*args, **kwargs):
        submit(*args, **kwargs)
        raise SystemExit

    cpu.api.submit.side_effect = interrupt
    with pytest.raises(SystemExit):
        enqueue()
    cpu.api.submit.side_effect = submit
    cpu.follow.is_replay.return_value = True
    job = enqueue()
    token, = cpu.attempts
    assert len(cpu.store.jobs()) == 1
    assert worker.current(cpu.store, job, token)
    assert cpu.api.submit.call_args_list[0] == cpu.api.submit.call_args_list[1]


def test_stream_restarts_before_voice_commit(cpu):
    job = enqueue()
    token, = cpu.attempts

    class Engine:
        check = Mock()
        calls = 0

        def diarize(self, path, start, end, channel, checkpoint):
            self.calls += 1
            assert cpu.store.job(job)["processed_ms"] == 0
            checkpoint(9000)
            raise SystemExit

    engine = Engine()
    for _ in range(2):
        token = next(reversed(cpu.attempts))
        with pytest.raises(SystemExit):
            worker.work(cpu.store, engine, threading.Event(), job_id=job, token=token)
        assert cpu.store.job(job)["voices"] is None
        assert main._job_rows(cpu.store)[0]["task"]["stage_id"] == "diarization"
        cpu.attempts[token].status = "lost"
        enqueue()
    assert engine.calls == 2


def test_detached_progress_reaches_push_projection(cpu, monkeypatch):
    from contextlib import nullcontext
    from handlers import live_queue

    job = enqueue()
    observed = threading.Event()
    ready = threading.Event()

    def publish(slot, payload, **kwargs):
        progress = payload["items"][0]["task"]["progress"]["completed"]
        if progress == 500:
            observed.set()
        ready.set()
        return SimpleNamespace(written=True)

    monkeypatch.setattr(live_queue.access, "caller", lambda: {"id": "test"})
    monkeypatch.setattr(live_queue, "use_current_skill", lambda skill: nullcontext())
    runtime = SimpleNamespace(set_if_changed_sync=publish)
    monkeypatch.setattr(live_queue, "get_projection_runtime", lambda skill: runtime)
    live_queue.observe_queue(cpu.store, main._job_rows)
    try:
        assert ready.wait(5)
        detached = Store(cpu.store.root, initialized=True)
        detached.progress(job, "diarization", 500)
        assert observed.wait(5)
    finally:
        assert live_queue.stop_observing(cpu.store.root, 5)
