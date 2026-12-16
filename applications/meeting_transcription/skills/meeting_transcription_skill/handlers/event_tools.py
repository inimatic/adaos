from __future__ import annotations

from base64 import b64encode
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re

from adaos.sdk import access
from adaos.sdk.core.decorators import tool
from adaos.sdk.data import blob

from . import durable
from .audio import FORMATS, preview_bytes
from .export import timestamp
from .main import STATE_LABELS, _start, _store, _task
from .meetings import Alignment, MeetingNotFound, Meetings, ROLES, parse_clock, track_alignment
from .models import PROFILE, PROFILES
from .review_scope import resolve_discussion


UPLOAD_LIMIT = 3_000_000_000
MOSCOW = timezone(timedelta(hours=3))
TRACK_PREVIEW_MS = 15_000


def _time_label(clock: Alignment | None) -> str:
    return "Время мероприятия" if clock else "Время файла"


@tool(summary="Мероприятия, совмещённые источники и секции по общему времени.", side_effects="none")
def events(event_id: str = "", section_id: str = "", track_id: str = "") -> dict:
    access.require("workspace.read")
    meetings = Meetings(_store())
    items = meetings.list()
    result = {"ok": True, "items": items, "event": None, "events": [], "tracks": [], "sections": [],
              "discussions": [], "event_record": [], "section_record": [], "alignment_record": [],
              "alignment": None}
    if not event_id:
        return result
    try:
        data = meetings.layout(event_id)
    except MeetingNotFound:
        return result
    event = data["event"]
    sync_note = (data["alignment"] or {}).get("note", "")
    result.update(event=event, events=[{**event, "sync_status": sync_note}],
                  event_record=[{"id": event["id"], "revision": event["revision"]}],
                  alignment=data["alignment"])
    for track in data["tracks"]:
        clock = track_alignment(track)
        first = timestamp(clock.offset_ms) if clock else "—"
        last = timestamp(clock.meeting(track["duration_ms"])) if clock else "—"
        selected = {
            **track, "id": track["recording_id"], "role_name": ROLES[track["role"]],
            "first": first, "last": last, "status": track["sync_note"] or "Требуется привязка",
            "time_label": _time_label(clock),
            "offset": first if clock else "", "drift_ms_per_hour": round((track["scale"] - 1) * 3_600_000, 2),
            "revision": event["revision"],
        }
        result["tracks"].append(selected)
        if track["recording_id"] == track_id and track["role"] != "reference":
            result["alignment_record"].append(selected)
    for section in data["sections"]:
        row = {**section, "label": section["title"], "section_title": section["title"],
               "first": timestamp(section["start_ms"]), "last": timestamp(section["end_ms"]),
               "places": ", ".join(section["locations"]), "revision": event["revision"]}
        result["sections"].append(row)
        for location in section["locations"]:
            result["discussions"].append({
                "id": f"{section['id']}:{location}", "section_id": section["id"], "name": section["title"],
                "first": row["first"], "last": row["last"], "location": location,
            })
        if section["id"] == section_id:
            result["section_record"].append(row)
    return result


@tool(summary="Создать мероприятие для нескольких диктофонов.", side_effects="local_write")
def create_event(title: str) -> dict:
    access.require("workspace.write")
    return {"ok": True, "event": Meetings(_store()).create(title)}


@tool(summary="Переименовать мероприятие.", side_effects="local_write")
def rename_event(event_id: str, revision: int, title: str) -> dict:
    access.require("workspace.write")
    return {"ok": True, "event": Meetings(_store()).rename(event_id, revision, title)}


@tool(summary="Удалить мероприятие, его секции и привязки записей.", side_effects="local_write")
def delete_event(event_id: str, revision: int) -> dict:
    access.require("workspace.write")
    Meetings(_store()).delete(event_id, revision)
    return {"ok": True, "event_id": event_id}


@tool(summary="Привязать запись к мероприятию и назначить локацию микрофона.", side_effects="local_write")
def bind_recording(event_id: str, revision: int, recording_id: str, location: str, role: str = "main") -> dict:
    access.require("workspace.write")
    Meetings(_store()).bind(event_id, revision, recording_id, location, role)
    return {"ok": True, "recording_id": recording_id}


@tool(summary="Принять аудио или звуковую дорожку видео из загрузки формы.", side_effects="local_write")
def upload_media(filename: str, field_id: str, media_type: str, size_bytes: int, digest: str,
                 webspace_id: str = "") -> dict:
    access.require("workspace.write")
    if (field_id != "attachment" or not 1 <= size_bytes <= UPLOAD_LIMIT
            or Path(filename).suffix.lower() not in FORMATS
            or not (media_type.lower().startswith(("audio/", "video/")) or media_type == "application/octet-stream")):
        raise ValueError("Выберите аудио или видео до 3 ГБ")
    receipt = blob.put_upload("recordings")
    if receipt["digest"] != digest or receipt["size_bytes"] != size_bytes:
        raise ValueError("Содержимое загрузки не соответствует файлу")
    source = blob.store("recordings").materialize_path(receipt)
    _store().register_uploaded(receipt["filename"], source, digest.removeprefix("sha256:"), size_bytes)
    return receipt


