"""Bounded prompt context using sticky Core authority after workflow adoption."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from adaos.sdk.developer import compositions, projects

_MAX_CONTEXT_BYTES = 512 * 1024
_MAX_TEXT_BYTES = 128 * 1024


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _root(kind: str, project_id: str) -> Path:
    token = str(kind or "").strip().lower().rstrip("s")
    if token == "project":
        return compositions.resolve_root(project_id)
    return projects._root(token, project_id)


def _project_file(root: Path, relative_path: str) -> tuple[str, Path]:
    raw = str(relative_path or "").strip().replace("\\", "/")
    if not raw:
        raise projects.DeveloperProjectError("path is required")
    relative = Path(raw)
    if relative.is_absolute() or ".." in relative.parts:
        raise projects.DeveloperProjectError("path is outside project root")
    full = (root / relative).resolve()
    try:
        full.relative_to(root)
    except ValueError as exc:
        raise projects.DeveloperProjectError("path is outside project root") from exc
    return relative.as_posix(), full


def _read_root_file(kind: str, project_id: str, relative_path: str) -> str:
    if str(kind or "").strip().lower().rstrip("s") != "project":
        return str(projects.read_file(kind, project_id, relative_path)["content"])
    _relative, full = _project_file(_root(kind, project_id), relative_path)
    if not full.is_file():
        raise projects.DeveloperProjectError("project file was not found")
    return full.read_text(encoding="utf-8-sig")


def _write_root_file(
    kind: str, project_id: str, relative_path: str, text: str, *, max_bytes: int
) -> None:
    if str(kind or "").strip().lower().rstrip("s") != "project":
        projects.write_file(kind, project_id, relative_path, text, max_bytes=max_bytes)
        return
    relative, full = _project_file(_root(kind, project_id), relative_path)
    raw = str(text).encode("utf-8")
    if len(raw) > max_bytes:
        raise projects.DeveloperProjectError(f"project file exceeds {max_bytes} bytes")
    if Path(relative).suffix.lower() not in {".md", ".txt", ".json", ".yaml", ".yml"}:
        raise projects.DeveloperProjectError(
            "project file is not an editable text context file"
        )
    full.parent.mkdir(parents=True, exist_ok=True)
    temporary = full.with_name(f".{full.name}.tmp")
    temporary.write_bytes(raw)
    temporary.replace(full)


def _state_path(kind: str, project_id: str) -> Path:
    authority, project_ref = _authority(kind, project_id)
    selected = authority.resolve(project_ref)
    return (
        selected
        if selected is not None
        else _root(kind, project_id) / "prompt_state.json"
    )


def _authority(kind, project_id):
    from adaos.services.builder.workflow_authority import WorkflowAuthority
    from adaos.services.runtime_paths import current_state_dir

    token = str(kind or "").strip().lower().rstrip("s")
    return WorkflowAuthority(current_state_dir()), f"{token}:{project_id}"


def _default(kind: str, project_id: str) -> dict[str, Any]:
    return {
        "object_type": str(kind),
        "object_id": str(project_id),
        "base_tz": "",
        "tz_addenda": [],
        "prepare": {"general_prompt": "", "iterations": []},
        "generate": {"general_prompt": "", "iterations": []},
        "llm_profile_id": None,
        "builder_llm_model": None,
        "llm_provider": None,
        "llm_profile": None,
        "llm_profile_updated_at": None,
        "builder_codex_profile": None,
        "target_node_id": None,
        "workflow_state": "tz",
        "archived": False,
    }


def _read(kind: str, project_id: str) -> dict[str, Any]:
    path = _state_path(kind, project_id)
    state = _default(kind, project_id)
    authority, project_ref = _authority(kind, project_id)
    adopted = path == authority.head_path(project_ref)
    if adopted:
        raw = authority._read(path)
        authority.validate(project_ref, raw)
        state.update(raw)
    elif path.is_file() and path.stat().st_size <= _MAX_CONTEXT_BYTES:
        try:
            raw = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            raw = {}
        if isinstance(raw, Mapping):
            if "workflow_authority" in raw:
                from adaos.services.builder.workflow_authority import (
                    WorkflowAuthorityRejected,
                )

                raise WorkflowAuthorityRejected(
                    "DEV mirror cannot substitute for lost Core authority"
                )
            state.update(dict(raw))
    if not adopted and not str(state.get("base_tz") or ""):
        try:
            state["base_tz"] = _read_root_file(kind, project_id, "tz/base_tz.md")
        except (OSError, projects.DeveloperProjectError):
            state["base_tz"] = ""
    return state


def _write(kind: str, project_id: str, state: Mapping[str, Any]) -> None:
    path = _state_path(kind, project_id)
    payload = dict(state)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    if len(raw) > _MAX_CONTEXT_BYTES:
        raise projects.DeveloperProjectError(
            "prompt context exceeds the bounded state size"
        )
    authority, project_ref = _authority(kind, project_id)
    if authority.resolve(project_ref) is not None:
        authority.write(project_ref, payload)
    else:
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_bytes(raw)
        temporary.replace(path)

    from adaos.services.builder.catalog_file_metadata import (
        record_catalog_file_metadata,
    )
    from adaos.services.runtime_paths import current_state_dir

    record_catalog_file_metadata(current_state_dir(), path)


def _update(kind, project_id, patch, *, addendum=None, base_file=None):
    # Use the workflow service's existing serialization, then read fresh state;
    # preference updates must not replace newer Runs/paid observations with a
    # whole-state snapshot read before this critical section.
    from adaos.services.builder.workflow import _LOCK

    with _LOCK:
        state = _read(kind, project_id)
        if (patch.get('prototype_generation_profile') == 'default'
                and state.get('prototype_generation_profile') not in (None, 'default')
                and state.get('workflow_authority')):
            raise projects.DeveloperProjectError('Adopted v1 authoring cannot downgrade to a legacy profile')
        if base_file is not None:
            _write_root_file(
                kind, project_id, "tz/base_tz.md", base_file, max_bytes=_MAX_TEXT_BYTES
            )
        state.update(patch)
        if addendum is not None:
            addenda = [
                dict(entry)
                for entry in state.get("tz_addenda") or []
                if isinstance(entry, Mapping)
            ]
            state["tz_addenda"] = [*addenda, addendum][-200:]
        _write(kind, project_id, state)
        return state


def get(kind: str, project_id: str) -> dict[str, Any]:
    """Return render-safe project prompt context and development preferences."""

    from adaos.services.ai.conversation_defaults import project_selection

    state = _read(kind, project_id)
    return {"ok": True, **state, **project_selection(state)}


def save_base(kind: str, project_id: str, text: str) -> dict[str, Any]:
    """Persist the base technical specification in its file and state projection."""

    value = str(text)
    if len(value.encode("utf-8")) > _MAX_TEXT_BYTES:
        raise projects.DeveloperProjectError(
            "base technical specification is too large"
        )
    state = _update(
        kind, project_id, {"base_tz": value, "updated_at": _now()}, base_file=value
    )
    return {"ok": True, **state}


def append_addendum(
    kind: str,
    project_id: str,
    text: str,
    *,
    iteration_ref: str | None = None,
) -> dict[str, Any]:
    """Append one immutable technical-specification addendum."""

    value = str(text).strip()
    if not value:
        raise projects.DeveloperProjectError("addendum text is required")
    if len(value.encode("utf-8")) > _MAX_TEXT_BYTES:
        raise projects.DeveloperProjectError(
            "technical-specification addendum is too large"
        )
    created_at = _now()
    addendum_id = f"addendum-{uuid4().hex}"
    item = {
        "id": addendum_id,
        "text": value,
        "created_at": created_at,
        "iteration_ref": str(iteration_ref or "").strip() or None,
    }
    state = _update(kind, project_id, {"updated_at": created_at}, addendum=item)
    return {"ok": True, "addendum": item, **state}


def _retain_prototype_basis(project_id: str, basis: Mapping[str, Any]) -> dict[str, Any]:
    """Keep the original design context on retries of a new application's setup."""
    from adaos.services.builder.workflow import _LOCK

    with _LOCK:
        state = _read("scenario", project_id)
        retained = state.get("prototype_basis")
        if retained is not None:
            if retained["project_ref"] != basis["project_ref"]:
                raise projects.DeveloperProjectError("This application has a different Prototype basis")
            return retained
        retained = dict(basis)
        _update("scenario", project_id, {
            "prototype_basis": retained,
            "prototype_generation_profile": "s2-inline-typed-v1",
            "updated_at": _now(),
        })
        return retained


