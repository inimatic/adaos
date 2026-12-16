from __future__ import annotations

from base64 import b64encode
from functools import lru_cache
from pathlib import Path
import threading
from types import MappingProxyType
from urllib.parse import quote, urlencode

from adaos.sdk import access
from adaos.sdk.core.decorators import subscribe, tool
from adaos.sdk.data import blob
from adaos.sdk.skill_env import skill_data_root_path

from .audio import preview_bytes
from .alignment_jobs import work_alignments
from .export import document, timestamp
from .live_queue import observe_queue, stop_observing
from .models import DIAR, PROFILE, PROFILES
from .review_scope import resolve_discussion
from .segments import CONTEXT_MS, REVIEW_LABELS
from .store import Store
from . import durable
from adaos.sdk.data.lifecycle import ensure_database


PAGE_SIZE = 50
STATE_LABELS = MappingProxyType({
    "queued": "В очереди", "running": "Обрабатывается", "succeeded": "Готово",
    "cancelled": "Остановлено", "failed": "Требует внимания",
})
STAGES = {"diarization": "Кто говорит", "recognition": "Что сказано"}
EXPORT_MIME = {"json": "application/json", "md": "text/markdown", "vtt": "text/vtt"}
_worker_lock = threading.Lock()
_workers: dict[Path, tuple[threading.Thread, threading.Event]] = {}
_drained: set[Path] = set()


@lru_cache(maxsize=8)
def _data(root: Path) -> Store:
    ensure_database("transcription.sqlite3")
    return Store(root, initialized=True)


def _store() -> Store:
    return _data(skill_data_root_path())


def _monitor(store: Store, stop: threading.Event) -> None:
    while not stop.is_set():
        work_alignments(store, stop)
        stop.wait(1)


def _start(store: Store) -> None:
    with _worker_lock:
        entry = _workers.get(store.root)
        if store.root in _drained or (entry is not None and entry[0].is_alive()):
            return
        stop = threading.Event()
        thread = threading.Thread(target=_monitor, args=(store, stop), daemon=True, name="meeting-alignment")
        _workers[store.root] = (thread, stop)
        thread.start()


def _stop(root: Path, *, wait: float = 0) -> bool:
    with _worker_lock:
        _drained.add(root)
        entry = _workers.get(root)
        if entry is None:
            return stop_observing(root, wait)
        thread, stop = entry
        stop.set()
    thread.join(timeout=wait)
    if thread.is_alive():
        return False
    with _worker_lock:
        if _workers.get(root) == entry:
            _workers.pop(root)
    return stop_observing(root, wait)


@subscribe("sys.ready")
def on_ready(event):
    _start(_store())


@subscribe("subnet.stopping")
def on_stopping(event):
    _stop(skill_data_root_path().resolve())


@tool(summary="Остановить вычислитель перед сменой runtime.", side_effects="local_write")
def drain(**kwargs) -> dict:
    access.require("workspace.write")
    store = _store()
    stopped = durable.drain(store) and _stop(store.root, wait=30)
    return {"ok": stopped, "drained": stopped}


@tool(summary="Возобновить очередь после запуска runtime.", side_effects="local_write")
def rehydrate(**kwargs) -> dict:
    access.require("workspace.write")
    store = _store()
    durable.rehydrate(store)
    with _worker_lock:
        _drained.discard(store.root)
    _start(store)
    return {"ok": True, "rehydrated": True}


def _task(job: dict) -> dict:
    state = job["state"]
    stage_id = job["stage"]
    duration = job["end_ms"] - job["start_ms"]
    status = "completed" if state == "succeeded" else state
    if state == "running" and job["cancel_requested"]:
        status = "cancelling"
    stages = []
    for key, label in STAGES.items():
        stage_state = "pending"
        if state == "succeeded" or (key == "diarization" and stage_id == "recognition"):
            stage_state = "completed"
        elif key == stage_id and state != "queued":
            stage_state = state
        stages.append({"id": key, "label": label, "status": stage_state})
    return {
        "id": job["id"], "revision": job["revision"], "status": status, "label": "Обработка на CPU",
        "stage_id": stage_id, "stages": stages, "can_cancel": state in {"queued", "running"} and status != "cancelling",
        "progress": {"completed": min(duration, job["processed_ms"]), "total": duration, "unit": "мс"},
        **({"error": job["error"]} if job["error"] else {}),
    }


def _job_rows(store: Store) -> list[dict]:
    return [
        {
            "id": row["id"], "title": row["title"], "status": STATE_LABELS[row["state"]],
            "interval": f"{timestamp(row['start_ms'], fractions=False)} – {timestamp(row['end_ms'], fractions=False)}",
            "channel": {"mix": "Смесь", "left": "Левый", "right": "Правый"}[row["channel"]],
            "state": row["state"], "revision": row["revision"],
            "model": PROFILES.get(row["profile"], (row["profile"],))[0],
            "task": _task(row),
        }
        for row in store.jobs()
    ]