@tool(summary="Проверить право доступа к загруженному файлу мероприятия.", side_effects="read_only")
def read_media(ref: str, field_id: str = "", webspace_id: str = "") -> dict:
    access.require("workspace.read")
    _store().recording(ref.removeprefix("sha256:"))
    return {"ok": True, "ref": ref}


@tool(summary="Добавить загруженный файл на общую шкалу.", side_effects="local_write")
def bind_upload(event_id: str, revision: int, attachment: str, location: str, role: str = "main") -> dict:
    access.require("workspace.write")
    match = re.fullmatch(
        r"/api/tools/meeting_transcription_skill/read_media/attachments/recordings/([0-9a-f]{64})/[^?#]+(?:\?[^#]*)?",
        attachment,
    )
    if match is None:
        raise ValueError("Выберите загруженный в это приложение файл")
    recording_id = match.group(1)
    Meetings(_store()).bind(event_id, revision, recording_id, location, role)
    return {"ok": True, "recording_id": recording_id}


@tool(summary="Совместить непривязанные записи по совпадениям в звуке.", side_effects="local_write")
def align_event(event_id: str, revision: int) -> dict:
    access.require("workspace.write")
    store = _store()
    note = Meetings(store).queue_alignment(event_id, revision)
    _start(store)
    return {"ok": True, "note": note}


@tool(summary="Уточнить начало записи и ход часов на общей шкале.", side_effects="local_write")
def set_alignment(event_id: str, revision: int, recording_id: str, offset: str, drift_ms_per_hour: float = 0) -> dict:
    access.require("workspace.write")
    mapping = Alignment(parse_clock(offset), 1 + drift_ms_per_hour / 3_600_000)
    Meetings(_store()).align(event_id, revision, {recording_id: (mapping, "Ручная привязка")})
    return {"ok": True}


@tool(summary="Сохранить секцию и параллельные локации на шкале мероприятия.", side_effects="local_write")
def save_section(event_id: str, revision: int, title: str, first: str, last: str, places: str,
                 section_id: str = "") -> dict:
    access.require("workspace.write")
    identifier = Meetings(_store()).save_section(event_id, revision, section_id, title, first, last, places)
    return {"ok": True, "section_id": identifier}


@tool(summary="Поставить в очередь все записи мероприятия с выбранным профилем CPU.", side_effects="local_write")
def process_event(event_id: str, profile: str = PROFILE) -> dict:
    access.require("workspace.write")
    store = _store()

    def capture():
        tracks = Meetings(store).layout(event_id)["tracks"]
        if not tracks:
            raise ValueError("Добавьте аудиофайлы мероприятия")
        jobs = [store.enqueue(track["recording_id"], 0, None, "mix", profile) for track in tracks]
        return jobs

    jobs = durable.dispatch(store, "process_event", capture)
    return {"ok": True, "jobs": jobs, "note": f"Обработок на CPU · {len(jobs)}"}


@tool(summary="Локации, микрофоны и результат выбранной секции.", side_effects="none")
def discussion(event_id: str = "", section_id: str = "", location: str = "", profile: str = PROFILE,
               recording_id: str = "") -> dict:
    access.require("workspace.read")
    result = {"ok": True, "info": None, "places": [], "sources": [], "task": None}
    if not event_id or not section_id:
        return result
    store = _store()
    data = Meetings(store).discussion(event_id, section_id, location, profile, recording_id)
    result["places"] = [{"id": name, "label": name} for name in data["section"]["locations"]]
    result["sources"] = [{"id": row[0]["recording_id"], "label": row[0]["title"]} for row in data["available"]]
    section = data["section"]
    result["info"] = {
        "title": section["title"], "location": data["location"],
        "interval": f"{timestamp(section['start_ms'])}–{timestamp(section['end_ms'])}",
        "state": "Назначьте и совместите запись для этой локации",
    }
    if data["selected"]:
        track, clock, first, last, job = data["selected"]
        result["info"]["source"] = track["title"]
        result["info"]["coverage"] = f"{timestamp(clock.meeting(first))}–{timestamp(clock.meeting(last))}"
        result["info"]["state"] = STATE_LABELS[job["state"]] if job else "Ожидает распознавания"
        if job:
            result["info"]["model"] = PROFILES[job["profile"]][0]
            result["task"] = _task(store.job(job["id"]))
    return result


