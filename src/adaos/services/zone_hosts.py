from __future__ import annotations

import re
from typing import Final
from urllib.parse import urlsplit

from adaos.services.runtime_environment import normalize_env_type
from adaos.services.zone_directory import configured_replica

CENTRAL_PUBLIC_HOST: Final[str] = "api.inimatic.com"
RU_PUBLIC_HOST: Final[str] = "ru.api.inimatic.com"
PUBLIC_APP_HOST: Final[str] = "inimatic.com"
CENTRAL_INTEGRATION_INGRESS_HOST: Final[str] = "integrations.inimatic.com"
RU_INTEGRATION_INGRESS_HOST: Final[str] = "ru.integrations.inimatic.com"
DEFAULT_PUBLIC_ZONE_ID: Final[str] = "us"
DEFAULT_PUBLIC_ROOT_BASE_URL: Final[str] = f"https://{CENTRAL_PUBLIC_HOST}"
DEFAULT_PUBLIC_APP_BASE_URL: Final[str] = f"https://{PUBLIC_APP_HOST}"
_CLIENT_BRANCH_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_LEGACY_CLIENT_BASES = {"https://app.inimatic.com", "https://inimatic.web.app", "https://inimatic.firebaseapp.com"}
CANONICAL_ZONE_IDS: Final[tuple[str, ...]] = ("us", "eu", "ru", "in", "ch")
CENTRAL_ZONE_IDS: Final[tuple[str, ...]] = ("us", "eu", "in", "ch")

ZONE_ALIASES: Final[dict[str, str]] = {
    "api": "us",
    "central": "us",
    "default": "us",
    "global": "us",
    "world": "us",
    "usa": "us",
    "na": "us",
    "north-america": "us",
    "eu": "eu",
    "de": "eu",
    "europe": "eu",
    "europe-west": "eu",
    "ru": "ru",
    "rus": "ru",
    "russia": "ru",
    "ru-ru": "ru",
    "in": "in",
    "india": "in",
    "bharat": "in",
    "ch": "ch",
    "cn": "ch",
    "china": "ch",
}


def resolve_public_app_base_url(env_type: str, source_branch: str | None, configured: str = "") -> str:
    """Return the management client for this environment, independently of the API zone."""
    base = str(configured or "").strip().rstrip("/")
    if base and base.lower() not in _LEGACY_CLIENT_BASES:
        return base
    if normalize_env_type(env_type) != "dev":
        return DEFAULT_PUBLIC_APP_BASE_URL
    branch = (source_branch or "").strip().lower()
    if branch == "main" or not _CLIENT_BRANCH_LABEL.fullmatch(branch):
        branch = "dev2027"
    return f"https://{branch}.{PUBLIC_APP_HOST}"


def canonical_zone_id(value: str | None) -> str | None:
    raw = str(value or "").strip().lower()
    if not raw:
        return None
    replica = configured_replica()
    if replica is not None:
        zones = {zone["id"] for zone in replica.snapshot()["zones"] if zone["state"] != "disabled"}
        return raw if raw in zones else ZONE_ALIASES.get(raw) if ZONE_ALIASES.get(raw) in zones else None
    return ZONE_ALIASES.get(raw, raw if raw in CANONICAL_ZONE_IDS else None)


def default_zone_for_server(server_zone_id: str | None) -> str:
    canonical = canonical_zone_id(server_zone_id)
    replica = configured_replica()
    if replica is not None:
        return canonical or replica.snapshot()["defaultZoneId"]
    return "ru" if canonical == "ru" else "us"


def supported_zone_ids_for_server(server_zone_id: str | None) -> tuple[str, ...]:
    canonical = canonical_zone_id(server_zone_id)
    if configured_replica() is not None:
        return (canonical,) if canonical else ()
    return ("ru",) if canonical == "ru" else CENTRAL_ZONE_IDS


def resolve_zone_for_server(requested_zone_id: str | None, server_zone_id: str | None) -> str:
    canonical_requested = canonical_zone_id(requested_zone_id)
    supported = supported_zone_ids_for_server(server_zone_id)
    if canonical_requested in supported:
        return canonical_requested
    return default_zone_for_server(server_zone_id)


def zone_public_host(zone_id: str | None) -> str:
    canonical = canonical_zone_id(zone_id)
    replica = configured_replica()
    if replica is not None:
        return urlsplit(replica.resolve(canonical)["apiBase"]).hostname
    return RU_PUBLIC_HOST if canonical == "ru" else CENTRAL_PUBLIC_HOST


def zone_public_base_url(zone_id: str | None, *, scheme: str = "https") -> str:
    normalized_scheme = str(scheme or "https").strip().lower()
    if normalized_scheme not in {"http", "https"}:
        normalized_scheme = "https"
    return f"{normalized_scheme}://{zone_public_host(zone_id)}"


def zone_integration_ingress_host(zone_id: str | None) -> str:
    """Return the physical callback authority admitted for a subnet zone.

    Logical central zones currently share one Root ingress authority.  The RU
    zone is isolated.  Callers must use this placement mapping instead of
    constructing a hostname from a zone id.
    """

    canonical = canonical_zone_id(zone_id)
    if configured_replica() is not None:
        # New zones do not inherit production callback authority implicitly.
        if canonical not in CANONICAL_ZONE_IDS:
            raise ValueError("integration ingress is not configured for this zone")
    return RU_INTEGRATION_INGRESS_HOST if canonical == "ru" else CENTRAL_INTEGRATION_INGRESS_HOST


def zone_integration_ingress_base_url(
    zone_id: str | None, *, scheme: str = "https"
) -> str:
    normalized_scheme = str(scheme or "https").strip().lower()
    if normalized_scheme not in {"http", "https"}:
        normalized_scheme = "https"
    return f"{normalized_scheme}://{zone_integration_ingress_host(zone_id)}"


def zone_public_nats_ws_url(zone_id: str | None, *, path: str = "/nats") -> str:
    normalized_path = str(path or "/nats").strip() or "/nats"
    if not normalized_path.startswith("/"):
        normalized_path = f"/{normalized_path}"
    return f"wss://{zone_public_host(zone_id)}{normalized_path}"
