"""Move public signed Application catalogs through the registered Hub's Root."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
from typing import Any

import anyio

from adaos.domain.artifact_release import canonical_json_bytes, sha256_digest
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock, read_atomic_json
from adaos.services.root.client import RootHttpClient
from adaos.services.runtime_identity import runtime_shared_state_write_authorized

from .federated_catalog_publisher import publisher_metadata_directory
from .registry_federation import ApplicationFederationProjection
from .store import ApplicationStore
from .trusted_metadata import TrustedMetadataAuthority, TrustedMetadataError
from .trusted_metadata_delta import CATALOG_DELTA_SCHEMA


_SUBSCRIPTIONS_SCHEMA = "adaos.application.root_catalog_subscriptions.v1"
_POLL_SECONDS = 300
_log = logging.getLogger("adaos.application.federated_catalog")


@dataclass(frozen=True, slots=True)
class RootCatalogSource:
    publisher_ref: str
    metadata_root_key_id: str

    def __post_init__(self):
        if not isinstance(self.publisher_ref, str) or not re.fullmatch(r"subnet:[a-z0-9][a-z0-9_.-]{0,127}", self.publisher_ref):
            raise TrustedMetadataError("Application catalog requires an exact publisher subnet")
        if not isinstance(self.metadata_root_key_id, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", self.metadata_root_key_id):
            raise TrustedMetadataError("Application catalog requires a pinned metadata root")


def _federation(ctx) -> ApplicationFederationProjection:
    return ApplicationRegistryProjection(Path(ctx.paths.state_dir())).federation


def _hub_root(ctx) -> RootHttpClient:
    from adaos.services.zone_hosts import zone_public_base_url

    config = ctx.config
    if str(config.role or "").lower() != "hub":
        raise TrustedMetadataError("Root catalog exchange belongs to the registered Hub")
    fallback = None if config.root_settings.base_url else zone_public_base_url(config.zone_id)
    client = RootHttpClient.from_hub_config(config, fallback_base_url=fallback)
    if client is None:
        raise TrustedMetadataError("Root catalog exchange requires the Hub certificate")
    return client


def _subscription_path(federation: ApplicationFederationProjection) -> Path:
    return federation.registry.root / "root-catalog-subscriptions.json"


def _subscriptions(path: Path) -> dict[str, RootCatalogSource]:
    try:
        raw = read_atomic_json(path)
    except FileNotFoundError:
        return {}
    if not isinstance(raw, dict) or raw.get("schema") != _SUBSCRIPTIONS_SCHEMA or not isinstance(raw.get("sources"), dict):
        raise TrustedMetadataError("Root catalog subscriptions are invalid")
    return {publisher: RootCatalogSource(publisher, pin) for publisher, pin in raw["sources"].items()}


def _save_subscriptions(path: Path, sources: dict[str, RootCatalogSource]) -> None:
    atomic_write_json(path, {"schema": _SUBSCRIPTIONS_SCHEMA,
                            "sources": {name: source.metadata_root_key_id for name, source in sources.items()}})


def publish_root_catalog(ctx) -> dict[str, Any]:
    """Deliver the publisher's already generated public metadata bundle."""
    client = _hub_root(ctx)
    subnet = str(ctx.config.subnet_id).removeprefix("subnet:")
    publisher_ref = "subnet:" + subnet
    store = ApplicationStore(Path(ctx.paths.state_dir()))
    path = publisher_metadata_directory(store, publisher_ref)
    if not (path / "index.json").is_file():
        raise TrustedMetadataError("export the subnet metadata before publishing it through Root")
    authority = TrustedMetadataAuthority(path, publisher_ref=publisher_ref)
    bundle = authority.current()
    wire = canonical_json_bytes(bundle)
    answer = client.put_application_catalog_bundle(wire)
    expected = {"publisher_ref": publisher_ref, "generation": bundle["generation"], "transport_digest": sha256_digest(wire)}
    if answer.get("ok") is not True or any(answer.get(key) != value for key, value in expected.items()):
        raise TrustedMetadataError("Root catalog publication receipt differs from the submitted generation")
    return {"status": "published", **expected, "stored": bool(answer.get("stored"))}


