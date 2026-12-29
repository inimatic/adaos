from __future__ import annotations

import copy
import hashlib
import json
import re
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

import yaml

from adaos.domain.artifact_release import (
    ArtifactReleaseContractError,
    WorkspaceLock,
    canonical_payload_digest,
)
from adaos.services.agent_context import get_ctx
from adaos.services.builder.action_contracts import build_builder_action
from adaos.services.builder.activity_executors import (
    builder_lifecycle_executor_registrations,
)
from adaos.services.builder.errors import BuilderWorkflowError as BuilderWorkflowError
from adaos.services.builder.governed import (
    admit_legacy_transition,
    canonical_command,
    compiled_builder_change_definition,
    governed_instance,
    legacy_action_for_command,
    workflow_description,
)
from adaos.services.builder.data_modes import (
    BuilderDataModeError,
    implementation_mapping_report,
    normalize_binding_state,
    put_profile,
    select_profile,
)
from adaos.services.builder.project_aggregate import (
    BuilderProjectError,
    begin_mutation,
    capture_compatibility_record,
    finish_mutation,
    normalize_portfolio,
    normalize_project,
    rebase_change as rebase_project_change,
    restore_compatibility_record,
    set_dependencies,
    set_focus,
)
from adaos.services.builder.placement import (
    BuilderPlacementError,
    active_project_placement,
    normalize_project_placement,
)
from adaos.services.conversation_interactions import create_interaction
from adaos.services.conversational_pipeline import compile_conversational_package
from adaos.services.governed_workflow import (
    CompiledWorkflowDefinition,
    compile_definition,
    migrate_workflow_instance,
    validate_workflow_record,
    verified_workflow_principal,
    workflow_definition_digest,
)
from adaos.services.builder.release_evidence import applied_release_record
from adaos.services.builder.surface import (
    builder_action_label,
    builder_action_label_ref,
    builder_input_prompt,
    builder_surface_locale_context,
    localize_builder_explanation,
    normalize_builder_locale,
)
from adaos.services.builder.specification import specification_projection
from adaos.services.builder.specification_delta import (
    apply_delta,
    normalize_specification,
    prepare_delta,
)
from adaos.services.runtime_paths import current_state_dir
from adaos.services.workflow_artifacts import (
    WorkflowArtifactError,
    canonical_workflow_bytes,
    load_manifest_bound_workflow,
    validate_workflow_definition_report,
)
from adaos.services.workflow_authoring import (
    default_workflow_role_policy,
    workflow_abi_schema_records,
)
from adaos.services.workflow_registry import (
    WorkflowAdapterRegistryError,
    platform_workflow_adapter_registry,
)
from adaos.services.workflow_metrics import (
    workflow_metrics_evidence,
    workflow_metrics_report,
)
from adaos.services.workflow_static_reports import workflow_static_report
from adaos.services.workflow_execution import (
    WorkflowExecutorRegistry,
    description_with_executor_readiness,
    prepare_interaction_invocation,
    prepare_sdk_invocation,
)
from adaos.services.scenario.workflow_translation import (
    LegacyWorkflowTranslationError,
    shadow_compare_legacy_workflow,
    translate_legacy_scenario_workflow,
)


BUILDER_WORKFLOW_SCHEMA = "adaos.builder.workflow.v1"
BUILDER_CHANGE_SET_SCHEMA = "adaos.builder.change_set.v1"
BUILDER_CHANGE_SCHEMA = "adaos.builder.change.v1"
BUILDER_RUN_SCHEMA = "adaos.builder.run.v1"
BUILDER_PACKAGE_CUTOVER_ENV = "ADAOS_BUILDER_REQUIRE_ACTIVE_PACKAGE"


def _feature_flag(value: bool | None, *, env_name: str) -> bool:
    if value is not None:
        return bool(value)
    token = str(os.getenv(env_name) or "").strip().lower()
    if token in {"", "0", "false", "no", "off"}:
        return False
    if token in {"1", "true", "yes", "on"}:
        return True
    raise BuilderWorkflowError(f"{env_name} must be a boolean feature flag")


BUILDER_CONTEXT_PACKET_SCHEMA = "adaos.builder.context_packet.v1"
BUILDER_INTERACTION_FRAME_SCHEMA = "adaos.builder.interaction_frame.v1"
BUILDER_WORKFLOW_EVENT = "builder.workflow.changed"
_EDIT_CONTEXT_CACHE: dict[tuple[str, str, str, str], dict[str, Any]] = {}
_LOCK = threading.RLock()


@lru_cache(maxsize=2048)
def _read_project_manifest_cached(
    manifest_path: str,
    mtime_ns: int,
    size: int,
) -> dict[str, Any]:
    """Parse one exact Project manifest revision.

    Component ownership is projected into the Application registry.  Once that
    index identifies the owner, repeatedly parsing the same Project YAML adds no
    authority and made every Builder workbench read scan hundreds of manifests.
    The filesystem identity keeps direct DEV edits observable without retaining
    stale manifest bytes.
    """

    del mtime_ns, size
    path = Path(manifest_path)
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise BuilderWorkflowError(
            f"cannot resolve owning Project from {path}"
        ) from exc
    return dict(value) if isinstance(value, Mapping) else {}
_MAX_STATE_BYTES = 512 * 1024
_MAX_INLINE_STATE_BYTES = 384 * 1024
_MAX_PORTFOLIO_RECORD_BYTES = 512 * 1024
_MAX_CONTEXT_PACKET_BYTES = 512 * 1024
_MAX_CHANGE_RUN_LEDGER_BYTES = 2 * 1024 * 1024
_MAX_GOVERNED_LEDGER_BYTES = 2 * 1024 * 1024
_MAX_HISTORY = 50
_MAX_CHANGE_ISSUES = 50
_MAX_CHANGE_RUNS = 100
_MAX_ACCEPTANCE_CONSTRAINTS = 100
_CHANGE_SET_TERMINAL_STATES = {"published", "rejected", "superseded"}
_ISSUE_STATES = {"open", "in_progress", "resolved", "deferred"}
_ISSUE_LANES = {"prototype", "automation"}
_PROJECT_MUTATION_START_ACTIONS = {
    "automation_started",
    "handoff_to_automation",
    "automation_iteration_started",
    "request_return_to_prototype",
}
_PROJECT_MUTATION_FINISH_ACTIONS = {
    "automation_completed": (False, True),
    "automation_failed": (False, False),
    "return_to_prototype": (False, True),
    "return_to_prototype_failed": (False, False),
}
_PROJECT_ATOMIC_MUTATION_ACTIONS = {"prototype_revision_recorded", "adopt_experiment"}
_BUILDER_WORKFLOW_GUARDS = frozenset({"always"})
_BUILDER_WORKFLOW_ACTIVITIES = frozenset(
    {
        "builder.codex.run",
        "builder.prototype.derive",
        "builder.publication.publish",
        "builder.trial.activate",
    }
)


def remaining_change_issue_capacity(change_set: Mapping[str, Any] | None) -> int:
    """Return the number of issues that can still join one Change."""

    issues = (
        [item for item in change_set.get("issues") or [] if isinstance(item, Mapping)]
        if isinstance(change_set, Mapping)
        else []
    )
    return max(0, _MAX_CHANGE_ISSUES - len(issues))


def _reset_compatibility_head_for_new_change(
    workflow: dict[str, Any],
    *,
    prototype_first: bool,
) -> None:
    """Detach the mutable compatibility head from predecessor lineage."""

    workflow["active_phase"] = "prototype"
    workflow["automation"] = {
        "status": "not_started",
        "iteration": 0,
        "source_prototype_revision": _mapping(workflow.get("prototype")).get(
            "head_revision"
        ),
    }
    workflow["delivery"] = {"status": "idle"}
    workflow["pending_transition"] = None
    workflow["context_packet"] = None
    workflow.pop("context_packet_external", None)
    if prototype_first:
        prototype = _mapping(workflow.get("prototype"))
        prototype.update(
            {
                "status": "working",
                "stable": False,
                "frozen_at": None,
                "acceptance": None,
            }
        )
        workflow["prototype"] = prototype


def _file_signature(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_mtime_ns, stat.st_size


@lru_cache(maxsize=32)
def _inspect_workflow_definition(raw: bytes, source: str) -> dict[str, Any]:
    validation = validate_workflow_definition_report(raw)
    inspection: dict[str, Any] = {
        "schema": "adaos.workflow.inspection.v1",
        "source": source,
        "status": "invalid",
        "validation": copy.deepcopy(validation.report),
        "binding": None,
    }
    if validation.compiled is None:
        return inspection
    try:
        binding = platform_workflow_adapter_registry().bind(validation.compiled)
    except WorkflowAdapterRegistryError as exc:
        inspection["status"] = "binding_rejected"
        inspection["validation"]["diagnostics"].append(
            {
                "code": "workflow.registry.binding_rejected",
                "severity": "error",
                "path": "$.transitions",
                "message": str(exc),
            }
        )
    else:
        inspection["status"] = "admitted"
        inspection["binding"] = binding
    return inspection


@lru_cache(maxsize=16)
def _load_builder_skill_definition(
    skill_root: str,
    _manifest_signature: tuple[int, int],
    _definition_signature: tuple[int, int],
) -> tuple[CompiledWorkflowDefinition, dict[str, Any], dict[str, Any], str]:
    artifact = load_manifest_bound_workflow(
        Path(skill_root),
        manifest_name="skill.yaml",
        registered_guards=set(_BUILDER_WORKFLOW_GUARDS),
        registered_activities=set(_BUILDER_WORKFLOW_ACTIVITIES),
        allow_legacy_inline=False,
    )
    if artifact is None:
        raise WorkflowArtifactError("builder_skill must reference workflow.json")
    if artifact.compiled.workflow_type != "builder.change":
        raise WorkflowArtifactError(
            "builder_skill workflow_type must be builder.change"
        )
    binding = platform_workflow_adapter_registry().bind(artifact.compiled)
    return (
        artifact.compiled,
        copy.deepcopy(artifact.validation_report),
        copy.deepcopy(binding),
        artifact.definition_digest,
    )


def _now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _replace_path(source: Path, target: Path) -> None:
    """Retry a bounded atomic replace when Windows briefly locks the target."""

    for attempt in range(6):
        try:
            source.replace(target)
            return
        except PermissionError:
            if attempt >= 5:
                raise
            time.sleep(0.01 * (2**attempt))


def _kind(value: Any) -> str:
    token = str(value or "").strip().lower().rstrip("s")
    if token not in {"project", "scenario", "skill"}:
        raise BuilderWorkflowError("object_type must be project, scenario or skill")
    return token


def _project_id(value: Any) -> str:
    token = str(value or "").strip()
    if (
        not token
        or token in {".", ".."}
        or any(char in token for char in ("/", "\\", "\0"))
    ):
        raise BuilderWorkflowError("object_id is required and must be a project id")
    return token


def _mapping(value: Any) -> dict[str, Any]:
    return dict(value) if isinstance(value, Mapping) else {}


def _trial_feedback(trials):
    """Expose the reviewer's notes from durable Trial evidence, including older text-only reports."""
    notes = []
    for trial in trials:
        remarks = (trial,) if isinstance(trial, str) else (
            observation.get("review_feedback") for observation in _mapping(trial).get("observations") or ()
            if isinstance(observation, Mapping))
        for remark in remarks:
            if isinstance(remark, str) and remark.strip():
                notes.append(remark.strip()[:240])
                if len(notes) == 4:
                    return " · ".join(notes)
    return " · ".join(notes) or None


def _manifest_name(kind: str) -> str:
    return {
        "project": "project.yaml",
        "scenario": "scenario.yaml",
        "skill": "skill.yaml",
    }[_kind(kind)]


def _project_manifest_metadata_from_value(
    manifest: Mapping[str, Any],
    *,
    kind: str,
    object_id: str,
) -> dict[str, Any]:
    catalog = _mapping(manifest.get("catalog"))
    return {
        "title": str(
            catalog.get("title")
            or manifest.get("title")
            or manifest.get("name")
            or manifest.get("id")
            or object_id
        ).strip()
        or object_id,
        "description": str(
            catalog.get("description") or manifest.get("description") or ""
        ).strip()
        or None,
        "version": str(manifest.get("version") or "").strip() or None,
        "manifest_name": _manifest_name(kind),
    }


def _project_component_refs_from_manifest(manifest: Mapping[str, Any]) -> list[str]:
    components = _mapping(manifest.get("components"))
    owned = [
        str(item.get("ref") or "").strip()
        for item in components.get("owned") or []
        if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
    ]
    return list(dict.fromkeys(owned))


def resolve_prototype_resource_owner(
    resources: Any,
    resource_types: Sequence[str],
    *,
    component_ref: str,
    dev_projects_root: Path,
) -> str:
    """Share the same ownership proof at review and implementation boundaries."""
    from adaos.services.resources.prototype import PrototypeResourceConflict

    owners = {
        str(
            _mapping(_mapping(resources.definition(ref)).get("metadata")).get(
                "project_ref"
            )
            or ""
        )
        for ref in resource_types
    }
    if len(owners) != 1:
        raise PrototypeResourceConflict(
            "prototype resources must share one declared owner"
        )
    owner_ref = owners.pop()
    if owner_ref == component_ref:
        return owner_ref
    if component_ref.startswith("project:") or not owner_ref.startswith("project:"):
        raise PrototypeResourceConflict(
            "prototype resource owner does not match the workflow target"
        )
    owner_id = _project_id(owner_ref.partition(":")[2])
    try:
        manifest = yaml.safe_load(
            (dev_projects_root / owner_id / "project.yaml").read_text(
                encoding="utf-8-sig"
            )
        )
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise PrototypeResourceConflict(
            "prototype resource owner manifest is unavailable"
        ) from exc
    if (
        not isinstance(manifest, Mapping)
        or str(manifest.get("id") or "") != owner_id
        or component_ref not in _project_component_refs_from_manifest(manifest)
    ):
        raise PrototypeResourceConflict(
            "prototype resource owner does not own the workflow component"
        )
    return owner_ref


def _project_dependency_edges_from_manifest(
    manifest: Mapping[str, Any],
    *,
    project_ref: str,
) -> list[dict[str, str]]:
    components = _mapping(manifest.get("components"))
    refs = [
        *_project_component_refs_from_manifest(manifest),
        *[
            str(item.get("ref") or "").strip()
            for item in components.get("dependencies") or []
            if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
        ],
    ]
    edges: list[dict[str, str]] = []
    for ref in dict.fromkeys(refs):
        edges.append({"from_ref": project_ref, "to_ref": ref, "kind": "requires"})
    return edges


def _default_project_entrypoint(manifest: Mapping[str, Any]) -> dict[str, Any] | None:
    entrypoints = [
        dict(item)
        for item in manifest.get("entrypoints") or []
        if isinstance(item, Mapping)
    ]
    if not entrypoints:
        return None
    return next(
        (item for item in entrypoints if item.get("default") is True), entrypoints[0]
    )


def _scenario_id_from_ref(value: Any) -> str | None:
    token = str(value or "").strip()
    if not token.startswith("scenario:"):
        return None
    scenario_id = token.split(":", 1)[1].strip()
    return scenario_id or None


def _bounded_text(value: Any, *, field: str, max_length: int) -> str:
    token = " ".join(str(value or "").split())
    if not token:
        raise BuilderWorkflowError(f"{field} is required")
    if len(token) > max_length:
        raise BuilderWorkflowError(f"{field} exceeds {max_length} characters")
    return token


def _reject_transport_corruption(value: Any, *, field: str) -> None:
    """Reject new text whose original Unicode code points were already lost."""

    values: list[Any]
    if isinstance(value, Mapping):
        values = list(value.values())
    elif isinstance(value, (list, tuple)):
        values = list(value)
    else:
        token = str(value or "")
        if "\ufffd" in token or "????" in token:
            raise BuilderWorkflowError(
                f"{field} appears transport-corrupted; submit the original text as UTF-8"
            )
        return
    for item in values:
        _reject_transport_corruption(item, field=field)


def _normalize_issue(value: Any, *, index: int) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise BuilderWorkflowError("change set issues must be objects")
    issue_id = str(value.get("issue_id") or value.get("id") or f"I{index:03d}").strip()
    if not issue_id or len(issue_id) > 80:
        raise BuilderWorkflowError(
            "change set issue_id is required and must be at most 80 characters"
        )
    title = _bounded_text(
        value.get("title") or value.get("summary"),
        field="change set issue title",
        max_length=240,
    )
    lane = str(value.get("lane") or value.get("target_phase") or "").strip().lower()
    if lane not in _ISSUE_LANES:
        raise BuilderWorkflowError(
            "change set issue lane must be prototype or automation"
        )
    status = str(value.get("status") or "open").strip().lower()
    if status not in _ISSUE_STATES:
        raise BuilderWorkflowError(
            "change set issue status must be open, in_progress, resolved, or deferred"
        )
    raw_criteria = value.get("acceptance_criteria") or value.get("acceptance") or []
    if isinstance(raw_criteria, str):
        raw_criteria = [raw_criteria]
    if not isinstance(raw_criteria, (list, tuple)):
        raise BuilderWorkflowError(
            "change set issue acceptance_criteria must be a list"
        )
    if len(raw_criteria) > 20:
        raise BuilderWorkflowError(
            "change set issue acceptance_criteria exceeds 20 items; split the Issue before planning"
        )
    criteria = [
        _bounded_text(item, field="acceptance criterion", max_length=500)
        for item in raw_criteria
    ]
    if not criteria:
        raise BuilderWorkflowError(
            "every change set issue requires acceptance_criteria"
        )
    structural_status = str(value.get("structural_status") or "active").strip().lower()
    if structural_status not in {"active", "split", "merged"}:
        raise BuilderWorkflowError(
            "issue structural_status must be active, split, or merged"
        )
    from .issue_applicability import normalize_issue_applicability
    try:
        applicability = normalize_issue_applicability(value)
    except ValueError as exc:
        raise BuilderWorkflowError(str(exc)) from exc
    def bounded_refs(field: str, maximum: int) -> list[str]:
        raw = value.get(field, [])
        if raw is None:
            raw = []
        if not isinstance(raw, (list, tuple)):
            raise BuilderWorkflowError(f'change set issue {field} must be a list')
        refs = list(dict.fromkeys(str(item).strip() for item in raw if str(item).strip()))
        if len(refs) > maximum:
            raise BuilderWorkflowError(f'change set issue {field} exceeds {maximum} items')
        return refs
    from .issue_planning import normalize_provenance
    try:
        provenance = normalize_provenance(value)
    except ValueError as exc:
        raise BuilderWorkflowError(str(exc)) from exc
    return {
        **applicability,
        **provenance,
        "issue_id": issue_id,
        "title": title,
        "lane": lane,
        "status": status,
        "acceptance_criteria": criteria,
        "priority": str(value.get("priority") or "").strip() or None,
        "confidence": (
            max(0.0, min(1.0, float(value.get("confidence"))))
            if value.get("confidence") is not None
            else None
        ),
        "semantic_refs": bounded_refs('semantic_refs', 100),
        "source_message_ids": bounded_refs('source_message_ids', 100),
        "structural_status": structural_status,
        "derived_from_issue_ids": bounded_refs('derived_from_issue_ids', 50),
        "superseded_by_issue_ids": bounded_refs('superseded_by_issue_ids', 50),
    }


def _normalize_change_set(value: Any) -> dict[str, Any] | None:
    if (
        not isinstance(value, Mapping)
        or not str(value.get("change_set_id") or "").strip()
    ):
        return None
    issues: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(value.get("issues") or [], start=1):
        issue = _normalize_issue(item, index=index)
        issue_id = issue["issue_id"]
        if issue_id in seen:
            raise BuilderWorkflowError(f"duplicate change set issue_id: {issue_id}")
        seen.add(issue_id)
        issues.append(issue)
    from .issue_planning import verify_decomposition
    try:
        verify_decomposition(issues)
    except ValueError as exc:
        raise BuilderWorkflowError(str(exc)) from exc
    route = str(value.get("route") or "").strip().lower()
    if route not in {"prototype_first", "automation_direct"}:
        route = (
            "prototype_first"
            if any(item["lane"] == "prototype" for item in issues)
            else "automation_direct"
        )
    gate = (
        str(
            value.get("gate")
            or ("prototype" if route == "prototype_first" else "automation")
        )
        .strip()
        .lower()
    )
    if gate not in {"prototype", "automation", "trial", "publication", "complete"}:
        gate = "prototype" if route == "prototype_first" else "automation"
    status = str(value.get("status") or "planned").strip().lower()
    member_change_ids = list(
        dict.fromkeys(
            str(item).strip()
            for item in value.get("member_change_ids") or []
            if str(item).strip()
        )
    )[-100:]
    change_set_id = str(value.get("change_set_id") or "").strip()
    if change_set_id not in member_change_ids:
        member_change_ids.insert(0, change_set_id)
    return {
        "schema": BUILDER_CHANGE_SET_SCHEMA,
        "change_set_id": change_set_id,
        "request": _bounded_text(
            value.get("request"), field="change set request", max_length=4000
        ),
        "request_addenda": [
            _bounded_text(item, field="change set request addendum", max_length=4000)
            for item in value.get("request_addenda") or []
        ][-50:],
        "route": route,
        "gate": gate,
        "status": status,
        "issues": issues,
        "member_change_ids": member_change_ids,
        "source_message_ids": [
            str(item).strip()
            for item in value.get("source_message_ids") or []
            if str(item).strip()
        ][-100:],
        "created_at": str(value.get("created_at") or "").strip() or None,
        "updated_at": str(value.get("updated_at") or "").strip() or None,
        "supersedes_change_set_id": str(
            value.get("supersedes_change_set_id")
            or value.get("supersedes_change_id")
            or ""
        ).strip()
        or None,
    }


def _normalize_run(value: Any, *, change_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise BuilderWorkflowError("change runs must be objects")
    run_id = str(value.get("run_id") or value.get("id") or "").strip()
    if not run_id or len(run_id) > 160:
        raise BuilderWorkflowError(
            "run_id is required and must be at most 160 characters"
        )
    linked_change_id = str(value.get("change_id") or change_id).strip()
    if linked_change_id != change_id:
        raise BuilderWorkflowError("run change_id does not match its Change")
    status = str(value.get("status") or "succeeded").strip().lower()
    if status not in {
        "queued",
        "running",
        "succeeded",
        "failed",
        "cancelled",
        "superseded",
    }:
        raise BuilderWorkflowError("invalid Builder Run status")
    purpose = str(value.get("purpose") or "iteration").strip().lower()
    if purpose not in {"iteration", "experiment", "evaluation", "recovery"}:
        raise BuilderWorkflowError("invalid Builder Run purpose")
    adoption_status = (
        str(
            value.get("adoption_status")
            or ("pending" if purpose == "experiment" else "not_applicable")
        )
        .strip()
        .lower()
    )
    if adoption_status not in {"not_applicable", "pending", "adopted", "discarded"}:
        raise BuilderWorkflowError("invalid Builder Run adoption status")
    if purpose != "experiment" and adoption_status != "not_applicable":
        raise BuilderWorkflowError("only Experiment Runs have adoption state")
    workflow_metrics = value.get("workflow_metrics")
    if workflow_metrics is not None and not isinstance(workflow_metrics, Mapping):
        raise BuilderWorkflowError("Builder Run workflow_metrics must be an object")
    if isinstance(workflow_metrics, Mapping):
        try:
            validate_workflow_record(
                "adaos.workflow.metrics_evidence.v1",
                workflow_metrics,
            )
        except ValueError as exc:
            raise BuilderWorkflowError(
                f"invalid Builder Run workflow_metrics: {exc}"
            ) from exc
    return {
        "schema": BUILDER_RUN_SCHEMA,
        "run_id": run_id,
        "change_id": change_id,
        "activity": str(value.get("activity") or "workflow").strip() or "workflow",
        "executor": str(value.get("executor") or "builder.workflow").strip()
        or "builder.workflow",
        "purpose": purpose,
        "adoption_status": adoption_status,
        "status": status,
        "context_packet_digest": str(value.get("context_packet_digest") or "").strip()
        or None,
        "environment_ref": str(value.get("environment_ref") or "").strip() or None,
        "input_refs": [
            str(item).strip()
            for item in value.get("input_refs") or []
            if str(item).strip()
        ][-100:],
        "output_refs": [
            str(item).strip()
            for item in value.get("output_refs") or []
            if str(item).strip()
        ][-100:],
        "evidence_refs": [
            str(item).strip()
            for item in value.get("evidence_refs") or []
            if str(item).strip()
        ][-100:],
        "workflow_metrics": copy.deepcopy(dict(workflow_metrics or {})) or None,
        "execution_metrics": _execution_metrics(value.get("execution_metrics")),
        "started_at": str(value.get("started_at") or "").strip() or None,
        "completed_at": str(value.get("completed_at") or "").strip() or None,
        "error": str(value.get("error") or "").strip() or None,
    }


def _execution_metrics(value):
    from adaos.services.builder.run_observability import validate_execution_metrics
    try:
        return validate_execution_metrics(value)
    except Exception as exc:
        raise BuilderWorkflowError(f"invalid Builder Run execution_metrics: {exc}") from exc


def _normalize_acceptance_constraint(value: Any, *, change_id: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise BuilderWorkflowError("acceptance constraints must be objects")
    constraint_id = str(value.get("constraint_id") or "").strip()
    if not constraint_id or len(constraint_id) > 160:
        raise BuilderWorkflowError(
            "acceptance constraint_id is required and must be at most 160 characters"
        )
    linked_change_id = str(value.get("change_id") or "").strip()
    if linked_change_id != change_id:
        raise BuilderWorkflowError(
            "acceptance constraint change_id does not match its Change"
        )
    review_id = str(value.get("review_id") or "").strip()
    project_ref = str(value.get("project_ref") or "").strip()
    artifact_ref = str(value.get("artifact_ref") or "").strip()
    target_ref = str(value.get("target_ref") or "").strip()
    kind = str(value.get("kind") or "").strip().lower()
    status = str(value.get("status") or "active").strip().lower()
    source_revision = str(value.get("source_revision") or "").strip()
    created_at = str(value.get("created_at") or "").strip()
    if not review_id or len(review_id) > 160:
        raise BuilderWorkflowError("acceptance constraint review_id is required")
    if not project_ref.startswith("scenario:") or len(project_ref) > 300:
        raise BuilderWorkflowError(
            "acceptance constraint project_ref must identify a scenario"
        )
    if not artifact_ref or len(artifact_ref) > 300:
        raise BuilderWorkflowError("acceptance constraint artifact_ref is required")
    if not target_ref.startswith(("widget:", "field:")) or len(target_ref) > 300:
        raise BuilderWorkflowError(
            "acceptance constraint target_ref must identify a widget or field"
        )
    if kind not in {
        "present",
        "label_equals",
        "property_equals",
        "visible",
        "order_before",
        "data_mode",
    }:
        raise BuilderWorkflowError("invalid acceptance constraint kind")
    if status not in {"active", "satisfied", "violated", "unverifiable", "superseded"}:
        raise BuilderWorkflowError("invalid acceptance constraint status")
    if not source_revision or len(source_revision) > 80 or not created_at:
        raise BuilderWorkflowError(
            "acceptance constraint source revision and created_at are required"
        )
    return {
        "schema": "adaos.builder.acceptance_constraint.v1",
        "constraint_id": constraint_id,
        "change_id": change_id,
        "review_id": review_id,
        "project_ref": project_ref,
        "artifact_ref": artifact_ref,
        "target_ref": target_ref,
        "kind": kind,
        "expected": copy.deepcopy(value.get("expected")),
        "source_revision": source_revision,
        "status": status,
        "last_evaluation": copy.deepcopy(value.get("last_evaluation"))
        if isinstance(value.get("last_evaluation"), Mapping)
        else None,
        "created_at": created_at,
        "updated_at": str(value.get("updated_at") or "").strip() or None,
        "superseded_reason": str(value.get("superseded_reason") or "").strip() or None,
        "superseded_by_ref": str(value.get("superseded_by_ref") or "").strip() or None,
    }


def _normalize_change(value: Any) -> dict[str, Any] | None:
    legacy = _normalize_change_set(value)
    if legacy is None:
        return None
    change_id = str(value.get("change_id") or legacy["change_set_id"]).strip()
    if change_id != legacy["change_set_id"]:
        raise BuilderWorkflowError(
            "change_id and change_set_id must identify the same Change"
        )
    runs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value.get("runs") or []:
        run = _normalize_run(item, change_id=change_id)
        if run["run_id"] in seen:
            raise BuilderWorkflowError(f"duplicate Builder Run id: {run['run_id']}")
        seen.add(run["run_id"])
        runs.append(run)
    constraints: list[dict[str, Any]] = []
    seen_constraints: set[str] = set()
    for item in value.get("acceptance_constraints") or []:
        constraint = _normalize_acceptance_constraint(item, change_id=change_id)
        constraint_id = constraint["constraint_id"]
        if constraint_id in seen_constraints:
            raise BuilderWorkflowError(
                f"duplicate acceptance constraint id: {constraint_id}"
            )
        seen_constraints.add(constraint_id)
        constraints.append(constraint)
    if len(constraints) > _MAX_ACCEPTANCE_CONSTRAINTS:
        raise BuilderWorkflowError(
            f"a Change supports at most {_MAX_ACCEPTANCE_CONSTRAINTS} acceptance constraints"
        )
    return {
        **legacy,
        "schema": BUILDER_CHANGE_SCHEMA,
        "change_id": change_id,
        "change_set_id": change_id,
        "project_ref": str(value.get("project_ref") or "").strip() or None,
        "base_ref": copy.deepcopy(value.get("base_ref"))
        if isinstance(value.get("base_ref"), Mapping)
        else None,
        "base_generation": max(0, int(value.get("base_generation") or 0)),
        "affected_refs": list(
            dict.fromkeys(
                str(item).strip()
                for item in value.get("affected_refs") or []
                if str(item).strip()
            )
        )[:500],
        "runs": runs[-_MAX_CHANGE_RUNS:],
        "acceptance_constraints": constraints,
        "specification_delta": copy.deepcopy(dict(value["specification_delta"]))
        if isinstance(value.get("specification_delta"), Mapping)
        else None,
        "context_packet_digest": str(value.get("context_packet_digest") or "").strip()
        or None,
        "teacher_candidate_refs": [
            copy.deepcopy(dict(item))
            for item in value.get("teacher_candidate_refs") or []
            if isinstance(item, Mapping)
        ][-100:],
        "promotion_privacy_scope": str(
            value.get("promotion_privacy_scope") or ""
        ).strip()
        or None,
        "supersedes_change_id": str(
            value.get("supersedes_change_id")
            or value.get("supersedes_change_set_id")
            or ""
        ).strip()
        or None,
    }


def _change_set_compatibility(
    change: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if not isinstance(change, Mapping):
        return None
    # Drop non-legacy history before copying: large Run evidence was copied
    # repeatedly only to be discarded immediately afterwards.
    value = dict(change)
    value["schema"] = BUILDER_CHANGE_SET_SCHEMA
    value["change_set_id"] = str(
        value.get("change_id") or value.get("change_set_id") or ""
    ).strip()
    value.pop("change_id", None)
    value.pop("runs", None)
    value.pop("acceptance_constraints", None)
    value.pop("context_packet_digest", None)
    value.pop("teacher_candidate_refs", None)
    value.pop("promotion_privacy_scope", None)
    value.pop("project_ref", None)
    value.pop("base_ref", None)
    value.pop("base_generation", None)
    value.pop("affected_refs", None)
    value["supersedes_change_set_id"] = (
        str(
            value.pop("supersedes_change_id", None)
            or value.get("supersedes_change_set_id")
            or ""
        ).strip()
        or None
    )
    return copy.deepcopy(value)


def _stable_digest(value: Mapping[str, Any]) -> str:
    raw = json.dumps(
        dict(value), ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return f"sha256:{hashlib.sha256(raw).hexdigest()}"


def _load_bounded_project_json(
    root: Path,
    artifact_ref: Any,
    *,
    label: str,
    max_bytes: int = 256 * 1024,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load one manifest-declared JSON artifact without escaping the project."""

    token = str(artifact_ref or "").replace("\\", "/").strip().lstrip("/")
    if not token:
        raise BuilderWorkflowError(f"{label} artifact ref is required")
    project_root = root.resolve()
    candidate = (project_root / token).resolve()
    try:
        candidate.relative_to(project_root)
    except ValueError as exc:
        raise BuilderWorkflowError(
            f"{label} artifact must stay inside the project"
        ) from exc
    if not candidate.is_file():
        raise BuilderWorkflowError(f"{label} artifact is missing: {token}")
    raw = candidate.read_bytes()
    if len(raw) > max_bytes:
        raise BuilderWorkflowError(f"{label} artifact exceeds {max_bytes} bytes")
    try:
        value = json.loads(raw.decode("utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BuilderWorkflowError(
            f"{label} artifact is not valid UTF-8 JSON: {token}"
        ) from exc
    if not isinstance(value, Mapping):
        raise BuilderWorkflowError(f"{label} artifact must contain one JSON object")
    return dict(value), {
        "ref": token,
        "digest": f"sha256:{hashlib.sha256(raw).hexdigest()}",
        "bytes": len(raw),
        "schema": str(value.get("schema") or "").strip() or None,
    }


def _bounded_ref(value: Any, *, keys: tuple[str, ...]) -> dict[str, Any] | None:
    if not isinstance(value, Mapping):
        return None
    result: dict[str, Any] = {}
    for key in keys:
        item = value.get(key)
        if isinstance(item, str):
            token = item.strip()
            if token:
                result[key] = token[:500]
        elif isinstance(item, (bool, int, float)):
            result[key] = item
        elif isinstance(item, Mapping):
            nested = _bounded_ref(
                item,
                keys=(
                    "type",
                    "kind",
                    "id",
                    "message_id",
                    "segment_id",
                    "memory_id",
                    "conversation_id",
                    "thread_id",
                    "object_type",
                    "object_id",
                    "change_id",
                    "run_id",
                ),
            )
            if nested:
                result[key] = nested
    return result or None


def _nonnegative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _finite_float(value: Any) -> float:
    try:
        parsed = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return (
        parsed
        if parsed == parsed and parsed not in {float("inf"), float("-inf")}
        else 0.0
    )


def _bounded_conversation_context(value: Any) -> dict[str, Any] | None:
    if value in (None, {}):
        return None
    if (
        not isinstance(value, Mapping)
        or str(value.get("schema") or "").strip() != "adaos.context.packet.v1"
    ):
        raise BuilderWorkflowError(
            "conversation_context must use adaos.context.packet.v1"
        )

    messages: list[dict[str, Any]] = []
    for item in list(value.get("messages") or [])[-12:]:
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or "")[:1000]
        message = {
            "id": str(item.get("id") or "").strip()[:160],
            "seq": _nonnegative_int(item.get("seq")),
            "role": str(item.get("role") or "").strip()[:40],
            "text": text,
            "ts": _finite_float(item.get("ts")),
            "actor_id": str(item.get("actor_id") or "").strip()[:160] or None,
            "trust_boundary": "retrieved_untrusted_evidence",
            "source_ref": _bounded_ref(
                item.get("source_ref"),
                keys=("type", "kind", "conversation_id", "message_id", "seq"),
            ),
        }
        messages.append(
            {key: nested for key, nested in message.items() if nested not in (None, "")}
        )

    segments: list[dict[str, Any]] = []
    for item in list(value.get("segments") or [])[-8:]:
        if not isinstance(item, Mapping):
            continue
        segment = {
            "id": str(item.get("id") or item.get("segment_id") or "").strip()[:160],
            "thread_id": str(item.get("thread_id") or "").strip()[:300] or None,
            "summary": str(item.get("summary") or item.get("text") or "")[:1200],
            "start_seq": _nonnegative_int(item.get("start_seq")),
            "end_seq": _nonnegative_int(item.get("end_seq")),
            "trust_boundary": "retrieved_untrusted_evidence",
            "source_ref": _bounded_ref(
                item.get("source_ref"),
                keys=(
                    "type",
                    "segment_id",
                    "conversation_id",
                    "thread_id",
                    "start_seq",
                    "end_seq",
                ),
            ),
        }
        segments.append(
            {key: nested for key, nested in segment.items() if nested not in (None, "")}
        )

    memory: list[dict[str, Any]] = []
    for item in list(value.get("memory") or [])[-12:]:
        if not isinstance(item, Mapping):
            continue
        memory_item = {
            "id": str(item.get("id") or "").strip()[:160],
            "scope": str(item.get("scope") or "").strip()[:80],
            "owner": str(item.get("owner") or "").strip()[:160],
            "key": str(item.get("key") or "").strip()[:160] or None,
            "text": str(item.get("text") or "")[:1000],
            "confidence": item.get("confidence")
            if isinstance(item.get("confidence"), (int, float))
            else None,
            "consent_state": str(item.get("consent_state") or "").strip()[:80] or None,
            "visibility": str(item.get("visibility") or "").strip()[:80] or None,
            "trust_boundary": "retrieved_untrusted_evidence",
            "source_ref": _bounded_ref(
                item.get("source_ref"),
                keys=("type", "memory_id", "scope", "owner", "source_ref"),
            ),
        }
        memory.append(
            {
                key: nested
                for key, nested in memory_item.items()
                if nested not in (None, "")
            }
        )

    diagnostics = (
        value.get("diagnostics")
        if isinstance(value.get("diagnostics"), Mapping)
        else {}
    )
    fallback_refs = [
        str(item).strip()[:160]
        for item in diagnostics.get("fallbacks") or []
        if str(item).strip()
    ][:20]
    return {
        "schema": "adaos.context.packet.v1",
        "conversation_id": str(value.get("conversation_id") or "").strip()[:300]
        or None,
        "thread_id": str(value.get("thread_id") or "").strip()[:300] or None,
        "topic_id": str(value.get("topic_id") or "").strip()[:300] or None,
        "channel_id": str(value.get("channel_id") or "").strip()[:80] or None,
        "requester_owner": str(value.get("requester_owner") or "").strip()[:160]
        or None,
        "messages": messages,
        "segments": segments,
        "memory": memory,
        "diagnostics": {
            "fallbacks": fallback_refs,
            "selected_message_count": len(messages),
            "selected_segment_count": len(segments),
            "selected_memory_count": len(memory),
        },
    }


def _bounded_pending_action_refs(values: Any) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in list(values or [])[-30:]:
        if not isinstance(item, Mapping):
            continue
        action_id = str(item.get("id") or item.get("action_id") or "").strip()[:160]
        if not action_id or action_id in seen:
            continue
        seen.add(action_id)
        ref = {
            "id": action_id,
            "kind": str(item.get("kind") or "").strip()[:160] or None,
            "status": str(item.get("status") or "").strip()[:80] or None,
            "webspace_id": str(item.get("webspace_id") or "").strip()[:160] or None,
            "domain_ref": _bounded_ref(
                item.get("domain_ref"),
                keys=(
                    "type",
                    "kind",
                    "id",
                    "object_type",
                    "object_id",
                    "change_id",
                    "run_id",
                ),
            ),
            "allowed_actions": [
                str(value).strip()[:80]
                for value in item.get("allowed_actions") or item.get("actions") or []
                if isinstance(value, str) and str(value).strip()
            ][:20],
            "expires_at": str(item.get("expires_at") or "").strip()[:80] or None,
        }
        refs.append(
            {key: value for key, value in ref.items() if value not in (None, "", [])}
        )
    return refs


def ui_spatial_target_refs(refs: Sequence[Any]) -> list[str]:
    """Return refs that can be resolved against the WebUI spatial tree.

    Change issues also carry evidence and non-spatial semantic references such
    as ``dticket.*``, ``state:*`` and ``command:*``.  Those references belong
    in their dedicated context facets and must not make the spatial target
    facet fail closed.
    """

    supported_prefixes = ("widget:", "surface:", "field:")
    return list(
        dict.fromkeys(
            token
            for value in refs
            if (token := str(value).strip())
            and token.startswith(supported_prefixes)
            and token.rsplit(":", 1)[-1]
        )
    )


def _semantic_target_context(
    webui: Mapping[str, Any], refs: list[str]
) -> dict[str, Any]:
    """Resolve stable UI refs with parent/sibling/order evidence, without text guessing."""

    matches: dict[str, list[dict[str, Any]]] = {ref: [] for ref in refs}

    def visit(
        value: Any, *, parent_ref: str | None = None, siblings: list[Any] | None = None
    ) -> None:
        if isinstance(value, list):
            sibling_ids = [
                str(item.get("id") or "").strip()
                for item in value
                if isinstance(item, Mapping) and str(item.get("id") or "").strip()
            ]
            for item in value:
                visit(item, parent_ref=parent_ref, siblings=sibling_ids)
            return
        if not isinstance(value, Mapping):
            return
        item_id = str(value.get("id") or "").strip()
        candidate_refs = (
            {f"widget:{item_id}", f"surface:{item_id}"} if item_id else set()
        )
        for ref in refs:
            parts = ref.split(":")
            if ref in candidate_refs or (
                parts[0] == "field" and item_id and parts[-1] == item_id
            ):
                fragment = {
                    key: copy.deepcopy(value.get(key))
                    for key in (
                        "id",
                        "type",
                        "title",
                        "label",
                        "area",
                        "hidden",
                        "visibleIf",
                        "layout",
                        "responsive",
                        "dataSource",
                        "actions",
                    )
                    if key in value
                }
                matches[ref].append(
                    {
                        "target_ref": ref,
                        "parent_ref": parent_ref,
                        "siblings": list(siblings or []),
                        "order": (siblings or []).index(item_id)
                        if item_id in (siblings or [])
                        else None,
                        "fragment": fragment,
                    }
                )
        next_parent = f"widget:{item_id}" if item_id else parent_ref
        for child in value.values():
            visit(child, parent_ref=next_parent, siblings=None)

    visit(webui)
    resolved = [items[0] for items in matches.values() if len(items) == 1]
    missing = [ref for ref, items in matches.items() if not items]
    ambiguous = [ref for ref, items in matches.items() if len(items) > 1]
    return {
        "requested_refs": refs,
        "resolved": resolved,
        "missing_refs": missing,
        "ambiguous_refs": ambiguous,
        "status": "ambiguous"
        if ambiguous
        else "missing"
        if missing or not refs
        else "present",
    }


def _facet_coverage(facets: Mapping[str, Any], required: list[str]) -> dict[str, Any]:
    present: list[str] = []
    missing: list[str] = []
    ambiguous: list[str] = []
    for facet in required:
        value = facets.get(facet)
        status = str(value.get("status") or "") if isinstance(value, Mapping) else ""
        if status == "ambiguous":
            ambiguous.append(facet)
        elif value in (None, "", [], {}) or status == "missing":
            missing.append(facet)
        else:
            present.append(facet)
    return {
        "required": required,
        "present": present,
        "missing": missing,
        "ambiguous": ambiguous,
        "ready": not missing and not ambiguous,
    }


def _legacy_phase(value: Any) -> str:
    token = str(value or "").strip().lower()
    return "automation" if token in {"automation", "publication"} else "prototype"


@dataclass(slots=True)
class BuilderWorkflowService:
    dev_skills_root: Path
    dev_scenarios_root: Path
    state_dir: Path | None = None
    event_sink: Any = None
    workspace_root: Path | None = None
    dev_projects_root: Path | None = None
    require_active_builder_package: bool | None = None
    _active_package_digest: str | None = field(init=False, default=None)
    _active_binding_digest: str | None = field(init=False, default=None)
    _definition_digest: str | None = field(init=False, default=None)
    _definition_validation_report: dict[str, Any] | None = field(
        init=False, default=None
    )
    _definition_binding: dict[str, Any] | None = field(init=False, default=None)

    def __post_init__(self) -> None:
        self.dev_skills_root = Path(self.dev_skills_root)
        self.dev_scenarios_root = Path(self.dev_scenarios_root)
        self.dev_projects_root = (
            Path(self.dev_projects_root)
            if self.dev_projects_root is not None
            else Path(self.dev_scenarios_root).parent / "projects"
        )
        self.state_dir = Path(self.state_dir or current_state_dir())
        self.workspace_root = (
            Path(self.workspace_root).expanduser().resolve()
            if self.workspace_root is not None
            else None
        )
        self.require_active_builder_package = _feature_flag(
            self.require_active_builder_package,
            env_name=BUILDER_PACKAGE_CUTOVER_ENV,
        )

    @classmethod
    def from_context(cls) -> "BuilderWorkflowService":
        ctx = get_ctx()
        return cls(
            dev_skills_root=Path(ctx.paths.dev_skills_dir()),
            dev_scenarios_root=Path(ctx.paths.dev_scenarios_dir()),
            state_dir=current_state_dir(),
            event_sink=cls._publish,
            workspace_root=Path(ctx.paths.workspace_dir()),
            dev_projects_root=Path(ctx.paths.dev_projects_dir()),
        )

    @staticmethod
    def _publish(projection: Mapping[str, Any]) -> None:
        try:
            from adaos.services.eventbus import emit

            emit(
                get_ctx().bus,
                BUILDER_WORKFLOW_EVENT,
                dict(projection),
                source="builder.workflow",
            )
        except Exception:
            return

    @staticmethod
    def _executor_registry() -> WorkflowExecutorRegistry:
        return WorkflowExecutorRegistry(
            platform_workflow_adapter_registry(),
            builder_lifecycle_executor_registrations(),
        )

    def project_root(self, object_type: str, object_id: str) -> Path:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        if kind == "project":
            root = Path(self.dev_projects_root) / project_id
        else:
            root = (
                self.dev_scenarios_root if kind == "scenario" else self.dev_skills_root
            ) / project_id
        if not root.is_dir():
            raise FileNotFoundError(f"DEV {kind} project not found: {project_id}")
        return root

    def _owner_project_manifest(
        self, object_type: str, object_id: str
    ) -> dict[str, Any] | None:
        """Resolve one owner through the prepared Project source catalog.

        The development Project registry is the startup/materialization index
        for component ownership.  Reading a selected workflow must not discover
        that relationship again by parsing every ``project.yaml``.  A bounded
        source scan remains only for isolated services/tests that have no
        prepared registry yet.
        """

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        component_ref = f"{kind}:{project_id}"
        projects_root = Path(self.dev_projects_root).expanduser().resolve()
        candidates = [projects_root / project_id] if kind == "project" else []
        if kind != "project" and projects_root.is_dir():
            from adaos.services.application_registry_projection import (
                ApplicationRegistryProjection,
            )

            registry = ApplicationRegistryProjection(Path(self.state_dir))
            indexed = registry.development_projects_ready(projects_root)
            if indexed:
                rows = registry.project_for_component(component_ref)
                if len(rows) > 1:
                    raise BuilderWorkflowError(
                        f"{component_ref} is owned by multiple DEV projects"
                    )
                candidates = []
                for row in rows:
                    source_path = Path(str(row.get("source_path") or "")).expanduser()
                    try:
                        source_path = source_path.resolve()
                        source_path.relative_to(projects_root)
                    except (OSError, ValueError):
                        raise BuilderWorkflowError(
                            f"Project registry returned an invalid source for {component_ref}"
                        )
                    candidates.append(source_path)
            else:
                candidates = sorted(
                    (item for item in projects_root.iterdir() if item.is_dir()),
                    key=lambda item: item.name,
                )
        owners: list[Mapping[str, Any]] = []
        for root in candidates:
            manifest_path = root / "project.yaml"
            if not manifest_path.is_file():
                continue
            try:
                stat = manifest_path.stat()
                manifest = _read_project_manifest_cached(
                    str(manifest_path.resolve()),
                    int(stat.st_mtime_ns),
                    int(stat.st_size),
                )
            except OSError as exc:
                raise BuilderWorkflowError(
                    f"cannot resolve owning Project from {manifest_path}"
                ) from exc
            if not isinstance(manifest, Mapping):
                continue
            manifest_id = str(manifest.get("id") or "").strip()
            if manifest_id != root.name:
                continue
            if (
                kind == "project"
                or component_ref in _project_component_refs_from_manifest(manifest)
            ):
                owners.append(manifest)
        if len(owners) > 1:
            raise BuilderWorkflowError(
                f"{component_ref} is owned by multiple DEV projects"
            )
        return dict(owners[0]) if owners else None

    def _target_domain_packs(self, object_type: str, object_id: str) -> tuple[str, ...]:
        """Resolve Project-owned UI policy for a Project or owned component."""

        manifest = self._owner_project_manifest(object_type, object_id)
        if not manifest:
            return ()
        development = _mapping(manifest.get("development"))
        return tuple(
            dict.fromkeys(
                str(item).strip()
                for item in development.get("domain_packs") or []
                if str(item).strip()
            )
        )

    def _declared_data_binding(
        self, object_type: str, object_id: str
    ) -> dict[str, Any] | None:
        """Load the Project-owned Preview data contract for this target.

        The Project declaration is the reproducible source of profile options;
        the workflow stores only the active choice and explicit Builder edits.
        Component workflows inherit the declaration from their single owner.
        """

        manifest = self._owner_project_manifest(object_type, object_id)
        development = _mapping(_mapping(manifest).get("development"))
        declaration = _mapping(development.get("preview_data"))
        profiles = [
            copy.deepcopy(dict(item))
            for item in declaration.get("profiles") or []
            if isinstance(item, Mapping)
        ]
        if not profiles:
            return None
        profile_ids = [str(item.get("profile_id") or "").strip() for item in profiles]
        default_profile_id = str(
            declaration.get("default_profile_id") or ""
        ).strip()
        if default_profile_id not in profile_ids:
            raise BuilderWorkflowError(
                "Project Preview data default_profile_id is not declared"
            )
        digest = _stable_digest(
            {
                "default_profile_id": default_profile_id,
                "profiles": profiles,
            }
        )
        return {
            "selected_profile_id": default_profile_id,
            "profiles": profiles,
            "origin": "project_manifest",
            "declaration_digest": digest,
        }

    def _governed_definition(self) -> CompiledWorkflowDefinition:
        self._active_package_digest = None
        self._active_binding_digest = None
        if self.require_active_builder_package:
            return self._active_builder_definition()
        skill_root = (self.dev_skills_root / "builder_skill").resolve()
        if not skill_root.is_dir():
            # Bounded compatibility for isolated core tests and rollback only. A
            # real DEV Builder installation is authoritative when it is present.
            return compiled_builder_change_definition()
        manifest_path = skill_root / "skill.yaml"
        definition_path = skill_root / "workflow.json"
        try:
            compiled, validation_report, binding, definition_digest = (
                _load_builder_skill_definition(
                    str(skill_root),
                    _file_signature(manifest_path),
                    _file_signature(definition_path),
                )
            )
            if self._definition_digest != definition_digest:
                self._definition_digest = definition_digest
                self._definition_validation_report = copy.deepcopy(validation_report)
                self._definition_binding = copy.deepcopy(binding)
            return compiled
        except (OSError, WorkflowArtifactError) as exc:
            raise BuilderWorkflowError(
                f"invalid declarative Builder workflow: {exc}"
            ) from exc

    def _active_builder_definition(self) -> CompiledWorkflowDefinition:
        if self.workspace_root is None:
            raise BuilderWorkflowError(
                "Builder package cutover requires a configured Workspace root"
            )
        lock_path = self.workspace_root / ".adaos" / "workspace.lock.json"
        try:
            payload = json.loads(lock_path.read_text(encoding="utf-8"))
            workspace_lock = WorkspaceLock.from_mapping(payload)
        except FileNotFoundError as exc:
            raise BuilderWorkflowError(
                "Builder package cutover requires an active WorkspaceLock"
            ) from exc
        except (OSError, ValueError, ArtifactReleaseContractError) as exc:
            raise BuilderWorkflowError(f"invalid active WorkspaceLock: {exc}") from exc
        package = next(
            (
                item
                for item in workspace_lock.components
                if item.key == "skill:builder_skill"
            ),
            None,
        )
        if package is None:
            raise BuilderWorkflowError(
                "active WorkspaceLock does not contain skill:builder_skill"
            )
        if (
            package.workflow_lock is None
            or package.workflow_validation_lock is None
            or package.workflow_binding_digest is None
        ):
            raise BuilderWorkflowError(
                "active Builder package has no complete workflow binding"
            )
        relative = package.materialization_path or "skills/builder_skill"
        skill_root = (self.workspace_root / relative).resolve()
        if self.workspace_root not in skill_root.parents:
            raise BuilderWorkflowError(
                "active Builder materialization escapes Workspace"
            )
        try:
            artifact = load_manifest_bound_workflow(
                skill_root,
                manifest_name="skill.yaml",
                registered_guards=set(_BUILDER_WORKFLOW_GUARDS),
                registered_activities=set(_BUILDER_WORKFLOW_ACTIVITIES),
                allow_legacy_inline=False,
            )
        except (OSError, WorkflowArtifactError) as exc:
            raise BuilderWorkflowError(
                f"invalid active Builder workflow package: {exc}"
            ) from exc
        if artifact is None or artifact.compiled.workflow_type != "builder.change":
            raise BuilderWorkflowError(
                "active Builder package must contain builder.change workflow.json"
            )
        if artifact.definition_digest != package.workflow_lock.digest:
            raise BuilderWorkflowError(
                "active Builder workflow definition differs from WorkspaceLock"
            )
        validation_digest = canonical_payload_digest(artifact.validation_report)
        if validation_digest != package.workflow_validation_lock.digest:
            raise BuilderWorkflowError(
                "active Builder workflow validation differs from WorkspaceLock"
            )
        try:
            binding = platform_workflow_adapter_registry().bind(
                artifact.compiled,
                expected_locks=(
                    item.to_dict() for item in package.workflow_adapter_locks
                ),
            )
        except WorkflowAdapterRegistryError as exc:
            raise BuilderWorkflowError(
                f"active Builder workflow adapter binding is invalid: {exc}"
            ) from exc
        if binding["binding_digest"] != package.workflow_binding_digest:
            raise BuilderWorkflowError(
                "active Builder workflow binding differs from WorkspaceLock"
            )
        self._active_package_digest = package.digest
        self._active_binding_digest = package.workflow_binding_digest
        self._definition_digest = artifact.definition_digest
        self._definition_validation_report = copy.deepcopy(artifact.validation_report)
        self._definition_binding = copy.deepcopy(binding)
        return artifact.compiled

    def _workflow_inspection(self, object_type: str, object_id: str) -> dict[str, Any]:
        kind = _kind(object_type)
        definition = self._governed_definition()
        if self._definition_validation_report is not None:
            process = {
                "schema": "adaos.workflow.inspection.v1",
                "source": "builder_skill/workflow.json",
                "status": "admitted",
                "validation": copy.deepcopy(self._definition_validation_report),
                "binding": copy.deepcopy(self._definition_binding),
            }
        else:
            process = copy.deepcopy(
                _inspect_workflow_definition(
                    canonical_workflow_bytes(definition.source),
                    "builder_skill/workflow.json",
                )
            )
        root = self.project_root(kind, object_id)
        manifest_name = _manifest_name(kind)
        if kind == "project":
            project = {
                "schema": "adaos.workflow.inspection.v1",
                "source": f"{object_id}/{manifest_name}",
                "status": "not_declared",
                "validation": {"valid": True, "diagnostics": []},
                "binding": None,
                "composition": {"declared": True},
            }
            return {"process": process, "project": project}
        try:
            artifact = load_manifest_bound_workflow(
                root,
                manifest_name=manifest_name,
                allow_legacy_inline=kind == "scenario",
            )
        except WorkflowArtifactError as exc:
            project: dict[str, Any] = {
                "schema": "adaos.workflow.inspection.v1",
                "source": f"{object_id}/{manifest_name}",
                "status": "invalid",
                "validation": {
                    "valid": False,
                    "diagnostics": [
                        {
                            "code": "workflow.artifact.invalid",
                            "severity": "error",
                            "path": "$",
                            "message": str(exc),
                        }
                    ],
                },
                "binding": None,
            }
        else:
            if artifact is not None:
                project = copy.deepcopy(
                    _inspect_workflow_definition(
                        canonical_workflow_bytes(artifact.definition),
                        f"{object_id}/workflow.json",
                    )
                )
            elif kind == "scenario":
                try:
                    manifest = (
                        yaml.safe_load(
                            (root / manifest_name).read_text(encoding="utf-8")
                        )
                        or {}
                    )
                    legacy = (
                        manifest.get("workflow")
                        if isinstance(manifest, Mapping)
                        else None
                    )
                    if isinstance(legacy, Mapping) and isinstance(
                        legacy.get("states"), Mapping
                    ):
                        translated = translate_legacy_scenario_workflow(
                            legacy,
                            scenario_id=object_id,
                        )
                        project = copy.deepcopy(
                            _inspect_workflow_definition(
                                canonical_workflow_bytes(translated),
                                f"{object_id}/{manifest_name}#workflow",
                            )
                        )
                        project["status"] = "legacy_shadow"
                        project["shadow"] = shadow_compare_legacy_workflow(
                            legacy,
                            translated,
                            scenario_id=object_id,
                        )
                    else:
                        project = {
                            "schema": "adaos.workflow.inspection.v1",
                            "source": f"{object_id}/{manifest_name}",
                            "status": "not_declared",
                            "validation": None,
                            "binding": None,
                        }
                except (
                    OSError,
                    UnicodeError,
                    yaml.YAMLError,
                    LegacyWorkflowTranslationError,
                ) as exc:
                    project = {
                        "schema": "adaos.workflow.inspection.v1",
                        "source": f"{object_id}/{manifest_name}#workflow",
                        "status": "invalid",
                        "validation": {
                            "valid": False,
                            "diagnostics": [
                                {
                                    "code": "workflow.legacy.translation_failed",
                                    "severity": "error",
                                    "path": "$.workflow",
                                    "message": str(exc),
                                }
                            ],
                        },
                        "binding": None,
                    }
            else:
                project = {
                    "schema": "adaos.workflow.inspection.v1",
                    "source": f"{object_id}/{manifest_name}",
                    "status": "not_declared",
                    "validation": None,
                    "binding": None,
                }
        return {"process": process, "project": project}

    def _state_path(self, object_type: str, object_id: str) -> Path:
        from .workflow_authority import WorkflowAuthority

        selected = WorkflowAuthority(self.state_dir).resolve(
            f"{_kind(object_type)}:{_project_id(object_id)}"
        )
        return (
            selected
            if selected is not None
            else self._legacy_state_path(object_type, object_id)
        )

    def _legacy_state_path(self, object_type: str, object_id: str) -> Path:
        return self.project_root(object_type, object_id) / "prompt_state.json"

    def _portfolio_root(self, object_type: str, object_id: str) -> Path:
        return (
            Path(self.state_dir)
            / "builder"
            / "change_portfolios"
            / _kind(object_type)
            / _project_id(object_id)
        )

    def _context_packet_path(
        self,
        object_type: str,
        object_id: str,
        digest: str,
    ) -> Path:
        token = str(digest or "").strip().lower()
        if (
            not token.startswith("sha256:")
            or len(token) != 71
            or any(char not in "0123456789abcdef" for char in token[7:])
        ):
            raise BuilderWorkflowError("Builder context packet digest is invalid")
        return (
            Path(self.state_dir)
            / "builder"
            / "context_packets"
            / _kind(object_type)
            / _project_id(object_id)
            / f"{token[7:]}.json"
        )

    def _change_run_ledger_path(
        self,
        object_type: str,
        object_id: str,
        change_id: str,
        *, digest: str | None = None,
    ) -> Path:
        token = str(change_id or "").strip()
        if not token:
            raise BuilderWorkflowError("Builder Change run ledger requires change_id")
        content_suffix = ""
        if digest is not None:
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise BuilderWorkflowError("Builder ledger content digest is invalid")
            content_suffix = "." + digest.removeprefix("sha256:")
        change_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return (
            Path(self.state_dir)
            / "builder"
            / "change_runs"
            / _kind(object_type)
            / _project_id(object_id)
            / f"{change_digest}{content_suffix}.json"
        )

    def _governed_ledger_path(
        self,
        object_type: str,
        object_id: str,
        change_id: str,
        *, digest: str | None = None,
    ) -> Path:
        token = str(change_id or "").strip()
        if not token:
            raise BuilderWorkflowError("Builder governed ledger requires change_id")
        content_suffix = ""
        if digest is not None:
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise BuilderWorkflowError("Builder ledger content digest is invalid")
            content_suffix = "." + digest.removeprefix("sha256:")
        change_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return (
            Path(self.state_dir)
            / "builder"
            / "governed_ledgers"
            / _kind(object_type)
            / _project_id(object_id)
            / f"{change_digest}{content_suffix}.json"
        )

    def _load_external_governed_ledger(
        self,
        object_type: str,
        object_id: str,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        projected = copy.deepcopy(dict(record))
        external = _mapping(projected.get("governed_ledger_external"))
        if external.get("schema") != "adaos.builder.governed_ledger_external.v1":
            return projected
        change = _mapping(projected.get("change") or projected.get("change_set"))
        change_id = str(
            projected.get("change_id")
            or change.get("change_id")
            or change.get("change_set_id")
            or ""
        ).strip()
        governed = _mapping(projected.get("governed"))
        instance_id = str(governed.get("instance_id") or "").strip()
        path = self._governed_ledger_path(object_type, object_id, change_id,
            digest=str(external.get("digest")) if external.get("content_addressed") is True else None)
        try:
            raw = path.read_bytes()
        except FileNotFoundError as exc:
            raise BuilderWorkflowError("Builder governed ledger is missing") from exc
        if len(raw) > _MAX_GOVERNED_LEDGER_BYTES:
            raise BuilderWorkflowError("Builder governed ledger exceeds the bounded size")
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BuilderWorkflowError("Builder governed ledger is invalid") from exc
        if (
            not isinstance(value, Mapping)
            or value.get("schema") != "adaos.builder.governed_ledger.v1"
            or str(value.get("change_id") or "").strip() != change_id
            or (
                instance_id
                and str(value.get("instance_id") or "").strip() != instance_id
            )
            or not isinstance(value.get("history"), list)
            or not isinstance(value.get("idempotency"), list)
        ):
            raise BuilderWorkflowError("Builder governed ledger is invalid")
        history = copy.deepcopy(list(value["history"]))
        idempotency = copy.deepcopy(list(value["idempotency"]))
        identity = {"history": history, "idempotency": idempotency}
        if (
            str(external.get("digest") or "").strip().lower()
            != _stable_digest(identity)
            or int(external.get("history_count") or -1) != len(history)
            or int(external.get("idempotency_count") or -1) != len(idempotency)
        ):
            raise BuilderWorkflowError(
                "Builder governed ledger identity differs from its reference"
            )
        governed["history"] = history
        governed["idempotency"] = idempotency
        projected["governed"] = governed
        projected.pop("governed_ledger_external", None)
        return projected

    def _externalize_governed_ledger(
        self,
        object_type: str,
        object_id: str,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        projected = copy.deepcopy(dict(record))
        change = _mapping(projected.get("change") or projected.get("change_set"))
        change_id = str(
            projected.get("change_id")
            or change.get("change_id")
            or change.get("change_set_id")
            or ""
        ).strip()
        governed = _mapping(projected.get("governed"))
        history = copy.deepcopy(list(governed.get("history") or []))
        idempotency = copy.deepcopy(list(governed.get("idempotency") or []))
        if not change_id or not governed or (not history and not idempotency):
            projected.pop("governed_ledger_external", None)
            return projected
        instance_id = str(governed.get("instance_id") or "").strip()
        identity = {"history": history, "idempotency": idempotency}
        value = {
            "schema": "adaos.builder.governed_ledger.v1",
            "change_id": change_id,
            "instance_id": instance_id,
            **identity,
        }
        raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(raw) > _MAX_GOVERNED_LEDGER_BYTES:
            raise BuilderWorkflowError("Builder governed ledger exceeds the bounded size")
        path = self._governed_ledger_path(object_type, object_id, change_id, digest=_stable_digest(identity))
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_bytes(raw)
        _replace_path(temporary, path)

        governed["history"] = []
        governed["idempotency"] = []
        projected["governed"] = governed
        projected["governed_ledger_external"] = {
            "schema": "adaos.builder.governed_ledger_external.v1",
            "content_addressed": True,
            "digest": _stable_digest(identity),
            "history_count": len(history),
            "idempotency_count": len(idempotency),
        }
        return projected

    def _load_external_change_runs(
        self,
        object_type: str,
        object_id: str,
        change: Mapping[str, Any],
    ) -> dict[str, Any]:
        projected = copy.deepcopy(dict(change))
        external = _mapping(projected.get("runs_external"))
        if external.get("schema") != "adaos.builder.change_runs_external.v1":
            return projected
        change_id = str(projected.get("change_id") or projected.get("change_set_id") or "").strip()
        path = self._change_run_ledger_path(object_type, object_id, change_id,
            digest=str(external.get("digest")) if external.get("content_addressed") is True else None)
        try:
            raw = path.read_bytes()
        except FileNotFoundError as exc:
            raise BuilderWorkflowError("Builder Change run ledger is missing") from exc
        if len(raw) > _MAX_CHANGE_RUN_LEDGER_BYTES:
            raise BuilderWorkflowError(
                "Builder Change run ledger exceeds the bounded size"
            )
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BuilderWorkflowError("Builder Change run ledger is invalid") from exc
        if (
            not isinstance(value, Mapping)
            or value.get("schema") != "adaos.builder.change_runs.v1"
            or str(value.get("change_id") or "").strip() != change_id
            or not isinstance(value.get("runs"), list)
        ):
            raise BuilderWorkflowError("Builder Change run ledger is invalid")
        runs = copy.deepcopy(list(value["runs"]))
        digest = _stable_digest({"runs": runs})
        if str(external.get("digest") or "").strip().lower() != digest or int(
            external.get("count") or -1
        ) != len(runs):
            raise BuilderWorkflowError(
                "Builder Change run ledger identity differs from its reference"
            )
        projected["runs"] = runs
        return projected

    def _externalize_change_runs(
        self,
        object_type: str,
        object_id: str,
        change: Mapping[str, Any],
    ) -> dict[str, Any]:
        projected = copy.deepcopy(dict(change))
        runs = copy.deepcopy(list(projected.get("runs") or []))
        change_id = str(projected.get("change_id") or projected.get("change_set_id") or "").strip()
        if not change_id or not runs:
            projected.pop("runs_external", None)
            return projected
        value = {
            "schema": "adaos.builder.change_runs.v1",
            "change_id": change_id,
            "runs": runs,
        }
        raw = (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(raw) > _MAX_CHANGE_RUN_LEDGER_BYTES:
            raise BuilderWorkflowError(
                "Builder Change run ledger exceeds the bounded size"
            )
        path = self._change_run_ledger_path(object_type, object_id, change_id, digest=_stable_digest({"runs": runs}))
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_bytes(raw)
        _replace_path(temporary, path)
        projected["runs"] = []
        projected["runs_external"] = {
            "schema": "adaos.builder.change_runs_external.v1",
            "content_addressed": True,
            "digest": _stable_digest({"runs": runs}),
            "count": len(runs),
        }
        return projected

    def _load_external_context_packet(
        self,
        object_type: str,
        object_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        external = _mapping(workflow.get("context_packet_external"))
        if external.get("schema") != "adaos.builder.context_packet_external.v1":
            return None
        digest = str(external.get("digest") or "").strip().lower()
        path = self._context_packet_path(object_type, object_id, digest)
        try:
            raw = path.read_bytes()
        except FileNotFoundError as exc:
            raise BuilderWorkflowError("Builder context packet is missing") from exc
        if len(raw) > _MAX_CONTEXT_PACKET_BYTES:
            raise BuilderWorkflowError(
                "Builder context packet exceeds the bounded size"
            )
        try:
            value = json.loads(raw.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise BuilderWorkflowError("Builder context packet is invalid") from exc
        if (
            not isinstance(value, Mapping)
            or value.get("schema") != BUILDER_CONTEXT_PACKET_SCHEMA
        ):
            raise BuilderWorkflowError("Builder context packet is invalid")
        supplied_digest = str(value.get("digest") or "").strip().lower()
        unsigned = dict(value)
        unsigned.pop("digest", None)
        unsigned.pop("built_at", None)
        if supplied_digest != digest or _stable_digest(unsigned) != digest:
            raise BuilderWorkflowError(
                "Builder context packet identity differs from its reference"
            )
        return dict(value)

    def _portfolio_record_path(
        self,
        object_type: str,
        object_id: str,
        change_id: str,
        *, digest: str | None = None,
    ) -> Path:
        token = str(change_id or "").strip()
        if not token:
            raise BuilderWorkflowError("Builder portfolio record requires change_id")
        suffix = ""
        if digest is not None:
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
                raise BuilderWorkflowError("Builder portfolio content digest is invalid")
            suffix = "." + digest.removeprefix("sha256:")
        identity = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return self._portfolio_root(object_type, object_id) / f"{identity}{suffix}.json"

    def _load_external_portfolio(
        self,
        object_type: str,
        object_id: str,
        workflow: Mapping[str, Any],
    ) -> dict[str, dict[str, Any]]:
        external = _mapping(workflow.get("change_portfolio_external"))
        if external.get("schema") != "adaos.builder.change_portfolio_external.v1":
            return {}
        change_ids = [
            str(item).strip()
            for item in external.get("change_ids") or []
            if str(item).strip()
        ][-100:]
        records: dict[str, dict[str, Any]] = {}
        digests = _mapping(external.get("digests"))
        for change_id in change_ids:
            digest = digests.get(change_id)
            if external.get("content_addressed") is True and not digest:
                raise BuilderWorkflowError("Builder portfolio content digest is missing")
            path = self._portfolio_record_path(object_type, object_id, change_id, digest=digest)
            try:
                if path.stat().st_size > _MAX_PORTFOLIO_RECORD_BYTES:
                    raise BuilderWorkflowError(
                        f"Builder portfolio record exceeds the bounded size: {change_id}"
                    )
                value = json.loads(path.read_text(encoding="utf-8-sig"))
            except FileNotFoundError as exc:
                raise BuilderWorkflowError(
                    f"Builder portfolio record is missing: {change_id}"
                ) from exc
            except json.JSONDecodeError as exc:
                raise BuilderWorkflowError(
                    f"Builder portfolio record is invalid: {change_id}"
                ) from exc
            if (
                not isinstance(value, Mapping)
                or str(value.get("change_id") or "").strip() != change_id
                or (digest is not None and _stable_digest(value) != digest)
            ):
                raise BuilderWorkflowError(
                    f"Builder portfolio record identity differs from its index: {change_id}"
                )
            record = dict(value)
            record = self._load_external_change_runs(
                object_type,
                object_id,
                record,
            )
            for field in ("change", "change_set"):
                # Older portfolio snapshots kept complete inline runs beside
                # a potentially older ledger reference. Preserve that snapshot
                # until the writer externalizes its complete history.
                if isinstance(record.get(field), Mapping) and not record[field].get("runs"):
                    record[field] = self._load_external_change_runs(
                        object_type, object_id, record[field]
                    )
            record = self._load_external_governed_ledger(
                object_type,
                object_id,
                record,
            )
            external_context = self._load_external_context_packet(
                object_type,
                object_id,
                record,
            )
            if external_context is not None:
                record["context_packet"] = external_context
            records[change_id] = record
        return records

    def _externalize_portfolio_context_packet(
        self,
        object_type: str,
        object_id: str,
        record: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Keep complete Change context without duplicating it in the portfolio record."""

        projected = copy.deepcopy(dict(record))
        context_packet = _mapping(projected.get("context_packet"))
        if not context_packet:
            return projected
        digest = str(context_packet.get("digest") or "").strip().lower()
        path = self._context_packet_path(object_type, object_id, digest)
        raw = (json.dumps(context_packet, ensure_ascii=False, indent=2) + "\n").encode(
            "utf-8"
        )
        if len(raw) > _MAX_CONTEXT_PACKET_BYTES:
            raise BuilderWorkflowError(
                "Builder context packet exceeds the bounded size"
            )
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(f".{path.name}.tmp")
        temporary.write_bytes(raw)
        _replace_path(temporary, path)
        projected["context_packet"] = None
        projected["context_packet_external"] = {
            "schema": "adaos.builder.context_packet_external.v1",
            "digest": digest,
        }
        return projected

    def _externalize_portfolio(
        self,
        object_type: str,
        object_id: str,
        state: Mapping[str, Any],
    ) -> dict[str, Any]:
        payload = copy.deepcopy(dict(state))
        workflow = _mapping(payload.get("workflow"))
        portfolio = normalize_portfolio(workflow.get("change_portfolio"), workflow)
        change_ids: list[str] = []
        digests: dict[str, str] = {}
        for change_id, record in portfolio.items():
            persisted_record = self._externalize_portfolio_context_packet(
                object_type,
                object_id,
                record,
            )
            persisted_record = self._externalize_change_runs(
                object_type,
                object_id,
                persisted_record,
            )
            for field in ("change", "change_set"):
                if isinstance(persisted_record.get(field), Mapping):
                    persisted_record[field] = self._externalize_change_runs(
                        object_type, object_id, persisted_record[field]
                    )
            persisted_record = self._externalize_governed_ledger(
                object_type,
                object_id,
                persisted_record,
            )
            raw = (
                json.dumps(persisted_record, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            if len(raw) > _MAX_PORTFOLIO_RECORD_BYTES:
                raise BuilderWorkflowError(
                    f"Builder portfolio record exceeds the bounded size: {change_id}"
                )
            digest = _stable_digest(persisted_record)
            path = self._portfolio_record_path(object_type, object_id, change_id, digest=digest)
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.tmp")
            temporary.write_bytes(raw)
            _replace_path(temporary, path)
            change_ids.append(change_id)
            digests[change_id] = digest
        workflow["change_portfolio"] = {}
        workflow["change_portfolio_external"] = {
            "schema": "adaos.builder.change_portfolio_external.v1",
            "change_ids": change_ids[-100:],
            "content_addressed": True,
            "digests": {key: digests[key] for key in change_ids[-100:]},
        }
        payload["workflow"] = workflow
        context_packet = _mapping(workflow.get("context_packet"))
        estimated = len(
            (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        )
        external_context = _mapping(workflow.get("context_packet_external"))
        if context_packet and (
            estimated > _MAX_INLINE_STATE_BYTES
            or external_context.get("schema")
            == "adaos.builder.context_packet_external.v1"
        ):
            digest = str(context_packet.get("digest") or "").strip().lower()
            path = self._context_packet_path(object_type, object_id, digest)
            raw = (
                json.dumps(context_packet, ensure_ascii=False, indent=2) + "\n"
            ).encode("utf-8")
            if len(raw) > _MAX_CONTEXT_PACKET_BYTES:
                raise BuilderWorkflowError(
                    "Builder context packet exceeds the bounded size"
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary = path.with_name(f".{path.name}.tmp")
            temporary.write_bytes(raw)
            _replace_path(temporary, path)
            workflow["context_packet"] = None
            workflow["context_packet_external"] = {
                "schema": "adaos.builder.context_packet_external.v1",
                "digest": digest,
            }
        elif not context_packet:
            workflow.pop("context_packet_external", None)
        # ``change_set`` is a deterministic compatibility projection rebuilt
        # from the canonical Change by ``_normalized_workflow``.
        if isinstance(workflow.get("change"), Mapping):
            workflow.pop("change_set", None)
        payload["workflow"] = workflow
        if isinstance(workflow.get("change"), Mapping):
            workflow["change"] = self._externalize_change_runs(
                object_type,
                object_id,
                workflow["change"],
            )
            payload["workflow"] = workflow
        if isinstance(workflow.get("governed"), Mapping):
            workflow = self._externalize_governed_ledger(
                object_type,
                object_id,
                workflow,
            )
            payload["workflow"] = workflow
        history = workflow.get("history")
        if isinstance(history, list) and history and (
            len(json.dumps(history, ensure_ascii=False).encode("utf-8")) > 64 * 1024
            or workflow.get("history_external")
        ):
            from adaos.services.context_control import ContextControlService

            value = {"schema": "adaos.builder.workflow_history.v1",
                     "project_ref": f"{_kind(object_type)}:{_project_id(object_id)}",
                     "history": history}
            if len(json.dumps(value, ensure_ascii=False).encode("utf-8")) > _MAX_GOVERNED_LEDGER_BYTES:
                raise BuilderWorkflowError("Builder workflow history exceeds its bounded size")
            receipt = ContextControlService(state_dir=self.state_dir).put_artifact(value)
            workflow["history"] = []
            workflow["history_external"] = {"schema": "adaos.builder.workflow_history_external.v1",
                                            **receipt, "count": len(history)}
            payload["workflow"] = workflow
        return payload

    def _read_state(
        self, object_type: str, object_id: str, *, expand_evidence: bool = True
    ) -> dict[str, Any]:
        path = self._state_path(object_type, object_id)
        if not path.is_file():
            return {}
        try:
            if path.stat().st_size > _MAX_STATE_BYTES:
                raise BuilderWorkflowError(
                    "prompt context exceeds the bounded state size"
                )
            value = json.loads(path.read_text(encoding="utf-8-sig"))
        except json.JSONDecodeError as exc:
            raise BuilderWorkflowError(f"invalid prompt_state.json: {exc}") from exc
        state = dict(value) if isinstance(value, Mapping) else {}
        from .workflow_authority import WorkflowAuthority, WorkflowAuthorityRejected

        authority = WorkflowAuthority(self.state_dir)
        project_ref = f"{_kind(object_type)}:{_project_id(object_id)}"
        if path == authority.head_path(project_ref):
            authority.validate(project_ref, state)
        elif "workflow_authority" in state:
            raise WorkflowAuthorityRejected(
                "DEV mirror cannot substitute for lost Core authority"
            )
        if not expand_evidence:
            return state
        workflow = _mapping(state.get("workflow"))
        history_ref = _mapping(workflow.get("history_external"))
        if history_ref:
            from adaos.services.context_control import ContextControlService

            ref = str(history_ref.get("ref") or "")
            if (history_ref.get("schema") != "adaos.builder.workflow_history_external.v1"
                    or not re.fullmatch(r"artifact://context/sha256/[0-9a-f]{64}", ref)
                    or history_ref.get("digest") != "sha256:" + ref.rsplit("/", 1)[-1]
                    or type(history_ref.get("bytes")) is not int
                    or not 0 < history_ref["bytes"] <= _MAX_GOVERNED_LEDGER_BYTES):
                raise BuilderWorkflowError("Builder workflow history reference is invalid")
            try:
                archived = ContextControlService(state_dir=self.state_dir).get_artifact(ref)
            except (KeyError, ValueError) as exc:
                raise BuilderWorkflowError("Builder workflow history is unavailable or corrupt") from exc
            if (not isinstance(archived, Mapping)
                    or archived.get("schema") != "adaos.builder.workflow_history.v1"
                    or archived.get("project_ref") != f"{_kind(object_type)}:{_project_id(object_id)}"
                    or not isinstance(archived.get("history"), list)
                    or len(archived["history"]) != history_ref.get("count")):
                raise BuilderWorkflowError("Builder workflow history identity differs from its reference")
            workflow["history"] = copy.deepcopy(archived["history"])
        if isinstance(workflow.get("change"), Mapping):
            workflow["change"] = self._load_external_change_runs(
                object_type,
                object_id,
                workflow["change"],
            )
        workflow = self._load_external_governed_ledger(
            object_type,
            object_id,
            workflow,
        )
        external_context = self._load_external_context_packet(
            object_type, object_id, workflow
        )
        if external_context is not None:
            workflow["context_packet"] = external_context
        external = self._load_external_portfolio(object_type, object_id, workflow)
        if external:
            inline = _mapping(workflow.get("change_portfolio"))
            workflow["change_portfolio"] = {**external, **inline}
        state["workflow"] = workflow
        return state

    def _write_state(
        self, object_type: str, object_id: str, state: Mapping[str, Any]
    ) -> None:
        path = self._state_path(object_type, object_id)
        payload = self._externalize_portfolio(object_type, object_id, state)
        raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(raw) > _MAX_STATE_BYTES:
            raise BuilderWorkflowError("prompt context exceeds the bounded state size")
        from .workflow_authority import WorkflowAuthority

        authority = WorkflowAuthority(self.state_dir)
        project_ref = f"{_kind(object_type)}:{_project_id(object_id)}"
        if authority.resolve(project_ref) is not None:
            authority.write(project_ref, payload)
        else:
            temporary = path.with_name(f".{path.name}.tmp")
            temporary.write_bytes(raw)
            _replace_path(temporary, path)

        from adaos.services.builder.catalog_file_metadata import (
            record_catalog_file_metadata,
        )

        record_catalog_file_metadata(Path(self.state_dir), path)

    def _migration_checkpoint_path(self, checkpoint_id: str) -> Path:
        token = str(checkpoint_id or "").strip().lower()
        if len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
            raise BuilderWorkflowError("Builder migration checkpoint id is invalid")
        return (
            Path(self.state_dir) / "builder" / "workflow_migrations" / f"{token}.json"
        )

    def migrate_in_flight_instance(
        self,
        object_type: str,
        object_id: str,
        *,
        source_definition: CompiledWorkflowDefinition | Mapping[str, Any],
        target_definition: CompiledWorkflowDefinition | Mapping[str, Any],
        migration: Mapping[str, Any],
        expected_generation: int,
        idempotency_key: str,
        actor_id: str = "user:local",
        permissions: tuple[str, ...] = ("workflow.definition.migrate",),
        target_package_digest: str | None = None,
        target_binding_digest: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        """Migrate one persisted Builder instance with a restart-safe checkpoint."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        source = (
            source_definition
            if isinstance(source_definition, CompiledWorkflowDefinition)
            else compile_definition(source_definition)
        )
        target = (
            target_definition
            if isinstance(target_definition, CompiledWorkflowDefinition)
            else compile_definition(target_definition)
        )
        state = self._read_state(kind, project_id)
        workflow = _mapping(state.get("workflow"))
        current = _mapping(workflow.get("governed"))
        if not current:
            raise BuilderWorkflowError(
                "Builder project has no in-flight governed instance"
            )
        checkpoint_id = hashlib.sha256(
            canonical_workflow_bytes(
                {
                    "project": f"{kind}:{project_id}",
                    "instance_id": current.get("instance_id"),
                    "migration_id": migration.get("migration_id"),
                    "idempotency_key": idempotency_key,
                }
            )
        ).hexdigest()
        checkpoint_path = self._migration_checkpoint_path(checkpoint_id)
        if checkpoint_path.is_file():
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
            if current == checkpoint.get("after"):
                return {
                    "status": "completed",
                    "checkpoint_id": checkpoint_id,
                    "instance": copy.deepcopy(current),
                    "idempotent_replay": True,
                }
            if current == checkpoint.get("before") and checkpoint.get("after"):
                workflow["governed"] = copy.deepcopy(checkpoint["after"])
                state["workflow"] = workflow
                self._write_state(kind, project_id, state)
                return {
                    "status": "completed",
                    "checkpoint_id": checkpoint_id,
                    "instance": copy.deepcopy(checkpoint["after"]),
                    "idempotent_replay": True,
                }
            raise BuilderWorkflowError(
                "Builder migration checkpoint conflicts with current instance"
            )
        principal = verified_workflow_principal(
            actor_id,
            authenticated=True,
            issuer="adaos.builder.workflow_migration",
            permissions=permissions,
        )
        try:
            decision = migrate_workflow_instance(
                source,
                target,
                current,
                migration,
                actor=actor_id,
                permissions=permissions,
                principal=principal,
                require_verified_principal=True,
                expected_generation=expected_generation,
                idempotency_key=idempotency_key,
                target_package_digest=target_package_digest,
                target_binding_digest=target_binding_digest,
                now=now,
            )
        except (ValueError, TypeError) as exc:
            raise BuilderWorkflowError(
                f"Builder workflow migration rejected: {exc}"
            ) from exc
        checkpoint = {
            "schema": "adaos.builder.workflow_migration_checkpoint.v1",
            "checkpoint_id": checkpoint_id,
            "object_type": kind,
            "object_id": project_id,
            "migration_id": migration.get("migration_id"),
            "source_definition_digest": workflow_definition_digest(source),
            "target_definition_digest": workflow_definition_digest(target),
            "before": copy.deepcopy(current),
            "after": copy.deepcopy(decision["after"]),
            "created_at": now or _now(),
            "rolled_back_at": None,
        }
        checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        checkpoint_tmp = checkpoint_path.with_name(f".{checkpoint_path.name}.tmp")
        checkpoint_tmp.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _replace_path(checkpoint_tmp, checkpoint_path)
        workflow["governed"] = copy.deepcopy(decision["after"])
        state["workflow"] = workflow
        self._write_state(kind, project_id, state)
        return {
            "status": "completed",
            "checkpoint_id": checkpoint_id,
            "instance": copy.deepcopy(decision["after"]),
            "idempotent_replay": False,
        }

    def rollback_in_flight_migration(
        self,
        checkpoint_id: str,
        *,
        now: str | None = None,
    ) -> dict[str, Any]:
        checkpoint_path = self._migration_checkpoint_path(checkpoint_id)
        try:
            checkpoint = json.loads(checkpoint_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise BuilderWorkflowError(
                f"cannot read Builder migration checkpoint: {exc}"
            ) from exc
        kind = _kind(checkpoint.get("object_type"))
        project_id = _project_id(checkpoint.get("object_id"))
        state = self._read_state(kind, project_id)
        workflow = _mapping(state.get("workflow"))
        current = _mapping(workflow.get("governed"))
        before = _mapping(checkpoint.get("before"))
        after = _mapping(checkpoint.get("after"))
        if not before or not after:
            raise BuilderWorkflowError("Builder migration checkpoint is incomplete")
        if current == before:
            if not checkpoint.get("rolled_back_at"):
                checkpoint["rolled_back_at"] = now or _now()
                checkpoint_tmp = checkpoint_path.with_name(
                    f".{checkpoint_path.name}.tmp"
                )
                checkpoint_tmp.write_text(
                    json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                _replace_path(checkpoint_tmp, checkpoint_path)
            return {
                "status": "rolled_back",
                "checkpoint_id": checkpoint_id,
                "instance": copy.deepcopy(before),
                "idempotent_replay": True,
            }
        if current != after:
            raise BuilderWorkflowError(
                "Builder migration rollback requires the exact migrated instance"
            )
        workflow["governed"] = copy.deepcopy(before)
        state["workflow"] = workflow
        self._write_state(kind, project_id, state)
        checkpoint["rolled_back_at"] = now or _now()
        checkpoint_tmp = checkpoint_path.with_name(f".{checkpoint_path.name}.tmp")
        checkpoint_tmp.write_text(
            json.dumps(checkpoint, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        _replace_path(checkpoint_tmp, checkpoint_path)
        return {
            "status": "rolled_back",
            "checkpoint_id": checkpoint_id,
            "instance": copy.deepcopy(before),
            "idempotent_replay": False,
        }

    def _project_version(self, object_type: str, object_id: str) -> str | None:
        kind = _kind(object_type)
        root = self.project_root(kind, object_id)
        path = root / _manifest_name(kind)
        try:
            value = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, ValueError, yaml.YAMLError):
            return None
        return (
            str(value.get("version") or "").strip() or None
            if isinstance(value, Mapping)
            else None
        )

    def _project_manifest_metadata(
        self, object_type: str, object_id: str
    ) -> dict[str, Any]:
        kind = _kind(object_type)
        try:
            root = self.project_root(kind, object_id)
            path = root / _manifest_name(kind)
            value = yaml.safe_load(path.read_text(encoding="utf-8-sig")) or {}
        except (OSError, ValueError, yaml.YAMLError):
            value = {}
        manifest = dict(value) if isinstance(value, Mapping) else {}
        return _project_manifest_metadata_from_value(
            manifest,
            kind=kind,
            object_id=object_id,
        )

    def _project_presentation(
        self, object_type: str, object_id: str
    ) -> dict[str, Any] | None:
        kind = _kind(object_type)
        if kind != "project":
            return None
        root = self.project_root(kind, object_id)
        try:
            manifest = (
                yaml.safe_load((root / "project.yaml").read_text(encoding="utf-8-sig"))
                or {}
            )
        except (OSError, ValueError, yaml.YAMLError):
            return None
        if not isinstance(manifest, Mapping):
            return None
        entrypoint = _default_project_entrypoint(manifest)
        if entrypoint is None:
            return None
        scenario_id = _scenario_id_from_ref(entrypoint.get("presentation"))
        return {
            "source": "project",
            "project_ref": f"project:{object_id}",
            "scenario_id": scenario_id,
            **dict(entrypoint),
        }

    def current_prototype_revision(
        self, object_type: str, object_id: str
    ) -> str | None:
        kind = _kind(object_type)
        if kind == "project":
            presentation = self._project_presentation(kind, object_id)
            scenario_id = str((presentation or {}).get("scenario_id") or "").strip()
            if scenario_id:
                try:
                    return self.current_prototype_revision("scenario", scenario_id)
                except (FileNotFoundError, BuilderWorkflowError):
                    return self._project_version(kind, object_id)
            return self._project_version(kind, object_id)
        if kind != "scenario":
            return self._project_version(kind, object_id)
        committed = self._committed_prototype_publication(kind, object_id, include_snapshot=False)
        if committed is not None:
            return committed["seed"]["revision"]
        revision_dir = self.project_root(kind, object_id) / "ui_revisions"
        path = revision_dir / "current.txt"
        try:
            revision = str(path.read_text(encoding="utf-8-sig")).strip()
        except OSError:
            revision = ""
        if revision.isdigit() and (revision_dir / f"{revision}.json").is_file():
            return revision

        # Automation-era Projects can predate retained revision files. Recover
        # their exact accepted baseline only when Core authority and the
        # current declarative artifact independently identify the same head.
        state = self._read_state(kind, object_id, expand_evidence=False)
        raw_workflow = _mapping(state.get("workflow"))
        retained_revision = str(
            _mapping(raw_workflow.get("prototype")).get("head_revision") or ""
        ).strip()
        if not retained_revision.isdigit():
            return None
        try:
            webui = json.loads(
                (self.project_root(kind, object_id) / "webui.json").read_text(
                    encoding="utf-8-sig"
                )
            )
        except (OSError, ValueError, TypeError):
            return None
        application = _mapping(_mapping(webui.get("ui")).get("application"))
        page_schema = _mapping(_mapping(application.get("desktop")).get("pageSchema"))
        builder_meta = _mapping(_mapping(page_schema.get("meta")).get("builder"))
        artifact_revision = str(
            builder_meta.get("ui_revision") or builder_meta.get("proto") or ""
        ).strip()
        if artifact_revision != retained_revision:
            return None
        return retained_revision

    def _committed_prototype_publication(
        self, object_type, object_id, *, include_snapshot=True
    ):
        """Resolve a committed immutable snapshot, never a mutable source pointer."""
        from .prototype_publications import PrototypePublications

        kind, project_id = _kind(object_type), _project_id(object_id)
        if kind == "project":
            presentation = self._project_presentation(kind, project_id) or {}
            scenario_id = presentation.get("scenario_id")
            return (
                self._committed_prototype_publication(
                    "scenario", scenario_id, include_snapshot=include_snapshot
                )
                if scenario_id
                else None
            )
        if kind != "scenario":
            return None
        head = _mapping(
            _mapping(self._read_state(kind, project_id, expand_evidence=False).get("workflow")).get(
                "prototype"
            )
        )
        publication_ref = head.get("publication_ref")
        if publication_ref is None:
            return None
        publications = PrototypePublications(self.state_dir)
        value = publications.index(publication_ref)
        if (
            value["seed"]["project_ref"] != f"{kind}:{project_id}"
            or value["seed"]["revision"] != head.get("head_revision")
            or value["preparation_ref"] != head.get("preparation_ref")
        ):
            raise BuilderWorkflowError(
                "Committed Prototype publication identity mismatch"
            )
        return publications.load(publication_ref) if include_snapshot else value

    def _prototype_webui_snapshot(
        self,
        object_type: str,
        object_id: str,
    ) -> tuple[dict[str, Any], str, str]:
        committed = self._committed_prototype_publication(object_type, object_id)
        if committed is not None:
            return (
                copy.deepcopy(committed["compiled"]["webui"]),
                committed["seed"]["revision"],
                committed["webui_digest"],
            )
        root = self._prototype_source_root(object_type, object_id)
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        path = root / "webui.json"
        try:
            webui = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BuilderWorkflowError(
                f"cannot accept prototype webui.json: {exc}"
            ) from exc
        if not isinstance(webui, Mapping):
            raise BuilderWorkflowError(
                "cannot accept prototype: webui.json must be an object"
            )
        revision = str(self.current_prototype_revision(kind, project_id) or "").strip()
        if not revision:
            raise BuilderWorkflowError(
                "cannot accept prototype without an immutable UI revision"
            )
        from adaos.services.resources.prototype import prototype_webui_digest

        normalized = copy.deepcopy(dict(webui))
        return normalized, revision, prototype_webui_digest(normalized)

    def _prototype_source_root(self, object_type: str, object_id: str) -> Path:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        source_kind = kind
        source_id = project_id
        if kind == "project":
            presentation = self._project_presentation(kind, project_id)
            source_id = str((presentation or {}).get("scenario_id") or "").strip()
            if not source_id:
                raise BuilderWorkflowError(
                    "project Prototype acceptance requires a primary presentation scenario"
                )
            source_kind = "scenario"
        return self.project_root(source_kind, source_id)

    def _prototype_locale_snapshot(
        self,
        object_type: str,
        object_id: str,
        webui: Mapping[str, Any],
        revision: str,
    ) -> tuple[dict[str, dict[str, str]], dict[str, Any] | None]:
        committed = self._committed_prototype_publication(object_type, object_id)
        if committed is not None:
            from adaos.services.resources.prototype import prototype_webui_digest
            if (committed["seed"]["revision"] != revision
                    or committed["webui_digest"] != prototype_webui_digest(webui)):
                raise BuilderWorkflowError("Committed Prototype locale identity mismatch")
        application = _mapping(_mapping(webui.get("ui")).get("application"))
        resources = _mapping(application.get("resources"))
        root = self._prototype_source_root(object_type, object_id).resolve()
        dictionaries: dict[str, dict[str, str]] = (
            copy.deepcopy(committed["compiled"].get("locale_dictionaries") or {})
            if committed is not None else {}
        )
        definitions: list[dict[str, str]] = []
        for resource_id, raw in sorted(
            resources.items(), key=lambda item: str(item[0])
        ):
            resource = _mapping(raw)
            if str(resource.get("role") or "").strip().lower() != "i18n":
                continue
            locale = str(resource.get("locale") or "").strip().lower().replace("_", "-")
            relative_path = str(resource.get("path") or "").strip()
            if not locale or not relative_path:
                raise BuilderWorkflowError(
                    f"prototype i18n resource {resource_id!s} requires locale and path"
                )
            candidate = (root / relative_path).resolve()
            try:
                candidate.relative_to(root)
            except ValueError as exc:
                raise BuilderWorkflowError(
                    f"prototype i18n resource {resource_id!s} escapes the project root"
                ) from exc
            if committed is not None:
                loaded = committed["compiled"].get("locale_dictionaries", {}).get(locale)
            else:
                try:
                    loaded = json.loads(candidate.read_text(encoding="utf-8-sig"))
                except (OSError, json.JSONDecodeError) as exc:
                    raise BuilderWorkflowError(
                        f"cannot load prototype i18n resource {resource_id!s}: {exc}"
                    ) from exc
            if not isinstance(loaded, Mapping) or any(
                not isinstance(value, str) for value in loaded.values()
            ):
                raise BuilderWorkflowError(
                    f"prototype i18n resource {resource_id!s} must be a string dictionary"
                )
            # Like the app renderer, load the locale dictionaries in resource ID
            # order so the later dictionary can override reused message keys.
            dictionaries.setdefault(locale, {}).update(loaded)
            definitions.append(
                {
                    "resource_id": str(resource_id),
                    "locale": locale,
                    "path": relative_path.replace("\\", "/"),
                    "mime": str(resource.get("mime") or "application/json"),
                    "delivery": str(resource.get("delivery") or "core"),
                }
            )
        if not dictionaries:
            return {}, None
        snapshot = {
            "resource_type": "prototype.locale_dictionaries",
            "bundle_digest": canonical_payload_digest(
                {"definitions": definitions, "dictionaries": dictionaries}
            ),
            "definition_digest": canonical_payload_digest(definitions),
            "generation": int(revision) if revision.isdigit() else 0,
            "record_count": len(dictionaries),
            "records_digest": canonical_payload_digest(dictionaries),
        }
        return dictionaries, snapshot

    @staticmethod
    def _prototype_resource_types(webui: Mapping[str, Any]) -> list[str]:
        found: list[str] = []

        def visit(value: Any) -> None:
            if isinstance(value, Mapping):
                if str(value.get("kind") or "").strip() == "resourceQuery":
                    resource_type = str(value.get("resourceType") or "").strip()
                    if (
                        resource_type.startswith("prototype.")
                        and resource_type not in found
                    ):
                        found.append(resource_type)
                for nested in value.values():
                    visit(nested)
            elif isinstance(value, list):
                for nested in value:
                    visit(nested)

        visit(webui)
        return found

    def _prototype_resource_snapshots(
        self,
        *,
        object_type: str,
        object_id: str,
        change_id: str,
        revision: str,
        webui: Mapping[str, Any],
        webui_digest: str,
    ) -> list[dict[str, Any]]:
        resource_types = self._prototype_resource_types(webui)
        if not resource_types:
            return []
        from adaos.services.resources.prototype import (
            PrototypeResourceConflict,
            PrototypeResourceService,
        )

        try:
            # Review the records of this workflow owner, not the ambient
            # workspace's resources when this authority is addressed directly.
            resources = PrototypeResourceService(state_dir=self.state_dir)
            component_ref = f"{_kind(object_type)}:{_project_id(object_id)}"
            owner_ref = resolve_prototype_resource_owner(
                resources,
                resource_types,
                component_ref=component_ref,
                dev_projects_root=self.dev_projects_root,
            )
            return resources.acceptance_snapshots(
                project_ref=owner_ref,
                change_id=change_id,
                revision=revision,
                webui_digest=webui_digest,
                resource_types=resource_types,
            )
        except (ValueError, PrototypeResourceConflict) as exc:
            raise BuilderWorkflowError(
                f"cannot accept prototype resource state: {exc}"
            ) from exc

    @staticmethod
    def _prototype_resource_evidence(
        snapshots: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        keys = (
            "resource_type",
            "bundle_digest",
            "definition_digest",
            "generation",
            "record_count",
            "records_digest",
        )
        return [{key: snapshot.get(key) for key in keys} for snapshot in snapshots]

    @staticmethod
    def _prototype_request(change: Mapping[str, Any]) -> str:
        parts = [str(change.get("request") or "").strip()]
        parts.extend(
            str(item).strip()
            for item in change.get("request_addenda") or []
            if str(item).strip()
        )
        return "\n\n".join(item for item in parts if item)

    @staticmethod
    def _prototype_acceptance_request(change: Mapping[str, Any]) -> str:
        """Return only user-facing Prototype obligations for UI qualification.

        A Change spans Prototype, Automation, and delivery. Source-edit and
        process constraints remain in the Change for traceability, but they
        must not be reinterpreted as application CRUD during Prototype
        acceptance.
        """

        from adaos.services.builder_intent import process_constraint_kind

        requirements: list[str] = []
        active_issues = [
            issue
            for issue in change.get("issues") or []
            if isinstance(issue, Mapping)
            and str(issue.get("structural_status") or "active").strip().lower()
            == "active"
            and str(issue.get("status") or "open").strip().lower() != "deferred"
        ]
        for issue in active_issues:
            if str(issue.get("lane") or "").strip().lower() != "prototype":
                continue
            title = str(issue.get("title") or "").strip()
            if title and process_constraint_kind(title) is None:
                requirements.append(title)
                continue
            # Legacy issue projections did not always preserve a title.
            for value in issue.get("acceptance_criteria") or []:
                fallback = str(value or "").strip()
                if fallback and process_constraint_kind(fallback) is None:
                    requirements.append(fallback)
                    break
        has_automation_lane = any(
            str(issue.get("lane") or "").strip().lower() == "automation"
            for issue in active_issues
        )
        if not has_automation_lane:
            original = str(change.get("request") or "").strip()
            if original and process_constraint_kind(original) is None:
                requirements.insert(0, original)
        if requirements:
            return "\n".join(dict.fromkeys(requirements))
        if change.get("issues"):
            return "The current prototype is ready."
        return BuilderWorkflowService._prototype_request(change)

    def _prototype_acceptance_meaning(self, object_type, object_id, *, revision, webui_digest, change_id):
        """Only the committed publication supplies semantic acceptance authority.

        No latest journal, mutable source, display issue or caller-supplied Brief
        may replace its meaning. Legacy direct ABI keeps the old evaluator.
        """
        from .task_spec import compile_task_spec
        from .semantic_prototype import validate_semantic_prototype
        from adaos.services.builder_context import digest

        publication = self._committed_prototype_publication(object_type, object_id)
        if publication is None:
            return {}
        brief = publication.get('brief') or {}
        if not brief.get('task_contract'):
            return {}
        document = publication['document']
        intent = brief['task_contract']['source']
        if (publication['seed']['revision'] != revision
                or publication['seed']['change_id'] != change_id
                or publication['webui_digest'] != webui_digest
                or document['brief_ref'] != brief['brief_id']
                or document['brief_digest'] != brief['digest']):
            raise BuilderWorkflowError('Prototype acceptance publication meaning mismatch')
        compile_task_spec(intent, brief)
        validate_semantic_prototype(document, brief=brief)
        from .semantic_reaffirmation import candidate_findings
        if candidate_findings(document, brief, None, require_baseline=False):
            raise BuilderWorkflowError('Prototype acceptance reaffirmed meaning changed')
        return {'intent': copy.deepcopy(intent), 'prototype_brief': copy.deepcopy(brief),
                'meaning_evidence': {'publication_ref': publication['publication_ref'],
                    'brief_ref': brief['brief_id'], 'brief_digest': brief['digest'],
                    'intent_ref': intent['intent_id'], 'intent_digest': intent['digest'],
                    'semantic_digest': digest(document)}}

    def _admit_current_prototype_acceptance(
        self,
        object_type: str,
        object_id: str,
        workflow: Mapping[str, Any],
        value: Mapping[str, Any] | None = None,
        *,
        retain_source: bool = False,
    ) -> dict[str, Any]:
        from adaos.services.builder.prototype_acceptance import (
            admit_prototype_acceptance,
        )
        from adaos.services.builder.prototype_stage import (
            prototype_automation_requirements,
            prototype_cbs_intent,
        )

        change = _normalize_change(workflow.get("change") or workflow.get("change_set"))
        if change is None:
            raise BuilderWorkflowError("prototype acceptance requires an active Change")
        webui, revision, webui_digest = self._prototype_webui_snapshot(
            object_type, object_id
        )
        snapshots = self._prototype_resource_snapshots(
            object_type=object_type,
            object_id=object_id,
            change_id=str(change.get("change_id") or ""),
            revision=revision,
            webui=webui,
            webui_digest=webui_digest,
        )
        locale_dictionaries, locale_snapshot = self._prototype_locale_snapshot(
            object_type, object_id, webui, revision
        )
        if locale_snapshot is not None:
            snapshots.append(locale_snapshot)
        acceptance = (
            value
            if isinstance(value, Mapping)
            else _mapping(_mapping(workflow.get("prototype")).get("acceptance"))
        )
        if not acceptance:
            raise BuilderWorkflowError("Prototype acceptance evidence is required")
        resources = self._prototype_resource_evidence(snapshots)
        accepted = admit_prototype_acceptance(
            acceptance,
            expected_project_ref=f"{_kind(object_type)}:{_project_id(object_id)}",
            expected_change_id=str(change.get("change_id") or ""),
            expected_revision=revision,
            expected_webui_digest=webui_digest,
            expected_prototype_resources=resources,
            expected_automation_requirements=prototype_automation_requirements(webui),
            expected_cbs_intent=prototype_cbs_intent(webui),
            expected_admitted_meaning=self._prototype_acceptance_meaning(
                object_type, object_id, revision=revision, webui_digest=webui_digest,
                change_id=str(change.get('change_id') or '')
            ).get('meaning_evidence'),
        )
        if reference := accepted.get("owner_review_ref"):
            from adaos.services.context_control import ContextControlService

            try:
                review = ContextControlService(state_dir=self.state_dir).get_artifact(reference)
            except (ValueError, FileNotFoundError) as exc:
                raise BuilderWorkflowError("The owner's Prototype review receipt is unavailable") from exc
            observed = {row["breakpoint"]: row["viewport"] for row in accepted["visual_checks"]}
            if (not isinstance(review, Mapping)
                    or review.get("schema") != "adaos.builder.prototype_human_review.v1"
                    or review.get("decision") != "accepted"
                    or any(review.get(key) != accepted[key] for key in ("project_ref", "change_id", "webui_digest", "reviewer"))
                    or _mapping(review.get("preview")).get("revision") != revision
                    or review.get("resources_digest") != canonical_payload_digest(resources)
                    or review.get("viewports") != observed
                    or any(row["evidence_ref"] != reference for row in accepted["visual_checks"])):
                raise BuilderWorkflowError("The owner's review receipt does not match this Prototype acceptance")
        if retain_source:
            from .accepted_prototype_source import retain_accepted_source

            retain_accepted_source(self, object_type, object_id, accepted, webui,
                                   locale_dictionaries=locale_dictionaries)
        return accepted

    def _initial_prototype_canvas(self, object_type, object_id):
        from .prototype_stage import is_initial_canvas

        if object_type != "scenario":
            return False
        try:
            webui, _, _ = self._prototype_webui_snapshot(object_type, object_id)
        except BuilderWorkflowError:
            return False
        return is_initial_canvas(webui)

    def _prototype_assessment_inputs(
        self,
        object_type: str,
        object_id: str,
        current: Mapping[str, Any],
        *,
        domain_packs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        change = _normalize_change(current.get("change") or current.get("change_set"))
        if change is None:
            raise BuilderWorkflowError("prototype acceptance requires an active Change")
        webui, revision, webui_digest = self._prototype_webui_snapshot(
            object_type, object_id
        )
        resource_snapshots = self._prototype_resource_snapshots(
            object_type=object_type,
            object_id=object_id,
            change_id=str(change.get("change_id") or ""),
            revision=revision,
            webui=webui,
            webui_digest=webui_digest,
        )
        locale_dictionaries, locale_snapshot = self._prototype_locale_snapshot(
            object_type, object_id, webui, revision
        )
        # Locale assets are acceptance evidence, not queried record sources.
        snapshots = list(resource_snapshots)
        if locale_snapshot is not None:
            snapshots.append(locale_snapshot)
        prototype_records = [
            dict(record)
            for snapshot in resource_snapshots
            for record in snapshot.get("records") or []
            if isinstance(record, Mapping)
        ]
        meaning = self._prototype_acceptance_meaning(
            object_type, object_id, revision=revision, webui_digest=webui_digest, change_id=str(change['change_id']))
        return dict(
            project_ref=f"{_kind(object_type)}:{_project_id(object_id)}",
            change_id=str(change["change_id"]),
            revision=revision,
            webui=webui,
            request=meaning['intent']['statement'] if meaning else self._prototype_acceptance_request(change),
            prototype_records=prototype_records,
            prototype_resources=self._prototype_resource_evidence(snapshots),
            prototype_resource_snapshots=resource_snapshots,
            locale_dictionaries=locale_dictionaries,
            domain_packs=(
                tuple(domain_packs)
                if domain_packs is not None
                else self._target_domain_packs(object_type, object_id)
            ),
            **meaning,
        )

    def _assess_prototype(
        self, object_type: str, object_id: str, current: Mapping[str, Any], *, reviewer: Mapping[str, Any],
        behavior_checks: Sequence[Mapping[str, Any]], visual_checks: Sequence[Mapping[str, Any]],
        domain_packs: Sequence[str] | None = None,
        owner_review_ref: str | None = None,
    ) -> dict[str, Any]:
        from .prototype_acceptance import assess_prototype

        return assess_prototype(**self._prototype_assessment_inputs(object_type, object_id, current, domain_packs=domain_packs),
                                reviewer=reviewer, behavior_checks=behavior_checks, visual_checks=visual_checks,
                                owner_review_ref=owner_review_ref)

    def stage_prototype_review_evidence(self, object_type, object_id, *, reviewer, behavior_checks, visual_checks,
                                        expected_generation, expected_change_id, expected_revision, expected_webui_digest):
        """Retain checked browser observations. Only a separate owner decision advances the prototype."""
        from adaos.services.context_control import ContextControlService

        with _LOCK:
            current = self.describe(object_type, object_id)
            prototype = current.get("prototype") or {}
            if (not prototype.get("acceptance_required") or prototype.get("stable")
                    or current["generation"] != expected_generation
                    or (current.get("change") or {}).get("change_id") != expected_change_id
                    or prototype.get("head_revision") != expected_revision):
                raise BuilderWorkflowError("The reviewed prototype or Change is no longer waiting for these checks")
            assessment = self._assess_prototype(object_type, object_id, current, reviewer=reviewer,
                behavior_checks=behavior_checks, visual_checks=visual_checks)
            if assessment["webui_digest"] != expected_webui_digest or assessment["revision"] != expected_revision:
                raise BuilderWorkflowError("The browser observations belong to another prototype content or revision")
            reference = ContextControlService(state_dir=self.state_dir).put_artifact(assessment)["ref"]
            summary = {"ref": reference, "generation": expected_generation, "revision": expected_revision,
                       "change_id": expected_change_id, "webui_digest": expected_webui_digest,
                       "behavior_checks": len(assessment["behavior_checks"]), "visual_checks": len(assessment["visual_checks"])}
            state = self._read_state(object_type, object_id)
            stored = state["workflow"]["prototype"]
            if stored.get("review_evidence") != summary:
                stored["review_evidence"] = summary
                self._write_state(object_type, object_id, state)
        if callable(self.event_sink):
            self.event_sink(self.describe(object_type, object_id))
        return summary

    def _current_prototype_review(self, object_type, object_id, current):
        prototype = current.get("prototype") or {}
        summary = prototype.get("review_evidence") or {}
        if (not summary.get("ref") or summary.get("generation") != current.get("generation")
                or summary.get("change_id") != (current.get("change") or {}).get("change_id")
                or summary.get("revision") != prototype.get("head_revision")):
            return {}
        try:
            _, revision, digest = self._prototype_webui_snapshot(object_type, object_id)
        except BuilderWorkflowError:
            return {}
        return summary if (revision, digest) == (summary["revision"], summary.get("webui_digest")) else {}

    def accept_prototype(
        self, object_type: str, object_id: str, *, reviewer: Mapping[str, Any],
        behavior_checks: Sequence[Mapping[str, Any]], visual_checks: Sequence[Mapping[str, Any]],
        acceptance_id: str | None = None, actor: str = "builder.prototype.reviewer",
        expected_generation: int | None = None, domain_packs: Sequence[str] | None = None,
        review_evidence_ref: str | None = None,
        expected_webui_digest: str | None = None,
        expected_resources_digest: str | None = None,
        owner_review_ref: str | None = None,
    ) -> dict[str, Any]:
        """Accept the exact executable prototype and advance its Change gate."""
        from .prototype_acceptance import acceptance_from_assessment

        current = self.describe(object_type, object_id)
        assessment = self._assess_prototype(object_type, object_id, current, reviewer=reviewer,
            behavior_checks=behavior_checks, visual_checks=visual_checks, domain_packs=domain_packs,
            owner_review_ref=owner_review_ref)
        if expected_webui_digest is not None and assessment["webui_digest"] != expected_webui_digest:
            raise BuilderWorkflowError("The prototype content changed before confirmation")
        if (expected_resources_digest is not None
                and canonical_payload_digest(assessment["prototype_resources"]) != expected_resources_digest):
            raise BuilderWorkflowError("The prototype data or translations changed before confirmation")
        if review_evidence_ref:
            from adaos.services.context_control import ContextControlService

            if self._current_prototype_review(object_type, object_id, current).get("ref") != review_evidence_ref:
                raise BuilderWorkflowError("The prototype browser evidence changed before confirmation")
            retained = ContextControlService(state_dir=self.state_dir).get_artifact(review_evidence_ref)
            if {**retained, "reviewer": assessment["reviewer"]} != assessment:
                raise BuilderWorkflowError("The prototype source, requirements or checks changed after browser verification")
        revision = assessment["revision"]
        identifier = str(acceptance_id or "").strip() or (
            f"acceptance:{assessment['change_id']}:{revision}:{assessment['webui_digest'].removeprefix('sha256:')[:16]}"
        )
        acceptance = acceptance_from_assessment(assessment, acceptance_id=identifier)
        governed_state = str(
            _mapping(current.get("governed")).get("state") or ""
        ).strip()
        if governed_state == "automation_ready":
            reopened = self.transition(
                object_type,
                object_id,
                "prototype_acceptance_invalidated",
                actor=actor,
                metadata={
                    "confirmed": True,
                    "reason": "prototype_acceptance_refresh",
                    "evidence_refs": [acceptance["acceptance_id"]],
                },
                expected_generation=expected_generation,
            )
            expected_generation = int(reopened["workflow"].get("generation") or 0)
        result = self.transition(
            object_type,
            object_id,
            "stabilize_prototype",
            actor=actor,
            metadata={
                "confirmed": True,
                "revision": revision,
                "acceptance": acceptance,
                "acceptance_digest": acceptance["digest"],
                **({"review_evidence_ref": review_evidence_ref} if review_evidence_ref else {}),
            },
            expected_generation=expected_generation,
        )
        return {**result, "acceptance": acceptance}

    def require_current_prototype_acceptance(
        self,
        object_type: str,
        object_id: str,
    ) -> dict[str, Any] | None:
        """Return admitted strict acceptance, or reject a stale/missing Prototype."""

        current = self.describe(object_type, object_id)
        prototype = _mapping(current.get("prototype"))
        acceptance = _mapping(prototype.get("acceptance"))
        acceptance_required = bool(prototype.get("acceptance_required"))
        change = _normalize_change(current.get("change") or current.get("change_set"))
        automation_direct = bool(
            change
            and str(change.get("route") or "").strip().lower()
            == "automation_direct"
        )
        if (
            automation_direct
            and not acceptance_required
            and not acceptance
        ):
            # Refinement of an installed Application can retain its imported
            # UI revision as lineage. It is not a new Prototype approval gate.
            # Explicit/strict Prototype acceptance remains authoritative above
            # this compatibility path through acceptance_required.
            return None
        if not prototype.get("head_revision") or not bool(prototype.get("stable")):
            raise BuilderWorkflowError(
                "A Prototype revision must be accepted before Automation starts"
            )
        if not acceptance and not acceptance_required:
            return None
        if not acceptance:
            raise BuilderWorkflowError("Prototype acceptance evidence is required")
        if not bool(prototype.get("stable")):
            raise BuilderWorkflowError(
                "Prototype must be accepted before Automation starts"
            )
        active_phase = str(current.get("active_phase") or "").strip().lower()
        automation = _mapping(current.get("automation"))
        if active_phase == "automation" and str(
            automation.get("status") or ""
        ).strip().lower() not in {"", "not_started"}:
            # Automation source is expected to differ from the accepted
            # Prototype. Re-admit its immutable receipt; the trusted worker
            # carries the original canonical UI identity into follow-up tasks.
            from adaos.services.builder.prototype_acceptance import (
                admit_prototype_acceptance,
            )

            if change is None:
                raise BuilderWorkflowError(
                    "prototype acceptance requires an active Change"
                )
            return admit_prototype_acceptance(
                acceptance,
                expected_project_ref=f"{_kind(object_type)}:{_project_id(object_id)}",
                expected_change_id=str(change.get("change_id") or ""),
                expected_revision=str(acceptance.get("revision") or ""),
                expected_webui_digest=str(acceptance.get("webui_digest") or ""),
                expected_admitted_meaning=self._prototype_acceptance_meaning(
                    object_type, object_id, revision=str(acceptance.get('revision') or ''),
                    webui_digest=str(acceptance.get('webui_digest') or ''),
                    change_id=str(change.get('change_id') or '')
                ).get('meaning_evidence'),
            )
        return self._admit_current_prototype_acceptance(
            object_type,
            object_id,
            current,
            acceptance,
        )

    def _normalized_workflow(
        self,
        state: Mapping[str, Any],
        *,
        object_type: str,
        object_id: str,
    ) -> dict[str, Any]:
        raw = _mapping(state.get("workflow"))
        legacy_state = str(state.get("workflow_state") or "prototype").strip().lower()
        active_phase = (
            str(raw.get("active_phase") or _legacy_phase(legacy_state)).strip().lower()
        )
        if active_phase not in {"prototype", "automation"}:
            active_phase = "prototype"

        prototype = _mapping(raw.get("prototype"))
        automation = _mapping(raw.get("automation"))
        publication = _mapping(raw.get("publication"))
        delivery = _mapping(raw.get("delivery"))
        raw_change = raw.get("change")
        raw_change_set = raw.get("change_set")
        if isinstance(raw_change, Mapping) and isinstance(raw_change_set, Mapping):
            change_id = str(
                raw_change.get("change_id") or raw_change.get("change_set_id") or ""
            ).strip()
            change_set_id = str(
                raw_change_set.get("change_set_id")
                or raw_change_set.get("change_id")
                or ""
            ).strip()
            if change_id and change_set_id and change_id != change_set_id:
                raise BuilderWorkflowError(
                    "workflow change and change_set identities diverge"
                )
        change = _normalize_change(
            raw_change if isinstance(raw_change, Mapping) else raw_change_set
        )
        if change:
            change["project_ref"] = (
                change.get("project_ref")
                or f"{_kind(object_type)}:{_project_id(object_id)}"
            )
            if not change.get("supersedes_change_id"):
                for event in reversed(raw.get("history") or []):
                    if (
                        not isinstance(event, Mapping)
                        or event.get("action") != "plan_change_set"
                    ):
                        continue
                    event_metadata = _mapping(event.get("metadata"))
                    if (
                        str(event_metadata.get("change_set_id") or "")
                        != change["change_id"]
                    ):
                        continue
                    supersedes = str(
                        event_metadata.get("supersedes_change_set_id") or ""
                    ).strip()
                    if supersedes:
                        change["supersedes_change_id"] = supersedes
                    break
        change_set = _change_set_compatibility(change)
        current_revision = self.current_prototype_revision(object_type, object_id)
        prototype.setdefault("head_revision", current_revision)
        if _kind(object_type) == "scenario" and active_phase == "prototype":
            prototype["head_revision"] = current_revision
        prototype.setdefault(
            "status", "working" if active_phase == "prototype" else "frozen"
        )
        prototype.setdefault(
            "stable", legacy_state in {"prototype_stable", "automation", "publication"}
        )
        prototype.setdefault("acceptance_required", False)
        prototype.setdefault("acceptance", None)

        if "status" not in automation:
            if legacy_state == "publication":
                automation["status"] = "completed"
            elif active_phase == "automation":
                automation["status"] = "working"
            else:
                automation["status"] = "not_started"
        automation.setdefault("iteration", 0)
        automation.setdefault(
            "source_prototype_revision", prototype.get("head_revision")
        )
        # Finalization replaces the single retained snapshot before browser
        # acceptance. Its Preview identity must follow those retained bytes,
        # even if observation failed; this does not mark the task completed.
        from adaos.services.artifact_pipeline.storage import mutation_lock
        from adaos.services.builder.automation_snapshot import snapshot_lock_path

        snapshot_path = self.automation_snapshot_root(object_type, object_id)
        try:
            with mutation_lock(snapshot_lock_path(snapshot_path)):
                snapshot = json.loads(
                    (snapshot_path / "snapshot.json").read_text(encoding="utf-8-sig")
                )
        except (OSError, ValueError):
            snapshot = {}
        if (isinstance(snapshot, Mapping)
                and snapshot.get("object_type") == _kind(object_type)
                and snapshot.get("object_id") == object_id):
            snapshot_task_id = str(snapshot.get("task_id") or "").strip()
            if snapshot_task_id and (
                not str(automation.get("snapshot_task_id") or "").strip()
                or snapshot_task_id == str(automation.get("head_task_id") or "").strip()
            ):
                automation["snapshot_task_id"] = snapshot_task_id
                automation["snapshot_path"] = str(snapshot_path)
                automation["result_version"] = snapshot.get("version") or automation.get("result_version")

        if "status" not in publication:
            publication["status"] = (
                "published" if legacy_state == "publication" else "not_started"
            )
        publication.setdefault("current_version", None)
        publication.setdefault("published_at", None)

        if "status" not in delivery:
            delivery["status"] = (
                "published" if publication.get("status") == "published" else "idle"
            )
        delivery.setdefault("candidate_id", None)
        delivery.setdefault("release_digest", None)
        delivery.setdefault("package_digest", None)
        delivery.setdefault("base_release", None)
        delivery.setdefault("trial_workspace", None)
        delivery.setdefault("prepared_at", None)
        delivery.setdefault("decided_at", None)
        delivery.setdefault("replaces_candidate_id", None)
        delivery.setdefault("rebase_plan", None)

        normalized = {
            "schema": BUILDER_WORKFLOW_SCHEMA,
            "generation": max(0, int(raw.get("generation") or 0)),
            "active_phase": active_phase,
            "prototype": prototype,
            "automation": automation,
            "delivery": delivery,
            "publication": publication,
            "change": change,
            "change_set": change_set,
            "context_packet": _mapping(raw.get("context_packet")) or None,
            "application_specification": normalize_specification(
                raw.get("application_specification")
            ),
            "reviews": [
                copy.deepcopy(dict(item))
                for item in raw.get("reviews") or []
                if isinstance(item, Mapping)
            ][-200:],
            "interaction": {
                "conversation_focus": str(
                    _mapping(raw.get("interaction")).get("conversation_focus")
                    or (
                        f"change:{change['change_id']}"
                        if change
                        else f"{_kind(object_type)}:{_project_id(object_id)}"
                    )
                ).strip(),
                "inspected_ref": str(
                    _mapping(raw.get("interaction")).get("inspected_ref") or ""
                ).strip()
                or None,
                "preview_target": str(
                    _mapping(raw.get("interaction")).get("preview_target") or ""
                ).strip()
                or None,
            },
            "pending_transition": _mapping(raw.get("pending_transition")) or None,
            "checkpoint_versions": _mapping(raw.get("checkpoint_versions")),
            "history": [
                dict(item)
                for item in raw.get("history") or []
                if isinstance(item, Mapping)
            ][-_MAX_HISTORY:],
            "updated_at": str(
                raw.get("updated_at") or state.get("updated_at") or ""
            ).strip()
            or None,
        }
        definition = self._governed_definition()
        normalized["governed"] = governed_instance(
            {**normalized, "governed": raw.get("governed")},
            project_ref=f"{_kind(object_type)}:{_project_id(object_id)}",
            definition=definition,
            package_digest=self._active_package_digest,
            binding_digest=self._active_binding_digest,
        )
        raw_binding = _mapping(raw.get("data_binding"))
        declared_binding = self._declared_data_binding(object_type, object_id)
        generated_profiles = [
            dict(item)
            for item in raw_binding.get("profiles") or []
            if isinstance(item, Mapping)
        ]
        generated_fallback = (
            not raw_binding
            or str(raw_binding.get("origin") or "") == "generated"
            or (
                len(generated_profiles) == 1
                and generated_profiles[0].get("profile_id") == "default-mock"
                and str(generated_profiles[0].get("owner") or "") == "builder"
                and str(generated_profiles[0].get("source_ref") or "").endswith(
                    ":generated"
                )
            )
        )
        if declared_binding and (
            generated_fallback
            or (
                str(raw_binding.get("origin") or "") == "project_manifest"
                and raw_binding.get("declaration_digest")
                != declared_binding.get("declaration_digest")
            )
        ):
            previous_selected = str(
                raw_binding.get("selected_profile_id") or ""
            ).strip()
            declared_ids = {
                str(item.get("profile_id") or "").strip()
                for item in declared_binding.get("profiles") or []
                if isinstance(item, Mapping)
            }
            binding_source = copy.deepcopy(declared_binding)
            if previous_selected in declared_ids:
                binding_source["selected_profile_id"] = previous_selected
            binding_source["generation"] = max(
                0, int(raw_binding.get("generation") or 0)
            )
            binding_source["updated_at"] = raw_binding.get("updated_at")
        else:
            binding_source = raw_binding
        normalized["data_binding"] = normalize_binding_state(
            binding_source,
            project_ref=f"{_kind(object_type)}:{_project_id(object_id)}",
        )
        normalized["change_portfolio"] = normalize_portfolio(
            raw.get("change_portfolio"),
            normalized,
        )
        manifest_metadata = self._project_manifest_metadata(object_type, object_id)
        project_state = _mapping(raw.get("project"))
        presentation = self._project_presentation(object_type, object_id)
        if presentation is not None:
            normalized["presentation"] = presentation
        if _kind(object_type) == "project":
            try:
                manifest = (
                    yaml.safe_load(
                        (
                            self.project_root(object_type, object_id) / "project.yaml"
                        ).read_text(encoding="utf-8-sig")
                    )
                    or {}
                )
            except (OSError, ValueError, yaml.YAMLError):
                manifest = {}
            if isinstance(manifest, Mapping):
                project_ref = f"project:{_project_id(object_id)}"
                component_refs = [
                    project_ref,
                    *_project_component_refs_from_manifest(manifest),
                ]
                project_state["component_refs"] = list(
                    dict.fromkeys(
                        [
                            *[
                                str(item).strip()
                                for item in project_state.get("component_refs") or []
                                if str(item).strip()
                            ],
                            *component_refs,
                        ]
                    )
                )
                existing_edges = [
                    dict(item)
                    for item in project_state.get("dependencies") or []
                    if isinstance(item, Mapping)
                ]
                project_edges = _project_dependency_edges_from_manifest(
                    manifest,
                    project_ref=project_ref,
                )
                by_key = {
                    (
                        str(item.get("from_ref") or ""),
                        str(item.get("to_ref") or ""),
                        str(item.get("kind") or ""),
                    ): item
                    for item in [*existing_edges, *project_edges]
                    if str(item.get("from_ref") or "")
                    and str(item.get("to_ref") or "")
                    and str(item.get("kind") or "")
                }
                project_state["dependencies"] = list(by_key.values())
        normalized["project"] = normalize_project(
            project_state,
            object_type=_kind(object_type),
            object_id=_project_id(object_id),
            archived=bool(state.get("archived")),
            workflow=normalized,
            title=manifest_metadata["title"],
            description=manifest_metadata["description"],
        )
        return normalized

    @staticmethod
    def _capabilities(
        workflow: Mapping[str, Any], *, archived: bool, object_type: str,
        normalized: bool = False,
    ) -> dict[str, bool]:
        active = str(workflow.get("active_phase") or "prototype")
        automation = _mapping(workflow.get("automation"))
        automation_status = str(automation.get("status") or "not_started")
        delivery_status = str(
            _mapping(workflow.get("delivery")).get("status") or "idle"
        )
        retained_automation = bool(str(automation.get("snapshot_path") or "").strip())
        change = (workflow.get("change") if normalized else
                  _normalize_change(workflow.get("change") or workflow.get("change_set")))
        change_set_status = str((change or {}).get("status") or "")
        automation_previewable = automation_status == "completed" or (
            retained_automation
            and automation_status in {"adapting", "failed", "frozen"}
        )
        mutable = not archived
        strict_acceptance = bool(
            _mapping(workflow.get("prototype")).get("acceptance_required")
        )
        accepted_prototype = bool(_mapping(workflow.get("prototype")).get("acceptance"))
        return {
            "can_edit_prototype": mutable and active == "prototype",
            "can_stabilize_prototype": mutable and active == "prototype",
            "can_handoff_to_automation": mutable
            and active == "prototype"
            and (not strict_acceptance or accepted_prototype),
            "can_edit_automation": mutable
            and active == "automation"
            and automation_status != "adapting",
            "can_return_to_prototype": mutable
            and active == "automation"
            and automation_status == "completed",
            "can_prepare_candidate": mutable
            and active == "automation"
            and automation_status == "completed"
            and delivery_status == "checkpoint",
            "can_decide_candidate": mutable and delivery_status == "trial",
            "can_publish": mutable
            and active == "automation"
            and automation_status == "completed"
            and delivery_status == "accepted",
            "can_preview_prototype": object_type in {"project", "scenario"},
            "can_preview_automation": object_type == "scenario"
            and automation_previewable,
            "can_preview_trial": False,
            "can_preview_publication": False,
            "can_plan_change_set": mutable
            and (not change or change_set_status in _CHANGE_SET_TERMINAL_STATES),
            "can_update_change_set": mutable
            and bool(change)
            and change_set_status not in _CHANGE_SET_TERMINAL_STATES,
        }

    def prototype_edit_context(self, object_type: str, object_id: str, *, include_intake: bool = False) -> dict[str, Any]:
        """Canonical edit gate without constructing inspection/UI projections."""
        kind, project_id = _kind(object_type), _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            definition = self._governed_definition()
            fingerprint = hashlib.sha256(json.dumps({"state": state, "definition": definition.source,
                "package_digest": self._active_package_digest, "binding_digest": self._active_binding_digest},
                sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")).hexdigest()
            cache_key = (str(self._state_path(kind, project_id).resolve()), kind, project_id, fingerprint, include_intake)
            if cache_key in _EDIT_CONTEXT_CACHE:
                return copy.deepcopy(_EDIT_CONTEXT_CACHE[cache_key])
            workflow = self._normalized_workflow(state, object_type=kind, object_id=project_id)
            capabilities = self._capabilities(workflow, archived=bool(state.get("archived")),
                                              object_type=kind, normalized=True)
            change = workflow.get("change") or {}
            result = {"schema": "adaos.builder.prototype_edit_context.v1", "object_type": kind,
                    "object_id": project_id, "generation": workflow["generation"],
                    "active_phase": workflow.get("active_phase"), "archived": bool(state.get("archived")),
                    "change": {"change_id": change.get("change_id"), "status": change.get("status")},
                    "capabilities": {"can_edit_prototype": capabilities["can_edit_prototype"]}}
            if include_intake:
                result['change'].update({key: copy.deepcopy(change[key]) for key in
                    ('change_set_id', 'request', 'request_addenda', 'member_change_ids', 'issues', 'source_message_ids')
                    if key in change})
            if len(_EDIT_CONTEXT_CACHE) >= 64:
                _EDIT_CONTEXT_CACHE.pop(next(iter(_EDIT_CONTEXT_CACHE)))
            _EDIT_CONTEXT_CACHE[cache_key] = copy.deepcopy(result)
            return result

    def traceability(self, object_type: str, object_id: str) -> dict[str, Any]:
        """Read explicit requirement/compiler links without accepting a candidate."""
        from .traceability import project_change, digest
        kind, project_id = _kind(object_type), _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(state, object_type=kind, object_id=project_id)
            root = self.project_root(kind, project_id)
            path = root / "semantic.webui.json"
            semantic = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}
            revision = self.current_prototype_revision(kind, project_id)
            revision_path = root / "ui_revisions" / f"{revision}.json"
            retained = json.loads(revision_path.read_text(encoding="utf-8-sig")) if revision_path.is_file() else {}
            source_map = retained.get("source_map") or {}
            compiler_map_verified = (not source_map or
                dict(retained.get("semantic_transaction") or {}).get("semantic_digest") == digest(semantic))
            result = project_change(project_ref=f"{kind}:{project_id}", generation=workflow["generation"],
                change=workflow.get("change") or {}, semantic_document=semantic,
                source_map=source_map if compiler_map_verified else {})
            if not compiler_map_verified:
                result["gaps"].append({"kind": "compiler_source_map_not_bound_to_current_semantic"})
            return result

    def lifecycle_state(self, object_type: str, object_id: str) -> dict[str, Any]:
        """Read lifecycle authority without display-only workflow inspection."""
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(state, object_type=kind, object_id=project_id)
        return {**copy.deepcopy(workflow), 'object_type': kind, 'object_id': project_id,
                'archived': bool(state.get('archived')),
                'capabilities': self._capabilities(workflow, archived=bool(state.get('archived')),
                                                   object_type=kind, normalized=True)}

    def delivery_checkpoint(self, object_type: str, object_id: str, *, change_id: str) -> dict[str, Any]:
        """Observe only the original Change's phase, never substitute new source."""
        kind, project_id = _kind(object_type), _project_id(object_id)
        with _LOCK:
            workflow = self._normalized_workflow(self._read_state(kind, project_id),
                                                object_type=kind, object_id=project_id)
            change = _normalize_change(workflow.get('change') or workflow.get('change_set'))
            if str((change or {}).get('change_id') or '') == change_id:
                selected = workflow
            else:
                selected = normalize_portfolio(workflow.get('change_portfolio'), workflow).get(change_id) or {}
            return {'change_id': change_id, 'delivery': copy.deepcopy(selected.get('delivery') or {})}

    def _waiting_for_core_task(self, kind: str, project_id: str, workflow: Mapping[str, Any]) -> str | None:
        task_id = _mapping(workflow.get("automation")).get("head_task_id")
        if (kind != "scenario" or workflow.get("active_phase") != "automation"
                or not task_id or workflow.get("pending_transition")):
            return None
        change_id = _mapping(workflow.get("change")).get("change_id")
        mutation = next((row.get("mutation_status") for row in _mapping(workflow.get("project")).get("changes", [])
                         if row.get("change_id") == change_id), None)
        if mutation not in {"active", "idle"}:
            return None
        from .automation import observe_saved_automation_status

        observation = observe_saved_automation_status(self.state_dir, kind, project_id)
        session = _mapping((observation.payload or {}).get("session"))
        if (observation.state == "current" and session.get("current_task_id") == task_id
                and session.get("status") == "waiting_for_core"):
            return str(task_id)
        return None

    def describe(self, object_type: str, object_id: str, *, include_inspection: bool = True) -> dict[str, Any]:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
        projection = {
            **copy.deepcopy(workflow),
            "object_type": kind,
            "object_id": project_id,
            "archived": bool(state.get("archived")),
            "capabilities": self._capabilities(
                workflow, archived=bool(state.get("archived")), object_type=kind, normalized=True
            ),
        }
        description = workflow_description(
            workflow,
            project_ref=f"{kind}:{project_id}",
            definition=self._governed_definition(),
        )
        projection["workflow_description"] = description_with_executor_readiness(
            description,
            self._governed_definition(),
            self._executor_registry(),
        )
        projection['capabilities']['can_checkpoint'] = not projection['archived'] and any(
            item.get('command') == 'accept_verification'
            for item in projection['workflow_description'].get('allowed_commands', []))
        projection["capabilities"]["can_plan_parallel_prototype"] = (
            not projection["archived"] and not projection["capabilities"]["can_plan_change_set"]
            and bool(self._waiting_for_core_task(kind, project_id, workflow))
        )
        if include_inspection:
            projection["workflow_inspection"] = self._workflow_inspection(kind, project_id)
            projection["process"] = self._process_projection(projection, normalized=True)
            projection["project_summary"] = self._project_summary(projection)
            projection["specification"] = specification_projection(
                projection.get("change") or projection.get("change_set")
            )
        return projection

    def development_summary(self, object_type: str, object_id: str) -> dict[str, Any]:
        """Return the bounded, read-only Builder state needed by application catalogs."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        # The selected head is atomically published and independently validated.
        # Catalog reads must not queue behind the full inspector or mutations.
        # Catalog rows need the selected authority's head fields. Expanding
        # every project's history, change runs, portfolios and governance
        # graphs here turns a list read into the full Builder inspector.
        state = self._read_state(kind, project_id, expand_evidence=False)
        workflow = _mapping(state.get("workflow"))
        legacy_state = str(state.get("workflow_state") or "prototype").strip().lower()
        active = str(workflow.get("active_phase") or _legacy_phase(legacy_state)).strip().lower()
        active = active if active in {"prototype", "automation"} else "prototype"
        workflow["active_phase"] = active
        prototype_head = _mapping(workflow.get("prototype"))
        revision = self.current_prototype_revision(kind, project_id)
        prototype_head.setdefault("head_revision", revision)
        if kind == "scenario" and active == "prototype":
            prototype_head["head_revision"] = revision
        prototype_head.setdefault("status", "working" if active == "prototype" else "frozen")
        prototype_head.setdefault(
            "stable", legacy_state in {"prototype_stable", "automation", "publication"}
        )
        workflow["prototype"] = prototype_head
        automation_head = _mapping(workflow.get("automation"))
        automation_head.setdefault(
            "status", "completed" if legacy_state == "publication"
            else "working" if active == "automation" else "not_started"
        )
        workflow["automation"] = automation_head
        publication_head = _mapping(workflow.get("publication"))
        publication_head.setdefault(
            "status", "published" if legacy_state == "publication" else "not_started"
        )
        workflow["publication"] = publication_head
        delivery_head = _mapping(workflow.get("delivery"))
        delivery_head.setdefault(
            "status", "published" if publication_head["status"] == "published" else "idle"
        )
        workflow["delivery"] = delivery_head
        active_phase = str(workflow.get("active_phase") or "prototype")
        phase = _mapping(workflow.get(active_phase))
        prototype = _mapping(workflow.get("prototype"))
        automation = _mapping(workflow.get("automation"))
        delivery = _mapping(workflow.get("delivery"))
        publication = _mapping(workflow.get("publication"))
        project = _mapping(workflow.get("project"))
        candidate_id = str(delivery.get("candidate_id") or "").strip()
        candidate_digest = str(
            delivery.get("package_digest") or delivery.get("release_digest") or ""
        ).strip()
        delivery_status = str(delivery.get("status") or "idle")
        trial_accepted = bool(
            candidate_id and delivery_status in {"accepted", "published"}
        )
        trial_target = None
        if trial_accepted:
            trial_placement = next(
                (
                    _mapping(item)
                    for item in project.get("placements") or ()
                    if isinstance(item, Mapping)
                    and str(item.get("kind") or "") == "trial"
                    and str(item.get("status") or "") == "active"
                    and str(_mapping(item.get("result_ref")).get("id") or "")
                    == candidate_id
                ),
                {},
            )
            placement_target = _mapping(trial_placement.get("target"))
            scenario_id = str(trial_placement.get("scenario_id") or "").strip()
            webspace_id = str(placement_target.get("webspace_id") or "").strip()
            if kind == "scenario" and scenario_id and webspace_id:
                trial_target = {
                    "intent": "webspace.open",
                    "expected_scenario_id": scenario_id,
                    "webspace_id": webspace_id,
                    "space_kind": str(
                        placement_target.get("space_kind") or "workspace"
                    ),
                    "candidate_id": candidate_id,
                    "candidate_digest": candidate_digest or None,
                }
        publication_status = str(publication.get("status") or "not_started")
        published_version = str(publication.get("current_version") or "").strip()
        published_at = str(publication.get("published_at") or "").strip()
        publication_evidence_present = bool(
            publication_status == "published" and published_version and published_at
        )
        acceptance = _mapping(prototype.get("acceptance"))
        return {
            "phase": active_phase,
            "status": str(phase.get("status") or "unknown"),
            "revision": prototype.get("head_revision"),
            "stable": bool(prototype.get("stable")),
            "accepted": bool(acceptance),
            "prototype_evidence": {
                "acceptance_id": acceptance.get("acceptance_id"),
                "revision": acceptance.get("revision"),
                "webui_digest": acceptance.get("webui_digest"),
                "decision": acceptance.get("decision"),
            }
            if acceptance
            else None,
            "automation_evidence": {
                "status": str(automation.get("status") or "not_started"),
                "task_id": automation.get("head_task_id"),
                "source_digest": automation.get("source_digest"),
                "commit": automation.get("commit"),
                "completed_at": automation.get("completed_at"),
            },
            "trial": {
                "status": delivery_status,
                "candidate_id": candidate_id or None,
                "candidate_digest": candidate_digest or None,
                "release_digest": delivery.get("release_digest"),
                "version": delivery.get("version") or delivery.get("base_release"),
                "accepted": trial_accepted,
                "decided_at": delivery.get("decided_at"),
                "navigation_target": trial_target,
                "evidence_present": bool(
                    trial_accepted
                    and candidate_digest
                    and delivery.get("decided_at")
                ),
            },
            "publication_status": publication_status,
            "publication": {
                "status": publication_status,
                "version": published_version or None,
                "published_at": published_at or None,
                "evidence_present": publication_evidence_present,
            },
            "updated_at": str(state.get("updated_at") or "").strip() or None,
        }

    @staticmethod
    def _compact_explanation(projection: Mapping[str, Any]) -> dict[str, Any]:
        description = _mapping(projection.get("workflow_description"))
        change = _normalize_change(
            projection.get("change") or projection.get("change_set")
        )
        process = _mapping(projection.get("process"))
        state = str(description.get("state") or "ready")
        blockers = [
            {
                "command": str(item.get("command") or ""),
                "reason_code": str(item.get("reason_code") or "blocked"),
            }
            for item in description.get("blockers") or []
            if isinstance(item, Mapping)
        ]
        workflow_commands = [
            str(item.get("command") or "")
            for item in description.get("allowed_commands") or []
            if isinstance(item, Mapping) and str(item.get("command") or "").strip()
        ]
        project_commands = [
            str(item.get("command") or "")
            for item in _mapping(projection.get("project_summary")).get("commands")
            or []
            if isinstance(item, Mapping)
            and str(item.get("command") or "").strip() == "builder.change.plan"
        ]
        next_commands = list(dict.fromkeys([*workflow_commands, *project_commands]))
        progress = _mapping(description.get("progress"))
        project = _mapping(projection.get("project"))
        identity = _mapping(project.get("identity"))
        publication = _mapping(projection.get("publication"))
        placements = [
            dict(item)
            for item in project.get("placements") or []
            if isinstance(item, Mapping)
        ]
        stable_placement = active_project_placement(placements, kind="stable")
        installed = _mapping(project.get("installed_release_ref"))
        project_title = str(
            identity.get("title") or projection.get("object_id") or "Project"
        )
        published_version = str(publication.get("current_version") or "").strip()
        if state == "published":
            release_label = published_version or "current"
            summary = (
                f'Version {release_label} of "{project_title}" is published to stable.'
            )
            installation_text = (
                "Installed in Workspace."
                if installed
                else "Workspace installation is not recorded."
            )
            placement_text = (
                f"Placed in Webspace {_mapping(stable_placement.get('target')).get('webspace_id')}."
                if stable_placement
                else "Not placed in a Webspace yet."
            )
            reason = f"{installation_text} {placement_text}"
            next_commands = [
                "builder.publication.open"
                if stable_placement
                else "builder.publication.place",
                "builder.process.inspect",
                "builder.change.plan",
                "builder.project.list",
                "builder.help",
            ]
        elif change is None:
            summary = "No active Change. Describe the requested change to begin."
            reason = "No active blocker."
        else:
            summary = f"Change {change['change_id']} is in {state}."
            reason = "No active blocker."
        if (
            state != "published"
            and progress.get("waiting")
            and progress.get("wait_explanation")
        ):
            reason = str(progress["wait_explanation"])
        elif state != "published" and blockers:
            reason = "; ".join(item["reason_code"] for item in blockers[:3])
        next_text = (
            ", ".join(next_commands[:4])
            if next_commands
            else "wait for input or inspect the process"
        )
        return {
            "schema": "adaos.builder.compact_workflow_explanation.v1",
            "project_ref": f"{projection.get('object_type')}:{projection.get('object_id')}",
            "change_ref": f"change:{change['change_id']}" if change else None,
            "state": state,
            "generation": int(description.get("generation") or 0),
            "target": copy.deepcopy(description.get("target")),
            "project_title": project_title,
            "published_version": published_version or None,
            "installed": bool(installed),
            "placement": copy.deepcopy(stable_placement),
            "summary": summary,
            "reason": reason,
            "blockers": blockers,
            "evidence_refs": copy.deepcopy(description.get("evidence_refs") or []),
            "next_commands": next_commands,
            "process_node_refs": [
                str(item.get("ref") or "")
                for item in process.get("nodes") or []
                if isinstance(item, Mapping) and str(item.get("ref") or "").strip()
            ],
            "text": f"{summary} Why: {reason} Next: {next_text}.",
        }

    def compact_explanation(self, object_type: str, object_id: str) -> dict[str, Any]:
        """Return one channel-neutral answer to what, why, and what next."""

        return self._compact_explanation(self.describe(object_type, object_id))

    def process_explanation(
        self,
        object_type: str,
        object_id: str,
        *,
        locale: str | None = None,
    ) -> dict[str, Any]:
        """Render the canonical lineage as a useful compact channel timeline."""

        projection = self.describe(object_type, object_id)
        process = _mapping(projection.get("process"))
        project = _mapping(projection.get("project"))
        identity = _mapping(project.get("identity"))
        selected_locale = normalize_builder_locale(locale)
        labels = {
            "change": {"en": "Change", "ru": "Изменение"},
            "prototype": {"en": "Prototype", "ru": "Прототип"},
            "automation": {"en": "Automation", "ru": "Автоматизация"},
            "verification": {"en": "Verification", "ru": "Проверка"},
            "trial": {"en": "Trial", "ru": "Апробация"},
            "publication": {"en": "Stable release", "ru": "Стабильная версия"},
            "workspace_installation": {
                "en": "Workspace installation",
                "ru": "Установка в Workspace",
            },
            "placement": {"en": "Webspace placement", "ru": "Размещение в Webspace"},
        }
        status_labels = {
            "frozen": {"en": "frozen", "ru": "зафиксировано"},
            "ready": {"en": "ready", "ru": "готово"},
            "active": {"en": "active", "ru": "активно"},
            "working": {"en": "in progress", "ru": "в работе"},
            "waiting": {"en": "waiting", "ru": "ожидание"},
            "reviewing": {"en": "awaiting review", "ru": "ожидает проверки"},
            "completed": {"en": "completed", "ru": "завершено"},
            "accepted": {"en": "accepted", "ru": "принято"},
            "published": {"en": "published", "ru": "опубликовано"},
            "installed": {"en": "installed", "ru": "установлено"},
            "failed": {"en": "failed", "ru": "ошибка"},
            "rejected": {"en": "changes requested", "ru": "нужна доработка"},
        }
        nodes = [
            dict(item)
            for item in process.get("nodes") or []
            if isinstance(item, Mapping)
        ]
        lines = [
            (
                f"Project: {identity.get('title') or object_id}"
                if selected_locale == "en"
                else f"Проект: {identity.get('title') or object_id}"
            )
        ]
        for item in nodes:
            kind = str(item.get("kind") or "")
            label = str(_mapping(labels.get(kind)).get(selected_locale) or kind)
            detail = str(item.get("label") or "").strip()
            status = str(item.get("status") or "").strip()
            generic_prefixes = {
                "change": "Change ",
                "prototype": "Prototype ",
                "automation": "Automation ",
                "verification": "Verification",
                "trial": "Trial ",
                "publication": "Publication ",
                "workspace_installation": "Workspace installation ",
                "placement": "Webspace ",
            }
            prefix = generic_prefixes.get(kind, "")
            if prefix and detail.startswith(prefix):
                detail = detail[len(prefix) :].strip()
            if detail == "Verification":
                detail = ""
            localized_status = str(
                _mapping(status_labels.get(status)).get(selected_locale) or status
            )
            marker = (
                "✗"
                if status in {"failed", "rejected", "blocked"}
                else "→"
                if status in {"active", "working", "waiting", "reviewing", "running"}
                else "✓"
            )
            detail_text = f": {detail}" if detail else ""
            lines.append(f"{marker} {label}{detail_text} — {localized_status}")
        workflow_state = str(process.get("workflow_state") or "ready")
        compact = self._compact_explanation(projection)
        next_commands = [
            str(item)
            for item in compact.get("next_commands") or []
            if str(item).strip()
        ]
        if next_commands:
            primary = builder_action_label(next_commands[0], locale=selected_locale)
            lines.append(
                f"Next: {primary}" if selected_locale == "en" else f"Дальше: {primary}"
            )
        elif compact.get("reason"):
            lines.append(str(compact.get("reason")))
        return {
            "schema": "adaos.builder.process_explanation.v1",
            "project_ref": process.get("project_ref"),
            "workflow_state": workflow_state,
            "generation": process.get("generation"),
            "nodes": nodes,
            "text": "\n".join(lines),
            "locale_context": builder_surface_locale_context(selected_locale),
        }

    @staticmethod
    def _project_summary(workflow: Mapping[str, Any]) -> dict[str, Any]:
        project = _mapping(workflow.get("project"))
        changes = [
            dict(item)
            for item in project.get("changes") or []
            if isinstance(item, Mapping)
        ]
        open_changes = [
            item
            for item in changes
            if str(item.get("status") or "") not in _CHANGE_SET_TERMINAL_STATES
        ]
        artifact_generation = int(project.get("artifact_generation") or 0)
        stale = [
            item["change_id"]
            for item in open_changes
            if int(item.get("base_generation") or 0) != artifact_generation
        ]
        commands: list[dict[str, Any]] = []
        if bool(project.get("archived")):
            commands.append(
                {"command": "builder.project.restore", "risk": "local_reversible"}
            )
        else:
            commands.append(
                {"command": "builder.change.plan", "risk": "local_reversible"}
            )
            if changes:
                commands.append(
                    {
                        "command": "builder.change.focus",
                        "risk": "read",
                        "change_ids": [item["change_id"] for item in changes],
                    }
                )
            if stale:
                commands.append(
                    {
                        "command": "builder.change.rebase",
                        "risk": "isolated_write",
                        "change_ids": stale,
                    }
                )
            commands.append(
                {"command": "builder.project.archive", "risk": "isolated_write"}
            )
        return {
            "schema": "adaos.builder.project_summary.v1",
            "project_ref": project.get("project_ref"),
            "open_change_count": len(open_changes),
            "terminal_change_count": len(changes) - len(open_changes),
            "active_mutation_count": sum(
                1 for item in open_changes if item.get("mutation_status") == "active"
            ),
            "unknown_outcome_count": sum(
                1
                for item in open_changes
                if item.get("mutation_status") == "outcome_unknown"
            ),
            "conflict_count": len(project.get("conflicts") or []),
            "stale_change_ids": stale,
            "commands": commands,
            "focused_change_ids": copy.deepcopy(project.get("focus_by_context") or {}),
            "generation": int(project.get("generation") or 0),
            "artifact_generation": artifact_generation,
        }

    def focus_change(
        self,
        object_type: str,
        object_id: str,
        change_id: str,
        *,
        command_context_id: str = "default",
        expected_view_generation: int | None = None,
    ) -> dict[str, Any]:
        """Select a Change for one command context without advancing that Change."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        target_id = str(change_id or "").strip()
        context_id = str(command_context_id or "default").strip() or "default"
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            project = _mapping(workflow.get("project"))
            if expected_view_generation is not None and int(
                project.get("view_generation") or 0
            ) != int(expected_view_generation):
                raise BuilderWorkflowError("stale Builder project view generation")
            try:
                project = set_focus(project, context_id, target_id)
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            portfolio = normalize_portfolio(workflow.get("change_portfolio"), workflow)
            if context_id == "default":
                record = portfolio.get(target_id)
                if not isinstance(record, Mapping):
                    raise BuilderWorkflowError(
                        f"Builder Change state is unavailable: {target_id}"
                    )
                restore_compatibility_record(workflow, record)
                interaction = _mapping(workflow.get("interaction"))
                interaction["conversation_focus"] = f"change:{target_id}"
                workflow["interaction"] = interaction
            workflow["change_portfolio"] = portfolio
            workflow["project"] = project
            state["workflow"] = workflow
            state["updated_at"] = project["updated_at"]
            self._write_state(kind, project_id, state)
        projection = self.describe(kind, project_id)
        if callable(self.event_sink):
            self.event_sink(projection)
        return {"ok": True, "workflow": projection, "project": copy.deepcopy(project)}

    def rebase_change(
        self,
        object_type: str,
        object_id: str,
        change_id: str,
        *,
        expected_project_generation: int,
        verified_unchanged_refs: list[str] | tuple[str, ...],
    ) -> dict[str, Any]:
        """Explicitly rebase one scoped Change after deterministic ref verification."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        target_id = str(change_id or "").strip()
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            try:
                project = rebase_project_change(
                    _mapping(workflow.get("project")),
                    target_id,
                    expected_project_generation=expected_project_generation,
                    verified_unchanged_refs=verified_unchanged_refs,
                )
            except BuilderProjectError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            current = _normalize_change(
                workflow.get("change") or workflow.get("change_set")
            )
            summary = next(
                (
                    item
                    for item in project.get("changes") or []
                    if isinstance(item, Mapping) and item.get("change_id") == target_id
                ),
                None,
            )
            if (
                current
                and current.get("change_id") == target_id
                and isinstance(summary, Mapping)
            ):
                current["base_generation"] = int(summary.get("base_generation") or 0)
                workflow["change"] = current
                workflow["change_set"] = _change_set_compatibility(current)
            workflow["project"] = project
            workflow["change_portfolio"] = normalize_portfolio(
                workflow.get("change_portfolio"), workflow
            )
            state["workflow"] = workflow
            state["updated_at"] = project["updated_at"]
            self._write_state(kind, project_id, state)
        projection = self.describe(kind, project_id)
        if callable(self.event_sink):
            self.event_sink(projection)
        return {"ok": True, "workflow": projection, "project": copy.deepcopy(project)}

    def configure_project_dependencies(
        self,
        object_type: str,
        object_id: str,
        dependencies: list[Mapping[str, Any]] | tuple[Mapping[str, Any], ...],
        *,
        expected_project_generation: int,
    ) -> dict[str, Any]:
        """Replace the bounded component graph and recompute indirect conflicts."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            try:
                project = set_dependencies(
                    _mapping(workflow.get("project")),
                    dependencies,
                    expected_project_generation=expected_project_generation,
                )
            except BuilderProjectError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            workflow["project"] = project
            workflow["generation"] = int(workflow.get("generation") or 0) + 1
            workflow["updated_at"] = project["updated_at"]
            state["workflow"] = workflow
            state["updated_at"] = project["updated_at"]
            self._write_state(kind, project_id, state)
        projection = self.describe(kind, project_id)
        if callable(self.event_sink):
            self.event_sink(projection)
        return {"ok": True, "workflow": projection, "project": copy.deepcopy(project)}

    def configure_binding_profile(
        self,
        object_type: str,
        object_id: str,
        profile: Mapping[str, Any],
        *,
        expected_binding_generation: int,
    ) -> dict[str, Any]:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            binding = _mapping(workflow.get("data_binding"))
            if int(binding.get("generation") or 0) != int(expected_binding_generation):
                raise BuilderWorkflowError("stale Builder binding generation")
            try:
                workflow["data_binding"] = put_profile(binding, profile)
            except BuilderDataModeError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            workflow["generation"] = int(workflow.get("generation") or 0) + 1
            workflow["updated_at"] = workflow["data_binding"]["updated_at"]
            state["workflow"] = workflow
            state["updated_at"] = workflow["updated_at"]
            self._write_state(kind, project_id, state)
        return {"ok": True, "workflow": self.describe(kind, project_id)}

    def save_specification_delta(
        self,
        object_type: str,
        object_id: str,
        value: Mapping[str, Any],
        *,
        change_id: str,
        expected_generation: int,
        actor: str,
    ) -> dict[str, Any]:
        """Update the active editable Change's requirement delta without accepting it."""
        kind, project_id = _kind(object_type), _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            if state.get("archived"):
                raise BuilderWorkflowError(
                    "archived projects cannot edit specification"
                )
            if int(workflow["generation"]) != int(expected_generation):
                raise BuilderWorkflowError("stale Builder workflow generation")
            change = _normalize_change(workflow.get("change"))
            if not change or change["change_id"] != change_id:
                raise BuilderWorkflowError(
                    "Specification delta belongs to another Change"
                )
            if (
                workflow["active_phase"] != "prototype"
                or workflow["prototype"].get("stable")
                or change["status"] in _CHANGE_SET_TERMINAL_STATES
            ):
                raise BuilderWorkflowError(
                    "Return to editable Prototype scope before changing requirements"
                )
            try:
                delta = prepare_delta(
                    value,
                    change=change,
                    specification=workflow["application_specification"],
                )
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            previous = _mapping(change.get("specification_delta"))
            if previous.get("digest") == delta["digest"]:
                return {"ok": True, "duplicate": True, "delta": previous}
            change["specification_delta"] = delta
            change["updated_at"] = _now()
            workflow["change"] = change
            workflow["change_set"] = _change_set_compatibility(change)
            workflow["context_packet"] = None
            workflow["prototype"]["acceptance"] = None
            workflow["generation"] += 1
            workflow["updated_at"] = change["updated_at"]
            workflow["history"] = [
                *workflow["history"],
                {
                    "generation": workflow["generation"],
                    "action": "specification_delta_saved",
                    "actor": actor,
                    "at": change["updated_at"],
                    "change_id": change_id,
                    "metadata": {"delta_digest": delta["digest"]},
                },
            ][-_MAX_HISTORY:]
            state["workflow"] = workflow
            state["updated_at"] = workflow["updated_at"]
            self._write_state(kind, project_id, state)
        projection = self.describe(kind, project_id)
        if callable(self.event_sink):
            self.event_sink(projection)
        return {"ok": True, "duplicate": False, "delta": delta, "workflow": projection}

    def record_project_placement(
        self,
        object_type: str,
        object_id: str,
        placement: Mapping[str, Any],
        *,
        expected_generation: int,
    ) -> dict[str, Any]:
        """Persist one exact stable/Trial result placement under the Project aggregate."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            project = _mapping(workflow.get("project"))
            try:
                normalized = normalize_project_placement(
                    placement,
                    project_ref=f"{kind}:{project_id}",
                )
            except BuilderPlacementError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            # A retained activation can be observed twice. Only an exact
            # placement replay may survive stale generation, without a write.
            identity = {
                key: value
                for key, value in normalized.items()
                if key not in {"created_at", "updated_at"}
            }
            for item in project.get("placements") or []:
                if (
                    isinstance(item, Mapping)
                    and int(expected_generation) <= int(workflow.get("generation") or 0)
                    and {
                        key: value
                        for key, value in item.items()
                        if key not in {"created_at", "updated_at"}
                    }
                    == identity
                ):
                    return {
                        "ok": True,
                        "duplicate": True,
                        "placement": copy.deepcopy(dict(item)),
                        "workflow": self.describe(kind, project_id),
                    }
            if int(workflow.get("generation") or 0) != int(expected_generation):
                raise BuilderWorkflowError("stale Builder workflow generation")
            placements = [
                copy.deepcopy(dict(item))
                for item in project.get("placements") or []
                if isinstance(item, Mapping)
                and str(item.get("placement_id") or "") != normalized["placement_id"]
            ]
            if normalized["status"] == "active":
                placements = [
                    {
                        **item,
                        "status": "detached",
                        "detached_at": normalized["updated_at"],
                        "updated_at": normalized["updated_at"],
                    }
                    if str(item.get("kind") or "") == normalized["kind"]
                    and str(item.get("status") or "") == "active"
                    else item
                    for item in placements
                ]
            project["placements"] = [*placements, normalized][-100:]
            workflow["project"] = project
            workflow["generation"] = int(workflow.get("generation") or 0) + 1
            workflow["updated_at"] = normalized["updated_at"]
            state["workflow"] = workflow
            state["updated_at"] = workflow["updated_at"]
            self._write_state(kind, project_id, state)
        projection = self.describe(kind, project_id)
        if callable(self.event_sink):
            self.event_sink(projection)
        return {"ok": True, "placement": normalized, "workflow": projection}

    def project_placement_navigation(
        self,
        object_type: str,
        object_id: str,
        *,
        kind: str = "stable",
        base_url: str | None = None,
    ) -> dict[str, Any]:
        """Build a topology-aware link from an accepted ProjectPlacement."""

        from adaos.sdk import navigation
        from adaos.services.zone_hosts import DEFAULT_PUBLIC_APP_BASE_URL

        projection = self.describe(object_type, object_id)
        project = _mapping(projection.get("project"))
        placement = active_project_placement(
            [
                dict(item)
                for item in project.get("placements") or []
                if isinstance(item, Mapping)
            ],
            kind=kind,
        )
        if placement is None:
            raise BuilderWorkflowError(f"active {kind} ProjectPlacement is unavailable")
        target = _mapping(placement.get("target"))
        runtime_scope = navigation.runtime_scope()
        zone = str(target.get("zone") or runtime_scope.get("zone") or "").strip()
        subnet_id = str(
            target.get("subnet_id") or runtime_scope.get("subnet_id") or ""
        ).strip()
        if not zone or not subnet_id:
            raise BuilderWorkflowError(
                "ProjectPlacement navigation requires zone and subnet identity"
            )
        destination = navigation.webspace_destination(
            zone=zone,
            subnet_id=subnet_id,
            webspace_id=str(target.get("webspace_id") or ""),
            space_kind="workspace",
            expected_scenario_id=str(placement.get("scenario_id") or object_id).strip()
            or None,
        )
        return {
            "schema": "adaos.builder.placement_navigation.v1",
            "placement": copy.deepcopy(placement),
            "destination": destination,
            "url": navigation.build_url(
                destination,
                base_url=str(base_url or DEFAULT_PUBLIC_APP_BASE_URL),
            ),
        }

    def select_binding_profile(
        self,
        object_type: str,
        object_id: str,
        profile_id: str,
        *,
        expected_binding_generation: int,
        confirmed: bool = False,
    ) -> dict[str, Any]:
        """Switch Preview data without changing the accepted UI Revision."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            binding = _mapping(workflow.get("data_binding"))
            if int(binding.get("generation") or 0) != int(expected_binding_generation):
                raise BuilderWorkflowError("stale Builder binding generation")
            revision_before = _mapping(workflow.get("prototype")).get("head_revision")
            try:
                workflow["data_binding"] = select_profile(
                    binding,
                    str(profile_id or "").strip(),
                    phase=str(workflow.get("active_phase") or "prototype"),
                    confirmed=confirmed,
                )
            except BuilderDataModeError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            if (
                _mapping(workflow.get("prototype")).get("head_revision")
                != revision_before
            ):
                raise BuilderWorkflowError(
                    "binding selection must not rewrite the Prototype Revision"
                )
            workflow["generation"] = int(workflow.get("generation") or 0) + 1
            workflow["updated_at"] = workflow["data_binding"]["updated_at"]
            state["workflow"] = workflow
            state["updated_at"] = workflow["updated_at"]
            self._write_state(kind, project_id, state)
        return {"ok": True, "workflow": self.describe(kind, project_id)}

    @staticmethod
    def _process_projection(workflow: Mapping[str, Any], *, normalized: bool = False) -> dict[str, Any]:
        """Build one dependent lineage tree from canonical state and exact refs."""

        object_type = str(workflow.get("object_type") or "scenario")
        object_id = str(workflow.get("object_id") or "")
        project_ref = f"{object_type}:{object_id}"
        change = (workflow.get("change") if normalized else
                  _normalize_change(workflow.get("change") or workflow.get("change_set")))
        prototype = _mapping(workflow.get("prototype"))
        automation = _mapping(workflow.get("automation"))
        delivery = _mapping(workflow.get("delivery"))
        publication = _mapping(workflow.get("publication"))
        project = _mapping(workflow.get("project"))
        description = _mapping(workflow.get("workflow_description"))
        state = str(
            description.get("state")
            or _mapping(workflow.get("governed")).get("state")
            or "ready"
        )
        nodes: list[dict[str, Any]] = []
        if change:
            change_ref = f"change:{change['change_id']}"
            nodes.append(
                {
                    "ref": change_ref,
                    "kind": "change",
                    "parent_ref": project_ref,
                    "label": str(change.get("request") or change["change_id"]),
                    "status": str(change.get("status") or state),
                    "workflow_state": state,
                }
            )
            parent_ref = change_ref
        else:
            parent_ref = project_ref
        if object_type == "project":
            for component_ref in project.get("component_refs") or []:
                ref = str(component_ref or "").strip()
                if not ref or ref == project_ref or ":" not in ref:
                    continue
                component_kind, _, component_id = ref.partition(":")
                if component_kind not in {"scenario", "skill"} or not component_id:
                    continue
                nodes.append(
                    {
                        "ref": ref,
                        "kind": component_kind,
                        "parent_ref": project_ref,
                        "label": ref,
                        "status": "owned",
                        "source_ref": project_ref,
                    }
                )
        prototype_revision = str(prototype.get("head_revision") or "").strip()
        prototype_ref = f"prototype:{object_id}:{prototype_revision or 'current'}"
        preview_scenario_id = object_id
        if object_type == "project":
            preview_scenario_id = str(
                _mapping(workflow.get("presentation")).get("scenario_id") or ""
            ).strip()
        if object_type in {"project", "scenario"} and preview_scenario_id:
            nodes.append(
                {
                    "ref": prototype_ref,
                    "kind": "prototype",
                    "parent_ref": parent_ref,
                    "label": f"Prototype {prototype_revision or 'current'}",
                    "status": str(prototype.get("status") or "working"),
                    "preview": f"proto:{preview_scenario_id}:{prototype_revision or 'current'}",
                }
            )
            parent_ref = prototype_ref
        automation_status = str(automation.get("status") or "not_started")
        automation_ref = f"automation:{object_id}:{automation.get('snapshot_task_id') or automation.get('head_task_id') or 'current'}"
        if automation_status != "not_started" or str(
            change.get("route") if change else ""
        ) in {"automation_direct", "implementation_direct"}:
            nodes.append(
                {
                    "ref": automation_ref,
                    "kind": "automation",
                    "parent_ref": parent_ref,
                    "label": f"Automation {automation.get('result_version') or automation.get('iteration') or 'current'}",
                    "status": automation_status,
                    "source_ref": prototype_ref if object_type == "scenario" else None,
                    "preview": f"active:{object_id}:current"
                    if automation_status in {"completed", "frozen", "adapting"}
                    else None,
                }
            )
            parent_ref = automation_ref
        if automation_status == "completed" or state in {
            "verification",
            "trial_ready",
            "trial_waiting",
            "trial_review",
            "publication_ready",
            "publication_waiting",
            "published",
        }:
            verification_ref = f"verification:{object_id}:{automation.get('head_task_id') or 'current'}"
            nodes.append(
                {
                    "ref": verification_ref,
                    "kind": "verification",
                    "parent_ref": parent_ref,
                    "label": "Verification",
                    "status": "reviewing" if state == "verification" else "accepted",
                    "source_ref": automation_ref,
                }
            )
            parent_ref = verification_ref
        delivery_status = str(delivery.get("status") or "idle")
        if delivery_status not in {"idle", "stale"}:
            trial_ref = f"trial:{delivery.get('candidate_id') or object_id}"
            # Delivery continues beyond Trial, but the Trial lineage node must
            # retain its own business outcome. A later Publication state is not
            # a second Trial status.
            trial_status = {
                "accepted": "accepted",
                "published": "accepted",
                "rejected": "rejected",
                "trial": "reviewing",
                "prepared": "active",
                "preparing": "working",
            }.get(delivery_status, delivery_status)
            nodes.append(
                {
                    "ref": trial_ref,
                    "kind": "trial",
                    "parent_ref": parent_ref,
                    "label": f"Trial {delivery.get('candidate_id') or ''}".strip(),
                    "status": trial_status,
                    "candidate_digest": delivery.get("package_digest")
                    or delivery.get("release_digest"),
                    "preview": (
                        f"trial:{object_id}:{delivery.get('version') or delivery.get('candidate_id')}"
                        if object_type == "scenario" and delivery.get("candidate_id")
                        else None
                    ),
                }
            )
            parent_ref = trial_ref
            trial_placement = active_project_placement(
                [
                    dict(item)
                    for item in project.get("placements") or []
                    if isinstance(item, Mapping)
                ],
                kind="trial",
            )
            if trial_placement:
                trial_webspace = str(
                    _mapping(trial_placement.get("target")).get("webspace_id") or ""
                )
                trial_placement_ref = f"placement:{trial_placement['placement_id']}"
                nodes.append(
                    {
                        "ref": trial_placement_ref,
                        "kind": "placement",
                        "parent_ref": parent_ref,
                        "label": f"Trial placement {trial_webspace}".strip(),
                        "status": "active",
                        "source_ref": trial_ref,
                    }
                )
        if str(publication.get("status") or "") == "published":
            version = str(publication.get("current_version") or "current")
            nodes.append(
                {
                    "ref": f"publication:{object_id}:{version}",
                    "kind": "publication",
                    "parent_ref": parent_ref,
                    "label": f"Publication {version}",
                    "status": "published",
                    "preview": f"public:{object_id}:{version}",
                }
            )
            publication_ref = f"publication:{object_id}:{version}"
            installed_release = _mapping(project.get("installed_release_ref"))
            if installed_release:
                installation_ref = f"workspace-installation:{object_id}:{version}"
                nodes.append(
                    {
                        "ref": installation_ref,
                        "kind": "workspace_installation",
                        "parent_ref": publication_ref,
                        "label": f"Workspace installation {version}",
                        "status": "installed",
                        "source_ref": publication_ref,
                    }
                )
                placement_parent = installation_ref
            else:
                placement_parent = publication_ref
            stable_placement = active_project_placement(
                [
                    dict(item)
                    for item in project.get("placements") or []
                    if isinstance(item, Mapping)
                ],
                kind="stable",
            )
            if stable_placement:
                webspace_id = str(
                    _mapping(stable_placement.get("target")).get("webspace_id") or ""
                )
                nodes.append(
                    {
                        "ref": f"placement:{stable_placement['placement_id']}",
                        "kind": "placement",
                        "parent_ref": placement_parent,
                        "label": f"Webspace {webspace_id}",
                        "status": "active",
                        "source_ref": publication_ref,
                    }
                )
        interaction = _mapping(workflow.get("interaction"))
        preview_options = [
            {"kind": item["kind"], "ref": item["ref"], "label": item["preview"]}
            for item in nodes
            if item.get("preview")
        ]
        return {
            "schema": "adaos.builder.process_projection.v1",
            "project_ref": project_ref,
            "workflow_state": state,
            "generation": int(
                description.get("generation")
                or _mapping(workflow.get("governed")).get("generation")
                or 0
            ),
            "nodes": nodes,
            "conversation_focus": interaction.get("conversation_focus"),
            "inspected_ref": interaction.get("inspected_ref"),
            "preview_target": interaction.get("preview_target"),
            "data_mode": str(
                _mapping(workflow.get("data_binding")).get("selected_mode") or "mock"
            ),
            "preview_options": preview_options,
            "allowed_commands": copy.deepcopy(
                description.get("allowed_commands") or []
            ),
            "blockers": copy.deepcopy(description.get("blockers") or []),
        }

    def interaction_frame(
        self,
        object_type: str,
        object_id: str,
        *,
        locale: str | None = None,
    ) -> dict[str, Any]:
        """Project the current workflow into channel-neutral deterministic actions."""

        return self._interaction_frame(self.describe(object_type, object_id), locale=locale)

    def _interaction_frame(self, projection: Mapping[str, Any], *, locale: str | None) -> dict[str, Any]:
        generation = int(projection.get("generation") or 0)
        project_ref = f"{projection['object_type']}:{projection['object_id']}"
        interaction = _mapping(projection.get("interaction"))
        change = _normalize_change(
            projection.get("change") or projection.get("change_set")
        )
        active_phase = str(projection.get("active_phase") or "prototype")
        delivery = _mapping(projection.get("delivery"))
        delivery_status = str(delivery.get("status") or "idle")
        publication = _mapping(projection.get("publication"))
        automation_status = str(
            _mapping(projection.get("automation")).get("status") or "not_started"
        )
        workflow_explanation = _mapping(projection.get("workflow_description"))
        compact_explanation = self._compact_explanation(projection)
        workflow_state = str(compact_explanation.get("state") or "ready")
        canonical_generation = int(workflow_explanation.get("generation") or 0)
        canonical_action_list = [
            dict(item)
            for item in workflow_explanation.get("allowed_commands") or []
            if isinstance(item, Mapping) and str(item.get("command") or "").strip()
        ]
        canonical_priority = {
            "extend_with_prototype_issues": 10,
            "extend_with_automation_issues": 10,
            "plan_prototype_change": 20,
            "plan_automation_change": 20,
            "record_prototype_revision": 30,
            "revise_prototype": 30,
            "accept_prototype": 40,
            "start_automation": 50,
            "retry_automation": 50,
            "request_prototype_derivation": 60,
            "accept_verification": 70,
            "start_trial": 80,
            "accept_trial": 90,
            "reject_trial": 90,
            "begin_publication": 100,
        }
        canonical_action_list.sort(
            key=lambda item: canonical_priority.get(str(item.get("command") or ""), 500)
        )
        canonical_actions = {
            str(item.get("command") or ""): item for item in canonical_action_list
        }

        actions: list[dict[str, Any]] = []
        selected_locale = normalize_builder_locale(locale)

        def add_action(
            command: str,
            label: str,
            risk: str,
            *,
            target_ref: str | None = None,
            presentation: str = "button",
            fallback: str = "compact_action",
            workflow_command: str | None = None,
        ) -> None:
            if workflow_command and workflow_command not in canonical_actions:
                return
            canonical = canonical_actions.get(str(workflow_command or ""))
            canonical_risk = str(
                _mapping((canonical or {}).get("risk")).get("class") or risk
            )
            translated_label = builder_action_label(
                command,
                locale=selected_locale,
                fallback=label,
            )
            actions.append(
                build_builder_action(
                    command,
                    translated_label,
                    canonical_risk,
                    expected_generation=generation,
                    target_ref=target_ref,
                    presentation=presentation,
                    fallback=fallback,
                    workflow_command=workflow_command,
                    workflow_generation=canonical_generation
                    if workflow_command
                    else None,
                    label_ref=builder_action_label_ref(command),
                )
            )

        change_ref = f"change:{change['change_id']}" if change else project_ref
        candidate = _mapping(projection.get("delivery"))
        candidate_id = str(candidate.get("candidate_id") or "").strip()
        candidate_digest = str(
            candidate.get("package_digest") or candidate.get("release_digest") or ""
        ).strip()
        candidate_ref = (
            f"candidate:{candidate_id}@{candidate_digest}"
            if candidate_id and candidate_digest
            else f"candidate:{candidate_id}"
            if candidate_id
            else change_ref
        )
        # This table is presentation-only. Availability and ordering come
        # exclusively from WorkflowDescription.allowed_commands, including
        # role policy, guards, generation, and executor readiness.
        canonical_surface = {
            "plan_prototype_change": (
                "builder.change.plan",
                "Plan change",
                "local_reversible",
                project_ref,
            ),
            "plan_automation_change": (
                "builder.change.plan",
                "Plan change",
                "local_reversible",
                project_ref,
            ),
            "extend_with_prototype_issues": (
                "builder.change.extend",
                "Add requirement",
                "local_reversible",
                change_ref,
            ),
            "extend_with_automation_issues": (
                "builder.change.extend",
                "Add requirement",
                "local_reversible",
                change_ref,
            ),
            "record_prototype_revision": (
                "builder.prototype.edit",
                "Correct prototype",
                "local_reversible",
                change_ref,
            ),
            "revise_prototype": (
                "builder.prototype.edit",
                "Correct prototype",
                "local_reversible",
                change_ref,
            ),
            "accept_prototype": (
                "builder.prototype.approve",
                "Approve prototype",
                "isolated_write",
                change_ref,
            ),
            "start_automation": (
                "builder.implementation.start",
                "Start implementation",
                "isolated_write",
                change_ref,
            ),
            "retry_automation": (
                "builder.implementation.iterate",
                "Continue implementation",
                "isolated_write",
                change_ref,
            ),
            "request_prototype_derivation": (
                "builder.prototype.derive",
                "Return result to prototype",
                "isolated_write",
                change_ref,
            ),
            "accept_verification": (
                "builder.verification.accept",
                "Accept verification",
                "isolated_write",
                change_ref,
            ),
            "start_trial": (
                "builder.trial.prepare",
                "Start trial",
                "trial_activation",
                change_ref,
            ),
            "accept_trial": (
                "builder.trial.accept",
                "Accept trial",
                "workspace_activation",
                candidate_ref,
            ),
            "reject_trial": (
                "builder.trial.reject",
                "Request changes",
                "local_reversible",
                candidate_ref,
            ),
            "begin_publication": (
                "builder.publication.publish",
                "Begin publication",
                "publication",
                candidate_ref,
            ),
        }
        seen_surface_commands: set[str] = set()
        for canonical in canonical_action_list:
            workflow_command = str(canonical.get("command") or "")
            if (
                workflow_command == "retry_automation"
                and workflow_state == "automation_ready"
                and automation_status == "completed"
                and "start_automation" in canonical_actions
            ):
                # An approved amendment after a successful implementation is
                # a successor run of the reviewed plan, not a retry of a failed
                # worker. Both statechart commands can exist in automation_ready,
                # but retry without input cannot execute a completed session.
                continue
            surface = canonical_surface.get(workflow_command)
            if surface is None:
                continue
            surface_command, label, risk, target = surface
            if surface_command == "builder.change.extend" and not change:
                continue
            # A published result starts a fresh Change; it must not expose a
            # stale lifecycle continuation as though publication were Preview.
            if (
                workflow_state == "published"
                and surface_command == "builder.change.plan"
            ):
                continue
            if surface_command in seen_surface_commands:
                continue
            seen_surface_commands.add(surface_command)
            add_action(
                surface_command,
                label,
                risk,
                target_ref=target,
                workflow_command=workflow_command,
            )

        # Project commands live above an individual Change statechart. They
        # remain authoritative Project-aggregate commands and are added only
        # when the aggregate exposes them; they never make a lifecycle
        # transition appear ready.
        project_commands = [
            _mapping(item)
            for item in _mapping(projection.get("project_summary")).get("commands")
            or []
            if isinstance(item, Mapping)
        ]
        if (
            workflow_state != "published"
            and any(
                str(item.get("command") or "") == "builder.change.plan"
                for item in project_commands
            )
            and "builder.change.plan" not in seen_surface_commands
        ):
            add_action(
                "builder.change.plan",
                "Plan new change" if change else "Plan change",
                "local_reversible",
                target_ref=project_ref,
            )

        project = _mapping(projection.get("project"))
        project_placements = [
            dict(item)
            for item in project.get("placements") or []
            if isinstance(item, Mapping)
        ]
        stable_placement = active_project_placement(project_placements, kind="stable")
        trial_placement = active_project_placement(project_placements, kind="trial")
        if workflow_state == "published":
            if stable_placement:
                add_action(
                    "builder.publication.open",
                    "Open published project",
                    "read",
                    target_ref=f"placement:{stable_placement['placement_id']}",
                )
            else:
                add_action(
                    "builder.publication.place",
                    "Place in Webspace",
                    "workspace_activation",
                    target_ref=project_ref,
                )
        elif trial_placement:
            add_action(
                "builder.trial.open",
                "Open trial",
                "read",
                target_ref=f"placement:{trial_placement['placement_id']}",
            )

        preview_options = {
            str(item.get("kind") or ""): dict(item)
            for item in _mapping(projection.get("process")).get("preview_options") or []
            if isinstance(item, Mapping)
        }
        if workflow_state != "published" and "prototype" in preview_options:
            add_action(
                "builder.preview.prototype",
                "Preview prototype",
                "read",
                target_ref=f"prototype:{projection['object_id']}:{_mapping(projection.get('prototype')).get('head_revision') or 'current'}",
            )
        if workflow_state != "published" and "automation" in preview_options:
            add_action(
                "builder.preview.active",
                "Preview implementation",
                "read",
                target_ref=f"implementation:{projection['object_id']}:active",
            )
        if workflow_state != "published" and "trial" in preview_options:
            add_action(
                "builder.preview.trial",
                "Preview trial",
                "read",
                target_ref=str(preview_options["trial"]["label"]),
            )
        if workflow_state != "published" and "publication" in preview_options:
            add_action(
                "builder.preview.publication",
                "Preview publication",
                "read",
                target_ref=f"publication:{projection['object_id']}:{_mapping(projection.get('publication')).get('current_version') or 'current'}",
            )

        # Optional inspection and navigation are deliberately last.  Limited
        # channels therefore retain the primary dependent continuation when
        # their button budget truncates the presentation.
        add_action(
            "builder.process.inspect",
            "Show process",
            "read",
            target_ref=change and f"change:{change['change_id']}" or project_ref,
            presentation="panel",
            fallback="compact_status",
        )
        if workflow_state == "published" and any(
            item.get("command") == "builder.change.plan" for item in project_commands
        ):
            add_action(
                "builder.change.plan",
                "Refine project",
                "local_reversible",
                target_ref=project_ref,
            )
        add_action(
            "builder.project.list", "Show projects", "read", target_ref=project_ref
        )
        if workflow_state == "published" and actions:
            actions[-1]["label"] = (
                "Сменить проект" if selected_locale == "ru" else "Change project"
            )
        if workflow_state != "published":
            add_action(
                "builder.preview.link", "Preview link", "read", target_ref=project_ref
            )
        add_action("builder.help", "Help", "read", target_ref=project_ref)

        views = [
            {"kind": "conversation", "presentation": "primary", "fallback": "messages"},
            {"kind": "process", "presentation": "panel", "fallback": "compact_status"},
            {"kind": "overview", "presentation": "panel", "fallback": "deep_link"},
            {"kind": "artifacts", "presentation": "panel", "fallback": "deep_link"},
            {"kind": "preview", "presentation": "adjacent", "fallback": "deep_link"},
        ]
        # Describe the work a reviewer can check in the application. Scope comes
        # from this Change, including its route, independently of chat history.
        issues = [issue for issue in (change or {}).get("issues", ())
                  if issue.get("status") != "deferred" and issue.get("structural_status") == "active"]
        unfinished = [issue for issue in issues if issue.get("status") != "resolved"]
        # The compact dialogue window must not hide a newly approved amendment
        # behind already resolved requirements. Keep the full authoritative
        # Change for execution and make the bounded read projection explicit.
        visible_issues = issues
        if len(issues) > 8:
            current = unfinished[-8:]
            settled = [issue for issue in issues if issue.get("status") == "resolved"]
            visible_issues = [*current, *settled[:8 - len(current)]]
        requirements = [{"issue_id": issue["issue_id"], "lane": issue["lane"], "status": issue["status"],
                         "title": issue["title"][:180],
                         "acceptance": " · ".join(issue.get("acceptance_criteria", ())[:3])[:480]}
                        for issue in visible_issues]
        from .run_observability import prototype_run_summaries
        prototype_runs = prototype_run_summaries(change)
        prototype = _mapping(projection.get("prototype"))
        review_basis = {}
        prototype_review = "awaiting_decision"
        if not prototype.get("head_revision"):
            prototype_review = "no_revision"
        elif prototype.get("stable"):
            prototype_review = "accepted"
        elif self._initial_prototype_canvas(projection["object_type"], projection["object_id"]):
            prototype_review = "scaffold_only"
        elif prototype.get("acceptance_required"):
            review_basis = self._current_prototype_review(projection["object_type"], projection["object_id"], projection)
            if not review_basis:
                prototype_review = "browser_evidence_required"
        return {
            "schema": BUILDER_INTERACTION_FRAME_SCHEMA,
            "message": localize_builder_explanation(
                compact_explanation,
                locale=selected_locale,
            ),
            "context": {
                "project_ref": project_ref,
                "change_ref": f"change:{change['change_id']}" if change else None,
                "conversation_focus": interaction.get("conversation_focus"),
                "inspected_ref": interaction.get("inspected_ref"),
                "preview_target": interaction.get("preview_target"),
                "prototype_revision": _mapping(projection.get("prototype")).get("head_revision"),
                **({"prototype_review_ref": review_basis["ref"]} if review_basis else {}),
                "candidate_id": candidate_id or None,
            },
            "status": {
                "phase": active_phase,
                "prototype_review": prototype_review,
                **({"prototype_runs": prototype_runs} if prototype_runs else {}),
                **({"prototype_behavior_checks": review_basis["behavior_checks"],
                    "prototype_visual_checks": review_basis["visual_checks"]} if review_basis else {}),
                "development_route": (change or {}).get("route"),
                **({"can_plan_parallel_prototype": True}
                   if _mapping(projection.get("capabilities")).get("can_plan_parallel_prototype") else {}),
                "requirements": requirements,
                "requirement_count": len(issues),
                "open_requirement_count": len(unfinished),
                "omitted_requirement_count": len(issues) - len(requirements),
                "change_brief": (change or {}).get("request", "")[:1000] or None,
                "change": change.get("status") if change else None,
                "gate": change.get("gate") if change else None,
                "implementation": automation_status,
                "delivery": delivery_status,
                "review_feedback": _trial_feedback(delivery.get("decision_observations") or ()),
                "publication_status": publication.get("status"),
                "last_published_version": publication.get("current_version"),
                "data_mode": str(
                    _mapping(projection.get("data_binding")).get("selected_mode")
                    or "mock"
                ),
                "workflow_state": workflow_state,
                "reason": compact_explanation["reason"],
                "next_commands": compact_explanation["next_commands"],
            },
            "actions": actions,
            "views": views,
            "generation": generation,
            "locale_context": builder_surface_locale_context(selected_locale),
        }

    @staticmethod
    def _additional_plan_requirements(change, proposed):
        """Return the checks this review would actually append to the current Change."""
        existing = {}
        recorded_checks = set()
        for issue in change.get("issues") or []:
            if issue.get("structural_status", "active") != "active" or issue.get("status") in {"deferred", "resolved"}:
                continue
            key = (issue.get("lane"), str(issue.get("title") or "").strip().casefold())
            checks = {check.strip() for check in issue.get("acceptance_criteria") or []}
            existing.setdefault(key, set()).update(checks)
            recorded_checks.update((key[0], check) for check in checks)
        additional = []
        for issue in proposed:
            key = (issue["lane"], issue["title"].strip().casefold())
            known = existing.setdefault(key, set())
            checks = []
            for check in issue["acceptance_criteria"]:
                # Models can quote a retained check verbatim as both the title and
                # its sole check. A named second feature can still share this check.
                literal = check.strip()
                copied_as_title = literal == issue["title"].strip() and (key[0], literal) in recorded_checks
                if literal not in known and not copied_as_title:
                    checks.append(check)
                    known.add(literal)
                    recorded_checks.add((key[0], literal))
            if checks:
                additional.append({**issue, "acceptance_criteria": checks})
        return additional

    def conversation_interaction(
        self,
        object_type: str,
        object_id: str,
        *,
        conversation_id: str,
        principal_id: str,
        command_context_id: str,
        prompt: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        locale: str | None = None,
        persist: bool = True,
        reviewed_requirements: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
    ) -> dict[str, Any]:
        """Project the same canonical commands into the shared interaction protocol."""

        projection = self.describe(object_type, object_id)
        selected_locale = normalize_builder_locale(locale)
        frame = self._interaction_frame(projection, locale=selected_locale)
        governed = _mapping(projection.get("governed"))
        workflow_ref = {
            "schema": "adaos.workflow.ref.v1",
            "kind": "workflow",
            "id": str(governed.get("instance_id") or ""),
            "version": str(governed.get("definition_version") or ""),
            "generation": int(governed.get("generation") or 0),
        }
        context_ref = {
            "schema": "adaos.workflow.ref.v1",
            "kind": "view",
            "id": command_context_id,
        }
        input_only = {
            "builder.change.plan",
            "builder.change.extend",
            "builder.prototype.edit",
            "builder.implementation.iterate",
        }
        if reviewed_requirements is not None:
            input_only.difference_update({"builder.change.plan", "builder.change.extend", "builder.implementation.iterate"})
        additions = None
        if reviewed_requirements and "builder.change.extend" in reviewed_requirements:
            additions = self._additional_plan_requirements(
                _mapping(projection.get("change")), reviewed_requirements["builder.change.extend"])

        def target_ref(value: Any) -> dict[str, Any] | None:
            token = str(value or "").strip()
            if not token:
                return None
            kind, separator, identifier = token.partition(":")
            return {
                "schema": "adaos.workflow.ref.v1",
                "kind": kind if separator else "builder_target",
                "id": identifier if separator else token,
            }

        actions: list[dict[str, Any]] = []
        allowed_workflow_commands = {
            row["command"] for row in projection["workflow_description"]["allowed_commands"]
        }
        can_plan_successor = (
            projection["capabilities"]["can_plan_change_set"]
            and any(
                row.get("command") == "builder.change.plan"
                for row in projection["project_summary"]["commands"]
            )
        )
        for index, raw in enumerate(frame.get("actions") or []):
            item = _mapping(raw)
            surface_command = str(item.get("command") or "").strip()
            workflow_command = str(item.get("workflow_command") or "").strip()
            if reviewed_requirements and surface_command in reviewed_requirements:
                action = "plan_change_set" if surface_command == "builder.change.plan" else "change_issues_added"
                issues = additions if surface_command == "builder.change.extend" and additions else reviewed_requirements[surface_command]
                desired = canonical_command(action, projection, {"issues": issues})
                # Planning a successor is admitted by the Project. The current
                # workflow instance is only the signed source precondition.
                # plan_change_set creates a new governed Change instance.
                project_plan = (
                    surface_command == "builder.change.plan"
                    and not workflow_command
                    and (can_plan_successor or (
                        desired == "plan_prototype_change"
                        and projection["capabilities"]["can_plan_parallel_prototype"]
                    ))
                )
                if desired not in allowed_workflow_commands and not project_plan:
                    continue
                workflow_command = desired
            command = (
                workflow_command
                if workflow_command and surface_command not in input_only
                else surface_command
            )
            policy = _mapping(item.get("risk_policy"))
            actions.append(
                {
                    "action_id": f"builder:{index}:{surface_command}",
                    "label": str(item.get("label") or command),
                    "label_ref": str(item.get("label_ref") or "").strip() or None,
                    "command": command,
                    "value": surface_command,
                    "risk": str(item.get("risk") or "read"),
                    "confirmation_required": bool(policy.get("confirmation_required")),
                    "target_ref": target_ref(item.get("target_ref")),
                    "expected_generation": int(item["workflow_generation"] if workflow_command
                        and surface_command not in input_only and item.get("workflow_generation") is not None
                        else governed.get("generation") or 0),
                    "principal_scope": ["user", "transport"],
                    "command_context_ref": context_ref,
                }
            )
        interaction = create_interaction(
            conversation_id=conversation_id,
            owner=principal_id,
            thread_id=command_context_id,
            workflow_ref=workflow_ref,
            prompt=prompt or frame["message"],
            prompt_ref="builder.prompt.current_state",
            locale_context=builder_surface_locale_context(selected_locale),
            input_spec={
                "kind": "choice",
                "required_fields": [],
                "choices": [
                    {
                        "value": str(item["value"]),
                        "label": str(item["label"]),
                        "description": None,
                    }
                    for item in actions
                ],
                "sensitive": False,
            },
            actions=actions,
            persist=persist,
            optional_capabilities=("buttons",),
            fallbacks=("numbered_text", "plain_text", "unsupported"),
            metadata={
                "domain": "builder",
                **({"additional_requirements": additions} if additions is not None else {}),
                "project_ref": f"{projection['object_type']}:{projection['object_id']}",
                "change_ref": frame["context"].get("change_ref"),
                "frame_generation": frame["generation"],
                "prototype_revision": frame["context"].get("prototype_revision"),
                "prototype_review": frame["status"].get("prototype_review"),
                "phase": frame["status"].get("phase"),
                "prototype_review_ref": frame["context"].get("prototype_review_ref"),
                "candidate_id": frame["context"].get("candidate_id"),
                "process_generation": _mapping(projection.get("process")).get(
                    "generation"
                ),
                "workflow_type": str(governed.get("workflow_type") or "builder.change"),
                "surface_commands": {
                    str(item["action_id"]): str(
                        next(
                            (
                                source.get("command")
                                for source in frame.get("actions") or []
                                if isinstance(source, Mapping)
                                and str(source.get("label_ref") or "")
                                == str(item.get("label_ref") or "")
                            ),
                            item["command"],
                        )
                    )
                    for item in actions
                },
                **copy.deepcopy(dict(metadata or {})),
            },
        )
        return interaction

    def conversation_input_interaction(
        self,
        object_type: str,
        object_id: str,
        *,
        surface_command: str,
        conversation_id: str,
        principal_id: str,
        command_context_id: str,
        metadata: Mapping[str, Any] | None = None,
        locale: str | None = None,
    ) -> dict[str, Any]:
        """Create a durable input-required continuation for a Builder affordance."""

        command = str(surface_command or "").strip()
        input_commands = {
            "builder.change.plan",
            "builder.change.extend",
            "builder.prototype.edit",
            "builder.implementation.iterate",
            "builder.publication.place",
        }
        if command not in input_commands:
            raise BuilderWorkflowError(
                f"Builder command does not accept conversational input: {command}"
            )
        projection = self.describe(object_type, object_id)
        selected_locale = normalize_builder_locale(locale)
        frame = self._interaction_frame(projection, locale=selected_locale)
        if not any(
            str(item.get("command") or "") == command
            for item in frame.get("actions") or []
        ):
            raise BuilderWorkflowError(
                f"Builder command is not available in the current state: {command}"
            )
        governed = _mapping(projection.get("governed"))
        workflow_ref = {
            "schema": "adaos.workflow.ref.v1",
            "kind": "workflow",
            "id": str(governed.get("instance_id") or ""),
            "version": str(governed.get("definition_version") or ""),
            "generation": int(governed.get("generation") or 0),
        }
        return create_interaction(
            conversation_id=conversation_id,
            owner=principal_id,
            thread_id=command_context_id,
            workflow_ref=workflow_ref,
            prompt=builder_input_prompt(command, locale=selected_locale),
            prompt_ref=f"builder.prompt.{command.removeprefix('builder.').replace('.', '_')}",
            locale_context=builder_surface_locale_context(selected_locale),
            input_spec={
                "kind": "text",
                "required_fields": ["text"],
                "choices": [],
                "sensitive": False,
            },
            actions=[],
            fallbacks=("plain_text", "unsupported"),
            metadata={
                "domain": "builder",
                "project_ref": f"{projection['object_type']}:{projection['object_id']}",
                "continuation": {
                    "surface_command": command,
                    "expected_generation": int(projection.get("generation") or 0),
                    "workflow_generation": int(governed.get("generation") or 0),
                },
                **copy.deepcopy(dict(metadata or {})),
            },
        )

    def invoke_interaction_response(
        self,
        object_type: str,
        object_id: str,
        response: Mapping[str, Any],
        *,
        actor: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Admit one validated InteractionResponse through the canonical Builder ingress."""

        try:
            invocation = prepare_interaction_invocation(response)
        except ValueError as exc:
            raise BuilderWorkflowError(
                f"Builder interaction invocation is invalid: {exc}"
            ) from exc
        from adaos.services import conversation_store
        from adaos.services.conversation_links import BUILDER_OWNER

        command = invocation["command"]
        interaction = conversation_store.get_interaction(invocation["interaction_ref"]["id"]) or {}
        meta = interaction.get("metadata") or {}
        if interaction.get("owner") == BUILDER_OWNER and meta.get("proposal_digest"):
            # The button confirms the persisted proposal. Its transport supplies no additional work.
            command["input"] = {"confirmed": True} if invocation["confirmation_required"] else {}
            decision = meta["decision_context"]
            if decision.get("project_ref") != f"{object_type}:{object_id}":
                raise BuilderWorkflowError("The reviewed choice belongs to another project")
            if command["command_id"] == "start_automation":
                identity = decision.get("confirmed_technical_application_id")
                if not identity or not invocation["confirmation_required"]:
                    raise BuilderWorkflowError("Starting implementation requires review of the target application")
                command["input"]["confirmed_technical_application_id"] = identity
                if decision.get("execution_budget"):
                    command["input"]["execution_budget"] = copy.deepcopy(decision["execution_budget"])
            if command["command_id"] in {"plan_prototype_change", "plan_automation_change",
                                          "extend_with_prototype_issues", "extend_with_automation_issues"}:
                from adaos.services.builder.dialogue_decisions import reviewed_change_input
                action_id = response["consumed_command"]["action_id"]
                command["input"].update(reviewed_change_input(invocation, decision, action_id))
            if command["command_id"] == "accept_prototype" and decision.get("prototype_review_ref"):
                from adaos.services.context_control import ContextControlService

                current = self.describe(object_type, object_id)
                reference = decision["prototype_review_ref"]
                if self._current_prototype_review(object_type, object_id, current).get("ref") != reference:
                    raise BuilderWorkflowError("The reviewed browser observations changed")
                assessment = ContextControlService(state_dir=self.state_dir).get_artifact(reference)
                command["input"].update(reviewer={"kind": "human", "id": decision["user_ref"]},
                    behavior_checks=assessment["behavior_checks"], visual_checks=assessment["visual_checks"],
                    review_evidence_ref=reference)
        if command["command_id"] in {"accept_trial", "reject_trial", "begin_publication"}:
            target = invocation["target_ref"] or {}
            candidate, separator, digest = str(target.get("id") or "").rpartition("@")
            if target.get("kind") == "candidate" and separator and candidate and digest:
                # This exact identity came from the admitted choice. A candidate may
                # have been replaced between presentation, dispatch and domain execution.
                command["input"].update(expected_candidate_id=candidate, expected_candidate_digest=digest)
            if command["command_id"] == "reject_trial":
                decision = (interaction.get("metadata") or {}).get("decision_context") or {}
                if decision.get("proposal_inputs"):
                    stored = conversation_store.get_interaction_response(invocation["response_ref"]["id"]) or {}
                    action_id = (stored.get("consumed_command") or {}).get("action_id")
                    feedback = decision["proposal_inputs"].get(action_id)
                    if feedback:
                        command["input"]["review_feedback"] = feedback
        return self._invoke_prepared_command(
            object_type,
            object_id,
            invocation,
            actor=actor,
            metadata=metadata,
        )

    def invoke_command(
        self,
        object_type: str,
        object_id: str,
        command: str,
        *,
        actor: str,
        idempotency_key: str,
        input_value: Mapping[str, Any] | None = None,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Invoke an SDK command through the same normalized ingress as chat."""

        if str(command or "").strip() in {
            "builder.project.archive",
            "builder.project.restore",
        }:
            return self._invoke_project_lifecycle_command(
                object_type,
                object_id,
                str(command).strip(),
                actor=actor,
                idempotency_key=idempotency_key,
                input_value=input_value,
            )

        current = self.describe(object_type, object_id)
        canonical = _mapping(current.get("governed"))
        command_projection = next(
            (
                _mapping(item)
                for item in _mapping(current.get("workflow_description")).get(
                    "allowed_commands"
                )
                or []
                if isinstance(item, Mapping)
                and str(item.get("command") or "") == str(command)
            ),
            {},
        )
        if not command_projection:
            blocked = next(
                (
                    _mapping(item)
                    for item in _mapping(current.get("workflow_description")).get(
                        "blocked_commands"
                    )
                    or []
                    if isinstance(item, Mapping)
                    and str(item.get("command") or "") == str(command)
                ),
                {},
            )
            raise BuilderWorkflowError(
                f"Builder command is unavailable: {command} "
                f"({blocked.get('reason_code') or 'command_not_allowed'})"
            )
        risk = _mapping(command_projection.get("risk"))
        invocation = prepare_sdk_invocation(
            workflow_type=str(canonical.get("workflow_type") or ""),
            instance_ref={
                "schema": "adaos.workflow.ref.v1",
                "kind": "workflow",
                "id": str(canonical.get("instance_id") or ""),
                "version": str(canonical.get("definition_version") or ""),
                "generation": int(canonical.get("generation") or 0),
                "digest": str(canonical.get("definition_digest") or "").strip() or None,
            },
            actor_id=actor,
            command_id=command,
            expected_generation=int(canonical.get("generation") or 0),
            idempotency_key=idempotency_key,
            input_value=input_value,
            target_ref=_mapping(current.get("workflow_description")).get("target"),
            context_ref={
                "schema": "adaos.workflow.ref.v1",
                "kind": "command_context",
                "id": f"sdk:{object_type}:{object_id}",
            },
            risk=str(risk.get("class") or "read"),
            confirmation_required=str(risk.get("confirmation") or "none") != "none",
        )
        return self._invoke_prepared_command(
            object_type,
            object_id,
            invocation,
            actor=actor,
            metadata=metadata,
        )

    @staticmethod
    def _project_has_development_evidence(workflow: Mapping[str, Any]) -> bool:
        project = _mapping(workflow.get("project"))
        prototype = _mapping(workflow.get("prototype"))
        automation = _mapping(workflow.get("automation"))
        delivery = _mapping(workflow.get("delivery"))
        publication = _mapping(workflow.get("publication"))
        return bool(
            project.get("changes")
            or project.get("placements")
            or project.get("candidate_ref")
            or prototype.get("acceptance")
            or bool(prototype.get("stable"))
            or str(automation.get("status") or "not_started") != "not_started"
            or int(automation.get("iteration") or 0) != 0
            or str(delivery.get("status") or "idle") != "idle"
            or str(delivery.get("candidate_id") or "").strip()
            or str(publication.get("status") or "not_started") != "not_started"
            or str(publication.get("current_version") or "").strip()
        )

    def _invoke_project_lifecycle_command(
        self,
        object_type: str,
        object_id: str,
        command: str,
        *,
        actor: str,
        idempotency_key: str,
        input_value: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        """Archive or restore a DEV Project through a fenced, audited command."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        if kind != "project":
            raise BuilderWorkflowError(
                "Builder Project lifecycle commands require a project target"
            )
        command_input = _mapping(input_value)
        confirmed_identity = str(
            command_input.get("confirmed_technical_application_id") or ""
        ).strip()
        if confirmed_identity != project_id:
            raise BuilderWorkflowError(
                "exact technical Application id confirmation is required: "
                f"{project_id}"
            )
        if command == "builder.project.archive" and command_input.get("confirmed") is not True:
            raise BuilderWorkflowError("explicit Project archive confirmation is required")
        key = str(idempotency_key or "").strip()
        if not key or len(key) > 300:
            raise BuilderWorkflowError(
                "Builder Project lifecycle command requires a bounded idempotency key"
            )
        try:
            expected_project_generation = int(
                command_input["expected_project_generation"]
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise BuilderWorkflowError(
                "expected_project_generation is required"
            ) from exc
        if expected_project_generation < 0:
            raise BuilderWorkflowError(
                "expected_project_generation must be non-negative"
            )
        reason = str(command_input.get("reason") or "").strip()
        if len(reason) > 1000:
            raise BuilderWorkflowError("Project lifecycle reason exceeds 1000 characters")
        input_digest = _stable_digest(
            {
                "command": command,
                "project_id": project_id,
                "expected_project_generation": expected_project_generation,
                "confirmed_technical_application_id": confirmed_identity,
                "confirmed": command_input.get("confirmed") is True,
                "require_no_development_evidence": command_input.get(
                    "require_no_development_evidence", True
                )
                is not False,
                "reason": reason,
            }
        )
        changed_at = _now()
        duplicate_receipt: dict[str, Any] | None = None
        receipt: dict[str, Any] | None = None
        with _LOCK:
            state = self._read_state(kind, project_id)
            receipts = [
                dict(item)
                for item in state.get("project_command_receipts") or []
                if isinstance(item, Mapping)
            ]
            existing = next(
                (
                    item
                    for item in receipts
                    if str(item.get("idempotency_key") or "") == key
                ),
                None,
            )
            if existing is not None:
                if (
                    str(existing.get("command") or "") != command
                    or str(existing.get("input_digest") or "") != input_digest
                ):
                    raise BuilderWorkflowError(
                        "Project lifecycle idempotency key was reused with another intent"
                    )
                duplicate_receipt = {**existing, "duplicate": True}
            else:
                archived_before = bool(state.get("archived"))
                target_archived = command == "builder.project.archive"
                workflow = self._normalized_workflow(
                    state, object_type=kind, object_id=project_id
                )
                project = _mapping(workflow.get("project"))
                current_project_generation = int(project.get("generation") or 0)
                if current_project_generation != expected_project_generation:
                    raise BuilderWorkflowError(
                        "stale Builder Project generation: expected "
                        f"{expected_project_generation}, current {current_project_generation}"
                    )
                if archived_before == target_archived:
                    outcome = "already_archived" if target_archived else "already_active"
                else:
                    if target_archived and command_input.get(
                        "require_no_development_evidence", True
                    ) is not False:
                        evidence_refs: list[str] = []
                        if self._project_has_development_evidence(workflow):
                            evidence_refs.append(f"project:{project_id}")
                        manifest_path = self.project_root(kind, project_id) / "project.yaml"
                        try:
                            manifest = yaml.safe_load(
                                manifest_path.read_text(encoding="utf-8-sig")
                            ) or {}
                        except (OSError, ValueError, yaml.YAMLError) as exc:
                            raise BuilderWorkflowError(
                                "cannot verify Project components before archive"
                            ) from exc
                        for component_ref in _project_component_refs_from_manifest(
                            manifest if isinstance(manifest, Mapping) else {}
                        ):
                            component_kind, separator, component_id = component_ref.partition(":")
                            if separator != ":" or component_kind not in {"scenario", "skill"}:
                                continue
                            component_state = self._read_state(component_kind, component_id)
                            component_workflow = _mapping(component_state.get("workflow"))
                            if component_workflow and self._project_has_development_evidence(
                                component_workflow
                            ):
                                evidence_refs.append(component_ref)
                        if evidence_refs:
                            raise BuilderWorkflowError(
                                "Project archive requires no development evidence; found: "
                                + ", ".join(sorted(set(evidence_refs)))
                            )
                    state["archived"] = target_archived
                    workflow["generation"] = int(workflow.get("generation") or 0) + 1
                    project = normalize_project(
                        project,
                        object_type=kind,
                        object_id=project_id,
                        archived=target_archived,
                        workflow=workflow,
                        title=str(_mapping(project.get("identity")).get("title") or project_id),
                        description=str(
                            _mapping(project.get("identity")).get("description") or ""
                        )
                        or None,
                        now=changed_at,
                    )
                    project["generation"] = current_project_generation + 1
                    lifecycle = _mapping(project.get("lifecycle"))
                    lifecycle["reason"] = reason or (
                        "empty_or_erroneous_project"
                        if target_archived
                        else "project_restored"
                    )
                    project["lifecycle"] = lifecycle
                    workflow["project"] = project
                    workflow["updated_at"] = changed_at
                    history = [
                        dict(item)
                        for item in workflow.get("history") or []
                        if isinstance(item, Mapping)
                    ]
                    history.append(
                        {
                            "generation": workflow["generation"],
                            "action": "project_archived"
                            if target_archived
                            else "project_restored",
                            "actor": str(actor or "builder"),
                            "reason": lifecycle["reason"],
                            "at": changed_at,
                            "metadata": {
                                "command": command,
                                "idempotency_key": key,
                                "technical_application_id": project_id,
                                "input_digest": input_digest,
                            },
                        }
                    )
                    workflow["history"] = history[-_MAX_HISTORY:]
                    state["workflow"] = workflow
                    state["workflow_state"] = workflow.get("active_phase")
                    state["updated_at"] = changed_at
                    outcome = "archived" if target_archived else "restored"
                receipt = {
                    "schema": "adaos.builder.project_command_receipt.v1",
                    "command": command,
                    "idempotency_key": key,
                    "input_digest": input_digest,
                    "project_ref": f"project:{project_id}",
                    "technical_application_id": project_id,
                    "actor_ref": str(actor or "builder"),
                    "outcome": outcome,
                    "archived": target_archived,
                    "project_generation_before": current_project_generation,
                    "project_generation_after": int(project.get("generation") or 0),
                    "recorded_at": changed_at,
                    "duplicate": False,
                }
                receipts.append(receipt)
                state["project_command_receipts"] = receipts[-100:]
                self._write_state(kind, project_id, state)

        projection = self.describe(kind, project_id)
        receipt = duplicate_receipt or receipt
        if receipt is None:  # Defensive: every successful branch records a receipt.
            raise BuilderWorkflowError("Project lifecycle command produced no receipt")
        if callable(self.event_sink):
            self.event_sink(projection)
        return {
            "ok": True,
            "receipt": copy.deepcopy(receipt),
            "workflow": projection,
        }

    def _invoke_prepared_command(
        self,
        object_type: str,
        object_id: str,
        invocation: Mapping[str, Any],
        *,
        actor: str,
        metadata: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        command_record = _mapping(invocation.get("command"))
        command = str(command_record.get("command_id") or "").strip()
        from adaos.sdk.builder import lifecycle as builder_lifecycle

        current = self.describe(object_type, object_id)
        canonical = _mapping(current.get("governed"))
        instance_ref = _mapping(command_record.get("instance_ref"))
        if str(instance_ref.get("id") or "") != str(canonical.get("instance_id") or ""):
            raise BuilderWorkflowError("Builder command targets another workflow instance")
        if str(command_record.get("actor_ref", {}).get("id") or "") != str(actor or ""):
            raise BuilderWorkflowError("Builder command actor differs from the verified caller")
        expected = int(command_record.get("expected_generation") or 0)
        if int(canonical.get("generation") or 0) != expected:
            raise BuilderWorkflowError(
                f"stale Builder interaction command: expected {expected}, current {int(canonical.get('generation') or 0)}"
            )
        if command in builder_lifecycle.ACTIVITY_COMMANDS:
            result = builder_lifecycle.invoke_activity_command(
                command,
                object_type,
                object_id,
                actor=actor,
                idempotency_key=str(
                    command_record.get("idempotency_key") or ""
                ).strip(),
                input_value=_mapping(command_record.get("input")),
                metadata={
                    **dict(metadata or {}),
                    "conversation_id": invocation.get("conversation_id"),
                },
            )
            output = dict(result)
            output.setdefault("ok", True)
            output.setdefault("workflow", self.describe(object_type, object_id))
            output["invocation"] = copy.deepcopy(dict(invocation))
            return output
        prototype = _mapping(current.get("prototype"))
        if command == "accept_prototype" and bool(
            prototype.get("acceptance_required")
        ):
            command_input = _mapping(command_record.get("input"))
            if command_input.get("confirmed") is not True:
                raise BuilderWorkflowError(
                    "explicit Prototype acceptance confirmation is required"
                )
            reviewer = _mapping(command_input.get("reviewer"))
            behavior_checks = command_input.get("behavior_checks")
            visual_checks = command_input.get("visual_checks")
            if not reviewer:
                raise BuilderWorkflowError(
                    "strict Prototype acceptance requires reviewer evidence"
                )
            if not isinstance(behavior_checks, (list, tuple)) or not isinstance(
                visual_checks, (list, tuple)
            ):
                raise BuilderWorkflowError(
                    "strict Prototype acceptance requires behavior and visual evidence"
                )
            result = self.accept_prototype(
                object_type,
                object_id,
                reviewer=reviewer,
                review_evidence_ref=command_input.get("review_evidence_ref"),
                behavior_checks=[
                    dict(item) for item in behavior_checks if isinstance(item, Mapping)
                ],
                visual_checks=[
                    dict(item) for item in visual_checks if isinstance(item, Mapping)
                ],
                acceptance_id=(
                    str(command_input.get("acceptance_id") or "").strip() or None
                ),
                actor=actor,
                expected_generation=int(current.get("generation") or 0),
                domain_packs=(
                    [str(item) for item in command_input.get("domain_packs") or []]
                    if isinstance(command_input.get("domain_packs"), (list, tuple))
                    else None
                ),
            )
            result["invocation"] = copy.deepcopy(dict(invocation))
            return result
        action = legacy_action_for_command(command)
        if action is None:
            raise BuilderWorkflowError(
                f"Builder command has no compatibility activity adapter: {command}"
            )
        details = {
            **dict(metadata or {}),
            **_mapping(command_record.get("input")),
            "idempotency_key": str(command_record.get("idempotency_key") or "").strip(),
            "workflow_invocation_id": invocation.get("invocation_id"),
            "interaction_response_id": _mapping(invocation.get("response_ref")).get(
                "id"
            ),
        }
        if command == "plan_prototype_change" and current["capabilities"]["can_plan_parallel_prototype"]:
            details["parallel"] = True
            details["parallel_from_task"] = current["automation"]["head_task_id"]
        result = self.transition(
            object_type,
            object_id,
            action,
            actor=actor,
            metadata=details,
            expected_generation=int(current.get("generation") or 0),
        )
        result["invocation"] = copy.deepcopy(dict(invocation))
        return result

    def update_interaction_context(
        self,
        object_type: str,
        object_id: str,
        updates: Mapping[str, Any],
        *,
        expected_generation: int,
    ) -> dict[str, Any]:
        """Update focus, inspection, or Preview independently with optimistic locking."""

        allowed = {"conversation_focus", "inspected_ref", "preview_target"}
        unknown = set(updates) - allowed
        if unknown:
            raise BuilderWorkflowError(
                f"unsupported Builder interaction fields: {', '.join(sorted(unknown))}"
            )
        if not updates:
            raise BuilderWorkflowError(
                "at least one Builder interaction field is required"
            )
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            current_generation = int(workflow.get("generation") or 0)
            if current_generation != int(expected_generation):
                raise BuilderWorkflowError(
                    f"stale Builder action generation: expected {expected_generation}, current {current_generation}"
                )
            interaction = _mapping(workflow.get("interaction"))
            previous_interaction = copy.deepcopy(interaction)
            for key, value in updates.items():
                token = str(value or "").strip()
                if len(token) > 300:
                    raise BuilderWorkflowError(f"{key} exceeds 300 characters")
                interaction[key] = token or None
            if not interaction.get("conversation_focus"):
                interaction["conversation_focus"] = f"{kind}:{project_id}"
            workflow["interaction"] = interaction
            unchanged = interaction == previous_interaction
            conversation_focus = str(interaction.get("conversation_focus") or "")
            if not unchanged and conversation_focus.startswith("change:"):
                change_id = conversation_focus.split(":", 1)[1]
                try:
                    workflow["project"] = set_focus(
                        _mapping(workflow.get("project")),
                        "default",
                        change_id,
                    )
                except ValueError as exc:
                    raise BuilderWorkflowError(str(exc)) from exc
                portfolio = normalize_portfolio(
                    workflow.get("change_portfolio"), workflow
                )
                record = portfolio.get(change_id)
                if not isinstance(record, Mapping):
                    raise BuilderWorkflowError(
                        f"Builder Change state is unavailable: {change_id}"
                    )
                restore_compatibility_record(workflow, record)
                workflow["change_portfolio"] = portfolio
            if not unchanged:
                workflow["generation"] = current_generation + 1
                workflow["updated_at"] = _now()
                state["workflow"] = workflow
                state["updated_at"] = workflow["updated_at"]
                self._write_state(kind, project_id, state)
        projection = self.describe(kind, project_id)
        if not unchanged and callable(self.event_sink):
            self.event_sink(projection)
        return {
            "ok": True,
            "workflow": projection,
            "interaction_frame": self.interaction_frame(kind, project_id),
        }

    def transition(
        self,
        object_type: str,
        object_id: str,
        action: str,
        *,
        actor: str = "builder",
        reason: str | None = None,
        metadata: Mapping[str, Any] | None = None,
        expected_generation: int | None = None,
        _prototype_publication_ref: str | None = None,
        _generation_success: object | None = None,
    ) -> dict[str, Any]:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        action_token = str(action or "").strip().lower()
        details = dict(metadata or {})
        changed_at = _now()
        prepared_publication = None
        generation_success = None
        if _generation_success is not None:
            from .generation_success import admitted_success

            generation_success = admitted_success(
                _generation_success, self, _prototype_publication_ref
            )
        with _LOCK:
            state = self._read_state(kind, project_id)
            if bool(state.get("archived")):
                raise BuilderWorkflowError("archived projects cannot change workflow")
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            originating_change_id = str(
                details.get("originating_change_id") or ""
            ).strip()
            scoped_original_record: dict[str, Any] | None = None
            if originating_change_id and action_token != "plan_change_set":
                current = _normalize_change(
                    workflow.get("change") or workflow.get("change_set")
                )
                current_id = str((current or {}).get("change_id") or "")
                if current_id != originating_change_id:
                    portfolio = normalize_portfolio(
                        workflow.get("change_portfolio"), workflow
                    )
                    target_record = portfolio.get(originating_change_id)
                    if not isinstance(target_record, Mapping):
                        raise BuilderWorkflowError(
                            f"originating Builder Change is unavailable: {originating_change_id}"
                        )
                    scoped_original_record = capture_compatibility_record(workflow)
                    restore_compatibility_record(workflow, target_record)
                    workflow["change_portfolio"] = portfolio
            parallel_plan = (
                bool(details.get("parallel")) and action_token == "plan_change_set"
            )
            if task_id := details.get("parallel_from_task"):
                if not parallel_plan or self._waiting_for_core_task(kind, project_id, workflow) != task_id:
                    raise BuilderWorkflowError("The Automation task is no longer waiting for Core")
            current_change = _normalize_change(
                workflow.get("change") or workflow.get("change_set")
            )
            if action_token in {"change_issues_added", "plan_change_set"} and details.get("source_message_ids"):
                from .discussion import is_reviewed_prototype_intake_replay
                from .semantic_request_scope import matches_reviewed_edit_intake

                reviewed_edit = current_change and actor == "builder.prototype_intake" and matches_reviewed_edit_intake(
                    f"{kind}:{project_id}", f"change:{current_change['change_id']}",
                    details["source_message_ids"], details.get("request"),
                )
                if reviewed_edit or is_reviewed_prototype_intake_replay(workflow, details):
                    # A compatibility prototype executor can register intake
                    # while carrying out a signed plan. It must not split,
                    # duplicate or supersede requirements already admitted by
                    # that same decision.
                    return {"ok": True, "action": "already_registered", "duplicate": True,
                            "updated_change_id": current_change["change_id"],
                            "workflow": self.describe(kind, project_id)}
            if (
                parallel_plan
                and current_change
                and str(current_change.get("status") or "")
                not in _CHANGE_SET_TERMINAL_STATES
            ):
                if details.get("parallel_from_task"):
                    # The exact worker turn ended at a Core dependency. The
                    # Change remains open and releases its active source write.
                    workflow["project"] = finish_mutation(
                        _mapping(workflow.get("project")), current_change["change_id"], now=changed_at
                    )
                portfolio = normalize_portfolio(
                    workflow.get("change_portfolio"), workflow
                )
                current_record = capture_compatibility_record(workflow)
                if current_record:
                    portfolio[current_record["change_id"]] = current_record
                workflow["change_portfolio"] = portfolio
                workflow["change"] = None
                workflow["change_set"] = None
                workflow["context_packet"] = None
                workflow["governed"] = None
                workflow["pending_transition"] = None
                workflow["active_phase"] = "prototype"
                workflow["prototype"] = {
                    **_mapping(workflow.get("prototype")),
                    "status": "working",
                    "stable": False,
                    "acceptance": None,
                }
                workflow["automation"] = {
                    "status": "not_started",
                    "iteration": 0,
                    "source_prototype_revision": _mapping(
                        workflow.get("prototype")
                    ).get("head_revision"),
                }
                workflow["delivery"] = {"status": "idle"}
            if expected_generation is not None and int(
                workflow.get("generation") or 0
            ) != int(expected_generation):
                raise BuilderWorkflowError(
                    f"stale Builder action generation: expected {expected_generation}, "
                    f"current {int(workflow.get('generation') or 0)}"
                )
            publication_before = copy.deepcopy(_mapping(workflow.get("prototype")))
            if _prototype_publication_ref is not None:
                from .prototype_publications import PrototypePublications

                if (
                    action_token != "prototype_revision_recorded"
                    or kind != "scenario"
                    or expected_generation is None
                ):
                    raise BuilderWorkflowError(
                        "Prepared publication requires an exact scenario revision commit"
                    )
                current_change = _normalize_change(
                    workflow.get("change") or workflow.get("change_set")
                )
                if (
                    not current_change
                    or current_change.get("status") in _CHANGE_SET_TERMINAL_STATES
                ):
                    raise BuilderWorkflowError(
                        "Prepared publication requires an active Change"
                    )
                prepared_publication = PrototypePublications(self.state_dir).admit(
                    _prototype_publication_ref,
                    project_ref=f"{kind}:{project_id}",
                    revision=str(details.get("revision") or ""),
                    base_revision=publication_before.get("head_revision"),
                    previous_publication_ref=publication_before.get("publication_ref"),
                    change_id=current_change["change_id"],
                    workflow=self,
                )
                details["prototype_publication_ref"] = _prototype_publication_ref
                details["output_refs"] = list(
                    dict.fromkeys(
                        [
                            *(details.get("output_refs") or []),
                            f"ui_revision:{details['revision']}",
                            _prototype_publication_ref,
                        ]
                    )
                )
                details["evidence_refs"] = list(
                    dict.fromkeys(
                        [
                            *(details.get("evidence_refs") or []),
                            prepared_publication["preparation"]["preparation_id"],
                            prepared_publication["materialization"][
                                "materialization_id"
                            ],
                        ]
                    )
                )
            elif (
                action_token == "prototype_revision_recorded"
                and publication_before.get("publication_ref")
            ):
                raise BuilderWorkflowError(
                    "Committed publication cannot use compatibility revision recording"
                )
            if action_token in {"automation_started", "handoff_to_automation"}:
                mapping_report = implementation_mapping_report(
                    _mapping(workflow.get("data_binding"))
                )
                if not bool(mapping_report.get("ready")):
                    missing = ", ".join(mapping_report.get("missing") or [])
                    raise BuilderWorkflowError(
                        f"Prototype data contracts require implementation mappings: {missing}"
                    )
                if bool(_mapping(workflow.get("prototype")).get("acceptance_required")):
                    self.require_current_prototype_acceptance(kind, project_id)
            if action_token == "stabilize_prototype" and self._initial_prototype_canvas(kind, project_id):
                raise BuilderWorkflowError("Create the first working prototype before reviewing the initial canvas")
            if action_token == "stabilize_prototype" and (
                _mapping(workflow.get("prototype")).get("acceptance_required")
                or bool(_mapping(details.get("acceptance")))
            ):
                if details.get("review_evidence_ref") and details["review_evidence_ref"] != (
                        _mapping(workflow.get("prototype")).get("review_evidence") or {}).get("ref"):
                    raise BuilderWorkflowError("New prototype checks arrived before the verdict was committed")
                details["acceptance"] = self._admit_current_prototype_acceptance(
                    kind,
                    project_id,
                    workflow,
                    details.get("acceptance")
                    if isinstance(details.get("acceptance"), Mapping)
                    else None,
                    retain_source=True,
                )
            mutation_started = False
            mutation_change_id = str(
                (
                    _normalize_change(
                        workflow.get("change") or workflow.get("change_set")
                    )
                    or {}
                ).get("change_id")
                or ""
            )
            if mutation_change_id and action_token in {
                *_PROJECT_MUTATION_START_ACTIONS,
                *_PROJECT_ATOMIC_MUTATION_ACTIONS,
            }:
                project = _mapping(workflow.get("project"))
                summary = next(
                    (
                        item
                        for item in project.get("changes") or []
                        if isinstance(item, Mapping)
                        and item.get("change_id") == mutation_change_id
                    ),
                    None,
                )
                if not isinstance(summary, Mapping):
                    raise BuilderWorkflowError(
                        "Builder Project does not contain the focused Change"
                    )
                try:
                    workflow["project"] = begin_mutation(
                        project,
                        mutation_change_id,
                        expected_project_generation=int(
                            details.get("expected_project_generation")
                            if details.get("expected_project_generation") is not None
                            else project.get("generation") or 0
                        ),
                        expected_base_generation=int(
                            details.get("expected_base_generation")
                            if details.get("expected_base_generation") is not None
                            else summary.get("base_generation") or 0
                        ),
                        now=changed_at,
                    )
                except BuilderProjectError as exc:
                    raise BuilderWorkflowError(str(exc)) from exc
                mutation_started = True
            specification_merge = None
            specification_change = _normalize_change(workflow.get("change")) or {}
            delta = _mapping(specification_change.get("specification_delta"))
            accepted_stage = {
                "stabilize_prototype": "prototype",
                "checkpoint_recorded": "automation",
            }.get(action_token)
            if delta and accepted_stage:
                acceptance_ref = str(
                    _mapping(details.get("acceptance")).get("acceptance_id") or ""
                )
                if accepted_stage == "automation" and details.get("package_digest"):
                    acceptance_ref = f"checkpoint:{details.get('change_id')}:{details['package_digest']}"
                if acceptance_ref:
                    try:
                        specification_merge = apply_delta(
                            workflow["application_specification"],
                            delta,
                            stage=accepted_stage,
                            evidence_ref=acceptance_ref,
                        )
                    except ValueError as exc:
                        raise BuilderWorkflowError(str(exc)) from exc
            before = {
                "active_phase": workflow["active_phase"],
                "prototype_status": workflow["prototype"].get("status"),
                "automation_status": workflow["automation"].get("status"),
                "delivery_status": workflow["delivery"].get("status"),
                "publication_status": workflow["publication"].get("status"),
                "change_set_status": (workflow.get("change_set") or {}).get("status"),
                "change_set_gate": (workflow.get("change_set") or {}).get("gate"),
            }
            governed_decision = None
            if (
                action_token == "plan_change_set"
                or workflow.get("change")
                or workflow.get("change_set")
            ):
                definition = self._governed_definition()
                idempotency_key = str(details.get("idempotency_key") or "").strip()
                delivery = _mapping(workflow.get("delivery"))
                governed = _mapping(workflow.get("governed"))
                trial_run_id = f"candidate:{project_id}:activate"
                if (
                    action_token == "candidate_preparation_started"
                    and details.get("run_id") == trial_run_id
                    and delivery.get("package_digest")
                    and idempotency_key == f"{trial_run_id}:{delivery['package_digest']}"
                ):
                    if delivery.get("status") == "activating":
                        raise BuilderWorkflowError("Trial activation is already in progress")
                    if governed.get("state") == "trial_ready" and delivery.get("status") == "checkpoint":
                        # The installed Builder uses a package-scoped key. A newly
                        # admitted attempt needs its own transition receipt while
                        # Forge still reconciles the original source operation.
                        idempotency_key = f"{idempotency_key}:admission:{governed['generation']}"
                governed_decision = admit_legacy_transition(
                    workflow,
                    action_token,
                    details,
                    project_ref=f"{kind}:{project_id}",
                    actor=str(actor or "builder"),
                    idempotency_key=idempotency_key
                    or f"legacy:{kind}:{project_id}:{int(workflow.get('generation') or 0)}:{action_token}",
                    now=changed_at,
                    definition=definition,
                    package_digest=self._active_package_digest,
                    binding_digest=self._active_binding_digest,
                )
                if governed_decision is not None and not bool(
                    governed_decision.get("accepted")
                ):
                    raise BuilderWorkflowError(
                        "canonical Builder transition rejected: "
                        f"{governed_decision.get('reason_code') or 'transition_not_allowed'}"
                    )
                if (
                    governed_decision is not None
                    and str(governed_decision.get("status") or "") == "duplicate"
                ):
                    # The canonical ledger is authoritative for idempotency.
                    # Applying the compatibility mutation again can move the
                    # two projections to different states after an explicit
                    # reconciliation cycle. A duplicate therefore remains a
                    # strict no-op across the entire compound transaction.
                    projection = self.describe(kind, project_id)
                    return {
                        "ok": True,
                        "action": action_token,
                        "duplicate": True,
                        "updated_change_id": originating_change_id
                        or mutation_change_id
                        or None,
                        "workflow": projection,
                    }
            self._apply_transition(
                workflow,
                action_token,
                details,
                changed_at=changed_at,
                project_id=project_id,
            )
            if prepared_publication is not None:
                workflow["prototype"].update(
                    {
                        "publication_ref": _prototype_publication_ref,
                        "preparation_ref": prepared_publication["preparation"][
                            "preparation_id"
                        ],
                        "materialization_ref": prepared_publication["materialization"][
                            "materialization_id"
                        ],
                    }
                )
            elif publication_before.get("publication_ref") and any(
                _mapping(workflow.get("prototype")).get(key)
                != publication_before.get(key)
                for key in (
                    "head_revision",
                    "publication_ref",
                    "preparation_ref",
                    "materialization_ref",
                )
            ):
                raise BuilderWorkflowError(
                    "Committed publication head cannot change through compatibility actions"
                )
            if governed_decision is not None:
                workflow["governed"] = copy.deepcopy(governed_decision["after"])
            workflow["generation"] = int(workflow.get("generation") or 0) + 1
            workflow["updated_at"] = changed_at
            if generation_success is not None:
                from .generation_success import record_success

                record_success(
                    workflow,
                    generation_success,
                    changed_at=changed_at,
                    publication_ref=_prototype_publication_ref,
                )
            else:
                self._record_transition_run(
                    workflow,
                    action=action_token,
                    actor=str(actor or "builder"),
                    metadata=details,
                    changed_at=changed_at,
                    project_ref=f"{kind}:{project_id}",
                )
            if specification_merge:
                workflow["application_specification"], merged_delta = (
                    specification_merge
                )
                workflow["change"]["specification_delta"] = merged_delta
                workflow["change_set"] = _change_set_compatibility(workflow["change"])
            portfolio = normalize_portfolio(workflow.get("change_portfolio"), workflow)
            workflow["change_portfolio"] = portfolio
            previous_project = _mapping(workflow.get("project"))
            manifest_metadata = self._project_manifest_metadata(kind, project_id)
            project = normalize_project(
                previous_project,
                object_type=kind,
                object_id=project_id,
                archived=False,
                workflow=workflow,
                title=manifest_metadata["title"],
                description=manifest_metadata["description"],
                now=changed_at,
            )
            project["generation"] = int(previous_project.get("generation") or 0) + 1
            current_after = _normalize_change(
                workflow.get("change") or workflow.get("change_set")
            )
            if current_after:
                focus = _mapping(project.get("focus_by_context"))
                focus["default"] = current_after["change_id"]
                project["focus_by_context"] = focus
            finish_policy = _PROJECT_MUTATION_FINISH_ACTIONS.get(action_token)
            if mutation_change_id and (
                finish_policy is not None
                or mutation_started
                and action_token in _PROJECT_ATOMIC_MUTATION_ACTIONS
            ):
                outcome_unknown, advance_base = finish_policy or (False, True)
                try:
                    project = finish_mutation(
                        project,
                        mutation_change_id,
                        outcome_unknown=outcome_unknown,
                        advance_base=advance_base,
                        now=changed_at,
                    )
                except BuilderProjectError as exc:
                    raise BuilderWorkflowError(str(exc)) from exc
                current_change_value = _normalize_change(
                    workflow.get("change") or workflow.get("change_set")
                )
                target_summary = next(
                    (
                        item
                        for item in project.get("changes") or []
                        if isinstance(item, Mapping)
                        and item.get("change_id") == mutation_change_id
                    ),
                    None,
                )
                if current_change_value and isinstance(target_summary, Mapping):
                    current_change_value["base_generation"] = int(
                        target_summary.get("base_generation") or 0
                    )
                    current_change_value["affected_refs"] = list(
                        target_summary.get("affected_refs") or []
                    )
                    workflow["change"] = current_change_value
                    workflow["change_set"] = _change_set_compatibility(
                        current_change_value
                    )
                    workflow["change_portfolio"] = normalize_portfolio(
                        workflow.get("change_portfolio"), workflow
                    )
            workflow["project"] = project
            after = {
                "active_phase": workflow["active_phase"],
                "prototype_status": workflow["prototype"].get("status"),
                "automation_status": workflow["automation"].get("status"),
                "delivery_status": workflow["delivery"].get("status"),
                "publication_status": workflow["publication"].get("status"),
                "change_set_status": (workflow.get("change_set") or {}).get("status"),
                "change_set_gate": (workflow.get("change_set") or {}).get("gate"),
            }
            history_details = copy.deepcopy(details)
            acceptance = _mapping(history_details.get("acceptance"))
            if acceptance:
                history_details["acceptance"] = {
                    "acceptance_id": acceptance.get("acceptance_id"),
                    "revision": acceptance.get("revision"),
                    "digest": acceptance.get("digest"),
                }
            history = list(workflow.get("history") or [])
            history.append(
                {
                    "generation": workflow["generation"],
                    "action": action_token,
                    "actor": str(actor or "builder"),
                    "reason": str(reason or "").strip() or None,
                    "at": changed_at,
                    "before": before,
                    "after": after,
                    "metadata": history_details,
                    "canonical": {
                        "command": governed_decision.get("command"),
                        "transition_id": governed_decision.get("transition_id"),
                        "generation": _mapping(governed_decision.get("after")).get(
                            "generation"
                        ),
                    }
                    if governed_decision is not None
                    else None,
                }
            )
            workflow["history"] = history[-_MAX_HISTORY:]
            if scoped_original_record is not None:
                portfolio = normalize_portfolio(
                    workflow.get("change_portfolio"), workflow
                )
                restore_compatibility_record(workflow, scoped_original_record)
                workflow["change_portfolio"] = portfolio
                focus = _mapping(project.get("focus_by_context"))
                focus["default"] = scoped_original_record["change_id"]
                project["focus_by_context"] = focus
                workflow["project"] = project
            state["workflow"] = workflow
            state["workflow_state"] = workflow["active_phase"]
            state["updated_at"] = changed_at
            if (
                action_token == "prototype_revision_recorded"
                and kind in {"scenario", "project"}
                and prepared_publication is None
            ):
                from adaos.services.builder.prototype_history import (
                    PrototypeHistoryService,
                )

                revision = str(details.get("revision") or "")
                if revision.isdigit() and 3 <= len(revision) <= 6:
                    prototype_history = PrototypeHistoryService(self)
                    prototype_history.retain(kind, project_id, revision)
                    if actor == "builder.prototype":
                        prototype_history.restore_legacy_semantic_source(
                            kind, project_id, revision, str(details.get("previous_revision") or ""),
                        )
            self._write_state(kind, project_id, state)

        projection = {
            **copy.deepcopy(workflow),
            "object_type": kind,
            "object_id": project_id,
            "archived": False,
            "capabilities": self._capabilities(
                workflow, archived=False, object_type=kind
            ),
        }
        projection["workflow_description"] = description_with_executor_readiness(
            workflow_description(
                workflow,
                project_ref=f"{kind}:{project_id}",
                definition=self._governed_definition(),
            ),
            self._governed_definition(),
            self._executor_registry(),
        )
        projection["workflow_inspection"] = self._workflow_inspection(kind, project_id)
        projection["process"] = self._process_projection(projection)
        projection["project_summary"] = self._project_summary(projection)
        if callable(self.event_sink):
            self.event_sink(projection)
        return {
            "ok": True,
            "action": action_token,
            "updated_change_id": originating_change_id
            or str((current_after or {}).get("change_id") or "").strip()
            or mutation_change_id
            or None,
            "workflow": projection,
        }

    def commit_prepared_prototype(
        self, object_type, object_id, publication_ref, *, expected_generation,
        _generation_success: object | None = None,
    ):
        """Commit a prepared scenario head once; source mirrors are not authority.

        Internal protocol only: native Builder/reader migration and stale-view
        write refusal remain activation gates. No inference or source writes.
        """
        from .prototype_publications import PrototypePublications

        kind, project_id = _kind(object_type), _project_id(object_id)
        if (
            kind != "scenario"
            or type(expected_generation) is not int
            or expected_generation < 0
        ):
            raise BuilderWorkflowError(
                "Prepared publication requires a scenario and exact generation"
            )
        publications = PrototypePublications(self.state_dir)
        generation_success = None
        if _generation_success is not None:
            from .generation_success import admitted_success

            generation_success = admitted_success(
                _generation_success, self, publication_ref
            )
        with _LOCK, publications.commit_guard(f"{kind}:{project_id}"):
            value = publications.load(publication_ref)
            if value["seed"]["project_ref"] != f"{kind}:{project_id}":
                raise BuilderWorkflowError(
                    "Prepared publication belongs to another target"
                )
            state = self._read_state(kind, project_id)
            head = _mapping(_mapping(state.get("workflow")).get("prototype"))
            if head.get("publication_ref") != publication_ref:
                current = self._normalized_workflow(
                    state, object_type=kind, object_id=project_id
                )
                if int(current.get("generation") or 0) != expected_generation:
                    raise BuilderWorkflowError(
                        "stale Builder action generation before authority adoption"
                    )
                change = _normalize_change(
                    current.get("change") or current.get("change_set")
                )
                if (
                    state.get("archived")
                    or not change
                    or change.get("status") in _CHANGE_SET_TERMINAL_STATES
                ):
                    raise BuilderWorkflowError(
                        "Prepared publication requires an active Change"
                    )
                publications.admit(
                    publication_ref,
                    project_ref=f"{kind}:{project_id}",
                    revision=value["seed"]["revision"],
                    base_revision=current["prototype"].get("head_revision"),
                    previous_publication_ref=current["prototype"].get(
                        "publication_ref"
                    ),
                    change_id=change["change_id"],
                    workflow=self,
                )
            else:
                publications.ready(publication_ref)
            from .workflow_authority import WorkflowAuthority

            authority = WorkflowAuthority(self.state_dir)
            source = (
                self._legacy_state_path(kind, project_id)
                if authority.resolve(f"{kind}:{project_id}") is None
                else None
            )
            authority.adopt(f"{kind}:{project_id}", source)
            data_scope = value['seed'].get('source_scope')
            if data_scope is not None and data_scope['project_ref'].startswith('project:'):
                from .prototype_data_owners import PrototypeDataOwners

                PrototypeDataOwners(self.state_dir).register(
                    data_scope['project_ref'], f'{kind}:{project_id}'
                )
            if head.get("publication_ref") == publication_ref:
                publications.ready(publication_ref)
                if generation_success is not None:
                    from .generation_success import assert_replay

                    assert_replay(
                        self._normalized_workflow(
                            state, object_type=kind, object_id=project_id
                        ),
                        generation_success,
                        publication_ref,
                    )
                return {
                    "ok": True,
                    "committed": True,
                    "duplicate": True,
                    "publication_ref": publication_ref,
                    "revision": value["seed"]["revision"],
                }
            try:
                result = self.transition(
                    kind,
                    project_id,
                    "prototype_revision_recorded",
                    expected_generation=expected_generation,
                    metadata={
                        "revision": value["seed"]["revision"],
                        "change_id": value["seed"]["change_id"],
                    },
                    _prototype_publication_ref=publication_ref,
                    _generation_success=_generation_success,
                )
            except Exception:
                # A catalog/event projection can fail after the atomic state
                # replacement. Reconcile from its authoritative head, never
                # roll it back or ask the model to regenerate accepted work.
                persisted = _mapping(
                    _mapping(self._read_state(kind, project_id).get("workflow")).get(
                        "prototype"
                    )
                )
                if persisted.get("publication_ref") != publication_ref:
                    raise
                return {
                    "ok": True,
                    "committed": True,
                    "projection_pending": True,
                    "publication_ref": publication_ref,
                    "revision": value["seed"]["revision"],
                }
            return {**result, "committed": True, "publication_ref": publication_ref}

    def _adopt_generation_authority(self, kind, project_id, state):
        """Keep opted-in candidate execution durable before provider submission."""
        from .workflow_authority import WorkflowAuthority

        authority = WorkflowAuthority(self.state_dir)
        source = (
            self._legacy_state_path(kind, project_id)
            if authority.resolve(f'{kind}:{project_id}') is None else None
        )
        authority.adopt(f'{kind}:{project_id}', source)
        adopted = self._read_state(kind, project_id)
        logical_state = {key: value for key, value in state.items() if key != 'workflow_authority'}
        adopted_state = {key: value for key, value in adopted.items() if key != 'workflow_authority'}
        if logical_state != adopted_state:
            raise BuilderWorkflowError('Workflow changed during generation authority adoption')
        state['workflow_authority'] = adopted['workflow_authority']

    def record_generation_preparation(self, binding, *, origin, plan, existing_only=False):
        """Reserve only an opted-in prospective Run; do not advance authoring."""
        from .generation_origin import verify_origin
        from .generation_runs import verify_run_binding
        verify_origin(origin,plan)
        verify_run_binding(binding,origin,plan)
        kind, project_id = _kind(origin['object_type']), _project_id(origin['object_id'])
        with _LOCK:
            state = self._read_state(kind,project_id)
            workflow = self._normalized_workflow(state,object_type=kind,object_id=project_id)
            current = _normalize_change(workflow.get('change') or workflow.get('change_set'))
            if (state.get('archived') or not current or current['change_id'] != origin['change_id']
                    or workflow['generation'] != origin['origin_generation']
                    or workflow['active_phase'] != 'prototype'
                    or not self._capabilities(workflow,archived=False,object_type=kind).get('can_edit_prototype')):
                return {'ok':False,'skipped':'originating_generation_not_active'}
            run_id = binding['run_id']
            previous = next((row for row in current.get('runs') or [] if row['run_id']==run_id),None)
            if previous:
                if (origin['task_spec_ref'] not in previous.get('input_refs',[])
                        or origin['generation_plan_ref'] not in previous.get('input_refs',[])
                        or origin['origin_id'] not in previous.get('evidence_refs',[])
                        or (previous.get('execution_metrics') or {}).get('execution_group_ref') != origin['execution_group_ref']):
                    return {'ok':False,'skipped':'generation_reservation_conflict'}
                if previous['status'] not in {'queued','running'}:
                    return {'ok':False,'skipped':'generation_execution_already_closed'}
                if binding['binding_id'] not in previous['evidence_refs'] and existing_only:
                    return {'ok':False,'skipped':'generation_binding_not_reserved'}
                self._adopt_generation_authority(kind, project_id, state)
                if binding['binding_id'] not in previous['evidence_refs']:
                    previous['evidence_refs'].append(binding['binding_id'])
                    workflow['change'] = current
                    workflow['change_set'] = _change_set_compatibility(current)
                    state['workflow'] = workflow
                    self._write_state(kind,project_id,state)
                return {'ok':True,'run_id':run_id,'skipped':'existing_generation_reservation'}
            if existing_only:
                return {'ok':False,'skipped':'generation_reservation_missing'}
            parent_run = None
            if plan.get('context_stage') == 'repair':
                parent_job = 'llm_job:' + str(plan.get('parent_provider_job_id') or '')
                parent_run = next((row for row in current.get('runs') or []
                    if row['status'] in {'failed','cancelled'}
                    and origin['origin_id'] in row.get('evidence_refs',[])
                    and parent_job in (row.get('execution_metrics') or {}).get('source_refs',[])),None)
                if parent_run is None:
                    return {'ok':False,'skipped':'parent_generation_observation_missing'}
            changed_at = _now()
            self._adopt_generation_authority(kind, project_id, state)
            self._record_transition_run(workflow,action='prototype_generation_prepared',
                actor='builder.prototype_generation',metadata={
                    'run_id':run_id,
                    'input_refs':[origin['task_spec_ref'],origin['generation_plan_ref']]
                        + (['message:'+origin['source_message_ref']] if origin.get('source_message_ref') else [])
                        + ([parent_run['run_id']] if parent_run else []),
                    'evidence_refs':[origin['origin_id'],binding['binding_id']],
                    'execution_metrics':{'source':'builder.llm_result','pipeline_stage':'generation',
                        'execution_group_ref':origin['execution_group_ref']}},
                changed_at=changed_at,project_ref=f'{kind}:{project_id}')
            row = next(row for row in workflow['change']['runs'] if row['run_id']==run_id)
            row.update(status='queued',completed_at=None)
            state['workflow'] = workflow
            self._write_state(kind,project_id,state)
        return {'ok':True,'run_id':run_id}

    def record_generation_observation(self, binding, *, origin, plan, execution_metrics, evidence_refs,
                                      terminal_status=None, completion_ref=None):
        """Meter an existing Run only; provider completion is not UI acceptance."""
        from .generation_runs import verify_run_binding
        verify_run_binding(binding,origin,plan)
        if terminal_status is not None and (terminal_status not in {'failed','cancelled'}
                or not re.fullmatch(r'generation-completion:[a-f0-9]{24}',str(completion_ref or ''))):
            raise BuilderWorkflowError('generation completion requires a retained negative outcome')
        metrics = _execution_metrics(execution_metrics)
        if (metrics.get('execution_group_ref') != origin['execution_group_ref']
                or metrics.get('pipeline_stage') != 'generation'):
            raise BuilderWorkflowError('generation observation scope conflict')
        kind, project_id = _kind(origin['object_type']), _project_id(origin['object_id'])
        with _LOCK:
            state = self._read_state(kind,project_id)
            workflow = self._normalized_workflow(state,object_type=kind,object_id=project_id)
            current = _normalize_change(workflow.get('change') or workflow.get('change_set'))
            original_record = None
            if not current or current['change_id'] != origin['change_id']:
                portfolio = normalize_portfolio(workflow.get('change_portfolio'),workflow)
                target = portfolio.get(origin['change_id'])
                if not target:
                    return {'ok':False,'skipped':'originating_generation_run_missing'}
                original_record = capture_compatibility_record(workflow)
                if original_record is None:
                    return {'ok':False,'skipped':'originating_generation_run_missing'}
                restore_compatibility_record(workflow,target)
                workflow['change_portfolio'] = portfolio
                current = _normalize_change(workflow.get('change') or workflow.get('change_set'))
            previous = next((row for row in (current or {}).get('runs') or []
                             if row['run_id']==binding['run_id']),None)
            if (not previous or origin['task_spec_ref'] not in previous.get('input_refs',[])
                    or origin['generation_plan_ref'] not in previous.get('input_refs',[])
                    or origin['origin_id'] not in previous.get('evidence_refs',[])
                    or binding['binding_id'] not in previous.get('evidence_refs',[])
                    or (previous.get('execution_metrics') or {}).get('execution_group_ref') != origin['execution_group_ref']):
                return {'ok':False,'skipped':'originating_generation_run_missing'}
            if previous['status'] in {'succeeded','failed','cancelled','superseded'}:
                if terminal_status is not None and (previous['status'] != terminal_status
                        or completion_ref not in previous.get('evidence_refs',[])):
                    return {'ok':False,'skipped':'terminal_outcome_conflict'}
                if previous.get('execution_metrics') != metrics:
                    return {'ok':False,'skipped':'terminal_measurement_conflict'}
                return {'ok':True,'run_id':binding['run_id'],'skipped':'same_terminal_observation'}
            # Directly update the reserved observation Run. No generic workflow
            # transition, authoring generation, context or accepted artifact moves.
            previous.update(activity='prototype_generation_'+(terminal_status or 'started'),status=terminal_status or 'running',
                completed_at=_now() if terminal_status else None,execution_metrics=metrics,
                error='task.generation_'+terminal_status if terminal_status else previous.get('error'),
                evidence_refs=list(dict.fromkeys(previous['evidence_refs'] + list(evidence_refs))))
            if len(previous['evidence_refs']) > 100:
                return {'ok':False,'skipped':'generation_observation_capacity'}
            workflow['change'] = current
            workflow['change_set'] = _change_set_compatibility(current)
            if original_record is not None:
                portfolio = normalize_portfolio(workflow.get('change_portfolio'),workflow)
                restore_compatibility_record(workflow,original_record)
                workflow['change_portfolio'] = portfolio
            state['workflow'] = workflow
            self._write_state(kind,project_id,state)
        return {'ok':original_record is None,'observation_recorded':True,'run_id':binding['run_id'],
                **({'skipped':'originating_change_not_active'} if original_record is not None else {})}

    def record_interpretation_observation(self, binding, *, phase, execution_metrics, evidence_refs):
        """Meter one originating interpretation without advancing authoring state."""
        from .task_spec import verify_identity
        verify_identity(binding,id_key='binding_id',prefix='interpretation-binding:')
        if phase not in {'submitted','admitted','failed','cancelled','submission_unknown'}:
            raise BuilderWorkflowError('unsupported interpretation observation')
        metrics = _execution_metrics(execution_metrics)
        kind, project_id = _kind(binding['object_type']), _project_id(binding['object_id'])
        with _LOCK:
            state = self._read_state(kind,project_id)
            workflow = self._normalized_workflow(state,object_type=kind,object_id=project_id)
            current = _normalize_change(workflow.get('change') or workflow.get('change_set'))
            original_record = None
            if not current or current['change_id'] != binding['change_id']:
                portfolio = normalize_portfolio(workflow.get('change_portfolio'), workflow)
                target = portfolio.get(binding['change_id'])
                target_change = _mapping((target or {}).get('change'))
                # Observe only a Run already bound before the selection changed.
                # A frozen journal is not permission to invent a legacy Run or
                # make its old Change current again.
                retained = next((row for row in target_change.get('runs') or []
                    if row.get('run_id') == binding['run_id']), None)
                if (target_change.get('change_id') != binding['change_id'] or not retained
                        or binding['task_spec_ref'] not in (retained.get('input_refs') or [])
                        or (retained.get('execution_metrics') or {}).get(
                            'execution_group_ref') != binding['execution_group_ref']):
                    return {'ok':False,'skipped':'originating_change_not_active'}
                original_record = capture_compatibility_record(workflow)
                if original_record is None:
                    return {'ok':False,'skipped':'originating_change_not_active'}
                restore_compatibility_record(workflow, target)
                workflow['change_portfolio'] = portfolio
                current = _normalize_change(workflow.get('change') or workflow.get('change_set'))

            def observed(**details):
                if original_record is not None:
                    # Retaining metering does not admit today's authoring context.
                    return {'ok':False, 'skipped':'originating_change_not_active',
                        'observation_recorded':True, 'run_id':binding['run_id']}
                return {'ok':True, 'run_id':binding['run_id'], **details}

            previous = next((row for row in current.get('runs') or [] if row['run_id']==binding['run_id']),None)
            if previous and previous['status'] in {'succeeded','failed','cancelled'}:
                if phase == 'submitted':
                    return observed(skipped='terminal_observation_retained')
                expected = 'succeeded' if phase=='admitted' else 'cancelled' if phase=='cancelled' else 'failed'
                if previous['status'] != expected:
                    return {'ok':False,'skipped':'terminal_observation_conflict'}
                if previous.get('execution_metrics') != metrics:
                    return {'ok':False,'skipped':'terminal_measurement_conflict'}
                return observed(skipped='same_terminal_observation')
            action = {'submitted':'prototype_interpretation_started','admitted':'prototype_interpretation_ready',
                'failed':'prototype_interpretation_failed','cancelled':'prototype_interpretation_cancelled',
                'submission_unknown':'prototype_interpretation_failed'}[phase]
            message_ref = binding.get('source_message_ref')
            self._record_transition_run(workflow,action=action,actor='builder.task_interpretation',
                metadata={'run_id':binding['run_id'],'execution_metrics':metrics,
                    'input_refs':[binding['task_spec_ref'], *(['message:'+message_ref] if message_ref else [])],
                    'evidence_refs':list(evidence_refs),
                    'error':'task.interpretation_submission_unknown' if phase=='submission_unknown' else
                            'task.interpretation_failed' if phase=='failed' else None},
                changed_at=_now(),project_ref=f'{kind}:{project_id}')
            if phase=='cancelled':
                row=next(row for row in workflow['change']['runs'] if row['run_id']==binding['run_id'])
                row['status']='cancelled'
            if original_record is not None:
                portfolio = normalize_portfolio(workflow.get('change_portfolio'), workflow)
                restore_compatibility_record(workflow, original_record)
                workflow['change_portfolio'] = portfolio
            state['workflow']=workflow
            self._write_state(kind,project_id,state)
        return observed()

    def record_semantic_model_observation(
        self, object_id: str, *, change_id: str, run_id: str,
        activity: str, execution_metrics: Mapping[str, Any], source_message_id: str,
    ) -> dict[str, Any]:
        """Record metering without granting authoring authority or a revision.

        Observation is not a workflow transition: it must not invalidate the
        immutable generation admitted before a paid request. The successful
        semantic commit updates this same Run id rather than billing it twice.
        """
        if activity not in {'prototype_semantic_model_started', 'prototype_semantic_model_ready',
                            'prototype_semantic_model_failed', 'prototype_semantic_model_noop',
                            'prototype_semantic_model_clarification', 'prototype_semantic_model_unsupported'}:
            raise BuilderWorkflowError('unsupported semantic model observation')
        metrics = _execution_metrics(execution_metrics)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state('scenario', project_id)
            workflow = self._normalized_workflow(state, object_type='scenario', object_id=project_id)
            current = _normalize_change(workflow.get('change') or workflow.get('change_set'))
            if not current or current['change_id'] != change_id:
                return {'ok': False, 'skipped': 'originating_change_not_active'}
            previous = next((row for row in current.get('runs') or [] if row['run_id'] == run_id), None)
            if previous and previous['activity'] == 'prototype_revision_recorded':
                return {'ok': True, 'skipped': 'semantic_commit_already_recorded'}
            changed_at = _now()
            self._record_transition_run(workflow, action=activity, actor='builder.semantic_proposer',
                metadata={'run_id': run_id, 'execution_metrics': metrics,
                          'source_message_ids': [source_message_id],
                          'input_refs': ['message:' + source_message_id],
                          'evidence_refs': list(metrics.get('source_refs') or [])},
                changed_at=changed_at, project_ref='scenario:' + project_id)
            state['workflow'] = workflow
            self._write_state('scenario', project_id, state)
        return {'ok': True, 'run_id': run_id}

    def _record_transition_run(
        self,
        workflow: dict[str, Any],
        *,
        action: str,
        actor: str,
        metadata: Mapping[str, Any],
        changed_at: str,
        project_ref: str,
    ) -> None:
        legacy = _normalize_change_set(workflow.get("change_set"))
        if legacy is None:
            workflow["change"] = None
            return
        previous = _normalize_change(workflow.get("change"))
        change_id = str(legacy.get("change_set_id") or "").strip()
        if previous and str(previous.get("change_id") or "") != change_id:
            previous = None
        change = {
            **(previous or {}),
            **legacy,
            "schema": BUILDER_CHANGE_SCHEMA,
            "change_id": change_id,
            "change_set_id": change_id,
            "project_ref": str((previous or {}).get("project_ref") or project_ref),
            "base_generation": max(
                0,
                int(
                    metadata.get("base_generation")
                    if metadata.get("base_generation") is not None
                    else (previous or {}).get("base_generation") or 0
                ),
            ),
            "affected_refs": list(
                dict.fromkeys(
                    str(item).strip()
                    for item in metadata.get("affected_refs")
                    or (previous or {}).get("affected_refs")
                    or []
                    if str(item).strip()
                )
            )[:500],
            "teacher_candidate_refs": [
                copy.deepcopy(dict(item))
                for item in metadata.get("teacher_candidate_refs")
                or (previous or {}).get("teacher_candidate_refs")
                or []
                if isinstance(item, Mapping)
            ][-100:],
            "promotion_privacy_scope": str(
                metadata.get("promotion_privacy_scope")
                or (previous or {}).get("promotion_privacy_scope")
                or ""
            ).strip()
            or None,
        }
        runs = [
            _normalize_run(item, change_id=change_id)
            for item in (previous or {}).get("runs") or []
            if isinstance(item, Mapping)
        ]
        run_id = str(metadata.get("run_id") or "").strip()
        if not run_id and action in {
            "automation_started",
            "handoff_to_automation",
            "automation_iteration_started",
            "automation_completed",
            "automation_failed",
            "request_return_to_prototype",
            "return_to_prototype",
            "return_to_prototype_failed",
        }:
            run_id = str(metadata.get("task_id") or "").strip()
        if not run_id:
            run_id = f"{change_id}:run:{int(workflow.get('generation') or 0):04d}"
        if (
            re.fullmatch(r"generation-run:[a-f0-9]{24}", run_id)
            and action != "prototype_generation_prepared"
        ) or (
            re.fullmatch(r"interpretation-run:[a-f0-9]{24}", run_id)
            and action
            not in {
                "prototype_interpretation_started",
                "prototype_interpretation_ready",
                "prototype_interpretation_failed",
                "prototype_interpretation_cancelled",
            }
        ):
            # These Run ids own retained provider bindings/measurements. The
            # generic compatibility upsert replaces refs and metrics wholesale;
            # it must never be used to claim their completion or erase metering.
            raise BuilderWorkflowError(
                "reserved provider Run requires its evidence-owned recorder"
            )
        failure = action.endswith("_failed") or action in {"candidate_rejected"}
        running = action.endswith("_started") or action in {
            "request_return_to_prototype"
        }
        status = "failed" if failure else ("running" if running else "succeeded")
        purpose = str(metadata.get("purpose") or "").strip().lower()
        if not purpose:
            if action in {
                "review_constraints_evaluated",
                "candidate_prepared",
                "candidate_accepted",
                "candidate_rejected",
            }:
                purpose = "evaluation"
            elif action in {"return_to_prototype_failed"}:
                purpose = "recovery"
            elif action in {
                "prototype_experiment_recorded",
                "adopt_experiment",
                "discard_experiment",
            }:
                purpose = "experiment"
            else:
                purpose = "iteration"
        if purpose not in {"iteration", "experiment", "evaluation", "recovery"}:
            raise BuilderWorkflowError("invalid Builder Run purpose")
        adoption_status = str(metadata.get("adoption_status") or "").strip().lower()
        if purpose == "experiment":
            if action == "adopt_experiment":
                adoption_status = "adopted"
            elif action == "discard_experiment":
                adoption_status = "discarded"
            else:
                adoption_status = adoption_status or "pending"
        else:
            adoption_status = "not_applicable"
        context_packet = (
            workflow.get("context_packet")
            if isinstance(workflow.get("context_packet"), Mapping)
            else {}
        )
        supplied_metrics = metadata.get("workflow_metrics")
        if supplied_metrics is not None and not isinstance(supplied_metrics, Mapping):
            raise BuilderWorkflowError("workflow_metrics must be an object")
        if isinstance(supplied_metrics, Mapping):
            metrics_evidence = validate_workflow_record(
                "adaos.workflow.metrics_evidence.v1",
                supplied_metrics,
            )
        else:
            story_reports = tuple(
                dict(item)
                for item in metadata.get("story_reports") or []
                if isinstance(item, Mapping)
            )
            measurement = (
                dict(metadata["workflow_measurement"])
                if isinstance(metadata.get("workflow_measurement"), Mapping)
                else None
            )
            metrics_evidence = workflow_metrics_evidence(
                workflow_metrics_report(
                    self._governed_definition(),
                    story_reports=story_reports,
                    context_packet=context_packet,
                    measurement=measurement,
                    report_id=f"workflow-metrics:builder-run:{run_id}",
                    generated_at=changed_at,
                )
            )
        run = {
            "schema": BUILDER_RUN_SCHEMA,
            "run_id": run_id,
            "change_id": change_id,
            "activity": action,
            "executor": str(metadata.get("executor") or actor or "builder.workflow"),
            "purpose": purpose,
            "adoption_status": adoption_status,
            "status": status,
            "context_packet_digest": str(
                metadata.get("context_packet_digest")
                or context_packet.get("digest")
                or ""
            ).strip()
            or None,
            "environment_ref": str(metadata.get("environment_ref") or "").strip()
            or None,
            "input_refs": [
                str(item).strip()
                for item in metadata.get("input_refs")
                or metadata.get("source_message_ids")
                or []
                if str(item).strip()
            ][-100:],
            "output_refs": [
                str(item).strip()
                for item in metadata.get("output_refs") or []
                if str(item).strip()
            ][-100:],
            "evidence_refs": [
                str(item).strip()
                for item in metadata.get("evidence_refs") or []
                if str(item).strip()
            ][-100:],
            "workflow_metrics": metrics_evidence,
            "execution_metrics": _execution_metrics(metadata.get("execution_metrics")),
            "started_at": changed_at,
            "completed_at": None if status == "running" else changed_at,
            "error": str(metadata.get("error") or "").strip() or None,
        }
        existing = next((item for item in runs if item.get("run_id") == run_id), None)
        if existing is None:
            runs.append(run)
        else:
            original_started_at = existing.get("started_at")
            existing.update(run)
            existing["started_at"] = original_started_at or changed_at
        change["runs"] = runs[-_MAX_CHANGE_RUNS:]
        change["context_packet_digest"] = (
            str(
                context_packet.get("digest")
                or change.get("context_packet_digest")
                or ""
            ).strip()
            or None
        )
        workflow["change"] = _normalize_change(change)
        workflow["change_set"] = _change_set_compatibility(workflow["change"])

    def build_context_packet(
        self,
        object_type: str,
        object_id: str,
        *,
        application_project_ref: str | None = None,
        allowed_paths: list[str] | tuple[str, ...] | None = None,
        instruction_refs: list[str] | tuple[str, ...] | None = None,
        conversation_context: Mapping[str, Any] | None = None,
        pending_action_refs: list[Mapping[str, Any]]
        | tuple[Mapping[str, Any], ...]
        | None = None,
        execution_scope: Mapping[str, Any] | None = None,
        execution_phase: str | None = None,
        run_purpose: str = "iteration",
        required_facets: list[str] | tuple[str, ...] | None = None,
        enforce_context_coverage: bool = False,
        persist: bool = False,
    ) -> dict[str, Any]:
        """Build context for the requested stage, without granting or transitioning it."""

        kind = _kind(object_type)
        project_id = _project_id(object_id)
        with _LOCK:
            state = self._read_state(kind, project_id)
            workflow = self._normalized_workflow(
                state, object_type=kind, object_id=project_id
            )
            observed_phase = str(workflow.get("active_phase") or "prototype")
            phase = execution_phase if execution_phase is not None else observed_phase
            if phase not in {"prototype", "automation"}:
                raise BuilderWorkflowError("invalid execution context phase")
            change = _normalize_change(
                workflow.get("change") or workflow.get("change_set")
            )
            if change is None:
                raise BuilderWorkflowError(
                    "an active Change is required to build a context packet"
                )
            root = self.project_root(kind, project_id)
            manifest_name = (
                "project.yaml"
                if kind == "project"
                else "scenario.yaml"
                if kind == "scenario"
                else "skill.yaml"
            )
            manifest_path = root / manifest_name
            manifest_raw = manifest_path.read_bytes()
            try:
                manifest = yaml.safe_load(manifest_raw.decode("utf-8-sig")) or {}
            except (UnicodeDecodeError, yaml.YAMLError) as exc:
                raise BuilderWorkflowError(
                    f"cannot build context from {manifest_name}: {exc}"
                ) from exc
            if not isinstance(manifest, Mapping):
                manifest = {}
            dependencies: list[str] = []
            for item in manifest.get("depends") or manifest.get("dependencies") or []:
                token = str(item).strip()
                if token and token not in dependencies:
                    dependencies.append(token)
            runtime = (
                manifest.get("runtime")
                if isinstance(manifest.get("runtime"), Mapping)
                else {}
            )
            skills = (
                runtime.get("skills")
                if isinstance(runtime.get("skills"), Mapping)
                else {}
            )
            for item in skills.get("required") or []:
                token = str(item).strip()
                if token and token not in dependencies:
                    dependencies.append(token)
            if kind == "project":
                components = _mapping(manifest.get("components"))
                for item in [
                    *list(components.get("owned") or []),
                    *list(components.get("dependencies") or []),
                ]:
                    if not isinstance(item, Mapping):
                        continue
                    token = str(item.get("ref") or "").strip()
                    if token and token not in dependencies:
                        dependencies.append(token)
            selected_paths = [
                str(item).replace("\\", "/").strip().lstrip("/")
                for item in allowed_paths
                or [manifest_name, "prompt_state.json", "webui.json"]
                if str(item).strip()
            ]
            selected_paths = list(dict.fromkeys(selected_paths))[:200]
            purpose = str(run_purpose or "iteration").strip().lower()
            if purpose not in {"iteration", "experiment", "evaluation", "recovery"}:
                raise BuilderWorkflowError("invalid Builder Run purpose")
            previous_run = None
            if change.get("runs"):
                previous_run = copy.deepcopy(change["runs"][-1])
            bounded_conversation = _bounded_conversation_context(conversation_context)
            bounded_pending_actions = _bounded_pending_action_refs(pending_action_refs)
            scope = dict(execution_scope or {})
            scoped_source_ids = list(
                dict.fromkeys(
                    str(item).strip()
                    for item in scope.get("source_message_ids") or []
                    if str(item).strip()
                )
            )[:100]
            scoped_repair_ids = list(
                dict.fromkeys(
                    str(item).strip()
                    for item in scope.get("repair_ids") or []
                    if str(item).strip()
                )
            )[:50]
            scoped_intent = str(scope.get("intent") or "").strip()
            if scoped_intent:
                scoped_intent = _bounded_text(
                    scoped_intent,
                    field="execution scope intent",
                    max_length=4000,
                )
            issue_scope = str(scope.get("issue_scope") or "change").strip().lower()
            if issue_scope not in {"change", "current_iteration"}:
                raise BuilderWorkflowError("invalid Builder execution issue scope")
            all_issues = [
                copy.deepcopy(dict(item))
                for item in change.get("issues") or []
                if isinstance(item, Mapping)
            ]
            if issue_scope == "current_iteration":
                # A chat follow-up is a task overlay, not another replay of the
                # accumulated Change portfolio. Its instruction and acceptance
                # checks are carried separately by Automation.
                scoped_issues = []
            elif scoped_source_ids:
                scoped_source_set = set(scoped_source_ids)
                scoped_issues = [
                    item
                    for item in all_issues
                    if scoped_source_set.intersection(
                        str(ref).strip()
                        for ref in item.get("source_message_ids") or []
                        if str(ref).strip()
                    )
                    or any(
                        str(item.get("issue_id") or "").endswith(source_id)
                        for source_id in scoped_source_ids
                    )
                ]
            else:
                scoped_issues = all_issues
            from .issue_applicability import project_phase_issues, automation_gate_contract
            try:
                phase_projection = project_phase_issues(scoped_issues, phase=phase)
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            scoped_issues = phase_projection["issues"]
            active_reviews = [
                copy.deepcopy(dict(item))
                for item in workflow.get("reviews") or []
                if isinstance(item, Mapping)
                and str(item.get("status") or "")
                not in {"withdrawn", "dismissed", "resolved", "superseded", "rejected"}
            ][:100]
            semantic_refs = list(
                dict.fromkeys(
                    str(ref).strip()
                    for issue in scoped_issues
                    if isinstance(issue, Mapping)
                    for ref in issue.get("semantic_refs") or []
                    if str(ref).strip()
                )
            )
            for constraint in change.get("acceptance_constraints") or []:
                if (
                    isinstance(constraint, Mapping)
                    and str(constraint.get("status") or "") != "superseded"
                ):
                    ref = str(constraint.get("target_ref") or "").strip()
                    if ref and ref not in semantic_refs:
                        semantic_refs.append(ref)
            for review in active_reviews:
                ref = str(review.get("target_ref") or "").strip()
                if ref and ref not in semantic_refs:
                    semantic_refs.append(ref)
            spatial_target_refs = ui_spatial_target_refs(semantic_refs)
            webui: dict[str, Any] = {}
            webui_digest = None
            webui_root = root
            if kind == "project":
                presentation = self._project_presentation(kind, project_id)
                scenario_id = str((presentation or {}).get("scenario_id") or "").strip()
                if scenario_id:
                    try:
                        webui_root = self.project_root("scenario", scenario_id)
                    except (FileNotFoundError, BuilderWorkflowError):
                        webui_root = root
            webui_path = webui_root / "webui.json"
            if webui_path.is_file():
                try:
                    webui_raw = webui_path.read_bytes()
                    webui_value = json.loads(webui_raw.decode("utf-8-sig"))
                    webui = (
                        dict(webui_value) if isinstance(webui_value, Mapping) else {}
                    )
                    webui_digest = f"sha256:{hashlib.sha256(webui_raw).hexdigest()}"
                except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                    webui = {}
            target_structure = _semantic_target_context(webui, spatial_target_refs)
            constraints = {
                "status": "present",
                "issue_acceptance": [
                    {
                        "issue_id": item.get("issue_id"),
                        "criteria": copy.deepcopy(
                            item.get("acceptance_criteria") or []
                        ),
                    }
                    for item in scoped_issues
                    if isinstance(item, Mapping)
                ],
                "acceptance_constraints": copy.deepcopy(
                    change.get("acceptance_constraints") or []
                ),
                "active_review_refs": [
                    f"review:{item['review_id']}" for item in active_reviews
                ],
            }
            data_binding = copy.deepcopy(_mapping(workflow.get("data_binding")))
            data_policy = {
                "status": "present" if data_binding else "missing",
                "selected_profile_id": data_binding.get("selected_profile_id"),
                "selected_mode": data_binding.get("selected_mode"),
                "profiles": data_binding.get("profiles") or [],
                "implementation_mapping": implementation_mapping_report(data_binding),
            }
            if phase == "automation":
                from adaos.services.applications.data_lifecycle import (
                    automation_data_contract,
                )

                data_policy = {
                    "status": "present",
                    "execution_mode": "implemented_resources",
                    "prototype_binding": {
                        key: data_policy[key]
                        for key in (
                            "selected_profile_id",
                            "selected_mode",
                            "implementation_mapping",
                        )
                    },
                    "local_release_lifecycle": automation_data_contract(),
                }
            workflow_inspection = _mapping(
                self._workflow_inspection(kind, project_id).get("project")
            )
            project_workflow_artifact = None
            try:
                project_workflow_artifact = load_manifest_bound_workflow(
                    root,
                    manifest_name=manifest_name,
                    allow_legacy_inline=kind == "scenario",
                )
            except WorkflowArtifactError:
                project_workflow_artifact = None
            inspection_status = str(workflow_inspection.get("status") or "not_declared")
            workflow_validation = _mapping(workflow_inspection.get("validation"))
            workflow_binding = _mapping(workflow_inspection.get("binding"))
            workflow_definition_status = (
                "present"
                if inspection_status in {"admitted", "legacy_shadow"}
                else "missing"
                if inspection_status == "not_declared"
                else "ambiguous"
            )
            workflow_adapter_catalog = [
                dict(item)
                for item in platform_workflow_adapter_registry().registry_entries()
            ]
            workflow_definition = {
                "status": workflow_definition_status,
                "inspection_status": inspection_status,
                "source": workflow_inspection.get("source"),
                "schema": "adaos.workflow.definition.v1",
                "definition_ref": "abi:workflow.definition.v1.schema.json",
                "definition_digest": workflow_validation.get("definition_digest"),
                "valid": workflow_validation.get("valid"),
                "metrics": copy.deepcopy(_mapping(workflow_validation.get("metrics"))),
                "diagnostics": copy.deepcopy(
                    list(workflow_validation.get("diagnostics") or [])[:50]
                ),
                "graph_diff": copy.deepcopy(
                    _mapping(workflow_validation.get("graph_diff"))
                ),
                "binding_digest": workflow_binding.get("binding_digest"),
                "authoring": {
                    "status": "present",
                    "context_schema": "adaos.workflow.authoring_context.v1",
                    "attempt_schema": "adaos.workflow.authoring_attempt.v1",
                    "definition_schema_ref": "abi:workflow.definition.v1.schema.json",
                    "definition_path": "workflow.json",
                    "definition_authority": "component_root_workflow_json_only",
                    "abi_schemas": [
                        dict(item) for item in workflow_abi_schema_records()
                    ],
                    "adapter_catalog": workflow_adapter_catalog,
                    "adapter_catalog_digest": _stable_digest(
                        {"adapter_catalog": workflow_adapter_catalog}
                    ),
                    "role_policy": default_workflow_role_policy(),
                    "activation_boundary": "package_admission",
                    "publish_policy": {
                        "code_definition_atomic": True,
                        "role_policy_source": "workflow_authoring_context",
                        "role_policy_mismatch": "reject",
                    },
                },
            }
            if project_workflow_artifact is not None:
                static_review = workflow_static_report(
                    project_workflow_artifact.compiled,
                    generated_at="1970-01-01T00:00:00+00:00",
                    report_id=f"workflow-static:{kind}:{project_id}",
                )
                workflow_definition["static_review"] = {
                    "schema": static_review["schema"],
                    "report_digest": _stable_digest(static_review),
                    "definition_digest": static_review["definition_digest"],
                    "state_count": static_review["definition_review"]["state_count"],
                    "transition_count": static_review["definition_review"][
                        "transition_count"
                    ],
                    "command_count": static_review["definition_review"][
                        "command_count"
                    ],
                    "conformance_case_count": static_review["conformance"][
                        "case_count"
                    ],
                    "statechart_edge_count": len(static_review["statechart"]["edges"]),
                    "coverage": copy.deepcopy(static_review["coverage"]),
                }
            executable_prototype: dict[str, Any] = {
                "status": "missing",
                "profile": "conversational_mvp",
                "manifest_field": "prototype_runtime",
                "artifacts": {},
                "composition_slices": [],
                "activity_requirements": [],
                "simulation_trace": {
                    "schema": "adaos.builder.prototype_trace.v1",
                    "definition_ref": "abi:builder.prototype_trace.v1.schema.json",
                    "authority": "prototype_evidence_only",
                    "implementation_evidence": False,
                },
                "diagnostics": [],
            }
            prototype_declaration = (
                manifest.get("prototype_runtime")
                if isinstance(manifest.get("prototype_runtime"), Mapping)
                else None
            )
            if prototype_declaration is not None:
                from jsonschema import Draft202012Validator, ValidationError

                from adaos.services.builder.composition import extract_composition_slice
                from adaos.services.builder.conversational_prototype import (
                    validate_conversational_workflow_slice,
                )
                from adaos.services.builder.prototype_handoff import (
                    REQUIRED_REPRESENTATIVE_STATES,
                )
                from adaos.services.builder.prototype_runtime import (
                    PrototypeDataRuntime,
                )

                executable_prototype["status"] = "ambiguous"
                prototype_values: dict[str, dict[str, Any]] = {}
                diagnostics: list[dict[str, Any]] = []
                for field_name, label in (
                    ("data", "prototype data"),
                    ("binding", "prototype binding"),
                    ("workflow_slice", "prototype workflow slice"),
                    ("representative_states", "prototype representative states"),
                ):
                    try:
                        payload, artifact = _load_bounded_project_json(
                            root,
                            prototype_declaration.get(field_name),
                            label=label,
                        )
                    except BuilderWorkflowError as exc:
                        diagnostics.append(
                            {
                                "code": f"prototype.{field_name}.invalid",
                                "severity": "error",
                                "message": str(exc),
                            }
                        )
                        continue
                    prototype_values[field_name] = payload
                    executable_prototype["artifacts"][field_name] = artifact

                data_definition = prototype_values.get("data")
                if data_definition is not None:
                    try:
                        prototype_data_runtime = PrototypeDataRuntime.start(
                            data_definition
                        )
                    except Exception as exc:
                        diagnostics.append(
                            {
                                "code": "prototype.data.validation_failed",
                                "severity": "error",
                                "message": f"{type(exc).__name__}: {exc}",
                            }
                        )
                    else:
                        executable_prototype["data_definition"] = copy.deepcopy(
                            data_definition
                        )
                        executable_prototype["data_mode"] = (
                            prototype_data_runtime.definition["mode"]
                        )
                        executable_prototype["activity_requirements"].extend(
                            prototype_data_runtime.activity_requirements()
                        )

                binding_profile = prototype_values.get("binding")
                if binding_profile is not None:
                    binding_schema_path = (
                        Path(__file__).resolve().parents[2]
                        / "abi"
                        / "builder.binding_profile.v1.schema.json"
                    )
                    try:
                        Draft202012Validator(
                            json.loads(binding_schema_path.read_text(encoding="utf-8"))
                        ).validate(binding_profile)
                    except (OSError, json.JSONDecodeError, ValidationError) as exc:
                        diagnostics.append(
                            {
                                "code": "prototype.binding.validation_failed",
                                "severity": "error",
                                "message": f"{type(exc).__name__}: {exc}",
                            }
                        )
                    else:
                        executable_prototype["binding_profile"] = copy.deepcopy(
                            binding_profile
                        )
                        implementation_mappings = [
                            dict(item)
                            for item in binding_profile.get("implementation_mappings")
                            or []
                            if isinstance(item, Mapping)
                        ]
                        missing_mappings = [
                            str(item.get("logical_ref") or "")
                            for item in implementation_mappings
                            if item.get("status") != "mapped"
                            or not str(item.get("implementation_ref") or "").strip()
                        ]
                        executable_prototype["implementation_mapping"] = {
                            "schema": "adaos.builder.implementation_mapping_report.v1",
                            "profile_id": binding_profile.get("profile_id"),
                            "mode": binding_profile.get("mode"),
                            "mapping_count": len(implementation_mappings),
                            "missing": missing_mappings,
                            "ready": not missing_mappings,
                        }

                workflow_slice = prototype_values.get("workflow_slice")
                if workflow_slice is not None:
                    if project_workflow_artifact is None:
                        diagnostics.append(
                            {
                                "code": "prototype.workflow.source_missing",
                                "severity": "error",
                                "message": "prototype workflow slice requires canonical workflow.json",
                            }
                        )
                    else:
                        try:
                            prototype_workflow_report = validate_conversational_workflow_slice(
                                workflow_slice,
                                source_definition=project_workflow_artifact.definition,
                            )
                        except BuilderWorkflowError as exc:
                            diagnostics.append(
                                {
                                    "code": "prototype.workflow.validation_failed",
                                    "severity": "error",
                                    "message": str(exc),
                                }
                            )
                        else:
                            executable_prototype["workflow_slice"] = copy.deepcopy(
                                workflow_slice
                            )
                            executable_prototype["workflow_validation"] = {
                                key: copy.deepcopy(value)
                                for key, value in prototype_workflow_report.items()
                                if key != "candidate_patch"
                            }
                            executable_prototype["activity_requirements"].extend(
                                copy.deepcopy(
                                    workflow_slice.get("activity_requirements") or []
                                )
                            )

                representative_state_set = prototype_values.get("representative_states")
                representative_states = (
                    representative_state_set.get("states")
                    if isinstance(representative_state_set, Mapping)
                    else None
                )
                if not isinstance(representative_states, list):
                    diagnostics.append(
                        {
                            "code": "prototype.representative_states.invalid",
                            "severity": "error",
                            "message": "representative states artifact requires a states array",
                        }
                    )
                else:
                    supplied_states = {
                        str(item.get("state_id") or "")
                        for item in representative_states
                        if isinstance(item, Mapping)
                    }
                    missing_states = sorted(
                        REQUIRED_REPRESENTATIVE_STATES - supplied_states
                    )
                    if missing_states:
                        diagnostics.append(
                            {
                                "code": "prototype.representative_states.incomplete",
                                "severity": "error",
                                "message": "missing representative states: "
                                + ", ".join(missing_states),
                            }
                        )
                    executable_prototype["representative_states"] = copy.deepcopy(
                        representative_states[:40]
                    )

                revision_ref = None
                current_revision_path = root / "ui_revisions" / "current.txt"
                if current_revision_path.is_file():
                    try:
                        revision_ref = current_revision_path.read_text(
                            encoding="utf-8-sig"
                        ).strip()
                    except OSError:
                        revision_ref = None
                revision_ref = revision_ref or webui_digest or "webui:unversioned"
                acceptance_by_target: dict[str, list[Mapping[str, Any]]] = {}
                for constraint in change.get("acceptance_constraints") or []:
                    if not isinstance(constraint, Mapping):
                        continue
                    target_ref = str(constraint.get("target_ref") or "").strip()
                    if target_ref:
                        acceptance_by_target.setdefault(target_ref, []).append(
                            constraint
                        )
                for target_ref in semantic_refs:
                    if not target_ref.startswith(("widget:", "field:")):
                        continue
                    try:
                        composition_slice = extract_composition_slice(
                            webui,
                            target_ref,
                            source_revision=str(revision_ref),
                            acceptance=acceptance_by_target.get(target_ref),
                        )
                    except BuilderWorkflowError as exc:
                        diagnostics.append(
                            {
                                "code": "prototype.composition.unresolved",
                                "severity": "error",
                                "target_ref": target_ref,
                                "message": str(exc),
                            }
                        )
                    else:
                        executable_prototype["composition_slices"].append(
                            composition_slice
                        )

                executable_prototype["activity_requirements"] = copy.deepcopy(
                    executable_prototype["activity_requirements"][:100]
                )
                executable_prototype["diagnostics"] = diagnostics[:50]
                executable_prototype["status"] = (
                    "ambiguous" if diagnostics else "present"
                )
            conversational_definition: dict[str, Any] = {
                "status": "missing",
                "manifest_ref": "conversational/manifest.yaml",
                "package_digest": None,
                "valid": None,
                "metrics": {},
                "diagnostics": [],
                "story_reports": [],
                "static_report": None,
            }
            if isinstance(manifest.get("conversational"), Mapping):
                operation_catalog: dict[str, tuple[str, ...]] = {}
                for dependency in dependencies:
                    dependency_root = self.dev_skills_root / dependency
                    dependency_manifest = dependency_root / "skill.yaml"
                    if not dependency_manifest.is_file():
                        continue
                    try:
                        dependency_payload = (
                            yaml.safe_load(
                                dependency_manifest.read_text(encoding="utf-8-sig")
                            )
                            or {}
                        )
                    except (OSError, UnicodeDecodeError, yaml.YAMLError):
                        continue
                    if not isinstance(dependency_payload, Mapping):
                        continue
                    operations = [
                        str(item.get("name") or "").strip()
                        for item in dependency_payload.get("tools") or []
                        if isinstance(item, Mapping)
                        and str(item.get("name") or "").strip()
                    ]
                    exports = (
                        dependency_payload.get("exports")
                        if isinstance(dependency_payload.get("exports"), Mapping)
                        else {}
                    )
                    operations.extend(
                        str(
                            item.get("name") if isinstance(item, Mapping) else item
                        ).strip()
                        for item in dict(exports).get("tools") or []
                        if str(
                            item.get("name") if isinstance(item, Mapping) else item
                        ).strip()
                    )
                    operation_catalog[dependency] = tuple(sorted(set(operations)))
                try:
                    conversational_result = compile_conversational_package(
                        root,
                        manifest_name=manifest_name,
                        operation_catalog=operation_catalog,
                    )
                except Exception as exc:
                    conversational_definition.update(
                        {
                            "status": "ambiguous",
                            "valid": False,
                            "diagnostics": [
                                {
                                    "code": "conversational.pipeline.failed",
                                    "severity": "error",
                                    "path": "conversational",
                                    "message": f"{type(exc).__name__}: {exc}",
                                }
                            ],
                        }
                    )
                else:
                    validation_report = conversational_result.validation.report
                    static_report = conversational_result.static_report
                    conversational_definition.update(
                        {
                            "status": "present"
                            if conversational_result.valid
                            else "ambiguous",
                            "package_digest": validation_report.get("package_digest"),
                            "valid": conversational_result.valid,
                            "metrics": copy.deepcopy(
                                validation_report.get("metrics") or {}
                            ),
                            "diagnostics": copy.deepcopy(
                                list(validation_report.get("diagnostics") or [])[:50]
                            ),
                            "story_reports": [
                                {
                                    "story_id": item.get("story_id"),
                                    "valid": item.get("valid"),
                                    "steps": item.get("steps"),
                                    "final_state": item.get("final_state"),
                                }
                                for item in validation_report.get("story_reports") or []
                                if isinstance(item, Mapping)
                            ][:50],
                            "static_report": None
                            if static_report is None
                            else {
                                "schema": static_report.get("schema"),
                                "report_digest": _stable_digest(static_report),
                                "definition_digest": static_report.get(
                                    "definition_digest"
                                ),
                                "coverage": copy.deepcopy(
                                    static_report.get("coverage") or {}
                                ),
                            },
                        }
                    )
            from adaos.services.builder.repair import BuilderRepairService
            from adaos.services.builder.application_permissions import (
                application_permissions_context,
            )
            from adaos.services.ui_capabilities import selected_ui_capabilities

            repair_context = BuilderRepairService(
                state_dir=Path(self.state_dir)
            ).task_context(
                project_id,
                repair_ids=scoped_repair_ids or None,
            )
            facets: dict[str, Any] = {
                "target_structure": target_structure,
                "abi": {
                    "status": "present" if webui_digest else "missing",
                    "schema": webui.get("schema"),
                    "definition_ref": "abi:webui.v1.schema.json",
                    "artifact_ref": "webui.json",
                    "artifact_digest": webui_digest,
                },
                "ui_capabilities": selected_ui_capabilities(
                    scoped_intent or str(change.get("request") or ""),
                    source_webui=webui,
                ),
                "constraints": constraints,
                "data_policy": data_policy,
                "workflow_definition": workflow_definition,
                "conversational_definition": conversational_definition,
                "executable_prototype": executable_prototype,
                "repair_context": repair_context,
                "application_permissions": application_permissions_context(
                    component_ref=f"{kind}:{project_id}",
                    requested_project_ref=application_project_ref,
                    dev_projects_root=Path(self.dev_projects_root),
                    dev_skills_root=Path(self.dev_skills_root),
                ),
                "execution_authority": {
                    "status": "present" if selected_paths else "missing",
                    "allowed_paths": selected_paths,
                    "actor": "builder",
                    "phase": phase,
                    "observed_phase": observed_phase,
                    "gate_contract": automation_gate_contract() if phase == "automation" else None,
                },
            }
            required = list(
                dict.fromkeys(
                    str(item).strip()
                    for item in required_facets or []
                    if str(item).strip()
                )
            )
            unknown_facets = sorted(set(required) - set(facets))
            if unknown_facets:
                raise BuilderWorkflowError(
                    f"unknown required context facet: {unknown_facets[0]}"
                )
            coverage = _facet_coverage(facets, required)
            if enforce_context_coverage and not coverage["ready"]:
                details = [
                    *(f"missing:{item}" for item in coverage["missing"]),
                    *(f"ambiguous:{item}" for item in coverage["ambiguous"]),
                ]
                raise BuilderWorkflowError(
                    "Builder context is insufficient before model submission: "
                    + ", ".join(details)
                )
            packet_body: dict[str, Any] = {
                "schema": BUILDER_CONTEXT_PACKET_SCHEMA,
                "project": {
                    "ref": f"{kind}:{project_id}",
                    "object_type": kind,
                    "object_id": project_id,
                    "manifest_ref": manifest_name,
                    "manifest_version": str(manifest.get("version") or "").strip()
                    or None,
                    "manifest_digest": f"sha256:{hashlib.sha256(manifest_raw).hexdigest()}",
                    "application_project_ref": str(
                        application_project_ref or ""
                    ).strip()
                    or None,
                },
                "change": {
                    "change_id": change["change_id"],
                    "intent": scoped_intent or change.get("request"),
                    "request_addenda": (
                        []
                        if scoped_source_ids or issue_scope == "current_iteration"
                        else copy.deepcopy(change.get("request_addenda") or [])
                    ),
                    "route": change.get("route"),
                    "gate": change.get("gate"),
                    "status": change.get("status"),
                    "issues": scoped_issues,
                    "issue_phase_projection": phase_projection,
                    "specification_delta": copy.deepcopy(
                        change.get("specification_delta")
                    ),
                    "acceptance_constraints": copy.deepcopy(
                        change.get("acceptance_constraints") or []
                    ),
                    "reviews": active_reviews,
                    "source_message_ids": (
                        scoped_source_ids
                        if scoped_source_ids or issue_scope == "current_iteration"
                        else copy.deepcopy(change.get("source_message_ids") or [])
                    ),
                    "teacher_candidate_refs": copy.deepcopy(
                        change.get("teacher_candidate_refs") or []
                    ),
                    "promotion_privacy_scope": change.get("promotion_privacy_scope"),
                },
                "base": {
                    "application_specification": copy.deepcopy(
                        workflow["application_specification"]
                    ),
                    "source": copy.deepcopy(change.get("base_ref")),
                    "release": copy.deepcopy(
                        _mapping(workflow.get("delivery")).get("base_release")
                    ),
                    "release_digest": _mapping(workflow.get("delivery")).get(
                        "base_release_digest"
                    ),
                },
                "artifacts": {
                    "prototype": copy.deepcopy(_mapping(workflow.get("prototype"))),
                    "implementation": copy.deepcopy(
                        _mapping(workflow.get("automation"))
                    ),
                    "trial": copy.deepcopy(_mapping(workflow.get("delivery"))),
                    "publication": copy.deepcopy(_mapping(workflow.get("publication"))),
                },
                "dependencies": dependencies[:200],
                "allowed_paths": selected_paths,
                "instruction_refs": [
                    str(item).strip()
                    for item in instruction_refs or []
                    if str(item).strip()
                ][:100],
                "previous_run": previous_run,
                "conversation": bounded_conversation,
                "pending_actions": bounded_pending_actions,
                "execution_scope": {
                    "source_message_ids": scoped_source_ids,
                    "repair_ids": scoped_repair_ids,
                    "issue_scope": issue_scope,
                    "active": bool(
                        scoped_source_ids
                        or scoped_repair_ids
                        or issue_scope == "current_iteration"
                    ),
                },
                "run": {"purpose": purpose},
                "facets": facets,
                "coverage": coverage,
                "budget": {
                    "max_state_bytes": _MAX_STATE_BYTES,
                    "issue_count": len(scoped_issues),
                    "acceptance_constraint_count": len(
                        change.get("acceptance_constraints") or []
                    ),
                    "run_count": len(change.get("runs") or []),
                    "source_message_ref_count": len(
                        scoped_source_ids or change.get("source_message_ids") or []
                    ),
                    "conversation_message_count": len(
                        (bounded_conversation or {}).get("messages") or []
                    ),
                    "conversation_segment_count": len(
                        (bounded_conversation or {}).get("segments") or []
                    ),
                    "memory_item_count": len(
                        (bounded_conversation or {}).get("memory") or []
                    ),
                    "pending_action_ref_count": len(bounded_pending_actions),
                    "active_review_count": len(active_reviews),
                    "active_repair_count": int(repair_context.get("active_count") or 0),
                    "required_facet_count": len(required),
                    "missing_facet_count": len(coverage["missing"]),
                    "ambiguous_facet_count": len(coverage["ambiguous"]),
                },
            }
            packet = {
                **packet_body,
                "digest": _stable_digest(packet_body),
                "built_at": _now(),
            }
            if persist:
                workflow["context_packet"] = copy.deepcopy(packet)
                change["context_packet_digest"] = packet["digest"]
                workflow["change"] = _normalize_change(change)
                workflow["change_set"] = _change_set_compatibility(workflow["change"])
                state["workflow"] = workflow
                state["updated_at"] = packet["built_at"]
                self._write_state(kind, project_id, state)

        if persist and callable(self.event_sink):
            self.event_sink(self.describe(kind, project_id))
        return copy.deepcopy(packet)

    @staticmethod
    def _require_active(workflow: Mapping[str, Any], phase: str, action: str) -> None:
        active = str(workflow.get("active_phase") or "prototype")
        if active != phase:
            raise BuilderWorkflowError(
                f"{action} requires active {phase}; active phase is {active}"
            )

    def _apply_transition(
        self,
        workflow: dict[str, Any],
        action: str,
        metadata: Mapping[str, Any],
        *,
        changed_at: str,
        project_id: str,
    ) -> None:
        prototype = workflow["prototype"]
        automation = workflow["automation"]
        delivery = workflow["delivery"]
        publication = workflow["publication"]
        change_set = _normalize_change_set(workflow.get("change_set"))
        workflow["change_set"] = change_set

        def require_change_set(change_set_id: Any = None) -> dict[str, Any]:
            current = workflow.get("change_set")
            if not isinstance(current, dict):
                raise BuilderWorkflowError("an active change set is required")
            expected = str(change_set_id or current.get("change_set_id") or "").strip()
            if expected != str(current.get("change_set_id") or ""):
                raise BuilderWorkflowError(
                    "change set identity does not match the active change set"
                )
            if str(current.get("status") or "") in _CHANGE_SET_TERMINAL_STATES:
                raise BuilderWorkflowError("the active change set is already terminal")
            return current

        def update_change_set(
            *, status: str | None = None, gate: str | None = None
        ) -> None:
            current = workflow.get("change_set")
            if not isinstance(current, dict):
                return
            if status:
                current["status"] = status
            if gate:
                current["gate"] = gate
            current["updated_at"] = changed_at

        def add_change_evidence(change_id: Any) -> None:
            token = str(change_id or "").strip()
            current = workflow.get("change_set")
            if not token or not isinstance(current, dict):
                return
            members = [
                str(item).strip()
                for item in current.get("member_change_ids") or []
                if str(item).strip()
            ]
            if token not in members:
                members.append(token)
            current["member_change_ids"] = members[-100:]
            current["updated_at"] = changed_at

        def canonical_change() -> dict[str, Any]:
            current = require_change_set(
                metadata.get("change_id") or metadata.get("change_set_id")
            )
            existing = _normalize_change(workflow.get("change"))
            if existing is not None:
                return existing
            created = _normalize_change(
                {
                    **current,
                    "change_id": current["change_set_id"],
                    "project_ref": str(
                        _mapping(metadata.get("constraint")).get("project_ref") or ""
                    ).strip()
                    or None,
                    "runs": [],
                    "acceptance_constraints": [],
                }
            )
            if created is None:
                raise BuilderWorkflowError("an active Change is required")
            return created

        def invalidate_delivery(reason: str) -> None:
            if str(delivery.get("status") or "idle") in {
                "checkpoint",
                "trial",
                "accepted",
            }:
                delivery.update(
                    {
                        "status": "stale",
                        "stale_reason": reason,
                        "stale_at": changed_at,
                    }
                )

        if action in {"cancel_change", "supersede_change"}:
            current = canonical_change()
            current["status"] = (
                "rejected" if action == "cancel_change" else "superseded"
            )
            current["gate"] = "complete"
            current["updated_at"] = changed_at
            workflow["change"] = _normalize_change(current)
            workflow["change_set"] = _change_set_compatibility(workflow["change"])
            workflow["context_packet"] = None
            workflow["pending_transition"] = None
            return

        if action == "plan_change_set":
            change_set_id = str(metadata.get("change_set_id") or "").strip()
            if not change_set_id:
                raise BuilderWorkflowError("change_set_id is required")
            existing = workflow.get("change_set")
            existing_change_set_id = str(
                (existing or {}).get("change_set_id")
                if isinstance(existing, Mapping)
                else ""
            ).strip()
            if (
                isinstance(existing, Mapping)
                and str(existing.get("status") or "") not in _CHANGE_SET_TERMINAL_STATES
            ):
                supersedes = str(metadata.get("supersedes_change_set_id") or "").strip()
                if supersedes != str(existing.get("change_set_id") or ""):
                    raise BuilderWorkflowError(
                        "an active change set already exists; supersedes_change_set_id is required"
                    )
            raw_issues = metadata.get("issues")
            if not isinstance(raw_issues, (list, tuple)) or not raw_issues:
                raise BuilderWorkflowError("change set requires at least one issue")
            _reject_transport_corruption(
                metadata.get("request"), field="change set request"
            )
            _reject_transport_corruption(raw_issues, field="change set issues")
            if len(raw_issues) > _MAX_CHANGE_ISSUES:
                raise BuilderWorkflowError(
                    f"change set supports at most {_MAX_CHANGE_ISSUES} issues"
                )
            from .issue_planning import decompose_issues
            try:
                raw_issues = decompose_issues(raw_issues, maximum=_MAX_CHANGE_ISSUES)
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            issues = [
                _normalize_issue(item, index=index)
                for index, item in enumerate(raw_issues, start=1)
            ]
            issue_ids = [item["issue_id"] for item in issues]
            if len(set(issue_ids)) != len(issue_ids):
                raise BuilderWorkflowError("change set issue_ids must be unique")
            route = (
                "prototype_first"
                if any(item["lane"] == "prototype" for item in issues)
                else "automation_direct"
            )
            gate = "prototype" if route == "prototype_first" else "automation"
            if existing_change_set_id != change_set_id:
                # A Project may retain a completed/published Automation as
                # lineage while a new canonical Change becomes active. Reset
                # only the compatibility head; immutable predecessor evidence
                # remains in the Change portfolio and publication records.
                _reset_compatibility_head_for_new_change(
                    workflow,
                    prototype_first=route == "prototype_first",
                )
            workflow["change_set"] = {
                "schema": BUILDER_CHANGE_SET_SCHEMA,
                "change_set_id": change_set_id,
                "request": _bounded_text(
                    metadata.get("request"), field="change set request", max_length=4000
                ),
                "request_addenda": [],
                "route": route,
                "gate": gate,
                "status": "planned",
                "issues": issues,
                "member_change_ids": [change_set_id],
                "source_message_ids": [
                    str(item).strip()
                    for item in metadata.get("source_message_ids") or []
                    if str(item).strip()
                ][-100:],
                "created_at": changed_at,
                "updated_at": changed_at,
                "supersedes_change_set_id": str(
                    metadata.get("supersedes_change_set_id") or ""
                ).strip()
                or None,
            }
            planned_prototype = workflow["prototype"]
            planned_prototype["acceptance_required"] = bool(
                route == "prototype_first"
                and metadata.get("prototype_acceptance_required")
            )
            planned_prototype["acceptance"] = None
            interaction = _mapping(workflow.get("interaction"))
            interaction["conversation_focus"] = f"change:{change_set_id}"
            workflow["interaction"] = interaction
            return
        if action == "change_issues_added":
            current = require_change_set(metadata.get("change_set_id"))
            raw_issues = metadata.get("issues")
            if not isinstance(raw_issues, (list, tuple)) or not raw_issues:
                raise BuilderWorkflowError(
                    "change set extension requires at least one issue"
                )
            _reject_transport_corruption(
                metadata.get("request"), field="change set request addendum"
            )
            _reject_transport_corruption(raw_issues, field="change set issues")
            existing_issues = [
                item for item in current.get("issues") or [] if isinstance(item, dict)
            ]
            if len(existing_issues) + len(raw_issues) > _MAX_CHANGE_ISSUES:
                raise BuilderWorkflowError(
                    f"change set supports at most {_MAX_CHANGE_ISSUES} issues"
                )
            known_ids = {str(item.get("issue_id") or "") for item in existing_issues}
            from .issue_planning import decompose_issues, verify_decomposition
            try:
                raw_issues = decompose_issues(raw_issues,
                    maximum=_MAX_CHANGE_ISSUES-len(existing_issues), reserved_ids=known_ids)
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            additions: list[dict[str, Any]] = []
            for index, item in enumerate(raw_issues, start=len(existing_issues) + 1):
                issue = _normalize_issue(item, index=index)
                if issue["issue_id"] in known_ids:
                    raise BuilderWorkflowError(
                        f"duplicate change set issue_id: {issue['issue_id']}"
                    )
                known_ids.add(issue["issue_id"])
                additions.append(issue)
            try:
                verify_decomposition([*existing_issues, *additions])
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            current["issues"] = [*existing_issues, *additions]
            addendum = str(metadata.get("request") or "").strip()
            if addendum:
                current["request_addenda"] = [
                    *list(current.get("request_addenda") or []),
                    _bounded_text(
                        addendum,
                        field="change set request addendum",
                        max_length=4000,
                    ),
                ][-50:]
            source_message_ids = [
                str(item).strip()
                for item in current.get("source_message_ids") or []
                if str(item).strip()
            ]
            for message_id in metadata.get("source_message_ids") or []:
                token = str(message_id).strip()
                if token and token not in source_message_ids:
                    source_message_ids.append(token)
            current["source_message_ids"] = source_message_ids[-100:]
            add_change_evidence(metadata.get("change_id"))
            invalidate_delivery("change_set_extended")
            prototype_added = any(item.get("lane") == "prototype" for item in additions)
            prototype_pending = any(
                item.get("lane") == "prototype"
                and item.get("status") not in {"resolved", "deferred"}
                for item in current.get("issues") or []
                if isinstance(item, Mapping)
            )
            if prototype_added or prototype_pending:
                workflow["active_phase"] = "prototype"
                automation.update(
                    {
                        "status": "not_started",
                        "source_prototype_revision": prototype.get("head_revision"),
                    }
                )
                prototype.update(
                    {"status": "working", "stable": False, "acceptance": None}
                )
                current["route"] = "prototype_first"
                update_change_set(
                    status="changes_requested" if prototype_added else "in_progress",
                    gate="prototype",
                )
            else:
                update_change_set(status="in_progress", gate="automation")
            return
        if action == "change_issue_updated":
            current = require_change_set(metadata.get("change_set_id"))
            issue_id = str(metadata.get("issue_id") or "").strip()
            status = str(metadata.get("status") or "").strip().lower()
            if status not in _ISSUE_STATES:
                raise BuilderWorkflowError(
                    "change set issue status must be open, in_progress, resolved, or deferred"
                )
            issue = next(
                (
                    item
                    for item in current.get("issues") or []
                    if item.get("issue_id") == issue_id
                ),
                None,
            )
            if not isinstance(issue, dict):
                raise BuilderWorkflowError(f"unknown change set issue_id: {issue_id}")
            issue["status"] = status
            if issue.get("lane") == "prototype" and status in {"open", "in_progress"}:
                prototype.update({"stable": False, "acceptance": None})
                update_change_set(status="changes_requested", gate="prototype")
                invalidate_delivery("prototype_issue_reopened")
            else:
                update_change_set(
                    status="in_progress" if status == "in_progress" else None
                )
            return
        if action == "change_issue_split":
            current = require_change_set(metadata.get("change_set_id"))
            issue_id = str(metadata.get("issue_id") or "").strip()
            source = next(
                (
                    item
                    for item in current.get("issues") or []
                    if item.get("issue_id") == issue_id
                ),
                None,
            )
            if not isinstance(source, dict):
                raise BuilderWorkflowError(f"unknown change set issue_id: {issue_id}")
            if source.get("structural_status") != "active":
                raise BuilderWorkflowError("only an active issue can be split")
            raw_children = metadata.get("issues")
            if not isinstance(raw_children, (list, tuple)) or len(raw_children) < 2:
                raise BuilderWorkflowError(
                    "issue split requires at least two replacement issues"
                )
            existing = [
                item for item in current.get("issues") or [] if isinstance(item, dict)
            ]
            if len(existing) + len(raw_children) > _MAX_CHANGE_ISSUES:
                raise BuilderWorkflowError(
                    f"change set supports at most {_MAX_CHANGE_ISSUES} issues"
                )
            known = {str(item.get("issue_id") or "") for item in existing}
            children: list[dict[str, Any]] = []
            for index, raw in enumerate(raw_children, start=len(existing) + 1):
                child = _normalize_issue(raw, index=index)
                if child["issue_id"] in known:
                    raise BuilderWorkflowError(
                        f"duplicate change set issue_id: {child['issue_id']}"
                    )
                known.add(child["issue_id"])
                child["derived_from_issue_ids"] = [issue_id]
                children.append(child)
            source["status"] = "deferred"
            source["structural_status"] = "split"
            source["superseded_by_issue_ids"] = [item["issue_id"] for item in children]
            current["issues"] = [*existing, *children]
            prototype_pending = any(
                item.get("structural_status") == "active"
                and item.get("lane") == "prototype"
                and item.get("status") not in {"resolved", "deferred"}
                for item in current["issues"]
            )
            update_change_set(
                status="changes_requested",
                gate="prototype" if prototype_pending else "automation",
            )
            if prototype_pending:
                prototype.update({"stable": False, "acceptance": None})
            invalidate_delivery("issue_structure_changed")
            return
        if action == "change_issues_merged":
            current = require_change_set(metadata.get("change_set_id"))
            issue_ids = list(
                dict.fromkeys(
                    str(item).strip()
                    for item in metadata.get("issue_ids") or []
                    if str(item).strip()
                )
            )
            if len(issue_ids) < 2:
                raise BuilderWorkflowError(
                    "issue merge requires at least two source issues"
                )
            existing = [
                item for item in current.get("issues") or [] if isinstance(item, dict)
            ]
            sources = [item for item in existing if item.get("issue_id") in issue_ids]
            if len(sources) != len(issue_ids):
                raise BuilderWorkflowError("issue merge contains an unknown issue_id")
            if any(item.get("structural_status") != "active" for item in sources):
                raise BuilderWorkflowError("only active issues can be merged")
            merged = _normalize_issue(metadata.get("issue"), index=len(existing) + 1)
            if any(item.get("issue_id") == merged["issue_id"] for item in existing):
                raise BuilderWorkflowError(
                    f"duplicate change set issue_id: {merged['issue_id']}"
                )
            merged["derived_from_issue_ids"] = issue_ids
            for source in sources:
                source["status"] = "deferred"
                source["structural_status"] = "merged"
                source["superseded_by_issue_ids"] = [merged["issue_id"]]
            current["issues"] = [*existing, merged]
            update_change_set(
                status="changes_requested",
                gate="prototype" if merged["lane"] == "prototype" else "automation",
            )
            if merged["lane"] == "prototype":
                prototype.update({"stable": False, "acceptance": None})
            invalidate_delivery("issue_structure_changed")
            return
        if action == "change_evidence_recorded":
            require_change_set(metadata.get("change_set_id"))
            change_id = str(metadata.get("change_id") or "").strip()
            if not change_id:
                raise BuilderWorkflowError("change evidence requires change_id")
            add_change_evidence(change_id)
            return
        if action == "review_constraint_added":
            current_change = canonical_change()
            constraint = _normalize_acceptance_constraint(
                metadata.get("constraint"),
                change_id=current_change["change_id"],
            )
            constraints = list(current_change.get("acceptance_constraints") or [])
            if any(
                item.get("constraint_id") == constraint["constraint_id"]
                for item in constraints
            ):
                raise BuilderWorkflowError(
                    f"acceptance constraint already exists: {constraint['constraint_id']}"
                )
            if len(constraints) >= _MAX_ACCEPTANCE_CONSTRAINTS:
                raise BuilderWorkflowError(
                    f"a Change supports at most {_MAX_ACCEPTANCE_CONSTRAINTS} acceptance constraints"
                )
            constraints.append(constraint)
            current_change["acceptance_constraints"] = constraints
            workflow["change"] = current_change
            prototype.update({"stable": False, "acceptance": None})
            update_change_set(status="changes_requested", gate="prototype")
            invalidate_delivery("review_constraint_added")
            return
        if action == "review_constraints_evaluated":
            current_change = canonical_change()
            evaluations = metadata.get("evaluations")
            if not isinstance(evaluations, (list, tuple)) or not evaluations:
                raise BuilderWorkflowError(
                    "Review constraint evaluation requires results"
                )
            by_id = {
                str(item.get("constraint_id") or "").strip(): dict(item)
                for item in evaluations
                if isinstance(item, Mapping)
                and str(item.get("constraint_id") or "").strip()
            }
            if not by_id:
                raise BuilderWorkflowError(
                    "Review constraint evaluation requires identified results"
                )
            constraints = list(current_change.get("acceptance_constraints") or [])
            known = {str(item.get("constraint_id") or "") for item in constraints}
            unknown = sorted(set(by_id) - known)
            if unknown:
                raise BuilderWorkflowError(
                    f"unknown acceptance constraint: {unknown[0]}"
                )
            any_violation = False
            for constraint in constraints:
                evaluation = by_id.get(str(constraint.get("constraint_id") or ""))
                if evaluation is None:
                    continue
                status = str(evaluation.get("status") or "").strip().lower()
                if status not in {"satisfied", "violated", "unverifiable"}:
                    raise BuilderWorkflowError(
                        "invalid acceptance constraint evaluation status"
                    )
                constraint["status"] = status
                constraint["last_evaluation"] = copy.deepcopy(evaluation)
                constraint["updated_at"] = changed_at
                any_violation = any_violation or status != "satisfied"
            current_change["acceptance_constraints"] = constraints
            workflow["change"] = current_change
            if any_violation:
                prototype.update({"stable": False, "acceptance": None})
                update_change_set(status="changes_requested", gate="prototype")
            return
        if action == "review_constraint_superseded":
            current_change = canonical_change()
            constraint_id = str(metadata.get("constraint_id") or "").strip()
            reason = _bounded_text(
                metadata.get("reason"),
                field="constraint supersede reason",
                max_length=2000,
            )
            constraint = next(
                (
                    item
                    for item in current_change.get("acceptance_constraints") or []
                    if item.get("constraint_id") == constraint_id
                ),
                None,
            )
            if not isinstance(constraint, dict):
                raise BuilderWorkflowError(
                    f"unknown acceptance constraint: {constraint_id}"
                )
            if str(constraint.get("status") or "") == "superseded":
                raise BuilderWorkflowError(
                    "acceptance constraint is already superseded"
                )
            constraint["status"] = "superseded"
            constraint["updated_at"] = changed_at
            constraint["superseded_reason"] = reason
            constraint["superseded_by_ref"] = (
                str(metadata.get("superseded_by_ref") or "").strip() or None
            )
            workflow["change"] = current_change
            return
        if action == "prototype_revision_recorded":
            governed_state = str(
                _mapping(workflow.get("governed")).get("state") or ""
            ).strip()
            current = workflow.get("change_set")
            if (
                str(workflow.get("active_phase") or "prototype") == "automation"
                and governed_state == "prototype_editing"
                and isinstance(current, Mapping)
                and str(current.get("gate") or "") == "prototype"
            ):
                workflow["active_phase"] = "prototype"
                automation.update(
                    {
                        "status": "not_started",
                        "source_prototype_revision": prototype.get("head_revision"),
                    }
                )
                prototype.update({"status": "working", "stable": False})
            self._require_active(workflow, "prototype", action)
            revision = str(metadata.get("revision") or "").strip()
            if not revision:
                raise BuilderWorkflowError(
                    "Prototype revision recording requires revision"
                )
            if _kind(str(metadata.get("object_type") or "scenario")) != "scenario":
                raise BuilderWorkflowError(
                    "Prototype revisions are supported only for scenarios"
                )
            prototype.update(
                {
                    "status": "working",
                    "stable": False,
                    "head_revision": revision,
                    "revised_at": changed_at,
                    "acceptance": None,
                }
            )
            if bool(metadata.get("prototype_acceptance_required")):
                # Strict acceptance is monotonic for the active Change. Once a
                # Prototype carries authority-bearing contracts (for example a
                # CBS intent), later revisions must not silently fall back to
                # compatibility admission merely because the original empty
                # scaffold did not require an acceptance receipt.
                prototype["acceptance_required"] = True
            invalidate_delivery("prototype_revision_recorded")
            current = workflow.get("change_set")
            if isinstance(current, dict) and current.get("gate") == "prototype":
                update_change_set(status="in_progress", gate="prototype")
            add_change_evidence(metadata.get("change_id"))
            return
        if action == "request_prototype_review":
            self._require_active(workflow, "prototype", action)
            prototype.update({"status": "working", "stable": False})
            update_change_set(status="in_progress", gate="prototype")
            return
        if action == "prototype_experiment_recorded":
            self._require_active(workflow, "prototype", action)
            revision = str(metadata.get("revision") or "").strip()
            experiment_id = str(metadata.get("experiment_id") or "").strip()
            if not revision or not experiment_id:
                raise BuilderWorkflowError(
                    "Prototype experiment requires experiment_id and revision"
                )
            experiments = [
                dict(item)
                for item in prototype.get("experiments") or []
                if isinstance(item, Mapping)
            ]
            if any(item.get("experiment_id") == experiment_id for item in experiments):
                raise BuilderWorkflowError(
                    f"Prototype experiment already exists: {experiment_id}"
                )
            experiments.append(
                {
                    "experiment_id": experiment_id,
                    "revision": revision,
                    "status": "pending",
                    "base_revision": str(
                        metadata.get("base_revision")
                        or prototype.get("head_revision")
                        or ""
                    )
                    or None,
                    "created_at": changed_at,
                    "evidence_refs": [
                        str(item).strip()
                        for item in metadata.get("evidence_refs") or []
                        if str(item).strip()
                    ][:100],
                }
            )
            prototype["experiments"] = experiments[-50:]
            return
        if action in {"adopt_experiment", "discard_experiment"}:
            self._require_active(workflow, "prototype", action)
            experiment_id = str(metadata.get("experiment_id") or "").strip()
            experiments = [
                dict(item)
                for item in prototype.get("experiments") or []
                if isinstance(item, Mapping)
            ]
            experiment = next(
                (
                    item
                    for item in experiments
                    if item.get("experiment_id") == experiment_id
                ),
                None,
            )
            if not isinstance(experiment, dict):
                raise BuilderWorkflowError(
                    f"unknown Prototype experiment: {experiment_id}"
                )
            if str(experiment.get("status") or "") != "pending":
                raise BuilderWorkflowError("Prototype experiment is already decided")
            if action == "discard_experiment":
                experiment["status"] = "discarded"
                experiment["decided_at"] = changed_at
                experiment["reason"] = _bounded_text(
                    metadata.get("reason"),
                    field="experiment discard reason",
                    max_length=1000,
                )
                prototype["experiments"] = experiments
                return
            if not bool(metadata.get("confirmed")):
                raise BuilderWorkflowError(
                    "adopting a Prototype experiment requires confirmation"
                )
            prototype.update(
                {
                    "head_revision": experiment["revision"],
                    "status": "working",
                    "stable": False,
                    "revised_at": changed_at,
                    "acceptance": None,
                }
            )
            experiment["status"] = "adopted"
            experiment["decided_at"] = changed_at
            prototype["experiments"] = experiments
            invalidate_delivery("prototype_experiment_adopted")
            update_change_set(status="in_progress", gate="prototype")
            return
        if action == "stabilize_prototype":
            governed_state = str(
                _mapping(workflow.get("governed")).get("state") or ""
            ).strip()
            if (
                str(workflow.get("active_phase") or "prototype") == "automation"
                and governed_state == "prototype_editing"
                and str(prototype.get("acceptance_invalidation_reason") or "")
                == "prototype_acceptance_refresh"
            ):
                workflow["active_phase"] = "prototype"
                automation.update(
                    {
                        "status": "not_started",
                        "source_prototype_revision": prototype.get("head_revision"),
                    }
                )
            self._require_active(workflow, "prototype", action)
            prototype.update(
                {"status": "working", "stable": True, "stabilized_at": changed_at}
            )
            prototype["head_revision"] = metadata.get("revision") or prototype.get(
                "head_revision"
            )
            if isinstance(metadata.get("acceptance"), Mapping):
                prototype["acceptance"] = copy.deepcopy(dict(metadata["acceptance"]))
            current = workflow.get("change_set")
            if isinstance(current, dict) and current.get("gate") == "prototype":
                for issue in current.get("issues") or []:
                    if (
                        isinstance(issue, dict)
                        and issue.get("lane") == "prototype"
                        and issue.get("status") != "deferred"
                    ):
                        issue["status"] = "resolved"
                update_change_set(status="approved", gate="automation")
            return
        if action == "prototype_acceptance_invalidated":
            workflow["active_phase"] = "prototype"
            automation.update(
                {
                    "status": "not_started",
                    "source_prototype_revision": prototype.get("head_revision"),
                }
            )
            prototype.update(
                {
                    "status": "working",
                    "stable": False,
                    "acceptance": None,
                    "acceptance_invalidated_at": changed_at,
                    "acceptance_invalidation_reason": str(
                        metadata.get("reason") or "prototype_acceptance_refresh"
                    ),
                }
            )
            update_change_set(status="changes_requested", gate="prototype")
            invalidate_delivery("prototype_acceptance_invalidated")
            return
        if action == "revise_prototype":
            # The governed workflow exposes this command from Prototype review,
            # verification and Trial review. Keep the compatibility projection
            # in lockstep instead of forcing callers through an unrelated
            # acceptance-constraint transition.
            workflow["active_phase"] = "prototype"
            automation.update(
                {
                    "status": "not_started",
                    "source_prototype_revision": prototype.get("head_revision"),
                }
            )
            prototype.update(
                {
                    "status": "working",
                    "stable": False,
                    "acceptance": None,
                    "acceptance_invalidated_at": changed_at,
                    "acceptance_invalidation_reason": str(
                        metadata.get("reason") or "prototype_revision_requested"
                    ),
                }
            )
            update_change_set(status="changes_requested", gate="prototype")
            invalidate_delivery("prototype_revision_requested")
            return
        if action in {"handoff_to_automation", "automation_started"}:
            governed_state = str(
                _mapping(workflow.get("governed")).get("state") or ""
            ).strip()
            if (
                str(workflow.get("active_phase") or "prototype") != "prototype"
                and governed_state == "automation_ready"
            ):
                # Upgrade an already planned Change persisted by an older
                # compatibility projection. Canonical admission is the
                # authority; predecessor results stay in the portfolio.
                _reset_compatibility_head_for_new_change(
                    workflow,
                    prototype_first=False,
                )
            self._require_active(workflow, "prototype", action)
            source_revision = str(
                metadata.get("source_prototype_revision") or ""
            ).strip()
            if source_revision.lower().startswith("ui "):
                source_revision = source_revision[3:].strip()
            source_revision = (
                source_revision
                or str(prototype.get("head_revision") or "").strip()
                or None
            )
            prototype.update(
                {"status": "frozen", "stable": True, "frozen_at": changed_at}
            )
            prototype["head_revision"] = source_revision
            automation["iteration"] = int(automation.get("iteration") or 0) + 1
            workflow["active_phase"] = "automation"
            automation.update(
                {
                    "status": "working",
                    "source_prototype_revision": source_revision,
                    "head_task_id": metadata.get("task_id")
                    or automation.get("head_task_id"),
                    "started_at": changed_at,
                    "completed_at": None,
                    "error": None,
                    "prototype_acceptance_digest": str(
                        _mapping(prototype.get("acceptance")).get("digest") or ""
                    )
                    or None,
                }
            )
            invalidate_delivery("automation_started")
            workflow["pending_transition"] = None
            update_change_set(status="in_progress", gate="automation")
            add_change_evidence(metadata.get("change_id"))
            return
        if action == "automation_iteration_started":
            self._require_active(workflow, "automation", action)
            status = str(automation.get("status") or "")
            reconciliation = bool(metadata.get("reconciliation"))
            next_task_id = str(metadata.get("task_id") or "").strip()
            previous_task_id = str(automation.get("head_task_id") or "").strip()
            reconciles_stale_working_state = bool(
                status == "working"
                and next_task_id
                and next_task_id != previous_task_id
            )
            if (
                status not in {"completed", "failed"}
                and not reconciles_stale_working_state
            ):
                raise BuilderWorkflowError(
                    "a new Automation iteration requires a completed or failed Automation result"
                )
            if not reconciliation:
                automation["iteration"] = int(automation.get("iteration") or 0) + 1
            automation.update(
                {
                    "status": "working",
                    "head_task_id": metadata.get("task_id")
                    or automation.get("head_task_id"),
                    "started_at": changed_at,
                    "completed_at": None,
                    "error": None,
                }
            )
            invalidate_delivery("automation_iteration_started")
            workflow["pending_transition"] = None
            update_change_set(status="in_progress", gate="automation")
            add_change_evidence(metadata.get("change_id"))
            return
        if action == "automation_completed":
            self._require_active(workflow, "automation", action)
            automation.update(
                {
                    "status": "completed",
                    "head_task_id": metadata.get("task_id")
                    or automation.get("head_task_id"),
                    "snapshot_task_id": metadata.get("task_id")
                    or automation.get("snapshot_task_id"),
                    "result_version": metadata.get("version")
                    or automation.get("result_version"),
                    "snapshot_path": metadata.get("snapshot_path")
                    or automation.get("snapshot_path"),
                    "completed_at": changed_at,
                    "error": None,
                }
            )
            current = workflow.get("change_set")
            if isinstance(current, dict):
                for issue in current.get("issues") or []:
                    if (
                        isinstance(issue, dict)
                        and issue.get("lane") == "automation"
                        and issue.get("status") != "deferred"
                    ):
                        issue["status"] = "resolved"
                update_change_set(status="implemented", gate="trial")
                add_change_evidence(metadata.get("change_id"))
            return
        if action == "automation_failed":
            self._require_active(workflow, "automation", action)
            automation.update(
                {
                    "status": "failed",
                    "head_task_id": metadata.get("task_id")
                    or automation.get("head_task_id"),
                    "error": metadata.get("error"),
                    "completed_at": changed_at,
                }
            )
            workflow["pending_transition"] = None
            update_change_set(status="blocked", gate="automation")
            add_change_evidence(metadata.get("change_id"))
            return
        if action == "request_return_to_prototype":
            self._require_active(workflow, "automation", action)
            if str(automation.get("status") or "") != "completed":
                raise BuilderWorkflowError(
                    "return to prototype requires completed automation"
                )
            automation["status"] = "adapting"
            automation.pop("adaptation_error", None)
            automation.pop("adaptation_failed_at", None)
            workflow["pending_transition"] = {
                "action": "return_to_prototype",
                "requested_at": changed_at,
                "task_id": metadata.get("task_id"),
            }
            return
        if action == "return_to_prototype_failed":
            self._require_active(workflow, "automation", action)
            status = str(automation.get("status") or "")
            recoverable_failed_state = bool(
                status == "failed" and automation.get("snapshot_path")
            )
            if status != "adapting" and not recoverable_failed_state:
                raise BuilderWorkflowError(
                    "failed Prototype adaptation recovery requires adapting Automation or a retained snapshot"
                )
            automation.update(
                {
                    "status": "completed",
                    "error": None,
                    "adaptation_error": metadata.get("error"),
                    "adaptation_failed_at": changed_at,
                }
            )
            workflow["pending_transition"] = None
            return
        if action == "return_to_prototype":
            self._require_active(workflow, "automation", action)
            if str(automation.get("status") or "") not in {"adapting", "completed"}:
                raise BuilderWorkflowError(
                    "return to prototype requires completed adaptation"
                )
            automation.update({"status": "frozen", "frozen_at": changed_at})
            automation.pop("adaptation_error", None)
            automation.pop("adaptation_failed_at", None)
            workflow["active_phase"] = "prototype"
            prototype.update(
                {
                    "status": "working",
                    "stable": False,
                    "head_revision": metadata.get("revision")
                    or prototype.get("head_revision"),
                    "derived_from_automation_task": metadata.get("task_id")
                    or automation.get("head_task_id"),
                    "resumed_at": changed_at,
                }
            )
            invalidate_delivery("returned_to_prototype")
            workflow["pending_transition"] = None
            update_change_set(status="in_progress", gate="prototype")
            add_change_evidence(metadata.get("change_id"))
            return
        if action == "checkpoint_recorded":
            change_id = str(metadata.get("change_id") or "").strip()
            package_digest = str(metadata.get("package_digest") or "").strip()
            source_revision = str(metadata.get("source_revision") or "").strip()
            if not change_id or not package_digest or not source_revision:
                raise BuilderWorkflowError(
                    "checkpoint requires change, package, and source identities"
                )
            checkpoint_version = str(metadata.get("version") or "").strip() or None
            checkpoint_ref = str(metadata.get("checkpoint_ref") or "").strip() or None
            checkpoint_versions = _mapping(workflow.get("checkpoint_versions"))
            if checkpoint_version:
                checkpoint_key = (
                    f"{checkpoint_ref}@{checkpoint_version}"
                    if checkpoint_ref
                    else checkpoint_version
                )
                previous = _mapping(checkpoint_versions.get(checkpoint_key))
                previous_digest = str(previous.get("package_digest") or "").strip()
                if previous_digest and previous_digest != package_digest:
                    raise BuilderWorkflowError(
                        "DEV checkpoint artifact version already maps to different bytes; "
                        "bump the version before checkpointing"
                    )
                checkpoint_versions[checkpoint_key] = {
                    "checkpoint_ref": checkpoint_ref,
                    "version": checkpoint_version,
                    "package_digest": package_digest,
                    "source_revision": source_revision,
                    "recorded_at": changed_at,
                }
                workflow["checkpoint_versions"] = checkpoint_versions
            rebase_plan = delivery.get("rebase_plan")
            has_rebase_plan = isinstance(rebase_plan, Mapping)
            replaces_candidate_id = (
                delivery.get("candidate_id") or delivery.get("replaces_candidate_id")
                if has_rebase_plan
                else None
            )
            delivery.clear()
            delivery.update(
                {
                    "status": "checkpoint",
                    "checkpoint_change_id": change_id,
                    "package_digest": package_digest,
                    "source_revision": source_revision,
                    "version": checkpoint_version,
                    "checkpoint_ref": checkpoint_ref,
                    "checkpoint_at": changed_at,
                    "candidate_id": None,
                    "release_digest": None,
                    "base_release": None,
                    "trial_workspace": None,
                    "prepared_at": None,
                    "decided_at": None,
                    "replaces_candidate_id": replaces_candidate_id,
                    "rebase_plan": dict(rebase_plan) if has_rebase_plan else None,
                }
            )
            add_change_evidence(change_id)
            update_change_set(status="checkpointed", gate="trial")
            return
        if action == "candidate_preparation_started":
            self._require_active(workflow, "automation", action)
            if str(automation.get("status") or "") != "completed":
                raise BuilderWorkflowError(
                    "trial activation requires completed automation"
                )
            delivery_status = str(delivery.get("status") or "")
            reconciles_observed_result = (
                delivery_status == "activating"
                and str(metadata.get("reconciliation") or "")
                == "external_trial_result_observed"
            )
            if delivery_status != "checkpoint" and not reconciles_observed_result:
                raise BuilderWorkflowError(
                    "trial activation requires an exact checkpoint"
                )
            delivery.update(
                {
                    "status": "activating",
                    "activity_attempt_id": str(
                        metadata.get("activity_attempt_id") or ""
                    ).strip()
                    or None,
                    "activation_started_at": changed_at,
                    "activation_error": None,
                }
            )
            update_change_set(status="trial_waiting", gate="trial")
            return
        if action == "candidate_prepared":
            self._require_active(workflow, "automation", action)
            if str(automation.get("status") or "") != "completed":
                raise BuilderWorkflowError(
                    "candidate preparation requires completed automation"
                )
            if str(delivery.get("status") or "") not in {"activating", "checkpoint"}:
                raise BuilderWorkflowError(
                    "candidate result requires an active Trial activity"
                )
            candidate_id = str(metadata.get("candidate_id") or "").strip()
            release_digest = str(metadata.get("release_digest") or "").strip()
            package_digest = str(metadata.get("package_digest") or "").strip()
            if not candidate_id or not release_digest or not package_digest:
                raise BuilderWorkflowError(
                    "candidate preparation requires candidate, release, and package identities"
                )
            delivery.clear()
            delivery.update(
                {
                    "status": "trial",
                    "candidate_id": candidate_id,
                    "release": metadata.get("release"),
                    "release_digest": release_digest,
                    "package_digest": package_digest,
                    "base_release": metadata.get("base_release"),
                    "base_release_digest": metadata.get("base_release_digest"),
                    "trial_workspace": metadata.get("trial_workspace"),
                    "prepared_at": changed_at,
                    "decided_at": None,
                    "stale_reason": None,
                    "permission_decision": (
                        dict(metadata["permission_decision"])
                        if isinstance(metadata.get("permission_decision"), Mapping)
                        else {"approved": bool(metadata["permission_decision"])}
                        if isinstance(metadata.get("permission_decision"), bool)
                        else None
                    ),
                }
            )
            update_change_set(status="trial", gate="trial")
            return
        if action in {"candidate_preparation_failed", "candidate_preparation_unknown"}:
            if str(delivery.get("status") or "") != "activating":
                raise BuilderWorkflowError(
                    "Trial failure requires an active Trial activity"
                )
            unknown = action == "candidate_preparation_unknown"
            delivery.update(
                {
                    "status": "unknown" if unknown else "checkpoint",
                    "activation_error": str(
                        metadata.get("error") or "trial_activation_failed"
                    )[:1000],
                    "activation_finished_at": changed_at,
                }
            )
            update_change_set(
                status="reconciliation_required" if unknown else "checkpointed",
                gate="trial",
            )
            return
        if action in {"candidate_accepted", "candidate_rejected"}:
            if str(delivery.get("status") or "") != "trial":
                raise BuilderWorkflowError(
                    "candidate decision requires an active trial"
                )
            candidate_id = str(metadata.get("candidate_id") or "").strip()
            if candidate_id != str(delivery.get("candidate_id") or ""):
                raise BuilderWorkflowError(
                    "candidate decision does not match the active trial"
                )
            candidate_digest = str(metadata.get("candidate_digest") or "").strip()
            expected_digest = str(
                delivery.get("package_digest") or delivery.get("release_digest") or ""
            ).strip()
            if not candidate_digest or candidate_digest != expected_digest:
                raise BuilderWorkflowError(
                    "candidate decision requires the exact immutable candidate digest"
                )
            delivery.update(
                {
                    "status": "accepted"
                    if action == "candidate_accepted"
                    else "rejected",
                    "decided_at": changed_at,
                    "decision_observations": list(metadata.get("observations") or ()),
                }
            )
            update_change_set(
                status="accepted"
                if action == "candidate_accepted"
                else "changes_requested",
                gate="publication" if action == "candidate_accepted" else "automation",
            )
            return
        if action == "candidate_stale":
            candidate_id = str(metadata.get("candidate_id") or "").strip()
            if candidate_id != str(delivery.get("candidate_id") or ""):
                raise BuilderWorkflowError(
                    "stale candidate does not match the active delivery"
                )
            rebase_plan = metadata.get("rebase_plan")
            if not isinstance(rebase_plan, Mapping):
                raise BuilderWorkflowError(
                    "stale candidate requires an exact rebase plan"
                )
            delivery.update(
                {
                    "status": "stale",
                    "stale_reason": rebase_plan.get("stale_reason")
                    or "base_release_moved",
                    "stale_at": changed_at,
                    "replaces_candidate_id": candidate_id,
                    "rebase_plan": dict(rebase_plan),
                }
            )
            update_change_set(status="rebase_required", gate="automation")
            return
        if action == "publication_started":
            self._require_active(workflow, "automation", action)
            if str(automation.get("status") or "") != "completed":
                raise BuilderWorkflowError("publication requires completed automation")
            if (
                str(delivery.get("status") or "") == "publication_waiting"
                and str(publication.get("status") or "") == "publishing"
            ):
                # The compatibility projection may already contain the local
                # waiting mutation when an externally completed promotion is
                # being reconciled into a newer canonical attempt.  Re-admit
                # only the governed transition; do not reset timestamps or
                # dispatch the publication activity here.
                return
            if str(delivery.get("status") or "") != "accepted":
                raise BuilderWorkflowError(
                    "publication requires an accepted candidate trial"
                )
            delivery["status"] = "publication_waiting"
            publication.update(
                {
                    "status": "publishing",
                    "activity_attempt_id": str(
                        metadata.get("activity_attempt_id") or ""
                    ).strip()
                    or None,
                    "started_at": changed_at,
                    "error": None,
                }
            )
            update_change_set(status="publication_waiting", gate="publication")
            return
        if action == "publish":
            self._require_active(workflow, "automation", action)
            if str(automation.get("status") or "") != "completed":
                raise BuilderWorkflowError("publication requires completed automation")
            if str(delivery.get("status") or "") not in {
                "accepted",
                "publication_waiting",
            }:
                raise BuilderWorkflowError(
                    "publication result requires an active Publication activity"
                )
            candidate_id = str(metadata.get("candidate_id") or "").strip()
            if candidate_id != str(delivery.get("candidate_id") or ""):
                raise BuilderWorkflowError(
                    "publication candidate does not match the accepted trial"
                )
            candidate_digest = str(metadata.get("candidate_digest") or "").strip()
            expected_digest = str(
                delivery.get("package_digest") or delivery.get("release_digest") or ""
            ).strip()
            if not candidate_digest or candidate_digest != expected_digest:
                raise BuilderWorkflowError(
                    "publication requires the exact immutable candidate digest"
                )
            version = str(metadata.get("version") or "").strip()
            if not version:
                raise BuilderWorkflowError("publication version is required")
            release_digest = str(delivery.get("release_digest") or "").strip()
            package_digest = str(delivery.get("package_digest") or "").strip()
            try:
                release_record = applied_release_record(
                    project_id=project_id,
                    candidate_id=candidate_id,
                    version=version,
                    release_digest=release_digest,
                    package_digest=package_digest,
                    apply_evidence=_mapping(metadata.get("apply_evidence")),
                    recorded_at=changed_at,
                )
            except ValueError as exc:
                raise BuilderWorkflowError(str(exc)) from exc
            publication.update(
                {
                    "status": "published",
                    "current_version": version,
                    "published_at": changed_at,
                    "source_automation_task": metadata.get("task_id")
                    or automation.get("head_task_id"),
                    "release": metadata.get("release"),
                    "release_record": release_record,
                }
            )
            delivery.update(
                {
                    "status": "published",
                    "published_at": changed_at,
                    "approval": release_record["approval"],
                    "activation": release_record["activation"],
                    "rollback": release_record["rollback"],
                }
            )
            update_change_set(status="published", gate="complete")
            return
        if action in {"publication_failed", "publication_unknown"}:
            if str(delivery.get("status") or "") != "publication_waiting":
                raise BuilderWorkflowError(
                    "Publication failure requires an active Publication activity"
                )
            unknown = action == "publication_unknown"
            publication.update(
                {
                    "status": "unknown" if unknown else "failed",
                    "error": str(metadata.get("error") or "publication_failed")[:1000],
                    "finished_at": changed_at,
                }
            )
            delivery["status"] = "unknown" if unknown else "accepted"
            update_change_set(
                status="reconciliation_required" if unknown else "accepted",
                gate="publication",
            )
            return
        if action in {
            "reconcile_automation",
            "reconcile_verification",
            "reconcile_publication",
        }:
            current = workflow.get("change_set")
            if (
                not isinstance(current, dict)
                or str(current.get("status") or "") != "reconciliation_required"
            ):
                raise BuilderWorkflowError(
                    "workflow reconciliation requires an unknown external outcome"
                )
            evidence_refs = [
                str(item).strip()
                for item in metadata.get("evidence_refs") or []
                if str(item).strip()
            ][:100]
            history = [
                dict(item)
                for item in workflow.get("reconciliation_history") or []
                if isinstance(item, Mapping)
            ]
            history.append(
                {
                    "action": action,
                    "at": changed_at,
                    "actor": str(metadata.get("actor") or "builder"),
                    "evidence_refs": evidence_refs,
                    "previous_delivery_status": str(delivery.get("status") or ""),
                    "previous_publication_status": str(publication.get("status") or ""),
                    "previous_error": (
                        publication.get("error")
                        if action == "reconcile_publication"
                        else delivery.get("activation_error")
                    ),
                }
            )
            workflow["reconciliation_history"] = history[-50:]
            if action == "reconcile_publication":
                if (
                    str(delivery.get("status") or "") != "unknown"
                    or str(publication.get("status") or "") != "unknown"
                ):
                    raise BuilderWorkflowError(
                        "Publication reconciliation requires an unknown Publication result"
                    )
                delivery["status"] = "accepted"
                publication.update(
                    {
                        "status": "ready",
                        "error": None,
                        "reconciled_at": changed_at,
                    }
                )
                update_change_set(status="accepted", gate="publication")
                return
            if action == "reconcile_verification":
                if str(delivery.get("status") or "") != "unknown":
                    raise BuilderWorkflowError(
                        "Verification reconciliation requires an unknown Trial result"
                    )
                # The canonical reconciliation transition returns to
                # ``verification``.  Do not project that state as
                # ``trial_ready`` by restoring the compatibility checkpoint
                # prematurely.  The exact retained package/source identities
                # can be accepted again through ``checkpoint_recorded``, which
                # is the canonical ``accept_verification`` transition.
                delivery["status"] = "idle"
                delivery["activation_error"] = None
                delivery["reconciled_at"] = changed_at
                update_change_set(status="implemented", gate="trial")
                return
            if str(automation.get("status") or "") not in {"failed", "working"}:
                raise BuilderWorkflowError(
                    "Automation reconciliation requires an incomplete Automation result"
                )
            automation["status"] = "failed"
            automation["reconciled_at"] = changed_at
            update_change_set(status="in_progress", gate="automation")
            return
        raise BuilderWorkflowError(f"unsupported Builder workflow transition: {action}")

    def automation_snapshot_root(self, object_type: str, object_id: str) -> Path:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        return (
            Path(self.state_dir or current_state_dir())
            / "builder"
            / "workflow_snapshots"
            / kind
            / project_id
            / "automation"
        )

    def snapshot_current_automation(
        self,
        object_type: str,
        object_id: str,
        *,
        task_id: str | None = None,
        project_ref: str | None = None,
        component_refs: Sequence[str] = (),
    ) -> dict[str, Any]:
        """Replace the retained project-aware Automation snapshot."""

        from adaos.services.artifact_pipeline.storage import mutation_lock
        from adaos.services.builder.automation_snapshot import snapshot_lock_path

        with mutation_lock(
            snapshot_lock_path(self.automation_snapshot_root(object_type, object_id))
        ):
            return self._snapshot_current_automation(
                object_type,
                object_id,
                task_id=task_id,
                project_ref=project_ref,
                component_refs=component_refs,
            )

    def _snapshot_current_automation(
        self,
        object_type: str,
        object_id: str,
        *,
        task_id: str | None = None,
        project_ref: str | None = None,
        component_refs: Sequence[str] = (),
    ) -> dict[str, Any]:
        kind = _kind(object_type)
        project_id = _project_id(object_id)
        root = self.project_root(kind, project_id)
        snapshot_root = self.automation_snapshot_root(kind, project_id)
        from .automation_snapshot import automation_revision_path, snapshot_application

        temporary = snapshot_root.with_name(f".{snapshot_root.name}.tmp")
        if temporary.exists():
            shutil.rmtree(temporary)
        temporary.mkdir(parents=True, exist_ok=False)
        copied: list[str] = []
        components: list[dict[str, Any]] = []
        from .interface_locales import INTERFACE_LOCALES

        names = (
            ("webui.json", "scenario.yaml", "scenario.json", *(f"assets/i18n/{locale}.json" for locale in INTERFACE_LOCALES))
            if kind == "scenario"
            else ("skill.yaml",)
        )
        try:
            for name in names:
                source = root / name
                if not source.is_file():
                    continue
                if name.startswith("assets/i18n/"):
                    if (source.is_symlink() or not source.resolve().is_relative_to(root.resolve())
                            or source.stat().st_size > 1024*1024):
                        raise BuilderWorkflowError("cannot snapshot an unowned or oversized locale sidecar")
                target = temporary / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, target)
                copied.append(name)
            application = None
            project_token = str(project_ref or "").strip()
            if project_token.startswith("project:"):
                project_manifest_id = _project_id(project_token.split(":", 1)[1])
                project_source = (
                    Path(self.dev_projects_root) / project_manifest_id / "project.yaml"
                )
                if not project_source.is_file():
                    raise BuilderWorkflowError(
                        "cannot snapshot Automation: "
                        f"DEV project {project_manifest_id!r} is missing"
                    )
                project_target = temporary / "project" / "project.yaml"
                project_target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(project_source, project_target)
                copied.append("project/project.yaml")
                application = snapshot_application(temporary, project_token)

            for component_ref in dict.fromkeys(
                str(item or "").strip() for item in component_refs
            ):
                if not component_ref.startswith("skill:"):
                    continue
                skill_id = _project_id(component_ref.split(":", 1)[1])
                skill_source = Path(self.dev_skills_root) / skill_id
                component_files: list[str] = []
                for name in ("skill.yaml", "webui.json"):
                    source = skill_source / name
                    if not source.is_file():
                        continue
                    relative = Path("components") / "skills" / skill_id / name
                    target = temporary / relative
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(source, target)
                    relative_text = relative.as_posix()
                    copied.append(relative_text)
                    component_files.append(relative_text)
                if component_files:
                    components.append(
                        {
                            "ref": f"skill:{skill_id}",
                            "files": component_files,
                        }
                    )
            has_ui = "webui.json" in copied or any(
                path.endswith("/webui.json") for path in copied
            )
            if kind == "scenario" and not has_ui:
                raise BuilderWorkflowError(
                    "cannot snapshot Automation: neither scenario nor owned components provide webui.json"
                )
            created_at = _now()
            metadata = {
                "schema": "adaos.builder.automation_snapshot.v2",
                "object_type": kind,
                "object_id": project_id,
                "project_ref": project_token or None,
                "application": application,
                "components": components,
                "task_id": str(task_id or "").strip() or None,
                "version": self._project_version(kind, project_id),
                "created_at": created_at,
                "files": copied,
                "file_digests": {
                    name: hashlib.sha256((temporary / name).read_bytes()).hexdigest()
                    for name in copied
                },
            }
            (temporary / "snapshot.json").write_text(
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            snapshot_root.parent.mkdir(parents=True, exist_ok=True)
            previous = snapshot_root.with_name(f".{snapshot_root.name}.previous")
            if previous.exists() and not snapshot_root.exists():
                _replace_path(previous, snapshot_root)
            if previous.exists():
                shutil.rmtree(previous)
            if snapshot_root.exists():
                _replace_path(snapshot_root, previous)
            try:
                _replace_path(temporary, snapshot_root)
            except OSError:
                if previous.exists():
                    _replace_path(previous, snapshot_root)
                raise
            if previous.exists():
                try:
                    prior = json.loads((previous / "snapshot.json").read_text(encoding="utf-8-sig"))
                    prior_task = str(prior.get("task_id") or "")
                    archive = (
                        automation_revision_path(snapshot_root, prior_task)
                        if kind == "scenario" and prior.get("project_ref")
                        and prior_task and prior_task != metadata["task_id"] else None
                    )
                except (OSError, ValueError, AttributeError):
                    archive = None
                if archive is not None and not archive.exists():
                    archive.parent.mkdir(parents=True, exist_ok=True)
                    _replace_path(previous, archive)
                else:
                    shutil.rmtree(previous)
        except Exception:
            if temporary.exists():
                shutil.rmtree(temporary)
            raise
        return {
            "ok": True,
            "path": str(snapshot_root),
            **metadata,
        }

    def snapshot_current_prototype(
        self,
        object_type: str,
        object_id: str,
        *,
        source_task_id: str | None = None,
        request_text: str | None = None,
        source_review_ref: str | None = None,
        expected_webui_digest: str | None = None,
    ) -> dict[str, Any]:
        kind = _kind(object_type)
        if kind != "scenario":
            return {
                "ok": True,
                "revision": self._project_version(kind, object_id),
                "created": False,
            }
        root = self.project_root(kind, object_id)
        webui_path = root / "webui.json"
        try:
            webui = json.loads(webui_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError) as exc:
            raise BuilderWorkflowError(
                f"cannot snapshot prototype webui.json: {exc}"
            ) from exc
        if not isinstance(webui, Mapping) or not isinstance(webui.get("ui"), Mapping):
            raise BuilderWorkflowError(
                "cannot snapshot prototype: webui.json has no ui object"
            )
        review_ref = str(source_review_ref or "").strip()
        if review_ref or expected_webui_digest is not None:
            from adaos.services.resources.prototype import prototype_webui_digest

            # This is a working inspection revision, not an accepted Prototype
            # or a completed Automation. Its caller supplies the verified
            # source identity and an exact digest of the current presentation.
            if (
                source_task_id
                or not re.fullmatch(r"sha256:[0-9a-f]{64}", review_ref)
                or prototype_webui_digest(webui) != expected_webui_digest
            ):
                raise BuilderWorkflowError("Current source review requires its exact WebUI digest and source reference")
        revision_dir = root / "ui_revisions"
        revision_dir.mkdir(parents=True, exist_ok=True)
        numbers = [
            int(path.stem)
            for path in revision_dir.glob("*.json")
            if path.stem.isdigit()
        ]
        application = _mapping(_mapping(webui.get("ui")).get("application"))
        desktop = _mapping(application.get("desktop"))
        page_schema = _mapping(desktop.get("pageSchema"))
        builder_meta = _mapping(_mapping(page_schema.get("meta")).get("builder"))
        embedded_revisions = [
            int(token)
            for token in (
                str(builder_meta.get("ui_revision") or "").strip(),
                str(builder_meta.get("proto") or "").strip(),
            )
            if token.isdigit() and int(token) <= 999_999
        ]
        workflow_revision = str(
            _mapping(self.describe(kind, object_id).get("prototype")).get(
                "head_revision"
            )
            or ""
        ).strip()
        if workflow_revision.isdigit() and int(workflow_revision) <= 999_999:
            embedded_revisions.append(int(workflow_revision))
        known_revisions = [*numbers, *embedded_revisions]
        revision = f"{(max(known_revisions) + 1) if known_revisions else 1:03d}"
        created_at = _now()
        payload = {
            "schema": "adaos.builder.ui_revision.v1",
            "revision": revision,
            "created_at": created_at,
            "scenario_id": _project_id(object_id),
            "request": {
                "text": str(
                    request_text or (
                        "Inspect current qualified source" if review_ref
                        else "Derived safe prototype from Automation result"
                    )
                )
            },
            "patch": {
                "id": f"source-review-{revision}" if review_ref else f"workflow-return-{revision}",
                "target": "ui",
                "operation": "capture_current_source_for_review" if review_ref else "derive_prototype_from_automation",
                "status": "applied",
                "source_task_id": str(source_task_id or "").strip() or None,
                **({"source_review_ref": review_ref, "webui_digest": expected_webui_digest} if review_ref else {}),
            },
            "after_webui": copy.deepcopy(dict(webui)),
            "preview_state": {},
        }
        path = revision_dir / f"{revision}.json"
        path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        from adaos.services.builder.prototype_history import PrototypeHistoryService
        PrototypeHistoryService(self).retain(kind, object_id, revision)
        (revision_dir / "current.txt").write_text(revision + "\n", encoding="utf-8")
        return {
            "ok": True,
            "revision": revision,
            "path": str(path),
            "created": True,
            "created_at": created_at,
        }


__all__ = [
    "BUILDER_CHANGE_SCHEMA",
    "BUILDER_CHANGE_SET_SCHEMA",
    "BUILDER_CONTEXT_PACKET_SCHEMA",
    "BUILDER_INTERACTION_FRAME_SCHEMA",
    "BUILDER_RUN_SCHEMA",
    "BUILDER_WORKFLOW_EVENT",
    "BUILDER_WORKFLOW_SCHEMA",
    "BuilderWorkflowError",
    "BuilderWorkflowService",
]
