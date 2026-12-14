"""Local distributable Project declarations for the active DEV snapshot.

The older :mod:`adaos.sdk.developer.projects` facade addresses individual
skill/scenario component checkouts.  This module addresses the additive
``adaos.project.v1`` composition that owns one or more such components.
"""

from __future__ import annotations

import json
import hashlib
import re
import shutil
import threading
import uuid
from collections.abc import Mapping, Sequence
from copy import deepcopy
from datetime import datetime, timezone
from functools import lru_cache, wraps
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator

from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.errors import SdkError
from adaos.sdk.developer import projects as component_projects
from adaos.services.development_source_admission import (
    SourceAdmissionError, source_write_admission, assert_project_ownership,
)


_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,127}$")
_CAPABILITY_CONTRACT_RE = re.compile(
    r"^capability:[a-z0-9][a-z0-9_.:/-]{0,190}@[^\s]{1,80}$"
)
_SCHEMA = "adaos.project.v1"
_MEMBER_DEFAULTS = {
    "exposure": "application",
    "lifecycle": "bound",
    "relations": ("uses",),
}
_PUBLICATION_DEFAULTS = {
    "stage": "alpha",
    "visibility": "unlisted",
    "channel": "stable",
}
_INSTALL_DEFAULTS = {
    "default": False,
    "features": (),
}
_OWNERSHIP_INDEX_SCHEMA = "adaos.developer.component_ownership_index.v1"
_OWNERSHIP_INDEX_NAME = ".component-ownership.v1.json"
_OWNERSHIP_INDEX_LOCK = threading.RLock()
_ABSENT_PROJECTION_REASONS = {
    "registry_projection_absent",
    "projection_epoch_absent",
    "runtime_start_snapshot_trust_absent",
}


class ProjectCompositionError(SdkError):
    """Raised when a distributable Project declaration is invalid."""


class ProjectCompositionNotFound(ProjectCompositionError):
    """Raised when a Project does not exist in the active DEV snapshot."""


class ProjectOwnershipAmbiguous(ProjectCompositionError):
    """A component read must not silently select one of several owners."""

    code = "project_component_ownership_ambiguous"

    def __init__(self, component_ref: str, project_ids: Sequence[str]):
        self.component_ref = component_ref
        self.project_ids = tuple(project_ids)
        super().__init__(f"component {component_ref} is owned by multiple local Projects")


