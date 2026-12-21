"""Data contract shared by audio timelines and semantic fixtures."""

import copy
import json
from functools import lru_cache
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    source = Path(__file__).resolve().parents[1] / "abi/ui.audio_timeline.v1.schema.json"
    return Draft202012Validator(json.loads(source.read_text(encoding="utf-8")))


def audio_timeline_field_schema() -> dict[str, Any]:
    schema = _validator().schema
    keys = ("type", "properties", "required", "additionalProperties", "dependentRequired", "allOf")
    return {"anyOf": [{key: copy.deepcopy(schema[key]) for key in keys}, {"type": "null"}]}


def is_audio_timeline(value: Any) -> bool:
    if not _validator().is_valid(value):
        return False
    return (
        value["start_ms"] < value["end_ms"]
        and ("media_start_ms" not in value or value["media_start_ms"] < value["media_end_ms"])
        and all(mark["start_ms"] < mark["end_ms"] for key in ("markers", "breaks") for mark in value.get(key, ()))
    )
