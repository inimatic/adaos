"""Packaged validation contracts shared by the Resource Workbench providers."""

from functools import lru_cache
import json
from pathlib import Path
from typing import Any, Mapping

from jsonschema import Draft202012Validator, ValidationError


def resource_validation_detail(error: ValidationError) -> str:
    """Describe the declared constraint without formatting the rejected instance."""
    schema_path = tuple(error.absolute_schema_path)
    fields = [name[:48] for keyword, name in zip(schema_path, schema_path[1:])
              if keyword == "properties" and isinstance(name, str)][:6]
    location = f" at {'.'.join(fields)}" if fields else ""
    rule = error.validator if isinstance(error.validator, str) else "schema"
    value = error.validator_value
    if rule in {"maxItems", "minItems", "maxLength", "minLength", "maxProperties", "minProperties"}:
        if type(value) is int and 0 <= value <= 1_000_000_000:
            rule = f"{rule}={value}"
    elif rule == "type" and isinstance(value, str) and value in {
        "array", "boolean", "integer", "null", "number", "object", "string",
    }:
        rule = f"{rule}={value}"
    return f"{location} ({rule})"


@lru_cache(maxsize=24)
def packaged_schema(filename: str) -> dict[str, Any]:
    """The Core runtime revision owns these schemas for its lifetime."""
    path = Path(__file__).resolve().parents[2] / "abi" / filename
    return json.loads(path.read_text(encoding="utf-8"))


def validate_resource_declaration(filename: str, value: Mapping[str, Any], *, label: str) -> None:
    try:
        Draft202012Validator(packaged_schema(filename)).validate(dict(value))
    except ValidationError as exc:
        raise ValueError(f"invalid {label}{resource_validation_detail(exc)}") from None
