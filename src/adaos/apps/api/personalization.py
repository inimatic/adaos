from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import mimetypes
import re
import time
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit
from urllib.request import Request as UrlRequest, urlopen
from uuid import uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from adaos.apps.api.auth import require_token
from adaos.domain.personalization_access import GrantConstraint, ScopeRef, SubjectRef
from adaos.sdk import navigation as sdk_navigation
from adaos.services import personalization_runtime
from adaos.services.agent_context import AgentContext, get_ctx
from adaos.services.node_config import NodeConfig, load_config
from adaos.services.personalization_access import PersonalizationAccessError
from adaos.services.zone_hosts import (
    DEFAULT_PUBLIC_APP_BASE_URL, DEFAULT_PUBLIC_ROOT_BASE_URL, RU_PUBLIC_HOST,
    canonical_zone_id, default_zone_for_server, zone_public_base_url,
)


router = APIRouter(prefix="/personalization", tags=["personalization"])

_PROFILE_POLICY_KEYS = frozenset(("role", "roles", "membership", "memberships", "grant", "grants"))
_PROFILE_FIELDS = frozenset(
    ("display_name", "preferred_name", "email", "locale", "language", "timezone", "avatar_ref")
)
_PREFERENCE_FIELDS = frozenset(
    (
        "theme",
        "density",
        "text_size",
        "ui_density",
        "memory_privacy",
        "accessibility_contrast",
        "accessibility_motion",
        "current_workspace",
        "locale",
        "language",
        "timezone",
        "media_audio_input_device_id",
        "media_audio_input_label",
        "media_audio_output_device_id",
        "media_audio_output_label",
        "media_audio_output_volume",
        "media_audio_output_muted",
    )
)
_ID_RE = re.compile(r"[^A-Za-z0-9_.:@/-]+")
_DEFAULT_LANGUAGE_OPTIONS = (
    {"value": "en", "label": "English", "locale": "en-US"},
    {"value": "ru", "label": "Russian", "locale": "ru-RU"},
)
_LANGUAGE_LABELS = {str(item["value"]): str(item["label"]) for item in _DEFAULT_LANGUAGE_OPTIONS}
_LANGUAGE_LOCALES = {str(item["value"]): str(item["locale"]) for item in _DEFAULT_LANGUAGE_OPTIONS}
_COMMON_TIMEZONES = (
    "UTC",
    "Europe/Moscow",
    "Europe/London",
    "Europe/Paris",
    "America/New_York",
    "America/Los_Angeles",
    "Asia/Dubai",
    "Asia/Shanghai",
    "Asia/Tokyo",
)
_PROFILE_AVATAR_ROUTE = "/api/personalization/current-user/avatar"
_PROFILE_AVATAR_SKILL = "web_desktop_runtime_skill"
_PROFILE_AVATAR_READ_TOOL = "read_profile_avatar"
_PROFILE_AVATAR_LOGICAL_NAME = "profile-avatars"


def _managed_profile_avatar_ref(value: Any) -> dict[str, Any] | None:
    """Parse only the app-owned attachment shape used for profile avatars.

    A profile image is user chrome, not an Application runtime asset.  The
    stored receipt still names the DEV/stable runtime that accepted the upload,
    but the authenticated self endpoint below must be able to read that exact
    blob after the user navigates to another Application runtime.
    """

    raw = str(value or "").strip()
    if not raw:
        return None
    parsed = urlsplit(raw)
    segments = [unquote(item) for item in parsed.path.split("/") if item]
    if len(segments) != 8 or segments[:2] != ["api", "tools"]:
        return None
    _, _, skill, read_tool, attachment_token, logical_name, digest, filename = segments
    if (
        skill != _PROFILE_AVATAR_SKILL
        or read_tool != _PROFILE_AVATAR_READ_TOOL
        or attachment_token != "attachments"
        or logical_name != _PROFILE_AVATAR_LOGICAL_NAME
        or len(digest) != 64
        or any(character not in "0123456789abcdefABCDEF" for character in digest)
    ):
        return None
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    return {
        "skill": skill,
        "read_tool": read_tool,
        "logical_name": logical_name,
        "digest": digest.lower(),
        "filename": filename,
        "webspace_id": str(query.get("webspace_id") or "").strip(),
        "dev": str(query.get("dev") or "").strip().lower() in {"1", "true", "yes", "on"},
    }


def _profile_avatar_chrome_ref(value: Any) -> str:
    parsed = _managed_profile_avatar_ref(value)
    if parsed is None:
        return str(value or "").strip()
    # Chrome renders this at 18px.  Request a small DPR-friendly derivative
    # instead of decoding the original upload on every page load.
    return f"{_PROFILE_AVATAR_ROUTE}?v={parsed['digest']}&size=48"


def _profile_avatar_media_type(filename: str) -> str:
    """Return a browser-renderable image type independently of OS MIME tables."""
    suffix = Path(str(filename or "")).suffix.lower()
    explicit = {
        ".gif": "image/gif",
        ".jpeg": "image/jpeg",
        ".jpg": "image/jpeg",
        ".png": "image/png",
        ".webp": "image/webp",
    }.get(suffix)
    if explicit:
        return explicit
    guessed = mimetypes.guess_type(str(filename or ""))[0] or "application/octet-stream"
    if guessed in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
        return guessed
    return "application/octet-stream"


def _materialize_profile_avatar_thumbnail(
    source: Path,
    *,
    cache_root: Path,
    digest: str,
    size: int,
) -> Path:
    """Create one immutable square WebP derivative and reuse it by digest."""
    from PIL import Image, ImageOps

    target_root = cache_root / "profile-avatar-thumbnails"
    target_root.mkdir(parents=True, exist_ok=True)
    target = target_root / f"{digest}-{size}.webp"
    if target.is_file() and target.stat().st_size > 0:
        return target
    temporary = target_root / f".{digest}-{size}-{uuid4().hex}.tmp"
    try:
        with Image.open(source) as image:
            frame = ImageOps.exif_transpose(image)
            if getattr(frame, "is_animated", False):
                frame.seek(0)
            rgba = frame.convert("RGBA")
            thumb = ImageOps.fit(rgba, (size, size), method=Image.Resampling.LANCZOS)
            thumb.save(temporary, format="WEBP", quality=86, method=6)
        try:
            temporary.replace(target)
        except FileExistsError:
            pass
        return target
    finally:
        if temporary.exists():
            temporary.unlink(missing_ok=True)


