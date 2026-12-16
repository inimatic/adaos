"""Optional, inert review data from authenticated Pending Action owners."""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from functools import lru_cache
import json
from pathlib import Path
from typing import Any

from jsonschema import Draft202012Validator, ValidationError


_PATH = Path(__file__).resolve().parents[1] / "abi" / "pending_action.review_delta.v1.schema.json"


def review_schema_identity() -> tuple[int, int]:
    stat = _PATH.stat()
    return stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=4)
def _review_validator(identity: tuple[int, int]) -> Draft202012Validator:
    return Draft202012Validator(json.loads(_PATH.read_text(encoding="utf-8")))


def validate_review(value: Mapping[str, Any]) -> None:
    _review_validator(review_schema_identity()).validate(value)
    ids = [row["choice_id"] for row in value["alternatives"]]
    if len(set(ids)) != len(ids):
        raise ValidationError("review alternatives must have unique choice identities")
    for row in value["alternatives"]:
        for fact in row["facts"]:
            if fact["kind"] != "presentation_order":
                continue
            old, new = fact["before"], fact["after"]
            exact = set(old)
            if (not 2 <= len(old) == len(new) == len(exact) <= 12 or old == new or exact != set(new)
                    or any(set(copy) != exact or len(set(copy.values())) != len(exact)
                           or any(not item.strip() for item in copy.values()) for copy in fact["captions"].values())):
                raise ValidationError("presentation order needs the same named members in each locale")


def bound_review(value: Mapping[str, Any], action_rows: Sequence[Mapping[str, Any]],
                 choice_ids: set[str]) -> dict[str, Any] | None:
    """Join display facts to this exact materialized choice set, never to a label match."""
    validate_review(value)
    effects = {row["action_id"]: (row.get("semantics") or {}).get("effect_ref")
               for row in action_rows if row.get("action_id") in choice_ids}
    alternatives = []
    for candidate in value["alternatives"]:
        option = candidate["choice_id"]
        if option not in choice_ids:
            continue
        effect = effects.get(option)
        if not isinstance(effect, Mapping) or effect.get("id") != option or effect.get("digest") != candidate["effect_digest"]:
            return None
        alternatives.append(candidate)
    return {**value, "alternatives": alternatives} if alternatives else None


def read_owner_review(interaction: Mapping[str, Any]) -> dict[str, Any] | None:
    """Read only owner-local frozen evidence; a missing legacy projection is normal."""
    owner = interaction.get("owner")
    metadata = interaction.get("metadata") or {}
    if owner != "builder.semantic_options" or metadata.get("pending_action_kind") != "builder_semantic_option_set":
        return None
    from adaos.services.builder.semantic_admission import SemanticAdmissionService
    from adaos.services.builder.workflow import BuilderWorkflowError

    option_set = metadata.get("option_set_id")
    if (interaction.get("interaction_id") != f"interaction.{option_set}"
            or (interaction.get("task_ref") or {}).get("id") != option_set):
        return None
    try:
        result = SemanticAdmissionService.from_context().read_option_review(
            project_ref=metadata["project_ref"], admission_id=metadata["admission_id"], option_set_id=option_set,
        )
        validate_review(result)
    except (OSError, KeyError, TypeError, ValueError, BuilderWorkflowError, ValidationError):
        return None
    return result
