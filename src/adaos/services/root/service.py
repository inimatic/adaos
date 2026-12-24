# src\adaos\services\root\service.py
from __future__ import annotations

import base64
from contextlib import ExitStack
import hashlib
import io
import json
import logging
import os
import shutil
import ssl
import threading
import tempfile
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Literal, Mapping
from uuid import uuid4
from fastapi import APIRouter, Depends
import yaml
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.eventbus import emit
from adaos.services.git.safe_commit import check_no_denied, sanitize_message

from adaos.services.crypto.pki import generate_rsa_key, make_csr, write_pem, write_private_key
from adaos.services.node_config import (
    NodeConfig,
    RootOwnerProfile,
    displayable_path,
    ensure_hub,
    load_node,
    save_node,
)
from adaos.services.skill.scaffold import create as scaffold_skill_create
from adaos.services.scenario.scaffold import create as scaffold_scenario_create

from .client import RootHttpClient, RootHttpError
from .keyring import KeyringUnavailableError, delete_refresh, load_refresh, save_refresh
from adaos.adapters.db import sqlite as sqlite_db
from adaos.apps.api.auth import require_owner_token
from adaos.services.id_gen import new_id
from adaos.services.root_mcp.targets import upsert_managed_target
from adaos.services.zone_hosts import DEFAULT_PUBLIC_ROOT_BASE_URL, canonical_zone_id, zone_public_base_url
from adaos.adapters.scenarios.git_repo import GitScenarioRepository
from adaos.services.scenario.manager import ScenarioManager
from adaos.services.skill.manager import SkillManager
from adaos.services.skill.validation import SkillValidationService
from adaos.services.scenario.validation import validate_scenario_path
from adaos.adapters.db import SqliteScenarioRegistry
from adaos.adapters.db import SqliteSkillRegistry
from adaos.services.workspace_registry import upsert_workspace_registry_entry
from adaos.services.skill.version_policy import RESERVED_DATA_MIGRATION_FILE, bump_index, effective_skill_bump
from adaos.services.runtime_refresh import refresh_skill_runtime
from adaos.services.workspace_release_guard import assert_workspace_component_mutable
from adaos.domain.artifact_release import ArtifactSourceRef, canonical_payload_digest
from adaos.services.artifact_pipeline import (
    ArtifactPublicationService,
    PublicationStaleError,
    RemoteReleaseRepository,
    build_artifact_package,
    compose_artifact_trust_runtime,
    trial_workspace_root,
)
from adaos.services.artifact_pipeline.storage import atomic_write_bytes, atomic_write_json, mutation_lock
from adaos.services.artifact_pipeline.source_snapshots import SourceSnapshot, SourceSnapshotError
from adaos.services.authoring_source_policy import (
    LOCAL_AUTHORING_STATE_DIRS, LOCAL_AUTHORING_STATE_FILES, WORKER_CONTEXT_ATTACHMENT_DIRS,
)
from adaos.services.artifact_pipeline.project_build import (
    DEV_PROJECT_RELEASE_BUILDER,
    project_release_build_evidence,
    project_source_snapshot,
)
from adaos.services.artifact_pipeline.source_checkpoints import RootSourceCheckpointPublisher, RetainedGitSourceReader

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from adaos.services.semver import bump_version


logger = logging.getLogger(__name__)
_log = logger
_VERIFY_CONTEXT_CACHE: dict[tuple[str, int, int], ssl.SSLContext] = {}
_VERIFY_CONTEXT_CACHE_LOCK = threading.Lock()


class RootAuthError(RuntimeError):
    pass


def _get_scenario_manager(ctx: AgentContext = Depends(get_ctx)) -> ScenarioManager:
    repo = ctx.scenarios_repo
    reg = SqliteScenarioRegistry(ctx.sql)
    return ScenarioManager(repo=repo, registry=reg, git=ctx.git, paths=ctx.paths, bus=ctx.bus, caps=ctx.caps)


def _get_skill_manager(ctx: AgentContext = Depends(get_ctx)) -> SkillManager:
    # РёСЃРїРѕР»СЊР·СѓРµРј skills_repo, Р° РЅРµ scenarios_repo
    repo = ctx.skills_repo
    registry = SqliteSkillRegistry(ctx.sql)
    return SkillManager(
        repo=repo,
        registry=registry,
        git=ctx.git,
        paths=ctx.paths,
        bus=getattr(ctx, "bus", None),
        caps=ctx.caps,
        settings=ctx.settings,
    )


def _now() -> datetime:
    return datetime.now(timezone.utc)


_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


def _current_timestamp() -> str:
    return _now().replace(microsecond=0).isoformat()


def _normalize_draft_commit_message(value: str | None) -> str | None:
    text = " ".join(str(value or "").split()).strip()
    if not text:
        return None
    return text[:240]


_DRAFT_METADATA_TRAILERS = {
    "AdaOS-Change-Id": "change_id",
    "AdaOS-Conversation-Id": "conversation_id",
    "AdaOS-Topic-Id": "topic_id",
    "AdaOS-Thread-Id": "thread_id",
    "AdaOS-Revision": "revision",
    "AdaOS-Model": "model",
    "AdaOS-Request-Id": "request_id",
    "AdaOS-Result-Message-Id": "result_message_id",
    "AdaOS-Source-Messages": "source_message_ids",
}


def _normalize_draft_metadata(value: Mapping[str, Any] | None) -> dict[str, Any]:
    source = dict(value or {})
    allowed = set(_DRAFT_METADATA_TRAILERS.values())
    out: dict[str, Any] = {}
    for key in allowed:
        raw = source.get(key)
        if key == "source_message_ids":
            values = raw if isinstance(raw, (list, tuple)) else str(raw or "").split(",")
            normalized = [" ".join(str(item or "").split())[:160] for item in values]
            normalized = [item for item in normalized if item][:32]
            if normalized:
                out[key] = normalized
            continue
        text = " ".join(str(raw or "").split()).strip()[:512]
        if text:
            out[key] = text
    return out


def _parse_draft_commit_metadata(message: str | None) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for line in str(message or "").splitlines():
        key, separator, value = line.partition(":")
        field = _DRAFT_METADATA_TRAILERS.get(key.strip()) if separator else None
        if not field:
            continue
        text = value.strip()
        if field == "source_message_ids":
            result[field] = [item.strip() for item in text.split(",") if item.strip()]
        elif text:
            result[field] = text
    return _normalize_draft_metadata(result)


def _definitive_remote_rejection_status(intent: Mapping[str, Any]) -> int | None:
    """Recover known 4xx rejections, including journals written by older cores."""

    raw_status = intent.get("remote_status")
    status = raw_status if isinstance(raw_status, int) else None
    if status is None:
        error = str(intent.get("error") or "")
        if error.startswith("RootHttpError:"):
            status = next(
                (code for code in range(400, 500) if f"{code} " in error),
                None,
            )
    if status is None or status == 408:
        return None
    return status


def _parse_timestamp(value: str | None) -> datetime:
    if not value:
        return _EPOCH
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return _EPOCH


