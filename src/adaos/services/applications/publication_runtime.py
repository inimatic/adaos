"""Execute confirmed public release intents from the durable Core journal."""

import asyncio
import logging
from pathlib import Path

from adaos.sdk.core.decorators import subscribe
from adaos.services.agent_context import get_ctx, use_ctx
from adaos.services.mutation_lock import MutationLockTimeout
from adaos.services.runtime_lifecycle import admit_runtime_work
from adaos.services.runtime_identity import runtime_shared_state_write_authorized

from .development import ApplicationDevelopmentCoordinator, ApplicationDevelopmentOutcomeUnknown
from .registry_navigation import NavigationProjectionUnavailable


_LOG = logging.getLogger(__name__)
_TASKS: dict[Path, asyncio.Task] = {}


def reconcile_queued_publication(owner, coordinator=None) -> None:
    if not runtime_shared_state_write_authorized():
        return
    from adaos.sdk.builder.applications import _replay_development_operation

    if coordinator is None:
        coordinator = ApplicationDevelopmentCoordinator(
            Path(owner.paths.state_dir()),
            require_addressed=bool(getattr(owner, "application_registry_profile_required", False)),
        )
    try:
        queued = coordinator.queued_publications()
    except NavigationProjectionUnavailable as exc:
        # The reconciliation owner prepares/repairs this cut. Do not scan
        # the journal again or infer an empty queue during that interval.
        _LOG.debug("Application publication observation deferred reason=%s", exc.reason_code)
        return
    for item in queued:
        try:
            with admit_runtime_work("applications.publication", item["operation_id"]) as admitted, use_ctx(owner):
                if not admitted:
                    continue
                operation = coordinator.get(item["operation_id"])
                coordinator.recover(operation["operation_id"], actor_ref=operation["actor_ref"],
                    subnet_ref=operation["subnet_ref"], capability="applications.recover",
                    callback=_replay_development_operation, queued_only=True)
            return
        except (MutationLockTimeout, ApplicationDevelopmentOutcomeUnknown):
            continue
        except Exception:
            _LOG.exception("Application publication stopped operation=%s", item["operation_id"])
            return


async def _run(owner, key: Path) -> None:
    coordinator = ApplicationDevelopmentCoordinator(
        key, require_addressed=bool(getattr(owner, "application_registry_profile_required", False)),
    )
    try:
        while True:
            try:
                await asyncio.to_thread(reconcile_queued_publication, owner, coordinator)
            except Exception:
                _LOG.exception("Unable to observe the Application publication queue")
            await asyncio.sleep(2)
    finally:
        _TASKS.pop(key, None)


@subscribe("sys.ready")
async def on_publication_runtime_ready(_event) -> None:
    owner = get_ctx()
    owner = getattr(owner, "authority_context", None) or owner
    key = Path(owner.paths.state_dir())
    if key not in _TASKS or _TASKS[key].done():
        _TASKS[key] = asyncio.create_task(_run(owner, key), name="application-publication")