def _now() -> str:
    return (
        datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _project_id(value: str) -> str:
    token = str(value or "").strip().lower()
    if not _ID_RE.fullmatch(token):
        raise ProjectCompositionError(
            "project_id must match ^[a-z0-9][a-z0-9_.-]{0,127}$"
        )
    return token


def _root_parent() -> Path:
    ctx = require_ctx("sdk.developer.compositions")
    method = getattr(ctx.paths, "dev_projects_dir", None)
    root = Path(
        method() if callable(method) else Path(ctx.paths.dev_dir()) / "projects"
    ).resolve()
    return root


def _service():
    from adaos.services.root.service import RootDeveloperService

    return RootDeveloperService()


def _registry_state_dir() -> Path:
    try:
        ctx = require_ctx("sdk.developer.compositions")
        return Path(ctx.paths.state_dir()).resolve()
    except Exception:
        return (_root_parent().parent / "state").resolve()


def _registry_projection():
    from adaos.services.application_registry_projection import (
        ApplicationRegistryProjection,
    )

    return ApplicationRegistryProjection(_registry_state_dir())


def _projection_has_runtime_start(startup_trust: Mapping[str, Any]) -> bool:
    return any(
        bool(startup_trust.get(field))
        for field in (
            "runtime_start_epoch_id",
            "runtime_start_instance_id",
            "runtime_started_at",
        )
    )


def _projection_requires_trusted_runtime_start(
    registry: Any,
) -> bool:
    startup_trust = registry.runtime_start_snapshot_trust_state()
    if _projection_has_runtime_start(startup_trust):
        return True
    snapshot_trust = registry.snapshot_trust_state()
    reason = str(snapshot_trust.get("reason") or "").strip()
    return (
        not bool(snapshot_trust.get("trusted_snapshot"))
        and reason not in _ABSENT_PROJECTION_REASONS
    )


def rebuild_registry_projection(
    *, operation_id: str | None = None, cancel=None, progress=None
) -> dict[str, Any]:
    return _registry_projection().rebuild_development_projects(
        _root_parent(),
        parser=_parse_project,
        schema_bytes=_schema_path().read_bytes(),
        operation_id=operation_id,
        cancel=cancel,
        progress=progress,
    )


def _registry_manifest_source(project_id: str, *, workspace: bool):
    if not workspace:
        return resolve_root(project_id, required=False) / "project.yaml", _parse_project

    from adaos.services.project_install import _parse_workspace_project

    ctx = require_ctx("sdk.developer.compositions")
    projects = Path(ctx.paths.workspace_dir()).resolve() / "projects"
    root = projects / project_id
    manifest_path = root / "project.yaml"
    if root.resolve() != root or manifest_path.resolve() != manifest_path:
        raise ProjectCompositionError("Project path escapes its Workspace source address")
    return manifest_path, _parse_workspace_project


def inspect_registry_project_source(project_id: str, *, workspace: bool = False) -> dict[str, Any]:
    """Observe validation and projection freshness for one Project source."""
    token = _project_id(project_id)
    manifest_path, parser = _registry_manifest_source(token, workspace=workspace)
    registry = _registry_projection()
    inspect = registry.inspect_workspace_project_source if workspace else registry.inspect_development_project_source
    observation = inspect(manifest_path, parser=parser, schema_bytes=_schema_path().read_bytes())
    return {**observation, "project_ref": f"project:{token}"}


def recover_registry_project_source(project_id: str, *, workspace: bool = False) -> dict[str, Any]:
    """Refresh one corrected manifest through the shared projection owner."""
    import sqlite3

    from adaos.services.application_registry_projection import ApplicationRegistryProjection, ApplicationRegistryProjectionError
    from adaos.services.runtime_identity import runtime_shared_state_write_authorized

    if not runtime_shared_state_write_authorized():
        raise ProjectCompositionError("Shared Application repair denied in this runtime.")
    token = _project_id(project_id)
    ctx = require_ctx("sdk.developer.compositions")
    owner = getattr(ctx, "authority_context", None) or ctx
    registry = ApplicationRegistryProjection(Path(owner.paths.state_dir()))
    manifest_path, parser = _registry_manifest_source(token, workspace=workspace)
    refresh = registry.refresh_workspace_manifest if workspace else registry.refresh_development_manifest
    inspect = registry.inspect_workspace_project_source if workspace else registry.inspect_development_project_source
    schema_bytes = _schema_path().read_bytes()
    result = {"schema": "adaos.application.registry_project_source_recovery.v1", "project_ref": f"project:{token}"}
    try:
        with source_write_admission(manifest_path.parent.parent):
            refresh(manifest_path, parser=parser, schema_bytes=schema_bytes)
            observation = inspect(manifest_path, parser=parser, schema_bytes=schema_bytes)
    except (ApplicationRegistryProjectionError, ProjectCompositionError, SourceAdmissionError, ValueError, yaml.YAMLError) as exc:
        return {**result, "status": "rejected", "detail": str(exc)[:2000]}
    except (OSError, sqlite3.DatabaseError) as exc:
        return {**result, "status": "unavailable", "detail": str(exc)[:2000]}
    if observation["projection"]["status"] != "current" or observation["source"]["status"] != "valid":
        return {**result, "status": "superseded", "detail": "Project source or projection changed after recovery",
                "observation": observation}
    return {**result, "status": "recovered", "observation": observation}


def _ensure_registry_projection():
    registry = _registry_projection()
    parent = _root_parent()
    registry.prepare_development_catalog(
        parent,
        parser=_parse_project,
        read_schema=lambda: _schema_path().read_bytes(),
        require_trusted_runtime_start=_projection_requires_trusted_runtime_start(registry),
    )
    return registry


def _upsert_registry_projection(
    project: Mapping[str, Any], manifest_path: Path
) -> None:
    _registry_projection().upsert_development_project(
        project,
        manifest_path=manifest_path,
        schema_bytes=_schema_path().read_bytes(),
    )


def resolve_root(project_id: str, *, required: bool = True) -> Path:
    parent = _root_parent()
    root = (parent / _project_id(project_id)).resolve()
    if root.parent != parent:
        raise ProjectCompositionError("project path escapes DEV projects root")
    if required and not (root / "project.yaml").is_file():
        raise ProjectCompositionNotFound(
            f"project:{project_id} was not found in DEV space"
        )
    return root


def _schema_path() -> Path:
    return Path(__file__).resolve().parents[2] / "abi" / "project.v1.schema.json"


def validate(value: Mapping[str, Any]) -> dict[str, Any]:
    return _validate_project(value, _schema_path().read_bytes())


def _validate_project(value: Mapping[str, Any], schema_bytes: bytes) -> dict[str, Any]:
    payload = dict(value)
    schema = json.loads(schema_bytes)
    errors = sorted(
        Draft202012Validator(schema).iter_errors(payload),
        key=lambda item: list(item.absolute_path),
    )
    if errors:
        error = errors[0]
        location = ".".join(str(part) for part in error.absolute_path) or "$"
        raise ProjectCompositionError(
            f"project manifest invalid at {location}: {error.message}"
        )
    preview_data = dict((payload.get("development") or {}).get("preview_data") or {})
    preview_profiles = [
        dict(item)
        for item in preview_data.get("profiles") or []
        if isinstance(item, Mapping)
    ]
    if preview_profiles:
        profile_ids = [str(item.get("profile_id") or "") for item in preview_profiles]
        if len(profile_ids) != len(set(profile_ids)):
            raise ProjectCompositionError(
                "Project Preview data profile ids must be unique"
            )
        if str(preview_data.get("default_profile_id") or "") not in profile_ids:
            raise ProjectCompositionError(
                "Project Preview data default_profile_id must reference a declared profile"
            )
    owned_refs = [str(item.get("ref") or "") for item in payload["components"]["owned"]]
    if len(owned_refs) != len(set(owned_refs)):
        raise ProjectCompositionError("project owned component refs must be unique")
    primaries = [
        item for item in payload["components"]["owned"] if item.get("role") == "primary"
    ]
    if owned_refs and len(primaries) != 1:
        raise ProjectCompositionError(
            "project with owned components must declare exactly one primary"
        )
    defaults = [
        item for item in payload.get("entrypoints") or [] if item.get("default") is True
    ]
    if len(defaults) > 1:
        raise ProjectCompositionError(
            "project may declare at most one default entrypoint"
        )
    dependency_refs = [
        str(item.get("ref") or "") for item in payload["components"]["dependencies"]
    ]
    if len(dependency_refs) != len(set(dependency_refs)):
        raise ProjectCompositionError("project dependency refs must be unique")
    overlap = sorted(set(owned_refs).intersection(dependency_refs))
    if overlap:
        raise ProjectCompositionError(
            f"owned components cannot also be dependencies: {overlap}"
        )
    required_entrypoints = set(
        (payload.get("compatibility") or {}).get("required_entrypoints") or []
    )
    declared_entrypoints = {
        str(item["id"]) for item in payload.get("entrypoints") or []
    }
    missing_entrypoints = sorted(required_entrypoints - declared_entrypoints)
    if missing_entrypoints:
        raise ProjectCompositionError(
            f"required Project entrypoints are not declared: {missing_entrypoints}"
        )
    install = payload.get("install") or {}
    feature_refs = {
        str(ref)
        for feature in install.get("features") or []
        for ref in feature.get("components") or []
    }
    unknown_feature_refs = sorted(feature_refs.difference(owned_refs))
    if unknown_feature_refs:
        raise ProjectCompositionError(
            f"Project install feature components must be owned members: {unknown_feature_refs}"
        )
    return payload


def normalized_definition(value: Mapping[str, Any], *, schema_bytes: bytes | None = None) -> dict[str, Any]:
    """Return the compatibility-significant Project definition.

    Defaults are expanded only for release locking. Source manifests are never
    rewritten, so legacy Project digests and Builder receipts remain stable.
    """

    payload = _validate_project(
        {
            key: item
            for key, item in value.items()
            if key not in {"ref", "manifest_digest", "source_path"}
        },
        _schema_path().read_bytes() if schema_bytes is None else schema_bytes,
    )
    members = []
    for raw in payload["components"]["owned"]:
        item = dict(raw)
        item.setdefault("exposure", _MEMBER_DEFAULTS["exposure"])
        item.setdefault("lifecycle", _MEMBER_DEFAULTS["lifecycle"])
        item.setdefault("relations", list(_MEMBER_DEFAULTS["relations"]))
        item["relations"] = sorted(item["relations"])
        members.append(item)
    dependencies = []
    for raw in payload["components"]["dependencies"]:
        item = dict(raw)
        item.setdefault("version", None)
        item.setdefault("lifecycle", "shared")
        item.setdefault("relations", ["uses"])
        item["relations"] = sorted(item["relations"])
        dependencies.append(item)
    publication = {**_PUBLICATION_DEFAULTS, **dict(payload.get("publication") or {})}
    install = {**_INSTALL_DEFAULTS, **dict(payload.get("install") or {})}
    install["features"] = sorted(
        (
            {
                **dict(item),
                "default": bool(item.get("default", False)),
                "optional": bool(item.get("optional", False)),
                "components": sorted(str(ref) for ref in item.get("components") or []),
            }
            for item in install.get("features") or []
        ),
        key=lambda item: item["id"],
    )
    catalog = dict(payload["catalog"])
    catalog_payload = {
        "title": str(catalog.get("title") or payload["id"]),
        "description": str(catalog.get("description") or ""),
        "categories": sorted(str(item) for item in catalog.get("categories") or []),
        "tags": sorted(str(item) for item in catalog.get("tags") or []),
    }
    if str(catalog.get("icon") or "").strip():
        catalog_payload["icon"] = str(catalog["icon"]).strip()
    for field in ("title_i18n", "description_i18n"):
        value = catalog.get(field)
        if isinstance(value, Mapping):
            catalog_payload[field] = dict(value)
    service_entitlements = catalog.get("service_entitlements") or []
    if service_entitlements:
        catalog_payload["service_entitlements"] = sorted(
            (
                {
                    **dict(item),
                    "environment": str(item.get("environment") or "prod"),
                }
                for item in service_entitlements
            ),
            key=lambda item: (
                item["service_id"],
                item["feature"],
                item["scenario_id"],
                item["skill_id"],
                item["environment"],
            ),
        )
    permission_profile = payload.get("permission_profile")
    application_roles = payload.get("application_roles")
    flat_permissions = payload.get("permissions")
    return {
        "schema": payload["schema"],
        "kind": payload["kind"],
        "id": payload["id"],
        "version": payload["version"],
        "profiles": sorted(payload["profiles"]),
        **(
            {"permissions": sorted(str(item) for item in flat_permissions)}
            if isinstance(flat_permissions, list)
            else {}
        ),
        **(
            {
                "permission_profile": dict(permission_profile),
                "application_roles": sorted(
                    (dict(item) for item in application_roles or []),
                    key=lambda item: str(item.get("id") or ""),
                ),
            }
            if isinstance(permission_profile, Mapping)
            else {}
        ),
        "components": {
            "owned": sorted(members, key=lambda item: item["ref"]),
            "dependencies": sorted(dependencies, key=lambda item: item["ref"]),
        },
        "entrypoints": sorted(
            (dict(item) for item in payload.get("entrypoints") or []),
            key=lambda item: item["id"],
        ),
        "catalog": catalog_payload,
        "publication": publication,
        "install": install,
        "compatibility": dict(payload.get("compatibility") or {}),
        **(
            {"development": dict(payload["development"])}
            if isinstance(payload.get("development"), Mapping)
            else {}
        ),
        "lifecycle": dict(payload["lifecycle"]),
    }


def _parse_project(raw: bytes, schema_bytes: bytes) -> dict[str, Any]:
    value = (
        yaml.load(
            raw.decode("utf-8-sig"),
            Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader),
        )
        or {}
    )
    if not isinstance(value, Mapping):
        raise ProjectCompositionError("Project manifest must be an object")
    return _validate_project(value, schema_bytes)


