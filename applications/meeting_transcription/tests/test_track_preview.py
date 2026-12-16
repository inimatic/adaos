from base64 import b64decode
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import sys
import wave
from unittest.mock import Mock

import av
import numpy as np
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills" / "meeting_transcription_skill"))
from handlers import event_tools
from handlers.meetings import Alignment, Meetings
from handlers.store import Store


def _video(path):
    with av.open(str(path), "w") as container:
        video = container.add_stream("mpeg4", rate=1)
        video.width = video.height = 32
        audio = container.add_stream("aac", rate=16000)
        audio.layout = "mono"
        for second in range(20):
            image = av.VideoFrame.from_ndarray(np.zeros((32, 32, 3), dtype="uint8"), format="rgb24")
            image.pts = second
            container.mux(video.encode(image))
            samples = np.zeros((1, 16000), dtype="float32")
            if second == 3:
                samples[0] = 0.6 * np.sin(np.arange(16000) * np.pi / 8)
            frame = av.AudioFrame.from_ndarray(samples, format="fltp", layout="mono")
            frame.sample_rate = 16000
            frame.pts = second * 16000
            container.mux(audio.encode(frame))
        container.mux(video.encode())
        container.mux(audio.encode())


def _samples(clip):
    assert clip["kind"] == "audio"
    prefix, data = clip["audio"].split(",")
    assert prefix == "data:audio/wav;base64"
    with wave.open(BytesIO(b64decode(data)), "rb") as wav:
        assert wav.getframerate() == 16000 and wav.getnchannels() == 2
        return np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2")[::2]


def test_denied_before_storage(monkeypatch):
    def deny(permission):
        assert permission == "workspace.read"
        raise PermissionError

    monkeypatch.setattr(event_tools.access, "require", deny)
    monkeypatch.setattr(event_tools, "_store", lambda: pytest.fail("read before authorization"))
    with pytest.raises(PermissionError):
        event_tools.preview_track("a" * 32, "b" * 64, "0")


def test_track_preview(tmp_path, monkeypatch):
    store = Store(tmp_path / "data")
    permissions = []
    monkeypatch.setattr(event_tools.access, "require", permissions.append)
    monkeypatch.setattr(event_tools, "_store", lambda: store)
    reference = tmp_path / "ref.wav"
    with wave.open(str(reference), "wb") as stream:
        stream.setparams((1, 2, 16000, 0, "NONE", ""))
        stream.writeframes(bytes(32000))
    ref = store.import_recording(reference)["id"]
    video = tmp_path / "mic.mp4"
    _video(video)
    content = video.read_bytes()
    mic = sha256(content).hexdigest()
    metadata = dict(filename=video.name, field_id="attachment", media_type="video/mp4",
                    size_bytes=len(content), digest="sha256:" + mic)
    put = Mock(return_value=metadata)
    target = store._content_path(mic + ".mp4")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(content)
    binding = Mock()
    binding.materialize_path.return_value = target
    monkeypatch.setattr(event_tools.blob, "put_upload", put)
    monkeypatch.setattr(event_tools.blob, "store", Mock(return_value=binding))
    with monkeypatch.context() as denial:
        denial.setattr(event_tools.access, "require", Mock(side_effect=PermissionError))
        with pytest.raises(PermissionError):
            event_tools.upload_media(**metadata)
    with pytest.raises(ValueError):
        event_tools.upload_media(**{**metadata, "media_type": "text/plain"})
    put.assert_not_called()
    event_tools.upload_media(**metadata)
    put.assert_called_once_with("recordings")
    event_tools.blob.store.assert_called_once_with("recordings")
    binding.materialize_path.assert_called_once_with(metadata)
    assert permissions == ["workspace.write", "workspace.write"]
    permissions.clear()
    assert event_tools.read_media(metadata["digest"]) == {"ok": True, "ref": metadata["digest"]}
    meetings = Meetings(store)
    event = meetings.create("Alpha")["id"]
    meetings.bind(event, 1, ref, "Hall", "main")
    with pytest.raises(ValueError):
        event_tools.preview_track(event, mic, "0")
    meetings.bind(event, 2, mic, "Hall", "backup")
    meetings.save_section(event, 3, "", "Intro", "0", "1", "Hall")
    assert len(_samples(event_tools.preview_track(event, ref, "0.999")["clip"])) == 16
    for at in ("-0.001", "20", "00:60", ""):
        with pytest.raises(ValueError):
            event_tools.preview_track(event, mic, at)
    for revision, mapping, at in [(4, None, "3"), (4, Alignment(2000, 0.99), "4.970"),
                                  (5, Alignment(-1000), "2")]:
        if mapping:
            meetings.align(event, revision, {mic: (mapping, "manual")})
        with store.connect() as db:
            before = list(db.iterdump())
        clip = event_tools.preview_track(event, mic, at)["clip"]
        assert clip["interval"].startswith("Время мероприятия" if mapping else "Время файла")
        samples = _samples(clip)
        assert len(samples) == 15 * 16000
        assert np.max(np.abs(samples[100:300])) > 5000
        assert np.max(np.abs(samples[17000:])) < 100
        with store.connect() as db:
            assert list(db.iterdump()) == before
        assert store.recording_path(store.recording(mic)).read_bytes() == video.read_bytes()
    assert len(_samples(event_tools.preview_track(event, mic, "18.875")["clip"])) == 2000
    assert set(permissions) == {"workspace.read"}
