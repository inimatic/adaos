from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import numpy as np

from .audio import RATE, read_pcm
from .meetings import Alignment


HOP = RATE // 100
FRAME = RATE // 25
ANCHOR_MS = 12_000
SCAN_MS = 300_000


@dataclass(frozen=True)
class Match:
    alignment: Alignment
    anchors: int
    score: float
    verified_ms: int = 0


def signature(path: Path, duration_ms: int) -> np.ndarray:
    """Speech band onsets at 100 Hz, independent of recorder gain."""
    return _onsets(read_pcm(path, 0, min(duration_ms, SCAN_MS)))


def _onsets(pcm: np.ndarray) -> np.ndarray:
    if len(pcm) < FRAME + 10 * HOP:
        return np.empty((0, 4))
    frames = np.lib.stride_tricks.sliding_window_view(pcm, FRAME)[::HOP]
    weights = np.hanning(FRAME)
    bands = [(5, 15), (15, 34), (34, 68), (68, 140)]
    profile = np.empty((len(frames), len(bands)))
    for first in range(0, len(frames), 1000):
        length = min(1000, len(frames) - first)
        spectrum = np.abs(np.fft.rfft(frames[first:first + length] * weights, axis=1))
        for column, (low, high) in enumerate(bands):
            profile[first:first + length, column] = np.log(0.01 + spectrum[:, low:high].mean(axis=1))
    onset = profile[8:] - profile[:-8]
    return np.clip(onset, -2.0, 2.0)


def _norm_sum(values: np.ndarray, length: int) -> np.ndarray:
    accumulated = np.r_[0.0, np.cumsum(np.einsum("ij,ij->i", values, values))]
    return accumulated[length:] - accumulated[:-length]


def _peak(reference: np.ndarray, clip: np.ndarray, spectrum: np.ndarray, fft_length: int,
          norm: np.ndarray) -> tuple[int, float] | None:
    energy = float(np.sum(clip * clip))
    if energy < len(clip) * 0.015:
        return None
    correlation = np.fft.irfft(
        np.sum(spectrum * np.fft.rfft(clip[::-1], n=fft_length, axis=0), axis=1), n=fft_length,
    )[len(clip) - 1:len(reference)]
    scores = correlation / np.sqrt(np.maximum(norm * energy, 1e-12))
    best = int(np.argmax(scores))
    score = float(scores[best])
    scores[max(0, best - 35):best + 36] = -1
    if score >= 0.42 and score - float(np.max(scores)) >= 0.075:
        return best, score
    return None


def suggest(reference: np.ndarray, candidate: np.ndarray) -> Match | None:
    """Fit the file-to-meeting clock from distinct, consistent audio landmarks."""
    size = min(ANCHOR_MS // 10, len(reference) // 3, len(candidate) // 3)
    if size < 100:
        return None
    buckets = np.linspace(0, len(candidate) - size, num=14, dtype=int)
    norm = _norm_sum(reference, size)
    fft_length = 1 << (len(reference) + size - 2).bit_length()
    spectrum = np.fft.rfft(reference, n=fft_length, axis=0)
    matches = []
    for start in dict.fromkeys(buckets.tolist()):
        peak = _peak(reference, candidate[start:start + size], spectrum, fft_length, norm)
        if peak is not None:
            best, score = peak
            matches.append((start * 10, (best - start) * 10, score))
    if len(matches) < 2:
        return None
    consistent = max(
        ([match for match in matches if abs(match[1] - origin[1]) <= 100] for origin in matches),
        key=lambda group: (len(group), sum(row[2] for row in group)),
    )
    if len(consistent) < 2 or len(consistent) * 2 <= len(matches):
        return None
    positions, offsets, scores = np.asarray(consistent).T
    if np.ptp(positions) < size * 10:
        return None
    drift = 0.0
    if len(consistent) >= 4 and np.ptp(positions) >= 120_000:
        slope = float(np.polyfit(positions, offsets, 1)[0])
        if abs(slope) <= 0.00025:
            drift = slope
    offset = int(round(np.median(offsets - positions * drift)))
    return Match(Alignment(offset, 1 + drift), len(consistent), float(np.median(scores)),
                 round(max(positions + offsets) + size * 10))


def refine(reference: Path, ref_duration: int, candidate: Path, duration: int, coarse: Match) -> Match:
    """Measure drift via bounded independent checks throughout the shared recording."""
    first = max(0, -coarse.alignment.offset_ms) + 10_000
    last = min(duration, ref_duration - coarse.alignment.offset_ms) - ANCHOR_MS - 10_000
    if last - first < SCAN_MS:
        return coarse
    matches = []
    for file_ms in np.linspace(first, last, num=12, dtype=int).tolist():
        guess = coarse.alignment.meeting(file_ms)
        ref_ms = max(0, guess - 7_000)
        ref_end = min(ref_duration, guess + ANCHOR_MS + 7_000)
        left = _onsets(read_pcm(reference, ref_ms, ref_end))
        clip = _onsets(read_pcm(candidate, file_ms, file_ms + ANCHOR_MS))
        if len(clip) == 0 or len(left) <= len(clip):
            continue
        length = 1 << (len(left) + len(clip) - 2).bit_length()
        peak = _peak(left, clip, np.fft.rfft(left, n=length, axis=0), length, _norm_sum(left, len(clip)))
        if peak is not None:
            index, score = peak
            matches.append((file_ms, ref_ms + index * 10 - file_ms, score))
    if len(matches) < 3:
        return coarse
    file_times, offsets, scores = np.asarray(matches).T
    hypotheses = []
    for index in range(len(matches) - 1):
        for later in range(index + 1, len(matches)):
            spread = file_times[later] - file_times[index]
            if spread < SCAN_MS:
                continue
            drift = (offsets[later] - offsets[index]) / spread
            if abs(drift) <= 0.00025:
                residual = np.abs(offsets - offsets[index] - drift * (file_times - file_times[index]))
                hypotheses.append(residual <= 35)
    if not hypotheses:
        return coarse
    credible = max(hypotheses, key=lambda group: (np.count_nonzero(group), np.ptp(file_times[group])))
    if np.count_nonzero(credible) < max(3, (len(matches) + 1) // 2):
        return coarse
    slope, intercept = np.polyfit(file_times[credible], offsets[credible], 1)
    if abs(intercept - coarse.alignment.offset_ms) > 80:
        return coarse
    return Match(Alignment(round(intercept), 1 + float(slope)), coarse.anchors + int(np.count_nonzero(credible)),
                 float(np.median(scores[credible])), round(max(file_times[credible] + offsets[credible]) + ANCHOR_MS))