class ScopePayload(BaseModel):
    kind: str = "workspace"
    id: str = "default"


class GuestInviteCreateRequest(BaseModel):
    scope: ScopePayload = Field(default_factory=ScopePayload)
    expires_in_minutes: int = Field(default=60, ge=1, le=60 * 24 * 30)
    max_sessions: int = Field(default=50, ge=1, le=500)


class SessionToolCredentialRequest(BaseModel):
    skill_name: str = Field(min_length=1, max_length=200, pattern=r"^[A-Za-z0-9_.-]+$")
    ttl_seconds: int = Field(default=3600, ge=1, le=3600)


class TargetedInviteCreateRequest(BaseModel):
    scope: ScopePayload = Field(default_factory=ScopePayload)
    role: str = "member"
    profile_hint: str
    subject_id: str | None = None
    expires_in_minutes: int = Field(default=60 * 24 * 7, ge=1, le=60 * 24 * 90)


class InviteClaimRequest(BaseModel):
    claim_secret: str | None = Field(default=None, pattern=r'^[A-Za-z0-9_-]{43}$', repr=False)
    subject_kind: str | None = None
    subject_id: str | None = None
    display_name: str | None = None
    session_id: str | None = None
    device_id: str | None = None
    device_name: str | None = None
    key_id: str | None = None
    public_key_ref: str | None = None
    expected_scope: ScopePayload | None = None


class InviteRevokeRequest(BaseModel):
    reason: str | None = None


class DevicePairingLinkCreateRequest(BaseModel):
    scope: ScopePayload = Field(default_factory=ScopePayload)
    subject_id: str
    role: str = "member"
    device_id: str | None = None
    device_name: str | None = None
    expires_in_minutes: int = Field(default=15, ge=1, le=60 * 24 * 7)


class AdminRecoveryLinkCreateRequest(BaseModel):
    scope: ScopePayload = Field(default_factory=ScopePayload)
    subject_id: str
    replacement_device_id: str | None = None
    revoked_device_ids: list[str] = Field(default_factory=list)
    reason: str | None = None
    expires_in_minutes: int = Field(default=30, ge=1, le=60 * 24 * 7)


class AdminGrantRequest(BaseModel):
    subject_id: str
    scope: ScopePayload = Field(default_factory=ScopePayload)
    role: str
    expires_in_minutes: int | None = Field(default=None, ge=1, le=60 * 24 * 365)


class AdminRevokeRequest(BaseModel):
    reason: str | None = None


def _access(ctx: AgentContext):
    return personalization_runtime.personalization_access_service(ctx)


def _profile(ctx: AgentContext):
    return personalization_runtime.current_user_profile_service(ctx)


def _actor(ctx: AgentContext) -> SubjectRef:
    return SubjectRef("user", personalization_runtime.current_user_id(ctx))


def _user_subject(value: str, *, fallback: str = "user") -> SubjectRef:
    return SubjectRef("user", _safe_id(value, fallback=fallback))


def _scope(payload: ScopePayload | None, ctx: AgentContext) -> ScopeRef:
    if payload is None:
        return ScopeRef("workspace", "default")
    return ScopeRef(str(payload.kind or "workspace"), str(payload.id or "default"))


def _expires_in(minutes: int) -> float:
    return time.time() + max(1, int(minutes)) * 60.0


def _optional_expires_in(minutes: int | None) -> float | None:
    return _expires_in(minutes) if minutes is not None else None


def _safe_id(value: str, *, fallback: str) -> str:
    token = _ID_RE.sub("-", str(value or "").strip()).strip("-")
    return token or fallback


def _sync_browser_device_link(device_id: str, *, display_name: str | None = None) -> None:
    token = str(device_id or "").strip()
    if not token:
        return
    try:
        from adaos.services import access_links

        patch: dict[str, Any] = {
            "access_class": "device",
            "admission_policy": "allow",
            "lifetime_mode": "permanent",
        }
        name = str(display_name or "").strip()
        if name:
            patch["device_display_name"] = name
        access_links.upsert_link("browser", token, patch)
    except Exception:
        pass


def _sync_guest_browser_link(
    device_id: str,
    *,
    session_id: str | None = None,
    display_name: str | None = None,
    expires_at: float | None = None,
) -> None:
    token = str(device_id or session_id or "").strip()
    if not token:
        return
    try:
        from adaos.services import access_links

        patch: dict[str, Any] = {
            "access_class": "client",
            "admission_policy": "allow",
            "lifetime_mode": "fixed",
        }
        clean_session_id = str(session_id or "").strip()
        if clean_session_id:
            patch["admission_session_id"] = clean_session_id
        if expires_at is not None:
            patch["expires_at"] = float(expires_at)
        name = str(display_name or "").strip()
        if name:
            patch["device_display_name"] = name
        access_links.upsert_link("browser", token, patch)
    except Exception:
        pass


def _deny_browser_link(device_id: str) -> None:
    token = str(device_id or "").strip()
    if not token:
        return
    try:
        from adaos.services import access_links

        access_links.deny_link("browser", token)
        for entry in access_links.list_links("browser"):
            entry_id = str(entry.get("id") or "").strip()
            if not entry_id or entry_id == token:
                continue
            if str(entry.get("admission_session_id") or "").strip() == token:
                access_links.deny_link("browser", entry_id)
    except Exception:
        pass


def _setting_text(ctx: AgentContext, name: str, fallback: str = "") -> str:
    token = str(getattr(ctx.settings, name, "") or "").strip()
    return token or fallback


def _root_hub_base(ctx: AgentContext) -> str:
    api_base = _setting_text(ctx, "api_base", DEFAULT_PUBLIC_ROOT_BASE_URL).rstrip("/")
    subnet_id = personalization_runtime.current_subnet_id(ctx)
    if subnet_id:
        return f"{api_base}/hubs/{subnet_id}"
    return api_base


def desktop_invite_target(config: NodeConfig) -> dict[str, str]:
    subnet_id = config.subnet_id_value
    if not subnet_id:
        raise HTTPException(status_code=409, detail="desktop_invite_subnet_unavailable")
    zone = canonical_zone_id(config.zone_id)
    if not zone:
        root_host = urlsplit(config.root_settings.base_url).hostname
        zone = default_zone_for_server("ru" if root_host == RU_PUBLIC_HOST else None)
    return {
        "subnet_id": subnet_id,
        "zone": zone,
        "hub_base": f"{zone_public_base_url(zone)}/hubs/{quote(subnet_id, safe='')}",
    }


