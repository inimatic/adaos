from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path

import numpy as np

from .audio import RATE, pcm_blocks, read_pcm
from .models import DIAR, PROFILE, PROFILES, WHISPER_PROFILE, verify_models
from .segments import Voice, words_from_result


class CpuEngine:
    def __init__(self, models: Path, threads: int = 2, profile: str = PROFILE):
        self.models = models
        self.threads = threads
        self.profile = profile

    def for_profile(self, profile: str) -> CpuEngine:
        return CpuEngine(self.models, self.threads, profile)

    def check(self) -> None:
        verify_models(self.models, self.profile)

    def diarize(self, path: Path, start_ms: int, end_ms: int, channel: str, checkpoint) -> list[Voice]:
        from transcribe_cpp import Model, Nemotron3DiarDiarizeOptions

        preset = Nemotron3DiarDiarizeOptions(preset="very_high_latency")
        with Model(self.models / DIAR, backend="cpu") as model:
            with model.diarize_session(n_threads=self.threads) as session:
                with session.stream(family=preset) as stream:
                    pending = []
                    size = 0
                    for block in pcm_blocks(path, start_ms, end_ms, channel=channel):
                        pending.append(block[0])
                        size += block.shape[1]
                        if size >= RATE * 10:
                            update = stream.feed(np.concatenate(pending))
                            checkpoint(update.processed_ms)
                            pending.clear()
                            size = 0
                    if pending:
                        stream.feed(np.concatenate(pending))
                        checkpoint(None)
                    turns = stream.flush().segments
        return sorted(
            (
                Voice(start_ms + turn.t0_ms, min(end_ms, start_ms + turn.t1_ms), turn.speaker_id)
                for turn in turns
                if 0 <= turn.t0_ms < turn.t1_ms and start_ms + turn.t0_ms < end_ms
            ),
            key=lambda voice: (voice.start_ms, voice.end_ms, voice.speaker_id),
        )

    @contextmanager
    def recognition(self):
        from transcribe_cpp import Model, WhisperRunOptions

        _, weights = PROFILES[self.profile]
        options = {"language": "ru", "timestamps": "token"}
        if self.profile == WHISPER_PROFILE:
            options["timestamps"] = "segment"
            options["family"] = WhisperRunOptions(condition_on_prev_tokens=False, seed=4)
        with Model(self.models / weights, backend="cpu") as model:
            with model.session(n_threads=self.threads) as session:
                def recognize(path: Path, start_ms: int, end_ms: int, channel: str):
                    pcm = read_pcm(path, start_ms, end_ms, channel=channel)
                    result = session.run(pcm, **options)
                    return words_from_result(result, start_ms, end_ms)

                yield recognize