@lru_cache(maxsize=1024)
def _cached_project(raw: bytes, schema_bytes: bytes) -> dict[str, Any]:
    return _parse_project(raw, schema_bytes)


def _read(path: Path) -> dict[str, Any]:
    try:
        # Read actual bytes on every request: external edits (even same size and
        # mtime), deletions and ABI changes must invalidate the derived catalog.
        raw, schema_bytes = path.read_bytes(), _schema_path().read_bytes()
        if len(raw) <= 65536 and len(schema_bytes) <= 65536:
            return deepcopy(_cached_project(raw, schema_bytes))
        return _parse_project(raw, schema_bytes)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        raise ProjectCompositionError(
            f"failed to read Project manifest: {exc}"
        ) from exc


def _manifest_digest(payload: Mapping[str, Any]) -> str:
    return (
        "sha256:"
        + hashlib.sha256(
            json.dumps(
                dict(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        ).hexdigest()
    )


def _write(path: Path, value: Mapping[str, Any]) -> None:
    payload = validate(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(
        yaml.safe_dump(payload, sort_keys=False, allow_unicode=True), encoding="utf-8"
    )
    temporary.replace(path)


def _ownership_manifest_state(parent: Path) -> dict[str, list[int]]:
    state: dict[str, list[int]] = {}
    if not parent.is_dir():
        return state
    for path in parent.glob("*/project.yaml"):
        try:
            stat = path.stat()
        except OSError:
            continue
        state[path.parent.name] = [
            int(stat.st_mtime_ns),
            int(stat.st_ctime_ns),
            int(stat.st_size),
        ]
    return dict(sorted(state.items()))


def _ownership_index_path(parent: Path) -> Path:
    return parent / _OWNERSHIP_INDEX_NAME


def _read_ownership_index(parent: Path) -> dict[str, Any]:
    try:
        value = json.loads(
            _ownership_index_path(parent).read_text(encoding="utf-8-sig")
        )
    except (FileNotFoundError, OSError, ValueError):
        return {}
    if not isinstance(value, Mapping) or value.get("schema") != _OWNERSHIP_INDEX_SCHEMA:
        return {}
    manifest_state = value.get("manifest_state")
    owners = value.get("owners")
    if not isinstance(manifest_state, Mapping) or not isinstance(owners, Mapping):
        return {}
    if any(
        not isinstance(project_id, str)
        or not isinstance(identity, list)
        or len(identity) != 3
        or any(not isinstance(item, int) for item in identity)
        for project_id, identity in manifest_state.items()
    ):
        return {}
    if any(
        not isinstance(component_ref, str)
        or not isinstance(project_ids, list)
        or any(not isinstance(project_id, str) for project_id in project_ids)
        for component_ref, project_ids in owners.items()
    ):
        return {}
    return dict(value)


def _write_ownership_index(
    parent: Path,
    *,
    manifest_state: Mapping[str, Sequence[int]],
    owners: Mapping[str, Sequence[str]],
) -> dict[str, Any]:
    payload = {
        "schema": _OWNERSHIP_INDEX_SCHEMA,
        "manifest_state": {
            str(project_id): [int(item) for item in identity]
            for project_id, identity in sorted(manifest_state.items())
        },
        "owners": {
            str(component_ref): sorted({str(project_id) for project_id in project_ids})
            for component_ref, project_ids in sorted(owners.items())
            if project_ids
        },
    }
    path = _ownership_index_path(parent)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
            encoding="utf-8",
        )
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
    return payload


def _rebuild_ownership_index(
    parent: Path, manifest_state: Mapping[str, Sequence[int]]
) -> dict[str, Any]:
    owners: dict[str, list[str]] = {}
    for project_id in manifest_state:
        project = _read(parent / project_id / "project.yaml")
        for owned in project["components"]["owned"]:
            component_ref = str(owned.get("ref") or "")
            if component_ref:
                owners.setdefault(component_ref, []).append(str(project["id"]))
    return _write_ownership_index(parent, manifest_state=manifest_state, owners=owners)


def _component_ownership_index() -> dict[str, Any]:
    parent = _root_parent()
    with _OWNERSHIP_INDEX_LOCK:
        manifest_state = _ownership_manifest_state(parent)
        index = _read_ownership_index(parent)
        if index.get("manifest_state") == manifest_state:
            return index
        return _rebuild_ownership_index(parent, manifest_state)


def _update_ownership_index(project: Mapping[str, Any], *, deleted: bool) -> None:
    parent = _root_parent()
    project_id = str(project["id"])
    with _OWNERSHIP_INDEX_LOCK:
        current_state = _ownership_manifest_state(parent)
        index = _read_ownership_index(parent)
        prior_state = dict(index.get("manifest_state") or {})
        other_current = {
            key: value for key, value in current_state.items() if key != project_id
        }
        other_prior = {
            key: value for key, value in prior_state.items() if key != project_id
        }
        if index and other_current == other_prior:
            owners = {
                str(component_ref): [str(item) for item in project_ids]
                for component_ref, project_ids in dict(
                    index.get("owners") or {}
                ).items()
                if isinstance(project_ids, list)
            }
            for component_ref in list(owners):
                owners[component_ref] = [
                    owner for owner in owners[component_ref] if owner != project_id
                ]
            if not deleted:
                for owned in project["components"]["owned"]:
                    component_ref = str(owned.get("ref") or "")
                    if component_ref:
                        owners.setdefault(component_ref, []).append(project_id)
            _write_ownership_index(parent, manifest_state=current_state, owners=owners)
            return
        _rebuild_ownership_index(parent, current_state)


def get(project_id: str) -> dict[str, Any]:
    root = resolve_root(project_id)
    payload = _read(root / "project.yaml")
    return {
        **payload,
        "ref": f"project:{payload['id']}",
        "manifest_digest": _manifest_digest(payload),
        "source_path": str(root),
    }


def review_composition(project_id: str) -> dict[str, Any]:
    """Inspect dependency drift before changing DEV; retained releases are immutable."""
    from adaos.services.agent_context import get_ctx
    from adaos.services.artifact_pipeline.project_build import review_project_composition
    from adaos.services.artifact_pipeline.trial_activation import load_workspace_lock
    root = resolve_root(project_id)
    workspace = Path(get_ctx().paths.workspace_dir())
    return review_project_composition(project_dir=root, workspace_root=root.parent.parent,
        active_workspace_lock=load_workspace_lock(workspace / '.adaos/workspace.lock.json'))


def list_projects(
    *, profile: str | None = None, query: str | None = None, limit: int = 500
) -> list[dict[str, Any]]:
    return _ensure_registry_projection().list_development_projects(
        profile=profile,
        query=query,
        limit=limit,
    )


def create(value: Mapping[str, Any]) -> dict[str, Any]:
    payload = validate(value)
    with source_write_admission(_root_parent()):
        _admit_source_ownership(payload)
        root = resolve_root(str(payload["id"]), required=False)
        manifest_path = root / "project.yaml"
        if root.exists():
            raise ProjectCompositionError(f"project:{payload['id']} already exists")
        _write(manifest_path, payload)
        _upsert_registry_projection(payload, manifest_path)
        return get(str(payload["id"]))


def _admit_source_ownership(payload: Mapping[str, Any]) -> None:
    try:
        assert_project_ownership(_root_parent(), payload)
    except SourceAdmissionError as exc:
        raise ProjectCompositionError(str(exc)) from exc


def _source_mutation(function):
    @wraps(function)
    def guarded(*args, **kwargs):
        with source_write_admission(_root_parent()):
            return function(*args, **kwargs)
    return guarded


@_source_mutation
def delete(
    project_id: str,
    *,
    expected_manifest_digest: str,
    expected_primary_ref: str,
) -> dict[str, Any]:
    """Delete one exact mutable DEV Project aggregate.

    Both optimistic-concurrency and ownership checks are mandatory so cleanup
    callers cannot remove a Project that changed after they created it.
    Component source is intentionally outside this operation's ownership.
    """

    token = _project_id(project_id)
    current = get(token)
    expected_digest = str(expected_manifest_digest or "").strip().lower()
    if expected_digest != str(current["manifest_digest"]):
        raise ProjectCompositionError(
            "project manifest changed since it was read; refusing deletion"
        )
    primary = next(
        (
            item
            for item in current["components"]["owned"]
            if item.get("role") == "primary"
        ),
        None,
    )
    primary_ref = str((primary or {}).get("ref") or "")
    if primary_ref != str(expected_primary_ref or "").strip():
        raise ProjectCompositionError(
            "project primary component does not match cleanup ownership"
        )
    root = resolve_root(token)
    parent = _root_parent()
    if root.parent != parent or root == parent:
        raise ProjectCompositionError("refusing to remove Project outside DEV root")
    shutil.rmtree(root)
    _registry_projection().remove_development_project(token)
    return {
        "ok": True,
        "project_id": token,
        "project_ref": f"project:{token}",
        "primary_ref": primary_ref,
        "local_removed": True,
    }


@_source_mutation
def replace(
    project_id: str,
    value: Mapping[str, Any],
    *,
    expected_manifest_digest: str,
) -> dict[str, Any]:
    """Replace one mutable DEV Project definition with optimistic concurrency.

    Published ProjectRelease objects remain immutable. This operation exists
    for migrations and Builder edits of the source declaration and refuses an
    identity change or a stale caller snapshot.
    """

    token = _project_id(project_id)
    current = get(token)
    expected = str(expected_manifest_digest or "").strip().lower()
    if expected != str(current["manifest_digest"]):
        raise ProjectCompositionError(
            "project manifest changed since it was read; refresh and retry"
        )
    payload = {
        key: item
        for key, item in dict(value).items()
        if key not in {"ref", "manifest_digest", "source_path"}
    }
    if str(payload.get("id") or "") != token:
        raise ProjectCompositionError("replacement cannot change project id")
    payload = validate(payload)
    _admit_source_ownership(payload)
    manifest_path = resolve_root(token) / "project.yaml"
    _write(manifest_path, payload)
    _upsert_registry_projection(payload, manifest_path)
    return get(token)


def set_capability_contracts(
    project_id: str,
    required_contracts: Sequence[str],
    *,
    expected_manifest_digest: str,
) -> dict[str, Any]:
    """Replace package-neutral CBS requirements through manifest CAS.

    Older non-CBS compatibility contract names remain intact.  The mutation is
    deliberately bounded to ``capability:*@range`` declarations so authoring
    cannot leak a provider, package, skill, endpoint, account, or credential
    identity into the semantic requirement.
    """

    normalized: list[str] = []
    for raw in required_contracts:
        declaration = str(raw or "").strip()
        if not _CAPABILITY_CONTRACT_RE.fullmatch(declaration):
            raise ProjectCompositionError(
                "CBS contract must use capability:<stable-ref>@<version-range>"
            )
        if declaration not in normalized:
            normalized.append(declaration)
    current = get(project_id)
    replacement = {
        key: value
        for key, value in current.items()
        if key not in {"ref", "manifest_digest", "source_path"}
    }
    compatibility = dict(replacement.get("compatibility") or {})
    legacy = [
        str(item)
        for item in compatibility.get("required_contracts") or ()
        if not str(item).strip().startswith("capability:")
    ]
    combined = [*legacy, *normalized]
    if combined:
        compatibility["required_contracts"] = combined
    else:
        compatibility.pop("required_contracts", None)
    if compatibility:
        replacement["compatibility"] = compatibility
    else:
        replacement.pop("compatibility", None)
    return replace(
        project_id,
        replacement,
        expected_manifest_digest=expected_manifest_digest,
    )


def advance_version(
    project_id: str,
    *,
    bump: str = "patch",
    expected_manifest_digest: str | None = None,
    occupied_versions: Sequence[str] = (),
) -> dict[str, Any]:
    """Advance a mutable DEV Project version with optimistic concurrency."""

    levels = {"major": 0, "minor": 1, "patch": 2}
    level = str(bump or "").strip().lower()
    if level not in {*levels, "none"}:
        raise ProjectCompositionError("bump must be patch, minor, major, or none")
    current = get(project_id)
    expected = (
        str(expected_manifest_digest or current["manifest_digest"]).strip().lower()
    )
    if expected != str(current["manifest_digest"]):
        raise ProjectCompositionError(
            "project manifest changed since it was read; refresh and retry"
        )
    if level == "none":
        return {**current, "version_bump": "none", "skipped_occupied_versions": []}

    parts = [0, 0, 0]
    for index, token in enumerate(str(current.get("version") or "").split(".")[:3]):
        digits = "".join(character for character in token if character.isdigit())
        if digits:
            parts[index] = int(digits)
    bump_index = levels[level]
    occupied = {str(item).strip() for item in occupied_versions if str(item).strip()}
    skipped: list[str] = []
    while True:
        parts[bump_index] += 1
        for index in range(bump_index + 1, 3):
            parts[index] = 0
        candidate = ".".join(str(item) for item in parts)
        if candidate not in occupied:
            break
        skipped.append(candidate)

    replacement = {
        key: value
        for key, value in current.items()
        if key not in {"ref", "manifest_digest", "source_path"}
    }
    replacement["version"] = candidate
    updated = replace(
        project_id,
        replacement,
        expected_manifest_digest=expected,
    )
    return {
        **updated,
        "previous_version": str(current.get("version") or ""),
        "version_bump": level,
        "skipped_occupied_versions": skipped,
    }


def release_versions(project_id: str) -> dict[str, str]:
    """Return immutable release digests keyed by occupied Project version."""

    token = _project_id(project_id)
    get(token)
    versions = _service().project_release_versions(token)
    if not isinstance(versions, Mapping):
        raise ProjectCompositionError(
            "Project release version registry returned an invalid result"
        )
    return {
        str(version).strip(): str(digest).strip()
        for version, digest in versions.items()
        if str(version).strip() and str(digest).strip()
    }


def _new_project_definition(
    project_id: str,
    *,
    primary_ref: str,
    title: str,
    description: str = "",
    profiles: Sequence[str] = (),
    dependencies: Sequence[Mapping[str, Any]] = (),
    entrypoints: Sequence[Mapping[str, Any]] = (),
    categories: Sequence[str] = (),
    tags: Sequence[str] = (),
    member: Mapping[str, Any] | None = None,
    compatibility: Mapping[str, Any] | None = None,
    development: Mapping[str, Any] | None = None,
    actor: str = "user:local",
) -> dict[str, Any]:
    token = _project_id(project_id)
    member_value = {
        "ref": primary_ref,
        "role": "primary",
        "exposure": "application",
        "lifecycle": "bound",
        "relations": ["uses"],
        **dict(member or {}),
    }
    return {
        "schema": _SCHEMA,
        "kind": "project",
        "id": token,
        "version": "0.1.0",
        "profiles": [str(item).strip() for item in profiles if str(item).strip()],
        "components": {
            "owned": [member_value],
            "dependencies": [dict(item) for item in dependencies],
        },
        "entrypoints": [dict(item) for item in entrypoints],
        "catalog": {
            "title": str(title or token).strip(),
            "description": str(description or "").strip(),
            "categories": [
                str(item).strip() for item in categories if str(item).strip()
            ],
            "tags": [str(item).strip() for item in tags if str(item).strip()],
        },
        "publication": dict(_PUBLICATION_DEFAULTS),
        "install": {"default": False, "features": []},
        **({"compatibility": dict(compatibility)} if compatibility is not None else {}),
        **({"development": dict(development)} if development is not None else {}),
        "lifecycle": {
            "uninstall": {
                "components": "remove_if_unreferenced",
                "runtime_data": "retain",
                "source_artifacts": "retain",
            }
        },
        "created_at": _now(),
        "created_by": str(actor or "user:local"),
    }


@_source_mutation
def create_with_primary_component(
    project_id: str,
    *,
    kind: str,
    component_id: str | None = None,
    template: str | None = None,
    title: str,
    description: str = "",
    profiles: Sequence[str] = (),
    dependencies: Sequence[Mapping[str, Any]] = (),
    entrypoints: Sequence[Mapping[str, Any]] = (),
    categories: Sequence[str] = (),
    tags: Sequence[str] = (),
    member: Mapping[str, Any] | None = None,
    compatibility: Mapping[str, Any] | None = None,
    development: Mapping[str, Any] | None = None,
    actor: str = "user:local",
) -> dict[str, Any]:
    """Atomically scaffold one component and its distributable Project.

    The operation is deliberately domain-neutral. Domain orchestrators choose
    templates, profiles, bindings, and contracts; Builder owns source creation
    and rollback of roots created by this call.
    """

    token = _project_id(project_id)
    component_kind = str(kind or "").strip().lower()
    if component_kind not in {"skill", "scenario"}:
        raise ProjectCompositionError("component kind must be skill or scenario")
    target_component = _project_id(component_id or token)
    _admit_source_ownership({"id": token, "components": {"owned": [{"ref": f"{component_kind}:{target_component}"}]}})
    project_root = resolve_root(token, required=False)
    component_root = component_projects.resolve_root(
        component_kind, target_component, required=False
    )
    if project_root.exists():
        raise ProjectCompositionError(f"project:{token} already exists")
    if component_root.exists():
        raise ProjectCompositionError(
            f"{component_kind}:{target_component} already exists"
        )
    created_component = False
    created_project = False
    try:
        component_projects.create(
            component_kind,
            target_component,
            **({"template": template} if template else {}),
        )
        created_component = True
        component_projects.update_metadata(
            component_kind,
            target_component,
            title=str(title or token).strip(),
            description=str(description or "").strip(),
        )
        payload = _new_project_definition(
            token,
            primary_ref=f"{component_kind}:{target_component}",
            title=title,
            description=description,
            profiles=profiles,
            dependencies=dependencies,
            entrypoints=entrypoints,
            categories=categories,
            tags=tags,
            member=member,
            compatibility=compatibility,
            development=development,
            actor=actor,
        )
        result = create(payload)
        created_project = True
        return {
            "ok": True,
            "project": result,
            "primary_component": component_projects.describe(
                component_kind, target_component
            ),
        }
    except Exception:
        if (
            created_project or project_root.is_dir()
        ) and project_root.parent == _root_parent():
            shutil.rmtree(project_root)
        expected_parent = component_projects.resolve_root(
            component_kind, target_component, required=False
        ).parent
        if (
            created_component
            and component_root.parent == expected_parent
            and component_root.is_dir()
        ):
            shutil.rmtree(component_root)
        raise


@_source_mutation
def create_for_existing_component(
    project_id: str,
    *,
    kind: str,
    component_id: str,
    title: str | None = None,
    description: str | None = None,
    profiles: Sequence[str] = (),
    dependencies: Sequence[Mapping[str, Any]] = (),
    entrypoints: Sequence[Mapping[str, Any]] | None = None,
    categories: Sequence[str] = (),
    tags: Sequence[str] = (),
    member: Mapping[str, Any] | None = None,
    compatibility: Mapping[str, Any] | None = None,
    development: Mapping[str, Any] | None = None,
    actor: str = "user:local",
) -> dict[str, Any]:
    """Create a Project authority around one existing unowned DEV component."""

    token = _project_id(project_id)
    component_kind = str(kind or "").strip().lower().rstrip("s")
    if component_kind not in {"skill", "scenario"}:
        raise ProjectCompositionError("component kind must be skill or scenario")
    target_component = _project_id(component_id)
    component_ref = f"{component_kind}:{target_component}"
    if resolve_root(token, required=False).exists():
        raise ProjectCompositionError(f"project:{token} already exists")
    try:
        described = component_projects.describe(component_kind, target_component)
    except Exception as exc:
        raise ProjectCompositionError(
            f"{component_ref} was not found in DEV space"
        ) from exc
    # create() checks ownership from the manifests under the source write lock.
    resolved_title = str(
        title or described.get("title") or described.get("name") or token
    ).strip()
    resolved_description = str(
        description if description is not None else described.get("description") or ""
    ).strip()
    resolved_entrypoints = (
        [
            {
                "id": "main",
                "presentation": component_ref,
                "default": True,
                "bindings": {},
            }
        ]
        if entrypoints is None and component_kind == "scenario"
        else [dict(item) for item in (entrypoints or ())]
    )
    result = create(
        _new_project_definition(
            token,
            primary_ref=component_ref,
            title=resolved_title,
            description=resolved_description,
            profiles=profiles,
            dependencies=dependencies,
            entrypoints=resolved_entrypoints,
            categories=categories,
            tags=tags,
            member=member,
            compatibility=compatibility,
            development=development,
            actor=actor,
        )
    )
    return {
        "ok": True,
        "project": result,
        "primary_component": described,
        "created_component": False,
    }


def ensure_owned_component(
    project_id: str,
    component_ref: str,
    *,
    role: str = "implementation",
    exposure: str = "project_only",
    lifecycle: str = "bound",
    relations: Sequence[str] = ("realizes", "uses"),
) -> dict[str, Any]:
    """Idempotently attach an existing component to one mutable DEV Project."""

    project = get(project_id)
    ref = str(component_ref or "").strip()
    kind, separator, component_id = ref.partition(":")
    if separator != ":" or kind not in {"skill", "scenario"}:
        raise ProjectCompositionError("component_ref must identify a skill or scenario")
    component_projects.describe(kind, _project_id(component_id))
    owned = [dict(item) for item in project["components"]["owned"]]
    if any(str(item.get("ref") or "") == ref for item in owned):
        return {"ok": True, "idempotent": True, "project": project}
    owner = project_for_component(ref, refresh=True)
    if owner is not None and str(owner.get("id") or "") != str(project["id"]):
        raise ProjectCompositionError(f"{ref} is already owned by {owner['ref']}")
    replacement = {
        key: item
        for key, item in project.items()
        if key not in {"ref", "manifest_digest", "source_path"}
    }
    replacement["components"] = {
        **dict(replacement["components"]),
        "owned": [
            *owned,
            {
                "ref": ref,
                "role": str(role or "implementation"),
                "exposure": str(exposure or "project_only"),
                "lifecycle": str(lifecycle or "bound"),
                "relations": [str(item) for item in relations],
            },
        ],
    }
    updated = replace(
        str(project["id"]),
        replacement,
        expected_manifest_digest=str(project["manifest_digest"]),
    )
    return {"ok": True, "idempotent": False, "project": updated}


def ensure_dependency(
    project_id: str,
    dependency_ref: str,
    *,
    version: str | None = None,
    relations: Sequence[str] = ("uses",),
) -> dict[str, Any]:
    """Idempotently declare an existing shared Project or component dependency."""

    project = get(project_id)
    ref = str(dependency_ref or "").strip()
    kind, separator, dependency_id = ref.partition(":")
    if separator != ":" or kind not in {"project", "skill", "scenario"}:
        raise ProjectCompositionError(
            "dependency_ref must identify a project, skill, or scenario"
        )
    if kind == "project":
        get(dependency_id)
    else:
        component_projects.describe(kind, _project_id(dependency_id))
    owned_refs = {str(item.get("ref") or "") for item in project["components"]["owned"]}
    if ref in owned_refs:
        raise ProjectCompositionError(f"{ref} is already owned by project:{project_id}")
    dependencies = [dict(item) for item in project["components"]["dependencies"]]
    existing = next((item for item in dependencies if str(item.get('ref') or '') == ref), None)
    if existing is not None:
        if version is not None and str(existing.get('version') or '') != str(version).strip():
            raise ProjectCompositionError(
                f"{ref} already declares {existing.get('version')!r}, not {str(version).strip()!r}; "
                "review the composition and replace the Project with its expected manifest digest")
        return {"ok": True, "idempotent": True, "project": project}
    replacement = {
        key: item
        for key, item in project.items()
        if key not in {"ref", "manifest_digest", "source_path"}
    }
    replacement["components"] = {
        **dict(replacement["components"]),
        "dependencies": [
            *dependencies,
            {
                "ref": ref,
                "version": str(version).strip() if version else None,
                "lifecycle": "shared",
                "relations": [str(item) for item in relations],
            },
        ],
    }
    updated = replace(
        str(project["id"]),
        replacement,
        expected_manifest_digest=str(project["manifest_digest"]),
    )
    return {"ok": True, "idempotent": False, "project": updated}


def create_research_direction(
    project_id: str,
    *,
    title: str,
    description: str = "",
    skill_id: str | None = None,
    categories: Sequence[str] = ("research",),
    tags: Sequence[str] = (),
    actor: str = "user:local",
) -> dict[str, Any]:
    """Compatibility wrapper for legacy direction-as-Project callers."""

    result = create_with_primary_component(
        project_id,
        kind="skill",
        component_id=skill_id,
        template="research_direction",
        title=title,
        description=description,
        profiles=("adaos.research.direction.v1",),
        dependencies=(
            {
                "ref": "project:adaos_research_platform",
                "version": "^0.1",
                "lifecycle": "shared",
                "relations": ["presents", "uses"],
            },
        ),
        entrypoints=(
            {
                "id": "research",
                "presentation": "scenario:research_workbench",
                "default": True,
                "bindings": {
                    "direction_ref": f"skill:{_project_id(skill_id or project_id)}"
                },
            },
        ),
        categories=categories,
        tags=tags,
        member={
            "exposure": "project_only",
            "lifecycle": "bound",
            "relations": ["realizes"],
        },
        compatibility={"required_entrypoints": ["research"]},
        actor=actor,
    )
    return {
        **result,
        "primary_skill": result["primary_component"],
    }


def project_for_component(
    component_ref: str, *, refresh: bool = False
) -> dict[str, Any] | None:
    if refresh:
        rebuild_registry_projection()
    registry = _ensure_registry_projection()
    matches = [
        dict(project)
        for project in registry.project_for_component(str(component_ref or "").strip())
    ]
    if not matches:
        return None
    if len(matches) > 1:
        raise ProjectOwnershipAmbiguous(component_ref, [str(item.get("id") or "") for item in matches])
    return matches[0]


def prepare_candidate(
    project_id: str,
    *,
    source_kind: str,
    source_name: str,
    source_revision: str,
    change_ids: Sequence[str],
    validation_evidence: Mapping[str, Any] | None = None,
    target_webspace_id: str = "desktop",
    target_space_kind: str = "development",
    target_zone: str | None = None,
    target_subnet_id: str | None = None,
    idempotency_key: str | None = None,
    permission_decision: bool | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Prepare an immutable Trial for the Project owning a changed component."""

    token = _project_id(project_id)
    get(token)
    component_kind = str(source_kind or "").strip().lower().rstrip("s")
    if component_kind not in {"skill", "scenario"}:
        raise ProjectCompositionError("source_kind must be skill or scenario")
    component_id = _project_id(source_name)
    revision = str(source_revision or "").strip()
    if not revision:
        raise ProjectCompositionError("source_revision is required")
    bounded_changes = tuple(
        dict.fromkeys(str(item).strip() for item in change_ids if str(item).strip())
    )
    if not bounded_changes:
        raise ProjectCompositionError(
            "candidate requires at least one Builder Change id"
        )
    from adaos.services.root.service import RootDeveloperService

    return RootDeveloperService().prepare_project_candidate(
        token,
        source_kind=component_kind,  # type: ignore[arg-type]
        source_name=component_id,
        source_revision=revision,
        change_ids=bounded_changes,
        validation_evidence=validation_evidence,
        target_webspace_id=target_webspace_id,
        target_space_kind=target_space_kind,
        target_zone=target_zone,
        target_subnet_id=target_subnet_id,
        idempotency_key=idempotency_key,
        permission_decision=permission_decision,
    )


def resolve_presentation(
    component_ref: str, *, project_id: str | None = None
) -> dict[str, Any]:
    """Resolve Project entrypoint, skill default, then generic preview fallback."""

    project = get(project_id) if project_id else project_for_component(component_ref)
    if project:
        entrypoints = list(project.get("entrypoints") or [])
        selected = next(
            (item for item in entrypoints if item.get("default") is True),
            entrypoints[0] if entrypoints else None,
        )
        if selected:
            return {
                "source": "project",
                "project_ref": project["ref"],
                **dict(selected),
            }
        # A scenario-backed Project already owns a presentation. Empty explicit
        # entrypoints must not select the generic skill wrapper and contradict
        # the runtime identity used for revision materialization.
        owned = (project.get("components") or {}).get("owned") or []
        primary = next((item for item in owned if item.get("role") == "primary"), None)
        primary_ref = str((primary or {}).get("ref") or "")
        if primary_ref.startswith("scenario:") and primary_ref.removeprefix("scenario:"):
            return {
                "source": "project_primary",
                "project_ref": project["ref"],
                "id": "primary",
                "presentation": primary_ref,
                "bindings": {},
            }
    kind, _, component_id = str(component_ref).partition(":")
    if kind == "skill" and component_id:
        root = component_projects.resolve_root("skill", component_id)
        manifest = (
            yaml.safe_load((root / "skill.yaml").read_text(encoding="utf-8-sig")) or {}
        )
        presentations = (
            list(manifest.get("presentations") or [])
            if isinstance(manifest, Mapping)
            else []
        )
        selected = next(
            (item for item in presentations if item.get("default") is True),
            presentations[0] if presentations else None,
        )
        if isinstance(selected, Mapping) and selected.get("scenario"):
            return {
                "source": "skill",
                "id": str(selected.get("id") or "default"),
                "presentation": f"scenario:{selected['scenario']}",
                "bindings": dict(selected.get("bindings") or {}),
            }
    return {
        "source": "fallback",
        "id": "skill-preview",
        "presentation": "scenario:skill_preview",
        "bindings": {"component_ref": component_ref},
    }


__all__ = [
    "ProjectCompositionError",
    "ProjectCompositionNotFound",
    "advance_version",
    "create",
    "delete",
    "replace",
    "set_capability_contracts",
    "create_with_primary_component",
    "create_for_existing_component",
    "ensure_owned_component",
    "create_research_direction",
    "get",
    "list_projects",
    "normalized_definition",
    "prepare_candidate",
    "project_for_component",
    "rebuild_registry_projection",
    "inspect_registry_project_source",
    "recover_registry_project_source",
    "release_versions",
    "review_composition",
    "resolve_presentation",
    "resolve_root",
    "validate",
]