def desktop_invite_url(invite_id: str, webspace_id: str, target: Mapping[str, str]) -> str:
    query = urlencode({
        "adaos_invite": invite_id,
        "adaos_hub_base": target["hub_base"],
        "subnet_id": target["subnet_id"],
        "webspace_id": webspace_id,
        "zone": target["zone"],
        "try_local_hub": "0",
    })
    return f"{DEFAULT_PUBLIC_APP_BASE_URL}/?{query}"


def _desktop_browser_invite(invite: Mapping[str, Any], ctx: AgentContext) -> dict[str, Any]:
    # Published clients use this discriminator for profile-free claims. Core
    # still issues the desktop session and role from its stored invitation.
    return {**invite, **desktop_invite_target(load_config(ctx=ctx)), "kind": "guest_join_link"}


def _base_join_url(request: Request, ctx: AgentContext, invite_id: str) -> str:
    app_base = _setting_text(ctx, "app_base", str(request.base_url)).rstrip("/") or str(request.base_url).rstrip("/")
    subnet_id = personalization_runtime.current_subnet_id(ctx)
    params: dict[str, str] = {"adaos_invite": invite_id}
    if subnet_id:
        destination = sdk_navigation.login_destination(
            zone=_current_zone_id(ctx) or None,
            subnet_id=subnet_id,
            auto_login=True,
            try_local_hub=False,
        )
        destination_url = sdk_navigation.build_url(destination, base_url=app_base)
        params.update(dict(parse_qsl(urlsplit(destination_url).query, keep_blank_values=True)))
    hub_base = _root_hub_base(ctx)
    if hub_base:
        params["adaos_hub_base"] = hub_base
    return f"{app_base}/?{urlencode(params)}"


def _root_invite_registration_token(ctx: AgentContext) -> str:
    return str(getattr(ctx.settings, "root_token", None) or "").strip()


def _current_zone_id(ctx: AgentContext) -> str:
    for source in (getattr(ctx, "config", None), getattr(ctx, "settings", None)):
        value = str(getattr(source, "zone_id", "") or "").strip().lower()
        if value:
            return value
    return ""


def _register_root_invite_session(
    invite: Mapping[str, Any],
    request: Request,
    ctx: AgentContext,
    fallback_claim_url: str,
) -> str | None:
    token = _root_invite_registration_token(ctx)
    if not token:
        return None
    invite_id = str(invite.get("invite_id") or "").strip()
    subnet_id = personalization_runtime.current_subnet_id(ctx)
    if not invite_id or not subnet_id:
        return None
    api_base = _setting_text(ctx, "api_base", "").rstrip("/")
    if not api_base:
        return None
    app_base = _setting_text(ctx, "app_base", str(request.base_url)).rstrip("/") or str(request.base_url).rstrip("/")
    body = {
        "invite_id": invite_id,
        "subnet_id": subnet_id,
        "hub_base": _root_hub_base(ctx),
        "app_base": app_base,
        "kind": str(invite.get("kind") or ""),
        "role": str(invite.get("role") or ""),
        "status": str(invite.get("status") or ""),
        "expires_at": invite.get("expires_at"),
        "claim_url": fallback_claim_url,
    }
    for key in (
        "scope",
        "profile_hint",
        "subject_id",
        "device_id",
        "device_name",
        "replacement_device_id",
        "recovery_id",
        "revoked_device_ids",
        "claim_count",
        "max_sessions",
        "single_use",
    ):
        if key in invite:
            body[key] = invite.get(key)
    zone_id = _current_zone_id(ctx)
    if zone_id:
        body["zone"] = zone_id
        body["zone_id"] = zone_id
    try:
        req = UrlRequest(
            f"{api_base}/v1/personalization/invites/register",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Root-Token": token,
            },
            method="POST",
        )
        with urlopen(req, timeout=1.5) as resp:
            payload = json.loads(resp.read().decode("utf-8") or "{}")
        invite_payload = payload.get("invite") if isinstance(payload, Mapping) else None
        claim_url = str(
            (payload.get("claim_url") if isinstance(payload, Mapping) else "")
            or (invite_payload.get("claim_url") if isinstance(invite_payload, Mapping) else "")
            or ""
        ).strip()
        destination = sdk_navigation.parse_url(claim_url)
        if (
            destination.get("intent") == sdk_navigation.CONNECT_REGISTER
            and destination.get("user_code")
            and destination.get("zone")
        ):
            return claim_url
    except Exception:
        return None
    return None


def _register_root_invite_revocation(
    invite: Mapping[str, Any],
    request: Request,
    ctx: AgentContext,
    *,
    reason: str | None = None,
    guest_sessions_only: bool = False,
) -> None:
    token = _root_invite_registration_token(ctx)
    if not token:
        return
    invite_id = str(invite.get("invite_id") or "").strip()
    subnet_id = personalization_runtime.current_subnet_id(ctx)
    if not invite_id or not subnet_id:
        return
    api_base = _setting_text(ctx, "api_base", "").rstrip("/")
    if not api_base:
        return
    path = "guest-sessions/revoke" if guest_sessions_only else "revoke"
    body: dict[str, Any] = {
        "invite_id": invite_id,
        "subnet_id": subnet_id,
        "hub_id": subnet_id,
        "status": str(invite.get("status") or ""),
        "revoked_at": invite.get("revoked_at") or time.time(),
        "reason": str(reason or "").strip(),
    }
    try:
        req = UrlRequest(
            f"{api_base}/v1/personalization/invites/{invite_id}/{path}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "X-Root-Token": token,
            },
            method="POST",
        )
        with urlopen(req, timeout=1.5):
            pass
    except Exception:
        return


def _invite_is_publicly_claimable(invite: Mapping[str, Any]) -> bool:
    status = str(invite.get("status") or "pending").strip().lower()
    if status != "pending":
        return False
    expires_at = invite.get("expires_at")
    if expires_at in (None, ""):
        return True
    try:
        expires_ts = float(expires_at)
    except (TypeError, ValueError):
        return True
    return expires_ts > time.time()


