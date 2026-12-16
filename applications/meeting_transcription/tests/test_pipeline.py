from contextlib import contextmanager
from io import BytesIO
import json
from pathlib import Path
import subprocess
import sys
import threading
from types import SimpleNamespace
import wave

import numpy as np
import pytest


@pytest.fixture(scope="module", autouse=True)
def skill_package():
    skill = Path(__file__).parents[1] / "skills" / "meeting_transcription_skill"
    with pytest.MonkeyPatch.context() as paths:
        paths.syspath_prepend(str(skill))
        yield


def make_wav(path, duration=48):
    with wave.open(str(path), "wb") as stream:
        stream.setnchannels(2)
        stream.setsampwidth(2)
        stream.setframerate(16_000)
        samples = np.zeros((16_000, 2), dtype="<i2")
        samples[:, 0] = 1000
        samples[:, 1] = -500
        for _ in range(duration):
            stream.writeframes(samples.tobytes())


def test_processing_workbench_observes_queue_without_polling():
    scenario = Path(__file__).parents[1] / "scenarios" / "meeting_transcription" / "webui.json"
    page = json.loads(scenario.read_text(encoding="utf-8"))["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {widget["id"]: widget for widget in page["widgets"]}
    assert not page.get("autoActions")
    queue_source = widgets["meeting-jobs"]["dataSource"]
    assert queue_source == widgets["meeting-progress"]["dataSource"]
    assert queue_source["kind"] == "y" and queue_source["scope"] == "node"
    form = widgets["meeting-new"]["inputs"]["fields"]
    for field in ("recording_id", "profile"):
        source = next(item["optionsDataSource"] for item in form if item["id"] == field)
        assert source["name"] == "meeting_transcription_skill.processing_options"
        assert source["startPolicy"] == "materialization_ready"


def test_audio_uses_original_time_and_keeps_stereo_for_review(tmp_path):
    from handlers.audio import preview_bytes, read_pcm

    recording = tmp_path / "Запись.wav"
    make_wav(recording)
    left = read_pcm(recording, 11_250, 12_500, channel="left")
    right = read_pcm(recording, 11_250, 12_500, channel="right")
    assert left.shape == right.shape == (20_000,)
    assert np.mean(left) > 0 > np.mean(right)
    with wave.open(BytesIO(preview_bytes(recording, 11_250, 12_500)), "rb") as clip:
        assert clip.getnchannels() == 2
        assert clip.getnframes() == 20_000


def test_word_timing_overlap_and_window_ownership():
    from handlers.segments import Voice, Word, build_replies, words_from_result

    result = SimpleNamespace(
        text="Добрый день.", words=[],
        tokens=[
            SimpleNamespace(text="▁Доб", t0_ms=100, t1_ms=150),
            SimpleNamespace(text="рый", t0_ms=150, t1_ms=230),
            SimpleNamespace(text="▁день", t0_ms=410, t1_ms=610),
            SimpleNamespace(text=".", t0_ms=610, t1_ms=650),
        ],
    )
    assert words_from_result(result, 10_000, 12_000) == [
        Word("Добрый", 10_100, 10_230), Word("день.", 10_410, 10_650),
    ]
    words = [Word("слово", 11_880, 12_140)]
    voices = [Voice(11_500, 12_900, 1), Voice(11_750, 12_500, 2)]
    first = build_replies(words, voices, 10_000, 12_000)
    second = build_replies(words, voices, 12_000, 14_000)
    assert not any(row["text"] for row in first)
    assert second[0]["text"] == "слово"
    assert "overlap" in second[0]["flags"]
    assert "speaker_boundary" in second[0]["flags"]


def test_resume_preserves_completed_windows_and_exports_edits(tmp_path):
    from handlers.export import document
    from handlers.segments import Voice, Word
    from handlers.store import Conflict, Store
    from handlers.worker import work

    class FixtureEngine:
        diarization_calls = 0
        recognition_calls = 0

        def check(self):
            pass

        def diarize(self, path, start, end, channel, checkpoint):
            self.diarization_calls += 1
            return [Voice(1_000, 1_400, 1), Voice(22_200, 25_600, 2)]

        @contextmanager
        def recognition(self):
            def recognize(path, start, end, channel):
                self.recognition_calls += 1
                if self.recognition_calls == 2:
                    raise InterruptedError
                if start == 0:
                    return [Word("Первый", 1_000, 1_400), Word("Начало", 22_200, 22_800)]
                return [Word("Второй", 25_200, 25_600)]

            yield recognize

    recording = tmp_path / "Сессия.wav"
    make_wav(recording)
    root = tmp_path / "data"
    store = Store(root)
    item = store.import_recording(recording)
    assert store.import_recording(recording)["id"] == item["id"]
    job_id = store.enqueue(item["id"], 0, None, "mix")
    assert store.enqueue(item["id"], 0, None, "mix") == job_id
    engine = FixtureEngine()
    work(store, engine, threading.Event(), job_id=job_id)
    assert store.job(job_id)["state"] == "queued"
    assert store.completed_windows(job_id) == {0}

    reopened = Store(root)
    work(reopened, engine, threading.Event(), job_id=job_id)
    assert reopened.job(job_id)["state"] == "succeeded"
    assert engine.diarization_calls == 1
    assert engine.recognition_calls == 3
    snapshot = reopened.transcript(job_id)
    gap, = reopened.transcript(job_id, only_review=True)["replies"]
    assert (gap["start_ms"], gap["end_ms"], gap["speaker_id"]) == (22_800, 25_200, 2)
    assert gap["flags"] == ["asr_gap"]
    assert gap["text"] == ""
    reopened.edit_reply(job_id, gap["id"], gap["revision"], "Восстановлено по звуку", 2)
    assert reopened.transcript(job_id, only_review=True)["replies"] == []
    first = snapshot["replies"][0]
    reopened.edit_reply(job_id, first["id"], first["revision"], "Исправлено", 1)
    with pytest.raises(Conflict):
        reopened.edit_reply(job_id, first["id"], first["revision"], "Старая правка", 2)
    reopened.change_speaker(job_id, 2, reopened.job(job_id)["revision"], into_id=1)
    reopened.change_speaker(job_id, 1, reopened.job(job_id)["revision"], name="Участник")
    edited = reopened.transcript(job_id)
    assert [row["text"] for row in edited["replies"]] == ["Исправлено", "Начало", "Восстановлено по звуку", "Второй"]
    assert {row["speaker_name"] for row in edited["replies"]} == {"Участник"}
    assert json.loads(document(edited, "json"))["replies"][0]["original_text"] == "Первый"
    assert "Исправлено" in document(edited, "md")
    assert "Восстановлено по звуку" in document(edited, "md")
    assert "00:00:01.000 --> 00:00:01.400" in document(edited, "vtt")


def test_crash_after_window_commit_recovers_without_recomputing(tmp_path):
    from handlers.store import Store
    from handlers.worker import work

    recording = tmp_path / "short.wav"
    make_wav(recording, duration=6)
    store = Store(tmp_path / "data")
    job = store.enqueue(store.import_recording(recording)["id"], 0, None, "mix")
    skill = Path(__file__).parents[1] / "skills" / "meeting_transcription_skill"
    crash = """
import os
from pathlib import Path
import sys
sys.path.insert(0, sys.argv[1])
from filelock import FileLock
from handlers.store import Store
store = Store(Path(sys.argv[2]))
with FileLock(store.root / "worker.lock"):
    job = store.claim(sys.argv[3])
    store.save_voices(job, [{"start_ms": 2200, "end_ms": 3100, "speaker_id": 1}])
    store.save_window(job, 0, 6000, [{
        "start_ms": 1000, "end_ms": 1300, "speaker_id": None,
        "text": "Сохранено", "words": [["Сохранено", 1000, 1300]], "flags": ["speaker_missing"],
    }, {
        "start_ms": 2200, "end_ms": 3100, "speaker_id": 1,
        "text": "", "words": [], "flags": ["asr_gap"],
    }])
    os._exit(73)
"""
    result = subprocess.run([sys.executable, "-B", "-c", crash, str(skill), str(store.root), job], check=False)
    assert result.returncode == 73
    assert store.job(job)["state"] == "running"

    # Neither model is needed once both checkpoints exist.
    work(Store(store.root), SimpleNamespace(check=lambda: None), threading.Event(), job_id=job)
    transcript = store.transcript(job)
    assert transcript["job"]["state"] == "succeeded"
    assert [row["text"] for row in transcript["replies"]] == ["Сохранено", ""]
    gap = transcript["replies"][1]
    assert (gap["start_ms"], gap["end_ms"], gap["flags"]) == (2_200, 3_100, ["asr_gap"])
