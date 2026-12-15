from __future__ import annotations

from html import escape
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def timestamp(milliseconds: int, *, fractions: bool = True) -> str:
    sign = "−" if milliseconds < 0 else ""
    seconds, remainder = divmod(abs(milliseconds), 1000)
    minutes, seconds = divmod(seconds, 60)
    hours, minutes = divmod(minutes, 60)
    full = f"{sign}{hours:02}:{minutes:02}:{seconds:02}"
    return f"{full}.{remainder:03}" if fractions else full


def document(data: dict, format_name: str) -> str:
    job, recording = data["job"], data["recording"]
    if job["state"] != "succeeded":
        raise ValueError("Экспорт доступен после завершения обработки")
    if format_name == "json":
        return json.dumps(
            {
                "schema": "meeting_transcription.v1",
                "recording": {key: recording[key] for key in ("id", "title", "duration_ms", "channels", "sample_rate")},
                "job": {key: job[key] for key in ("id", "start_ms", "end_ms", "channel", "profile", "revision")},
                "diarization": json.loads(job["voices"]),
                "speakers": data["speakers"],
                "replies": [{key: value for key, value in row.items() if key != "job_id"} for row in data["replies"]],
            },
            ensure_ascii=False,
            indent=2,
        ) + "\n"
    if format_name == "md":
        scope = data.get("scope")
        lines = [f"# {scope['title'] if scope else recording['title']}", ""]
        if scope:
            lines.extend([
                f"{scope['event_title']} · {scope['location']}",
                f"{timestamp(scope['start_ms'])}–{timestamp(scope['end_ms'])} по шкале мероприятия",
                f"Источник · {recording['title']}",
                f"Распознавание · {scope['model']}",
                "Диаризация · Nemotron 3 Diarization · GGUF Q8_0", "",
            ])
        for reply in data["replies"]:
            speaker = reply["speaker_name"] or "Говорящий не установлен"
            body = reply["text"] or "[Не разобрано]"
            review = " · проверить" if reply["flags"] and not reply["verified"] else ""
            lines.extend([f"**{timestamp(reply['start_ms'])} · {speaker}{review}**", "", body, ""])
        return "\n".join(lines) + "\n"
    if format_name == "vtt":
        cues = ["WEBVTT", ""]
        for reply in data["replies"]:
            speaker = escape(reply["speaker_name"] or "Говорящий не установлен")
            body = escape(" ".join(reply["text"].split()) or "[Не разобрано]")
            cues.extend([
                str(reply["id"]),
                f"{timestamp(reply['start_ms'])} --> {timestamp(reply['end_ms'])}",
                f"<v {speaker}>{body}</v>",
                "",
            ])
        return "\n".join(cues) + "\n"
    raise ValueError("Формат должен быть md, json или vtt")


def write_document(data: dict, format_name: str, target: Path) -> None:
    content = document(data, format_name)
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = None
    try:
        with NamedTemporaryFile(mode="w", dir=target.parent, delete=False, encoding="utf-8", newline="\n") as staged:
            partial = Path(staged.name)
            staged.write(content)
        partial.replace(target)
    finally:
        if partial is not None:
            partial.unlink(missing_ok=True)
