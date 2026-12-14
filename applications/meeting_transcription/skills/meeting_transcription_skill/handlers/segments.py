from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from itertools import groupby
import re


WINDOW_MS = 24_000
CONTEXT_MS = 1_200
REVIEW_LABELS = {
    "overlap": "Одновременная речь",
    "speaker_boundary": "Неясный говорящий",
    "speaker_missing": "Говорящий не найден",
    "timing": "Приблизительный таймкод",
    "asr_gap": "Речь без расшифровки",
}


@dataclass(frozen=True)
class Voice:
    start_ms: int
    end_ms: int
    speaker_id: int


@dataclass(frozen=True)
class Word:
    text: str
    start_ms: int
    end_ms: int
    approximate: bool = False


def recognition_windows(start_ms: int, end_ms: int, voices: list[Voice]):
    cuts = []
    covered = start_ms
    for voice in voices:
        if voice.start_ms - covered >= 350:
            cuts.append((covered + voice.start_ms) // 2)
        covered = max(covered, voice.end_ms)
    while start_ms < end_ms:
        stop = min(start_ms + WINDOW_MS, end_ms)
        i = bisect_right(cuts, stop) - 1
        if stop < end_ms and i >= 0 and cuts[i] >= stop - 5_000:
            stop = cuts[i]
        yield start_ms, stop
        start_ms = stop


def words_from_result(result, start_ms: int, end_ms: int) -> list[Word]:
    if result.words:
        return [
            Word(word.text, start_ms + word.t0_ms, min(end_ms, start_ms + word.t1_ms))
            for word in result.words
            if word.text.strip() and 0 <= word.t0_ms < word.t1_ms and start_ms + word.t0_ms < end_ms
        ]
    text_parts = []
    timestamps = []
    for token in result.tokens:
        part = token.text.replace("\u2581", " ")
        text_parts.append(part)
        timestamps.extend([(token.t0_ms, token.t1_ms)] * len(part))
    decoded = "".join(text_parts)
    if " ".join(decoded.split()) == " ".join(result.text.split()):
        words = []
        for match in re.finditer(r"\S+", decoded):
            timing = timestamps[match.start() : match.end()]
            first = start_ms + timing[0][0]
            last = min(end_ms, start_ms + timing[-1][1])
            if start_ms <= first < last:
                words.append(Word(match[0], first, last))
        if len(words) == len(decoded.split()):
            return words
    return [Word(result.text.strip(), start_ms, end_ms, True)] if result.text.strip() else []


def _intersect(start_ms: int, end_ms: int, voices: list[Voice]) -> list[Voice]:
    return [voice for voice in voices if voice.start_ms < end_ms and voice.end_ms > start_ms]


def _classify(word: Word, voices: list[Voice]) -> tuple[int | None, tuple[str, ...]]:
    scores: dict[int, int] = {}
    candidates = _intersect(word.start_ms, word.end_ms, voices)
    for voice in candidates:
        duration = min(word.end_ms, voice.end_ms) - max(word.start_ms, voice.start_ms)
        scores[voice.speaker_id] = scores.get(voice.speaker_id, 0) + duration
    reasons = ["timing"] if word.approximate else []
    if not scores:
        return None, (*reasons, "speaker_missing")
    ordered = sorted(scores, key=lambda speaker: (-scores[speaker], speaker))
    speaker = ordered[0]
    if len(ordered) > 1:
        if any(
            min(first.end_ms, second.end_ms, word.end_ms)
            > max(first.start_ms, second.start_ms, word.start_ms)
            for first in candidates
            for second in candidates
            if first.speaker_id == speaker and second.speaker_id != speaker
        ):
            reasons.append("overlap")
        if scores[ordered[1]] * 3 >= scores[speaker] * 2:
            reasons.append("speaker_boundary")
    return speaker, tuple(reasons)


def build_replies(words: list[Word], voices: list[Voice], start_ms: int, end_ms: int) -> list[dict]:
    voices = _intersect(start_ms, end_ms, voices)
    owned = [
        word for word in words
        if start_ms <= (word.start_ms + word.end_ms) // 2 < end_ms
    ]
    replies = []
    classified = [(word, *_classify(word, voices)) for word in owned]
    for (speaker, reasons), group in groupby(classified, key=lambda item: (item[1], item[2])):
        current = None
        for word, _, _ in group:
            if current is None or word.start_ms > current["end_ms"] + 750:
                current = {
                    "start_ms": word.start_ms,
                    "end_ms": word.end_ms,
                    "speaker_id": speaker,
                    "flags": list(reasons),
                    "text": word.text,
                    "words": [[word.text, word.start_ms, word.end_ms]],
                }
                replies.append(current)
            else:
                current["text"] += " " + word.text
                current["end_ms"] = max(current["end_ms"], word.end_ms)
                current["words"].append([word.text, word.start_ms, word.end_ms])
    for voice in voices:
        first = max(voice.start_ms, start_ms)
        last = min(voice.end_ms, end_ms)
        if last - first >= 800 and not any(word.start_ms < last and word.end_ms > first for word in words):
            replies.append({
                "start_ms": first,
                "end_ms": last,
                "speaker_id": voice.speaker_id,
                "flags": ["asr_gap"],
                "text": "",
                "words": [],
            })
    return sorted(replies, key=lambda reply: (reply["start_ms"], reply["end_ms"]))