@tool(summary="Проверить совмещение по звуку выбранной записи.", side_effects="read_only")
def preview_track(event_id: str, recording_id: str, at: str) -> dict:
    access.require("workspace.read")
    store = _store()
    tracks = Meetings(store).layout(event_id)["tracks"]
    track = next((row for row in tracks if row["recording_id"] == recording_id), None)
    if track is None:
        raise ValueError("Выберите запись этого мероприятия")
    clock = track_alignment(track)
    mapping = clock or Alignment(0)
    position = parse_clock(at)
    duration = track["duration_ms"]
    if not mapping.offset_ms <= position < mapping.meeting(duration):
        raise ValueError(f"{_time_label(clock)} вне границ записи")
    first, last = mapping.file_range(position, position + TRACK_PREVIEW_MS, duration)
    last = min(last, first + TRACK_PREVIEW_MS)
    if first >= last:
        raise ValueError("За указанным временем нет звука")
    content = preview_bytes(store.recording_path(store.recording(recording_id)), first, last)
    return {"ok": True, "clip": {
        "kind": "audio", "audio": "data:audio/wav;base64," + b64encode(content).decode("ascii"),
        "title": track["title"], "recording_id": recording_id, "event_id": event_id,
        "interval": f"{_time_label(clock)} · {timestamp(mapping.meeting(first))}–{timestamp(mapping.meeting(last))}",
    }}


@tool(summary="Прослушать первые секунды секции на общей временной шкале.", side_effects="none")
def preview_section(event_id: str, section_id: str, location: str = "", profile: str = PROFILE,
                    recording_id: str = "", at: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    data = Meetings(store).discussion(event_id, section_id, location, profile, recording_id)
    if data["selected"] is None:
        raise ValueError("Для этой секции выберите совмещённый микрофон")
    track, clock, first, last, _ = data["selected"]
    if at.strip():
        position = parse_clock(at)
        first = max(first, clock.file_range(position, position, track["duration_ms"])[0])
    if first >= last:
        raise ValueError("Выберите время внутри звука этой секции")
    last = min(last, first + 20_000)
    content = preview_bytes(store.recording_path(store.recording(track["recording_id"])), first, last)
    return {"ok": True, "clip": {
        "kind": "audio", "audio": "data:audio/wav;base64," + b64encode(content).decode("ascii"),
        "interval": f"{timestamp(clock.meeting(first))}–{timestamp(clock.meeting(last))}",
    }}


@tool(summary="Сопоставить результаты второго прогона того же микрофона в секции.", side_effects="none")
def comparison(event_id: str = "", section_id: str = "", location: str = "", profile: str = PROFILE,
               recording_id: str = "", comparison_profile: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    scope = resolve_discussion(store, event_id, section_id, location, profile, recording_id)
    if scope is None or not comparison_profile or comparison_profile == profile:
        return {"ok": True, "items": []}
    source = store.job(scope.job_id)["recording_id"]
    alternate = resolve_discussion(store, event_id, section_id, location, comparison_profile, source)
    if alternate is None:
        return {"ok": True, "items": []}
    first = max(scope.bounds[0], alternate.bounds[0])
    last = min(scope.bounds[1], alternate.bounds[1])
    if first >= last:
        return {"ok": True, "items": []}
    rows = store.transcript(alternate.job_id, bounds=(first, last), limit=50)["replies"]
    return {"ok": True, "items": [
        {"id": row["id"], "time": timestamp(row["start_ms"]), "text": row["text"] or "[Не разобрано]",
         "speaker": row["speaker_name"] or "—"}
        for row in map(alternate.project, rows)
    ]}


def _job_id(store, job_id, event_id, section_id, location, profile, recording_id):
    if not event_id:
        return job_id
    scope = resolve_discussion(store, event_id, section_id, location, profile, recording_id)
    return scope.job_id if scope else ""


@tool(summary="Сохранённые редакции выбранного прогона.", side_effects="none")
def versions(job_id: str = "", event_id: str = "", section_id: str = "", location: str = "",
             profile: str = PROFILE, recording_id: str = "") -> dict:
    access.require("workspace.read")
    store = _store()
    job_id = _job_id(store, job_id, event_id, section_id, location, profile, recording_id)
    if not job_id:
        return {"ok": True, "items": [], "records": []}
    job = store.job(job_id)
    items = [{
        **row, "id": row["revision"], "job_id": job_id, "current_revision": job["revision"],
        "saved": datetime.fromtimestamp(row["created"], MOSCOW).strftime("%d.%m.%Y %H:%M"),
    } for row in store.text_versions(job_id)]
    return {"ok": True, "items": items, "records": [{"id": "current", "job_id": job_id, "revision": job["revision"]}]}


@tool(summary="Сохранить именованную версию текущих исправлений.", side_effects="local_write")
def save_version(job_id: str, revision: int, title: str = "") -> dict:
    access.require("workspace.write")
    _store().save_text_version(job_id, revision, title)
    return {"ok": True}


@tool(summary="Восстановить версию с сохранением текущей редакции.", side_effects="local_write")
def restore_version(job_id: str, revision: int, version: int) -> dict:
    access.require("workspace.write")
    _store().restore_text_version(job_id, revision, version)
    return {"ok": True}
