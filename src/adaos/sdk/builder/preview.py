"""SDK facade for Builder workbench and scenario preview lifecycle."""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import re
import time
from collections.abc import Mapping
from typing import Any

from adaos.domain.project_events import BUILDER_CONTEXT_SELECTED, BUILDER_PREVIEW_DESIRED
from adaos.services.zone_hosts import DEFAULT_PUBLIC_APP_BASE_URL


def _service():
    from adaos.services.builder.workbench import BuilderWorkbenchService

    return BuilderWorkbenchService.from_context()


def _plain(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _complete(awaitable: Any) -> tuple[Any, bool]:
    """Complete an awaitable synchronously or schedule it on the active loop."""

    if not inspect.isawaitable(awaitable):
        return awaitable, False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(awaitable), False
    loop.create_task(awaitable)
    return None, True


def _has_running_loop() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


def dev_webspace_id(source_webspace_id: str | None = None) -> str:
    """Return the explicitly paired preview webspace for a Builder host."""

    return _service().lookup_preview_webspace_id(source_webspace_id)


def canonical_source_webspace_id(webspace_id: str | None = None) -> str:
    """Resolve the Builder host using explicit relation topology."""

    service = _service()
    resolve = getattr(service, "resolve_source_webspace_id", None)
    if callable(resolve):
        return str(resolve(webspace_id)).strip()
    return str(webspace_id or "desktop").strip() or "desktop"


def action_source_webspace_id(
    webspace_id: str | None = None,
    *,
    current_scenario_id: str | None = None,
) -> str:
    """Resolve the host for a UI action, including bounded Builder self-hosting."""

    service = _service()
    resolve = getattr(service, "resolve_action_source_webspace_id", None)
    if callable(resolve):
        return str(
            resolve(
                webspace_id,
                current_scenario_id=current_scenario_id,
            )
        ).strip()
    return canonical_source_webspace_id(webspace_id)


def get_binding(source_webspace_id: str | None = None) -> dict[str, Any]:
    return _plain(_service().get_workspace_binding(canonical_source_webspace_id(source_webspace_id)))


def get_data_profile(
    scenario_id: str,
    *,
    source_webspace_id: str | None = None,
) -> dict[str, Any]:
    """Project the Webspace-scoped data profile for one scenario Preview."""

    from adaos.services.builder.preview_data_profiles import (
        BuilderPreviewDataProfileService,
    )

    source = canonical_source_webspace_id(source_webspace_id)
    return _plain(
        BuilderPreviewDataProfileService.from_context().projection(
            scenario_id,
            webspace_id=source,
        )
    )


def select_data_profile(
    scenario_id: str,
    profile_id: str,
    *,
    expected_generation: int,
    source_webspace_id: str | None = None,
    confirmed: bool = False,
    via_owner: bool = True,
) -> dict[str, Any]:
    """Select Preview data and rematerialize the exact pinned UI revision.

    Selection is two-phase.  A failed materialization retains the previously
    active profile, so the toolbar cannot claim that Preview displays data
    which never reached the live room.
    """

    from adaos.services.builder.preview_data_profiles import (
        BuilderPreviewDataProfileService,
    )

    source = canonical_source_webspace_id(source_webspace_id)
    scenario = str(scenario_id or "").strip()
    if not scenario:
        raise ValueError("scenario_id is required")
    service = BuilderPreviewDataProfileService.from_context()
    binding = get_binding(source)
    target = _plain(binding.get("preview_target"))
    target_scenario = str(target.get("scenario_id") or "").strip()
    if target and target_scenario and target_scenario != scenario:
        raise ValueError("Preview data profile belongs to another selected project")
    projection = service.begin_selection(
        scenario,
        profile_id,
        webspace_id=source,
        expected_generation=expected_generation,
        confirmed=confirmed,
    )
    operation_id = str(projection.get("operation_id") or "").strip()
    if not target:
        completed = service.finish_selection(
            scenario,
            webspace_id=source,
            operation_id=operation_id,
            ok=True,
        )
        return {
            "ok": True,
            "data_profile": completed,
            "materialization": {"ok": True, "skipped": "preview_target_not_selected"},
        }
    try:
        materialized = select_target(
            str(target.get("object_type") or "scenario"),
            str(target.get("object_id") or scenario),
            stage=str(target.get("stage") or "prototype"),
            revision=str(target.get("revision") or "").strip() or None,
            source_webspace_id=source,
            follow_active=bool(target.get("follow_active")),
            via_owner=via_owner,
        )
        ok = bool(materialized.get("ok", True)) and not (
            isinstance(materialized.get("materialization"), Mapping)
            and materialized["materialization"].get("accepted") is False
        )
        completed = service.finish_selection(
            scenario,
            webspace_id=source,
            operation_id=operation_id,
            ok=ok,
            error=None if ok else "preview_data_profile_materialization_rejected",
        )
        return {
            "ok": ok,
            "data_profile": completed,
            "materialization": materialized,
        }
    except Exception as exc:
        service.finish_selection(
            scenario,
            webspace_id=source,
            operation_id=operation_id,
            ok=False,
            error=f"{type(exc).__name__}: {exc}",
        )
        raise


def context_inspector(
    source_webspace_id: str | None = None,
    *,
    run_ref: str | None = None,
    limit: int = 20,
) -> dict[str, Any]:
    """Read the bounded context and development-feedback projection for a Builder host."""

    return _plain(
        _service().context_inspector(
            canonical_source_webspace_id(source_webspace_id),
            run_ref=run_ref,
            limit=max(1, min(int(limit), 100)),
        )
    )


def list_builder_hosts() -> list[dict[str, Any]]:
    """List active Builder Webspaces without provisioning Preview topology."""

    return [dict(item) for item in _service().list_builder_hosts()]


def resolve_builder_context(
    builder_webspace_id: str,
    *,
    require_ready: bool = True,
) -> dict[str, Any]:
    """Resolve an explicit Builder host and its unique Preview Webspace."""

    return _plain(
        _service().resolve_builder_context(
            builder_webspace_id,
            require_ready=require_ready,
        )
    )


def set_active_draft(
    *,
    source_webspace_id: str = "desktop",
    active_draft_id: str | None = None,
    runtime_scenario_id: str | None = None,
    persist_projection: bool = True,
) -> dict[str, Any]:
    return _plain(
        _service().set_active_draft(
            source_webspace_id=canonical_source_webspace_id(source_webspace_id),
            active_draft_id=active_draft_id,
            runtime_scenario_id=runtime_scenario_id,
            persist_projection=persist_projection,
        )
    )


def set_selected_project(
    object_type: str,
    object_id: str,
    *,
    source_webspace_id: str = "desktop",
    title: str | None = None,
    description: str | None = None,
    persist_projection: bool = False,
) -> dict[str, Any]:
    return _plain(
        _service().set_selected_project(
            source_webspace_id=canonical_source_webspace_id(source_webspace_id),
            object_type=object_type,
            object_id=object_id,
            title=title,
            description=description,
            persist_projection=persist_projection,
        )
    )


def ensure(
    source_webspace_id: str | None = None,
    *,
    active_draft_id: str | None = None,
    runtime_scenario_id: str | None = None,
    preview_state: Mapping[str, Any] | None = None,
    wait_for_rebuild: bool = False,
) -> dict[str, Any]:
    source = canonical_source_webspace_id(source_webspace_id)
    service = _service()
    effective_wait = bool(wait_for_rebuild or not _has_running_loop())
    result, scheduled = _complete(
        service.ensure_dev_webspace(
            source,
            active_draft_id=active_draft_id,
            runtime_scenario_id=runtime_scenario_id,
            preview_state=preview_state,
            wait_for_rebuild=effective_wait,
        )
    )
    if scheduled:
        return {
            "ok": True,
            "scheduled": True,
            "source_webspace_id": source,
            "dev_webspace_id": dev_webspace_id(source),
        }
    return _plain(result)


def select_project(
    object_type: str,
    object_id: str,
    *,
    source_webspace_id: str = "desktop",
    ensure_ready: bool = True,
    wait_for_rebuild: bool = False,
    publish_event: bool = True,
    prepare_runtime: bool = True,
) -> dict[str, Any]:
    """Persist Builder context and request scenario preview reconciliation."""

    kind = str(object_type or "").strip().lower().rstrip("s")
    project_id = str(object_id or "").strip()
    source = canonical_source_webspace_id(source_webspace_id)
    if kind not in {"project", "skill", "scenario"}:
        raise ValueError("object_type must be project, skill or scenario")
    if not project_id:
        raise ValueError("object_id is required")
    if kind == "project":
        try:
            from adaos.sdk.developer import compositions

            metadata = _plain(compositions.get(project_id))
        except Exception:
            metadata = {}
    else:
        try:
            from adaos.sdk.developer import projects

            metadata = _plain(projects.describe(kind, project_id))
        except Exception:
            metadata = {}
    catalog = _plain(metadata.get("catalog"))
    title = str(metadata.get("title") or metadata.get("name") or project_id).strip() or project_id
    title = str(catalog.get("title") or title).strip() or project_id
    description = str(catalog.get("description") or metadata.get("description") or "").strip()
    service = _service()
    presentation: dict[str, Any] | None = None
    preview_scenario_id = project_id
    preview_state: dict[str, Any] = {}
    if kind == "project":
        from adaos.sdk.developer import compositions

        presentation = _plain(compositions.resolve_presentation(f"project:{project_id}", project_id=project_id))
        preview_scenario_id = str(presentation.get("presentation") or "scenario:skill_preview").removeprefix("scenario:")
        bindings = _plain(presentation.get("bindings"))
        components = _plain(metadata.get("components"))
        owned = [
            dict(item)
            for item in components.get("owned") or []
            if isinstance(item, Mapping)
        ]
        primary_ref = next((item.get("ref") for item in owned if item.get("role") == "primary"), None)
        preview_state = {
            "selected_project_ref": f"project:{project_id}",
            "selected_project_id": project_id,
            "selected_component_refs": [
                str(item.get("ref") or "").strip()
                for item in owned
                if str(item.get("ref") or "").strip()
            ],
            "presentation": presentation,
            "bindings": bindings,
        }
        service.set_active_draft(
            source_webspace_id=source,
            active_draft_id=None,
            runtime_scenario_id=preview_scenario_id,
            persist_projection=not ensure_ready,
        )
        binding = _plain(
            service.set_selected_project(
                source_webspace_id=source,
                object_type=kind,
                object_id=project_id,
                title=title,
                description=description,
                primary_ref=primary_ref,
                persist_projection=False,
            )
        )
        ensured: dict[str, Any] | None = None
        deferred_to_event = bool(ensure_ready and publish_event)
        if ensure_ready and not deferred_to_event:
            effective_wait = bool(wait_for_rebuild or not _has_running_loop())
            ensured_value, scheduled = _complete(
                service.ensure_dev_webspace(
                    source,
                    active_draft_id=None,
                    runtime_scenario_id=preview_scenario_id,
                    preview_state=preview_state,
                    wait_for_rebuild=effective_wait,
                    **({"prepare_runtime": False} if not prepare_runtime else {}),
                )
            )
            ensured = (
                {"ok": True, "scheduled": True, "dev_webspace_id": dev_webspace_id(source)}
                if scheduled
                else _plain(ensured_value)
            )
        elif deferred_to_event:
            ensured = {
                "ok": True,
                "scheduled": True,
                "via": BUILDER_PREVIEW_DESIRED,
                "runtime_scenario_id": preview_scenario_id,
                "dev_webspace_id": str(
                    binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or ""
                ).strip(),
            }
        preview_id = str(
            (ensured or {}).get("preview_webspace_id")
            or (ensured or {}).get("dev_webspace_id")
            or binding.get("preview_webspace_id")
            or binding.get("dev_webspace_id")
            or dev_webspace_id(source)
            or ""
        ).strip()
        if publish_event:
            from adaos.sdk.data.events import publish

            publish(
                BUILDER_CONTEXT_SELECTED,
                {
                    "source_webspace_id": source,
                    "project_kind": kind,
                    "project_id": project_id,
                    "object_type": kind,
                    "object_id": project_id,
                    "title": title,
                    "description": description,
                },
                source="sdk.builder.preview",
            )
            publish(
                BUILDER_PREVIEW_DESIRED,
                {
                    "source_webspace_id": source,
                    "preview_webspace_id": preview_id,
                    "object_type": "scenario",
                    "object_id": preview_scenario_id,
                    "scenario_id": preview_scenario_id,
                    "preview_state": preview_state,
                    "reconciled": False,
                    "wait_for_rebuild": False,
                },
                source="sdk.builder.preview",
            )
        host_projection = (
            _publish_host_selection(service, source)
            if publish_event
            else {"ok": True, "skipped": "event_publication_disabled"}
        )
        return {
            "ok": bool(binding.get("ok", True)),
            "selected": True,
            "object_type": kind,
            "object_id": project_id,
            "source_webspace_id": source,
            "dev_webspace_id": preview_id,
            "preview_webspace_id": preview_id,
            "runtime_scenario_id": preview_scenario_id,
            "presentation": presentation,
            "preview_state": preview_state,
            "binding": binding,
            "ensure": ensured,
            "host_projection": host_projection,
        }
    if kind == "skill":
        from adaos.sdk.developer import compositions

        presentation = _plain(compositions.resolve_presentation(f"skill:{project_id}"))
        preview_scenario_id = str(presentation.get("presentation") or "scenario:skill_preview").removeprefix("scenario:")
        bindings = _plain(presentation.get("bindings"))
        preview_state = {
            "selected_component_ref": f"skill:{project_id}",
            "selected_component_id": project_id,
            "presentation": presentation,
            "bindings": {
                key: (f"skill:{project_id}" if value == "skill:self" else value)
                for key, value in bindings.items()
            },
        }
        service.set_active_draft(
            source_webspace_id=source,
            active_draft_id=None,
            runtime_scenario_id=preview_scenario_id,
            persist_projection=not ensure_ready,
        )
        binding = _plain(
            service.set_selected_project(
                source_webspace_id=source,
                object_type=kind,
                object_id=project_id,
                title=title,
                description=description,
                persist_projection=False,
            )
        )
        ensured: dict[str, Any] | None = None
        deferred_to_event = bool(ensure_ready and publish_event)
        if ensure_ready and not deferred_to_event:
            effective_wait = bool(wait_for_rebuild or not _has_running_loop())
            ensured_value, scheduled = _complete(
                service.ensure_dev_webspace(
                    source,
                    active_draft_id=None,
                    runtime_scenario_id=preview_scenario_id,
                    preview_state=preview_state,
                    wait_for_rebuild=effective_wait,
                    **({"prepare_runtime": False} if not prepare_runtime else {}),
                )
            )
            ensured = (
                {"ok": True, "scheduled": True, "dev_webspace_id": dev_webspace_id(source)}
                if scheduled
                else _plain(ensured_value)
            )
        elif deferred_to_event:
            ensured = {
                "ok": True,
                "scheduled": True,
                "via": BUILDER_PREVIEW_DESIRED,
                "runtime_scenario_id": preview_scenario_id,
                "dev_webspace_id": str(
                    binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or ""
                ).strip(),
            }
        preview_id = str(
            (ensured or {}).get("preview_webspace_id")
            or (ensured or {}).get("dev_webspace_id")
            or binding.get("preview_webspace_id")
            or binding.get("dev_webspace_id")
            or dev_webspace_id(source)
            or ""
        ).strip()
        if publish_event:
            from adaos.sdk.data.events import publish

            publish(
                BUILDER_CONTEXT_SELECTED,
                {
                    "source_webspace_id": source,
                    "project_kind": kind,
                    "project_id": project_id,
                    "object_type": kind,
                    "object_id": project_id,
                    "title": title,
                    "description": description,
                },
                source="sdk.builder.preview",
            )
            publish(
                BUILDER_PREVIEW_DESIRED,
                {
                    "source_webspace_id": source,
                    "preview_webspace_id": preview_id,
                    "object_type": "scenario",
                    "object_id": preview_scenario_id,
                    "scenario_id": preview_scenario_id,
                    "preview_state": preview_state,
                    "reconciled": False,
                    "wait_for_rebuild": False,
                },
                source="sdk.builder.preview",
            )
        host_projection = (
            _publish_host_selection(service, source)
            if publish_event
            else {"ok": True, "skipped": "event_publication_disabled"}
        )
        return {
            "ok": bool(binding.get("ok", True)),
            "selected": True,
            "object_type": kind,
            "object_id": project_id,
            "source_webspace_id": source,
            "dev_webspace_id": preview_id,
            "preview_webspace_id": preview_id,
            "runtime_scenario_id": preview_scenario_id,
            "presentation": presentation,
            "preview_state": preview_state,
            "binding": binding,
            "ensure": ensured,
            "host_projection": host_projection,
        }

    binding = _plain(
        service.set_active_draft(
            source_webspace_id=source,
            active_draft_id=None,
            runtime_scenario_id=project_id,
            persist_projection=not ensure_ready,
        )
    )
    binding = _plain(
        service.set_selected_project(
            source_webspace_id=source,
            object_type="scenario",
            object_id=project_id,
            title=title,
            description=description,
            persist_projection=False,
        )
    )
    ensured: dict[str, Any] | None = None
    deferred_to_event = bool(ensure_ready and publish_event)
    if ensure_ready and not deferred_to_event:
        effective_wait = bool(wait_for_rebuild or not _has_running_loop())
        result, scheduled = _complete(
            service.ensure_dev_webspace(
                source,
                active_draft_id=None,
                runtime_scenario_id=project_id,
                wait_for_rebuild=effective_wait,
                **({"prepare_runtime": False} if not prepare_runtime else {}),
            )
        )
        ensured = (
            {"ok": True, "scheduled": True, "dev_webspace_id": dev_webspace_id(source)}
            if scheduled
            else _plain(result)
        )
    elif deferred_to_event:
        ensured = {
            "ok": True,
            "scheduled": True,
            "via": BUILDER_PREVIEW_DESIRED,
            "runtime_scenario_id": project_id,
            "dev_webspace_id": str(
                binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or ""
            ).strip(),
        }
    preview_id = str(
        (ensured or {}).get("preview_webspace_id")
        or (ensured or {}).get("dev_webspace_id")
        or binding.get("preview_webspace_id")
        or binding.get("dev_webspace_id")
        or dev_webspace_id(source)
        or ""
    ).strip()
    if publish_event:
        from adaos.sdk.data.events import publish

        publish(
            BUILDER_CONTEXT_SELECTED,
            {
                "source_webspace_id": source,
                "project_kind": "scenario",
                "project_id": project_id,
                "object_type": "scenario",
                "object_id": project_id,
                "title": title,
                "description": description,
            },
            source="sdk.builder.preview",
        )
        publish(
            BUILDER_PREVIEW_DESIRED,
            {
                "source_webspace_id": source,
                "preview_webspace_id": preview_id,
                "object_type": "scenario",
                "object_id": project_id,
                "scenario_id": project_id,
                "reconciled": False,
                "wait_for_rebuild": False,
            },
            source="sdk.builder.preview",
        )
    host_projection = (
        _publish_host_selection(service, source)
        if publish_event
        else {"ok": True, "skipped": "event_publication_disabled"}
    )
    return {
        "ok": bool(binding.get("ok", True)),
        "selected": True,
        "object_type": "scenario",
        "object_id": project_id,
        "source_webspace_id": source,
        "dev_webspace_id": preview_id,
        "preview_webspace_id": preview_id,
        "binding": binding,
        "ensure": ensured,
        "host_projection": host_projection,
    }


def _publish_host_selection(service: Any, source_webspace_id: str) -> dict[str, Any]:
    """Best-effort seed of shared Builder projection storage.

    Builder selection events remain the fan-out contract. A skill tool may run
    outside the API process, however, so this synchronous write only shortens
    first paint when the runtime can reach shared Yjs storage; it does not make
    the worker authoritative for live UI state. Interactive callers also emit
    ``builder.context.selected`` through the API host, whose event subscriber
    performs the canonical live-room projection idempotently.
    """

    try:
        return _plain(service.publish_projection_sync(source_webspace_id))
    except Exception as exc:
        return {
            "ok": False,
            "error": "builder_host_projection_failed",
            "detail": str(exc),
        }


def _matches_current_exact_operation(
    source: str, preview_id: str, scenario_id: str, *, kind: str,
    project_id: str, stage: str, revision: str, operation_id: Any,
) -> bool:
    """An accepted materialization is not an address for another selection.

    A mixed-version owner may return a materialization receipt without
    the requested operation correlation. Such a receipt cannot establish
    exact Preview delivery. Readiness remains the reconciler's own proof.
    """
    if not isinstance(operation_id, str) or not operation_id:
        return False
    owner = _service()
    current = owner.reconciler.describe(source)
    selected = {"kind": kind, "id": project_id}
    if (
        current.get("operation_id") != operation_id
        or current.get("selected_project") != selected
        or current.get("preview_webspace_id") != preview_id
        or current.get("desired_scenario") != scenario_id
        or current.get("exact_target") != {"stage": stage, "revision": revision}
        or current.get("status") not in {"requested", "running", "accepted", "ready"}
    ):
        return False
    try:
        return owner.exact_preview_selection(
            source_webspace_id=source, preview_webspace_id=preview_id, scenario_id=scenario_id,
        ) == selected
    except ValueError:
        return False


def _navigation_invocation():
    from adaos.services.policy.invocation import current_envelope
    from adaos.services.skill.tool_contract import normalize_side_effects

    envelope = current_envelope()
    return (
        envelope if envelope is not None
        and normalize_side_effects(envelope.effect) == "ui_navigation" else None
    )


def _follow_active_preview_stage(workflow: Mapping[str, Any], revision: str | None) -> str:
    stage = str(workflow.get("active_phase") or "prototype")
    capabilities = _plain(workflow.get("capabilities"))
    if (stage == "automation" and not revision and not capabilities.get("can_preview_automation")
            and capabilities.get("can_preview_prototype")):
        return "prototype"
    return stage


def select_target(
    object_type: str,
    object_id: str,
    *,
    stage: str,
    revision: str | None = None,
    source_webspace_id: str = "desktop",
    follow_active: bool = False,
    via_owner: bool = True,
) -> dict[str, Any]:
    """Materialize an exact Lifecycle snapshot through its live Hub owner.

    Detached materialization is explicit (via_owner=False), for an in-owner or
    offline diagnostic caller only. A standalone SDK client must not write a
    second YDoc while the Hub retains a live room for the same Webspace.
    """

    delivery_started = time.perf_counter()
    delivery_timings = {}
    kind = str(object_type or "").strip().lower().rstrip("s")
    project_id = str(object_id or "").strip()
    if kind not in {"project", "scenario"}:
        raise ValueError("only scenario-backed Lifecycle nodes can be shown in Preview")
    if not project_id:
        raise ValueError("object_id is required")
    stage_token = str(stage or "").strip().lower()
    if not follow_active and stage_token not in {"prototype", "automation"}:
        raise ValueError("Preview is DEV-only; use production placement navigation")
    source = canonical_source_webspace_id(source_webspace_id)
    navigation = _navigation_invocation()
    if navigation is not None and (source != navigation.origin.webspace_id or not via_owner):
        from adaos.services.policy.caller import CallerAccessDenied

        raise CallerAccessDenied("invocation_preview_navigation_scope_mismatch")

    scenario_id = project_id
    if kind == "project":
        from adaos.sdk.developer import compositions

        manifest = compositions.get(project_id)
        owned = (manifest.get("components") or {}).get("owned") or []
        primary = next((item for item in owned if item.get("role") == "primary"), owned[0] if owned else {})
        component_kind, _, scenario_id = str(primary.get("ref") or "").partition(":")
        if component_kind != "scenario" or not scenario_id:
            raise ValueError("Revision Preview requires a scenario-backed project")

    from adaos.services.builder.workflow import BuilderWorkflowService

    workflow = BuilderWorkflowService.from_context().describe("scenario", scenario_id)
    if follow_active:
        # A running/waiting Automation task is not yet a previewable result.
        # Automatic project selection can retain its real Prototype; an explicit
        # Automation selection below must still report that it is unavailable.
        stage_token = _follow_active_preview_stage(workflow, revision)
    if stage_token not in {"prototype", "automation"}:
        raise ValueError("Preview is DEV-only; open Trial or stable through its production placement")
    capability = {
        "prototype": "can_preview_prototype",
        "automation": "can_preview_automation",
    }[stage_token]
    capability_available = bool(_plain(workflow.get("capabilities")).get(capability))
    if not capability_available:
        raise ValueError(f"{stage_token} Preview is not available for this project")

    prototype = _plain(workflow.get("prototype"))
    automation_state = _plain(workflow.get("automation"))
    target_revision = str(revision or "").strip()
    display_revision = ""
    application = None
    if stage_token == "prototype" and not target_revision:
        target_revision = str(prototype.get("head_revision") or "").strip()
        display_revision = f"UI {target_revision}" if target_revision else "current"
    elif stage_token == "prototype":
        display_revision = f"UI {target_revision}"
    elif stage_token == "automation":
        current_automation = str(
            automation_state.get("snapshot_task_id") or automation_state.get("head_task_id") or "current"
        ).strip() or "current"
        current_automation_version = str(automation_state.get("result_version") or "").strip()
        accepted_automation_revisions = {
            value
            for value in (current_automation, current_automation_version)
            if value
        }
        requested_history = target_revision and target_revision not in accepted_automation_revisions
        if requested_history:
            from adaos.services.builder.automation_snapshot import automation_snapshot_root, read_automation_application
            from adaos.services.runtime_paths import current_state_dir

            application = read_automation_application(
                automation_snapshot_root(current_state_dir(), scenario_id), scenario_id, target_revision,
            )
        else:
            target_revision = current_automation
        display_revision = (application or {}).get("version") or (
            target_revision if requested_history else current_automation_version or "current"
        )
    if navigation is not None and not target_revision:
        raise ValueError("Preview navigation requires an exact revision")
    delivery_timings["resolve_identity"] = round((time.perf_counter() - delivery_started) * 1000, 3)
    stage_started = time.perf_counter()
    selected = select_project(
        kind,
        project_id,
        source_webspace_id=source,
        ensure_ready=True,
        wait_for_rebuild=True,
        publish_event=False,
        prepare_runtime=False,
    )
    delivery_timings["select_project_topology"] = round((time.perf_counter() - stage_started) * 1000, 3)
    if selected.get("ok") is False:
        return selected
    # ``select_target`` materializes the requested snapshot itself, so it must
    # not publish ``builder.preview.desired`` and schedule a second reconcile.
    # Project selection is a separate projection, however: Builder hosts
    # consume ``data/builder/selection`` through Yjs and need the context event
    # even when preview materialization is synchronous.
    selected_binding = _plain(selected.get("binding"))
    selected_context = _plain(selected_binding.get("selection"))
    from adaos.sdk.data.events import publish

    publish(
        BUILDER_CONTEXT_SELECTED,
        {
            "source_webspace_id": source,
            "project_kind": kind,
            "project_id": project_id,
            "object_type": kind,
            "object_id": project_id,
            "title": str(selected_context.get("title") or project_id).strip() or project_id,
            "description": str(selected_context.get("description") or "").strip(),
        },
        source="sdk.builder.preview.select_target",
    )
    preview_id = str(selected.get("preview_webspace_id") or selected.get("dev_webspace_id") or "").strip()
    if not preview_id:
        raise RuntimeError("Builder preview relation is missing")
    prefix = {
        "prototype": "proto",
        "automation": "active",
    }[stage_token]
    label = f"{prefix}: {project_id} · {display_revision or target_revision or 'current'}"
    materializer = materialize_revision_via_owner if via_owner else materialize_revision
    stage_started = time.perf_counter()
    materialized = materializer(
        webspace_id=preview_id,
        scenario_id=scenario_id,
        revision=target_revision or None,
        preview_stage=stage_token,
        preview_label=label,
        event_payload={
            "source": "sdk.builder.preview.select_target",
            "source_webspace_id": source,
            "preview_stage": stage_token,
            "preview_revision": target_revision or None,
            **({"exact_preview_operation": True} if target_revision and via_owner else {}),
        },
    )
    delivery_timings["materialize_requested_revision"] = round((time.perf_counter() - stage_started) * 1000, 3)
    pending = (
        via_owner and bool(target_revision) and materialized.get("status") == "pending"
        and bool(materialized.get("preview_operation_id"))
    )
    if not pending and (materialized.get("ok") is False or materialized.get("accepted") is False):
        return {"ok": False, "materialization": materialized, "preview_webspace_id": preview_id}
    if via_owner and target_revision and not _matches_current_exact_operation(
        source, preview_id, scenario_id, kind=kind, project_id=project_id,
        stage=stage_token, revision=target_revision, operation_id=materialized.get("preview_operation_id"),
    ):
        return {"ok": False, "reason": "preview_operation_unconfirmed",
                "materialization": materialized, "preview_webspace_id": preview_id}
    applied_preview = _plain(_plain(materialized.get("materialization_identity")).get("preview"))
    if applied_preview.get("stage") == stage_token:
        application = applied_preview.get("application")
    target = {
        "schema": "adaos.builder.preview_target.v1",
        "object_type": kind,
        "object_id": project_id,
        "scenario_id": scenario_id,
        "stage": stage_token,
        "revision": target_revision or None,
        "label": label,
        "follow_active": bool(follow_active),
        **({"application": application} if applied_preview or application else {}),
    }
    stage_started = time.perf_counter()
    binding = _plain(_service().set_preview_target(source_webspace_id=source, target=target))
    delivery_timings["persist_target"] = round((time.perf_counter() - stage_started) * 1000, 3)
    delivery_timings["total"] = round((time.perf_counter() - delivery_started) * 1000, 3)
    return {
        "ok": not pending and bool(materialized.get("ok", True)),
        **({"status": "pending", "reason": "preview_owner_delivery_pending"} if pending else {}),
        "target": target,
        "materialization": materialized,
        "binding": binding,
        "preview_webspace_id": preview_id,
        "delivery_timings_ms": delivery_timings,
    }


def refresh_follow_active_target(
    object_type: str,
    object_id: str,
    *,
    revision: str,
    source_webspace_id: str = "desktop",
    title: str | None = None,
    description: str | None = None,
    publish_event: bool = True,
) -> dict[str, Any]:
    """Advance a follow-active Prototype target without rebuilding Preview inline."""

    kind = str(object_type or "").strip().lower().rstrip("s")
    project_id = str(object_id or "").strip()
    revision_token = str(revision or "").strip()
    if kind != "scenario":
        raise ValueError("only scenario Lifecycle nodes can be shown in Preview")
    if not project_id or not revision_token:
        raise ValueError("object_id and revision are required")
    source = canonical_source_webspace_id(source_webspace_id)
    service = _service()
    current_binding = _plain(service.get_workspace_binding(source))
    current_target = _plain(current_binding.get("preview_target"))
    if not bool(current_target.get("follow_active")):
        return {"ok": True, "skipped": "preview_target_not_following_active", "binding": current_binding}
    target_kind = str(current_target.get("object_type") or "").strip().lower().rstrip("s")
    target_id = str(current_target.get("object_id") or "").strip()
    target_scenario = str(current_target.get("scenario_id") or "").strip()
    if not (
        (target_kind == kind and target_id == project_id)
        or (target_kind == "project" and target_scenario == project_id)
    ):
        return {"ok": True, "skipped": "preview_target_project_mismatch", "binding": current_binding}
    if str(current_target.get("stage") or "").strip().lower() != "prototype":
        return {"ok": True, "skipped": "follow_active_target_is_not_prototype", "binding": current_binding}

    current_selection = _plain(current_binding.get("selection"))
    selected_title = str(title or current_selection.get("title") or project_id).strip() or project_id
    selected_description = str(
        description if description is not None else current_selection.get("description") or ""
    ).strip()
    selected_binding = _plain(
        service.set_selected_project(
            source_webspace_id=source,
            object_type=target_kind,
            object_id=target_id,
            title=selected_title,
            description=selected_description,
            persist_projection=False,
        )
    )
    target = {
        **current_target,
        "schema": "adaos.builder.preview_target.v1",
        "object_type": target_kind,
        "object_id": target_id,
        "scenario_id": project_id,
        "stage": "prototype",
        "revision": revision_token,
        "label": f"proto: {project_id} · UI {revision_token}",
        "follow_active": True,
    }
    binding = _plain(service.set_preview_target(source_webspace_id=source, target=target))
    if publish_event:
        from adaos.sdk.data.events import publish
        publish(
            BUILDER_PREVIEW_DESIRED,
            {"source_webspace_id": source, "object_type": "scenario",
             "object_id": project_id, "scenario_id": project_id,
             "revision": revision_token, "reason": "builder_follow_active_revision",
             "reconciled": False, "wait_for_rebuild": False},
            source="sdk.builder.preview",
        )
    return {
        "ok": bool(binding.get("ok", True)),
        "target": target,
        "binding": binding,
        "selection": _plain(selected_binding.get("selection")),
        "materialization": "deferred",
    }


def deliver_generation_publication(
    *, publication_ref: str, source_webspace_id: str,
) -> dict[str, Any]:
    """Deliver an accepted head to its existing follow-active Prototype Preview.

    This is a projection retry, never generation or source materialization.
    Pinned/other-project targets are not changed. A timeout leaves delivery
    unconfirmed; it does not undo the committed head or resubmit inference.
    The receipt establishes owner delivery, not independent browser acceptance.
    """
    from adaos.sdk.builder.prototype import generation_publication_projection

    accepted = generation_publication_projection(publication_ref=publication_ref)
    scope = _plain(accepted.get("source_scope"))
    scenario_id = str(scope.get("object_id") or "").strip()
    revision = str(accepted.get("revision") or "").strip()
    if (accepted.get("publication_ref") != publication_ref
            or accepted.get("is_current") is not True
            or accepted.get("prototype_stage") != "alpha"
            or scope.get("object_type") != "scenario" or not scenario_id or not revision
            or accepted.get("project_ref") != f"scenario:{scenario_id}"):
        raise ValueError("Current accepted Prototype publication is required")
    source = canonical_source_webspace_id(source_webspace_id)
    result = {"ok": True, "delivered": False, "publication_ref": publication_ref,
              "scenario_id": scenario_id, "revision": revision}
    binding = get_binding(source)
    target = _plain(binding.get("preview_target"))
    target_kind = target.get("object_type")
    target_id = target.get("object_id")
    if (not target.get("follow_active") or target.get("stage") != "prototype"
            or (target_kind == "scenario" and target_id != scenario_id)
            or (target_kind == "project" and (
                scope.get("project_ref") != f"project:{target_id}"
                or target.get("scenario_id") != scenario_id))
            or target_kind not in {"scenario", "project"}):
        return {**result, "skipped": "preview_target_not_following_publication"}
    preview_id = str(binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or "").strip()
    if not preview_id:
        return {**result, "error": "preview_relation_missing"}

    def target_is_current() -> bool:
        current = get_binding(source)
        current_target = _plain(current.get("preview_target"))
        selection = _plain(current.get("selection"))
        return ((not selection.get("object_type") or (selection.get("object_type")==target_kind and selection.get("object_id")==target_id))
                and str(current.get("preview_webspace_id") or current.get("dev_webspace_id") or "").strip() == preview_id
                and current_target.get("object_type") == target_kind
                and current_target.get("object_id") == target_id
                and current_target.get("stage") == "prototype"
                and current_target.get("follow_active") is True
                and current_target.get("revision") == revision
                and (target_kind == "scenario" or current_target.get("scenario_id") == scenario_id)
                and generation_publication_projection(publication_ref=publication_ref).get("is_current") is True)

    refreshed = refresh_follow_active_target(
        "scenario", scenario_id, revision=revision, source_webspace_id=source,
        publish_event=False,
    )
    if refreshed.get("ok") is not True or refreshed.get("skipped") or not target_is_current():
        return {**result, "skipped": "preview_target_changed"}
    try:
        owner = materialize_revision_via_owner(
            webspace_id=preview_id, scenario_id=scenario_id, revision=revision,
            preview_stage="prototype", preview_label=_plain(refreshed.get("target")).get("label"),
            event_payload={"source": "sdk.builder.preview.deliver_generation_publication",
                           "source_webspace_id": source, "exact_preview_operation": True,
                           "visual_review_publication_ref": publication_ref},
        )
    except (OSError, RuntimeError, ValueError) as exc:
        return {**result, "error": "preview_owner_delivery_unconfirmed", "error_type": type(exc).__name__}
    identity = _plain(owner.get("materialization_identity"))
    confirmed = (owner.get("ok") is True and owner.get("accepted") is True
                 and owner.get("action") == "builder_revision_apply"
                 and owner.get("webspace_id") == preview_id
                 and owner.get("scenario_id") == scenario_id
                 and identity.get("webspace_id") == preview_id
                 and identity.get("scenario_id") == scenario_id
                 and identity.get("revision") == revision
                 and re.fullmatch(r"prototype(?:_sha256_|:sha256:)[a-f0-9]{64}",
                                  str(identity.get("source_fingerprint") or "")) is not None
                 and not owner.get("scheduled") and target_is_current()
                 and _matches_current_exact_operation(
                     source, preview_id, scenario_id, kind=target_kind, project_id=target_id,
                     stage="prototype", revision=revision, operation_id=owner.get("preview_operation_id"),
                 ))
    receipt = {key: owner[key] for key in (
        "ok", "accepted", "action", "webspace_id", "scenario_id", "request_id",
        "materialization_identity", "source_of_truth", "switch_mode", "preview_operation_id",
    ) if key in owner}
    return {**result, "delivered": confirmed, "preview_webspace_id": preview_id,
            "owner_receipt": receipt,
            **({} if confirmed else {"error": "preview_owner_receipt_unconfirmed"})}


def open_workspace(source_webspace_id: str | None = None, *, base_url: str | None = None) -> dict[str, Any]:
    source = canonical_source_webspace_id(source_webspace_id)
    return _plain(_service().open_dev_webspace(source, base_url=base_url))


def public_app_base() -> str:
    """Return the configured public AdaOS application origin for deep links."""

    try:
        from adaos.services.agent_context import get_ctx

        return str(get_ctx().settings.app_base or DEFAULT_PUBLIC_APP_BASE_URL).strip().rstrip("/")
    except Exception:
        return DEFAULT_PUBLIC_APP_BASE_URL


def request_prototype_review(scenario_id: str, revision: str, *, source_webspace_id: str) -> dict[str, Any]:
    """Request the reviewed prototype in this desktop's paired Preview through the Hub owner.

    An admitted operation has a durable operation_id. Only ready includes an attested application URL.
    """
    import requests
    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

    if not scenario_id or not revision or not source_webspace_id:
        raise ValueError("The exact scenario, revision and source desktop are required")
    base = resolve_control_base_url(prefer_local=True)
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(base.rstrip("/") + "/api/builder/workbench/ensure",
            headers={"X-AdaOS-Token": resolve_control_token(base_url=base)},
            json={"webspace_id": source_webspace_id, "runtime_scenario_id": scenario_id,
                  "prototype_review_revision": revision}, timeout=30)
        response.raise_for_status()
        result = response.json()
    review = result.get("review") or {}
    if result.get("ok") is not True or not review.get("operation_id"):
        raise RuntimeError("The Hub could not confirm the requested prototype Preview")
    if review.get("status") in {"requested", "running", "applying", "accepted", "reconciling"}:
        return {**review, "status": "preparing", "phase": review["status"]}
    return review


def ensure_selected_target(source_webspace_id: str | None = None) -> dict[str, Any]:
    """Open the current follow-active target or retain an explicitly pinned one."""

    from adaos.services.workspaces.index import get_workspace
    from adaos.services.workspaces.relations import preview_webspace_id

    source = canonical_source_webspace_id(source_webspace_id)
    binding = get_binding(source)
    target = _plain(binding.get("preview_target"))
    preview_id = str(binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or "").strip()
    exists = preview_id == preview_webspace_id(source) and get_workspace(preview_id) is not None
    if exists:
        owner = _service()
        owner.relationships.require_preview_target(preview_id)
        scenario = target.get("scenario_id") or (target.get("object_id") if target.get("object_type") == "scenario" else None)
        inspect_preview = getattr(owner, "preview_inspection", None)
        if not target.get("follow_active"):
            if not _confirmed_prototype_drift_before_navigation(source, preview_id, scenario, target):
                return {"ok": True, "recreated": False, "preview_webspace_id": preview_id}
        elif scenario and callable(inspect_preview) and target.get("revision"):
            from adaos.services.builder.workflow import BuilderWorkflowService

            state = BuilderWorkflowService.from_context().describe("scenario", scenario)
            stage = _follow_active_preview_stage(state, None)
            revision = (
                _plain(state.get("prototype")).get("head_revision") if stage == "prototype"
                else (_plain(state.get("automation")).get("snapshot_task_id") or _plain(state.get("automation")).get("head_task_id"))
                if stage == "automation" else None
            )
            if (stage == target.get("stage") and str(revision or "") == target.get("revision")
                    and _plain(state.get("capabilities")).get(f"can_preview_{stage}")):
                observation = inspect_preview(source, scenario)
                destination = _plain(observation.get("destination"))
                if (observation.get("status") == "ready" and destination.get("webspace_id") == preview_id
                        and destination.get("expected_scenario_id") == scenario
                        and destination.get("expected_revision") == revision
                        and destination.get("preview_stage") == stage and destination.get("expected_ui_digest")
                        and not _confirmed_prototype_drift_before_navigation(source, preview_id, scenario, target)):
                    return {"ok": True, "recreated": False, "preview_webspace_id": preview_id,
                            "target": target, "binding": binding, "retained_review": True}
    if target.get("object_type") in {"project", "scenario"} and target.get("stage"):
        result = select_target(
            str(target["object_type"]), str(target["object_id"]), stage=str(target["stage"]),
            revision=None if target.get("follow_active") else target.get("revision"),
            source_webspace_id=source, via_owner=True,
            follow_active=bool(target.get("follow_active")),
        )
    else:
        scenario = str(binding.get("runtime_scenario_id") or "").strip()
        if not scenario:
            raise ValueError("Select an application Preview before opening it")
        result = select_project(
            "scenario", scenario, source_webspace_id=source,
            ensure_ready=True, wait_for_rebuild=True, publish_event=False,
        )
    if result.get("ok") is False:
        raise RuntimeError("Selected Preview could not be recreated")
    return {**result, "recreated": not exists}


def inspection_projection(scenario_id: str, *, source_webspace_id: str | None = None) -> dict[str, Any]:
    """Return the read-only exact selected Preview observation for this workbench."""
    source = canonical_source_webspace_id(source_webspace_id)
    return _plain(_service().preview_inspection(source, str(scenario_id or "").strip()))


def navigation_link(
    source_webspace_id: str | None = None,
    *,
    base_url: str | None = None,
    review_operation_id: str | None = None,
) -> dict[str, Any]:
    """Build a topology-aware Preview destination through Navigation SDK."""

    from adaos.sdk import navigation
    from adaos.services.workspaces.relations import preview_webspace_id

    if review_operation_id is not None:
        if not source_webspace_id:
            raise ValueError("Alpha review requires the originating Builder desktop")
        # A review may refer to a nested Builder host. Its captured source and
        # operation must not be remapped or recreated as a navigation side effect.
        return _service().review_preview_destination(source_webspace_id, review_operation_id, base_url=base_url)
    source = canonical_source_webspace_id(source_webspace_id)
    binding = get_binding(source)
    paired_id = preview_webspace_id(source)
    preview_id = str(
        binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or ""
    ).strip()
    if preview_id and preview_id != paired_id:
        ensured = ensure_selected_target(source)
        binding = _plain(ensured.get("binding")) or get_binding(source)
        preview_id = str(binding.get("preview_webspace_id") or binding.get("dev_webspace_id") or "").strip()
    if preview_id != paired_id:
        raise RuntimeError("Builder preview relation is missing")
    target = _plain(binding.get("preview_target"))
    owner = _service()
    scenario = target.get("scenario_id") or (target.get("object_id") if target.get("object_type") == "scenario" else None)
    inspect_preview = getattr(owner, "preview_inspection", None)
    if scenario and callable(inspect_preview):
        observation = inspect_preview(source, scenario)
        if observation.get("status") == "ready":
            return owner.review_preview_destination(source, observation["operation_id"], base_url=base_url)
    scope = navigation.runtime_scope()
    zone = str(scope.get("zone") or "").strip()
    subnet_id = str(scope.get("subnet_id") or "").strip()
    if not zone or not subnet_id:
        raise RuntimeError("Builder Preview navigation requires zone and subnet identity")
    object_type = str(target.get("object_type") or "").strip().lower().rstrip("s")
    destination = navigation.webspace_destination(
        zone=zone,
        subnet_id=subnet_id,
        webspace_id=preview_id,
        space_kind="development",
        expected_scenario_id=(
            str(target.get("object_id") or "").strip() or None
            if object_type == "scenario"
            else str(target.get("scenario_id") or binding.get("runtime_scenario_id") or "").strip() or None
        ),
        expected_revision=str(target.get("revision") or "").strip() or None,
        preview_stage=str(target.get("stage") or "").strip() or None,
    )
    return {
        "schema": "adaos.builder.preview_navigation.v1",
        "url": navigation.build_url(destination, base_url=base_url or public_app_base()),
        "destination": destination,
        "preview_webspace_id": preview_id,
        "source_webspace_id": source,
        "target": target,
        "label": str(target.get("label") or "").strip() or f"preview: {preview_id}",
    }


# Compatibility operation names used by the existing Builder tool surface.
get_workspace_binding = get_binding
ensure_dev_webspace = ensure
open_dev_webspace = open_workspace


def snapshot(
    source_webspace_id: str | None = None,
    *,
    preview_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    source = canonical_source_webspace_id(source_webspace_id)
    return _plain(_service().snapshot(source, preview_state=preview_state))


def dialog_widget_config(source_webspace_id: str | None = None) -> dict[str, Any]:
    return _plain(_service().dialog_widget_config(canonical_source_webspace_id(source_webspace_id)))


def list_development_skills(source_webspace_id: str | None = None) -> dict[str, Any]:
    return _plain(_service().list_development_skills(canonical_source_webspace_id(source_webspace_id)))


def delete_development_skill(draft_id: str, source_webspace_id: str | None = None) -> dict[str, Any]:
    return _plain(
        _service().delete_development_skill(draft_id, canonical_source_webspace_id(source_webspace_id))
    )


def reload(
    webspace_id: str,
    scenario_id: str,
    *,
    action: str = "sdk.builder.preview.reload",
) -> dict[str, Any]:
    from adaos.services.scenario.webspace_runtime import reload_webspace_from_scenario

    result, scheduled = _complete(
        reload_webspace_from_scenario(webspace_id=webspace_id, scenario_id=scenario_id, action=action)
    )
    return {"ok": True, "scheduled": True} if scheduled else _plain(result)


async def reload_async(
    webspace_id: str,
    scenario_id: str,
    *,
    action: str = "sdk.builder.preview.reload",
    event_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from adaos.services.scenario.webspace_runtime import reload_webspace_from_scenario

    return _plain(
        await reload_webspace_from_scenario(
            webspace_id,
            scenario_id=scenario_id,
            action=action,
            event_payload=event_payload,
        )
    )


def materialize_revision(**kwargs: Any) -> dict[str, Any]:
    """Apply one validated Builder revision through the core materializer."""

    from adaos.services.scenario.webspace_runtime import apply_builder_revision_materialization

    result, scheduled = _complete(apply_builder_revision_materialization(**kwargs))
    return {"ok": True, "scheduled": True} if scheduled else _plain(result)


def match_preview_snapshot_identity(
    observed: Mapping[str, Any],
    webspace_id: str,
    request: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Read the exact identity from a fresh owner snapshot."""
    ready = _plain(observed.get("materialization"))
    snapshot = _plain(observed.get("snapshot"))
    environment = _plain(_plain(snapshot.get("runtime")).get("environment"))
    active = _plain(_plain(environment.get("materialization")).get("identity"))
    scenario_id = request["scenario_id"]
    required = {
        "schema": "adaos.materialization.identity.v1",
        "webspace_id": webspace_id,
        "scenario_id": scenario_id,
        "revision": request["revision"],
    }
    fingerprint = active.get("source_fingerprint")
    if (
        observed.get("state") != "ready"
        or observed.get("stale") is not False
        or observed.get("degraded") is not False
        or ready.get("ready") is not True
        or ready.get("current_scenario") != scenario_id
        or not fingerprint
        or (request.get("source_fingerprint") is not None and request["source_fingerprint"] != fingerprint)
        or any(active.get(key) != value for key, value in required.items())
        or active.get("user_id") != request["user_id"]
        or sorted(active.get("roles") or []) != sorted(request["roles"])
        or active.get("policy_fingerprint") != request["policy_fingerprint"]
    ):
        return None
    return active


def match_retained_preview_materialization(
    observed: Mapping[str, Any],
    webspace_id: str,
    request: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Match the exact active Preview against the owner's completed rebuild."""
    active = match_preview_snapshot_identity(observed, webspace_id, request)
    if active is None:
        return None
    rebuild = _plain(observed.get("rebuild"))
    receipt = _plain(rebuild.get("builder_preview_receipt"))
    identity = _plain(receipt.get("identity"))
    if (
        rebuild.get("status") != "ready"
        or not receipt.get("request_id")
        or receipt["request_id"] != rebuild.get("request_id")
        or (request.get("exact_preview_operation") is True and not receipt.get("operation_id"))
        or any(identity.get(key) != active.get(key) for key in (
            "schema", "webspace_id", "scenario_id", "revision", "source_fingerprint",
        ))
    ):
        return None
    return {
        "ok": True,
        "accepted": True,
        "action": "builder_revision_apply",
        "source_of_truth": "builder_revision",
        "webspace_id": webspace_id,
        "scenario_id": request["scenario_id"],
        "request_id": receipt["request_id"],
        "materialization_identity": active,
        **({"preview_operation_id": receipt["operation_id"]}
           if request.get("exact_preview_operation") is True else {}),
    }


def _retained_experiment_materialization(
    session: Any, snapshot_url: str, token: str, webspace_id: str,
    request: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Confirm an exact, currently published EXP through the owner's rebuild receipt."""
    from requests import RequestException

    try:
        response = session.get(snapshot_url, headers={"X-AdaOS-Token": token}, timeout=8)
        response.raise_for_status()
        return match_retained_preview_materialization(_plain(response.json()), webspace_id, request)
    except (RequestException, ValueError):
        return None


def _retained_selected_prototype_materialization(
    session: Any, owner_url: str, token: str, webspace_id: str,
    request: Mapping[str, Any], *, timeout_s: float,
) -> dict[str, Any] | None:
    """Recover an ordinary exact Preview from a correlated owner receipt.

    A still pending selected operation is not a new apply opportunity. This
    path observes the current live room, its completed rebuild and dependency
    cut. An explicit reopen can replace a completed operation whose current
    materialization has drifted. A lost response only allows observation.
    Unqualified/override-bearing requests retain their original write path.
    """
    from requests import RequestException

    source = request.get("source_webspace_id")
    revision = str(request.get("revision") or "")
    scenario = request.get("scenario_id")
    if (
        request.get("exact_preview_operation") is not True or not source
        or request.get("preview_stage") != "prototype" or not revision.isdigit()
        or request.get("source_fingerprint") or request.get("policy_fingerprint")
        or request.get("user_id") != "guest" or request.get("roles")
        or request.get("draft_id") or request.get("prewarm_room")
    ):
        return None
    owner = _service()

    def selected_operation() -> dict[str, Any] | None:
        current = owner.reconciler.describe(source)
        if (
            current.get("status") not in {"requested", "running", "accepted", "ready", "drifted"}
            or not current.get("operation_id") or current.get("preview_webspace_id") != webspace_id
            or current.get("desired_scenario") != scenario
            or current.get("exact_target") != {"stage": "prototype", "revision": revision}
        ):
            return None
        try:
            selected = owner.exact_preview_selection(source_webspace_id=source,
                preview_webspace_id=webspace_id, scenario_id=scenario)
        except ValueError:
            return None
        return current if selected == current.get("selected_project") else None

    operation = selected_operation()
    if operation is None:
        return None
    identity = operation["operation_id"]
    pending = {"ok": False, "accepted": False, "status": "pending",
               "preview_operation_id": identity, "reason": "preview_owner_delivery_pending"}

    def confirmed_drift(current: Mapping[str, Any]) -> bool:
        return (current.get("operation_id") == identity and current.get("status") == "drifted"
                and (current.get("drift") or {}).get("reason") == "owner_materialization_identity_changed")

    drifted = {**pending, "status": "drifted", "reason": "owner_materialization_identity_changed"}
    if timeout_s <= 0:
        return pending
    if operation.get("status") == "drifted":
        return drifted if confirmed_drift(operation) else None
    try:
        # Only the live owner can observe its process-local mounted skill
        # declarations. An SDK worker must not substitute its own runtime cut.
        response = session.post(f"{owner_url}/builder-materialize/observe",
            headers={"X-AdaOS-Token": token, "Accept": "application/json"},
            json=dict(request), timeout=max(1.0, timeout_s))
        response.raise_for_status()
        retained = _plain(response.json())
    except (RequestException, ValueError):
        return pending
    if (retained.get("status") == "drifted" and retained.get("preview_operation_id") == identity
            and confirmed_drift(selected_operation() or {})):
        return drifted
    if (retained.get("ok") is not True or retained.get("accepted") is not True
            or retained.get("retained_owner_materialization") is not True
            or retained.get("preview_operation_id") != identity):
        return pending
    materialization = _plain(retained.get("materialization_identity"))
    fingerprint = str(materialization.get("source_fingerprint") or "")
    if (materialization.get("webspace_id") != webspace_id or materialization.get("scenario_id") != scenario
            or materialization.get("revision") != revision
            or re.fullmatch(r"prototype_sha256_[a-f0-9]{64}", fingerprint) is None):
        return pending
    current = selected_operation()
    if (current is None or current.get("operation_id") != identity
            or current.get("status") != "ready"
            or (current.get("review_evidence") or {}).get("ui_digest") != "sha256:" + fingerprint.removeprefix("prototype_sha256_")):
        return {**pending, "reason": "preview_selection_changed"}
    return retained


def _require_owner_materialization_access(webspace_id: str, body: Mapping[str, Any]) -> None:
    """Navigation may deliver only an exact Preview owned by its origin.

    The general materializer retains the primary development permission and
    mutation-effect gate. A navigation tool must not use it to override the
    room's identity, policy, source bytes or another Webspace's selection.
    Verify scope before resolving any owner-control credential.
    """
    from adaos.sdk.core.authoring import _require_authoring_access
    from adaos.services.policy.caller import CallerAccessDenied
    from adaos.services.policy.invocation import current_envelope

    envelope = current_envelope()
    if envelope is None:
        return  # The normal SDK wrapper governs trusted local callers.
    navigation = _navigation_invocation()
    if navigation is None:
        _require_authoring_access(effect="primary")
        return
    source = body.get("source_webspace_id")
    if (
        body.get("exact_preview_operation") is not True
        or not source or source != navigation.origin.webspace_id
        or body.get("preview_stage") not in {"prototype", "automation"}
        or not body.get("revision") or not body.get("scenario_id")
        or body.get("user_id") != "guest" or body.get("roles")
        or body.get("source_fingerprint") or body.get("policy_fingerprint")
        or body.get("draft_id") or body.get("prewarm_room")
        or body.get("request_id") not in {None, navigation.control.request_id}
    ):
        raise CallerAccessDenied("invocation_preview_navigation_scope_mismatch")
    try:
        _service().exact_preview_selection(
            source_webspace_id=source,
            preview_webspace_id=webspace_id,
            scenario_id=body["scenario_id"],
        )
    except ValueError as exc:
        raise CallerAccessDenied("invocation_preview_navigation_scope_mismatch") from exc


def _confirmed_prototype_drift_before_navigation(
    source: str, preview_id: str, scenario: str | None, target: Mapping[str, Any],
) -> bool:
    """Let opening the existing Preview recover an owner-confirmed mismatch."""
    revision = str(target.get("revision") or "")
    if not scenario or target.get("stage") != "prototype" or not revision.isdigit():
        return False

    import requests

    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

    request = {"source_webspace_id": source, "scenario_id": scenario, "preview_stage": "prototype",
               "revision": revision, "exact_preview_operation": True, "user_id": "guest", "roles": []}
    _require_owner_materialization_access(preview_id, request)
    try:
        base = resolve_control_base_url(prefer_local=True)
        token = resolve_control_token(base_url=base)
    except RuntimeError:
        return False
    with requests.Session() as session:
        session.trust_env = False
        retained = _retained_selected_prototype_materialization(
            session, f"{base.rstrip('/')}/api/node/yjs/webspaces/{preview_id}", token,
            preview_id, request, timeout_s=8.0,
        )
    return bool(retained and retained.get("status") == "drifted")


def materialize_revision_via_owner(
    webspace_id: str,
    *,
    scenario_id: str,
    revision: str | None = None,
    preview_stage: str | None = None,
    preview_label: str | None = None,
    source_fingerprint: str | None = None,
    user_id: str = "guest",
    roles: list[str] | None = None,
    policy_fingerprint: str | None = None,
    prewarm_room: bool = False,
    event_payload: Mapping[str, Any] | None = None,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Materialize through the owner; allow bounded cold-workspace setup time.

    A client timeout does not cancel owner materialization. Do not blindly
    resubmit on timeout: inspect the pinned target/revision first.
    """

    import requests

    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

    if preview_stage not in {None, "prototype", "automation"}:
        raise ValueError("Preview is DEV-only; use production placement navigation")
    source_event = event_payload if isinstance(event_payload, Mapping) else {}
    meta = source_event.get("_meta") if isinstance(source_event.get("_meta"), Mapping) else {}
    body = {
        "preview_stage": preview_stage,
        "preview_label": preview_label,
        "scenario_id": str(scenario_id or "").strip(),
        "revision": str(revision or "").strip() or None,
        "source_fingerprint": str(source_fingerprint or "").strip() or None,
        "user_id": str(user_id or "guest").strip() or "guest",
        "roles": [str(role) for role in (roles or []) if str(role).strip()],
        "policy_fingerprint": str(policy_fingerprint or "").strip() or None,
        "source_webspace_id": str(source_event.get("source_webspace_id") or "").strip() or None,
        "draft_id": str(source_event.get("draft_id") or "").strip() or None,
        "request_id": str(meta.get("cmd_id") or "").strip() or None,
        "prewarm_room": bool(prewarm_room),
    }
    if source_event.get("exact_preview_operation") is True:
        body["exact_preview_operation"] = True
    if source_event.get("visual_review_publication_ref"):
        body["visual_review_publication_ref"] = str(source_event["visual_review_publication_ref"])
    _require_owner_materialization_access(webspace_id, body)
    base_url = resolve_control_base_url(prefer_local=True)
    token = resolve_control_token(base_url=base_url)
    session = requests.Session()
    session.trust_env = False
    try:
        from adaos.services.policy.invocation import current_envelope
        from adaos.services.builder.environment_recovery import connection_was_refused
        owner_url = f"{base_url.rstrip('/')}/api/node/yjs/webspaces/{webspace_id}"
        experiment = preview_stage == "prototype" and str(body["revision"] or "").startswith("EXP-")
        exact_automation = preview_stage == "automation" and str(body["revision"] or "").startswith("task.")
        snapshot_url = f"{owner_url}/materialization/snapshot?scope=essential"
        envelope = current_envelope()
        def observation_budget(maximum: float, *, reserve: float = 3.0) -> float:
            if envelope is None or envelope.control.deadline_at is None:
                return maximum
            return max(0.0, min(maximum, envelope.control.deadline_at - time.time() - reserve))

        retained = _retained_selected_prototype_materialization(
            session, owner_url, token, webspace_id, body, timeout_s=observation_budget(45.0),
        )
        if retained is not None:
            if retained.get("status") != "drifted":
                return retained
            body["recover_preview_operation_id"] = retained["preview_operation_id"]
        if experiment and not prewarm_room:
            retained = _retained_experiment_materialization(session, snapshot_url, token, webspace_id, body)
            if retained is not None:
                return retained
        def observe_automation(budget: float) -> dict[str, Any] | None:
            # Read back an exact owner receipt and, if requested, prewarm the
            # same room on the owner loop. This mode never applies a revision.
            response = session.post(
                f"{owner_url}/builder-materialize/observe",
                headers={"X-AdaOS-Token": token, "Accept": "application/json"},
                json=body,
                timeout=max(1.0, budget),
            )
            response.raise_for_status()
            result = _plain(response.json())
            if result.get("accepted") is False:
                if result.get("status") == "not_observed":
                    return None
                if result.get("status") == "pending":
                    return result
            identity = _plain(result.get("materialization_identity"))
            if not (
                result.get("retained_owner_materialization") is True
                and result.get("ok") is True and result.get("accepted") is True
                and identity.get("webspace_id") == webspace_id
                and identity.get("scenario_id") == body["scenario_id"]
                and identity.get("revision") == body["revision"]
                and (not prewarm_room or _plain(result.get("room_prewarm")).get("ready") is True)
            ):
                raise RuntimeError("builder_materialization_observation_invalid")
            return result

        def await_automation_observation(seconds: float) -> dict[str, Any] | None:
            deadline = time.monotonic() + seconds
            while time.monotonic() < deadline:
                try:
                    observed = observe_automation(min(90.0, deadline - time.monotonic()))
                except requests.RequestException:
                    observed = None
                if observed and observed.get("retained_owner_materialization") is True:
                    return observed
                time.sleep(min(4.0, max(0.0, deadline - time.monotonic())))
            return None

        if exact_automation:
            try:
                retained = observe_automation(90.0)
            except requests.ReadTimeout:
                retry_budget = observation_budget(30.0)
                if retry_budget <= 0:
                    raise
                # The initial request only observes the owner's receipt.
                # Require a fresh answer before sending any apply request.
                retained = observe_automation(retry_budget)
            if retained is not None:
                if retained.get("status") == "pending":
                    retained = await_automation_observation(120.0)
                    if retained is None:
                        raise RuntimeError("builder_materialization_pending: observe the retained task before reapplying")
                return retained
        wait_budget = max(1.0, min(float(timeout_s), 120.0))
        if preview_stage == "prototype" and body.get("exact_preview_operation") and str(body["revision"] or "").isdigit():
            # Keep a small part of the actual admitted deadline for observation.
            # A slow cold apply can be reported pending, never retried blindly.
            wait_budget = max(1.0, observation_budget(wait_budget, reserve=15.0))
        deadline = time.monotonic() + wait_budget
        retry = 0
        while True:
            try:
                response = session.post(
                    f"{owner_url}/builder-materialize",
                    headers={"X-AdaOS-Token": token, "Accept": "application/json"},
                    json=body,
                    timeout=max(1.0, deadline - time.monotonic()),
                )
                break
            except requests.ReadTimeout:
                retained = _retained_selected_prototype_materialization(
                    session, owner_url, token, webspace_id, body, timeout_s=observation_budget(12.0),
                )
                if retained is not None and retained.get("status") != "drifted":
                    return retained
                if exact_automation:
                    # Accepted HTTP work can finish after the caller deadline.
                    # Observe boundedly; never resend an ambiguous apply.
                    retained = await_automation_observation(120.0)
                    if retained is not None:
                        return retained
                if experiment and not prewarm_room:
                    retained = _retained_experiment_materialization(session, snapshot_url, token, webspace_id, body)
                    if retained is not None:
                        return retained
                raise
            except requests.ConnectionError as exc:
                # A refused socket accepted no HTTP command. Read timeouts and
                # all ambiguous outcomes remain subject to owner reconciliation.
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not connection_was_refused(exc):
                    raise
                time.sleep(min(0.5 * 2 ** min(retry, 4), 4.0, remaining))
                retry += 1
        response.raise_for_status()
        result = response.json()
    finally:
        session.close()
    if not isinstance(result, Mapping):
        raise RuntimeError("builder_materialization_owner_response_invalid")
    return dict(result)


def _canonical_json_digest(value: Any) -> str:
    encoded = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def _project_json_shape(actual: Any, expected: Any, *, path: str = "application") -> Any:
    """Extract the source-owned shape from an enriched runtime projection."""

    if isinstance(expected, Mapping):
        if not isinstance(actual, Mapping):
            raise RuntimeError(f"builder_reload_owner_projection_type_mismatch:{path}")
        missing = [str(key) for key in expected if key not in actual]
        if missing:
            raise RuntimeError(
                f"builder_reload_owner_projection_missing:{path}:" + ",".join(missing)
            )
        return {
            key: _project_json_shape(
                actual[key],
                value,
                path=f"{path}.{key}",
            )
            for key, value in expected.items()
        }
    if isinstance(expected, list):
        if not isinstance(actual, list) or len(actual) != len(expected):
            raise RuntimeError(f"builder_reload_owner_projection_list_mismatch:{path}")
        return [
            _project_json_shape(value, expected[index], path=f"{path}[{index}]")
            for index, value in enumerate(actual)
        ]
    return actual


def reload_via_owner(
    webspace_id: str,
    *,
    scenario_id: str,
    request_id: str | None = None,
    request_source: str = "sdk.builder.preview.reload_via_owner",
    expected_application: Mapping[str, Any] | None = None,
    expected_application_digest: str | None = None,
    timeout_s: float = 90.0,
) -> dict[str, Any]:
    """Reload source through the process that owns the live Yjs room.

    Builder workers often run outside the API process. They must not write the
    shared YStore while that process owns an in-memory room, because its older
    document can later overwrite the detached write. The optional digest makes
    the owner command an exact, read-after-write operation.
    """

    import requests

    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

    target_webspace = str(webspace_id or "").strip()
    target_scenario = str(scenario_id or "").strip()
    if not target_webspace or not target_scenario:
        raise ValueError("webspace_id and scenario_id are required")
    expected_projection = (
        dict(expected_application) if isinstance(expected_application, Mapping) else None
    )
    expected_digest = (
        str(expected_application_digest or "").strip()
        or (
            _canonical_json_digest(expected_projection)
            if expected_projection is not None
            else ""
        )
        or None
    )
    base_url = resolve_control_base_url(prefer_local=True).rstrip("/")
    token = resolve_control_token(base_url=base_url)
    command_id = str(request_id or "").strip() or None
    headers = {"X-AdaOS-Token": token, "Accept": "application/json"}
    if command_id:
        headers["X-Request-ID"] = command_id
        headers["X-Trace-ID"] = command_id
    body = {
        "scenario_id": target_scenario,
        "recreate_room": False,
        "request_id": command_id,
        "request_source": str(request_source or "").strip() or None,
    }
    session = requests.Session()
    session.trust_env = False
    deadline = time.monotonic() + max(1.0, min(float(timeout_s), 120.0))
    try:
        response = session.post(
            f"{base_url}/api/node/yjs/webspaces/{target_webspace}/reload",
            headers=headers,
            json=body,
            timeout=max(1.0, deadline - time.monotonic()),
        )
        response.raise_for_status()
        result = response.json()
        if not isinstance(result, Mapping):
            raise RuntimeError("builder_reload_owner_response_invalid")
        owner_result = dict(result)
        if not bool(owner_result.get("ok")) or not bool(
            owner_result.get("accepted", True)
        ):
            raise RuntimeError(
                str(
                    owner_result.get("detail")
                    or owner_result.get("error")
                    or "builder_reload_owner_rejected"
                )
            )

        verification: dict[str, Any] = {
            "attempted": bool(expected_digest),
            "expected_application_digest": expected_digest,
        }
        if expected_digest:
            snapshot_response = session.get(
                f"{base_url}/api/node/yjs/webspaces/{target_webspace}/materialization/snapshot",
                headers=headers,
                params={"scope": "essential"},
                timeout=max(1.0, deadline - time.monotonic()),
            )
            snapshot_response.raise_for_status()
            snapshot = snapshot_response.json()
            if not isinstance(snapshot, Mapping):
                raise RuntimeError("builder_reload_owner_snapshot_invalid")
            snapshot_payload = (
                snapshot.get("snapshot")
                if isinstance(snapshot.get("snapshot"), Mapping)
                else snapshot
            )
            ui = (
                snapshot_payload.get("ui")
                if isinstance(snapshot_payload.get("ui"), Mapping)
                else {}
            )
            application = (
                ui.get("application")
                if isinstance(ui.get("application"), Mapping)
                else {}
            )
            materialized_source = (
                _project_json_shape(application, expected_projection)
                if expected_projection is not None
                else application
            )
            actual_digest = _canonical_json_digest(materialized_source)
            actual_scenario = str(ui.get("current_scenario") or "").strip() or None
            verification.update(
                {
                    "current_scenario": actual_scenario,
                    "materialized_source_application_digest": actual_digest,
                    "matched": actual_digest == expected_digest
                    and actual_scenario == target_scenario,
                }
            )
            if not verification["matched"]:
                raise RuntimeError(
                    "builder_reload_owner_verification_failed: "
                    f"scenario={actual_scenario or '-'} "
                    f"expected={expected_digest} actual={actual_digest}"
                )
        owner_result["delivery"] = "owner_control_api"
        owner_result["projection_verification"] = verification
        return owner_result
    finally:
        session.close()


def ensure_dev_webspace_via_owner(
    scenario_id: str,
    *,
    requested_id: str,
    title: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Create the Preview Webspace through the process that owns Yjs state."""

    import requests

    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

    base_url = resolve_control_base_url(prefer_local=True)
    token = resolve_control_token(base_url=base_url)
    body = {
        "scenario_id": str(scenario_id or "").strip(),
        "requested_id": str(requested_id or "").strip(),
        "title": str(title or "").strip() or None,
    }
    session = requests.Session()
    session.trust_env = False
    try:
        response = session.post(
            f"{base_url.rstrip('/')}/api/node/yjs/dev-webspaces/ensure",
            headers={"X-AdaOS-Token": token, "Accept": "application/json"},
            json=body,
            timeout=max(1.0, min(float(timeout_s), 120.0)),
        )
        response.raise_for_status()
        result = response.json()
    finally:
        session.close()
    if not isinstance(result, Mapping):
        raise RuntimeError("builder_dev_webspace_owner_response_invalid")
    return dict(result)


async def materialize_revision_async(webspace_id: str, **kwargs: Any) -> dict[str, Any]:
    from adaos.services.scenario.webspace_runtime import apply_builder_revision_materialization

    return _plain(await apply_builder_revision_materialization(webspace_id, **kwargs))


def invalidate_scenario_caches(scenario_id: str, *, reason: str = "sdk.builder.preview") -> None:
    """Invalidate loader and resolved-webspace caches after DEV file writes."""

    from adaos.services.scenarios import loader as scenarios_loader

    scenarios_loader.invalidate_cache(scenario_id=scenario_id, space="dev")
    scenarios_loader.invalidate_cache(scenario_id=scenario_id, space="workspace")
    from adaos.services.scenario import webspace_runtime

    invalidate = getattr(webspace_runtime, "_invalidate_resolved_webspace_cache", None)
    if callable(invalidate):
        invalidate(scenario_id=scenario_id, reason=reason)


__sdk_exports__ = ("select_project", "navigation_link", "request_prototype_review")

__all__ = [
    "context_inspector",
    "deliver_generation_publication",
    "dev_webspace_id",
    "delete_development_skill",
    "dialog_widget_config",
    "ensure",
    "ensure_dev_webspace",
    "get_binding",
    "get_data_profile",
    "get_workspace_binding",
    "invalidate_scenario_caches",
    "list_builder_hosts",
    "list_development_skills",
    "materialize_revision",
    "materialize_revision_via_owner",
    "reload_via_owner",
    "ensure_dev_webspace_via_owner",
    "materialize_revision_async",
    "navigation_link",
    "open_workspace",
    "public_app_base",
    "request_prototype_review",
    "open_dev_webspace",
    "reload",
    "reload_async",
    "resolve_builder_context",
    "refresh_follow_active_target",
    "select_project",
    "select_data_profile",
    "select_target",
    "set_active_draft",
    "set_selected_project",
    "snapshot",
    "canonical_source_webspace_id",
    "action_source_webspace_id",
]
