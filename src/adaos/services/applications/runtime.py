from __future__ import annotations

import os
import json
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, Any, Callable, Mapping
from urllib.parse import urlsplit

from .service import ApplicationExecutor, ApplicationService
from .store import ApplicationStore

if TYPE_CHECKING:
    from adaos.services.agent_context import AgentContext


_LOCK = RLock()
_EXECUTOR: ApplicationExecutor | None = None
_OPERATION_PUBLISHER: Callable[[Mapping[str, Any]], Any] | None = None
_REPORT_SERVICE: Any | None = None
_REPORT_FACTORY: Callable[[], Any] | None = None
_DISTRIBUTION_SERVICE: Any | None = None
_DISTRIBUTION_FACTORY: Callable[[], Any] | None = None
_DISTRIBUTION_KEY_FACTORY: Callable[[], Any] | None = None
_DISTRIBUTION_KEY: Any = None
_STABLE_SOURCE_PUBLISHER: Callable[..., Mapping[str, Any]] | None = None
_SERVICES: dict[str, ApplicationService] = {}


def register_application_executor(executor: ApplicationExecutor | None) -> None:
    global _EXECUTOR
    with _LOCK:
        _EXECUTOR = executor
        _SERVICES.clear()


def register_application_operation_publisher(
    publisher: Callable[[Mapping[str, Any]], Any] | None,
) -> None:
    global _OPERATION_PUBLISHER
    with _LOCK:
        _OPERATION_PUBLISHER = publisher
        _SERVICES.clear()


def register_development_report_service(service: Any | None) -> None:
    global _REPORT_FACTORY, _REPORT_SERVICE
    with _LOCK:
        _REPORT_SERVICE = service
        _REPORT_FACTORY = None


def register_development_report_service_factory(factory: Callable[[], Any] | None) -> None:
    global _REPORT_FACTORY, _REPORT_SERVICE
    with _LOCK:
        _REPORT_FACTORY = factory
        _REPORT_SERVICE = None


def register_application_distribution_service(service: Any | None) -> None:
    global _DISTRIBUTION_FACTORY, _DISTRIBUTION_SERVICE, _DISTRIBUTION_KEY_FACTORY, _DISTRIBUTION_KEY
    with _LOCK:
        _DISTRIBUTION_SERVICE = service
        _DISTRIBUTION_FACTORY = None
        _DISTRIBUTION_KEY_FACTORY = None
        _DISTRIBUTION_KEY = None


def register_application_distribution_service_factory(
    factory: Callable[[], Any] | None,
    *, source_key_factory: Callable[[], Any] | None = None,
) -> None:
    global _DISTRIBUTION_FACTORY, _DISTRIBUTION_SERVICE, _DISTRIBUTION_KEY_FACTORY, _DISTRIBUTION_KEY
    with _LOCK:
        _DISTRIBUTION_FACTORY = factory
        _DISTRIBUTION_SERVICE = None
        _DISTRIBUTION_KEY_FACTORY = source_key_factory
        _DISTRIBUTION_KEY = None


def get_application_distribution_service() -> Any:
    global _DISTRIBUTION_SERVICE, _DISTRIBUTION_KEY
    with _LOCK:
        key = _DISTRIBUTION_KEY_FACTORY() if _DISTRIBUTION_KEY_FACTORY is not None else None
        if _DISTRIBUTION_KEY_FACTORY is not None and key != _DISTRIBUTION_KEY:
            _DISTRIBUTION_SERVICE = None
        if _DISTRIBUTION_SERVICE is None and _DISTRIBUTION_FACTORY is not None:
            _DISTRIBUTION_SERVICE = _DISTRIBUTION_FACTORY()
            _DISTRIBUTION_KEY = key
        if _DISTRIBUTION_SERVICE is None:
            raise RuntimeError("Application distribution service is not configured")
        return _DISTRIBUTION_SERVICE


