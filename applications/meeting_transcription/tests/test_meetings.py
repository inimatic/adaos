from __future__ import annotations

from dataclasses import asdict
from pathlib import Path
import sys
import wave

import numpy as np
import pytest


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "meeting_transcription_skill"))

from handlers.alignment import suggest
from handlers.export import document
from handlers.meetings import Alignment, MeetingNotFound, Meetings, parse_clock
from handlers.models import PROFILE, WHISPER_PROFILE
from handlers.review_scope import resolve_discussion
from handlers.segments import Voice, Word, build_replies
from handlers.store import Conflict, Store


def _record(store, tmp_path, title, amplitude):
    source = tmp_path / f"{title}.wav"
    with wave.open(str(source), "wb") as target:
        target.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        target.writeframes(amplitude.to_bytes(2, "little") * 16000 * 12)
    return store.import_recording(source)["id"]


def _finish(store, recording, profile=PROFILE):
    job = store.enqueue(recording, 0, None, "mix", profile)
    assert store.claim(job) == job
    voices = [Voice(1000, 2200, 1), Voice(2500, 5000, 2)]
    words = [Word("Начало", 1000, 1300), Word("разговора.", 1460, 1900), Word("Обсуждение.", 2700, 3600)]
    store.save_voices(job, [asdict(voice) for voice in voices])
    store.save_window(job, 0, 12000, build_replies(words, voices, 0, 12000))
    store.finish(job, 1)
    return job


def test_parallel_sections_share_clock_and_keep_source_jobs(tmp_path):
    store = Store(tmp_path / "data")
    meetings = Meetings(store)
    first = _record(store, tmp_path, "Сцена", 3)
    other = _record(store, tmp_path, "Стол", 5)
    event = meetings.create("Мероприятие")["id"]
    meetings.bind(event, 1, first, "Сцена, Общий зал", "main")
    meetings.bind(event, 2, other, "Стол", "main")
    with pytest.raises(Conflict):
        meetings.align(event, 2, {other: (Alignment(-500), "Ручная привязка")})
    meetings.align(event, 3, {other: (Alignment(-500), "Ручная привязка")})
    section = meetings.save_section(event, 4, "", "Обсуждение", "00:00:01.400", "00:00:05.000", "Сцена, Стол, Общий зал")
    first_job = _finish(store, first)
    other_job = _finish(store, other)
    whisper_job = _finish(store, other, WHISPER_PROFILE)
    assert whisper_job != other_job
    assert store.enqueue(other, 0, None, "mix", WHISPER_PROFILE) == whisper_job
    reopened = Store(tmp_path / "data")
    scene = resolve_discussion(reopened, event, section, "Сцена")
    desk = resolve_discussion(reopened, event, section, "Стол")
    assert resolve_discussion(reopened, event, section, "Общий зал").job_id == first_job
    assert scene.job_id == first_job and desk.job_id == other_job
    assert scene.metadata["start_ms"] == desk.metadata["start_ms"] == 1400
    assert desk.clock.meeting(1900) == 1400
    data = reopened.transcript(scene.job_id, bounds=scene.bounds)
    first_row = scene.project(data["replies"][0])
    assert first_row["start_ms"] == 1400 and first_row["text"] == "разговора."
    assert first_row["cut"]
    data["replies"] = [scene.project(row) for row in data["replies"]]
    data["scope"] = scene.metadata
    output = document(data, "md")
    assert "Мероприятие · Сцена" in output and "00:00:01.400–00:00:05.000" in output
    assert "Начало разговора." not in output and "разговора." in output