def _fetch(
    client: RootHttpClient, source: RootCatalogSource, *, accepted_digest: str | None = None, allow_delta: bool = False,
) -> dict | None:
    data = client.get_application_catalog_bundle(source.publisher_ref.removeprefix("subnet:"),
                                                 accepted_digest=accepted_digest, allow_delta=allow_delta)
    if data is None:
        return None
    bundle = json.loads(data)
    if not isinstance(bundle, dict):
        raise TrustedMetadataError("Root returned an invalid Application catalog envelope")
    if bundle.get("schema") == CATALOG_DELTA_SCHEMA and (not allow_delta or bundle.get("base_bundle_digest") != accepted_digest):
        raise TrustedMetadataError("Root returned a delta for a different Application catalog base")
    return bundle


def follow_root_catalog(ctx, source: RootCatalogSource) -> dict[str, Any]:
    """Admit the first pinned generation before enabling periodic delivery."""
    bundle = _fetch(_hub_root(ctx), source)
    if bundle is None:
        raise TrustedMetadataError("Root omitted the initial Application catalog")
    federation = _federation(ctx)
    path = _subscription_path(federation)
    with mutation_lock(path.with_suffix(".lock")):
        sources = _subscriptions(path)
        if source.publisher_ref in sources and sources[source.publisher_ref] != source:
            raise TrustedMetadataError("remove the existing Root catalog subscription before changing its pin")
        federation.import_catalog_exchange(source.metadata_root_key_id, bundle, publisher_ref=source.publisher_ref)
        if source.publisher_ref not in sources:
            sources[source.publisher_ref] = source
            _save_subscriptions(path, sources)
    return federation.catalog_diagnostics(source.metadata_root_key_id) | {"delivery": "following"}


def unfollow_root_catalog(ctx, source: RootCatalogSource) -> dict[str, Any]:
    """Stop delivery while retaining the last admitted observation and its expiry."""
    path = _subscription_path(_federation(ctx))
    with mutation_lock(path.with_suffix(".lock")):
        sources = _subscriptions(path)
        changed = sources.get(source.publisher_ref) == source
        if changed:
            del sources[source.publisher_ref]
            _save_subscriptions(path, sources)
    return {"status": "unfollowed" if changed else "not_following", "publisher_ref": source.publisher_ref}


def _accepted_transport_digest(federation: ApplicationFederationProjection, source: RootCatalogSource) -> str | None:
    diagnostic = federation.catalog_diagnostics(source.metadata_root_key_id)
    return diagnostic.get("accepted_bundle_digest") if diagnostic["status"] == "current" else None


def _admit_followed_catalog(federation: ApplicationFederationProjection, source: RootCatalogSource, bundle: dict) -> None:
    path = _subscription_path(federation)
    with mutation_lock(path.with_suffix(".lock")):
        if not runtime_shared_state_write_authorized() or _subscriptions(path).get(source.publisher_ref) != source:
            return
        federation.import_catalog_exchange(source.metadata_root_key_id, bundle, publisher_ref=source.publisher_ref)


async def refresh_followed_catalogs(ctx) -> None:
    """One bounded-response pass. Network wait and native intake run off the owner loop."""
    if not runtime_shared_state_write_authorized() or str(ctx.config.role or "").lower() != "hub":
        return
    federation = _federation(ctx)
    sources = await asyncio.to_thread(_subscriptions, _subscription_path(federation))
    if not sources:
        return
    client = await asyncio.to_thread(_hub_root, ctx)
    for source in sources.values():
        try:
            accepted = await asyncio.to_thread(_accepted_transport_digest, federation, source)
            bundle = await asyncio.to_thread(_fetch, client, source, accepted_digest=accepted, allow_delta=True)
            if bundle is not None:
                # Shutdown or unfollow can cancel a network wait without
                # leaving an intake that can later change projection state.
                try:
                    await anyio.to_thread.run_sync(_admit_followed_catalog, federation, source, bundle)
                except TrustedMetadataError as exc:
                    if bundle.get("schema") != CATALOG_DELTA_SCHEMA:
                        raise
                    _log.warning("Root Application catalog delta declined publisher=%s error_type=%s",
                                 source.publisher_ref, type(exc).__name__)
                    full = await asyncio.to_thread(_fetch, client, source)
                    if full is not None:
                        await anyio.to_thread.run_sync(_admit_followed_catalog, federation, source, full)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.warning("Root Application catalog refresh unavailable publisher=%s error_type=%s status=%s",
                         source.publisher_ref, type(exc).__name__, getattr(exc, "status_code", None))


async def run_root_catalog_refresh(ctx) -> None:
    while True:
        try:
            await refresh_followed_catalogs(ctx)
        except (OSError, RuntimeError, ValueError) as exc:
            _log.warning("Root Application catalog subscriptions unavailable error_type=%s", type(exc).__name__)
        await asyncio.sleep(_POLL_SECONDS)