def _parse_expiry(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:  # pragma: no cover - defensive fallback
        raise RootAuthError(f"invalid expiry timestamp: {value}") from exc


def _format_expiry(moment: datetime) -> str:
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat()


def _extract_zone_id_from_url(url: str | None) -> str | None:
    text = str(url or "").strip()
    if not text or "?" not in text:
        return None
    try:
        query = text.split("?", 1)[1]
    except Exception:
        return None
    for item in query.split("&"):
        if not item.startswith("zone="):
            continue
        zone_id = item.split("=", 1)[1].strip().lower()
        return canonical_zone_id(zone_id)
    return None


def _root_state(cfg: NodeConfig) -> dict:
    if cfg.root is None:
        cfg.root = {}
    return cfg.root


@dataclass
class RootAuthService:
    http: RootHttpClient
    clock_skew: timedelta = timedelta(seconds=30)

    @staticmethod
    def resolve_owner(token: str) -> str:
        require_owner_token(token)
        owner_id = os.getenv("ADAOS_ROOT_OWNER_ID") or "local-owner"
        return owner_id

    def login_owner(
        self,
        cfg: NodeConfig,
        *,
        on_start: Callable[[dict], None] | None = None,
    ) -> RootOwnerProfile:
        ensure_hub(cfg)
        owner_id = cfg.subnet_id
        start = self.http.owner_start(owner_id)
        if on_start:
            on_start(start)
        device_code = start.get("device_code")
        interval = max(int(start.get("interval", 5)), 1)
        expires_in = int(start.get("expires_in", 600))
        if not isinstance(device_code, str) or not device_code:
            raise RootAuthError("root did not return device_code")
        deadline = _now() + timedelta(seconds=expires_in)
        while _now() < deadline:
            try:
                result = self.http.owner_poll(device_code)
            except RootHttpError as exc:
                if exc.error_code == "authorization_pending":
                    time.sleep(interval)
                    continue
                if exc.error_code == "slow_down":
                    interval += 5
                    time.sleep(interval)
                    continue
                if exc.error_code in {"expired_token", "expired_device_code"}:
                    raise RootAuthError("device code expired before authorization completed") from exc
                raise
            break
        else:  # pragma: no cover - timing dependent
            raise RootAuthError("device authorization expired")

        if not isinstance(result, dict):
            raise RootAuthError("unexpected response from root")
        access_token = result.get("access_token")
        refresh_token = result.get("refresh_token")
        expires_at_str = result.get("expires_at")
        subject = result.get("subject")
        scopes = result.get("scopes") or []
        owner_returned = result.get("owner_id")
        hub_ids = result.get("hub_ids") or []
        if owner_returned and owner_returned != owner_id:
            raise RootAuthError("root returned mismatched owner_id")
        if not isinstance(access_token, str) or not isinstance(refresh_token, str):
            raise RootAuthError("root response is missing tokens")
        if not isinstance(expires_at_str, str):
            raise RootAuthError("root response is missing expires_at")

        if not isinstance(scopes, Iterable):
            scopes = []
        scopes_list = [str(scope) for scope in scopes]
        if not isinstance(hub_ids, Iterable):
            hub_ids = []
        hub_list = [str(h) for h in hub_ids]

        expiry = _parse_expiry(expires_at_str)

        profile: RootOwnerProfile = {
            "owner_id": owner_id,
            "subject": subject if isinstance(subject, str) else None,
            "scopes": scopes_list,
            "access_expires_at": _format_expiry(expiry),
            "hub_ids": hub_list,
        }

        state = _root_state(cfg)
        state["profile"] = profile
        state["access_token_cached"] = access_token
        try:
            save_refresh(owner_id, refresh_token)
            state.pop("refresh_token_fallback", None)
        except KeyringUnavailableError:
            state["refresh_token_fallback"] = refresh_token
        save_node(cfg)
        return profile

    def _refresh_token(self, cfg: NodeConfig) -> tuple[str, datetime]:
        state = _root_state(cfg)
        profile = state.get("profile")
        if not profile:
            raise RootAuthError("root owner profile is not configured; run 'adaos dev root login'")
        owner_id = profile["owner_id"]
        refresh_token: str | None = None
        try:
            refresh_token = load_refresh(owner_id)
        except KeyringUnavailableError:
            refresh_token = state.get("refresh_token_fallback")
        if not refresh_token:
            raise RootAuthError("refresh token is missing; login required")
        result = self.http.token_refresh(refresh_token)
        access_token = result.get("access_token")
        expires_at = result.get("expires_at")
        if not isinstance(access_token, str) or not isinstance(expires_at, str):
            raise RootAuthError("invalid refresh response from root")
        expiry = _parse_expiry(expires_at)
        state["access_token_cached"] = access_token
        profile["access_expires_at"] = _format_expiry(expiry)
        save_node(cfg)
        return access_token, expiry

    def get_access_token(self, cfg: NodeConfig) -> str:
        ensure_hub(cfg)
        state = _root_state(cfg)
        profile = state.get("profile")
        if not profile:
            raise RootAuthError("root owner profile is not configured; run 'adaos dev root login'")
        cached = state.get("access_token_cached")
        if isinstance(cached, str) and cached:
            expiry = _parse_expiry(profile["access_expires_at"])
            if expiry - self.clock_skew > _now():
                return cached
        token, expiry = self._refresh_token(cfg)
        profile["access_expires_at"] = _format_expiry(expiry)
        save_node(cfg)
        return token

    def whoami(self, cfg: NodeConfig) -> dict:
        token = self.get_access_token(cfg)
        return self.http.whoami(token)

    def logout(self, cfg: NodeConfig) -> None:
        state = _root_state(cfg)
        profile = state.get("profile")
        if profile:
            owner_id = profile["owner_id"]
            try:
                delete_refresh(owner_id)
            except KeyringUnavailableError:
                pass
        cfg.root = None
        save_node(cfg)

    @staticmethod
    def register_subnet(owner_token: str, csr_pem: str, fingerprint: str, hints: Any | None = None) -> dict:
        owner_id = RootAuthService.resolve_owner(owner_token)
        ca_state = sqlite_db.ca_load()
        ca_key = serialization.load_pem_private_key(ca_state["ca_key_pem"].encode("utf-8"), password=None)
        ca_cert = x509.load_pem_x509_certificate(ca_state["ca_cert_pem"].encode("utf-8"))

        subnet = sqlite_db.subnet_get_or_create(owner_id)
        existing_device = sqlite_db.device_get_by_fingerprint(subnet["subnet_id"], fingerprint)
        now = datetime.now(timezone.utc)

        if existing_device:
            cert_pem = existing_device["cert_pem"]
            issued_at = existing_device["issued_at"]
            expires_at = existing_device["expires_at"]
            device_id = existing_device["device_id"]
        else:
            try:
                csr = x509.load_pem_x509_csr(csr_pem.encode("utf-8"))
            except ValueError as exc:  # pragma: no cover - invalid CSR handling
                raise RootAuthError("invalid CSR") from exc
            if not csr.is_signature_valid:
                raise RootAuthError("CSR signature invalid")

            serial = int(ca_state["next_serial"])
            not_before = now - timedelta(minutes=1)
            not_after = now + timedelta(days=365)
            builder = (
                x509.CertificateBuilder()
                .subject_name(csr.subject)
                .issuer_name(ca_cert.subject)
                .public_key(csr.public_key())
                .serial_number(serial)
                .not_valid_before(not_before)
                .not_valid_after(not_after)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
            )
            for extension in csr.extensions:
                builder = builder.add_extension(extension.value, extension.critical)
            certificate = builder.sign(private_key=ca_key, algorithm=hashes.SHA256())
            cert_pem = certificate.public_bytes(serialization.Encoding.PEM).decode("utf-8")
            issued_at = int(now.timestamp())
            expires_at = int(not_after.timestamp())
            device = sqlite_db.device_upsert_hub(subnet["subnet_id"], fingerprint, cert_pem, issued_at, expires_at)
            device_id = device["device_id"]
            sqlite_db.ca_update_serial(serial + 1)
        envelope_time = now.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
        event_id = new_id()
        data = {
            "subnet_id": subnet["subnet_id"],
            "hub_device_id": device_id,
            "cert_pem": cert_pem,
        }
        try:
            upsert_managed_target(
                {
                    "target_id": f"hub:{subnet['subnet_id']}",
                    "title": f"Hub {subnet['subnet_id']}",
                    "kind": "hub",
                    "environment": str(((hints or {}) if isinstance(hints, dict) else {}).get("environment") or "test").strip().lower() or "test",
                    "status": "registered",
                    "zone": str(((hints or {}) if isinstance(hints, dict) else {}).get("zone") or "").strip() or None,
                    "subnet_id": subnet["subnet_id"],
                    "transport": {"channel": "hub_root_protocol", "mode": "registered"},
                    "operational_surface": {
                        "published_by": "skill:infra_access_skill",
                        "enabled": False,
                        "availability": "planned",
                    },
                    "meta": {
                        "registry_source": "subnet_registration",
                        "hub_device_id": device_id,
                    },
                }
            )
        except Exception:
            pass
        return {"data": data, "event_id": event_id, "server_time_utc": envelope_time}


@dataclass
class OwnerHubsService:
    http: RootHttpClient
    auth: RootAuthService

    def sync(self, cfg: NodeConfig) -> list[str]:
        ensure_hub(cfg)
        token = self.auth.get_access_token(cfg)
        hubs = self.http.owner_hubs_list(token)
        hub_ids = [str(item.get("hub_id")) for item in hubs if isinstance(item, dict) and item.get("hub_id")]
        state = _root_state(cfg)
        profile = state.get("profile")
        if profile:
            profile["hub_ids"] = hub_ids
            save_node(cfg)
        return hub_ids

    def add_current_hub(self, cfg: NodeConfig, hub_id: str | None = None) -> None:
        ensure_hub(cfg)
        token = self.auth.get_access_token(cfg)
        effective_hub_id = hub_id or cfg.node_id
        if not effective_hub_id:
            raise RootAuthError("hub identifier is not configured")
        self.http.owner_hubs_add(token, effective_hub_id)
        state = _root_state(cfg)
        profile = state.get("profile")
        if profile:
            hubs = set(profile.get("hub_ids", []))
            hubs.add(effective_hub_id)
            profile["hub_ids"] = sorted(hubs)
            save_node(cfg)


@dataclass
class PkiService:
    http: RootHttpClient
    auth: RootAuthService

    def enroll(self, cfg: NodeConfig, hub_id: str, csr_pem: str, ttl: str | None = None) -> dict:
        ensure_hub(cfg)
        token = self.auth.get_access_token(cfg)
        return self.http.pki_enroll(token, hub_id, csr_pem, ttl)


# ---------------------------------------------------------------------------
# Developer workflow helpers
# ---------------------------------------------------------------------------


class RootServiceError(RuntimeError):
    """Raised when developer workflow operations fail."""


class CheckpointPreflightUnavailable(RootServiceError):
    """Owner-proven failure before a new write or during read reconciliation."""

    def __init__(self, *, unresolved_write: bool, cause: Exception):
        super().__init__(
            "Checkpoint outcome is unresolved; Forge reconciliation must succeed before another write"
            if unresolved_write else
            "Forge checkpoint preflight is unavailable; state-changing write was not started")
        self.recovery_context = {
            "schema": "adaos.forge.checkpoint_recovery.v1",
            "owner": "forge_checkpoint", "phase": "reconciliation" if unresolved_write else "preflight",
            "write_outcome": "unresolved" if unresolved_write else "not_started",
            "cause_type": type(cause).__name__, "status_code": getattr(cause, "status_code", None),
            "recovery_command": "reconcile_checkpoint", "model_rerun_required": False,
        }


class TemplateResolutionError(RootServiceError):
    """Raised when a requested scaffold template cannot be resolved."""

    exit_code: int = 2

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


class ArtifactNotFoundError(RootServiceError):
    """Raised when a requested artifact is missing from the dev workspace."""

    exit_code: int = 3

    def __init__(self, message: str, *, exit_code: int | None = None) -> None:
        super().__init__(message)
        if exit_code is not None:
            self.exit_code = exit_code


@dataclass(slots=True)
class DeviceAuthorization:
    device_code: str
    user_code: str
    verification_uri: str
    verification_uri_complete: str | None
    zone_id: str | None
    interval: int
    expires_in: int


@dataclass(slots=True)
class RootInitResult:
    subnet_id: str
    reused: bool
    hub_key_path: Path
    hub_cert_path: Path
    ca_cert_path: Path | None
    workspace_path: Path


@dataclass(slots=True)
class RootLoginResult:
    owner_id: str
    workspace_path: Path
    subnet_id: str | None = None


@dataclass(slots=True)
class ArtifactCreateResult:
    kind: str
    name: str
    owner_id: str
    path: Path
    version: str | None = None
    updated_at: str | None = None


@dataclass(slots=True)
class ArtifactPushResult:
    kind: str
    name: str
    stored_path: str
    sha256: str
    bytes_uploaded: int
    version: str | None = None
    updated_at: str | None = None
    commit: str | None = None
    message: str | None = None
    metadata: dict[str, Any] | None = None
    package_digest: str | None = None
    source_revision: str | None = None
    source_tree: str | None = None
    operation_id: str | None = None
    timings_ms: dict[str, float] | None = None


@dataclass(slots=True)
class ArtifactDeleteResult:
    kind: str
    name: str
    owner_id: str
    path: Path
    version: str | None = None
    updated_at: str | None = None


@dataclass(slots=True)
class ArtifactUpdateResult:
    kind: str
    name: str
    source_path: Path
    target_path: Path
    version: str | None = None
    updated_at: str | None = None
    commit: str | None = None
    message: str | None = None
    metadata: dict[str, Any] | None = None
    recovery: dict[str, Any] | None = None


@dataclass(slots=True)
class ArtifactListItem:
    name: str
    path: Path
    version: str | None
    updated_at: str | None


@dataclass(slots=True)
class ArtifactPublishResult:
    kind: str
    name: str
    source_path: Path
    target_path: Path
    version: str
    previous_version: str | None
    updated_at: str
    dry_run: bool = False
    warnings: tuple[str, ...] = ()


_SKIP_DIRS = {
    ".git",
    *LOCAL_AUTHORING_STATE_DIRS,
    *WORKER_CONTEXT_ATTACHMENT_DIRS,
    # Project-owned source artifacts are immutable Builder/LLM inputs, not
    # component source. They are bound separately by artifact-group digest
    # and may be private or non-redistributable.
    "artifacts",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".venv",
    "node_modules",
    "dist",
    "build",
    ".idea",
}
# Worker snapshots and package builders already retain these host-owned
# files locally rather than treating them as application source.
_SKIP_FILES = {".DS_Store", *LOCAL_AUTHORING_STATE_FILES}


def assert_safe_name(name: str) -> None:
    if not name or not name.strip():
        raise RootServiceError("Name must not be empty")


def _should_skip(path: Path) -> bool:
    for part in path.parts[:-1]:
        if part in _SKIP_DIRS:
            return True
    if path.name in _SKIP_FILES:
        return True
    if path.suffix in {".pyc", ".pyo"}:
        return True
    return False


def create_zip_bytes(root: Path) -> bytes:
    if not root.exists():
        raise RootServiceError(f"Path not found: {root}")
    root = root.expanduser().resolve()
    if not root.is_dir():
        raise RootServiceError(f"Expected directory at {root}")
    try:
        return SourceSnapshot.capture(root, skip=_should_skip).archive()
    except SourceSnapshotError as exc:
        raise RootServiceError(str(exc)) from exc


def archive_bytes_to_b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _replace_directory_transactionally(staged: Path, target: Path) -> None:
    """Activate a staged artifact without deleting the current copy first."""

    staged = staged.expanduser().resolve()
    target = target.expanduser().resolve()
    if staged.parent != target.parent:
        raise RootServiceError("Staged artifact must be on the same filesystem as its target")

    backup = target.parent / f".{target.name}.backup-{os.getpid()}-{uuid4().hex}"
    target_moved = False
    activated = False
    try:
        if target.exists():
            try:
                target.replace(backup)
                target_moved = True
            except PermissionError as exc:
                # Windows refuses to rename a directory while an IDE, shell,
                # or read-only observer retains a handle below it. Individual
                # files are normally still replaceable. Keep publication
                # transactional by synchronizing staged files atomically with
                # a complete rollback copy instead of asking callers to copy
                # a live artifact by hand.
                _log.warning(
                    "artifact directory swap is locked; using file-atomic activation target=%s: %s",
                    target,
                    exc,
                )
                _replace_directory_contents_transactionally(staged, target)
                activated = True
                return
        try:
            staged.replace(target)
            activated = True
        except PermissionError as activation_error:
            # A directory handle can also prevent Windows from installing the
            # staged directory after the old copy was moved successfully. Put
            # the old copy back before using the same file-atomic fallback;
            # otherwise the fallback would have no rollback baseline.
            if target_moved:
                try:
                    _restore_directory_backup(backup, target)
                    target_moved = False
                except Exception as rollback_error:
                    raise RootServiceError(
                        "Artifact activation failed and rollback could not restore the previous copy; "
                        f"backup retained at {backup}: {type(rollback_error).__name__}: {rollback_error}"
                    ) from activation_error
            _log.warning(
                "staged artifact directory activation is locked; using file-atomic activation target=%s: %s",
                target,
                activation_error,
            )
            _replace_directory_contents_transactionally(staged, target)
            activated = True
            return
        except Exception as activation_error:
            if target_moved:
                try:
                    _restore_directory_backup(backup, target)
                    target_moved = False
                except Exception as rollback_error:
                    raise RootServiceError(
                        "Artifact activation failed and rollback could not restore the previous copy; "
                        f"backup retained at {backup}: {type(rollback_error).__name__}: {rollback_error}"
                    ) from activation_error
            raise

        if target_moved:
            try:
                shutil.rmtree(backup)
                target_moved = False
            except OSError as cleanup_error:
                _log.warning(
                    "Artifact update succeeded but previous-copy cleanup failed; backup retained at %s: %s",
                    backup,
                    cleanup_error,
                )
    finally:
        if not activated and staged.exists():
            shutil.rmtree(staged, ignore_errors=True)


def _restore_directory_backup(
    backup: Path,
    target: Path,
    *,
    attempts: int = 5,
    retry_delay_s: float = 0.05,
) -> None:
    """Restore a just-renamed directory across transient Windows handle races."""

    last_error: PermissionError | None = None
    for attempt in range(max(1, int(attempts))):
        try:
            backup.replace(target)
            return
        except PermissionError as exc:
            last_error = exc
            if attempt + 1 >= max(1, int(attempts)):
                break
            time.sleep(max(0.0, float(retry_delay_s)) * (attempt + 1))
    if last_error is not None:
        raise last_error


def _replace_directory_contents_transactionally(staged: Path, target: Path) -> None:
    """Activate staged contents when a live directory cannot be renamed.

    Every regular file is installed with ``os.replace``. A sibling rollback
    tree is created before the first write and retained if rollback itself
    cannot complete. Runtime/cache directories excluded from artifact packages
    are left untouched.
    """

    staged = staged.expanduser().resolve()
    target = target.expanduser().resolve()
    if staged.parent != target.parent:
        raise RootServiceError("Staged artifact must be on the same filesystem as its target")
    if not target.exists() or not target.is_dir():
        raise RootServiceError("File-atomic activation requires an existing target directory")

    rollback = target.parent / f".{target.name}.rollback-{os.getpid()}-{uuid4().hex}"
    try:
        shutil.copytree(
            target,
            rollback,
            ignore=shutil.ignore_patterns(*_SKIP_DIRS, *_SKIP_FILES, "*.pyc", "*.pyo"),
        )
        try:
            _synchronize_directory_files(staged, target)
        except Exception as activation_error:
            try:
                _synchronize_directory_files(rollback, target)
            except Exception as rollback_error:
                raise RootServiceError(
                    "Artifact activation failed and rollback could not restore the previous files; "
                    f"backup retained at {rollback}: {type(rollback_error).__name__}: {rollback_error}"
                ) from activation_error
            raise
    finally:
        shutil.rmtree(staged, ignore_errors=True)
        if rollback.exists():
            try:
                shutil.rmtree(rollback)
            except OSError as cleanup_error:
                _log.warning(
                    "Artifact file-atomic activation finished but rollback cleanup failed; "
                    "backup retained at %s: %s",
                    rollback,
                    cleanup_error,
                )


def _synchronize_directory_files(source: Path, target: Path) -> None:
    """Synchronize one artifact tree using atomic replacement per file."""

    source = source.expanduser().resolve()
    target = target.expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    source_files = {
        path.relative_to(source)
        for path in source.rglob("*")
        if path.is_file() and not _should_skip(path.relative_to(source))
    }

    for relative in sorted(source_files, key=lambda item: item.as_posix()):
        src = source / relative
        dst = target / relative
        dst.parent.mkdir(parents=True, exist_ok=True)
        temporary = dst.with_name(f".{dst.name}.publish-{os.getpid()}-{uuid4().hex}")
        try:
            shutil.copy2(src, temporary)
            os.replace(temporary, dst)
        finally:
            temporary.unlink(missing_ok=True)

    existing = sorted(
        target.rglob("*"),
        key=lambda item: (len(item.relative_to(target).parts), item.as_posix()),
        reverse=True,
    )
    for path in existing:
        relative = path.relative_to(target)
        if any(part in _SKIP_DIRS for part in relative.parts):
            continue
        if path.is_file() and relative not in source_files:
            path.unlink()
        elif path.is_dir():
            try:
                path.rmdir()
            except OSError:
                pass


def _extract_zip_bytes(data: bytes, target: Path) -> None:
    target = target.expanduser().resolve()
    temporary = target.parent / f".{target.name}.update-{os.getpid()}-{uuid4().hex}"
    temporary.mkdir(parents=True, exist_ok=False)
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for entry in archive.infolist():
                relative = Path(entry.filename.replace("\\", "/"))
                if relative.is_absolute() or ".." in relative.parts:
                    raise RootServiceError(f"Archive entry escapes artifact root: {entry.filename}")
                destination = (temporary / relative).resolve()
                if temporary not in destination.parents and destination != temporary:
                    raise RootServiceError(f"Archive entry escapes artifact root: {entry.filename}")
            archive.extractall(temporary)
        _replace_directory_transactionally(temporary, target)
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def fingerprint_for_key(key: rsa.RSAPrivateKey) -> str:
    public_bytes = key.public_key().public_bytes(
        encoding=serialization.Encoding.DER,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    return "sha256:" + hashlib.sha256(public_bytes).hexdigest()


def _prepared_bootstrap_token() -> str | None:
    """A short fingerprint-bound capability, never the Root administrator secret."""
    raw_path = str(os.getenv("ADAOS_BOOTSTRAP_TOKEN_FILE") or "").strip()
    if not raw_path:
        return None
    path = Path(raw_path)
    if not path.is_absolute() or any(item.is_symlink() for item in (path, *path.parents)):
        raise RootServiceError("bootstrap capability must use an absolute private regular file")
    info = path.stat()
    if not path.is_file() or info.st_size > 128:
        raise RootServiceError("invalid bootstrap capability file")
    if os.name != "nt" and (info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise RootServiceError("bootstrap capability must be owned by the enrolling user with mode 0600")
    token = path.read_text(encoding="ascii").strip()
    if len(token) != 48 or any(character not in "0123456789abcdef" for character in token):
        raise RootServiceError("invalid one-time bootstrap capability encoding")
    return token


def _config_path_value(path: Path) -> str:
    rendered = displayable_path(path)
    return rendered if rendered is not None else str(path)


def _templates_dir() -> Path:
    return Path(__file__).resolve().parents[2] / "templates"


def _template_path(name: str) -> Path:
    candidate = _templates_dir() / name
    if not candidate.exists():
        raise RootServiceError(f"Template '{name}' not found at {candidate}")
    return candidate


def _copy_template(src: Path, dst: Path) -> None:
    if dst.exists():
        raise RootServiceError(f"Target already exists: {dst}")
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst)


def _rewrite_skill_template_identity(root: Path, name: str) -> None:
    label = name.replace("_", " ").replace("-", " ").title()
    text_suffixes = {".py", ".yaml", ".yml", ".json", ".md", ".intent", ".txt"}
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in text_suffixes:
            continue
        text = path.read_text(encoding="utf-8")
        rewritten = text.replace("new_skill", name).replace("New Skill", label)
        if rewritten != text:
            path.write_text(rewritten, encoding="utf-8")


def _rewrite_scenario_template_identity(root: Path, name: str) -> None:
    """Replace identity placeholders in a freshly copied scenario template."""

    label = name.replace("_", " ").replace("-", " ").title()
    text_suffixes = {".yaml", ".yml", ".json", ".md", ".txt"}
    for path in root.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in text_suffixes:
            continue
        text = path.read_text(encoding="utf-8")
        rewritten = text.replace("template-id", name).replace("New Scenario", label).replace("New Application", label)
        if rewritten != text:
            path.write_text(rewritten, encoding="utf-8")


def _sync_scenario_content_metadata(
    root: Path,
    name: str,
    manifest_meta: Mapping[str, Any] | None,
) -> None:
    """Materialize the derived runtime descriptor from canonical YAML and WebUI sources."""

    content_path = root / "scenario.json"
    if not content_path.is_file():
        return
    payload = _load_manifest(content_path)
    yaml_path = root / "scenario.yaml"
    canonical = _load_manifest(yaml_path) if yaml_path.is_file() else {}
    canonical.update(
        {
            key: value
            for key, value in dict(manifest_meta or {}).items()
            if key in {"version", "updated_at"} and value is not None
        }
    )
    for key, value in canonical.items():
        payload[key] = value
    payload["id"] = name
    payload["name"] = name

    webui_path = root / "webui.json"
    if webui_path.is_file():
        webui = _load_manifest(webui_path)
        ui = webui.get("ui")
        if not isinstance(ui, Mapping):
            raise RootServiceError(f"Scenario WebUI at {webui_path} must contain an object ui")
        projected_ui = dict(ui)
        canonical_version = canonical.get("version")
        if canonical_version is not None:
            projected_ui["version"] = canonical_version
        canonical_ui = canonical.get("ui")
        if isinstance(canonical_ui, Mapping) and canonical_ui.get("manifest") is not None:
            projected_ui["manifest"] = canonical_ui["manifest"]
        if projected_ui != ui:
            webui["ui"] = projected_ui
            _write_manifest(webui_path, webui)
        payload["ui"] = (
            dict(canonical_ui)
            if isinstance(canonical_ui, Mapping)
            else {"manifest": "webui.json"}
        )
    _write_manifest(content_path, payload)


def _ensure_keep_file(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    keep = directory / ".keep"
    if not keep.exists():
        keep.write_text("", encoding="utf-8")


def _load_manifest(manifest_path: Path) -> dict[str, Any]:
    try:
        raw = manifest_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise RootServiceError(f"Failed to read manifest at {manifest_path}: {exc}") from exc

    if manifest_path.suffix == ".json":
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RootServiceError(f"Invalid JSON manifest at {manifest_path}: {exc}") from exc
    else:
        try:
            data = yaml.safe_load(raw) or {}
        except yaml.YAMLError as exc:
            raise RootServiceError(f"Invalid YAML manifest at {manifest_path}: {exc}") from exc

    if not isinstance(data, dict):
        return {}
    return data


def _write_manifest(manifest_path: Path, data: Mapping[str, Any]) -> None:
    try:
        if manifest_path.suffix == ".json":
            manifest_path.write_text(
                json.dumps(data, ensure_ascii=False, indent=4) + "\n",
                encoding="utf-8",
            )
        else:
            manifest_path.write_text(
                yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                encoding="utf-8",
            )
    except (OSError, TypeError, ValueError, yaml.YAMLError) as exc:
        raise RootServiceError(f"Failed to write manifest at {manifest_path}: {exc}") from exc


def _insecure_tls_enabled() -> bool:
    value = os.getenv("ADAOS_INSECURE_TLS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


class RootDeveloperService:
    """High-level orchestration for Root developer workflows."""

    def __init__(
        self,
        *,
        config_loader: Callable[[], NodeConfig] | None = None,
        config_saver: Callable[[NodeConfig], None] | None = None,
        client_factory: Callable[[NodeConfig], RootHttpClient] | None = None,
        ctx: AgentContext | None = None,
    ) -> None:
        self._load_config = config_loader or load_node
        self._save_config = config_saver or save_node
        self._client_factory = client_factory
        self.ctx: AgentContext = ctx or get_ctx()

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def project_source_sync(self):
        from adaos.services.artifact_pipeline.project_source_sync import ProjectSourceSync
        cfg = self._load_config()
        client = self._client(cfg)

        def transport_options():
            cert_path, key_path, verify = self._mtls_material_for_role(cfg, 'hub')
            return {'verify': verify, 'cert': (cert_path, key_path)}

        class Transport:
            def status(inner, scope):
                return client.project_source_operation('status', scope, **transport_options())

            def read(inner, scope, operation_id, revision=None):
                try:
                    return client.project_source_operation('read', {**scope, 'operation_id': operation_id,
                        **({'revision': revision} if revision else {})}, **transport_options())
                except RootHttpError as exc:
                    if exc.status_code == 404:
                        return None
                    raise

            def write(inner, request):
                return client.project_source_operation('write', request, **transport_options())

        return ProjectSourceSync(state_root=Path(self.ctx.paths.state_dir()) / 'artifact_pipeline',
            workspace=Path(self.ctx.paths.dev_skills_dir()).parent,
            subnet_id=str(cfg.subnet_id or cfg.subnet_settings.id),
            node_id=str(cfg.node_settings.id or cfg.node_id), transport=Transport())

    def recover_project_ownership(self, project_id: str, *, legacy_project_id: str) -> dict:
        """Retain and retire an unbound subset declaration of this Application."""
        from adaos.services.applications.store import ApplicationStore
        from adaos.services.development_source_recovery import retire_legacy_project
        return retire_legacy_project(sync=self.project_source_sync(),
            applications=ApplicationStore(Path(self.ctx.paths.state_dir())),
            canonical_project_id=project_id, legacy_project_id=legacy_project_id,
            recovery_root=Path(self.ctx.paths.base_dir()) / 'recovery' / 'development-sources')

    def qualify_legacy_candidate_source(self, candidate_id: str, *, repository: Path) -> dict:
        """Qualify an explicit historical repository without a new release decision."""
        from adaos.services.artifact_pipeline.legacy_project_source import qualify_legacy_project_source
        publication = self._artifact_publication_service(self._load_config(), migrate_legacy_layouts=False)
        return qualify_legacy_project_source(publication, self.project_source_sync(), candidate_id,
                                             repository=repository)

    def prepare_enrollment(self) -> dict[str, str]:
        """Prepare a local Hub key; disclose only its public registration request."""
        cfg = self._load_config()
        key_path, private_key = self._ensure_hub_keypair(cfg)
        return {
            "schema": "adaos.root.enrollment_request.v1",
            "fingerprint": fingerprint_for_key(private_key),
            "zone_id": str(os.getenv("ADAOS_ZONE_ID") or cfg.zone_id or ""),
            "root_url": str(cfg.root_settings.base_url),
            "key_path": str(key_path),
        }

    def init(
        self,
        *,
        root_token: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        preferred_subnet_id: str | None = None,
    ) -> RootInitResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.init.start", {"node_id": node_id}, "root.dev")

        try:
            token = root_token or os.getenv("ROOT_TOKEN") or "dev-root-token"
            if not token:
                raise RootServiceError("ROOT_TOKEN is not configured; set ROOT_TOKEN or pass --token")

            preferred_subnet = str(preferred_subnet_id or "").strip() or None
            known_subnet = cfg.subnet_settings.id or cfg.subnet_id
            existing_subnet = preferred_subnet or known_subnet
            key_path = cfg.hub_key_path()
            cert_path = cfg.hub_cert_path()
            ca_path = cfg.ca_cert_path()
            identity_is_bound = bool(preferred_subnet or cert_path.is_file())
            force_new_keypair = bool(preferred_subnet and preferred_subnet != known_subnet and key_path.exists())

            if existing_subnet and key_path.exists() and cert_path.exists() and ca_path.exists():
                try:
                    cert_pem = cert_path.read_text(encoding="utf-8")
                except OSError:
                    cert_pem = ""
                if cert_pem and self._hub_certificate_is_acceptable(cert_pem, subnet_id=existing_subnet, owner_id=None):
                    workspace = self._prepare_workspace(cfg, owner="pending_owner")
                    cfg.subnet_settings.id = existing_subnet
                    cfg.subnet_id = existing_subnet
                    cfg.subnet_settings.hub.key = _config_path_value(key_path)
                    cfg.subnet_settings.hub.cert = _config_path_value(cert_path)
                    cfg.root_settings.ca_cert = _config_path_value(ca_path)
                    self._save_config(cfg)
                    emit(
                        self.ctx.bus,
                        "root.dev.init.done",
                        {
                            "node_id": node_id,
                            "subnet_id": existing_subnet,
                            "reused": True,
                            "workspace": displayable_path(workspace) or str(workspace),
                        },
                        "root.dev",
                    )
                    return RootInitResult(
                        subnet_id=existing_subnet,
                        reused=True,
                        hub_key_path=key_path,
                        hub_cert_path=cert_path,
                        ca_cert_path=ca_path,
                        workspace_path=workspace,
                    )
            key_path, private_key = self._ensure_hub_keypair(cfg, force_new=force_new_keypair)

            verify = self._plain_verify(cfg)
            client = self._client(cfg)

            previous_subnet = cfg.subnet_id
            registration = self._register_hub(
                client,
                token,
                verify=verify,
                private_key=private_key,
                metadata=metadata,
                subnet_id=preferred_subnet or cfg.subnet_id,
            )
            reused_flag = bool(registration.get("reused"))
            forge_info = registration.get("forge") if isinstance(registration, Mapping) else None
            forge_repo = forge_info.get("repo") if isinstance(forge_info, Mapping) else None
            forge_path = forge_info.get("path") if isinstance(forge_info, Mapping) else None
            if isinstance(forge_repo, str) and forge_repo:
                cfg.dev_settings.forge_repo = forge_repo
            if isinstance(forge_path, str) and forge_path:
                cfg.dev_settings.forge_path = forge_path

            subnet_id = registration.get("subnet_id")
            cert_pem = registration.get("cert_pem")
            ca_pem = registration.get("ca_pem")
            if not isinstance(subnet_id, str) or not subnet_id:
                raise RootServiceError("Root response missing subnet_id")
            if identity_is_bound and existing_subnet and subnet_id != existing_subnet:
                raise RootServiceError(
                    f"Root returned subnet_id {subnet_id} instead of existing {existing_subnet}; "
                    "refusing to replace the existing Hub identity; repair its Root fingerprint binding first"
                )
            if not isinstance(cert_pem, str) or not cert_pem.strip():
                raise RootServiceError("Root response missing hub certificate")

            cert_path = cfg.hub_cert_path()
            write_pem(cert_path, cert_pem)
            owner_id = cfg.root_settings.owner.owner_id if cfg.root_settings and cfg.root_settings.owner else None
            if not self._hub_certificate_is_acceptable(cert_pem, subnet_id=subnet_id, owner_id=owner_id):
                logger.warning(
                    "Root issued hub certificate without subnet binding; rotating hub credentials",
                )
                key_path, private_key = self._ensure_hub_keypair(cfg, force_new=True)
                rotation = self._register_hub(
                    client,
                    token,
                    verify=verify,
                    private_key=private_key,
                    metadata=metadata,
                    subnet_id=subnet_id,
                )
                rotated_cert = rotation.get("cert_pem")
                if not isinstance(rotated_cert, str) or not rotated_cert.strip():
                    raise RootServiceError("Root response missing hub certificate after rotation")
                write_pem(cert_path, rotated_cert)
                cert_pem = rotated_cert
                ca_candidate = rotation.get("ca_pem")
                if isinstance(ca_candidate, str) and ca_candidate.strip():
                    ca_pem = ca_candidate
                reused_flag = reused_flag or bool(rotation.get("reused"))
                if not self._hub_certificate_is_acceptable(cert_pem, subnet_id=subnet_id, owner_id=None):
                    raise RootServiceError("Root issued hub certificate without subnet binding; contact support")

            ca_path: Path | None = None
            if isinstance(ca_pem, str) and ca_pem.strip():
                ca_path = cfg.ca_cert_path()
                write_pem(ca_path, ca_pem)
                cfg.root_settings.ca_cert = _config_path_value(ca_path)

            cfg.subnet_settings.id = subnet_id
            cfg.subnet_id = subnet_id
            cfg.subnet_settings.hub.key = _config_path_value(key_path)
            cfg.subnet_settings.hub.cert = _config_path_value(cert_path)

            workspace = self._prepare_workspace(cfg, owner="pending_owner")

            self._save_config(cfg)

            reused = reused_flag or previous_subnet == subnet_id
            emit(
                self.ctx.bus,
                "root.dev.init.done",
                {
                    "node_id": node_id,
                    "subnet_id": subnet_id,
                    "reused": reused,
                    "workspace": displayable_path(workspace) or str(workspace),
                },
                "root.dev",
            )
            return RootInitResult(
                subnet_id=subnet_id,
                reused=reused,
                hub_key_path=key_path,
                hub_cert_path=cert_path,
                ca_cert_path=ca_path,
                workspace_path=workspace,
            )
        except RootHttpError as exc:
            if exc.status_code == 0 and "handshake operation timed out" in str(exc).lower():
                zone_id = canonical_zone_id((os.getenv("ADAOS_ZONE_ID") or cfg.zone_id or "").strip().lower())
                current_base = self._client(cfg).base_url
                zone_hint = f" Try ADAOS_ZONE_ID={zone_id}." if zone_id else " Try setting ADAOS_ZONE_ID=ru if this machine should use the RU Root."
                raise RootServiceError(f"TLS handshake with Root timed out at {current_base}.{zone_hint}") from exc
            emit(self.ctx.bus, "root.dev.init.error", {"node_id": node_id}, "root.dev")
            raise
        except Exception:
            emit(self.ctx.bus, "root.dev.init.error", {"node_id": node_id}, "root.dev")
            raise

    def dev_logs(
        self,
        *,
        minutes: int = 30,
        limit: int = 2000,
        hub_id: str | None = None,
        contains: str | None = None,
        root_token: str | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        token = root_token or os.getenv("ROOT_TOKEN") or "dev-root-token"
        if not token:
            raise RootServiceError("ROOT_TOKEN is not configured; set ROOT_TOKEN or pass --token")
        client = self._client(cfg)
        verify = self._plain_verify(cfg)
        payload = client.dev_logs(
            root_token=token,
            minutes=minutes,
            limit=limit,
            hub_id=hub_id,
            contains=contains,
            verify=verify,
        )
        return payload if isinstance(payload, dict) else {"ok": False, "payload": payload}

    def dev_log_files(
        self,
        *,
        contains: str | None = None,
        limit: int = 500,
        root_token: str | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        token = root_token or os.getenv("ROOT_TOKEN") or "dev-root-token"
        if not token:
            raise RootServiceError("ROOT_TOKEN is not configured; set ROOT_TOKEN or pass --token")
        client = self._client(cfg)
        verify = self._plain_verify(cfg)
        payload = client.dev_log_files(
            root_token=token,
            contains=contains,
            limit=limit,
            verify=verify,
        )
        return payload if isinstance(payload, dict) else {"ok": False, "payload": payload}

    def dev_log_tail(
        self,
        *,
        file: str,
        lines: int = 200,
        max_bytes: int = 2_000_000,
        root_token: str | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        token = root_token or os.getenv("ROOT_TOKEN") or "dev-root-token"
        if not token:
            raise RootServiceError("ROOT_TOKEN is not configured; set ROOT_TOKEN or pass --token")
        client = self._client(cfg)
        verify = self._plain_verify(cfg)
        payload = client.dev_log_tail(
            root_token=token,
            file=file,
            lines=lines,
            max_bytes=max_bytes,
            verify=verify,
        )
        return payload if isinstance(payload, dict) else {"ok": False, "payload": payload}

    def _start_device_authorization(
        self,
        cfg: NodeConfig,
        *,
        client: RootHttpClient,
        verify_plain: ssl.SSLContext | bool,
        owner_id_hint: str,
    ) -> tuple[DeviceAuthorization, ssl.SSLContext | bool, tuple[str, str] | None]:
        authorize_cert: tuple[str, str] | None = None
        authorize_verify: ssl.SSLContext | bool = verify_plain
        requested_zone_id = canonical_zone_id(
            (os.getenv("ADAOS_ZONE_ID") or cfg.zone_id or "").strip().lower()
        )
        authorize_payload: dict[str, Any] = {"owner_id": owner_id_hint}
        if requested_zone_id:
            authorize_payload["zone_id"] = requested_zone_id

        mtls_material = self._mtls_material_optional(cfg, verify_plain)
        if mtls_material:
            cert_path, key_path, mtls_verify = mtls_material
            authorize_cert = (cert_path, key_path)
            authorize_verify = mtls_verify
            try:
                start = client.device_authorize(
                    verify=authorize_verify,
                    cert=authorize_cert,
                    payload=authorize_payload,
                )
            except RootHttpError as exc:
                if self._is_certificate_error(exc):
                    raise RootServiceError(
                        "Root rejected the hub client certificate; run 'adaos dev root init' to rotate credentials",
                    ) from exc
                authorize_cert = None
                authorize_verify = verify_plain
                try:
                    start = client.device_authorize(verify=authorize_verify, payload=authorize_payload)
                except RootHttpError as retry_exc:
                    try:
                        fallback = self._maybe_retry_with_mtls(cfg, retry_exc)
                    except RootServiceError as mtls_exc:
                        raise mtls_exc from retry_exc
                    if not fallback:
                        raise RootServiceError(str(retry_exc)) from retry_exc
                    authorize_verify, authorize_cert = fallback
                    try:
                        start = client.device_authorize(
                            verify=authorize_verify,
                            cert=authorize_cert,
                            payload=authorize_payload,
                        )
                    except RootHttpError as second_exc:
                        raise RootServiceError(str(second_exc)) from second_exc
        else:
            try:
                start = client.device_authorize(verify=authorize_verify, payload=authorize_payload)
            except RootHttpError as exc:
                try:
                    fallback = self._maybe_retry_with_mtls(cfg, exc)
                except RootServiceError as mtls_exc:
                    raise mtls_exc from exc
                if not fallback:
                    raise RootServiceError(str(exc)) from exc
                authorize_verify, authorize_cert = fallback
                try:
                    start = client.device_authorize(
                        verify=authorize_verify,
                        cert=authorize_cert,
                        payload=authorize_payload,
                    )
                except RootHttpError as retry_exc:
                    raise RootServiceError(str(retry_exc)) from retry_exc

        device_code = start.get("device_code")
        user_code = start.get("user_code") or start.get("user_code_short")
        verification_uri = start.get("verify_uri")
        verification_complete = start.get("verification_uri_complete")
        interval = max(int(start.get("interval", 5)), 1)
        expires_in = int(start.get("expires_in", 600))
        if not isinstance(device_code, str) or not isinstance(user_code, str) or not isinstance(verification_uri, str):
            raise RootServiceError("Root did not return device authorization data")
        zone_id = _extract_zone_id_from_url(verification_complete) or _extract_zone_id_from_url(verification_uri)
        if not zone_id:
            zone_id = canonical_zone_id((os.getenv("ADAOS_ZONE_ID") or "").strip().lower())

        auth = DeviceAuthorization(
            device_code=device_code,
            user_code=user_code,
            verification_uri=verification_uri,
            verification_uri_complete=verification_complete if isinstance(verification_complete, str) else None,
            zone_id=zone_id,
            interval=interval,
            expires_in=expires_in,
        )
        return auth, authorize_verify, authorize_cert

    def device_authorize(self, *, owner_id_hint: str | None = None) -> DeviceAuthorization:
        """
        Start a browser/device authorization flow and return the code+URL without polling.

        Intended for bootstrap scripts that want to print a pairing URL / QR and let the user
        complete the flow later.
        """
        cfg = self._load_config()
        verify_plain = self._plain_verify(cfg)
        client = self._owner_auth_client(cfg)
        hint = owner_id_hint or cfg.subnet_id or cfg.subnet_settings.id or "local-owner"
        auth, _verify, _cert = self._start_device_authorization(
            cfg,
            client=client,
            verify_plain=verify_plain,
            owner_id_hint=hint,
        )
        return auth

    def login(
        self,
        *,
        on_authorize: Callable[[DeviceAuthorization], None] | None = None,
    ) -> RootLoginResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.login.start", {"node_id": node_id}, "root.dev")

        try:
            verify_plain = self._plain_verify(cfg)
            client = self._owner_auth_client(cfg)
            owner_id_hint = cfg.subnet_id or cfg.subnet_settings.id or "local-owner"
            auth, authorize_verify, authorize_cert = self._start_device_authorization(
                cfg,
                client=client,
                verify_plain=verify_plain,
                owner_id_hint=owner_id_hint,
            )
            if on_authorize:
                on_authorize(auth)

            deadline = time.monotonic() + auth.expires_in
            delay = 0
            while time.monotonic() < deadline:
                if delay:
                    time.sleep(delay)
                try:
                    result = client.device_poll(auth.device_code, verify=authorize_verify, cert=authorize_cert)
                except RootHttpError as exc:
                    code = exc.error_code or ""
                    if code == "authorization_pending":
                        delay = auth.interval
                        continue
                    if code == "slow_down":
                        auth.interval += 5
                        delay = auth.interval
                        continue
                    if code in {"expired_token", "expired_device_code"}:
                        raise RootServiceError("Device authorization expired before completion") from exc
                    raise RootServiceError(str(exc)) from exc
                else:
                    token = result
                    break
            else:
                raise RootServiceError("Device authorization expired before completion")

            owner_id = token.get("owner_id")
            subnet_id = token.get("subnet_id") if isinstance(token, Mapping) else None
            if not isinstance(owner_id, str) or not owner_id:
                raise RootServiceError("Root did not return owner_id")

            cfg.root_settings.owner.owner_id = owner_id
            if isinstance(subnet_id, str) and subnet_id:
                cfg.subnet_settings.id = subnet_id
                cfg.subnet_id = subnet_id

            workspace = self._activate_workspace(cfg, owner_id)
            self._save_config(cfg)
            result = RootLoginResult(owner_id=owner_id, workspace_path=workspace, subnet_id=subnet_id if isinstance(subnet_id, str) else None)
            emit(
                self.ctx.bus,
                "root.dev.login.done",
                {
                    "node_id": node_id,
                    "owner_id": owner_id,
                    "subnet_id": subnet_id,
                    "workspace": displayable_path(workspace) or str(workspace),
                },
                "root.dev",
            )
            return result
        except Exception:
            emit(self.ctx.bus, "root.dev.login.error", {"node_id": node_id}, "root.dev")
            raise

    def create_skill(self, name: str, template: str | None = None) -> ArtifactCreateResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.skill.create.start", {"name": name, "node_id": node_id}, "root.dev")
        try:
            result = self._create_artifact("skills", name, template=template)
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.skill.create.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        emit(
            self.ctx.bus,
            "root.dev.skill.create.done",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "updated_at": result.updated_at,
            },
            "root.dev",
        )
        return result

    def create_scenario(self, name: str, template: str | None = None) -> ArtifactCreateResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.scenario.create.start", {"name": name, "node_id": node_id}, "root.dev")
        try:
            result = self._create_artifact("scenarios", name, template=template)
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.scenario.create.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        emit(
            self.ctx.bus,
            "root.dev.scenario.create.done",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "updated_at": result.updated_at,
            },
            "root.dev",
        )
        return result

    def push_skill(
        self,
        name: str,
        *,
        message: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactPushResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.skill.push.start", {"name": name, "node_id": node_id}, "root.dev")
        try:
            result = self._push_artifact("skills", name, message=message, metadata=metadata)
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.skill.push.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        emit(
            self.ctx.bus,
            "root.dev.skill.push.done",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "updated_at": result.updated_at,
                "bytes": result.bytes_uploaded,
                "commit": result.commit,
                "message": result.message,
                "metadata": result.metadata,
            },
            "root.dev",
        )
        return result

    def push_scenario(
        self,
        name: str,
        *,
        message: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactPushResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.scenario.push.start", {"name": name, "node_id": node_id}, "root.dev")
        try:
            result = self._push_artifact("scenarios", name, message=message, metadata=metadata)
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.scenario.push.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        emit(
            self.ctx.bus,
            "root.dev.scenario.push.done",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "updated_at": result.updated_at,
                "bytes": result.bytes_uploaded,
                "commit": result.commit,
                "message": result.message,
                "metadata": result.metadata,
            },
            "root.dev",
        )
        return result

    def update_skill(self, name: str) -> ArtifactUpdateResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(
            self.ctx.bus,
            "root.dev.skill.update.retired",
            {"name": name, "node_id": node_id, "replacement": "exact_base_rebase"},
            "root.dev",
        )
        raise RootServiceError(
            "DEV draft update is retired because it can overwrite local changes. "
            "Create or migrate an exact-base DEV context, then reapply the bounded ChangeSet."
        )

    def update_scenario(self, name: str) -> ArtifactUpdateResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(
            self.ctx.bus,
            "root.dev.scenario.update.retired",
            {"name": name, "node_id": node_id, "replacement": "exact_base_rebase"},
            "root.dev",
        )
        raise RootServiceError(
            "DEV draft update is retired because it can overwrite local changes. "
            "Create or migrate an exact-base DEV context, then reapply the bounded ChangeSet."
        )

    def publish_skill(
        self,
        name: str,
        *,
        bump: Literal["major", "minor", "patch"] = "patch",
        force: bool = False,
        dry_run: bool = False,
        signoff: bool = False,
    ) -> ArtifactPublishResult:
        # TODO self.caps.require("core", "skills.manage", "git.write", "net.git")
        # РџСЂРѕРІРµСЂСЏРµРј РёРјРµРЅРЅРѕ skills workspace-СЂРµРїРѕ
        root = self.ctx.paths.workspace_dir()
        if not (Path(root) / ".git").exists():
            raise RuntimeError("Skills repo is not initialized. Run `adaos skill sync` once.")
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(
            self.ctx.bus,
            "root.dev.skill.publish.start",
            {"name": name, "node_id": node_id, "bump": bump, "dry_run": dry_run},
            "root.dev",
        )
        try:
            result = self._publish_artifact(
                cfg,
                "skills",
                name,
                bump=bump,
                force=force,
                dry_run=dry_run,
            )
        except ArtifactNotFoundError:
            emit(
                self.ctx.bus,
                "root.dev.skill.publish.missing",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.skill.publish.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        emit(
            self.ctx.bus,
            "root.dev.skill.publish.done",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "previous_version": result.previous_version,
                "updated_at": result.updated_at,
                "dry_run": result.dry_run,
            },
            "root.dev",
        )
        # РіР°СЂР°РЅС‚РёСЂСѓРµРј, С‡С‚Рѕ РїРѕРґРїСѓС‚СЊ РµСЃС‚СЊ РІ sparse-checkout (РЅР° СЃР»СѓС‡Р°Р№ СѓР·РєРѕР№ sparse-РєРѕРЅС„РёРіСѓСЂР°С†РёРё)
        if result.dry_run:
            return result
        try:
            self.ctx.git.sparse_add(str(self.ctx.paths.workspace_dir()), f"skills/{name}")
        except Exception:
            pass
        # РЎРѕР·РґР°С‘Рј РјРµРЅРµРґР¶РµСЂ РЅР°РІС‹РєРѕРІ РІСЂСѓС‡РЅСѓСЋ Рё РїСѓС€РёРј РїРѕРґРїСѓС‚СЊ
        mgr = SkillManager(
            repo=self.ctx.skills_repo,
            registry=SqliteSkillRegistry(self.ctx.sql),
            git=self.ctx.git,
            paths=self.ctx.paths,
            bus=getattr(self.ctx, "bus", None),
            caps=self.ctx.caps,
            settings=self.ctx.settings,
        )
        msg = f"publish(skill): {result.name} v{result.version}"
        sha = mgr.push(result.name, msg, signoff=signoff, bump=False)
        emit(
            self.ctx.bus,
            "registry.skills.published",
            {
                "name": result.name,
                "version": result.version,
                "previous_version": result.previous_version,
                "updated_at": result.updated_at,
            },
            "root.dev",
        )
        # РЅРёС‡РµРіРѕ РЅРµ РјРµС€Р°РµС‚ РІРµСЂРЅСѓС‚СЊ sha РІ result С‡РµСЂРµР· setattr/РѕР±РЅРѕРІР»С‘РЅРЅС‹Р№ РґР°С‚Р°РєР»Р°СЃСЃ вЂ” РЅРѕ СЌС‚Рѕ РѕРїС†РёРѕРЅР°Р»СЊРЅРѕ
        return result

    def publish_scenario(
        self,
        name: str,
        *,
        bump: Literal["major", "minor", "patch"] = "patch",
        force: bool = False,
        dry_run: bool = False,
        signoff: bool = False,
    ) -> ArtifactPublishResult:
        root = self.ctx.paths.workspace_dir()
        if not (Path(root) / ".git").exists():
            raise RuntimeError("Skills repo is not initialized. Run `adaos skill sync` once.")
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(
            self.ctx.bus,
            "root.dev.scenario.publish.start",
            {"name": name, "node_id": node_id, "bump": bump, "dry_run": dry_run},
            "root.dev",
        )
        try:
            result = self._publish_artifact(
                cfg,
                "scenarios",
                name,
                bump=bump,
                force=force,
                dry_run=dry_run,
            )
        except ArtifactNotFoundError:
            emit(
                self.ctx.bus,
                "root.dev.scenario.publish.missing",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.scenario.publish.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        emit(
            self.ctx.bus,
            "root.dev.scenario.publish.done",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "previous_version": result.previous_version,
                "updated_at": result.updated_at,
                "dry_run": result.dry_run,
            },
            "root.dev",
        )
        if result.dry_run:
            return result
        try:
            self.ctx.git.sparse_add(str(self.ctx.paths.workspace_dir()), f"scenarios/{name}")
        except Exception:
            pass
        # РЎРѕР·РґР°С‘Рј РјРµРЅРµРґР¶РµСЂ РЅР°РІС‹РєРѕРІ РІСЂСѓС‡РЅСѓСЋ Рё РїСѓС€РёРј РїРѕРґРїСѓС‚СЊ
        mgr = ScenarioManager(
            repo=self.ctx.scenarios_repo,
            registry=SqliteSkillRegistry(self.ctx.sql),
            git=self.ctx.git,
            paths=self.ctx.paths,
            bus=getattr(self.ctx, "bus", None),
            caps=self.ctx.caps,
        )
        msg = f"publish(scenario): {result.name} v{result.version}"
        sha = mgr.push(result.name, msg, signoff=signoff, bump=False)
        emit(
            self.ctx.bus,
            "registry.scenarios.published",
            {
                "name": result.name,
                "version": result.version,
                "previous_version": result.previous_version,
                "updated_at": result.updated_at,
            },
            "root.dev",
        )
        # РЅРёС‡РµРіРѕ РЅРµ РјРµС€Р°РµС‚ РІРµСЂРЅСѓС‚СЊ sha РІ result С‡РµСЂРµР· setattr/РѕР±РЅРѕРІР»С‘РЅРЅС‹Р№ РґР°С‚Р°РєР»Р°СЃСЃ вЂ” РЅРѕ СЌС‚Рѕ РѕРїС†РёРѕРЅР°Р»СЊРЅРѕ
        return result

    def delete_skill(self, name: str) -> ArtifactDeleteResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.skill.delete.start", {"name": name, "node_id": node_id}, "root.dev")
        try:
            result = self._delete_artifact(cfg, "skills", name)
        except ArtifactNotFoundError:
            emit(
                self.ctx.bus,
                "root.dev.skill.delete.missing",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.skill.delete.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        # 1) СѓРґР°Р»СЏРµРј РґСЂР°С„С‚ РЅР° root (РѕРЅ Рё Р±С‹Р» Сѓ С‚РµР±СЏ РІ СЂРµРїРѕР·РёС‚РѕСЂРёРё)
        draft_audit = self._delete_draft_remote("skills", result.name, node_id=node_id, all_nodes=False)
        # 2) best-effort: СѓРґР°Р»СЏРµРј РёР· registry (РјРѕР¶РµС‚ РІРµСЂРЅСѓС‚СЊСЃСЏ 404 вЂ” СЌС‚Рѕ РѕРє)
        audit = self._delete_registry_remote("skills", result.name, version=None, all_versions=True, force=False)
        emit(
            self.ctx.bus,
            "dev.skills.deleted",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "updated_at": result.updated_at,
                "draft_deleted": (draft_audit or {}).get("deleted", []),
                "registry_deleted_versions": (audit or {}).get("deleted", []),
                "registry_audit_id": (audit or {}).get("audit_id"),
            },
            "root.dev",
        )
        return result

    def delete_scenario(self, name: str) -> ArtifactDeleteResult:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        emit(self.ctx.bus, "root.dev.scenario.delete.start", {"name": name, "node_id": node_id}, "root.dev")
        try:
            result = self._delete_artifact(cfg, "scenarios", name)
        except ArtifactNotFoundError:
            emit(
                self.ctx.bus,
                "root.dev.scenario.delete.missing",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        except Exception:
            emit(
                self.ctx.bus,
                "root.dev.scenario.delete.error",
                {"name": name, "node_id": node_id},
                "root.dev",
            )
            raise
        draft_audit = self._delete_draft_remote("scenarios", result.name, node_id=node_id, all_nodes=False)
        audit = self._delete_registry_remote("scenarios", result.name, version=None, all_versions=True, force=False)
        emit(
            self.ctx.bus,
            "dev.scenarios.deleted",
            {
                "name": result.name,
                "node_id": node_id,
                "version": result.version,
                "updated_at": result.updated_at,
                "draft_deleted": (draft_audit or {}).get("deleted", []),
                "registry_deleted_versions": (audit or {}).get("deleted", []),
                "registry_audit_id": (audit or {}).get("audit_id"),
            },
            "root.dev",
        )
        return result

    def list_skills(self) -> list[ArtifactListItem]:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        items = self._list_artifacts(cfg, "skills")
        self._save_config(cfg)
        emit(
            self.ctx.bus,
            "root.dev.skill.list.done",
            {"node_id": node_id, "count": len(items)},
            "root.dev",
        )
        return items

    def list_scenarios(self) -> list[ArtifactListItem]:
        cfg = self._load_config()
        node_id = cfg.node_settings.id or cfg.node_id
        items = self._list_artifacts(cfg, "scenarios")
        self._save_config(cfg)
        emit(
            self.ctx.bus,
            "root.dev.scenario.list.done",
            {"node_id": node_id, "count": len(items)},
            "root.dev",
        )
        return items

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _client(self, cfg: NodeConfig) -> RootHttpClient:
        if self._client_factory:
            return self._client_factory(cfg)
        base_url = cfg.root_settings.base_url or DEFAULT_PUBLIC_ROOT_BASE_URL
        return RootHttpClient(base_url=base_url)

    def _owner_auth_client(self, cfg: NodeConfig) -> RootHttpClient:
        if self._client_factory:
            return self._client_factory(cfg)
        zone_id = canonical_zone_id((os.getenv("ADAOS_ZONE_ID") or cfg.zone_id or "").strip().lower())
        if zone_id:
            return RootHttpClient(base_url=zone_public_base_url(zone_id))
        return self._client(cfg)

    def _plain_verify(self, cfg: NodeConfig) -> ssl.SSLContext | bool:
        ca_setting = cfg.root_settings.ca_cert
        ca_path = cfg.ca_cert_path()
        if ca_setting:
            if ca_path.exists():
                return self._load_verify_context(ca_path)
            default_indicator = self.ctx.paths.base_dir() / "keys" / "ca.cert"
            try:
                configured = Path(str(ca_setting)).expanduser()
            except Exception:  # pragma: no cover - defensive
                configured = ca_path
            # TODO РџСЂРёРІРµСЃС‚Рё Рє РµРґРёРЅРѕРјСѓ РёСЃС‚РѕС‡РЅРёРєСѓ РґРѕРјР°С€РЅРµРіРѕ РєР°С‚Р°Р»РѕРіР° self.ctx.paths.base_dir()
            """ if configured != default_indicator:
                display = displayable_path(ca_path) or str(ca_path)
                raise RootServiceError(f"CA certificate not found at {display}") """
        if _insecure_tls_enabled():
            return False
        return True

    def _register_hub(
        self,
        client: RootHttpClient,
        token: str,
        *,
        verify: ssl.SSLContext | bool,
        private_key: rsa.RSAPrivateKey,
        metadata: Mapping[str, Any] | None = None,
        subnet_id: str | None = None,
    ) -> Mapping[str, Any]:
        fingerprint = fingerprint_for_key(private_key)
        meta_payload: dict[str, Any] = {"fingerprint": fingerprint}
        zone_id = canonical_zone_id((os.getenv("ADAOS_ZONE_ID") or "").strip().lower())
        if zone_id:
            meta_payload["zone_id"] = zone_id
        if metadata:
            meta_payload.update(metadata)
        bootstrap_token = _prepared_bootstrap_token()
        if bootstrap_token is None:
            bootstrap = client.request_bootstrap_token(token, meta=meta_payload, verify=verify)
            bootstrap_token = bootstrap.get("one_time_token") or bootstrap.get("token")
        if not isinstance(bootstrap_token, str) or not bootstrap_token:
            raise RootServiceError("Root did not return bootstrap token")
        csr_common_name = self._hub_common_name(subnet_id)
        csr_pem = make_csr(csr_common_name, None, private_key).replace("\r\n", "\n").strip() + "\n"
        return client.register_subnet(
            csr_pem,
            bootstrap_token=bootstrap_token,
            verify=verify,
        )

    def _maybe_retry_with_mtls(
        self,
        cfg: NodeConfig,
        exc: RootHttpError,
    ) -> tuple[ssl.SSLContext, tuple[str, str]] | None:
        if not self._should_retry_with_mtls(exc):
            return None
        try:
            cert_path, key_path, verify = self._mtls_material(cfg)
        except RootServiceError as exc:
            raise RootServiceError(f"{exc} (required for client certificate authentication)") from exc
        return verify, (cert_path, key_path)

    def _mtls_material_optional(
        self,
        cfg: NodeConfig,
        verify_hint: ssl.SSLContext | bool,
    ) -> tuple[str, str, ssl.SSLContext | bool] | None:
        cert_path = cfg.hub_cert_path()
        key_path = cfg.hub_key_path()
        if not cert_path.exists() or not key_path.exists():
            return None
        subnet_id = cfg.subnet_id or cfg.subnet_settings.id
        if subnet_id:
            try:
                cert_pem = cert_path.read_text(encoding="utf-8")
            except OSError:
                return None

            # Р•СЃР»Рё СѓР¶Рµ РёР·РІРµСЃС‚РµРЅ owner_id вЂ” РїСЂРѕРІРµСЂРёРј Рё O, РЅРѕ РјСЏРіРєРѕ (С‚РѕР»СЊРєРѕ РµСЃР»Рё O РїСЂРёСЃСѓС‚СЃС‚РІСѓРµС‚)
            owner_id = cfg.root_settings.owner.owner_id if cfg.root_settings and cfg.root_settings.owner else None
            if not self._hub_certificate_is_acceptable(cert_pem, subnet_id=subnet_id, owner_id=owner_id):
                logger.debug("Skipping hub mTLS credentials due to subject mismatch (CN/O) on certificate")
                return None

        ca_path = cfg.ca_cert_path()
        if ca_path.exists():
            verify = self._load_verify_context(ca_path)
        else:
            verify = verify_hint
        return str(cert_path), str(key_path), verify

    @staticmethod
    def _should_retry_with_mtls(exc: RootHttpError) -> bool:
        if exc.error_code in {
            "invalid_client_certificate",
            "client_certificate_required",
            "client_certificate_missing",
        }:
            return True
        if exc.status_code in {400, 401, 403} and "certificate" in str(exc).lower():
            return True
        return False

    @staticmethod
    def _is_certificate_error(exc: RootHttpError) -> bool:
        if exc.error_code in {
            "invalid_client_certificate",
            "client_certificate_required",
            "client_certificate_missing",
        }:
            return True
        return "certificate" in str(exc).lower()

    def _mtls_material(self, cfg: NodeConfig) -> tuple[str, str, ssl.SSLContext]:
        ca_path = cfg.ca_cert_path()
        cert_path = cfg.hub_cert_path()
        key_path = cfg.hub_key_path()
        for label, path in ("CA certificate", ca_path), ("hub certificate", cert_path), ("hub private key", key_path):
            if not path.exists():
                raise RootServiceError(f"{label} not found at {path}; run 'adaos dev root init' first")
        verify = self._load_verify_context(ca_path)
        return str(cert_path), str(key_path), verify

    @staticmethod
    def _load_verify_context(ca_path: Path) -> ssl.SSLContext:
        try:
            resolved = ca_path.resolve()
            stat = resolved.stat()
            cache_key = (str(resolved), int(stat.st_mtime_ns), int(stat.st_size))
        except OSError as exc:
            raise RootServiceError(f"Failed to inspect CA certificate at {ca_path}: {exc}") from exc
        with _VERIFY_CONTEXT_CACHE_LOCK:
            cached = _VERIFY_CONTEXT_CACHE.get(cache_key)
            if cached is not None:
                return cached
        try:
            context = ssl.create_default_context()
        except ssl.SSLError as exc:  # pragma: no cover - unexpected SSL configuration issues
            raise RootServiceError(f"Failed to create TLS context: {exc}") from exc
        try:
            context.load_verify_locations(cafile=str(ca_path))
        except (FileNotFoundError, ssl.SSLError) as exc:
            raise RootServiceError(f"Failed to load CA certificate from {ca_path}: {exc}") from exc
        with _VERIFY_CONTEXT_CACHE_LOCK:
            _VERIFY_CONTEXT_CACHE[cache_key] = context
        return context

    def _ensure_hub_keypair(
        self,
        cfg: NodeConfig,
        *,
        force_new: bool = False,
    ) -> tuple[Path, rsa.RSAPrivateKey]:
        key_path = cfg.hub_key_path()
        cert_path = cfg.hub_cert_path()

        if force_new:
            try:
                key_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                cert_path.unlink(missing_ok=True)
            except OSError:
                pass
        elif self._hub_certificate_requires_rotation(cert_path):
            try:
                key_path.unlink(missing_ok=True)
            except OSError:
                pass
            try:
                cert_path.unlink(missing_ok=True)
            except OSError:
                pass

        key_path.parent.mkdir(parents=True, exist_ok=True)
        if key_path.exists():
            try:
                private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
            except ValueError as exc:  # pragma: no cover - corrupted key
                raise RootServiceError(f"Invalid hub private key at {key_path}") from exc
        else:
            private_key = generate_rsa_key()
            write_private_key(key_path, private_key)
        cfg.subnet_settings.hub.key = _config_path_value(key_path)
        return key_path, private_key

    @staticmethod
    def _hub_certificate_requires_rotation(cert_path: Path) -> bool:
        if not cert_path.exists():
            return False
        try:
            x509.load_pem_x509_certificate(cert_path.read_bytes())
        except ValueError:
            return True
        return False

    @staticmethod
    def _hub_common_name(subnet_id: str | None) -> str:
        if subnet_id:
            return f"subnet:{subnet_id}"
        return "adaos-hub"

    @staticmethod
    def _hub_certificate_org(cert_pem: str) -> str | None:
        try:
            pem_clean = cert_pem.replace("\r\n", "\n").encode("utf-8")
            cert = x509.load_pem_x509_certificate(pem_clean)
        except Exception:
            return None
        try:
            attrs = cert.subject.get_attributes_for_oid(NameOID.ORGANIZATION_NAME)
            return attrs[0].value if attrs else None
        except Exception:
            return None

    @staticmethod
    def _hub_certificate_is_acceptable(
        cert_pem: str,
        *,
        subnet_id: str,
        owner_id: str | None = None,
    ) -> bool:
        """
        Р”РѕРїСѓСЃС‚РёРјС‹Рµ РІР°СЂРёР°РЅС‚С‹:
        - legacy: CN='subnet:<subnet_id>'
        - РЅРѕРІС‹Р№:  CN='hub:<hub_id>' (РґРѕРїРѕР»РЅРёС‚РµР»СЊРЅРѕ, РµСЃР»Рё СѓРєР°Р·Р°РЅ owner_id, Рё РїСЂРёСЃСѓС‚СЃС‚РІСѓРµС‚ O, С‚Рѕ O РґРѕР»Р¶РЅРѕ Р±С‹С‚СЊ 'owner:<owner_id>')
        """
        try:
            certificate = x509.load_pem_x509_certificate(cert_pem.encode("utf-8"))
            now = datetime.now(timezone.utc)
            if not certificate.not_valid_before_utc <= now < certificate.not_valid_after_utc:
                return False
        except (ValueError, TypeError):
            return False
        cn = RootDeveloperService._hub_certificate_common_name(cert_pem)
        if not cn:
            return False

        # Legacy-СЂРµР¶РёРј: CN=subnet:<subnet_id>
        if cn == f"subnet:{subnet_id}":
            return True

        # РќРѕРІС‹Р№ С„РѕСЂРјР°С‚: CN=hub:<hub_id>
        if cn.startswith("hub:"):
            if owner_id:
                org = RootDeveloperService._hub_certificate_org(cert_pem) or ""
                # Р•СЃР»Рё РїРѕР»Рµ O РїСЂРёСЃСѓС‚СЃС‚РІСѓРµС‚ вЂ” РѕРЅРѕ РґРѕР»Р¶РЅРѕ СЃРѕРІРїР°РґР°С‚СЊ. Р•СЃР»Рё РїРѕР»СЏ O РЅРµС‚, РЅРµ Р·Р°РІР°Р»РёРІР°РµРј РїСЂРѕРІРµСЂРєСѓ.
                if org and org != f"owner:{owner_id}":
                    return False
            return True

        return False

    @staticmethod
    def _hub_certificate_common_name(cert_pem: str) -> str | None:
        try:
            # normalize line endings just in case
            pem_clean = cert_pem.replace("\r\n", "\n").encode("utf-8")
            cert = x509.load_pem_x509_certificate(pem_clean)
        except Exception as e:
            return None

        try:
            cn_attrs = cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)
            if not cn_attrs:
                return None
            return cn_attrs[0].value
        except Exception as e:
            return None

    def _workspace_root(self, cfg: NodeConfig) -> Path:
        hub_id = cfg.subnet_id or "pending_hub"
        return (self.ctx.paths.base_dir() / "dev" / hub_id).resolve()

    def artifact_release_repository(
        self,
        *,
        role: Literal["hub", "node"] = "hub",
        config: NodeConfig | None = None,
    ) -> RemoteReleaseRepository:
        """Return the authenticated immutable-artifact registry port."""

        cfg = config or self._load_config()
        cert_path, key_path, verify = self._mtls_material_for_role(cfg, role)
        from adaos.services.source_policy import source_policy
        return RemoteReleaseRepository(
            self._client(cfg),
            verify=verify,
            cert=(cert_path, key_path),
            source_branch=str(source_policy(self.ctx.config)["branch"]),
        )

    def _artifact_publication_service(
        self, cfg: NodeConfig, *, migrate_legacy_layouts: bool = True
    ) -> ArtifactPublicationService:
        remote = self.artifact_release_repository(role="hub", config=cfg)
        from adaos.services.applications.publication_attempts import reviewed_genesis_base_admission
        from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
        from adaos.services.artifact_pipeline.source_checkpoints import RemoteProjectSourceReader
        state_root = Path(self.ctx.paths.state_dir()) / "artifact_pipeline"
        trust = compose_artifact_trust_runtime(
            state_root=state_root,
            client=remote.client,
            verify=remote.verify,
            cert=remote.cert,
        )
        from adaos.services.source_policy import source_policy
        return ArtifactPublicationService(
            source_branch=str(source_policy(self.ctx.config)["branch"]),
            migrate_legacy_layouts=migrate_legacy_layouts,
            state_root=state_root,
            workspace_root=Path(self.ctx.paths.workspace_dir()),
            remote=remote,
            attestation_publisher=trust.publisher,
            attestation_admission=trust.admission,
            preflight_portable_contracts=NativeApplicationCBSAdmissionService(
                Path(self.ctx.paths.state_dir())
            ).preflight_portable_contracts,
            reviewed_base_admission=lambda candidate, stable: reviewed_genesis_base_admission(
                Path(self.ctx.paths.state_dir()), candidate, stable),
            source_checkpoint_reader=lambda candidate: RemoteProjectSourceReader(remote)(candidate)
                or RetainedGitSourceReader(Path(self.ctx.paths.base_dir()) / "recovery" / "private-runtime")(candidate),
            source_checkpoint_publisher=RootSourceCheckpointPublisher(remote,
                repository=str(getattr(getattr(cfg, "dev_settings", None), "forge_repo", None) or "inimatic/adaos-registry"),
                node_id=str(getattr(getattr(cfg, "node_settings", None), "id", None) or getattr(cfg, "node_id", None) or "hub"),
                subnet_id=str(getattr(cfg, "subnet_id", ""))),
        )

    def _semantic_registry_projection(self):
        from adaos.services.capability_binding_state.registry_projection import (
            SemanticRegistryProjection,
        )

        return SemanticRegistryProjection(
            registry_root=Path(self.ctx.paths.workspace_dir()),
            state_dir=Path(self.ctx.paths.state_dir()),
        )

    def _public_application_for_candidate(
        self,
        candidate_id: str,
        *,
        project_id: str,
        release_digest: str,
        project_release: Any | None = None,
        channel: str = "stable",
        require_current_channel: bool = True,
    ) -> tuple[Any, Any] | None:
        """Resolve an exact public Application envelope for source publication."""

        from adaos.services.applications import get_application_service

        state_dir_resolver = getattr(self.ctx.paths, "state_dir", None)
        if not callable(state_dir_resolver):
            return None
        service = get_application_service(Path(state_dir_resolver()))
        matches: list[tuple[Any, Any]] = []
        for application in service.store.list_applications():
            if application.legacy_project_id != project_id:
                continue
            try:
                release = service.store.get_release(
                    application.application_id, release_digest
                )
            except FileNotFoundError:
                continue
            if release.accepted_candidate_id == candidate_id:
                matches.append((application, release))
        if not matches:
            if channel != "stable":
                raise RootServiceError("public prerelease requires an existing exact Application release")
            if project_release is None:
                return None
            # A Project can enter the governed lifecycle directly (rather than
            # through Builder's Application-first flow).  Listed Projects are
            # still installable Applications and must therefore publish the
            # portable Application catalog envelope alongside their semantic
            # projection.  Materialize that identity here, after promotion has
            # proved the exact candidate/release, instead of requiring a second
            # package manager or falling back to source discovery at install.
            project_path = (
                Path(self.ctx.paths.workspace_dir())
                / "projects"
                / project_id
                / "project.yaml"
            )
            if not project_path.is_file():
                return None
            try:
                project = yaml.safe_load(project_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeError, yaml.YAMLError) as exc:
                raise RootServiceError(
                    f"cannot read public Project definition: {project_id}: {exc}"
                ) from exc
            if not isinstance(project, Mapping):
                raise RootServiceError(
                    f"public Project definition is invalid: {project_id}"
                )
            publication = project.get("publication")
            visibility = (
                str(publication.get("visibility") or "").strip().lower()
                if isinstance(publication, Mapping)
                else ""
            )
            if visibility not in {"listed", "public"}:
                return None

            from adaos.domain.application import Application, ApplicationRelease, utc_now
            from adaos.sdk.builder.applications import publisher_context

            publisher = publisher_context()
            publisher_ref = str(publisher["publisher_ref"])
            catalog = project.get("catalog")
            catalog = dict(catalog) if isinstance(catalog, Mapping) else {}
            composition = getattr(project_release, "composition_lock", None)
            raw_entrypoints = tuple(getattr(composition, "entrypoints", ()) or ())
            entrypoints = tuple(
                {
                    "entrypoint_id": str(item.get("id") or "").strip(),
                    "presentation_ref": str(item.get("presentation") or "").strip(),
                }
                for item in raw_entrypoints
                if isinstance(item, Mapping)
            )
            if not entrypoints or any(
                not item["entrypoint_id"] or not item["presentation_ref"]
                for item in entrypoints
            ):
                raise RootServiceError(
                    f"listed Project has no valid public entrypoints: {project_id}"
                )
            try:
                application = service.store.get_application(project_id)
            except FileNotFoundError:
                application = Application(
                    application_id=project_id,
                    legacy_project_id=project_id,
                    publisher_ref=publisher_ref,
                    slug=project_id,
                    display={
                        "title": str(catalog.get("title") or project_id),
                        "summary": str(catalog.get("description") or "") or None,
                        "categories": list(catalog.get("categories") or ()),
                    },
                    visibility="public",
                    entrypoints=entrypoints,
                    publisher={
                        key: publisher[key]
                        for key in (
                            "publisher_ref",
                            "display_name",
                            "subnet_short_ref",
                            "release_key_ref",
                            "release_key_fingerprint",
                            "home_zone",
                            "trust_relation",
                        )
                    },
                )
                service.register(application, expected_revision=0)
            if (
                application.legacy_project_id != project_id
                or application.publisher_ref != publisher_ref
                or application.visibility != "public"
            ):
                raise RootServiceError(
                    f"listed Project conflicts with Application identity: {project_id}"
                )
            application_release = ApplicationRelease(
                application_id=application.application_id,
                publisher_ref=application.publisher_ref,
                project_release=project_release,
                accepted_candidate_id=candidate_id,
                acceptance_evidence=(
                    {
                        "status": "passed",
                        "validator": "adaos.artifact_pipeline.promoted_candidate",
                    },
                ),
                provenance_refs=tuple(
                    getattr(project_release, "validation_evidence_refs", ())
                    or (release_digest,)
                ),
                lifecycle="stable",
                published_at=utc_now(),
            )
            service.register_release(application_release)
            channels = service.store.get_channels(application.application_id).get(
                "channels"
            ) or {}
            service.store.set_channel(
                application.application_id,
                "stable",
                application_release.release_digest,
                expected_release_digest=channels.get("stable"),
            )
            matches.append((application, application_release))
        if len(matches) != 1:
            raise RootServiceError(
                "candidate maps to more than one Application aggregate"
            )
        application, release = matches[0]
        if application.visibility != "public":
            return None
        channels = service.store.get_channels(application.application_id).get(
            "channels"
        ) or {}
        if require_current_channel and channels.get(channel) != release_digest:
            raise RootServiceError(
                f"public Application registry projection requires the exact {channel} release"
            )
        return application, release

    @staticmethod
    def _workspace_lock_components(
        lock: Any,
        *,
        kind: str,
        component_keys: frozenset[str] | None = None,
    ) -> list[Any]:
        expected = str(kind or "").strip().lower().rstrip("s")
        return [
            component
            for component in getattr(lock, "components", ()) or ()
            if str(getattr(component, "kind", "") or "").strip().lower().rstrip("s") == expected
            and (
                component_keys is None
                or str(getattr(component, "key", "") or "") in component_keys
            )
        ]

    def _reload_published_workspace_runtime(
        self,
        lock: Any,
        *,
        component_keys: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        """Converge skill runtimes in the activated project dependency closure."""

        manager = _get_skill_manager(self.ctx)
        refreshed: list[dict[str, Any]] = []
        for component in self._workspace_lock_components(
            lock,
            kind="skill",
            component_keys=component_keys,
        ):
            skill_id = str(getattr(component, "artifact_id", "") or "").strip()
            version = str(getattr(component, "version", "") or "").strip()
            if not skill_id or not version:
                raise RootServiceError("WorkspaceLock contains an incomplete skill component")
            result = refresh_skill_runtime(
                manager,
                skill_id,
                source_version=version,
                migrate_runtime=True,
                ensure_installed=False,
                require_active_version=True,
                operation_id=f"workspace-lock:{getattr(lock, 'lock_revision', '')}",
                package_digest=component.digest,
                package_manifest_digest=component.manifest_digest,
            )
            refreshed.append(
                {
                    "skill_id": skill_id,
                    "version": version,
                    "active_version": result.get("active_version_after"),
                    "active_slot": result.get("active_slot_after"),
                    "runtime_migrated": bool(result.get("runtime_migrated")),
                }
            )
        return {
            "status": "completed",
            "lock_revision": getattr(lock, "lock_revision", None),
            "component_keys": sorted(component_keys or ()),
            "skills": refreshed,
        }

    def _health_published_workspace_runtime(
        self,
        lock: Any,
        *,
        component_keys: frozenset[str] | None = None,
    ) -> dict[str, Any]:
        manager = _get_skill_manager(self.ctx)
        checks: list[dict[str, Any]] = []
        failures: list[str] = []
        for component in self._workspace_lock_components(
            lock,
            kind="skill",
            component_keys=component_keys,
        ):
            skill_id = str(getattr(component, "artifact_id", "") or "").strip()
            expected = str(getattr(component, "version", "") or "").strip()
            status = manager.runtime_status(skill_id)
            identity = manager.active_runtime_package_identity(skill_id)
            active = str(status.get("version") or "").strip()
            exact = (identity.get("package_digest") == component.digest
                     and identity.get("package_manifest_digest") == component.manifest_digest)
            ready = (bool(status.get("ready", True)) and bool(status.get("active_slot"))
                     and not status.get("deactivated") and active == expected and exact)
            checks.append(
                {
                    "kind": "skill_runtime",
                    "artifact_id": skill_id,
                    "expected_version": expected,
                    "active_version": active,
                    "active_slot": status.get("active_slot"),
                    "expected_package_digest": component.digest,
                    "observed_package_digest": identity.get("package_digest"),
                    "expected_manifest_digest": component.manifest_digest,
                    "observed_manifest_digest": identity.get("package_manifest_digest"),
                    "ok": ready,
                }
            )
            if not ready:
                failures.append(f"skill:{skill_id} expected={expected} active={active or 'none'}")
        for component in self._workspace_lock_components(
            lock,
            kind="scenario",
            component_keys=component_keys,
        ):
            scenario_id = str(getattr(component, "artifact_id", "") or "").strip()
            expected = str(getattr(component, "version", "") or "").strip()
            manifest_path = Path(self.ctx.paths.scenarios_dir()) / scenario_id / "scenario.yaml"
            manifest = _load_manifest(manifest_path)
            installed = str(manifest.get("version") or "").strip()
            ready = bool(scenario_id) and installed == expected
            checks.append(
                {
                    "kind": "scenario_source",
                    "artifact_id": scenario_id,
                    "expected_version": expected,
                    "installed_version": installed,
                    "ok": ready,
                }
            )
            if not ready:
                failures.append(f"scenario:{scenario_id} expected={expected} installed={installed or 'none'}")
        if failures:
            raise RootServiceError("Published Workspace runtime did not converge: " + "; ".join(failures))
        return {
            "status": "healthy",
            "lock_revision": getattr(lock, "lock_revision", None),
            "component_keys": sorted(component_keys or ()),
            "checks": checks,
        }

    def prepare_artifact_candidate(
        self,
        kind: Literal["skill", "scenario"],
        name: str,
        *,
        change_ids: tuple[str, ...],
        validation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        plural: Literal["skills", "scenarios"] = "skills" if kind == "skill" else "scenarios"
        source = self._workspace_root(cfg) / plural / name
        if not source.is_dir():
            raise ArtifactNotFoundError(f"{kind.capitalize()} '{name}' not found at {source}")
        self._validate_artifact_preflight(plural, name, source)
        evidence = dict(validation_evidence or {})
        evidence.setdefault("status", "passed")
        evidence.setdefault("validator", f"adaos.{kind}.preflight")
        prepared = self._artifact_publication_service(cfg).prepare_candidate(
            kind=kind,
            artifact_id=name,
            artifact_dir=source,
            change_ids=change_ids,
            validation_evidence=evidence,
            target_webspace_id=target_webspace_id,
            target_space_kind=target_space_kind,
            target_zone=target_zone,
            target_subnet_id=target_subnet_id,
            idempotency_key=idempotency_key,
            permission_decision=permission_decision,
        )
        return {
            "ok": True,
            "lifecycle_phase": "beta",
            "candidate": prepared.candidate.to_dict(),
            "release": prepared.plan.release.to_dict(),
            "trial_workspace": str(prepared.trial_workspace),
            "trial_activation": dict(prepared.trial_activation),
        }

    def prepare_project_candidate_from_source_checkpoint(
        self, project_id: str, *, change_id: str, operation_id: str,
        validation_evidence: Mapping[str, Any] | None = None, **admission,
    ) -> dict[str, Any]:
        """Build a Candidate from complete confirmed source, preserving newer DEV."""
        sync = self.project_source_sync()
        sync.checkpoint(project_id, change_id, operation_id=operation_id)
        # A replay may confirm an earlier operation while a newer one is current.
        intent_path, _ = sync._paths(sync._scope(project_id, change_id), operation_id)
        original = sync._read_json(intent_path)['receipt']
        if original.get('custody'):
            raise RootServiceError('Historical source custody cannot authorize a development Candidate')
        if (not validation_evidence or validation_evidence.get('status') != 'passed'
                or validation_evidence.get('source_snapshot_digest') != original['snapshot_digest']):
            raise RootServiceError('Candidate checks must name the exact confirmed full-Project snapshot')
        cfg = self._load_config()
        publication = self._artifact_publication_service(cfg)
        staging = publication.state_root / 'checkpoint-intents' / '.staging'
        staging.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix='project-candidate-', dir=staging) as folder:
            workspace = Path(folder)
            sync.restore(project_id, change_id, operation_id=operation_id, destination=workspace)
            project_dir = workspace / 'projects' / project_id
            definition = yaml.safe_load((project_dir / 'project.yaml').read_text(encoding='utf-8-sig'))
            owned = definition['components']['owned']
            primary = next((m['ref'] for m in owned if m.get('role') == 'primary'), None)
            if not primary:
                raise RootServiceError('Confirmed Project has no primary owned component')
            kind, name = primary.split(':')
            component_scope = f'{kind}s/{name}/'
            source_ref = ArtifactSourceRef(forge='adaos-root', repository=original['repository'],
                revision=original['commit'], path_scope=(original['stored_path'] + '/' + component_scope,))
            aggregate_ref = ArtifactSourceRef(forge='adaos-root', repository=original['repository'],
                revision=original['commit'], path_scope=(original['stored_path'] + '/',))
            snapshot = SourceSnapshot.capture(workspace / (kind + 's') / name)
            from adaos.services.artifact_pipeline.source_validation import SourceValidationError, validate_restored_project
            try:
                validation = validate_restored_project(workspace=workspace, project_id=project_id,
                    snapshot_digest=original['snapshot_digest'], state_root=publication.state_root)
            except SourceValidationError as exc:
                from adaos.services.applications.publication_readiness import (
                    PublicationPreconditionFailed, test_plan_failure,
                )
                failure = test_plan_failure(exc)
                if failure is None:
                    raise
                from adaos.services.applications.publication_followup import record_test_qualification_ticket
                try:
                    ticket = record_test_qualification_ticket(Path(self.ctx.paths.state_dir()),
                        project_id=project_id, application_id=project_id, version=definition['version'],
                        operation_id=operation_id, input_digest=original['snapshot_digest'],
                        failure=failure, effects_started=False)
                except (OSError, ValueError, RuntimeError):
                    _log.warning("Could not record Project test Dev Ticket operation=%s", operation_id, exc_info=True)
                    raise exc
                raise RootServiceError(f"{PublicationPreconditionFailed.MESSAGES[failure['code']]} Builder Dev Ticket {ticket}.") from exc
            evidence = {**dict(validation_evidence or {}), 'source_custody': {
                key: original[key] for key in ('repository', 'commit', 'tree', 'snapshot_digest', 'retention_ref', 'operation_id')},
                'source_validation': {
                    'status': validation['status'], 'receipt_digest': validation['receipt_digest'],
                    'source_snapshot_digest': original['snapshot_digest'],
                    'environment_digest': canonical_payload_digest(validation['identity']['environment']),
                    'packages': [row['ref'] for row in validation['packages']]},
                'status': validation_evidence['status']}
            # Qualification observations can change after timeout or a Core
            # update. A retained release's input evidence cannot. Keep fresh
            # checks separate from the first immutable Candidate qualification.
            qualification_path = intent_path.parent / 'candidate-qualification.json'
            with mutation_lock(qualification_path.with_suffix('.lock'), timeout_s=120):
                identity = {'snapshot_digest': original['snapshot_digest'],
                    'requested_evidence_digest': canonical_payload_digest(dict(validation_evidence)),
                    'admission_digest': canonical_payload_digest({
                        key: value for key, value in admission.items()
                        if key not in {'permission_decision', 'idempotency_key'}}),
                    'admission_identity_policy': 'materialization_only_v1'}
                retained = sync._read_json(qualification_path)
                if retained:
                    compatible = retained.get('identity') == identity
                    if not compatible:
                        legacy_identity = {key: value for key, value in identity.items()
                            if key != 'admission_identity_policy'}
                        # Legacy records could only persist JSON decisions. A
                        # current callback is effect authority, never source
                        # qualification identity or serializable evidence.
                        try:
                            legacy_identity['admission_digest'] = canonical_payload_digest(admission)
                            compatible = retained.get('identity') == legacy_identity
                        except (TypeError, ValueError):
                            compatible = False
                    if not compatible:
                        raise RootServiceError('Candidate source operation names another qualification or admission')
                    evidence = retained['evidence']
                else:
                    atomic_write_json(qualification_path, {'identity': identity, 'evidence': evidence})
            prepared = publication.prepare_project_candidate(project_id=project_id, project_dir=project_dir,
                source_workspace_root=workspace, source_ref=source_ref, release_source_ref=aggregate_ref,
                source_tree=snapshot.tree(), change_ids=(change_id,), validation_evidence=evidence,
                release_validation_evidence=(evidence,), **admission)
            cbs = self._admit_project_candidate_cbs(project_id=project_id, source_kind=kind, source_name=name,
                project_manifest=definition, prepared=prepared, publication=publication)
        return {'ok': True, 'lifecycle_phase': 'beta', 'candidate': prepared.candidate.to_dict(),
            'release': prepared.plan.release.to_dict(), 'trial_workspace': str(prepared.trial_workspace),
            'trial_activation': dict(prepared.trial_activation), 'source_checkpoint': original,
            'source_validation': {'receipt_digest': validation['receipt_digest'], 'reused': validation['reused']},
            **({'cbs_admission': cbs} if cbs is not None else {})}

    def prepare_project_candidate(
        self,
        project_id: str,
        *,
        source_kind: Literal["skill", "scenario"],
        source_name: str,
        source_revision: str,
        change_ids: tuple[str, ...],
        validation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from adaos.services.artifact_pipeline.project_trial_source import prepare_checkpointed_trial
        return prepare_checkpointed_trial(self, project_id, source_kind=source_kind,
            source_name=source_name, source_revision=source_revision, change_ids=change_ids,
            validation_evidence=validation_evidence, target_webspace_id=target_webspace_id,
            target_space_kind=target_space_kind, target_zone=target_zone,
            target_subnet_id=target_subnet_id, idempotency_key=idempotency_key,
            permission_decision=permission_decision)

    def _admit_project_candidate_cbs(
        self,
        *,
        project_id: str,
        source_kind: Literal["skill", "scenario"],
        source_name: str,
        project_manifest: Mapping[str, Any] | None = None,
        prepared: Any,
        publication: ArtifactPublicationService,
    ) -> dict[str, Any] | None:
        """Admit an exact Project Trial before it can reach Workspace authority.

        Legacy Projects without a semantic compilation continue through the
        compatibility lifecycle. Once a Project has a compilation, however,
        every immutable release receives its own admission; a previous
        release's evidence must never authorize a new package closure.
        """

        from adaos.services.applications.cbs import ApplicationCBSService
        from adaos.services.applications.cbs_admission import (
            NativeApplicationCBSAdmissionService,
        )
        from adaos.services.builder.cbs import compile_project_cbs
        from adaos.services.builder.workflow import BuilderWorkflowError

        state_dir = Path(self.ctx.paths.state_dir())
        cbs = ApplicationCBSService(state_dir)
        application_ref = f"application:{project_id}"
        compilation = cbs.inspect(application_ref)
        # Candidate preparation without a Project manifest is retained for
        # legacy Builder/component callers. Their earlier compilations were
        # keyed by the physical presentation and remain admissible until the
        # Project is next compiled under the semantic Application identity.
        if compilation is None and not project_manifest:
            legacy_application_ref = f"{source_kind}:{source_name}"
            legacy_compilation = cbs.inspect(legacy_application_ref)
            if legacy_compilation is not None:
                application_ref = legacy_application_ref
                compilation = legacy_compilation
        declarations = [
            str(item or "").strip()
            for item in dict((project_manifest or {}).get("compatibility") or {}).get(
                "required_contracts"
            )
            or []
        ]
        has_explicit_capabilities = any(
            item.startswith("capability:") and "@" in item
            for item in declarations
        )
        should_compile_project = bool(project_manifest) and (
            compilation is None or has_explicit_capabilities
        )
        if should_compile_project:
            try:
                compiled = compile_project_cbs(project_manifest or {})
            except BuilderWorkflowError as exc:
                if source_kind == "skill" and not has_explicit_capabilities:
                    return None
                raise RootServiceError(str(exc)) from exc
            if compilation is None or (
                compilation.get("compilation_digest")
                != compiled.get("compilation_digest")
            ):
                compilation = cbs.register(
                    compiled,
                    expected_previous_digest=(
                        str(compilation.get("compilation_digest"))
                        if compilation is not None
                        else None
                    ),
                )
        if compilation is None:
            return None

        release_digest = str(prepared.plan.release.release_digest)
        admissions = NativeApplicationCBSAdmissionService(state_dir)
        admission = admissions.find_by_project_release(
            release_digest,
            application_ref=application_ref,
        )
        if admission is None:
            admission = admissions.admit(
                application_ref=application_ref,
                compilation=compilation,
                release_plan=prepared.plan,
                package_store=publication.package_store,
                workspace_ref=f"trial:{prepared.candidate.candidate_id}",
                evidence_context={
                    "candidate_id": prepared.candidate.candidate_id,
                    "project_id": project_id,
                    "source": "project.trial",
                },
            )
        receipt = {
            "status": admission["status"],
            "admission_digest": admission["admission_digest"],
            "compilation_digest": admission["compilation_digest"],
            "project_release_digest": admission["project_release_digest"],
            "requirements_total": admission["requirements_total"],
            "requirements_resolved": admission["requirements_resolved"],
            "plan_digests": [item["plan_digest"] for item in admission["plans"]],
        }
        if admission["status"] != "admitted":
            unresolved = ", ".join(
                str(item.get("requirement_ref") or "unknown")
                for item in admission.get("unresolved") or []
            )
            raise RootServiceError(
                "Project Trial CBS production admission is unresolved: "
                + (unresolved or "unknown requirement")
            )
        return receipt

    def prepare_project_candidate_from_primary_checkpoint(
        self,
        project_id: str,
        *,
        change_ids: tuple[str, ...],
        validation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Prepare a Project Trial from its primary component's exact checkpoint."""

        cfg = self._load_config()
        project_path = self._workspace_root(cfg) / "projects" / project_id / "project.yaml"
        try:
            raw = yaml.safe_load(project_path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, UnicodeError, yaml.YAMLError) as exc:
            raise ArtifactNotFoundError(
                f"Project '{project_id}' not found or unreadable at {project_path}"
            ) from exc
        if not isinstance(raw, Mapping):
            raise RootServiceError("Project manifest must contain an object")

        from adaos.sdk.developer.compositions import validate as validate_project

        project = validate_project(raw)
        primary = [
            dict(item)
            for item in project["components"]["owned"]
            if str(item.get("role") or "") == "primary"
        ]
        if len(primary) != 1:
            raise RootServiceError("Project must declare exactly one primary component")
        source_kind, separator, source_name = str(primary[0].get("ref") or "").partition(":")
        if separator != ":" or source_kind not in {"skill", "scenario"} or not source_name:
            raise RootServiceError("Project primary component must be skill:<id> or scenario:<id>")

        publication = self._artifact_publication_service(cfg)
        pushed = publication.load_pushed_source(source_kind, source_name)
        return self.prepare_project_candidate(
            project_id,
            source_kind=source_kind,
            source_name=source_name,
            source_revision=pushed.source_ref.revision,
            change_ids=change_ids,
            validation_evidence=validation_evidence,
            target_webspace_id=target_webspace_id,
            target_space_kind=target_space_kind,
            target_zone=target_zone,
            target_subnet_id=target_subnet_id,
            idempotency_key=idempotency_key,
            permission_decision=permission_decision,
        )

    def reserve_project_release_version(self, project_id: str, *, operation_id: str,
                                        basis_digest: str, baseline: str) -> dict:
        """Core alone reconciles the receiving list and reserves its next patch."""
        from adaos.services.release_versions import ReleaseVersionAllocator
        from adaos.services.source_policy import source_policy
        owner = getattr(self.ctx, 'authority_context', None) or self.ctx
        publication = self._artifact_publication_service(self._load_config())
        branch = str(source_policy(owner.config)['branch'])
        versions = publication.release_cache.release_digests_by_version(project_id)
        releases = [publication.release_cache.get_release(project_id, digest).release
                    for digest in versions.values()]
        state_dir = getattr(self.ctx, 'authority_state_dir', None) or owner.paths.state_dir()
        allocator = ReleaseVersionAllocator(Path(state_dir))
        allocator.reconcile_project_releases(project_id=project_id, source_branch=branch, releases=releases)
        return allocator.reserve(component='project:' + project_id, source_branch=branch,
            operation_id=operation_id, basis_digest=basis_digest, baseline=baseline, known_versions=versions)

    def project_release_versions(self, project_id: str) -> dict[str, str]:
        """Return locally known immutable release identities for a Project."""

        token = str(project_id or "").strip()
        if not token:
            raise RootServiceError("project_id is required")
        cfg = self._load_config()
        publication = self._artifact_publication_service(cfg)
        return publication.release_cache.release_digests_by_version(token)

    def decide_artifact_candidate(
        self,
        candidate_id: str,
        *,
        accepted: bool,
        observations: tuple[Mapping[str, Any], ...] = (),
    ) -> dict[str, Any]:
        from adaos.services.artifact_pipeline.candidate_decisions import LocalCandidateDecisionError, LocalCandidateDecisionService
        from adaos.services.artifact_pipeline.publication import PublicationError
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationError

        service = LocalCandidateDecisionService(state_root=Path(self.ctx.paths.state_dir()) / "artifact_pipeline",
                                                workspace_root=Path(self.ctx.paths.workspace_dir()))
        try:
            candidate = service.decide_candidate(candidate_id, accepted=accepted, observations=observations)
        except (LocalCandidateDecisionError, TrialActivationError) as exc:
            raise PublicationError(str(exc)) from exc
        return {
            "ok": True,
            "lifecycle_phase": "beta" if accepted else "changes_requested",
            "candidate": candidate.to_dict(),
        }

    def get_artifact_candidate(self, candidate_id: str) -> dict[str, Any]:
        from adaos.services.artifact_pipeline.candidates import CandidateStore
        from adaos.services.artifact_pipeline.publication import PublicationError, read_candidate_promotion
        from adaos.services.artifact_pipeline.trial_activation import TrialActivationError, TrialActivationStore

        token = str(candidate_id or "").strip()
        if not token:
            raise PublicationError("candidate_id is required")
        state = Path(self.ctx.paths.state_dir()) / "artifact_pipeline"
        store = CandidateStore(state / "candidates")
        candidate = store.load(token)
        promotion = read_candidate_promotion(state / "promotions" / store.path(token).name, token)
        try:
            activation = TrialActivationStore(state / "trial-activations").load(token)
        except TrialActivationError as exc:
            raise PublicationError(str(exc)) from exc
        promotion_receipts = (
            promotion.get("receipts")
            if isinstance(promotion, Mapping)
            and isinstance(promotion.get("receipts"), Mapping)
            else {}
        )
        if isinstance(promotion_receipts.get("source_registry_published"), Mapping):
            lifecycle_phase = "registry"
        elif isinstance(promotion, Mapping) and promotion.get("status") == "completed":
            lifecycle_phase = "workspace"
        elif candidate.status == "accepted":
            lifecycle_phase = "beta"
        elif candidate.status == "rejected":
            lifecycle_phase = "changes_requested"
        else:
            lifecycle_phase = "beta"
        trial_workspace = trial_workspace_root(
            Path(self.ctx.paths.workspace_dir()), token
        )
        return {
            "ok": True,
            "lifecycle_phase": lifecycle_phase,
            "candidate": candidate.to_dict(),
            "trial_workspace": str(trial_workspace),
            "trial_activation": activation,
            "promotion": dict(promotion) if isinstance(promotion, Mapping) else None,
        }

    def reconcile_artifact_trial_activation(self, candidate_id: str) -> dict[str, Any]:
        cfg = self._load_config()
        activation = self._artifact_publication_service(cfg).reconcile_trial_activation(
            str(candidate_id or "").strip()
        )
        return {"ok": True, "trial_activation": activation}

    def recover_artifact_candidate_activation(
        self,
        candidate_id: str,
        operation_id: str,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        try:
            result = self._artifact_publication_service(cfg).recover_promotion_activation(
                str(candidate_id or "").strip(),
                str(operation_id or "").strip(),
            )
        except Exception as exc:
            if isinstance(exc, RootServiceError):
                raise
            raise RootServiceError(str(exc)) from exc
        return {"ok": True, "recovery": result}

    def prepare_rebased_artifact_candidate(
        self,
        stale_candidate_id: str,
        kind: Literal["skill", "scenario"],
        name: str,
        *,
        validation_evidence: Mapping[str, Any] | None = None,
        target_webspace_id: str = "desktop",
        target_space_kind: str = "development",
        target_zone: str | None = None,
        target_subnet_id: str | None = None,
        idempotency_key: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        plural: Literal["skills", "scenarios"] = "skills" if kind == "skill" else "scenarios"
        source = self._workspace_root(cfg) / plural / name
        if not source.is_dir():
            raise ArtifactNotFoundError(f"{kind.capitalize()} '{name}' not found at {source}")
        self._validate_artifact_preflight(plural, name, source)
        evidence = dict(validation_evidence or {})
        evidence.setdefault("status", "passed")
        evidence.setdefault("validator", f"adaos.{kind}.rebase-preflight")
        prepared = self._artifact_publication_service(cfg).prepare_rebased_candidate(
            stale_candidate_id,
            kind=kind,
            artifact_id=name,
            artifact_dir=source,
            validation_evidence=evidence,
            target_webspace_id=target_webspace_id,
            target_space_kind=target_space_kind,
            target_zone=target_zone,
            target_subnet_id=target_subnet_id,
            idempotency_key=idempotency_key,
            permission_decision=permission_decision,
        )
        return {
            "ok": True,
            "candidate": prepared.candidate.to_dict(),
            "release": prepared.plan.release.to_dict(),
            "trial_workspace": str(prepared.trial_workspace),
            "trial_activation": dict(prepared.trial_activation),
            "replaces_candidate_id": stale_candidate_id,
        }

    def publish_candidate_package(self, candidate_id: str, *, release_digest: str) -> str:
        """Publish an immutable release plan and its packages before Application tests."""
        publication = self._artifact_publication_service(self._load_config(), migrate_legacy_layouts=False)
        return publication.publish_candidate_package(candidate_id, release_digest=release_digest)

    def promote_artifact_candidate(
        self,
        candidate_id: str,
        *,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        from adaos.services.applications.local_release_transition import promote_with_local_data

        if permission_decision is False or (isinstance(permission_decision, Mapping)
                and permission_decision.get("approved") is False):
            raise RootServiceError("Candidate publication was not approved")
        publication = self._artifact_publication_service(self._load_config())
        publication.preflight_candidate_publication(candidate_id)
        from adaos.services.applications.test_acceptance import require_candidate_test_acceptance
        require_candidate_test_acceptance(self.ctx, publication.candidate_store.load(candidate_id))
        publication.prepare_candidate_public_source(candidate_id)
        return promote_with_local_data(self.ctx, candidate_id, lambda: self._promote_artifact_candidate_source(
            candidate_id, permission_decision=permission_decision),
            prepare=lambda: publication.prepare_candidate_promotion(candidate_id))

    def _promote_artifact_candidate_source(
        self,
        candidate_id: str,
        *,
        permission_decision: bool | Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        publication = self._artifact_publication_service(cfg)
        affected_component_keys = publication.candidate_runtime_component_keys(
            candidate_id
        )

        def reload_candidate_runtime(lock: Any) -> dict[str, Any]:
            return self._reload_published_workspace_runtime(
                lock,
                component_keys=affected_component_keys,
            )

        def health_candidate_runtime(lock: Any) -> dict[str, Any]:
            return self._health_published_workspace_runtime(
                lock,
                component_keys=affected_component_keys,
            )

        try:
            promoted = publication.promote(
                candidate_id,
                permission_decision=permission_decision,
                reload_runtime=reload_candidate_runtime,
                health_check=health_candidate_runtime,
            )
        except PublicationStaleError as exc:
            return {
                "ok": False,
                "status": "stale",
                "candidate_id": candidate_id,
                "error": "candidate_base_moved",
                "rebase_plan": exc.plan.to_dict(),
            }
        release = promoted.plan.release
        composition = getattr(release, "composition_lock", None)
        primary_ref = next(
            (
                str(member.ref)
                for member in (getattr(composition, "members", ()) or ())
                if str(getattr(member, "role", "") or "").strip() == "primary"
            ),
            "",
        )
        component = next(
            (
                item
                for item in release.components
                if primary_ref and item.key == primary_ref
            ),
            None,
        ) or next(
            (
                item
                for item in release.components
                if item.artifact_id == promoted.candidate.project_id
            ),
            None,
        )
        if component is None:
            raise RootServiceError(
                "Promoted release has no declared primary component; workspace was not reconciled"
            )
        promotion_operation = publication.load_promotion(candidate_id) or {}
        promotion_receipts = (
            promotion_operation.get("receipts")
            if isinstance(promotion_operation.get("receipts"), Mapping)
            else {}
        )
        activation_receipt = (
            promotion_receipts.get("workspace_activated")
            if isinstance(promotion_receipts.get("workspace_activated"), Mapping)
            else {}
        )
        permission = (
            dict(permission_decision)
            if isinstance(permission_decision, Mapping)
            else {"approved": bool(permission_decision)}
        )
        accepted_trial = next(
            (
                item
                for item in reversed(promoted.candidate.trials)
                if item.status == "accepted"
            ),
            None,
        )
        trial_observations = (
            [dict(item) for item in accepted_trial.observations]
            if accepted_trial is not None
            else []
        )
        actor_id = str(permission.get("actor") or "").strip()
        if not actor_id:
            actor_id = next(
                (
                    str(item.get("actor") or item.get("actor_id") or "").strip()
                    for item in trial_observations
                    if str(item.get("actor") or item.get("actor_id") or "").strip()
                ),
                "builder.user",
            )
        runtime_slot = next(
            (
                item.slot_id
                for item in promoted.activation.workspace_lock.slots
                if item.project_id == promoted.candidate.project_id
            ),
            f"workspace-lock:{promoted.activation.workspace_lock.lock_revision}",
        )
        policy_evidence = [
            {
                "kind": "publication_permission",
                "approved": permission.get("approved") is True,
                "actor": actor_id,
            },
            *trial_observations,
        ]
        apply_evidence = {
            "draft_ref": {
                "draft_id": f"candidate:{promoted.candidate.candidate_id}",
                "revision": promoted.candidate.source_ref.revision,
            },
            "validation_evidence": [
                dict(item) for item in promoted.candidate.validation_evidence
            ],
            "approval": {
                "approval_id": str(
                    permission.get("approval_id")
                    or f"candidate:{promoted.candidate.candidate_id}:approval"
                ),
                "actor_id": actor_id,
                "actor_type": str(permission.get("actor_type") or "user"),
                "approved_at": promoted.candidate.updated_at,
                "policy_evidence": policy_evidence,
            },
            "activation": {
                "operation_id": promoted.activation.operation_id,
                "runtime_slot": runtime_slot,
                "health_receipt": dict(activation_receipt.get("health_receipt") or {}),
                "reload_receipt": dict(activation_receipt.get("reload_receipt") or {}),
                "workspace_lock_digest": promoted.activation.workspace_lock.to_dict()[
                    "lock_digest"
                ],
            },
            "rollback": {
                "mode": "workspace_lock_restore",
                "operation_ref": promoted.activation.operation_id,
            },
        }
        ticket_reconciliation = self._close_promoted_publication_gate_failures(
            promoted=promoted,
            actor=actor_id,
        )
        return {
            "ok": True,
            "lifecycle_phase": "workspace",
            "candidate_id": candidate_id,
            "kind": component.kind,
            "name": component.artifact_id,
            "version": component.version,
            "release": promoted.pointer.release,
            "release_digest": promoted.pointer.release_digest,
            "package_digest": component.digest,
            "source_revision": component.source_ref.revision,
            "workspace_lock": promoted.activation.workspace_lock.to_dict(),
            "subscription": promoted.subscription.to_dict(),
            "commit": None,
            "activation_mode": "package_lock",
            "apply_evidence": apply_evidence,
            "development_ticket_reconciliation": ticket_reconciliation,
        }

    def _close_promoted_publication_gate_failures(
        self,
        *,
        promoted: Any,
        actor: str,
    ) -> dict[str, Any]:
        """Reconcile component publication debt after exact Workspace activation."""

        candidate = promoted.candidate
        release = promoted.plan.release
        accepted_trial = next(
            (item for item in reversed(candidate.trials) if item.status == "accepted"),
            None,
        )
        evidence_refs = [
            {
                "type": "builder_trial",
                "id": candidate.candidate_id,
                "status": "accepted",
                "decision": "accept",
                "approved_by": actor or None,
                "observations": (
                    [dict(item) for item in accepted_trial.observations]
                    if accepted_trial is not None
                    else []
                ),
            },
            {
                "type": "project_release",
                "id": promoted.pointer.release,
                "status": "published",
                "digest": promoted.pointer.release_digest,
            },
            {
                "type": "runtime_activation",
                "id": promoted.activation.operation_id,
                "status": "passed",
            },
        ]
        try:
            from adaos.services.development_tickets import DevelopmentTicketService

            ticket_service = DevelopmentTicketService(
                state_dir=Path(self.ctx.paths.state_dir())
            )
            components: list[dict[str, Any]] = []
            closed_ticket_ids: list[str] = []
            for component in release.components:
                closed = ticket_service.close_publication_gate_failures(
                    component_type=component.kind,
                    component_id=component.artifact_id,
                    actor="artifact_pipeline.promotion",
                    evidence_refs=evidence_refs,
                    resolved_by_version=component.version,
                    resolved_by_overlay=candidate.candidate_id,
                )
                ticket_ids = [
                    str(item.get("ticket_id") or "").strip()
                    for item in closed
                    if str(item.get("ticket_id") or "").strip()
                ]
                closed_ticket_ids.extend(ticket_ids)
                components.append(
                    {
                        "component_ref": component.key,
                        "version": component.version,
                        "closed_ticket_ids": ticket_ids,
                    }
                )
            return {
                "status": "completed",
                "closed_ticket_ids": sorted(set(closed_ticket_ids)),
                "components": components,
                "evidence_refs": evidence_refs,
            }
        except Exception as exc:
            logger.warning(
                "Promoted candidate %s but failed to reconcile publication gate tickets: %s",
                candidate.candidate_id,
                exc,
            )
            return {
                "status": "failed",
                "error": str(exc),
                "evidence_refs": evidence_refs,
            }

    def publish_project_candidate_source(
        self,
        candidate_id: str,
        *,
        remote: str = "origin",
        branch: str | None = None,
        message: str | None = None,
        signoff: bool = False,
        channel: str = "stable",
    ) -> dict[str, Any]:
        """Publish an exact promoted Project source closure to its Git registry."""

        from adaos.services.source_policy import source_policy
        selected_branch = str(source_policy(self.ctx.config)["branch"])
        branch = branch or selected_branch
        if branch != selected_branch:
            raise RootServiceError("Source registry branch does not match SRC_BRANCH policy")

        if channel == "prerelease":
            return self._publish_project_prerelease_catalog(candidate_id, remote=remote,
                branch=branch, message=message, signoff=signoff)
        if channel != "stable":
            raise RootServiceError("unsupported public Application channel")

        from adaos.services.applications.development import publication_stage
        from adaos.domain.application import allows_public_application_release

        token = str(candidate_id or "").strip()
        if not token:
            raise RootServiceError("candidate_id is required")
        remote_name = str(remote or "").strip()
        branch_name = str(branch or "").strip()
        if not remote_name or not branch_name:
            raise RootServiceError("source registry remote and branch are required")

        cfg = self._load_config()
        publication = self._artifact_publication_service(cfg)
        plan = publication.get_candidate_release(token)
        if not allows_public_application_release(plan.release.project_id) or any(
                not allows_public_application_release(package.artifact_id) for package in plan.release.components):
            raise RootServiceError("Root Management releases are private-only")
        source_verification = publication.verify_promoted_workspace_source(token)
        if plan.release.source_branch != branch_name:
            raise RootServiceError("Candidate belongs to another source release list")
        from adaos.services.applications.test_acceptance import export_candidate_test_proof
        test_proof = export_candidate_test_proof(self.ctx, publication.candidate_store.load(token), plan.release)
        publication_stage("verification")
        affected = publication.candidate_runtime_component_keys(token)
        if affected:
            # Publish may resume an older completed Stable whose slot metadata
            # predates package provenance. Reuse terminal promotion convergence
            # for that same release; never create another delivery or Candidate.
            publication.promote(token, permission_decision={"approved": True,
                "reason": "exact published Stable runtime convergence"},
                reload_runtime=lambda lock: self._reload_published_workspace_runtime(lock, component_keys=affected),
                health_check=lambda lock: self._health_published_workspace_runtime(lock, component_keys=affected))
        self._ensure_published_project_cbs(plan=plan, publication=publication,
            candidate_id=token, source_verification=source_verification)
        runtime_workspace = Path(self.ctx.paths.workspace_dir()).resolve()
        if not (runtime_workspace / ".git").exists():
            raise RootServiceError(
                "Workspace registry is not a Git checkout; run `adaos skill sync` first"
            )
        from adaos.services.artifact_pipeline.registry_checkout import prepare_registry_checkout
        workspace = prepare_registry_checkout(self.ctx, publication, token, remote=remote_name, branch=branch_name)

        # The runtime registry is a sparse checkout.  Hydrate the complete
        # semantic subtree before reading and extending its indexes; otherwise
        # a publisher that does not currently materialize ``semantic/`` sees an
        # empty catalog and replaces the index while leaving older immutable
        # release records orphaned in Git.
        self.ctx.git.sparse_add(str(workspace), "semantic")
        semantic_projection = self._semantic_registry_projection()
        semantic_projection.registry_root = workspace
        semantic_publication = semantic_projection.prepare_release(
            plan,
            package_store=publication.package_store,
        )
        # Qualify portable discovery before a Git push can advertise a release
        # whose resolved install distribution cannot be sealed.
        from adaos.services.capability_binding_state.default_distribution import validate_default_distribution_query
        from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
        admissions = NativeApplicationCBSAdmissionService(Path(self.ctx.paths.state_dir()))
        distribution_admission = admissions.find_by_project_release(str(plan.release.release_digest),
            application_ref=f'application:{plan.release.project_id}')
        distribution_admission = distribution_admission or admissions.find_by_project_release(str(plan.release.release_digest))
        if not distribution_admission:
            raise RootServiceError('Exact public release has no admitted EnvironmentProfile')
        validate_default_distribution_query(projection=semantic_projection, project_id=plan.release.project_id,
            project_release_digest=str(plan.release.release_digest),
            registry_revision=self.ctx.git.current_commit(str(workspace)),
            environment_profile=distribution_admission['environment_profile'])
        public_application = self._public_application_for_candidate(
            token,
            project_id=plan.release.project_id,
            release_digest=str(plan.release.release_digest),
            project_release=plan.release,
        )
        application_catalog_publication = None
        if public_application is not None:
            application_catalog_publication = (
                semantic_projection.prepare_public_application(
                    public_application[0], public_application[1]
                )
            )

        from adaos.services.workspace_catalog_validation import validate as validate_catalog, retain_test_proof
        proof_path = retain_test_proof(workspace, test_proof)
        catalog_check = validate_catalog(workspace, synchronize_published=True, retire_unavailable=True, base_ref='HEAD')
        if not catalog_check["ok"]:
            raise RootServiceError("Published registry catalog is inconsistent: " + str(catalog_check["errors"][:8]))
        paths = [f"projects/{plan.release.project_id}"]
        for package in plan.release.components:
            plural = "skills" if package.kind == "skill" else "scenarios"
            paths.append(f"{plural}/{package.artifact_id}")
        paths.append("registry.json")
        paths.append(proof_path)
        paths.extend(semantic_publication.get("paths") or ("semantic",))
        if application_catalog_publication is not None:
            paths.extend(
                application_catalog_publication.get("paths")
                or ("semantic/catalog",)
            )
        bounded_paths = tuple(dict.fromkeys(paths))
        changed = sorted(
            {
                item
                for path in bounded_paths
                for item in self.ctx.git.changed_files(str(workspace), subpath=path)
            }
        )
        denied = check_no_denied(changed)
        if denied:
            raise PermissionError(
                "source registry publication denied for sensitive files: "
                + ", ".join(denied)
            )

        load_promotion = getattr(publication, "load_promotion", None)
        promotion_operation = (
            load_promotion(token) if callable(load_promotion) else None
        )
        existing_source_receipt = None
        if isinstance(promotion_operation, Mapping):
            receipts = promotion_operation.get("receipts")
            if isinstance(receipts, Mapping) and isinstance(
                receipts.get("source_registry_published"), Mapping
            ):
                existing_source_receipt = dict(
                    receipts["source_registry_published"]
                )
        if existing_source_receipt is not None:
            existing_remote = str(
                existing_source_receipt.get("repository") or ""
            ).strip()
            same_remote = existing_remote == remote_name
            if not same_remote:
                resolve_remote_url = getattr(self.ctx.git, "remote_url", None)
                if callable(resolve_remote_url):
                    try:
                        same_remote = (
                            str(
                                resolve_remote_url(
                                    str(runtime_workspace), existing_remote
                                )
                            ).strip()
                            == str(
                                resolve_remote_url(str(runtime_workspace), remote_name)
                            ).strip()
                        )
                    except Exception:
                        same_remote = False
            if (
                not same_remote
                or existing_source_receipt.get("branch") != branch_name
            ):
                raise RootServiceError(
                    "existing source registry publication uses another remote or branch"
                )
            non_projection_changes = [
                item
                for item in changed
                if not str(item).replace("\\", "/").startswith(
                    "semantic/catalog/"
                ) and str(item).replace('\\','/') != proof_path
            ]
            if non_projection_changes:
                raise RootServiceError(
                    "published source is immutable; only a missing public Application "
                    "catalog projection may be backfilled"
                )

        commit_message = sanitize_message(
            message
            or f"publish(project): {plan.release.project_id} v{plan.release.version}"
        )
        commit = self.ctx.git.commit_subpath(
            str(workspace),
            subpath=bounded_paths,
            message=commit_message,
            author_name=self.ctx.settings.git_author_name,
            author_email=self.ctx.settings.git_author_email,
            signoff=signoff,
        )
        # The runtime Workspace is also a sparse checkout of the source registry.
        # A component activated from an immutable package can therefore exist on
        # disk while its path is still marked skip-worktree.  The pull performed
        # by GitClient.push would then prune the live component immediately after
        # publication.  Add the exact bounded publication closure after it has
        # been committed (so Git cannot replace accepted bytes with an older
        # index entry) and before the exact commit is published.
        for path in bounded_paths:
            if path == "semantic":
                continue
            self.ctx.git.sparse_add(str(workspace), path)
        commit = self.ctx.git.current_commit(str(workspace))
        default_distribution = None
        if application_catalog_publication is not None:
            # Keep the distribution's source anchored even if the branch push
            # loses a race. The public catalog appears after its bundle is ready.
            self.ctx.git.publish_commit(str(workspace), remote="origin", commit=commit,
                ref=f"refs/tags/catalog-snapshots/{commit}")
            default_distribution = self._publish_default_resolved_distribution(
                plan=plan, registry_revision=commit, semantic_projection=semantic_projection,
                package_store=publication.package_store,
            )
        publication_stage("publishing")
        self.ctx.git.publish_commit(str(workspace), remote="origin", commit=commit,
            ref=f"refs/heads/{branch_name}")
        publication_stage("confirming")
        post_push_verification = publication.verify_promoted_workspace_source(token, workspace_root=workspace)
        publication.verify_promoted_workspace_source(token)
        if commit == "nothing-to-commit":
            commit = self.ctx.git.current_commit(str(workspace))
        else:
            commit = self.ctx.git.current_commit(str(workspace)) or commit
        receipt = existing_source_receipt or publication.record_source_registry_publication(
            token,
            repository=remote_name,
            branch=branch_name,
            commit=commit,
            paths=bounded_paths,
        )
        if application_catalog_publication is not None:
            application_catalog_publication = {
                **application_catalog_publication,
                "registry_commit": commit,
            }
        if default_distribution is None:
            default_distribution = self._publish_default_resolved_distribution(
                plan=plan, registry_revision=commit, semantic_projection=semantic_projection,
                package_store=publication.package_store,
            )
        return {
            "ok": True,
            "status": "published",
            "lifecycle_phase": "registry",
            "candidate_id": token,
            "project_id": plan.release.project_id,
            "version": plan.release.version,
            "release_digest": plan.release.release_digest,
            "verification": post_push_verification,
            "changed_files": changed,
            "semantic_publication": semantic_publication,
            "application_catalog_publication": application_catalog_publication,
            "registry_projection_commit": commit,
            "default_distribution": default_distribution,
            "publication": receipt,
        }

    def _publish_project_prerelease_catalog(self, candidate_id: str, *, remote: str,
                                          branch: str, message: str | None, signoff: bool) -> dict[str, Any]:
        """Publish an accepted Beta through the shared catalog, retaining Stable sources."""
        from adaos.domain.application import allows_public_application_release
        from adaos.services.applications.trial_runtime import NativeTrialRuntime
        from adaos.services.artifact_pipeline.registry_checkout import registry_metadata_checkout
        from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
        from adaos.services.capability_binding_state.default_distribution import validate_default_distribution_query

        token = str(candidate_id or "").strip()
        if not token or not str(remote or "").strip() or not str(branch or "").strip():
            raise RootServiceError("candidate, registry remote and branch are required")
        publication = self._artifact_publication_service(self._load_config())
        plan = publication.get_candidate_release(token)
        if not allows_public_application_release(plan.release.project_id) or any(
                not allows_public_application_release(package.artifact_id) for package in plan.release.components):
            raise RootServiceError("Root Management releases are private-only")
        if plan.release.source_branch != branch:
            raise RootServiceError("prerelease source branch differs from registry destination")
        candidate = publication.candidate_store.load(token)
        if candidate.status != "accepted" or candidate.release_digest != plan.release.release_digest:
            raise RootServiceError("prerelease catalog requires the exact accepted Candidate")
        runtime = NativeTrialRuntime._resolve_immutable(self.ctx, token, str(plan.release.release_digest))
        for package in runtime.packages:
            runtime.verified_source(package)
        public = self._public_application_for_candidate(token, project_id=plan.release.project_id,
            release_digest=str(plan.release.release_digest), project_release=plan.release, channel="prerelease",
            require_current_channel=False)
        if public is None:
            raise RootServiceError("prerelease registry publication requires a public Application")
        admission = NativeApplicationCBSAdmissionService(Path(self.ctx.paths.state_dir())).find_by_project_release(
            str(plan.release.release_digest), application_ref="application:" + public[0].application_id)
        if not admission or admission.get("status") != "admitted":
            raise RootServiceError("Exact public prerelease has no admitted EnvironmentProfile")
        from adaos.services.applications.test_acceptance import export_candidate_test_proof
        test_proof = export_candidate_test_proof(self.ctx, candidate, plan.release)
        with registry_metadata_checkout(self.ctx, publication, token, remote=remote, branch=branch) as workspace:
            projection = self._semantic_registry_projection()
            projection.registry_root = workspace
            semantic = projection.prepare_release(plan, package_store=publication.package_store)
            validate_default_distribution_query(projection=projection, project_id=plan.release.project_id,
                project_release_digest=str(plan.release.release_digest),
                registry_revision=self.ctx.git.current_commit(str(workspace)),
                environment_profile=admission["environment_profile"])
            catalog = projection.prepare_public_application(public[0], public[1], channel="prerelease")
            from adaos.services.workspace_catalog_validation import validate as validate_catalog, retain_test_proof
            proof_path = retain_test_proof(workspace, test_proof)
            if not validate_catalog(workspace, base_ref='HEAD')["ok"]:
                raise RootServiceError("Published registry catalog is inconsistent")
            paths = tuple(dict.fromkeys([proof_path, *(semantic.get("paths") or ("semantic",)),
                *(catalog.get("paths") or ("semantic/catalog",))]))
            changed = sorted({item for path in paths
                for item in self.ctx.git.changed_files(str(workspace), subpath=path)})
            if any(not item.replace("\\", "/").startswith("semantic/") for item in changed):
                raise RootServiceError("prerelease metadata publication cannot replace canonical sources")
            denied = check_no_denied(changed)
            if denied:
                raise PermissionError("prerelease registry metadata contains sensitive files")
            self.ctx.git.commit_subpath(str(workspace), subpath=paths,
                message=sanitize_message(message or f"publish(beta): {plan.release.project_id} v{plan.release.version}"),
                author_name=self.ctx.settings.git_author_name, author_email=self.ctx.settings.git_author_email,
                signoff=signoff)
            commit = self.ctx.git.current_commit(str(workspace))
            snapshot_ref = f"refs/tags/catalog-snapshots/{commit}"
            # The immutable install descriptor may outlive a failed main push.
            # Retain its exact Git source before sealing that descriptor.
            self.ctx.git.publish_commit(str(workspace), remote="origin", commit=commit, ref=snapshot_ref)
            distribution = self._publish_default_resolved_distribution(plan=plan, registry_revision=commit,
                semantic_projection=projection, package_store=publication.package_store)
            self.ctx.git.publish_commit(str(workspace), remote="origin", commit=commit, ref=f"refs/heads/{branch}")
            return {"ok": True, "status": "published", "candidate_id": token,
                "project_id": plan.release.project_id, "version": plan.release.version,
                "release_digest": plan.release.release_digest,
                "semantic_publication": semantic, "application_catalog_publication": {**catalog, "registry_commit": commit},
                "default_distribution": distribution,
                "publication": {"candidate_id": token, "release_digest": plan.release.release_digest,
                    "repository": remote, "branch": branch, "commit": commit,
                    "catalog_snapshot_ref": snapshot_ref, "paths": list(paths)}}

    def _ensure_published_project_cbs(self, *, plan, publication, candidate_id: str,
                                      source_verification: Mapping[str, Any]) -> dict[str, Any]:
        """Backfill legacy admission from the already verified accepted source.

        This uses the normal compiler and resolver over the exact immutable
        closure. It neither consults DEV nor changes selected runtime bindings.
        Historical compilation must not replace a newer authoring pointer.
        """
        from adaos.services.applications.cbs import ApplicationCBSService
        from adaos.services.applications.cbs_admission import NativeApplicationCBSAdmissionService
        from adaos.services.builder.cbs import compile_project_cbs

        state = Path(self.ctx.paths.state_dir())
        admissions = NativeApplicationCBSAdmissionService(state)
        release = plan.release
        application_ref = f"application:{release.project_id}"
        admission = admissions.find_by_project_release(str(release.release_digest), application_ref=application_ref)
        if admission is None:
            admission = admissions.find_by_project_release(str(release.release_digest))
        if admission is None:
            path = Path(self.ctx.paths.workspace_dir()) / "projects" / release.project_id / "project.yaml"
            raw = path.read_bytes()
            if (source_verification.get("candidate_id") != candidate_id
                    or source_verification.get("release_digest") != release.release_digest
                    or source_verification.get("status") != "passed"
                    or hashlib.sha256(raw).hexdigest() != source_verification.get("project_manifest_sha256")):
                raise RootServiceError("Exact accepted Project source changed before CBS admission")
            project = yaml.safe_load(raw)
            if (not isinstance(project, Mapping) or project.get("id") != release.project_id
                    or str(project.get("version")) != release.version):
                raise RootServiceError("Accepted Project source does not match the published release")
            cbs = ApplicationCBSService(state)
            compilation = cbs.register(compile_project_cbs(project), make_current=False)
            admission = admissions.admit(application_ref=application_ref, compilation=compilation,
                release_plan=plan, package_store=publication.package_store,
                workspace_ref=f"trial:{candidate_id}", evidence_context={
                    "candidate_id": candidate_id, "source": "project.registry_publication"})
        if admission.get("status") != "admitted":
            raise RootServiceError("Exact published Project CBS requirements remain unresolved")
        return admission

    def _publish_default_resolved_distribution(
        self,
        *,
        plan: Any,
        registry_revision: str,
        semantic_projection: Any,
        package_store: Any,
    ) -> dict[str, Any]:
        """Seal and publish the default portable closure after registry commit."""

        from adaos.services.applications.cbs_admission import (
            NativeApplicationCBSAdmissionService,
        )
        from adaos.services.applications.runtime import (
            resolve_application_distribution_service,
        )
        from adaos.services.capability_binding_state.default_distribution import (
            build_default_distribution_query,
            default_distribution_descriptor,
        )
        from adaos.services.capability_binding_state.registry_distribution import (
            ThinSemanticDistributionResolver,
        )
        from adaos.services.capability_binding_state.resolved_bundle import (
            ResolvedSemanticBundleExporter,
        )

        project_id = str(plan.release.project_id)
        release_digest = str(plan.release.release_digest)
        remote = self.artifact_release_repository(role="hub")
        # The default bundle is immutable for one exact ProjectRelease.  A
        # later idempotent publication may legitimately backfill a derived
        # catalog projection, but must reuse the already sealed distribution
        # instead of rebuilding it against a newer registry revision.
        try:
            existing_descriptor, _existing_archive = remote.get_default_distribution(
                project_id, release_digest
            )
        except (FileNotFoundError, ArtifactNotFoundError):
            existing_descriptor = None
        except RootHttpError as exc:
            if getattr(exc, "status_code", None) != 404:
                raise
            existing_descriptor = None
        if isinstance(existing_descriptor, Mapping):
            return {**existing_descriptor, "reused": True}
        admission = NativeApplicationCBSAdmissionService(
            Path(self.ctx.paths.state_dir()).resolve()
        ).find_by_project_release(
            release_digest,
            application_ref=f"application:{project_id}",
        )
        if admission is None:
            admission = NativeApplicationCBSAdmissionService(
                Path(self.ctx.paths.state_dir()).resolve()
            ).find_by_project_release(release_digest)
        if not isinstance(admission, Mapping) or admission.get("status") != "admitted":
            raise RootServiceError(
                "default distribution requires an admitted exact ProjectRelease"
            )
        environment_profile = admission.get("environment_profile")
        if not isinstance(environment_profile, Mapping):
            raise RootServiceError(
                "default distribution requires the admitted EnvironmentProfile"
            )
        query = build_default_distribution_query(
            projection=semantic_projection,
            project_id=project_id,
            project_release_digest=release_digest,
            registry_revision=registry_revision,
            environment_profile=environment_profile,
        )
        distribution = resolve_application_distribution_service(self.ctx)
        exporter = ResolvedSemanticBundleExporter(
            ThinSemanticDistributionResolver(
                projection=semantic_projection,
                package_store=package_store,
                remote=remote,
                provenance=distribution.admission,
            )
        )
        exported = exporter.export(
            project_id=project_id,
            project_release_digest=release_digest,
            query=query,
            registry_revision=registry_revision,
        )
        descriptor = default_distribution_descriptor(
            exported=exported,
            registry_revision=registry_revision,
        )
        remote.put_default_distribution(
            project_id=project_id,
            release_digest=release_digest,
            archive=exported.archive_bytes,
            descriptor=descriptor,
        )
        return descriptor

    def check_artifact_subscription(self, project_id: str) -> dict[str, Any]:
        cfg = self._load_config()
        notice = self._artifact_publication_service(cfg).check_subscription(project_id)
        return {"ok": True, **notice.to_dict()}

    def plan_artifact_registry_reconciliation(
        self,
        kind: Literal["skill", "scenario"],
        project_id: str,
        *,
        channel: str = "stable",
    ) -> dict[str, Any]:
        cfg = self._load_config()
        plan = self._artifact_publication_service(cfg).plan_registry_reconciliation(
            project_id,
            kind=kind,
            channel=channel,
        )
        return {"ok": True, **plan.to_dict()}

    def apply_artifact_registry_reconciliation(
        self,
        kind: Literal["skill", "scenario"],
        project_id: str,
        *,
        reviewed_plan_digest: str,
        channel: str = "stable",
    ) -> dict[str, Any]:
        cfg = self._load_config()
        result = self._artifact_publication_service(cfg).apply_registry_reconciliation(
            project_id,
            kind=kind,
            channel=channel,
            reviewed_plan_digest=reviewed_plan_digest,
        )
        return {"ok": True, **result}

    def plan_artifact_remote_registry_recovery(
        self,
        kind: Literal["skill", "scenario"],
        project_id: str,
        *,
        channel: str = "stable",
    ) -> dict[str, Any]:
        cfg = self._load_config()
        plan = self._artifact_publication_service(cfg).plan_remote_registry_recovery(
            project_id,
            kind=kind,
            channel=channel,
        )
        return {"ok": True, **plan.to_dict()}

    def revalidate_artifact_remote_registry_recovery(
        self,
        kind: Literal["skill", "scenario"],
        project_id: str,
        *,
        channel: str = "stable",
    ) -> dict[str, Any]:
        cfg = self._load_config()
        result = self._artifact_publication_service(
            cfg
        ).revalidate_remote_registry_recovery(
            project_id,
            kind=kind,
            channel=channel,
        )
        return {"ok": True, **result}

    def apply_artifact_remote_registry_recovery(
        self,
        kind: Literal["skill", "scenario"],
        project_id: str,
        *,
        reviewed_plan_digest: str,
        channel: str = "stable",
    ) -> dict[str, Any]:
        cfg = self._load_config()
        result = self._artifact_publication_service(cfg).apply_remote_registry_recovery(
            project_id,
            kind=kind,
            channel=channel,
            reviewed_plan_digest=reviewed_plan_digest,
        )
        return {"ok": True, **result}

    def plan_artifact_subscription_update(self, project_id: str) -> dict[str, Any]:
        cfg = self._load_config()
        plan = self._artifact_publication_service(cfg).plan_subscription_update(project_id)
        return {"ok": True, **plan.to_dict()}

    def inspect_artifact_subscription_update(self, project_id: str) -> dict[str, Any]:
        cfg = self._load_config()
        publication = self._artifact_publication_service(cfg)
        notice = publication.check_subscription(project_id)
        payload: dict[str, Any] = {"ok": True, **notice.to_dict(), "update_plan": None}
        if notice.available:
            payload["update_plan"] = publication.plan_subscription_update(
                project_id,
                notice=notice,
            ).to_dict()
        return payload

    def activate_artifact_subscription(
        self,
        project_id: str,
        *,
        idempotency_key: str | None = None,
        expected_plan_digest: str | None = None,
        permission_decision: bool | Mapping[str, Any] | None = None,
        reload_runtime=None,
        health_check=None,
        reload_policy: Mapping[str, Any] | None = None,
        health_policy: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        cfg = self._load_config()
        updated = self._artifact_publication_service(cfg).activate_subscription_update(
            project_id,
            idempotency_key=idempotency_key,
            expected_plan_digest=expected_plan_digest,
            permission_decision=permission_decision,
            reload_runtime=reload_runtime,
            health_check=health_check,
            reload_policy=reload_policy,
            health_policy=health_policy,
        )
        return {
            "ok": True,
            "project_id": project_id,
            "release": updated.pointer.release,
            "release_digest": updated.pointer.release_digest,
            "workspace_lock": updated.activation.workspace_lock.to_dict(),
            "subscription": updated.subscription.to_dict(),
            "activation_mode": "package_lock",
            "activation_operation_id": updated.activation.operation_id,
            "activation_status": updated.activation.status,
            "idempotent_replay": updated.activation.idempotent_replay,
        }

    def _prepare_workspace(self, cfg: NodeConfig, *, owner: str) -> Path:
        workspace_root = self._workspace_root(cfg)
        workspace_root.mkdir(parents=True, exist_ok=True)
        for sub in ("skills", "scenarios", "uploads"):
            _ensure_keep_file(workspace_root / sub)
        cfg.dev_settings.workspace = _config_path_value(workspace_root)
        return workspace_root

    def _activate_workspace(self, cfg: NodeConfig, owner_id: str) -> Path:
        return self._prepare_workspace(cfg, owner=owner_id)

    def _owner_workspace(self, cfg: NodeConfig) -> tuple[str, Path]:
        owner = cfg.owner_id or "pending_owner"
        path = self._prepare_workspace(cfg, owner=owner)
        self._save_config(cfg)
        return owner, path

    def _create_artifact(
        self,
        kind: Literal["skills", "scenarios"],
        name: str,
        *,
        template: str | None,
    ) -> ArtifactCreateResult:
        from adaos.services.development_source_admission import source_write_admission, assert_component_unambiguous
        cfg = self._load_config()
        owner, workspace = self._owner_workspace(cfg)
        with source_write_admission(workspace / 'projects'):
            assert_component_unambiguous(workspace / 'projects', f'{kind.rstrip("s")}:{name}')
            return self._create_artifact_under_admission(kind, name, template=template, cfg=cfg, owner=owner, workspace=workspace)

    def _create_artifact_under_admission(
        self, kind: Literal['skills', 'scenarios'], name: str, *, template: str | None,
        cfg: NodeConfig, owner: str, workspace: Path,
    ) -> ArtifactCreateResult:
        assert_safe_name(name)
        target = workspace / kind / name

        template_path, prototype_value = self._resolve_template(kind, template)
        _copy_template(template_path, target)
        if kind == "skills":
            _rewrite_skill_template_identity(target, name)
        else:
            _rewrite_scenario_template_identity(target, name)
        manifest_meta = self._update_manifest(
            kind,
            target,
            name,
            prototype_value,
            # A template version is the initial version of a newly-created
            # artifact. Creation is not a new revision of the template and
            # must not consume a semantic-version bump before the first
            # checkpoint or publication.
            version_bump_index=None,
            set_prototype=True,
        )
        if kind == "scenarios":
            _sync_scenario_content_metadata(target, name, manifest_meta)

        try:
            cfg = self._load_config()
            node_id = cfg.node_settings.id or cfg.node_id
            upsert_workspace_registry_entry(
                workspace,
                kind,
                target,
                version=(manifest_meta or {}).get("version"),
                updated_at=(manifest_meta or {}).get("updated_at"),
                extra={
                    "publisher": {
                        "owner_id": owner,
                        "node_id": node_id,
                    }
                },
            )
        except Exception as exc:
            shutil.rmtree(target, ignore_errors=True)
            raise RootServiceError(
                f"Failed to register newly created {kind[:-1]} '{name}' in DEV registry"
            ) from exc

        return ArtifactCreateResult(
            kind=kind.rstrip("s"),
            name=name,
            owner_id=owner,
            path=target,
            version=(manifest_meta or {}).get("version"),
            updated_at=(manifest_meta or {}).get("updated_at"),
        )

    def _list_artifacts(self, cfg: NodeConfig, kind: Literal["skills", "scenarios"]) -> list[ArtifactListItem]:
        owner = cfg.owner_id or "pending_owner"
        workspace = self._prepare_workspace(cfg, owner=owner)
        artifacts_dir = workspace / kind
        items: list[ArtifactListItem] = []
        if artifacts_dir.exists():
            for entry in artifacts_dir.iterdir():
                if not entry.is_dir() or entry.name.startswith("."):
                    continue
                name, version, updated_at = self._artifact_manifest_info(entry, kind)
                items.append(
                    ArtifactListItem(
                        name=name,
                        path=entry,
                        version=version,
                        updated_at=updated_at,
                    )
                )
        items.sort(key=lambda item: (_parse_timestamp(item.updated_at), item.name.lower()), reverse=True)
        return items

    def _delete_artifact(
        self,
        cfg: NodeConfig,
        kind: Literal["skills", "scenarios"],
        name: str,
    ) -> ArtifactDeleteResult:
        owner = cfg.owner_id or "pending_owner"
        workspace = self._prepare_workspace(cfg, owner=owner)
        target = workspace / kind / name
        if not target.exists() or not target.is_dir():
            raise ArtifactNotFoundError(f"{kind[:-1].capitalize()} '{name}' not found at {target}")

        manifest_name, version, updated_at = self._artifact_manifest_info(target, kind)
        shutil.rmtree(target)

        result = ArtifactDeleteResult(
            kind=kind.rstrip("s"),
            name=manifest_name,
            owner_id=owner,
            path=target,
            version=version,
            updated_at=updated_at,
        )
        self._save_config(cfg)
        return result

    def _delete_registry_remote(
        self,
        kind: Literal["skills", "scenarios"],
        name: str,
        *,
        version: str | None,
        all_versions: bool,
        force: bool,
    ) -> dict | None:
        cfg = self._load_config()
        owner_id = cfg.owner_id
        if not owner_id:
            raise RootServiceError("Owner is not configured; run 'adaos dev root login' first")
        cert_path, key_path, verify = self._mtls_material_for_role(cfg, "hub")
        client = self._client(cfg)
        try:
            if kind == "skills":
                resp = client.delete_skill_registry(
                    name=name,
                    version=version,
                    all_versions=all_versions,
                    force=force,
                    verify=verify,
                    cert=(cert_path, key_path),
                )
            else:
                resp = client.delete_scenario_registry(
                    name=name,
                    version=version,
                    all_versions=all_versions,
                    force=force,
                    verify=verify,
                    cert=(cert_path, key_path),
                )
        except RootHttpError as exc:
            # 404 вЂ” Р°СЂС‚РµС„Р°РєС‚ РЅРµ РїСѓР±Р»РёРєРѕРІР°Р»СЃСЏ РІ registry: СЌС‚Рѕ РЅРµ РѕС€РёР±РєР° РґР»СЏ delete
            if getattr(exc, "status_code", None) == 404:
                return None
            # 409 вЂ” РёСЃРїРѕР»СЊР·СѓРµС‚СЃСЏ: РїРѕРґСЃРєР°Р¶Рё СЋР·РµСЂСѓ РїСЂРѕ --force (РїРѕРєР° РЅРµ СЂРµР°Р»РёР·СѓРµРј)
            if getattr(exc, "status_code", None) == 409:
                raise RootServiceError(f"Cannot delete {kind[:-1]} '{name}' from registry: artifact is in use") from exc
            raise
        except Exception as exc:
            raise RootServiceError(f"Failed to delete {kind[:-1]} '{name}' from registry on root") from exc
        return resp or {}

    def _delete_draft_remote(
        self,
        kind: Literal["skills", "scenarios"],
        name: str,
        *,
        node_id: str | None,
        all_nodes: bool,
    ) -> dict | None:
        cfg = self._load_config()
        if not cfg.owner_id:
            raise RootServiceError("Owner is not configured; run 'adaos dev root login' first")
        cert_path, key_path, verify = self._mtls_material_for_role(cfg, "hub")
        client = self._client(cfg)
        try:
            if kind == "skills":
                resp = client.delete_skill_draft(
                    name=name,
                    node_id=node_id,
                    all_nodes=all_nodes,
                    verify=verify,
                    cert=(cert_path, key_path),
                )
            else:
                resp = client.delete_scenario_draft(
                    name=name,
                    node_id=node_id,
                    all_nodes=all_nodes,
                    verify=verify,
                    cert=(cert_path, key_path),
                )
        except RootHttpError as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise
        except Exception as exc:
            raise RootServiceError(f"Failed to delete {kind[:-1]} draft '{name}' on root") from exc
        return resp or {}

    def _manifest_payload(
        self,
        directory: Path,
        kind: Literal["skills", "scenarios"],
    ) -> tuple[Path, dict[str, Any]] | None:
        for candidate in self._manifest_candidates(kind):
            manifest_path = directory / candidate
            if not manifest_path.exists():
                continue
            data = _load_manifest(manifest_path)
            return manifest_path, data
        return None

    def _manifest_warnings(
        self,
        source: dict[str, Any] | None,
        target: dict[str, Any] | None,
    ) -> list[str]:
        if not source or not target:
            return []
        ignore = {"version", "updated_at"}
        keys = sorted(set(source.keys()) | set(target.keys()))
        warnings: list[str] = []
        for key in keys:
            if key in ignore:
                continue
            if key not in source:
                warnings.append(f"Registry metadata contains '{key}' absent in dev copy")
                continue
            if key not in target:
                warnings.append(f"Dev metadata contains new field '{key}' not present in registry")
                continue
            if source[key] != target[key]:
                warnings.append(f"Field '{key}' differs between dev and registry metadata")
        return warnings

    def _workspace_templates_dir(self, kind: Literal["skills", "scenarios"]) -> Path:
        if kind == "scenarios":
            return self.ctx.paths.scenarios_workspace_dir()
        return self.ctx.paths.skills_workspace_dir()

    def _builtin_templates_dir(self, kind: Literal["skills", "scenarios"]) -> Path:
        if kind == "scenarios":
            return self.ctx.paths.scenario_templates_dir()
        return self.ctx.paths.skill_templates_dir()

    def _default_template_name(self, kind: Literal["skills", "scenarios"]) -> str:
        return "scenario_default" if kind == "scenarios" else "skill_default"

    def _collect_templates(self, directory: Path) -> list[str]:
        if not directory.exists():
            return []
        return sorted(entry.name for entry in directory.iterdir() if entry.is_dir())

    def _resolve_template(
        self,
        kind: Literal["skills", "scenarios"],
        template: str | None,
    ) -> tuple[Path, str]:
        workspace_dir = self._workspace_templates_dir(kind)
        builtin_dir = self._builtin_templates_dir(kind)
        default_name = self._default_template_name(kind)

        if isinstance(template, str):
            template = template.strip() or None
        if isinstance(template, str) and template.lower() == "default":
            template = None

        template_name = template or default_name

        search_candidates: list[Path] = []
        if template:
            search_candidates.extend(
                [
                    workspace_dir / template_name,
                    builtin_dir / template_name,
                ]
            )
        else:
            search_candidates.append(builtin_dir / template_name)

        for candidate in search_candidates:
            if candidate.exists():
                prototype_value = template if template else "default"
                return candidate, prototype_value

        if kind == "scenarios" and template == "empty" and (builtin_dir / default_name).is_dir():
            # Published Application SDKs request this name for the built-in empty desktop canvas.
            return builtin_dir / default_name, "default"

        available_user = self._collect_templates(workspace_dir)
        available_builtin = self._collect_templates(builtin_dir)

        limit = 20
        lines = [f"Template '{template_name}' not found for {kind[:-1]}."]
        lines.append("Available templates (use --template <name>):")

        remaining = limit
        if available_user:
            lines.append("  Workspace templates:")
            for name in available_user[:remaining]:
                lines.append(f"    - {name}")
            remaining -= min(len(available_user), remaining)
        if available_builtin and remaining > 0:
            lines.append("  Built-in templates:")
            for name in available_builtin[:remaining]:
                lines.append(f"    - {name}")
            remaining -= min(len(available_builtin), remaining)
        if not available_user and not available_builtin:
            lines.append("  (no templates available)")
        elif remaining == 0 and (len(available_user) + len(available_builtin)) > limit:
            lines.append("  вЂ¦")

        lines.append("Specify a template explicitly with --template <name>.")

        raise TemplateResolutionError("\n".join(lines))

    def _update_manifest(
        self,
        kind: Literal["skills", "scenarios"],
        target: Path,
        name: str,
        prototype: str | None,
        *,
        version_bump_index: int | None,
        set_prototype: bool,
        explicit_version: str | None = None,
    ) -> dict[str, str] | None:
        manifest_meta: dict[str, str] | None = None
        for candidate in self._manifest_candidates(kind):
            manifest_path = target / candidate
            if not manifest_path.exists():
                continue
            data = _load_manifest(manifest_path)
            data["name"] = name
            if kind == "scenarios":
                data["id"] = name
            if set_prototype and prototype is not None:
                data["prototype"] = prototype

            if manifest_meta is None:
                existing_version = data.get("version") if isinstance(data.get("version"), str) else None
                if explicit_version is not None:
                    data["version"] = explicit_version
                elif version_bump_index is not None:
                    data["version"] = bump_version(existing_version, version_bump_index)
                timestamp = _current_timestamp()
                manifest_meta = {
                    "version": data.get("version") if isinstance(data.get("version"), str) else None,
                    "updated_at": timestamp,
                }
            else:
                data["version"] = manifest_meta.get("version")
                timestamp = str(manifest_meta.get("updated_at") or _current_timestamp())
            data["updated_at"] = timestamp

            _write_manifest(manifest_path, data)
            if kind != "scenarios":
                break
        if manifest_meta is not None:
            conversational_manifest = target / "conversational" / "manifest.yaml"
            if conversational_manifest.is_file():
                conversational_data = _load_manifest(conversational_manifest)
                conversational_data["version"] = manifest_meta.get("version")
                _write_manifest(conversational_manifest, conversational_data)
        return manifest_meta

    def _manifest_candidates(self, kind: Literal["skills", "scenarios"]) -> list[str]:
        if kind == "skills":
            return ["skill.yaml"]
        return ["scenario.yaml"]

    def _artifact_manifest_info(
        self,
        entry: Path,
        kind: Literal["skills", "scenarios"],
    ) -> tuple[str, str | None, str | None]:
        for candidate in self._manifest_candidates(kind):
            manifest_path = entry / candidate
            if not manifest_path.exists():
                continue
            data = _load_manifest(manifest_path)
            name_raw = data.get("name")
            name = name_raw.strip() if isinstance(name_raw, str) and name_raw.strip() else entry.name
            version_raw = data.get("version")
            version = version_raw if isinstance(version_raw, str) and version_raw else None
            updated_raw = data.get("updated_at")
            updated_at = updated_raw if isinstance(updated_raw, str) and updated_raw else None
            return name, version, updated_at
        return entry.name, None, None

    def _mtls_material_for_role(self, cfg: NodeConfig, role: Literal["hub", "node"]) -> tuple[str, str, ssl.SSLContext]:
        ca_path = cfg.ca_cert_path()
        if role == "hub":
            cert_path = cfg.hub_cert_path()
            key_path = cfg.hub_key_path()
            role_name = "hub"
        else:
            cert_path = cfg.node_cert_path()
            key_path = cfg.node_key_path()
            role_name = "node"

        for label, path in (f"{role_name} certificate", cert_path), (f"{role_name} private key", key_path), ("CA certificate", ca_path):
            if not path.exists():
                raise RootServiceError(f"{label} not found at {path}; run 'adaos dev node register' (for node) or '... root init' (for hub) first")

        verify = self._load_verify_context(ca_path)
        return str(cert_path), str(key_path), verify

    def _push_artifact(
        self,
        kind: Literal["skills", "scenarios"],
        name: str,
        *,
        message: str | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> ArtifactPushResult:
        publication = self._artifact_publication_service(self._load_config())
        with mutation_lock(publication.state_root / "checkpoint-intents" / ".writer.lock", timeout_s=120):
            with ExitStack() as stack:
                return self._push_artifact_under_lease(
                    kind, name, message=message, metadata=metadata, source_stack=stack,
                )

    def _push_artifact_under_lease(
        self,
        kind: Literal["skills", "scenarios"],
        name: str,
        *,
        message: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        source_stack: ExitStack,
    ) -> ArtifactPushResult:
        operation_id = f"artifact-checkpoint:{kind.rstrip('s')}:{name}:{uuid4().hex}"
        operation_started = time.perf_counter()
        timings_ms: dict[str, float] = {}

        def timed(phase: str, action: Callable[[], Any]) -> Any:
            phase_started = time.perf_counter()
            status = "completed"
            try:
                return action()
            except Exception:
                status = "failed"
                raise
            finally:
                elapsed_ms = (time.perf_counter() - phase_started) * 1000.0
                timings_ms[phase] = round(timings_ms.get(phase, 0.0) + elapsed_ms, 3)
                _log.info(
                    "artifact checkpoint phase operation_id=%s phase=%s status=%s elapsed_ms=%.3f",
                    operation_id,
                    phase,
                    status,
                    elapsed_ms,
                )

        def timing_snapshot() -> dict[str, float]:
            return {
                **timings_ms,
                "total": round((time.perf_counter() - operation_started) * 1000.0, 3),
            }

        cfg = self._load_config()

        owner_id = cfg.owner_id
        if not owner_id:
            raise RootServiceError("Owner is not configured; run 'adaos dev root login' first")
        _, workspace = self._owner_workspace(cfg)
        source = workspace / kind / name
        from adaos.services.development_source_admission import source_write_admission, assert_component_unambiguous
        with source_write_admission(workspace / 'projects'):
            assert_component_unambiguous(workspace / 'projects', f'{kind.rstrip("s")}:{name}')
        if not source.exists():
            raise RootServiceError(f"{kind[:-1].capitalize()} '{name}' not found at {source}")
        commit_message = _normalize_draft_commit_message(message)
        commit_metadata = _normalize_draft_metadata(metadata)
        change_id = str(commit_metadata.get("change_id") or "").strip()
        publication = self._artifact_publication_service(cfg)
        cert_path, key_path, verify = self._mtls_material_for_role(cfg, "hub")
        client = self._client(cfg)
        checkpoint_source = source
        frozen_snapshot: SourceSnapshot | None = None

        def freeze_archive(archive: bytes) -> SourceSnapshot:
            nonlocal checkpoint_source, frozen_snapshot
            snapshot = SourceSnapshot.from_archive(archive)
            frozen_snapshot = snapshot
            staging = publication.state_root / "checkpoint-intents" / ".staging"
            staging.mkdir(parents=True, exist_ok=True)
            checkpoint_source = Path(source_stack.enter_context(tempfile.TemporaryDirectory(dir=staging)))
            snapshot.materialize(checkpoint_source)
            return snapshot

        def finish_metadata() -> None:
            # Only complete our own metadata reservation if each file still
            # equals the pre-dispatch bytes. Never restore a source directory.
            with source_write_admission(workspace / 'projects'):
                for entry in intent.get("metadata_updates", []):
                    path = source / entry["path"]
                    if not path.resolve().is_relative_to(source.resolve()):
                        raise RootServiceError("Checkpoint metadata escapes DEV source")
                    after = base64.b64decode(entry["after"], validate=True)
                    if frozen_snapshot is None or dict(frozen_snapshot.entries).get(entry["path"]) != after:
                        raise RootServiceError("Checkpoint metadata differs from retained source")
                    current = path.read_bytes() if path.is_file() else None
                    expected = base64.b64decode(entry["before"], validate=True) if entry["before"] is not None else None
                    if current == expected:
                        atomic_write_bytes(path, after)
        node_id = cfg.node_settings.id or cfg.node_id
        intent_path: Path | None = None
        intent_archive_path: Path | None = None
        intent: dict[str, Any] = {}
        if change_id:
            intent_key = hashlib.sha256(change_id.encode("utf-8")).hexdigest()
            intent_root = publication.state_root / "checkpoint-intents" / kind / name
            intent_path = intent_root / f"{intent_key}.json"
            intent_archive_path = intent_root / f"{intent_key}.zip"
            if intent_path.is_file():
                try:
                    loaded_intent = json.loads(intent_path.read_text(encoding="utf-8"))
                except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                    raise RootServiceError("Checkpoint intent journal is unreadable") from exc
                if not isinstance(loaded_intent, dict) or loaded_intent.get("change_id") != change_id:
                    raise RootServiceError("Checkpoint intent journal identity mismatch")
                intent = loaded_intent
        if change_id:
            operation_id = f"artifact-checkpoint:{kind.rstrip('s')}:{name}:{hashlib.sha256(change_id.encode()).hexdigest()[:24]}"

        def write_intent(status: str, **extra: Any) -> None:
            nonlocal intent
            if not change_id or intent_path is None:
                return
            intent = {
                **intent,
                "schema": "adaos.artifact.checkpoint_intent.v1",
                "kind": kind.rstrip("s"),
                "artifact_id": name,
                "change_id": change_id,
                "status": status,
                "updated_at": _current_timestamp(),
                **extra,
            }
            atomic_write_json(intent_path, intent)

        # Older cores classified every exception after dispatch as an unknown
        # outcome. A concrete non-timeout 4xx response proves that Forge
        # rejected the request, so retry may safely rebuild the archive under
        # the current packaging policy without risking a duplicate commit.
        if intent.get("status") == "uncertain":
            rejected_status = _definitive_remote_rejection_status(intent)
            if rejected_status is not None:
                write_intent("rejected", remote_status=rejected_status)
        retained_archive: bytes | None = None
        if intent.get("status") != "rejected" and intent_archive_path is not None and intent_archive_path.is_file():
            retained_archive = intent_archive_path.read_bytes()
            if hashlib.sha256(retained_archive).hexdigest() != str(intent.get("archive_sha256") or ""):
                raise RootServiceError("Retained checkpoint archive differs from its journal")
            freeze_archive(retained_archive)

        def result_from_checkpoint(
            *,
            source_ref: ArtifactSourceRef,
            stored_path: str,
            pushed_source: Any,
            response_metadata: Mapping[str, Any],
            archive_bytes: bytes,
        ) -> ArtifactPushResult:
            _, version, updated_at = self._artifact_manifest_info(checkpoint_source, kind)
            return ArtifactPushResult(
                kind=kind.rstrip("s"),
                name=name,
                stored_path=stored_path,
                sha256=hashlib.sha256(archive_bytes).hexdigest(),
                bytes_uploaded=len(archive_bytes),
                version=version,
                updated_at=updated_at,
                commit=source_ref.revision,
                message=commit_message,
                metadata=_normalize_draft_metadata(response_metadata),
                package_digest=pushed_source.package.digest,
                source_revision=source_ref.revision,
                source_tree=pushed_source.source_tree,
                operation_id=operation_id,
                timings_ms=timing_snapshot(),
            )

        def verified_source_tree(
            response: Mapping[str, Any],
            *,
            revision: str,
        ) -> str:
            tree = str(response.get("tree_sha") or "").strip().lower()
            if not tree:
                verified = client.get_draft_source_tree(
                    kind=kind,
                    name=name,
                    revision=revision,
                    node_id=node_id,
                    verify=verify,
                    cert=(cert_path, key_path),
                )
                tree = str(verified.get("tree_sha") or "").strip().lower()
            if len(tree) not in {40, 64} or any(
                char not in "0123456789abcdef" for char in tree
            ):
                raise RootServiceError("Root did not return a verifiable Forge source tree")
            if frozen_snapshot is not None and frozen_snapshot.tree(tree) != tree:
                raise RootServiceError("Root source tree differs from the frozen checkpoint source")
            return tree

        def draft_receipt_identity(response: Mapping[str, Any]) -> dict[str, Any]:
            metadata = _normalize_draft_metadata(
                response.get("metadata") if isinstance(response.get("metadata"), Mapping) else {}
            )
            return {
                key: value
                for key, value in {
                    "stored_path": str(response.get("stored_path") or "").strip().rstrip("/"),
                    "commit": str(response.get("commit") or "").strip(),
                    "tree_sha": str(response.get("tree_sha") or "").strip().lower(),
                    "sha256": str(response.get("sha256") or "").strip().lower(),
                    "change_id": str(metadata.get("change_id") or "").strip(),
                }.items()
                if value
            }

        def same_draft_receipt(
            current: Mapping[str, Any],
            expected: Mapping[str, Any],
        ) -> bool:
            current_identity = draft_receipt_identity(current)
            expected_identity = {
                str(key): str(value).strip().rstrip("/") if key == "stored_path" else str(value).strip()
                for key, value in expected.items()
                if str(value or "").strip()
            }
            required = {"stored_path", "commit", "sha256"}
            return required.issubset(expected_identity) and all(
                current_identity.get(key) == value
                for key, value in expected_identity.items()
            )

        recorded = None
        if change_id and publication.pushed_source_path(kind.rstrip("s"), name).is_file():
            recorded = publication.load_pushed_source(kind.rstrip("s"), name)
            if change_id in recorded.change_ids:
                try:
                    timed(
                        "local_receipt_verify",
                        lambda: publication.verify_pushed_source_content(
                            recorded, source
                        ),
                    )
                except Exception as exc:
                    raise RootServiceError(
                        f"checkpoint id {change_id} was already used for different content"
                    ) from exc
                archive_bytes = timed("archive_create", lambda: create_zip_bytes(source))
                if retained_archive is not None and frozen_snapshot is not None:
                    from adaos.services.artifact_pipeline.project_source_sync import project_component_source

                    # The current authoring-state policy may differ from
                    # the one used at commit time. Check the actual source
                    # (including tests), but report the original archive and
                    # tree rather than a new archive with an old revision.
                    if (recorded.source_tree and frozen_snapshot.tree(recorded.source_tree) != recorded.source_tree
                            or project_component_source(frozen_snapshot).digest
                            != project_component_source(SourceSnapshot.from_archive(archive_bytes)).digest):
                        raise RootServiceError(
                            f"checkpoint id {change_id} was already used for different content"
                        )
                    archive_bytes = retained_archive
                stored_path = str(recorded.source_ref.path_scope[0]).rstrip("/")
                return result_from_checkpoint(
                    source_ref=recorded.source_ref,
                    stored_path=stored_path,
                    pushed_source=recorded,
                    response_metadata=commit_metadata,
                    archive_bytes=archive_bytes,
                )

        timed(
            "local_validate",
            lambda: self._validate_artifact_preflight(kind, name, checkpoint_source),
        )

        if change_id:
            draft_info: Mapping[str, Any] = {}
            if intent.get("status") == "remote_confirmed" and isinstance(intent.get("receipt"), Mapping):
                draft_info = dict(intent["receipt"])
            try:
                if not draft_info:
                    draft_info = timed(
                        "root_preflight",
                        lambda: client.get_draft_info(
                            kind=kind,
                            name=name,
                            node_id=node_id,
                            verify=verify,
                            cert=(cert_path, key_path),
                        ),
                    )
            except Exception as exc:
                missing = isinstance(exc, FileNotFoundError) or getattr(exc, "status_code", None) == 404
                if not missing:
                    raise CheckpointPreflightUnavailable(unresolved_write=bool(intent), cause=exc) from exc
                draft_info = {}
            draft_metadata = _normalize_draft_metadata(
                draft_info.get("metadata") if isinstance(draft_info.get("metadata"), Mapping) else {}
            )
            if str(draft_metadata.get("change_id") or "").strip() == change_id:
                if intent_archive_path is not None and intent_archive_path.is_file():
                    archive_bytes = intent_archive_path.read_bytes()
                else:
                    archive_bytes = timed(
                        "archive_create", lambda: create_zip_bytes(source)
                    )
                digest = hashlib.sha256(archive_bytes).hexdigest()
                expected_digest = str(draft_info.get("sha256") or "").strip().lower()
                if expected_digest and expected_digest != digest:
                    raise RootServiceError(
                        f"checkpoint id {change_id} was already used for different content"
                    )
                freeze_archive(archive_bytes)
                stored = str(draft_info.get("stored_path") or "").strip()
                commit = str(draft_info.get("commit") or "").strip()
                if not stored or not commit:
                    raise RootServiceError("Root checkpoint receipt is incomplete")
                source_ref = ArtifactSourceRef(
                    forge="adaos-root",
                    repository=str(
                        getattr(cfg.dev_settings, "forge_repo", None)
                        or "inimatic/adaos-registry"
                    ),
                    revision=commit,
                    path_scope=(stored.rstrip("/") + "/",),
                )
                source_tree = timed(
                    "root_verify",
                    lambda: verified_source_tree(draft_info, revision=commit),
                )
                pushed_source = timed(
                    "local_receipt_write",
                    lambda: publication.record_push(
                        kind=kind.rstrip("s"),
                        artifact_id=name,
                        artifact_dir=checkpoint_source,
                        source_ref=source_ref,
                        change_ids=(change_id,),
                        source_tree=source_tree,
                    ),
                )
                write_intent(
                    "completed",
                    archive_sha256=digest,
                    receipt=dict(draft_info),
                    package_digest=pushed_source.package.digest,
                    source_tree=pushed_source.source_tree,
                )
                finish_metadata()
                return result_from_checkpoint(
                    source_ref=source_ref,
                    stored_path=stored,
                    pushed_source=pushed_source,
                    response_metadata=draft_metadata,
                    archive_bytes=archive_bytes,
                )
            if intent.get("status") in {"dispatching", "uncertain", "remote_confirmed"}:
                previous_receipt = (
                    dict(intent.get("previous_receipt"))
                    if isinstance(intent.get("previous_receipt"), Mapping)
                    else {}
                )
                if not previous_receipt and recorded is not None:
                    recorded_scope = (
                        str(recorded.source_ref.path_scope[0]).strip().rstrip("/")
                        if recorded.source_ref.path_scope
                        else ""
                    )
                    remote_identity = draft_receipt_identity(draft_info)
                    remote_change_id = str(remote_identity.get("change_id") or "").strip()
                    recorded_change_ids = {str(item).strip() for item in recorded.change_ids}
                    if (
                        remote_identity.get("commit") == recorded.source_ref.revision
                        and remote_identity.get("stored_path") == recorded_scope
                        and (
                            not recorded.source_tree
                            or remote_identity.get("tree_sha") == recorded.source_tree
                        )
                        and remote_change_id
                        and remote_change_id in recorded_change_ids
                    ):
                        previous_receipt = remote_identity
                archive_digest = str(intent.get("archive_sha256") or "").strip().lower()
                prepared_archive_matches = bool(
                    intent_archive_path is not None
                    and intent_archive_path.is_file()
                    and archive_digest
                    and hashlib.sha256(intent_archive_path.read_bytes()).hexdigest() == archive_digest
                )
                if (
                    prepared_archive_matches
                    and previous_receipt
                    and same_draft_receipt(draft_info, previous_receipt)
                ):
                    # The remote still exposes the exact receipt observed before
                    # dispatch, so the uncertain write provably did not become
                    # authoritative. Resume the immutable prepared archive; do
                    # not rebuild it or bump the manifest a second time.
                    write_intent(
                        "prepared",
                        archive_sha256=archive_digest,
                        previous_receipt=previous_receipt,
                        resolution="remote_receipt_unchanged",
                    )
                else:
                    raise RootServiceError(
                        "Checkpoint outcome is unresolved and does not match the current Forge receipt; refusing a duplicate write"
                    )

            previous_receipt = draft_receipt_identity(draft_info) if draft_info else {}

        rollback_paths = [
            source / ("skill.yaml" if kind == "skills" else "scenario.yaml"),
            workspace / "registry.json",
        ]
        conversational_manifest = source / "conversational" / "manifest.yaml"
        if conversational_manifest.is_file():
            rollback_paths.append(conversational_manifest)
        if kind == "scenarios":
            rollback_paths.append(source / "scenario.json")
            rollback_paths.append(source / "webui.json")
        snapshots = {}
        remote_committed = False
        dispatch_started = False
        prepared_metadata = {}
        try:
            with source_write_admission(workspace / 'projects'):
                snapshots = {path: path.read_bytes() if path.is_file() else None for path in rollback_paths}
                resume_archive = (
                    intent.get("status") == "prepared"
                    and intent_archive_path is not None
                    and intent_archive_path.is_file()
                )
                if resume_archive:
                    archive_bytes = intent_archive_path.read_bytes()
                    expected_archive_sha = str(intent.get("archive_sha256") or "").strip().lower()
                    if hashlib.sha256(archive_bytes).hexdigest() != expected_archive_sha:
                        raise RootServiceError("Prepared checkpoint archive does not match its journal")
                    freeze_archive(archive_bytes)
                    _, resumed_version, resumed_updated_at = self._artifact_manifest_info(checkpoint_source, kind)
                    manifest_meta = {
                        "version": resumed_version,
                        "updated_at": resumed_updated_at,
                    }
                else:
                    source_payload = self._manifest_payload(source, kind)
                    source_data = source_payload[1] if source_payload else {}
                    publish_bump_index = (
                        bump_index(
                            effective_skill_bump(
                                source_data,
                                "patch",
                                has_data_migration_file=(source / RESERVED_DATA_MIGRATION_FILE).is_file(),
                            )
                        )
                        if kind == "skills"
                        else bump_index("patch")
                    )
                    manifest_meta = self._update_manifest(
                        kind,
                        source,
                        name,
                        None,
                        version_bump_index=publish_bump_index,
                        set_prototype=False,
                    )
                    if kind == "scenarios":
                        _sync_scenario_content_metadata(source, name, manifest_meta)
                    prepared_metadata = {path: path.read_bytes() if path.is_file() else None for path in rollback_paths}

                timed(
                    "package_validate",
                    lambda: build_artifact_package(
                        checkpoint_source,
                        kind=kind.rstrip("s"),  # type: ignore[arg-type]
                        source_ref=ArtifactSourceRef(
                            forge="checkpoint-preflight",
                            repository="local-dev",
                            revision="0" * 40,
                            path_scope=(f"{kind}/{name}/",),
                        ),
                    ),
                )
                try:
                    upsert_workspace_registry_entry(
                        workspace,
                        kind,
                        source,
                        version=(manifest_meta or {}).get("version"),
                        updated_at=(manifest_meta or {}).get("updated_at"),
                        extra={
                            "publisher": {
                                "owner_id": owner_id,
                                "node_id": node_id,
                            }
                        },
                    )
                except Exception:
                    _log.debug(
                        "failed to update local workspace registry after push kind=%s name=%s",
                        kind,
                        name,
                        exc_info=True,
                    )
                if not resume_archive:
                    archive_bytes = timed("archive_create", lambda: create_zip_bytes(source))
                    freeze_archive(archive_bytes)
                timed(
                    "snapshot_validate",
                    lambda: build_artifact_package(
                        checkpoint_source, kind=kind.rstrip("s"),
                        source_ref=ArtifactSourceRef(forge="checkpoint-preflight", repository="local-dev",
                            revision="0" * 40, path_scope=(f"{kind}/{name}/",)),
                    ),
                )
                prepared_metadata[workspace / "registry.json"] = (
                    (workspace / "registry.json").read_bytes() if (workspace / "registry.json").is_file() else None
                )
                archive_b64 = archive_bytes_to_b64(archive_bytes)
                digest = hashlib.sha256(archive_bytes).hexdigest()
                if change_id and intent_archive_path is not None:
                    atomic_write_bytes(intent_archive_path, archive_bytes)
                    write_intent(
                        "prepared",
                        archive_sha256=digest,
                        previous_receipt=previous_receipt,
                        metadata_updates=(intent.get("metadata_updates", []) if resume_archive else [
                            {"path": path.relative_to(source).as_posix(),
                             "before": base64.b64encode(before).decode("ascii") if before is not None else None,
                             "after": base64.b64encode(prepared_metadata[path]).decode("ascii")}
                            for path, before in snapshots.items()
                            if path.is_relative_to(source) and prepared_metadata[path] is not None
                            and prepared_metadata[path] != before
                        ]),
                    )
            push_method = (
                client.push_skill_draft if kind == "skills" else client.push_scenario_draft
            )
            write_intent("dispatching", archive_sha256=digest)
            dispatch_started = True
            response = timed(
                "root_upload",
                lambda: push_method(
                    name=name,
                    archive_b64=archive_b64,
                    node_id=node_id,
                    verify=verify,
                    cert=(cert_path, key_path),
                    sha256=digest,
                    message=commit_message,
                    metadata=commit_metadata,
                ),
            )
            remote_committed = True
            write_intent(
                "remote_confirmed",
                archive_sha256=digest,
                receipt=dict(response),
            )
            stored = str(response.get("stored_path") or "").strip()
            commit = str(response.get("commit") or "").strip()
            if not stored:
                raise RootServiceError("Root did not return stored_path")
            if not commit:
                raise RootServiceError(
                    "Root stored the draft archive but did not confirm a Forge commit"
                )
            response_metadata = _normalize_draft_metadata(
                response.get("metadata") if isinstance(response.get("metadata"), Mapping) else {}
            )
            if commit_metadata and response_metadata != commit_metadata:
                raise RootServiceError("Root returned stale Forge commit metadata for the draft archive")
            source_ref = ArtifactSourceRef(
                forge="adaos-root",
                repository=str(
                    getattr(cfg.dev_settings, "forge_repo", None)
                    or "inimatic/adaos-registry"
                ),
                revision=commit,
                path_scope=(stored.rstrip("/") + "/",),
            )
            source_tree = timed(
                "root_verify",
                lambda: verified_source_tree(response, revision=commit),
            )
            pushed_source = timed(
                "local_receipt_write",
                lambda: publication.record_push(
                    kind=kind.rstrip("s"),
                    artifact_id=name,
                    artifact_dir=checkpoint_source,
                    source_ref=source_ref,
                    change_ids=(change_id,) if change_id else (),
                    source_tree=source_tree,
                ),
            )
            write_intent(
                "completed",
                archive_sha256=digest,
                receipt=dict(response),
                package_digest=pushed_source.package.digest,
                source_tree=source_tree,
            )
            finish_metadata()
            return result_from_checkpoint(
                source_ref=source_ref,
                stored_path=stored,
                pushed_source=pushed_source,
                response_metadata=response_metadata or commit_metadata,
                archive_bytes=archive_bytes,
            )
        except Exception as exc:
            if dispatch_started and not remote_committed:
                status_code = getattr(exc, "status_code", None)
                definitive_rejection = (
                    isinstance(status_code, int)
                    and 400 <= status_code < 500
                    and status_code != 408
                )
                write_intent(
                    "rejected" if definitive_rejection else "uncertain",
                    archive_sha256=(
                        hashlib.sha256(archive_bytes).hexdigest()
                        if "archive_bytes" in locals()
                        else None
                    ),
                    remote_status=status_code,
                    error=f"{type(exc).__name__}: {exc}",
                )
            if not remote_committed:
                with source_write_admission(workspace / 'projects'):
                    for path, content in snapshots.items():
                        # A late editor write is not ours to roll back.
                        current = path.read_bytes() if path.is_file() else None
                        if path not in prepared_metadata or current != prepared_metadata[path]:
                            continue
                        if content is None:
                            path.unlink(missing_ok=True)
                        else:
                            path.parent.mkdir(parents=True, exist_ok=True)
                            temporary = path.with_name(f".{path.name}.rollback-{uuid4().hex}")
                            temporary.write_bytes(content)
                            os.replace(temporary, path)
            raise

    def _update_artifact(self, cfg: NodeConfig, kind: Literal["skills", "scenarios"], name: str) -> ArtifactUpdateResult:
        assert_safe_name(name)
        node_id = cfg.node_settings.id or cfg.node_id
        owner = cfg.owner_id or "pending_owner"
        workspace = self._prepare_workspace(cfg, owner=owner)
        target = workspace / kind / name
        source = Path(kind) / name
        commit_info: dict[str, Any] = {}
        archive_error: Exception | None = None
        downloaded = False

        try:
            cert_path, key_path, verify = self._mtls_material_for_role(cfg, "hub")
            response = self._client(cfg).get_draft_archive(
                kind=kind,
                name=name,
                node_id=node_id,
                verify=verify,
                cert=(cert_path, key_path),
            )
            archive_b64 = str(response.get("archive_b64") or "").strip()
            if not archive_b64:
                raise RootServiceError("Root draft archive response is missing archive_b64")
            archive_bytes = base64.b64decode(archive_b64, validate=True)
            expected_digest = str(response.get("sha256") or "").strip().lower()
            actual_digest = hashlib.sha256(archive_bytes).hexdigest()
            if expected_digest and expected_digest != actual_digest:
                raise RootServiceError("Root draft archive SHA256 mismatch")
            _extract_zip_bytes(archive_bytes, target)
            source = Path(str(response.get("stored_path") or f"{kind}/{name}"))
            response_metadata = response.get("metadata") if isinstance(response.get("metadata"), Mapping) else {}
            commit_info = {
                "commit": str(response.get("commit") or "").strip(),
                "message": str(response.get("message") or "").strip(),
                "metadata": _normalize_draft_metadata(response_metadata),
            }
            downloaded = True
        except Exception as exc:
            archive_error = exc
            _log.info("Root draft archive update unavailable kind=%s name=%s; trying Forge checkout: %s", kind, name, exc)

        forge_repo = getattr(cfg.dev_settings, "forge_repo", None)
        forge_path = getattr(cfg.dev_settings, "forge_path", None)
        if not downloaded:
            if not forge_repo or not forge_path:
                raise RootServiceError(
                    "Root draft archive update failed and Forge checkout is not configured: "
                    f"{type(archive_error).__name__}: {archive_error}"
                ) from archive_error
            repo_dir = Path(self.ctx.paths.dev_dir()) / ".forge"
            repo_dir.mkdir(parents=True, exist_ok=True)
            try:
                self.ctx.git.ensure_repo(str(repo_dir), forge_repo)
                self.ctx.git.pull(str(repo_dir))
            except Exception as exc:  # pragma: no cover - git failures depend on environment
                raise RootServiceError(f"Failed to update forge repository at {repo_dir}: {exc}") from exc
            relative = Path(forge_path) / "nodes" / node_id / kind / name
            checkout_source = repo_dir / relative
            if not checkout_source.exists():
                raise ArtifactNotFoundError(f"{kind[:-1].capitalize()} '{name}' not found in forge repository (expected at {relative})")
            temporary = target.parent / f".{target.name}.update-{os.getpid()}-{uuid4().hex}"
            try:
                shutil.copytree(checkout_source, temporary)
                _replace_directory_transactionally(temporary, target)
            except Exception:
                shutil.rmtree(temporary, ignore_errors=True)
                raise
            source = checkout_source
            try:
                commit_info = dict(self.ctx.git.latest_commit_for_path(str(repo_dir), relative.as_posix()) or {})
            except Exception:
                _log.debug("failed to read Forge commit metadata for %s", relative, exc_info=True)
        commit_message = str(commit_info.get("message") or "").strip()
        commit_metadata = _normalize_draft_metadata(
            commit_info.get("metadata") if isinstance(commit_info.get("metadata"), Mapping) else None
        ) or _parse_draft_commit_metadata(commit_message)
        recovery = self._reconcile_builder_change_from_forge(
            kind=kind,
            name=name,
            target=target,
            commit=str(commit_info.get("commit") or "").strip() or None,
            message=commit_message or None,
            metadata=commit_metadata,
        )
        manifest_name, version, updated_at = self._artifact_manifest_info(target, kind)
        return ArtifactUpdateResult(
            kind=kind.rstrip("s"),
            name=manifest_name,
            source_path=source,
            target_path=target,
            version=version,
            updated_at=updated_at,
            commit=str(commit_info.get("commit") or "").strip() or None,
            message=commit_message or None,
            metadata=commit_metadata or None,
            recovery=recovery,
        )

    def _reconcile_builder_change_from_forge(
        self,
        *,
        kind: Literal["skills", "scenarios"],
        name: str,
        target: Path,
        commit: str | None,
        message: str | None,
        metadata: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        change_id = str(metadata.get("change_id") or "").strip()
        conversation_id = str(metadata.get("conversation_id") or "").strip()
        topic_id = str(metadata.get("topic_id") or metadata.get("thread_id") or "").strip()
        thread_id = str(metadata.get("thread_id") or topic_id).strip()
        if not change_id or not conversation_id:
            return None
        from adaos.services import conversation_store

        existing_conversation = conversation_store.get_conversation(conversation_id)
        if not existing_conversation:
            conversation_store.upsert_conversation(
                conversation_id=conversation_id,
                webspace_id="global",
                owner="skill:builder_skill",
                kind="builder",
                title="Builder",
                meta={"surface": "builder", "scope": "global", "recovered_from_forge": True},
            )
        if thread_id:
            conversation_store.start_thread(
                conversation_id=conversation_id,
                thread_id=thread_id,
                title=f"Builder: {name}",
                created_by={"type": "core", "id": "forge_recovery"},
                meta={"topic_id": topic_id or thread_id, "artifact_kind": kind.rstrip("s"), "artifact_id": name},
            )
        revision = str(metadata.get("revision") or "").strip()
        source_message_ids = [
            str(item).strip()
            for item in metadata.get("source_message_ids", [])
            if str(item).strip()
        ] if isinstance(metadata.get("source_message_ids"), list) else []
        artifact_ref = {"kind": kind.rstrip("s"), "id": name, "path": str(target)}
        revision_refs = [{"revision": revision, "path": f"ui_revisions/{revision}.json"}] if revision else []
        commit_refs = [{"commit": commit, "message": str(message or "").splitlines()[0]}] if commit else []
        existing_change = conversation_store.get_development_change(change_id) or {}
        existing_change_meta = existing_change.get("meta") if isinstance(existing_change.get("meta"), Mapping) else {}
        reconciled_status = "recovered" if existing_change_meta.get("synthetic_chat") else "pushed"
        change = conversation_store.upsert_development_change(
            change_id=change_id,
            conversation_id=conversation_id,
            thread_id=thread_id or None,
            topic_id=topic_id or None,
            status=reconciled_status,
            source_message_ids=source_message_ids,
            source_refs={"request_id": metadata.get("request_id")},
            artifact_refs=[artifact_ref],
            revision_refs=revision_refs,
            commit_refs=commit_refs,
            result_message_id=str(metadata.get("result_message_id") or "").strip() or None,
            request_id=str(metadata.get("request_id") or "").strip() or None,
            model=str(metadata.get("model") or "").strip() or None,
            summary=str(message or "").splitlines()[0][:240],
            meta={"reconciled_from_forge": True},
        )
        projection = conversation_store.list_projection(
            conversation_id,
            thread_id=thread_id or None,
            limit=1,
            max_items=1,
        )
        if int(projection.get("total_message_count") or 0) > 0:
            return {"registered": True, "messages_recovered": 0, "change": change}

        revision_payload: dict[str, Any] = {}
        revision_path = target / "ui_revisions" / f"{revision}.json" if revision else None
        if revision_path is not None and revision_path.is_file():
            try:
                raw = json.loads(revision_path.read_text(encoding="utf-8-sig") or "{}")
                revision_payload = dict(raw) if isinstance(raw, Mapping) else {}
            except Exception:
                _log.debug("failed to read recovered Builder revision %s", revision_path, exc_info=True)
        request_payload = revision_payload.get("request") if isinstance(revision_payload.get("request"), Mapping) else {}
        llm_payload = revision_payload.get("llm") if isinstance(revision_payload.get("llm"), Mapping) else {}
        request_text = str(request_payload.get("text") or "").strip()
        result_text = str(llm_payload.get("comment") or "").strip() or str(message or "").splitlines()[0].strip()
        recovered_ids: list[str] = []
        recovered_request_id: str | None = None
        base_id = hashlib.sha256(f"{change_id}:{commit or ''}".encode("utf-8")).hexdigest()[:20]
        common_meta = {
            "source": "forge_recovery",
            "recovered": True,
            "change_id": change_id,
            "topic_id": topic_id or thread_id,
            "artifact_kind": kind.rstrip("s"),
            "artifact_id": name,
            "revision": revision or None,
            "commit": commit,
        }
        if request_text:
            recovered = conversation_store.append_message(
                conversation_id=conversation_id,
                thread_id=thread_id or None,
                webspace_id="recovery",
                channel_id="builder",
                owner="skill:builder_skill",
                role="user",
                text=request_text,
                payload={"id": f"m.recovery.{base_id}.request", "from": "recovery"},
                meta=common_meta,
                actor_id="forge_recovery",
                actor_label="Recovered request",
                idempotency_key=f"forge-recovery:{change_id}:request",
            )
            if recovered:
                recovered_request_id = str(recovered.get("id") or "") or None
                if recovered_request_id:
                    recovered_ids.append(recovered_request_id)
        if result_text:
            recovered = conversation_store.append_message(
                conversation_id=conversation_id,
                thread_id=thread_id or None,
                webspace_id="recovery",
                channel_id="builder",
                owner="skill:builder_skill",
                role="assistant",
                text=result_text,
                payload={"id": f"m.recovery.{base_id}.result", "from": "hub"},
                meta=common_meta,
                actor_id="agent:builder_skill:builder",
                actor_label="Builder (recovered)",
                idempotency_key=f"forge-recovery:{change_id}:result",
            )
            if recovered:
                recovered_ids.append(str(recovered.get("id") or ""))
        if recovered_ids:
            final_change = conversation_store.upsert_development_change(
                change_id=change_id,
                conversation_id=conversation_id,
                thread_id=thread_id or None,
                topic_id=topic_id or None,
                status="recovered",
                source_message_ids=list(
                    dict.fromkeys([*source_message_ids, *([recovered_request_id] if recovered_request_id else [])])
                ),
                artifact_refs=[artifact_ref],
                revision_refs=revision_refs,
                commit_refs=commit_refs,
                result_message_id=recovered_ids[-1],
                request_id=str(metadata.get("request_id") or "").strip() or None,
                model=str(metadata.get("model") or "").strip() or None,
                summary=str(message or "").splitlines()[0][:240],
                meta={"reconciled_from_forge": True, "synthetic_chat": True},
            )
            change = final_change or change
        return {"registered": True, "messages_recovered": len(recovered_ids), "change": change}

    def _publish_artifact(
        self,
        cfg: NodeConfig,
        kind: Literal["skills", "scenarios"],
        name: str,
        *,
        bump: Literal["major", "minor", "patch"],
        force: bool,
        dry_run: bool,
    ) -> ArtifactPublishResult:
        if bump not in {"major", "minor", "patch"}:
            raise RootServiceError(f"Unsupported version bump '{bump}'")

        workspace_root = self._workspace_root(cfg)
        source = workspace_root / kind / name
        if not source.exists() or not source.is_dir():
            raise ArtifactNotFoundError(f"{kind[:-1].capitalize()} '{name}' not found at {source}")
        self._validate_artifact_preflight(kind, name, source)

        target = (self.ctx.paths.scenarios_dir() if kind == "scenarios" else self.ctx.paths.skills_dir()) / name
        if not dry_run:
            assert_workspace_component_mutable(
                self.ctx.paths.workspace_dir(),
                kind=kind,
                artifact_id=name,
            )

        source_payload = self._manifest_payload(source, kind)
        source_data = source_payload[1] if source_payload else {}
        effective_bump = (
            effective_skill_bump(
                source_data,
                bump,
                has_data_migration_file=(source / RESERVED_DATA_MIGRATION_FILE).is_file(),
            )
            if kind == "skills"
            else bump
        )
        resolved_bump_index = bump_index(effective_bump)
        target_payload = self._manifest_payload(target, kind) if target.exists() else None
        target_data = target_payload[1] if target_payload else {}
        warnings = self._manifest_warnings(source_data, target_data)

        previous_version: str | None = None
        if target.exists():
            _, previous_version, _ = self._artifact_manifest_info(target, kind)

        new_version = bump_version(previous_version, resolved_bump_index)

        if warnings and not force and not dry_run:
            warning_text = "; ".join(warnings)
            raise RootServiceError(
                "; ".join(
                    [
                        "Manifest metadata differences detected",
                        warning_text,
                        "Re-run with --force to publish anyway.",
                    ]
                )
            )

        if dry_run:
            timestamp = _current_timestamp()
            return ArtifactPublishResult(
                kind=kind.rstrip("s"),
                name=name,
                source_path=source,
                target_path=target,
                version=new_version,
                previous_version=previous_version,
                updated_at=timestamp,
                dry_run=True,
                warnings=tuple(warnings),
            )

        scaffold = scaffold_skill_create if kind == "skills" else scaffold_scenario_create
        created = False
        manifest_meta: dict[str, str] | None = None
        staged: Path | None = None
        try:
            if target.exists():
                staged = target.parent / f".{target.name}.publish-{os.getpid()}-{uuid4().hex}"
                shutil.copytree(
                    source,
                    staged,
                    ignore=shutil.ignore_patterns(*_SKIP_DIRS, *_SKIP_FILES, "*.pyc", "*.pyo"),
                )
                manifest_meta = self._update_manifest(
                    kind,
                    staged,
                    name,
                    None,
                    version_bump_index=None,
                    set_prototype=False,
                    explicit_version=new_version,
                )
                self._validate_artifact_preflight(kind, name, staged)
                _replace_directory_transactionally(staged, target)
                staged = None
            else:
                scaffold(name, template=str(source), version=new_version, register=True, push=False)
                created = True
                manifest_meta = self._update_manifest(
                    kind,
                    target,
                    name,
                    None,
                    version_bump_index=None,
                    set_prototype=False,
                    explicit_version=new_version,
                )
        except Exception:
            if staged and staged.exists():
                shutil.rmtree(staged, ignore_errors=True)
            if created and target.exists():
                try:
                    shutil.rmtree(target)
                except OSError:
                    pass
            raise

        updated_at = (manifest_meta or {}).get("updated_at") or _current_timestamp()
        try:
            upsert_workspace_registry_entry(
                self.ctx.paths.workspace_dir(),
                kind,
                target,
                version=new_version,
                updated_at=updated_at,
            )
        except Exception as exc:
            raise RootServiceError(f"Failed to update workspace registry metadata for {kind[:-1]} '{name}'") from exc

        try:
            from adaos.services.root_mcp.registry import record_descriptor_refresh

            descriptor_ids = [
                "descriptor_build_profile",
                "descriptor_bundle",
                "architecture_catalog",
                "public_skill_registry_summary" if kind == "skills" else "public_scenario_registry_summary",
            ]
            record_descriptor_refresh(
                reason=f"publish_{kind[:-1]}",
                descriptor_ids=descriptor_ids,
                source_kind="workspace_registry_publish",
                artifact_kind=kind.rstrip("s"),
                artifact_name=name,
            )
        except Exception:
            pass

        return ArtifactPublishResult(
            kind=kind.rstrip("s"),
            name=name,
            source_path=source,
            target_path=target,
            version=new_version,
            previous_version=previous_version,
            updated_at=updated_at,
            dry_run=False,
            warnings=tuple(warnings),
        )

    def _validate_artifact_preflight(
        self,
        kind: Literal["skills", "scenarios"],
        name: str,
        source: Path,
    ) -> None:
        if kind == "skills":
            report = SkillValidationService(self.ctx).validate_path(
                source,
                name=name,
                strict=False,
                probe_tools=True,
            )
            issues = list(report.issues)
            ok = report.ok
        else:
            report = validate_scenario_path(
                source,
                dependency_roots=(source.parent.parent / "skills", self.ctx.paths.skills_dir()),
            )
            issues = list(report.issues)
            ok = report.ok

        warnings = [issue for issue in issues if getattr(issue, "level", "") == "warning"]
        for issue in warnings:
            logger.warning(
                "%s preflight warning for %s '%s': %s",
                kind[:-1],
                kind[:-1],
                name,
                getattr(issue, "message", issue),
            )
        if ok:
            return
        errors = [
            f"{getattr(issue, 'code', 'validation.error')}: {getattr(issue, 'message', issue)}"
            for issue in issues
            if getattr(issue, "level", "error") == "error"
        ]
        detail = "; ".join(errors[:8]) or "unknown validation error"
        raise RootServiceError(f"Validation failed for {kind[:-1]} '{name}': {detail}")


__all__ = [
    "RootAuthService",
    "OwnerHubsService",
    "PkiService",
    "RootAuthError",
    "RootDeveloperService",
    "RootServiceError",
    "TemplateResolutionError",
    "ArtifactNotFoundError",
    "DeviceAuthorization",
    "RootInitResult",
    "RootLoginResult",
    "ArtifactCreateResult",
    "ArtifactPushResult",
    "ArtifactDeleteResult",
    "ArtifactListItem",
    "ArtifactPublishResult",
    "ArtifactUpdateResult",
    "assert_safe_name",
    "create_zip_bytes",
    "archive_bytes_to_b64",
    "fingerprint_for_key",
]
