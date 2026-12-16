from __future__ import annotations

import threading

from av.error import FFmpegError
from filelock import FileLock, Timeout

from .alignment import refine, signature, suggest
from .export import timestamp
from .meetings import Meetings
from .store import Store


def _process(store: Store, meetings: Meetings, job: dict, stop: threading.Event) -> None:
    event_id = job["event_id"]
    layout = meetings.layout(event_id)
    if layout["alignment"]["event_revision"] != layout["event"]["revision"]:
        raise ValueError("Шкала изменилась. Запустите совмещение снова.")
    reference = next(track for track in layout["tracks"] if track["role"] == "reference")
    ref_path = store.recording_path(store.recording(reference["recording_id"]))
    ref_duration = reference["duration_ms"]
    base = signature(ref_path, ref_duration)
    tracks = [track for track in layout["tracks"] if track["offset_ms"] is None]
    mappings = {}
    for count, track in enumerate(tracks, 1):
        if stop.is_set():
            raise InterruptedError
        key = track["recording_id"]
        try:
            path = store.recording_path(store.recording(key))
            duration = track["duration_ms"]
            coarse = suggest(base, signature(path, duration))
            match = refine(ref_path, ref_duration, path, duration, coarse) if coarse else None
        except (OSError, ValueError, FFmpegError):
            match = None
        if match:
            mappings[key] = (
                match.alignment, f"По звуку · {match.anchors} совпадений до {timestamp(match.verified_ms, fractions=False)}",
            )
        if not meetings.alignment_progress(event_id, count, f"Проверено записей · {count} из {len(tracks)}"):
            return
    if stop.is_set():
        raise InterruptedError
    note = f"Совмещено · {len(mappings)} из {len(tracks)}"
    if len(mappings) < len(tracks):
        note += " · уточните оставшиеся привязки вручную"
    meetings.settle_alignment(job, "succeeded", note, mappings)


def work_alignments(store: Store, stop: threading.Event) -> None:
    meetings = Meetings(store)
    lock = FileLock(store.root / "alignment-worker.lock")
    try:
        with lock.acquire(timeout=0):
            while not stop.is_set() and (job := meetings.claim_alignment()):
                try:
                    _process(store, meetings, job, stop)
                except InterruptedError:
                    meetings.settle_alignment(job, "queued", "Совмещение продолжится при запуске")
                    return
                except (ValueError, OSError, FFmpegError):
                    meetings.settle_alignment(job, "failed", "Не удалось сохранить совмещение. Проверьте записи и шкалу.")
    except Timeout:
        return
