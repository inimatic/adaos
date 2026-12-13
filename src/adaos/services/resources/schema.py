"""Packaged validation contracts shared by the Resource Workbench providers."""

from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, ValidationError


@lru_cache(maxsize=24)
def packaged_schema(filename: str) -> dict[str, Any]:
    """The Core runtime revision owns these schemas for its lifetime."""
    path = Path(__file__).resolve().parents[2] / "abi" / filename
    return json.loads(path.read_text(encoding="utf-8"))


def validate_resource_declaration(filename: str, value: Mapping[str, Any], *, label: str) -> None:
    try:
        Draft202012Validator(packaged_schema(filename)).validate(dict(value))
    except ValidationError as exc:
        path = ".".join(str(item) for item in exc.absolute_path)
        suffix = f" at {path}" if path else ""
        raise ValueError(f"invalid {label}{suffix}: {exc.message}") from exc
