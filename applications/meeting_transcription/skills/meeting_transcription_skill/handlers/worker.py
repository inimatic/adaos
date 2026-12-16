from __future__ import annotations

from dataclasses import asdict
import json
import threading

from filelock import FileLock, Timeout

from .engine import PROFILE, CpuEngine
from .segments import CONTEXT_MS, Voice, build_replies, recognition_windows
from .store import Store


def _process(store: Store, engine: CpuEngine, job_id: str, stop: threading.Event) -> None:
    job = store.job(job_id)
    if job["profile"] != PROFILE:
        engine = engine.for_profile(job["profile"])
    path = store.recording_path(store.recording(job["recording_id"]))
    start_ms, end_ms, channel = job["start_ms"], job["end_ms"], job["channel"]
    engine.check()

    def checkpoint(diarization_ms: int | None = None) -> None:
        if stop.is_set() or store.cancellation_requested(job_id):
            raise InterruptedError
        if diarization_ms is not None:
            store.progress(job_id, "diarization", diarization_ms)

    checkpoint()
    if job["voices"] is None:
        store.progress(job_id, "diarization", 0)
        voices = engine.diarize(path, start_ms, end_ms, channel, checkpoint)
        checkpoint()
        store.save_voices(job_id, [asdict(voice) for voice in voices])
    else:
        voices = [Voice(**item) for item in json.loads(job["voices"])]

    windows = list(recognition_windows(start_ms, end_ms, voices))
    completed = store.completed_windows(job_id)
    if len(completed) < len(windows):
        with engine.recognition() as recognize:
            for number, (first, last) in enumerate(windows):
                if number in completed:
                    continue
                checkpoint()
                words = recognize(path, max(start_ms, first - CONTEXT_MS), min(end_ms, last + CONTEXT_MS), channel)
                replies = build_replies(words, voices, first, last)
                store.save_window(job_id, number, last - start_ms, replies)
    checkpoint()
    store.finish(job_id, len(windows))


def work(store: Store, engine: CpuEngine, stop: threading.Event, *, job_id: str | None = None, token: str | None = None) -> None:
    lock = FileLock(store.root / "worker.lock")
    try:
        with lock.acquire(timeout=-1 if token else 0):
            if token and not current(store, job_id, token):
                return
            while not stop.is_set() and (claimed := store.claim(job_id)):
                try:
                    _process(store, engine, claimed, stop)
                except (InterruptedError, KeyboardInterrupt):
                    store.settle(claimed, "queued")
                    return
                except Exception as exc:
                    store.settle(claimed, "failed", f"{type(exc).__name__}: {exc}"[:300])
                if job_id is not None:
                    return
    except Timeout:
        return


def current(store, job_id, token):
    with store.connect() as db:
        return bool(db.execute(
            """SELECT 1 FROM cpu_attempts WHERE job_id=? AND token=?
               AND NOT EXISTS (SELECT 1 FROM cpu_fence)""", (job_id, token)
        ).fetchone())


def detached(job_id, token):
    from adaos.sdk.skill_env import skill_data_root_path

    # Core prepared the owner database before admission. No caller context here.
    store = Store(skill_data_root_path(), initialized=True)

    class Fence:
        def is_set(self):
            return not current(store, job_id, token)

    work(store, CpuEngine(store.root / "models"), Fence(), job_id=job_id, token=token)


if __name__ == "__main__":
    import sys
    detached(*sys.argv[1:])
