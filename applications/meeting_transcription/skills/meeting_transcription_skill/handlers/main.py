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
from .engine import CpuEngine
from .export import document, timestamp
from .segments import REVIEW_LABELS
from .store import Store
from .worker import work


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
    return Store(root)


def _store() -> Store:
    return _data(skill_data_root_path())


def _monitor(store: Store, stop: threading.Event) -> None:
    engine = CpuEngine(store.root / "models")
    while not stop.is_set():
        work(store, engine, stop)
        stop.wait(1)


def _start(store: Store) -> None:
    with _worker_lock:
        entry = _workers.get(store.root)
        if store.root in _drained or (entry is not None and entry[0].is_alive()):
            return
        stop = threading.Event()
        thread = threading.Thread(target=_monitor, args=(store, stop), daemon=True, name="meeting-transcription")
        _workers[store.root] = (thread, stop)
        thread.start()


def _stop(root: Path, *, wait: float = 0) -> bool:
    with _worker_lock:
        _drained.add(root)
        entry = _workers.get(root)
        if entry is None:
            return True
        thread, stop = entry
        stop.set()
    thread.join(timeout=wait)
    if thread.is_alive():
        return False
    with _worker_lock:
        if _workers.get(root) == entry:
            _workers.pop(root)
    return True


@subscribe("sys.ready")
def on_ready(event):
    _start(_store())


@subscribe("subnet.stopping")
def on_stopping(event):
    _stop(skill_data_root_path().resolve())


@tool(summary="Остановить вычислитель перед сменой runtime.", side_effects="local_write")
def drain(**kwargs) -> dict:
    access.require("workspace.write")
    stopped = _stop(skill_data_root_path().resolve(), wait=30)
    return {"ok": stopped, "drained": stopped}


@tool(summary="Возобновить очередь после запуска runtime.", side_effects="local_write")
def rehydrate(**kwargs) -> dict:
    access.require("workspace.write")
    store = _store()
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


@tool(summary="Показать локальные записи, задания и состояние выбранной стенограммы.", side_effects="none")
def snapshot(job_id: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    jobs = [
        {
            "id": row["id"], "title": row["title"], "status": STATE_LABELS[row["state"]],
            "interval": f"{timestamp(row['start_ms'], fractions=False)} – {timestamp(row['end_ms'], fractions=False)}",
            "channel": {"mix": "Смесь", "left": "Левый", "right": "Правый"}[row["channel"]],
            "state": row["state"], "revision": row["revision"],
        }
        for row in store.jobs()
    ]
    recordings = [
        {"value": row["id"], "label": f"{row['title']} · {timestamp(row['duration_ms'], fractions=False)}"}
        for row in store.recordings()
    ]
    job = store.job(job_id) if job_id else None
    return {"ok": True, "recordings": recordings, "jobs": jobs, "task": _task(job) if job else None}


@tool(summary="Поставить выбранную запись или фрагмент в локальную очередь.", side_effects="local_write")
def enqueue(recording_id: str, start_s: float = 0, end_s: float | None = None, channel: str = "mix") -> dict:
    access.require("workspace.write")
    store = _store()
    CpuEngine(store.root / "models").check()
    job_id = store.enqueue(recording_id, round(start_s * 1000), None if end_s is None else round(end_s * 1000), channel)
    _start(store)
    return {"ok": True, "job_id": job_id}


@tool(summary="Запросить остановку текущего задания.", side_effects="local_write")
def cancel(run_id: str, revision: int) -> dict:
    access.require("workspace.write")
    _store().request_cancel(run_id, revision)
    return {"ok": True}


@tool(summary="Продолжить остановленное задание с контрольной точки.", side_effects="local_write")
def resume(job_id: str, revision: int) -> dict:
    access.require("workspace.write")
    store = _store()
    CpuEngine(store.root / "models").check()
    store.requeue(job_id, revision)
    _start(store)
    return {"ok": True}


@tool(summary="Прочитать страницу реплик и список говорящих.", side_effects="none")
def transcript(job_id: str = "", only_review: bool = False, cursor: str = "") -> dict:
    access.require("workspace.read")
    if not job_id:
        return {"ok": True, "items": [], "total": 0, "speakers": [], "speaker_options": [], "merge_options": []}
    offset = int(cursor or 0)
    data = _store().transcript(job_id, only_review=only_review, offset=offset, limit=PAGE_SIZE)
    speakers = [{**row, "revision": data["job"]["revision"]} for row in data["speakers"]]
    choices = [{"value": row["id"], "label": row["name"]} for row in speakers]
    return {
        "ok": True, "total": data["total"], "speakers": speakers,
        "cursor": cursor, "limit": PAGE_SIZE,
        "next_cursor": str(offset + PAGE_SIZE) if offset + PAGE_SIZE < data["total"] else "",
        "speaker_options": [{"value": 0, "label": "Говорящий не установлен"}, *choices],
        "merge_options": [{"value": 0, "label": "Отдельная метка"}, *choices],
        "items": [
            {
                "id": row["id"], "time": timestamp(row["start_ms"], fractions=False),
                "speaker": row["speaker_name"] or "—", "text": row["text"] or "[Не разобрано]",
                "review": ("Проверено" if row["verified"] else ", ".join(REVIEW_LABELS[flag] for flag in row["flags"])),
            }
            for row in data["replies"]
        ],
    }


@tool(summary="Открыть текст и ревизию выбранной реплики.", side_effects="none")
def reply(job_id: str = "", reply_id: int = 0) -> dict:
    access.require("workspace.read")
    if not job_id or not reply_id:
        return {"ok": True, "records": []}
    row = _store().reply(job_id, reply_id)
    return {
        "ok": True, "records": [{
            "id": row["id"], "job_id": job_id, "revision": row["revision"],
            "text": row["text"], "speaker_id": row["speaker_id"] or 0,
        }],
    }


@tool(summary="Прочитать короткий звуковой фрагмент выбранной реплики.", side_effects="none")
def listen(job_id: str = "", reply_id: int = 0) -> dict:
    access.require("workspace.read")
    if not job_id or not reply_id:
        return {"ok": True, "clip": None}
    store = _store()
    row = store.reply(job_id, reply_id)
    recording = store.recording(store.job(job_id)["recording_id"])
    first = max(0, row["start_ms"] - 250)
    last = min(recording["duration_ms"], row["end_ms"] + 250, first + 30_000)
    content = preview_bytes(store.recording_path(recording), first, last)
    return {
        "ok": True,
        "clip": {
            "kind": "audio",
            "audio": "data:audio/wav;base64," + b64encode(content).decode("ascii"),
            "interval": f"{timestamp(first)} – {timestamp(last)}",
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
def export_job(job_id: str, format_name: str) -> dict:
    access.require("workspace.write")
    store = _store()
    data = store.transcript(job_id)
    content = document(data, format_name).encode("utf-8")
    filename = f"transcript-{job_id[:8]}-r{data['job']['revision']}.{format_name}"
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
