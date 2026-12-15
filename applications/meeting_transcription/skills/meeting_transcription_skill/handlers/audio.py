from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from itertools import chain
from pathlib import Path
import wave

import av
import numpy as np


RATE = 16_000
FORMATS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus", ".mp4", ".m4v", ".mov", ".webm", ".mkv"}
CHANNELS = {"mix", "left", "right"}


@dataclass(frozen=True)
class AudioInfo:
    duration_ms: int
    channels: int
    sample_rate: int


def probe(path: Path) -> AudioInfo:
    with av.open(str(path)) as media:
        if not media.streams.audio:
            raise ValueError("В файле отсутствует звуковая дорожка")
        stream = media.streams.audio[0]
        if stream.duration is not None:
            duration_ms = round(stream.duration * stream.time_base * 1000)
        elif media.streams.video:
            # Container duration can include a longer video track. Use audio packets only.
            origin = stream.start_time or 0
            last = max((packet.pts + (packet.duration or 0) for packet in media.demux(stream)
                        if packet.pts is not None), default=origin)
            duration_ms = round((last - origin) * stream.time_base * 1000)
        else:
            duration_ms = round((media.duration or 0) * 1000 / av.time_base)
        if duration_ms < 100:
            raise ValueError("Длительность записи должна быть не менее 0,1 с")
        return AudioInfo(duration_ms, stream.channels, stream.rate)


def pcm_blocks(
    path: Path,
    start_ms: int,
    end_ms: int,
    *,
    channel: str = "mix",
    stereo: bool = False,
):
    """Decode bounded blocks on the original timeline, with seek preroll."""
    first = start_ms * RATE // 1000
    limit = end_ms * RATE // 1000
    cursor = first
    with av.open(str(path)) as media:
        if not media.streams.audio:
            raise ValueError("В файле отсутствует звуковая дорожка")
        stream = media.streams.audio[0]
        origin = (stream.start_time or 0) * stream.time_base
        if start_ms >= 500:
            seek_at = origin + (start_ms - 500) / 1000
            media.seek(int(seek_at / stream.time_base), backward=True, stream=stream)
        two_channels = stereo or channel in {"left", "right"}
        output_channels = 2 if stereo else 1
        converter = av.AudioResampler(format="fltp", layout="stereo" if two_channels else "mono", rate=RATE)
        decoded_position = None
        for frame in chain(media.decode(stream), [None]):
            position = None
            for block in converter.resample(frame):
                position = decoded_position
                if block.pts is not None:
                    position = round((block.pts * block.time_base - origin) * RATE)
                if position is None:
                    position = first
                decoded_position = position + block.samples
                if decoded_position <= cursor:
                    continue
                if position >= limit:
                    break
                if position - cursor > RATE // 2:
                    raise ValueError("В аудиодорожке обнаружен разрыв таймкодов")
                if position > cursor:
                    yield np.zeros((output_channels, position - cursor), dtype=np.float32)
                    cursor = position
                values = block.to_ndarray()
                if not stereo and two_channels:
                    values = values[1:2] if channel == "right" else values[0:1]
                last = min(limit, decoded_position)
                yield values[:, cursor - position : last - position]
                cursor = last
                if cursor == limit:
                    return
            if position is not None and position >= limit:
                break
    if limit - cursor > RATE // 5:
        raise ValueError("Запись закончилась раньше выбранного интервала")
    if limit > cursor:
        yield np.zeros((2 if stereo else 1, limit - cursor), dtype=np.float32)


def read_pcm(path: Path, start_ms: int, end_ms: int, *, channel: str = "mix") -> np.ndarray:
    return np.concatenate([block[0] for block in pcm_blocks(path, start_ms, end_ms, channel=channel)])


def preview_bytes(path: Path, start_ms: int, end_ms: int) -> bytes:
    target = BytesIO()
    with wave.open(target, "wb") as stream:
        stream.setnchannels(2)
        stream.setsampwidth(2)
        stream.setframerate(RATE)
        for block in pcm_blocks(path, start_ms, end_ms, stereo=True):
            samples = np.rint(np.clip(block.T, -1, 1) * 32767).astype("<i2")
            stream.writeframes(samples.tobytes())
    return target.getvalue()