def _public_invite_view(invite: Mapping[str, Any], request: Request, ctx: AgentContext) -> dict[str, Any]:
    invite_id = str(invite.get("invite_id") or "").strip()
    result = dict(invite)
    result.pop('_browser_claim', None)
    if result.get("kind") == "desktop_join_link":
        result = _desktop_browser_invite(result, ctx)
        result["claim_url"] = (
            desktop_invite_url(invite_id, result["scope"]["id"], result)
            if _invite_is_publicly_claimable(invite) else ""
        )
        return result
    fallback_claim_url = _base_join_url(request, ctx, invite_id)
    if not _invite_is_publicly_claimable(invite):
        result["claim_url"] = ""
        return result
    claim_url = _register_root_invite_session(result, request, ctx, fallback_claim_url) or fallback_claim_url
    result["claim_url"] = claim_url
    if claim_url == fallback_claim_url:
        result["claim_url_error"] = "root_invite_session_unavailable"
    return result


def _http_error(exc: Exception, *, status_code: int = 400) -> HTTPException:
    message = str(exc)
    status = status_code
    code = "personalization_error"
    if isinstance(exc, PermissionError):
        status = 403
        code = "policy_denied"
    elif "not found" in message:
        status = 404
        code = "not_found"
    elif "not pending" in message or "limit reached" in message or "expired" in message:
        status = 409
        code = "invite_not_acceptable"
    elif "profile settings cannot contain access policy keys" in message:
        status = 403
        code = "profile_policy_key_denied"
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def _profile_patch(body: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(body or {})
    settings = data.get("settings")
    patch = dict(settings) if isinstance(settings, Mapping) else {}
    for key in _PROFILE_FIELDS:
        if key in data:
            patch[key] = data.get(key)
    policy_keys = _PROFILE_POLICY_KEYS.intersection(data).union(_PROFILE_POLICY_KEYS.intersection(patch))
    if policy_keys:
        joined = ", ".join(sorted(policy_keys))
        raise ValueError(f"profile settings cannot contain access policy keys: {joined}")
    return patch


def _preferences_patch(body: Mapping[str, Any]) -> dict[str, Any]:
    data = dict(body or {})
    preferences = data.get("preferences")
    patch = dict(preferences) if isinstance(preferences, Mapping) else {}
    for key in _PREFERENCE_FIELDS:
        if key in data:
            patch[key] = data.get(key)
    if "ui_density" in patch:
        patch.setdefault("density", patch["ui_density"])
    return patch


def _profile_view(profile: Any) -> dict[str, Any]:
    return {
        "user_id": profile.user_id,
        "settings": dict(profile.settings),
        "display_name": profile.display_name,
        "preferred_name": profile.preferred_name,
        "email": profile.email,
        "locale": profile.locale,
        "language": profile.language,
        "timezone": profile.timezone,
        "avatar_ref": profile.avatar_ref,
        "schema_version": profile.schema_version,
        "preferences": dict(profile.preferences),
    }


def _path_from_accessor(accessor: Any) -> Any:
    try:
        value = accessor() if callable(accessor) else accessor
    except Exception:
        return None
    return value


def _normalize_language_code(raw: str) -> str:
    token = str(raw or "").strip().lower().replace("_", "-")
    if not token:
        return ""
    if token.startswith("zh") or token.startswith("ch"):
        return "ch"
    return token.split("-", 1)[0]


def _discover_language_codes(ctx: AgentContext) -> list[str]:
    codes: set[str] = set()
    for accessor_name in ("locales_dir", "locales_base_dir", "skills_locales_dir", "scenarios_locales_dir"):
        accessor = getattr(ctx.paths, accessor_name, None)
        path_value = _path_from_accessor(accessor)
        if not path_value:
            continue
        path = path_value if hasattr(path_value, "glob") else Path(path_value)
        try:
            if not path.exists():
                continue
            for item in path.glob("*.json"):
                code = _normalize_language_code(item.stem)
                if code:
                    codes.add(code)
        except Exception:
            continue
    return sorted(codes)


def _language_options(ctx: AgentContext) -> list[dict[str, str]]:
    codes = [str(item["value"]) for item in _DEFAULT_LANGUAGE_OPTIONS]
    for code in _discover_language_codes(ctx):
        if code not in codes:
            codes.append(code)
    return [
        {
            "value": code,
            "label": _LANGUAGE_LABELS.get(code, code),
            "locale": _LANGUAGE_LOCALES.get(code, code),
        }
        for code in codes
    ]


def _timezone_options() -> list[dict[str, str]]:
    zones = set(_COMMON_TIMEZONES)
    try:
        from zoneinfo import available_timezones

        zones.update(str(item) for item in available_timezones())
    except Exception:
        pass
    ordered = list(_COMMON_TIMEZONES) + sorted(zone for zone in zones if zone not in _COMMON_TIMEZONES)
    return [{"value": zone, "label": zone} for zone in ordered]


def _workspace_scope_options(ctx: AgentContext) -> list[dict[str, str]]:
    scopes: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def add(kind: str, scope_id: str, label: str | None = None) -> None:
        token = str(scope_id or "").strip()
        normalized_kind = str(kind or "workspace").strip() or "workspace"
        if not token:
            return
        key = (normalized_kind, token)
        if key in seen:
            return
        seen.add(key)
        scopes.append(
            {
                "kind": normalized_kind,
                "id": token,
                "value": f"{normalized_kind}:{token}",
                "label": str(label or token).strip() or token,
            }
        )

    try:
        from adaos.services.scenario.webspace_runtime import WebspaceService

        for item in WebspaceService().list(mode="mixed"):
            add("workspace", getattr(item, "id", ""), getattr(item, "title", None))
    except Exception:
        pass

    try:
        prefs = _profile(ctx).get_preferences()
        add("workspace", str(prefs.get("current_workspace") or "").strip())
    except Exception:
        pass
    add("workspace", "default", "Default workspace")
    add("subnet", personalization_runtime.current_subnet_id(ctx), "Current subnet")
    return scopes


def _device_name(entry: Mapping[str, Any] | None) -> str:
    if not isinstance(entry, Mapping):
        return ""
    for key in ("device_display_name", "display_name", "hostname", "browser_family", "os_name"):
        token = str(entry.get(key) or "").strip()
        if token:
            return token
    for key in ("aliases", "node_names"):
        raw = entry.get(key)
        if isinstance(raw, (list, tuple)):
            for item in raw:
                token = str(item or "").strip()
                if token:
                    return token
    return ""


def _device_option(entry: Mapping[str, Any]) -> dict[str, Any] | None:
    device_id = str(entry.get("id") or "").strip()
    if not device_id:
        return None
    name = _device_name(entry)
    label = f"{name} | {device_id}" if name else device_id
    return {
        "id": device_id,
        "value": device_id,
        "name": name,
        "label": label,
        "trust": str(entry.get("admission_policy") or "").strip() or "allow",
    }


def _device_options() -> list[dict[str, Any]]:
    try:
        from adaos.services import access_links

        return [item for entry in access_links.list_links("browser") if (item := _device_option(entry))]
    except Exception:
        return []


def _current_device_status(request: Request, *, device_id: str | None = None) -> dict[str, Any]:
    if device_id is None:
        device_id = str(request.headers.get("X-AdaOS-Device-Id") or request.headers.get("x-adaos-device-id") or "").strip()
    if not device_id:
        return {"id": "", "name": "", "label": "current", "trust": "unknown"}
    entry: dict[str, Any] | None = None
    try:
        from adaos.services import access_links

        entry = access_links.get_link("browser", device_id)
    except Exception:
        entry = None
    option = _device_option(entry or {"id": device_id}) or {"id": device_id, "name": "", "label": device_id}
    option.setdefault("trust", "unknown")
    return option


def _listed_invites(service: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for status in ("pending", "accepted", "expired", "revoked"):
        for item in service.store.iter_invites(status=status):
            row = dict(item)
            try:
                preview = service.preview_invite(str(row.get("invite_id") or ""))
                row.update(preview)
            except Exception:
                pass
            expires_at = row.get("expires_at")
            try:
                if row.get("status") == "pending" and expires_at is not None and float(expires_at) <= time.time():
                    row["status"] = "expired"
                    row["can_accept"] = False
            except Exception:
                pass
            rows.append(row)
    rows.sort(key=lambda item: float(item.get("created_at") or item.get("expires_at") or 0), reverse=True)
    return rows


async def _require_profile_reader(request: Request) -> None:
    """Read only the profile bound to a verified participant's own session."""
    authorization = str(request.headers.get('Authorization') or '')
    scoped = bool(request.headers.get('X-AdaOS-Desktop-Credential') or request.query_params.get('desktop_token')
                  or authorization.lower().startswith('bearer adaos-desktop-v1.'))
    if not scoped:
        await require_token(request, x_adaos_token=None, authorization=None)
        return
    from adaos.apps.api.desktop_access import connection_principal
    try:
        principal = await asyncio.to_thread(connection_principal, request)
        if principal is None:
            raise PermissionError('missing session')
    except (PermissionError, ValueError, TypeError) as exc:
        raise HTTPException(status_code=401, detail='desktop_credential_invalid') from exc
    request.state.adaos_desktop_principal = principal


def _profile_session_identity(request: Request, ctx: AgentContext) -> dict[str, Any] | None:
    principal = getattr(request.state, 'adaos_desktop_principal', None)
    if principal is None:
        return None
    from adaos.services.desktop_access import DesktopAccessService
    return DesktopAccessService(_access(ctx)).session_identity(principal)


@router.get("/current-user/header-settings", dependencies=[Depends(_require_profile_reader)])
def get_current_user_header(request: Request, ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    identity = _profile_session_identity(request, ctx)
    subject = (identity or {}).get('subject') or {}
    if identity and subject.get('kind') != 'user':
        settings = {'display_name': 'Member' if identity['role'] == 'member' else 'Guest', 'theme': 'system'}
    elif identity and subject.get('id') != personalization_runtime.current_user_id(ctx):
        user = SubjectRef('user', subject['id'])
        settings = _profile(ctx).header_settings(user.id, actor=user)
    else:
        settings = personalization_runtime.current_user_header_settings(ctx)
    if identity:
        settings['role_status'] = {'value': identity['role'], 'editable': False}
    if settings.get("avatar_ref"):
        settings["avatar_ref"] = _profile_avatar_chrome_ref(settings["avatar_ref"])
    device_status = _current_device_status(request, device_id=str(identity.get('device_id') or '')) if identity else _current_device_status(request)
    settings["device_status"] = device_status
    settings["device_trust_status"] = str(device_status.get("label") or settings.get("device_trust_status") or "current")
    settings["identity_source"] = "authenticated_session" if identity else "owner_settings_fallback"
    return {"ok": True, "settings": settings}


@router.get("/current-user/avatar", dependencies=[Depends(_require_profile_reader)])
async def get_current_user_avatar(
    request: Request,
    size: int = Query(default=48, ge=16, le=256),
    ctx: AgentContext = Depends(get_ctx),
) -> FileResponse:
    """Serve the signed-in user's avatar independently of page Application runtime.

    The profile itself is the authority for the blob reference.  Restricting the
    accepted receipt to the dedicated avatar skill/tool/store prevents this
    convenience route from becoming a generic digest reader.
    """

    from adaos.domain.blob_storage import BlobStorageRequirements
    from adaos.services.skill.runtime_env import SkillRuntimeEnvironment
    from adaos.services.storage.blob import get_blob_storage_broker
    from adaos.services.storage.upload_context import attachment_filename

    identity = _profile_session_identity(request, ctx)
    subject = (identity or {}).get('subject') or {}
    if identity:
        if subject.get('kind') != 'user':
            raise HTTPException(status_code=404, detail='profile avatar is unavailable')
        user = SubjectRef('user', subject['id'])
        profile = _profile(ctx).get_profile(user.id, actor=user)
    else:
        profile = _profile(ctx).get_profile()
    avatar = _managed_profile_avatar_ref(profile.avatar_ref)
    if avatar is None:
        raise HTTPException(status_code=404, detail="profile avatar is unavailable")
    try:
        safe_filename = attachment_filename(str(avatar["filename"]))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        skills_accessor = (
            getattr(ctx.paths, "dev_skills_dir")
            if avatar["dev"]
            else getattr(ctx.paths, "skills_dir")
        )
        skills_root = Path(
            skills_accessor() if callable(skills_accessor) else skills_accessor
        )
        environment = SkillRuntimeEnvironment(
            skills_root=skills_root,
            skill_name=str(avatar["skill"]),
        )
        version = environment.resolve_active_version()
        if not version:
            raise FileNotFoundError("profile avatar runtime is unavailable")
        data_root = environment.data_root(version)
        broker = get_blob_storage_broker(ctx)
        binding = broker.bind(
            owner_ref=f"skill:{avatar['skill']}",
            logical_name=str(avatar["logical_name"]),
            requirements=BlobStorageRequirements(),
            scope_root=data_root / "files",
        )
        digest = f"sha256:{avatar['digest']}"
        path = await asyncio.to_thread(
            broker.materialize_digest,
            binding,
            digest,
            owner_ref=f"skill:{avatar['skill']}",
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="profile avatar is unavailable") from exc
    except (ValueError, NotImplementedError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    response_path = path
    response_filename = safe_filename
    try:
        cache_accessor = getattr(ctx.paths, "cache_dir")
        cache_root = Path(cache_accessor() if callable(cache_accessor) else cache_accessor)
        response_path = await asyncio.to_thread(
            _materialize_profile_avatar_thumbnail,
            Path(path),
            cache_root=cache_root,
            digest=str(avatar["digest"]),
            size=int(size),
        )
        response_filename = f"avatar-{str(avatar['digest'])[:12]}-{int(size)}.webp"
    except Exception:
        # Pillow/derivative cache is an optimization.  The authenticated
        # original remains a correct fallback and must keep profile chrome up.
        response_path = path
    media_type = _profile_avatar_media_type(response_filename)
    return FileResponse(
        response_path,
        media_type=media_type,
        filename=response_filename,
        content_disposition_type="inline",
        headers={
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, max-age=3600",
            "ETag": f'"sha256:{avatar["digest"]}:thumb:{int(size)}"',
        },
    )


@router.get("/options", dependencies=[Depends(require_token)])
def get_personalization_options(ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    languages = _language_options(ctx)
    return {
        "ok": True,
        "options": {
            "languages": languages,
            "locales": [
                {"value": str(item.get("locale") or item.get("value") or ""), "label": str(item.get("locale") or item.get("value") or "")}
                for item in languages
                if str(item.get("locale") or item.get("value") or "").strip()
            ],
            "timezones": _timezone_options(),
            "scopes": _workspace_scope_options(ctx),
            "devices": _device_options(),
        },
    }


@router.get("/current-user/profile", dependencies=[Depends(require_token)])
def get_current_user_profile(ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    service = _profile(ctx)
    return {"ok": True, "profile": _profile_view(service.get_profile())}


@router.patch("/current-user/profile", dependencies=[Depends(require_token)])
def update_current_user_profile(body: dict[str, Any], ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        service = _profile(ctx)
        profile = service.update_profile(_profile_patch(body), actor=_actor(ctx))
        personalization_runtime.invalidate_current_user_header_settings(ctx)
        return {"ok": True, "profile": _profile_view(profile)}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/current-user/preferences", dependencies=[Depends(require_token)])
def get_current_user_preferences(ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    service = _profile(ctx)
    return {"ok": True, "preferences": service.get_preferences()}


@router.patch("/current-user/preferences", dependencies=[Depends(require_token)])
def update_current_user_preferences(body: dict[str, Any], ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        service = _profile(ctx)
        preferences = service.update_preferences(_preferences_patch(body), actor=_actor(ctx))
        personalization_runtime.invalidate_current_user_header_settings(ctx)
        return {"ok": True, "preferences": preferences}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/policy/explain", dependencies=[Depends(require_token)])
def explain_policy(
    action: str,
    subject_kind: str = Query(default="user"),
    subject_id: str | None = Query(default=None),
    scope_kind: str | None = Query(default=None),
    scope_id: str | None = Query(default=None),
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        actor = _actor(ctx)
        subject = SubjectRef(subject_kind, subject_id or actor.id) if subject_kind and (subject_id or actor.id) else None
        scope = ScopeRef(scope_kind, scope_id) if scope_kind and scope_id else None
        decision = _access(ctx).evaluate(actor=actor, action=action, subject=subject, scope=scope)
        return {"ok": True, "decision": decision.to_dict()}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/invites/guest", dependencies=[Depends(require_token)])
def create_guest_invite(
    body: GuestInviteCreateRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        invite_id = f"guest-{uuid4().hex}"
        service = _access(ctx)
        invite = service.create_guest_join_link(
            invite_id=invite_id,
            scope=_scope(body.scope, ctx),
            issued_by=_actor(ctx),
            expires_at=_expires_in(body.expires_in_minutes),
            max_sessions=body.max_sessions,
        )
        return {"ok": True, "invite": _public_invite_view(invite, request, ctx)}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/invites/targeted", dependencies=[Depends(require_token)])
def create_targeted_invite(
    body: TargetedInviteCreateRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        hint = str(body.profile_hint or "").strip()
        if not hint:
            raise ValueError("profile_hint is required")
        invite_id = f"invite-{uuid4().hex}"
        service = _access(ctx)
        invite = service.create_targeted_invite_link(
            invite_id=invite_id,
            scope=_scope(body.scope, ctx),
            role=body.role,
            issued_by=_actor(ctx),
            profile_hint=hint,
            expires_at=_expires_in(body.expires_in_minutes),
            constraints=GrantConstraint(),
        )
        subject_id = _safe_id(
            body.subject_id or f"user-{uuid4().hex}", fallback=f"user-{uuid4().hex}"
        )
        stored = service.store.update_invite(invite_id, {"subject_id": subject_id})
        return {"ok": True, "invite": _public_invite_view(stored, request, ctx)}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/devices/pairing-links", dependencies=[Depends(require_token)])
def create_device_pairing_link(
    body: DevicePairingLinkCreateRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        invite_id = f"device-{uuid4().hex}"
        invite = _access(ctx).create_device_pairing_link(
            invite_id=invite_id,
            subject=_user_subject(body.subject_id, fallback="paired-user"),
            scope=_scope(body.scope, ctx),
            role=body.role,
            issued_by=_actor(ctx),
            expires_at=_expires_in(body.expires_in_minutes),
            device_id=body.device_id,
            device_name=body.device_name,
        )
        return {"ok": True, "invite": _public_invite_view(invite, request, ctx)}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/recovery/admin-links", dependencies=[Depends(require_token)])
def create_admin_recovery_link(
    body: AdminRecoveryLinkCreateRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        invite_id = f"recovery-{uuid4().hex}"
        recovery_id = f"recovery-{uuid4().hex}"
        result = _access(ctx).create_admin_recovery_link(
            invite_id=invite_id,
            recovery_id=recovery_id,
            subject=_user_subject(body.subject_id, fallback="recovery-user"),
            scope=_scope(body.scope, ctx),
            issued_by=_actor(ctx),
            expires_at=_expires_in(body.expires_in_minutes),
            replacement_device_id=body.replacement_device_id,
            revoked_device_ids=tuple(_safe_id(item, fallback="device") for item in body.revoked_device_ids),
            reason=body.reason,
        )
        invite = _public_invite_view(result["invite"], request, ctx)
        return {"ok": True, "invite": invite, "recovery": result["recovery"]}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/invites", dependencies=[Depends(require_token)])
def list_invites(request: Request, ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    service = _access(ctx)
    return {
        "ok": True,
        "invites": [_public_invite_view(item, request, ctx) for item in _listed_invites(service)],
    }


@router.get("/invites/{invite_id}/preview")
def preview_invite(invite_id: str, ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        preview = _access(ctx).preview_invite(invite_id)
        if preview.get("kind") == "desktop_join_link":
            preview = _desktop_browser_invite(preview, ctx)
        return {"ok": True, "preview": preview}
    except Exception as exc:
        raise _http_error(exc) from exc


def _claimed_browser_session_response(service: Any, result: dict[str, Any], *, claim_secret: str | None = None) -> dict[str, Any]:
    """Return proof of the session Core just created, with its existing rights."""
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal

    session = result["session"]
    session_id = str(session["session_id"])
    device_id = str(session.get("device_id") or result["device"]["device_id"])
    principal = DesktopPrincipal(SubjectRef("session", session_id), session_id)
    credential = DesktopAccessService(service).issue_credential(principal, secret=claim_secret)
    if claim_secret:
        service.store.update_invite(result['invite']['invite_id'], {'_browser_claim': {
            'secret_hash': hashlib.sha256(claim_secret.encode()).hexdigest(), 'session_id': session_id}})
    return {"ok": True, **result, "session_id": session_id, "device_id": device_id,
            "desktop_credential": credential}


def _resume_verified_browser_claim(service: Any, invite_id: str, claim_secret: str | None) -> dict[str, Any] | None:
    """Retry a lost claim response only with the original browser's secret."""
    if not claim_secret:
        return None
    invite = service.store.get_invite(invite_id) or {}
    replay = invite.get('_browser_claim') or {}
    if invite.get('status') != 'accepted' or not hmac.compare_digest(
            str(replay.get('secret_hash') or ''), hashlib.sha256(claim_secret.encode()).hexdigest()):
        return None
    from adaos.services.desktop_access import DesktopAccessService
    session_id = str(replay['session_id'])
    token = f'adaos-desktop-v1.{session_id}.{claim_secret}'
    DesktopAccessService(service).authenticate(token)
    session = service.store.get_session(session_id) or {}
    device_id = str(session['device_id'])
    device = service.store.get_device_key(device_id)
    expiry = session['desktop_credential']['expires_at']
    public_session = {key: value for key, value in session.items()
                      if key not in {'desktop_credential', 'tool_credential'}}
    public_invite = {key: value for key, value in invite.items() if key != '_browser_claim'}
    return {'ok': True, 'invite': public_invite, 'device': device, 'session': public_session,
            'session_id': session_id, 'device_id': device_id,
            'desktop_credential': {'access_token': token, 'token_type': 'Bearer', 'expires_at': expiry}}


@router.post("/invites/{invite_id}/claim")
def claim_invite(invite_id: str, body: InviteClaimRequest, ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        service = _access(ctx)
        preview = service.preview_invite(invite_id)
        kind = str(preview.get("kind") or "")
        session_id = str(body.session_id or body.subject_id or f"join-{uuid4().hex}").strip()
        claim_device_id = str(body.device_id or session_id or "").strip()
        desktop_invite = ((preview.get("scope") or {}).get("kind") == "webspace"
                          and kind not in {'device_pairing_link', 'admin_recovery_link'})
        if desktop_invite:
            from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal

            # Possession of a desktop invitation authenticates this new
            # participation session, never an existing user named by the body.
            session_id = f"desktop-{uuid4().hex}"
            subject = SubjectRef("session", session_id)
            with service.batch():
                data = service.claim_invite(
                    invite_id, accepted_by=subject, actor=subject, session_id=session_id,
                    expected_scope=_scope(body.expected_scope, ctx) if body.expected_scope else None,
                )
                credential = DesktopAccessService(service).issue_credential(
                    DesktopPrincipal(subject, session_id), ttl_seconds=data.get("session_ttl_seconds") or 3600,
                )
            if kind == "desktop_join_link":
                data = {**data, "kind": "guest_join_link"}
            return {"ok": True, "invite": data, "session_id": session_id,
                    "device_id": claim_device_id, "desktop_credential": credential}
        if kind == "guest_join_link":
            subject = SubjectRef("session", _safe_id(session_id, fallback=f"join-{uuid4().hex}"))
            device_id = claim_device_id
        elif kind == "device_pairing_link":
            subject_id = str(body.subject_id or preview.get("subject_id") or preview.get("profile_hint") or "").strip()
            if not subject_id:
                raise ValueError("subject_id is required for device pairing claim")
            device_id = str(body.device_id or preview.get("device_id") or session_id or "").strip()
            if not device_id:
                raise ValueError("device_id is required for device pairing claim")
            # An invitation authenticates a new browser session. Never replace
            # an existing session named by the unauthenticated request body.
            session_id = f"browser-{uuid4().hex}"
            with service.batch():
                resumed = _resume_verified_browser_claim(service, invite_id, body.claim_secret)
                if resumed:
                    return resumed
                result = service.claim_device_pairing_link(
                    invite_id,
                    subject=_user_subject(subject_id, fallback="paired-user"),
                    actor=_user_subject(subject_id, fallback="paired-user"),
                    device_id=_safe_id(device_id, fallback="paired-device"),
                    key_id=body.key_id,
                    public_key_ref=body.public_key_ref,
                    session_id=session_id,
                    device_name=body.device_name,
                )
                response = _claimed_browser_session_response(service, result, claim_secret=body.claim_secret)
            _sync_browser_device_link(device_id, display_name=body.device_name)
            return response
        elif kind == "admin_recovery_link":
            subject_id = str(body.subject_id or preview.get("subject_id") or preview.get("profile_hint") or "").strip()
            if not subject_id:
                raise ValueError("subject_id is required for admin recovery claim")
            replacement_device_id = str(body.device_id or preview.get("device_id") or session_id or "").strip()
            if not replacement_device_id:
                raise ValueError("device_id is required for admin recovery claim")
            session_id = f"browser-{uuid4().hex}"
            with service.batch():
                resumed = _resume_verified_browser_claim(service, invite_id, body.claim_secret)
                if resumed:
                    return resumed
                result = service.complete_admin_recovery_link(
                    invite_id,
                    subject=_user_subject(subject_id, fallback="recovery-user"),
                    replacement_device_id=_safe_id(replacement_device_id, fallback="replacement-device"),
                    key_id=body.key_id,
                    public_key_ref=body.public_key_ref,
                    session_id=session_id,
                    revoke_device_ids=tuple(str(item or "").strip() for item in preview.get("revoked_device_ids") or []),
                )
                response = _claimed_browser_session_response(service, result, claim_secret=body.claim_secret)
            _sync_browser_device_link(replacement_device_id, display_name=body.device_name)
            return response
        else:
            subject_kind = str(body.subject_kind or "user")
            subject_id = str(
                body.subject_id
                or preview.get("subject_id")
                or f"user-{uuid4().hex}"
            ).strip()
            subject = SubjectRef(subject_kind, _safe_id(subject_id, fallback="invited-user"))
        data = service.claim_invite(
            invite_id,
            accepted_by=subject,
            actor=subject,
            expected_scope=_scope(body.expected_scope, ctx) if body.expected_scope else None,
            session_id=_safe_id(session_id, fallback=subject.id) if session_id else None,
        )
        if kind == "guest_join_link":
            _sync_guest_browser_link(
                device_id,
                session_id=session_id,
                display_name=body.device_name,
                expires_at=preview.get("expires_at"),
            )
        elif kind == "targeted_invite_link":
            _sync_browser_device_link(claim_device_id, display_name=body.device_name)
            display_name = str(
                body.display_name or preview.get("profile_hint") or ""
            ).strip()
            if display_name:
                _profile(ctx).update_profile(
                    {"display_name": display_name},
                    user_id=subject.id,
                    actor=subject,
                )
        return {
            "ok": True,
            "invite": data,
            "session_id": session_id,
            "device_id": claim_device_id if kind in {"guest_join_link", "targeted_invite_link"} else None,
            "desktop_credential": None,
        }
    except Exception as exc:
        raise _http_error(exc) from exc


@router.patch("/current-user/settings", dependencies=[Depends(require_token)])
def update_current_user_settings(
    body: dict[str, Any],
    background_tasks: BackgroundTasks,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        service = _profile(ctx)
        actor = _actor(ctx)
        profile_patch = body.get("profile") if isinstance(body.get("profile"), Mapping) else {}
        preferences_patch = body.get("preferences") if isinstance(body.get("preferences"), Mapping) else {}
        with service.access.batch():
            clean_profile_patch = _profile_patch(profile_patch)
            clean_preferences_patch = _preferences_patch(preferences_patch)
            profile = service.update_profile(clean_profile_patch, actor=actor, emit_event=False)
            preferences = service.update_preferences(clean_preferences_patch, actor=actor, emit_event=False)
            settings = service.header_settings()
        personalization_runtime.invalidate_current_user_header_settings(ctx)
        revision = float(settings.get("preferences_revision") or 0)
        background_tasks.add_task(service.emit_profile_changed, profile.user_id, profile.settings)
        background_tasks.add_task(
            service.emit_preferences_changed,
            profile.user_id,
            clean_preferences_patch,
            revision,
        )
        return {
            "ok": True,
            "profile": _profile_view(profile),
            "preferences": preferences,
            "settings": settings,
        }
    except Exception as exc:
        raise _http_error(exc) from exc


@router.get("/admin/summary", dependencies=[Depends(require_token)])
def admin_summary(
    audit_limit: int = Query(default=50, ge=1, le=200),
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        return {"ok": True, "summary": _access(ctx).admin_summary(actor=_actor(ctx), audit_limit=audit_limit)}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/admin/grants", dependencies=[Depends(require_token)])
def admin_grant_role(body: AdminGrantRequest, ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    try:
        result = _access(ctx).grant_role_preset(
            subject=_user_subject(body.subject_id, fallback="granted-user"),
            scope=_scope(body.scope, ctx),
            role=body.role,
            actor=_actor(ctx),
            expires_at=_optional_expires_in(body.expires_in_minutes),
        )
        return {"ok": True, **result}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/admin/devices/{device_id}/revoke", dependencies=[Depends(require_token)])
def admin_revoke_device(
    device_id: str,
    body: AdminRevokeRequest,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        token = _safe_id(device_id, fallback="device")
        data = _access(ctx).revoke_device(token, actor=_actor(ctx), reason=body.reason)
        _deny_browser_link(token)
        return {"ok": True, "device": data}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/admin/sessions/{session_id}/tool-credential", dependencies=[Depends(require_token)])
def admin_issue_session_tool_credential(session_id: str, body: SessionToolCredentialRequest,
                                        request: Request, response: Response, ctx: AgentContext = Depends(get_ctx)) -> dict[str, Any]:
    from adaos.services.policy.session_credentials import issue_tool_credential
    from adaos.services.policy.caller import CallerAccessDenied

    try:
        credential = issue_tool_credential(_access(ctx), session_id=session_id, skill_name=body.skill_name,
                                          actor=request.state.adaos_verified_caller, ttl_seconds=body.ttl_seconds)
        response.headers["Cache-Control"] = "no-store"
        response.headers["Pragma"] = "no-cache"
        return {"ok": True, **credential}
    except CallerAccessDenied as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


@router.post("/admin/sessions/{session_id}/revoke", dependencies=[Depends(require_token)])
def admin_revoke_session(
    session_id: str,
    body: AdminRevokeRequest,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        token = _safe_id(session_id, fallback="session")
        data = _access(ctx).revoke_session(token, actor=_actor(ctx), reason=body.reason)
        _deny_browser_link(token)
        return {"ok": True, "session": data}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/invites/{invite_id}/revoke", dependencies=[Depends(require_token)])
def revoke_invite(
    invite_id: str,
    body: InviteRevokeRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        data = _access(ctx).revoke_invite(invite_id, actor=_actor(ctx), reason=body.reason)
        _register_root_invite_revocation(data, request, ctx, reason=body.reason)
        return {"ok": True, "invite": data}
    except Exception as exc:
        raise _http_error(exc) from exc


@router.post("/invites/{invite_id}/guest-sessions/revoke", dependencies=[Depends(require_token)])
def revoke_guest_sessions(
    invite_id: str,
    body: InviteRevokeRequest,
    request: Request,
    ctx: AgentContext = Depends(get_ctx),
) -> dict[str, Any]:
    try:
        data = _access(ctx).revoke_guest_join_sessions(invite_id, actor=_actor(ctx), reason=body.reason)
        _register_root_invite_revocation(data, request, ctx, reason=body.reason, guest_sessions_only=True)
        return {"ok": True, "invite": data}
    except Exception as exc:
        raise _http_error(exc) from exc