def test_rename_and_delete_event_keep_recording_and_transcript(tmp_path):
    store = Store(tmp_path / "data")
    meetings = Meetings(store)
    first = _record(store, tmp_path, "Сцена", 3)
    other = _record(store, tmp_path, "Стол", 5)
    event = meetings.create("Исходное название")["id"]
    meetings.bind(event, 1, first, "Сцена", "main")
    meetings.bind(event, 2, other, "Стол", "main")
    section = meetings.save_section(event, 3, "", "Обсуждение", "1", "5", "Сцена, Стол")
    job = _finish(store, first)
    meetings.queue_alignment(event, 4)
    running = meetings.claim_alignment()

    renamed = meetings.rename(event, 4, "  Стратегическая    сессия  ")
    assert renamed["title"] == "Стратегическая сессия"
    assert meetings.layout(event)["sections"][0]["id"] == section
    with pytest.raises(Conflict):
        meetings.delete(event, 4)
    meetings.delete(event, renamed["revision"])

    assert not meetings.alignment_progress(event, 1, "Проверено")
    meetings.settle_alignment(running, "succeeded", "Готово", {other: (Alignment(-500), "Совмещено")})
    assert not meetings.list() and meetings.claim_alignment() is None
    with pytest.raises(MeetingNotFound):
        meetings.layout(event)
    assert store.recording(first)["id"] == first
    assert store.transcript(job)["replies"]


def test_text_versions_restore_names_and_draft_without_losing_either(tmp_path):
    store = Store(tmp_path / "data")
    job = _finish(store, _record(store, tmp_path, "Запись", 1))
    previous = store.job(job)["revision"]
    store.save_text_version(job, previous, "Первая сверка")
    row = store.transcript(job)["replies"][0]
    store.edit_reply(job, row["id"], row["revision"], "Ручная правка.", 1)
    store.change_speaker(job, 1, store.job(job)["revision"], name="Имя спикера")
    edited = store.job(job)["revision"]
    with pytest.raises(Conflict):
        store.restore_text_version(job, previous, previous)
    store.restore_text_version(job, edited, previous)
    assert store.reply(job, row["id"])["text"] == row["text"]
    assert store.reply(job, row["id"])["speaker_name"] == "Спикер 1"
    assert len(store.text_versions(job)) == 3
    store.restore_text_version(job, store.job(job)["revision"], edited)
    assert store.reply(job, row["id"])["text"] == "Ручная правка."
    assert store.reply(job, row["id"])["speaker_name"] == "Имя спикера"


def test_alignment_requires_multiple_independent_audio_matches():
    rng = np.random.default_rng(42)
    reference = rng.normal(0, 1, (14000, 4))
    candidate = reference[2080:12200] * 0.6 + rng.normal(0, 0.1, (10120, 4))
    match = suggest(reference, candidate)
    assert match is not None
    assert abs(match.alignment.offset_ms - 20800) <= 10
    assert suggest(reference, rng.normal(0, 1, candidate.shape)) is None
    assert parse_clock("−00:00:02.314") == -2314


def test_alignment_queue_recovers_and_does_not_replace_later_manual_alignment(tmp_path):
    store = Store(tmp_path / "data")
    meetings = Meetings(store)
    event = meetings.create("Шкала")["id"]
    first = _record(store, tmp_path, "Опора", 1)
    second = _record(store, tmp_path, "Микрофон", 2)
    meetings.bind(event, 1, first, "Зал", "main")
    meetings.bind(event, 2, second, "Зал", "backup")
    assert meetings.queue_alignment(event, 3) == "Совмещение в очереди"
    initial = meetings.claim_alignment()
    assert meetings.queue_alignment(event, 3) == "Сопоставление звука"
    reopened = Meetings(Store(tmp_path / "data"))
    assert reopened.claim_alignment()["event_revision"] == initial["event_revision"]
    reopened.align(event, 3, {second: (Alignment(-120), "Ручная привязка")})
    with pytest.raises(Conflict):
        reopened.settle_alignment(initial, "succeeded", "Совмещено", {second: (Alignment(-140), "По звуку")})
    reopened.settle_alignment(initial, "failed", "Шкала изменилась")
    view = reopened.layout(event)
    assert view["alignment"]["state"] == "failed"
    assert view["tracks"][1]["offset_ms"] == -120