def create_local_application_distribution_service(ctx: AgentContext) -> Any:
    """Compose the local distribution service without booting deployment runtimes."""

    from adaos.services.artifact_pipeline.candidates import CandidateStore
    from adaos.services.artifact_pipeline.channels import ReleaseRepository
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
    from adaos.services.artifact_pipeline.runtime_trust import (
        compose_artifact_trust_runtime,
    )
    from adaos.services.root.service import RootDeveloperService

    from .distribution import ApplicationDistributionService

    state_dir = Path(ctx.paths.state_dir()).resolve()
    artifact_root = state_dir / "artifact_pipeline"
    developer = RootDeveloperService(ctx=ctx)
    remote_repository = developer.artifact_release_repository(
        role="hub"
    )
    trust = compose_artifact_trust_runtime(
        state_root=artifact_root,
        client=remote_repository.client,
        verify=remote_repository.verify,
        cert=remote_repository.cert,
    )
    if trust.admission is None:
        raise RuntimeError(
            "Application publication requires required artifact attestation mode"
        )
    from adaos.services.source_policy import source_policy
    from .publication_readiness import verify_candidate_publication_tests
    from .source_projection import StableSourceProjectionService
    candidates = CandidateStore(artifact_root / "candidates")
    def prepare_distribution(candidate_id):
        return developer._artifact_publication_service(
            developer._load_config(), migrate_legacy_layouts=False,
        ).prepare_candidate_distribution(candidate_id)
    return ApplicationDistributionService(
        applications=get_application_service(state_dir),
        candidates=candidates,
        releases=ReleaseRepository(artifact_root / "release-cache", source_branch=str(source_policy(ctx.config)["branch"])),
        packages=ContentAddressedPackageStore(artifact_root / "packages"),
        remote=remote_repository,
        admission=trust.admission,
        prepare_candidate_distribution=prepare_distribution,
        verify_candidate_tests=lambda candidate: verify_candidate_publication_tests(ctx, candidate),
        prepare_prerelease_catalog=lambda application_id, release_digest, **kwargs: (
            StableSourceProjectionService(get_application_service(state_dir),
                publisher=get_stable_source_publisher()).prepare_prerelease(application_id, release_digest, **kwargs)
        ),
        addressed_report_validator=lambda application_id, release_digest, report_ids: (
            get_development_report_service().validate_release_addresses(
                application_id,
                release_digest,
                report_ids,
            )
        ),
        release_announcer=lambda application_id, release_digest: (
            get_development_report_service().announce_release(
                application_id,
                release_digest,
            )
        ),
    )


def resolve_application_distribution_service(ctx: AgentContext) -> Any:
    """Use the configured runtime service or compose the same service for a CLI."""

    with _LOCK:
        configured = _DISTRIBUTION_SERVICE is not None or _DISTRIBUTION_FACTORY is not None
    if configured:
        return get_application_distribution_service()
    return create_local_application_distribution_service(ctx)


def register_stable_source_publisher(
    publisher: Callable[..., Mapping[str, Any]] | None,
) -> None:
    global _STABLE_SOURCE_PUBLISHER
    with _LOCK:
        _STABLE_SOURCE_PUBLISHER = publisher


def get_stable_source_publisher() -> Callable[..., Mapping[str, Any]]:
    with _LOCK:
        if _STABLE_SOURCE_PUBLISHER is None:
            raise RuntimeError("stable source publisher is not configured")
        return _STABLE_SOURCE_PUBLISHER


def get_development_report_service() -> Any:
    global _REPORT_SERVICE
    with _LOCK:
        if _REPORT_SERVICE is None and _REPORT_FACTORY is not None:
            _REPORT_SERVICE = _REPORT_FACTORY()
        if _REPORT_SERVICE is None:
            raise RuntimeError("Development Report service is not configured")
        return _REPORT_SERVICE