@tool(summary="Показать локальные записи, задания и состояние выбранной стенограммы.", side_effects="none")
def snapshot(job_id: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    job = store.job(job_id) if job_id else None
    return {"ok": True, **_choices(store), "jobs": _job_rows(store), "task": _task(job) if job else None}


def _choices(store: Store) -> dict:
    recordings = [
        {"value": row["id"], "label": f"{row['title']} · {timestamp(row['duration_ms'], fractions=False)}"}
        for row in store.recordings()
    ]
    models = store.root / "models"
    profiles = []
    for profile, (title, weights) in PROFILES.items():
        available = (models / weights).is_file() and (models / DIAR).is_file()
        profiles.append({"value": profile, "label": title if available else f"{title} · нужны веса", "available": available})
    return {"recordings": recordings, "profiles": profiles}


@tool(summary="Список локальных записей и профилей для выбора в форме.", side_effects="none")
def processing_options() -> dict:
    access.require("workspace.read")
    store = _store()
    with _worker_lock:
        if store.root not in _drained:
            observe_queue(store, _job_rows)
    if access.caller() is not None:
        _start(store)
    return {"ok": True, **_choices(store)}


@tool(summary="Поставить выбранную запись или фрагмент в локальную очередь.", side_effects="local_write")
def enqueue(recording_id: str, start_s: float = 0, end_s: float | None = None, channel: str = "mix",
            profile: str = PROFILE) -> dict:
    access.require("workspace.write")
    store = _store()

    def capture():
        job_id = store.enqueue(recording_id, round(start_s * 1000), None if end_s is None else round(end_s * 1000), channel, profile)
        return [job_id]

    jobs = durable.dispatch(store, "enqueue", capture)
    return {"ok": True, "job_id": jobs[0]}


@tool(summary="Запросить остановку текущего задания.", side_effects="local_write")
def cancel(run_id: str, revision: int) -> dict:
    access.require("workspace.write")
    _store().request_cancel(run_id, revision)
    return {"ok": True}


@tool(summary="Продолжить остановленное задание с контрольной точки.", side_effects="local_write")
def resume(job_id: str, revision: int) -> dict:
    access.require("workspace.write")
    store = _store()

    def capture():
        store.requeue(job_id, revision)
        return [job_id]

    durable.dispatch(store, "resume", capture)
    return {"ok": True}


@tool(summary="Прочитать страницу реплик и список говорящих.", side_effects="none")
def transcript(job_id: str = "", only_review: bool = False, cursor: str = "", event_id: str = "",
               section_id: str = "", location: str = "", profile: str = PROFILE, recording_id: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    discussion = resolve_discussion(store, event_id, section_id, location, profile, recording_id)
    if event_id:
        job_id = discussion.job_id if discussion else ""
    if not job_id:
        return {"ok": True, "items": [], "total": 0, "speakers": [], "speaker_options": [], "merge_options": []}
    offset = int(cursor or 0)
    data = store.transcript(job_id, only_review=only_review, offset=offset, limit=PAGE_SIZE,
                            bounds=discussion.bounds if discussion else None)
    speakers = [{**row, "job_id": job_id, "revision": data["job"]["revision"]} for row in data["speakers"]]
    choices = [{"value": row["id"], "label": row["name"]} for row in speakers]
    rows = [discussion.project(row) for row in data["replies"]] if discussion else data["replies"]
    return {
        "ok": True, "total": data["total"], "speakers": speakers,
        "cursor": cursor, "limit": PAGE_SIZE,
        "next_cursor": str(offset + PAGE_SIZE) if offset + PAGE_SIZE < data["total"] else "",
        "speaker_options": [{"value": 0, "label": "Говорящий не установлен"}, *choices],
        "merge_options": [{"value": 0, "label": "Отдельная метка"}, *choices],
        "items": [
            {
                "id": row["id"], "time": timestamp(row["start_ms"]),
                "speaker": row["speaker_name"] or "—", "text": row["text"] or "[Не разобрано]",
                "review": ("Граница секции" if row.get("cut") else "Проверено" if row["verified"]
                           else ", ".join(REVIEW_LABELS[flag] for flag in row["flags"])),
                "can_edit": not row.get("cut", False),
            }
            for row in rows
        ],
    }


@tool(summary="Открыть текст и ревизию выбранной реплики.", side_effects="none")
def reply(job_id: str = "", reply_id: int = 0, event_id: str = "", section_id: str = "",
          location: str = "", profile: str = PROFILE, recording_id: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    discussion = resolve_discussion(store, event_id, section_id, location, profile, recording_id)
    if event_id:
        job_id = discussion.job_id if discussion else ""
    if not job_id or not reply_id:
        return {"ok": True, "records": []}
    row = store.reply(job_id, reply_id)
    if discussion and discussion.project(row)["cut"]:
        return {"ok": True, "records": []}
    return {
        "ok": True, "records": [{
            "id": row["id"], "job_id": job_id, "revision": row["revision"],
            "text": row["text"], "speaker_id": row["speaker_id"] or 0,
        }],
    }


@tool(summary="Прочитать короткий звуковой фрагмент выбранной реплики.", side_effects="none")
def listen(job_id: str = "", reply_id: int = 0, event_id: str = "", section_id: str = "",
           location: str = "", profile: str = PROFILE, recording_id: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    discussion = resolve_discussion(store, event_id, section_id, location, profile, recording_id)
    if event_id:
        job_id = discussion.job_id if discussion else ""
    if not job_id or not reply_id:
        return {"ok": True, "clip": None}
    row = store.reply(job_id, reply_id)
    recording = store.recording(store.job(job_id)["recording_id"])
    padding = CONTEXT_MS if "asr_gap" in row["flags"] else 250
    from_ms, to_ms = discussion.bounds if discussion else (0, recording["duration_ms"])
    first = max(from_ms, row["start_ms"] - padding)
    last = min(to_ms, row["end_ms"] + padding, first + 30_000)
    if first >= last:
        return {"ok": True, "clip": None}
    content = preview_bytes(store.recording_path(recording), first, last)
    return {
        "ok": True,
        "clip": {
            "kind": "audio",
            "audio": "data:audio/wav;base64," + b64encode(content).decode("ascii"),
            "interval": (f"{timestamp(discussion.clock.meeting(first))} – {timestamp(discussion.clock.meeting(last))}"
                         if discussion else f"{timestamp(first)} – {timestamp(last)}"),
        },
    }


@tool(summary="Сохранить проверенный текст и говорящего.", side_effects="local_write")
def edit_reply(job_id: str, reply_id: int, revision: int, text: str, speaker_id: int = 0) -> dict:
    access.require("workspace.write")
    _store().edit_reply(job_id, reply_id, revision, text, speaker_id or None)
    return {"ok": True}


@tool(summary="Переименовать говорящего или объединить две метки.", side_effects="local_write")
def edit_speaker(job_id: str, speaker_id: int, revision: int, name: str = "", into_id: int | None = None) -> dict:
    access.require("workspace.write")
    _store().change_speaker(job_id, speaker_id, revision, name=name, into_id=into_id or None)
    return {"ok": True}


@tool(summary="Подготовить скачивание стенограммы.", side_effects="local_write")
def export_job(job_id: str = "", format_name: str = "md", event_id: str = "", section_id: str = "",
               location: str = "", profile: str = PROFILE, recording_id: str = "") -> dict:
    access.require("workspace.write")
    if format_name != "md":
        raise ValueError("Стенограмма выгружается в Markdown")
    store = _store()
    discussion = resolve_discussion(store, event_id, section_id, location, profile, recording_id)
    if event_id and discussion is None:
        raise ValueError("У секции пока нет готовой стенограммы")
    if discussion:
        job_id = discussion.job_id
    data = store.transcript(job_id, bounds=discussion.bounds if discussion else None)
    if discussion:
        data["scope"] = discussion.metadata
        data["replies"] = [discussion.project(row) for row in data["replies"]]
    content = document(data, format_name).encode("utf-8")
    section = f"-{section_id[:8]}" if section_id else ""
    filename = f"transcript{section}-{job_id[:8]}-r{data['job']['revision']}.{format_name}"
    receipt = blob.store("exports").put_bytes(filename, content, media_type=EXPORT_MIME[format_name])
    digest = receipt["digest"]
    store.retain_export(job_id, digest, filename)
    scope = (access.invocation() or {}).get("webspace_id") or ""
    query = urlencode({"webspace_id": scope, "download": "1"}) if scope else "download=1"
    url = f"/api/tools/meeting_transcription_skill/read_export/attachments/exports/{digest.removeprefix('sha256:')}/{quote(filename)}?{query}"
    return {"ok": True, "url": url, "filename": filename}


@tool(summary="Проверить право на чтение подготовленного экспорта.", side_effects="none")
def read_export(ref: str, field_id: str = "attachment", webspace_id: str = "") -> dict:
    access.require("workspace.read")
    if not _store().can_read_export(ref):
        raise ValueError("Экспорт не найден в этом приложении")
    return {"ok": True, "ref": ref}
