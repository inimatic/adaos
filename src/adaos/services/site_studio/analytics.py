"""Bounded declarative derivations for static dashboards; original rows stay intact."""
from __future__ import annotations

from copy import deepcopy
import math

from .contracts import SiteStudioContractError


def derived_field_schema():
    field = {"type": "string", "pattern": r"^[A-Za-z_][A-Za-z0-9_]{0,127}$"}
    input_field = {"type": "string", "minLength": 1, "maxLength": 128}
    scalar = {"type": ["string", "number", "boolean", "null"]}

    def rule(kind, properties):
        return {"type": "object", "required": ["field", "kind", *properties],
                "properties": {"field": field, "kind": {"const": kind}, **properties},
                "additionalProperties": False}

    pair = {"fromField": input_field, "toField": input_field}
    return {"type": "array", "maxItems": 32, "x-site-editor": "chat", "description":
            "Ordered derived fields evaluated only in compiled data. Original rows are retained. "
            "Fields must be new; inputs may reference earlier derivations. Missing/non-numeric inputs "
            "produce null (compare uses labels.missing). Zero denominator produces null. No code.",
            "items": {"oneOf": [
                rule("lookup", {"sourceField": input_field, "mapping": {"type": "object", "maxProperties": 100,
                     "additionalProperties": scalar}, "fallback": scalar}),
                rule("difference", pair), rule("percentChange", pair),
                rule("compare", {**pair, "labels": {"type": "object", "additionalProperties": False,
                     "required": ["increase", "decrease", "unchanged", "missing"],
                     "properties": {key: {"type": "string", "minLength": 1, "maxLength": 160}
                                    for key in ["increase", "decrease", "unchanged", "missing"]}}}),
            ]}}


def derive_analytics_data(data):
    """The caller validates the schema before evaluating these rules."""
    result = deepcopy(data)
    rules = result.get("derivedFields", [])
    if not rules:
        return result
    rows = result["rows"]
    known = {key for row in rows for key in row}
    outputs = set()
    for rule in rules:
        field = rule["field"]
        if field in known or field in outputs:
            raise SiteStudioContractError(f"derived field would overwrite data: {field}")
        inputs = [rule["sourceField"]] if rule["kind"] == "lookup" else [rule["fromField"], rule["toField"]]
        if any(name == field or (rows and name not in known) for name in inputs):
            raise SiteStudioContractError(f"unknown or forward derived input for {field}")
        for row in rows:
            if rule["kind"] == "lookup":
                raw = row.get(rule["sourceField"])
                key = str(raw).lower() if isinstance(raw, bool) else str(raw)
                row[field] = rule["mapping"].get(key, rule["fallback"]) if raw is not None else rule["fallback"]
                continue
            start, end = row.get(rule["fromField"]), row.get(rule["toField"])
            numeric = all(type(value) in (int, float) and math.isfinite(value) for value in (start, end))
            if rule["kind"] == "compare":
                row[field] = rule["labels"]["missing" if not numeric else
                    "increase" if end > start else "decrease" if end < start else "unchanged"]
            else:
                value = None
                if numeric and (rule["kind"] != "percentChange" or start != 0):
                    value = end - start if rule["kind"] == "difference" else (end - start) / start * 100
                    if not math.isfinite(value):
                        value = None
                    elif value == 0:
                        value = 0
                row[field] = value
        known.add(field)
        outputs.add(field)
    return result