def set_preferences(
    kind: str,
    project_id: str,
    *,
    llm_model: str | None = None,
    llm_provider: str | None = None,
    llm_profile: Mapping[str, Any] | None = None,
    inherit_llm_model: bool = False,
    codex_profile: Mapping[str, Any] | None = None,
    workflow_state: str | None = None,
    archived: bool | None = None,
    prototype_generation_profile: str | None = None,
    interface_locales: list[str] | None = None,
) -> dict[str, Any]:
    """Persist the small allowlisted Builder development preference set."""

    patch = {}
    if interface_locales is not None:
        from adaos.services.builder.interface_locales import locale_set

        patch["builder_interface_locales"] = list(locale_set(interface_locales))
    if inherit_llm_model:
        if any(value is not None for value in (llm_model, llm_provider, llm_profile)):
            raise projects.DeveloperProjectError("Choose either an inherited or an explicit conversation model")
        patch.update(llm_profile_id=None, builder_llm_model=None, llm_profile=None,
                     llm_provider=None, llm_profile_updated_at=_now())
    if prototype_generation_profile is not None:
        from adaos.services.builder.generation_profiles import profile_metadata

        profile_metadata(prototype_generation_profile)
        patch["prototype_generation_profile"] = prototype_generation_profile
    if codex_profile is not None:
        from adaos.services.codex_profiles import normalize_codex_profile

        patch["builder_codex_profile"] = normalize_codex_profile(codex_profile)
        patch["codex_profile_updated_at"] = _now()
    if llm_model is not None:
        model = str(llm_model).strip()
        if not model:
            raise projects.DeveloperProjectError("llm_model must not be empty")
        patch["llm_profile_id"] = model
        patch["builder_llm_model"] = model
        patch["llm_profile_updated_at"] = _now()
    if llm_provider is not None:
        patch["llm_provider"] = str(llm_provider).strip() or None
    if llm_profile is not None:
        patch["llm_profile"] = dict(llm_profile)
    if workflow_state is not None:
        value = str(workflow_state).strip()
        if not value:
            raise projects.DeveloperProjectError("workflow_state must not be empty")
        patch["workflow_state"] = value
    if archived is not None:
        patch["archived"] = bool(archived)
        patch["archived_at"] = _now() if archived else None
    patch["updated_at"] = _now()
    state = _update(kind, project_id, patch)
    return {"ok": True, **state}


__all__ = ["append_addendum", "get", "save_base", "set_preferences"]
