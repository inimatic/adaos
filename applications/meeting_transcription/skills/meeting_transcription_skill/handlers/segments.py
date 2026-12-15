from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from itertools import groupby
import re


WINDOW_MS = 24_000
CONTEXT_MS = 1_200
GAP_REVIEW_MS = 2_000
MISSING_TURN_MS = 800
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
    timed_segments = [
        Word(segment.text.strip(), start_ms + segment.t0_ms, min(end_ms, start_ms + segment.t1_ms), True)
        for segment in getattr(result, "segments", ())
        if segment.text.strip() and 0 <= segment.t0_ms < segment.t1_ms and start_ms + segment.t0_ms < end_ms
    ]
    if timed_segments:
        return timed_segments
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
    return sorted(replies, key=lambda reply: (reply["start_ms"], reply["end_ms"]))


def _merge_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for first, last in sorted(intervals):
        if merged and first <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], last))
        else:
            merged.append((first, last))
    return merged


def _uncovered_speech(voices: list[Voice], coverage: list[tuple[int, int]]) -> Iterator[tuple[int, int]]:
    word_ends = [last for _, last in coverage]
    for first, last in _merge_intervals((voice.start_ms, voice.end_ms) for voice in voices):
        for index in range(bisect_right(word_ends, first), len(coverage)):
            word_start, word_end = coverage[index]
            if word_start >= last:
                break
            if first < word_start:
                yield first, word_start
            first = max(first, word_end)
        if first < last:
            yield first, last


def build_gap_replies(replies: list[dict], voices: list[Voice], start_ms: int, end_ms: int) -> list[dict]:
    """Use word timings from all windows to flag speech for editorial review."""
    voices = [
        Voice(max(start_ms, voice.start_ms), min(end_ms, voice.end_ms), voice.speaker_id)
        for voice in _intersect(start_ms, end_ms, voices)
    ]
    coverage = _merge_intervals((first, last) for reply in replies for _, first, last in reply["words"])
    gaps = []
    for first, last in _uncovered_speech(voices, coverage):
        if last - first < MISSING_TURN_MS:
            continue
        turns = _intersect(first, last, voices)
        if last - first < GAP_REVIEW_MS and not any(
            first <= voice.start_ms and voice.end_ms <= last and voice.end_ms - voice.start_ms >= MISSING_TURN_MS
            for voice in turns
        ):
            continue
        for start in range(first, last, WINDOW_MS):
            stop = min(start + WINDOW_MS, last)
            speakers = {voice.speaker_id for voice in _intersect(start, stop, turns)}
            flags = ["asr_gap"] if len(speakers) == 1 else ["asr_gap", "speaker_boundary"]
            gaps.append({
                "start_ms": start,
                "end_ms": stop,
                "speaker_id": next(iter(speakers)) if len(speakers) == 1 else None,
                "flags": flags,
                "text": "",
                "words": [],
            })
    return gaps