def create_local_development_report_service(
    state_dir: Path,
    *,
    subnet_ref: str,
    zone_id: str,
    display_name: str | None = None,
    root_client: Any | None = None,
    directory_client: Any | None = None,
    root_client_for_zone: Callable[[str], Any] | None = None,
) -> Any:
    from adaos.services.agent_context import get_ctx
    from .development_reports import DevelopmentReportService
    from .report_verification_notices import publish_notice
    from .report_directory import SubnetKeyDirectoryAuthority, SubnetKeyDirectoryClient
    from .report_keys import SubnetPurposeKeyStore
    from .report_relay import (
        DurableDevelopmentReportRelay,
        HttpDevelopmentReportRelayPeer,
        RootMailboxDevelopmentReportRelay,
    )
    from .report_classifier import OciDevelopmentReportClassifier
    from adaos.services.root.client import RootHttpClient

    root = Path(state_dir).expanduser().resolve()
    keys = SubnetPurposeKeyStore(root)
    keys.ensure_key(subnet_ref, "message_signing")
    keys.ensure_key(subnet_ref, "message_encryption")
    directory = SubnetKeyDirectoryClient()
    directory_path = str(
        os.getenv("ADAOS_DEVELOPMENT_REPORT_DIRECTORY_PROJECTION") or ""
    ).strip()
    use_root_mailbox = root_client is not None and str(
        os.getenv("ADAOS_DEVELOPMENT_REPORT_ROOT_MAILBOX") or "1"
    ).strip().lower() not in {"0", "false", "no", "off"}
    if use_root_mailbox:
        shared_client = directory_client or root_client
        response = shared_client.publish_development_report_directory_entry(
            subnet_ref=subnet_ref,
            home_zone=zone_id,
            keys=[item.to_dict() for item in keys.list_public(subnet_ref)],
            display_name=display_name,
        )
        shared_projection = response.get("directory") if isinstance(response, Mapping) else None
        if not isinstance(shared_projection, Mapping):
            raise RuntimeError("Root returned no signed Development Report directory")
        directory.update(shared_projection)

        def refresh_directory() -> Mapping[str, Any]:
            refreshed = shared_client.get_shared_development_report_directory()
            projection = refreshed.get("directory") if isinstance(refreshed, Mapping) else None
            if not isinstance(projection, Mapping):
                raise RuntimeError("Root returned no signed Development Report directory")
            return projection
    elif directory_path:
        try:
            shared_projection = json.loads(
                Path(directory_path).expanduser().resolve().read_text(encoding="utf-8")
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError("signed Development Report directory is unreadable") from exc
        directory.update(shared_projection)
        for purpose in ("message_signing", "message_encryption"):
            active = keys.active_key(subnet_ref, purpose)
            directory.key(subnet_ref, active.key_id, purpose, allow_retiring=False)
    else:
        authority = SubnetKeyDirectoryAuthority(root, zone_id=zone_id)
        projection = authority.publish_subnet(
            subnet_ref,
            home_zone=zone_id,
            keys=keys.list_public(subnet_ref),
            display_name=display_name,
        )
        directory.update(projection)
    relay = (
        RootMailboxDevelopmentReportRelay(
            zone_id=zone_id,
            directory=directory,
            client_for_zone=root_client_for_zone or (lambda _zone: root_client),
        )
        if use_root_mailbox
        else DurableDevelopmentReportRelay(root, zone_id=zone_id, directory=directory)
    )
    peer_config_raw = str(
        os.getenv("ADAOS_DEVELOPMENT_REPORT_ROOT_PEERS_JSON") or ""
    ).strip()
    relay_peers: dict[str, HttpDevelopmentReportRelayPeer] = {}
    if peer_config_raw and not use_root_mailbox:
        try:
            peer_config = json.loads(peer_config_raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Development Report Root peer configuration is invalid") from exc
        if not isinstance(peer_config, dict) or len(peer_config) > 32:
            raise RuntimeError("Development Report Root peer configuration is invalid")
        for raw_zone, raw_peer in peer_config.items():
            zone = str(raw_zone or "").strip().lower()
            if not zone or not isinstance(raw_peer, dict) or set(raw_peer) - {
                "base_url", "relay_token", "identity", "ca_path",
            }:
                raise RuntimeError("Development Report Root peer entry is invalid")
            base_url = str(raw_peer.get("base_url") or "").strip().rstrip("/")
            parsed = urlsplit(base_url)
            loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
            if parsed.scheme != "https" and not (parsed.scheme == "http" and loopback):
                raise RuntimeError("Development Report Root peer requires HTTPS")
            ca_path = str(raw_peer.get("ca_path") or "").strip()
            verify: str | bool = ca_path or True
            peer = HttpDevelopmentReportRelayPeer(
                RootHttpClient(base_url=base_url, verify=verify),
                identity=dict(raw_peer.get("identity") or {}),
                relay_token=str(raw_peer.get("relay_token") or ""),
            )
            if peer.zone_id != zone or zone == relay.zone_id:
                raise RuntimeError("Development Report Root peer zone binding is invalid")
            relay.trust_peer(peer.public_identity())
            relay_peers[zone] = peer
    classifier_image = str(
        os.getenv("ADAOS_DEVELOPMENT_REPORT_CLASSIFIER_IMAGE") or ""
    ).strip()
    classifier = (
        OciDevelopmentReportClassifier(
            state_root=root / "applications" / "development_reports",
            image=classifier_image,
            runtime=str(
                os.getenv("ADAOS_DEVELOPMENT_REPORT_CLASSIFIER_RUNTIME") or "docker"
            ),
        )
        if classifier_image
        else None
    )
    return DevelopmentReportService(
        root,
        subnet_ref=subnet_ref,
        application_store=get_application_service(root).store,
        key_store=keys,
        directory=directory,
        relay=relay,
        classifier=classifier,
        relay_peers=relay_peers,
        directory_refresher=refresh_directory if use_root_mailbox else None,
        verification_notice=lambda **notice: publish_notice(get_ctx(), **notice),
    )


def get_application_service(state_dir: Path) -> ApplicationService:
    key = str(Path(state_dir).expanduser().resolve())
    with _LOCK:
        service = _SERVICES.get(key)
        if service is None:
            service = ApplicationService(
                ApplicationStore(Path(key)),
                executor=_EXECUTOR,
                operation_publisher=_OPERATION_PUBLISHER,
            )
            _SERVICES[key] = service
        return service


__all__ = [
    "create_local_application_distribution_service",
    "get_application_service",
    "get_application_distribution_service",
    "get_development_report_service",
    "get_stable_source_publisher",
    "create_local_development_report_service",
    "register_application_executor",
    "register_application_distribution_service",
    "register_application_distribution_service_factory",
    "register_application_operation_publisher",
    "register_development_report_service",
    "register_development_report_service_factory",
    "register_stable_source_publisher",
    "resolve_application_distribution_service",
]
