
"""Observe published editions without treating the publisher's Stable as public."""
from __future__ import annotations

import json
import os
from collections import OrderedDict
from collections.abc import Mapping
from copy import deepcopy
from threading import Lock
from time import monotonic

import httpx

from adaos.adapters.git.cli_git import GitError
from adaos.domain.application import Application, ApplicationRelease, allows_public_application_release
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.capability_binding_state.registry_projection import (
    PUBLIC_APPLICATION_RELEASE_SCHEMA,
    validate_application_catalog,
)
from adaos.services.root.client import RootHttpError


_recent = OrderedDict()
_lock = Lock()


def public_catalog_reader(owner, source_branch):
    """Fetch the selected source list without changing the runtime checkout."""
    workspace = str(owner.paths.workspace_dir())
    remote = os.getenv("ADAOS_WORKSPACE_REGISTRY_REMOTE", "registry").strip()
    owner.git.fetch(workspace, remote=remote, branch=source_branch)
    ref = f"refs/remotes/{remote}/{source_branch}"
    return lambda path: owner.git.show(workspace, f"{ref}:{path}")


def read_public_stable(application, source_branch, *, read_file):
    """Resolve the exact Stable Application entry on the public registry branch."""
    app_id = application["application_id"]
    project_id = application.get("legacy_project_id") or app_id
    if (application.get("visibility") != "public"
            or not allows_public_application_release(app_id, project_id)):
        return None
    try:
        raw_catalog = read_file("semantic/catalog/index.json")
    except GitError as exc:
        if "does not exist in" in str(exc):
            return None
        raise
    raw_catalog = json.loads(raw_catalog)
    if not isinstance(raw_catalog, Mapping):
        raise ValueError("Public Application catalog must be an object")
    catalog = validate_application_catalog(raw_catalog)
    entry = catalog["applications"].get(app_id)
    if entry is None:
        return None
    if not isinstance(entry, Mapping) or entry.get("application_id") != app_id:
        raise ValueError("Public Stable catalog entry identity mismatch")
    release_digest = entry.get("stable_release_digest")
    release_key = f"{app_id}@{release_digest}"
    indexed = catalog["releases"].get(release_key)
    path = indexed.get("path") if isinstance(indexed, Mapping) else None
    if (entry.get("release_key") != release_key or not isinstance(path, str)
            or not path.startswith("semantic/catalog/releases/") or ".." in path.split("/")):
        raise ValueError("Public Stable catalog entry has no exact release record")
    payload = json.loads(read_file(path))
    if not isinstance(payload, dict):
        raise ValueError("Public Stable release record must be an object")
    projection_digest = payload.pop("projection_digest", None)
    if (payload.get("schema") != PUBLIC_APPLICATION_RELEASE_SCHEMA
            or projection_digest != canonical_payload_digest(payload)
            or projection_digest != entry.get("projection_digest")
            or projection_digest != indexed.get("projection_digest")):
        raise ValueError("Public Stable catalog release digest mismatch")
    public = Application.from_mapping(payload.get("application") or {})
    release = ApplicationRelease.from_mapping(payload.get("release") or {})
    source = release.project_release
    if (public.visibility != "public"
            or public.application_id != app_id or release.application_id != app_id
            or public.publisher_ref != application.get("publisher_ref")
            or entry.get("publisher_ref") != public.publisher_ref
            or indexed.get("publisher_ref") != public.publisher_ref
            or indexed.get("application_id") != app_id or indexed.get("release_digest") != release_digest
            or release.publisher_ref != public.publisher_ref
            or public.legacy_project_id != project_id or source.project_id != project_id
            or source.source_branch != source_branch
            or payload.get("channels") != {"stable": release_digest}
            or release.release_digest != release_digest):
        raise ValueError("Public Stable catalog release identity mismatch")
    return {
        "version": source.version, "release_digest": release_digest,
        "source_commit": source.source_ref.revision, "published_at": release.published_at,
    }


def observe_public_channels(application, registry, *, read_stable, scope=None, reuse_recent=False):
    """Share a short verified observation across views; explicit edition reads refresh it."""
    app_id = application["application_id"]
    project_id = application.get("legacy_project_id") or app_id
    channels = {name: {"state": "absent"} for name in ("stable", "prerelease")}
    if (application.get("visibility") != "public"
            or not allows_public_application_release(app_id, project_id)):
        return channels
    cache_key = (scope, registry.client.base_url, registry.source_branch, app_id) if scope else None
    started = monotonic()
    if cache_key and reuse_recent:
        with _lock:
            cached = _recent.get(cache_key)
            if cached and started - cached[0] < 3:
                _recent.move_to_end(cache_key)
                return deepcopy(cached[1])
    try:
        stable = read_stable()
    except (OSError, RuntimeError, ValueError):
        channels = {name: {"state": "unavailable"} for name in channels}
    else:
        if stable is not None:
            channels["stable"] = {"state": "published", "release": stable}
    if channels["stable"]["state"] == "published":
        try:
            pointer = registry.get_channel(project_id, "prerelease", timeout=3.0)
        except RootHttpError as exc:
            missing = (exc.status_code == 404 and
                       (exc.error_code or str(exc)) in {"channel_not_found", "errors.channel_not_found"})
            channels["prerelease"] = {"state": "absent" if missing else "unavailable"}
        except (OSError, RuntimeError, ValueError, httpx.TransportError):
            channels["prerelease"] = {"state": "unavailable"}
        else:
            channels["prerelease"] = {"state": "published", "release": {
                "version": pointer.release.rsplit("@", 1)[1], "release_digest": pointer.release_digest,
                "source_commit": pointer.source_revision, "published_at": pointer.updated_at}}
    if cache_key:
        with _lock:
            cached = _recent.get(cache_key)
            if cached and cached[0] > started:
                return channels
            _recent.pop(cache_key, None)
            if all(item["state"] != "unavailable" for item in channels.values()):
                _recent[cache_key] = (started, deepcopy(channels))
                if len(_recent) > 128:
                    _recent.popitem(last=False)
    return channels
