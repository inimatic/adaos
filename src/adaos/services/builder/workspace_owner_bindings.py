"""Automation-time, exact read-only binding of a reviewed observation port.

The Prototype remains immutable and fixture-only. This bounded substitution
uses the existing Application operation journal or canonical Pending Action
and an explicit reviewed sandbox binding profile. A generated task, label
or navigation address grants no owner authority and dispatches no operation.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from adaos.domain.artifact_release import canonical_payload_digest as digest
from adaos.services.resources.prototype import prototype_webui_digest
from .data_modes import normalize_profile
from .workflow import BuilderWorkflowError


@dataclass(frozen=True, slots=True)
class ObservationOwnerScope:
    actor_ref: str
    subnet_ref: str
    webspace_id: str
    node_id: str


def current_observation_owner_scope(state_dir: Path) -> ObservationOwnerScope:
    """Resolve only trusted Core invocation/runtime facts, never model params."""
    from adaos.sdk import access, navigation
    from adaos.services.agent_context import get_ctx
    from adaos.services.policy.caller import current_caller

    access.require("workspace.read")
    caller = current_caller()
    invocation = access.invocation() or {}
    ctx = get_ctx()
    config = getattr(ctx, "config", None)
    node = str(getattr(config, "node_id", "") or "").strip()
    webspace = str(invocation.get("webspace_id") or "").strip()
    subnet = str(navigation.runtime_scope().get("subnet_id") or "").strip()
    if (caller is None or not all((node, webspace, subnet))
            or Path(ctx.paths.state_dir()).resolve() != Path(state_dir).resolve()):
        raise BuilderWorkflowError("Workspace owner observation requires an authenticated local runtime address")
    return ObservationOwnerScope(caller.ref(), subnet if subnet.startswith("subnet:") else "subnet:" + subnet, webspace, node)


def selected_observation_profile(workflow: Mapping[str, Any]) -> Mapping[str, Any] | None:
    state = workflow.get("data_binding") or {}
    current = next((row for row in state.get("profiles", [])
                    if row.get("profile_id") == state.get("selected_profile_id")), None)
    if current and current.get("workspace_observation_bindings"):
        if state.get("selected_observation_profile_digest") != digest(normalize_profile(current)):
            raise BuilderWorkflowError("Select and confirm the exact changed workspace owner binding profile")
        return current
    return None


def _owner_observation(state_dir: Path, binding: Mapping[str, Any], scope: ObservationOwnerScope):
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.applications.operation_activity import activity_snapshot
    from adaos.services.applications.store import ApplicationStore

    if binding["webspace_id"] != scope.webspace_id or binding["node_id"] != scope.node_id:
        raise BuilderWorkflowError("Workspace observation owner address is not the admitted invocation scope")
    identity, app = binding["operation_id"], binding["application_id"]
    if identity.startswith("appdevop."):
        operation = ApplicationDevelopmentCoordinator(state_dir).get(identity)
        operation_space = (operation.get("intent") or {}).get("source_webspace_id")
    else:
        operation = ApplicationStore(state_dir).get_operation(identity).to_dict()
        operation_space = (operation.get("plan") or {}).get("webspace_id")
    if (operation.get("application_id") != app or operation_space != scope.webspace_id
            or operation.get("actor_ref") != scope.actor_ref or operation.get("subnet_ref") != scope.subnet_ref):
        raise BuilderWorkflowError("Workspace observation does not belong to this exact Application operation and actor scope")
    snapshot = activity_snapshot(state_dir, app, scope.webspace_id)
    rows = [row for row in snapshot.get("items", []) if (row.get("task") or {}).get("id") == identity]
    if len(rows) != 1:
        raise BuilderWorkflowError("Exact owner operation observation is unavailable or ambiguous")
    from adaos.services.ui_widget_inputs import _task_record_validator
    observed = rows[0]["task"]
    task = {key: value for key, value in observed.items() if key not in {"label_key", "version", "error_key", "test_suite"}}
    if not _task_record_validator().is_valid(task):
        raise BuilderWorkflowError("Owner operation does not satisfy the admitted TaskProgress contract")
    progress = task.get("progress") or {}
    if progress and progress["completed"] > progress["total"]:
        raise BuilderWorkflowError("Owner operation reported incompatible progress")
    return observed


def _require_local_user_scope(state_dir: Path, binding: Mapping[str, Any], scope: ObservationOwnerScope) -> str:
    from adaos.services.agent_context import get_ctx

    actor_kind, _, actor_id = scope.actor_ref.partition(":")
    ctx = get_ctx()
    config = getattr(ctx, "config", None)
    subnet = str(getattr(config, "subnet_id", "") or "")
    subnet_ref = subnet if subnet.startswith("subnet:") else "subnet:" + subnet
    if (binding["webspace_id"] != scope.webspace_id or binding["node_id"] != scope.node_id
            or scope.node_id != getattr(config, "node_id", None) or not subnet or scope.subnet_ref != subnet_ref
            or actor_kind != "user" or not actor_id
            or Path(ctx.paths.state_dir()).resolve() != state_dir.resolve()):
        raise BuilderWorkflowError("Workspace observation owner address is not the admitted local user invocation scope")
    return actor_id


def _decision_observation(state_dir: Path, binding: Mapping[str, Any], scope: ObservationOwnerScope, *,
                          retain_existing: bool, include_question: bool = False) -> dict[str, Any]:
    from adaos.services.pending_action_projection import PendingActionProjectionError, observe_exact_pending_decision

    actor_id = _require_local_user_scope(state_dir, binding, scope)
    try:
        observed = observe_exact_pending_decision(binding["decision_address"],
            principal={"kind": "user", "id": actor_id, "actor_id": scope.actor_ref}, webspace_id=scope.webspace_id,
            include_question=include_question)
    except PendingActionProjectionError as exc:
        raise BuilderWorkflowError("Exact owner decision observation is unavailable") from exc
    if not retain_existing and observed["next_action"] != {"type": "review_pending_action", "address": binding["decision_address"]}:
        raise BuilderWorkflowError("Exact owner decision is not currently reviewable")
    return observed


def _preview_observation(state_dir: Path, binding: Mapping[str, Any], scope: ObservationOwnerScope, *, retain_existing: bool) -> dict[str, Any]:
    from adaos.domain.personalization_access import SubjectRef
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.policy.caller import CallerAccessDenied
    from .workbench import BuilderWorkbenchService

    actor = _require_local_user_scope(state_dir, binding, scope)
    principal = DesktopPrincipal(SubjectRef("user", actor))
    policy = DesktopAccessService()
    try:
        policy.require(principal, scope.webspace_id, administer=True)
        policy.require_attachment(principal, scope.webspace_id)
        observed = BuilderWorkbenchService.from_context().exact_preview_observation(scope.webspace_id, binding["preview_address"])
        if observed["status"] == "ready":
            policy.require_attachment(principal, observed["destination"]["webspace_id"])
    except (CallerAccessDenied, ValueError) as exc:
        raise BuilderWorkflowError("Exact Workspace Preview is unavailable in this owner scope") from exc
    if not retain_existing and observed != binding["preview_address"]:
        raise BuilderWorkflowError("Exact Workspace Preview is not currently ready")
    return observed


def preview_observation_data_source(owner_address: Mapping[str, Any]) -> dict[str, Any]:
    return {"kind":"api","url":f"/api/node/yjs/webspaces/{owner_address['webspace_id']}/builder/preview-observation",
            "method":"GET","params":{"node_id":owner_address["node_id"],
                "address":json.dumps(owner_address["preview_address"],ensure_ascii=False,sort_keys=True,separators=(",",":"))},
            "cacheTtlMs":0,"preserveLastValue":False,"invalidationTags":["builder.preview.observation"]}


def decision_observation_data_source(owner_address: Mapping[str, Any], *, include_question: bool = False) -> dict[str, Any]:
    """Lower a reviewed address, not a generated URL or a response capability."""
    return {"kind": "api", "url": f"/api/node/yjs/webspaces/{owner_address['webspace_id']}/conversation/decision-observation",
            "method": "GET", "params": {"node_id": owner_address["node_id"],
                "address": json.dumps(owner_address["decision_address"], ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                **({"include_question": True} if include_question else {})},
            "cacheTtlMs": 0, "preserveLastValue": False,
            "invalidationTags": ["conversation.pending_decision_observation"]}


def bind_workspace_observations(
    publication: Mapping[str, Any], *, acceptance: Mapping[str, Any], profile: Mapping[str, Any],
    state_dir: Path, scope: ObservationOwnerScope, retain_existing: bool = False,
) -> dict[str, Any]:
    """Derive read-only ports without source/owner mutation.

    A new decision binding requires a currently reviewable address; a repair
    may retain a settled/stale address only through the sealed-source check in
    capture_automation_sources. It may not replace that address.
    """
    from adaos.services.ui_widget_inputs import flatten_widgets
    from adaos.services.ui_capabilities import validate_webui_capabilities
    from adaos.services.webui_contract import validate_webui_contract
    from importlib.resources import files
    from jsonschema import Draft202012Validator

    profile = normalize_profile(profile)
    bindings = profile.get("workspace_observation_bindings") or []
    binding_contracts = {binding["binding_contract"] for binding in bindings}
    # A homogeneous profile names its data contract as before. Heterogeneous
    # bundles explicitly name the sealed port receipt contract.
    expected_logical_schema = (next(iter(binding_contracts)) if len(binding_contracts) == 1
                               else "adaos.builder.workspace_observation_binding.v1")
    if profile["logical_schema_ref"] != expected_logical_schema:
        raise BuilderWorkflowError("Workspace observation binding profile does not admit this data contract")
    if not bindings or profile["mode"] != "sandbox" or profile["write_policy"] != "none":
        raise BuilderWorkflowError("Workspace observation needs an explicit read-only sandbox binding")
    # Expiring authority must not become a durable runtime source. This first
    # profile uses the existing authenticated local operation stream, not a
    # leased external credential or a temporary live data grant.
    if profile.get("expires_at") is not None:
        raise BuilderWorkflowError("An expiring binding is not a durable workspace observation source")
    compiled = publication["compiled"]
    document = publication["document"]
    if (document != compiled.get("semantic_document") or digest(document) != compiled["semantic_digest"]
            or publication["seed"]["revision"] != acceptance.get("revision")
            or acceptance.get("decision") != "accepted"
            or prototype_webui_digest(compiled["webui"]) != acceptance.get("webui_digest")):
        raise BuilderWorkflowError("Workspace binding must derive from the exact accepted Prototype publication")
    from .prototype_acceptance import admit_prototype_acceptance
    meaning = acceptance.get("admitted_meaning") or {}
    if (meaning.get("publication_ref") != publication.get("publication_ref")
            or meaning.get("semantic_digest") != compiled["semantic_digest"]
            or meaning.get("brief_digest") != document.get("brief_digest")
            or meaning.get("brief_ref") != document.get("brief_ref")):
        raise BuilderWorkflowError("Workspace observation requires the exact accepted semantic meaning")
    admit_prototype_acceptance(acceptance, expected_project_ref=publication["seed"]["project_ref"],
        expected_change_id=publication["seed"]["change_id"], expected_revision=publication["seed"]["revision"],
        expected_webui_digest=prototype_webui_digest(compiled["webui"]),
        expected_prototype_resources=compiled.get("prototype_resources", []),
        expected_automation_requirements=compiled.get("automation_requirements", []))
    surfaces = {"surface:" + row["id"]: row for row in document.get("capability_surfaces", [])}
    result = copy.deepcopy(compiled["webui"])
    dictionaries = copy.deepcopy(compiled["locale_dictionaries"])
    page = result["ui"]["application"]["desktop"]["pageSchema"]
    widgets = {row["id"]: row for row in flatten_widgets(page["widgets"])}
    seen = set()
    receipts = []
    for binding in bindings:
        ref = binding["surface_ref"]
        surface = surfaces.get(ref)
        is_decision = "decision_address" in binding
        is_preview = "preview_address" in binding
        capability = "visual.workspacePreview" if is_preview else "feedback.taskProgress"
        is_next_decision = is_decision and (surface or {}).get("capability_ref") == "feedback.nextDecision"
        semantic_capability = "feedback.nextDecision" if is_next_decision else capability
        if (ref in seen or surface is None or surface.get("capability_ref") != semantic_capability
                or surface.get("binding_contract") != binding["binding_contract"]
                or surface.get("binding_mode") != "fixture" or digest(surface) != binding["expected_surface_digest"]):
            raise BuilderWorkflowError("Workspace observation fixture identity or contract is stale/incompatible")
        seen.add(ref)
        mapped = [row for row in profile["implementation_mappings"] if row["logical_ref"] == ref]
        implementation = ("preview-operation:" + binding["preview_address"]["operation_id"] if is_preview
                          else binding["decision_address"]["projection_id"] if is_decision
                          else "application-operation:" + binding["operation_id"])
        if (len(mapped) != 1 or mapped[0]["status"] != "mapped"
                or mapped[0]["implementation_ref"] != implementation):
            raise BuilderWorkflowError("Workspace observation requires its exact reviewed implementation mapping")
        if semantic_capability not in profile["capabilities"]:
            raise BuilderWorkflowError("Workspace observation binding profile does not admit this data contract")
        widget = widgets.get(surface["id"])
        locators = compiled["source_map"].get(ref, [])
        if (widget is None or widget.get("type") != capability or widget.get("actions")
                or widget.get("dataSource", {}).get("kind") != "static"
                or widget["dataSource"].get("literal") is not True
                or len(locators) != 1 or not locators[0].endswith("@" + widget["id"])):
            raise BuilderWorkflowError("Workspace observation source map is not an exact fixture realization")
        if is_preview:
            observation = _preview_observation(Path(state_dir), binding, scope, retain_existing=retain_existing)
            owner_address = {key: copy.deepcopy(binding[key]) for key in ("preview_address", "node_id", "webspace_id")}
            widget["dataSource"] = preview_observation_data_source(owner_address)
            observed = {"id":binding["preview_address"]["operation_id"],
                        "revision":(observation.get("destination") or {}).get("expected_revision")}
        elif is_decision:
            fixture = surface.get("fixture") or {}
            if fixture.get("status") not in {"unknown", "input_required"} or fixture.get("progress") or fixture.get("stages"):
                raise BuilderWorkflowError("A decision observation needs a reviewed non-progressing decision fixture")
            observation = _decision_observation(Path(state_dir), binding, scope, retain_existing=retain_existing,
                                                include_question=is_next_decision)
            observed = observation["task"]
            owner_address = {key: copy.deepcopy(binding[key]) for key in ("decision_address", "node_id", "webspace_id")}
            widget["dataSource"] = decision_observation_data_source(owner_address, include_question=is_next_decision)
            # Navigation to canonical owner review only; never a widget action.
            widget["inputs"] = {"taskKey": "task"}
        else:
            try:
                observed = _owner_observation(Path(state_dir), binding, scope)
            except (FileNotFoundError, KeyError) as exc:
                raise BuilderWorkflowError("Exact owner operation observation is unavailable") from exc
            observation = observed
            owner_address = {key: binding[key] for key in ("application_id", "operation_id", "node_id", "webspace_id")}
            # Owner-supplied next_action objects are deliberately not admitted
            # by this operation-stream realization.
            widget["dataSource"] = {"kind": "stream", "receiver": "applications.operation_activity",
                "scope": "node", "nodeId": scope.node_id, "params": {"application_id": binding["application_id"]}}
            widget["inputs"] = {**(widget.get("inputs") or {}), "collection": True,
                                "observationOnly": True, "observedTaskId": binding["operation_id"]}
        title_key = "workspace.owner-observation." + widget["id"]
        widget["title"] = surface["title"].get("en") or surface["title"].get("ru")
        widget["title_i18n"] = {"key": title_key, "fallback": widget["title"]}
        for locale, text in surface["title"].items():
            if locale in dictionaries:
                dictionaries[locale][title_key] = text
        receipts.append({"surface_ref": ref, "source_locator": locators[0], "surface_digest": digest(surface),
            "owner_address": owner_address,
            "observed_identity": observed["id"], "observed_revision": observed.get("revision"),
            "observation_digest": digest(observation), "binding_contract": binding["binding_contract"], "owner_effects": []})
    Draft202012Validator(json.loads(files("adaos.abi").joinpath("webui.v1.schema.json").read_text(encoding="utf-8"))).validate(result)
    if not validate_webui_capabilities(result)["ok"] or validate_webui_contract(result):
        raise BuilderWorkflowError("Workspace owner observation failed WebUI admission")
    receipt = {"schema": "adaos.builder.workspace_observation_binding.v1", "mode": "sandbox_read_only",
               "scope": "Automation-derived observation; no owner execution or production binding admission",
               "prototype_acceptance_digest": acceptance.get("digest"), "semantic_digest": compiled["semantic_digest"],
               "profile_digest": digest(profile), "before_webui_digest": acceptance["webui_digest"],
               "after_webui_digest": prototype_webui_digest(result), "bindings": receipts}
    receipt["digest"] = digest(receipt)
    _validate_binding_receipt(receipt)
    return {"webui": result, "locale_dictionaries": dictionaries, "receipt": receipt}


def _validate_binding_receipt(receipt: Mapping[str, Any]) -> None:
    from importlib.resources import files
    from jsonschema import Draft202012Validator
    validator = Draft202012Validator(json.loads(files("adaos.abi").joinpath("builder.workspace_observation_binding.v1.schema.json").read_text(encoding="utf-8")))
    if not validator.is_valid(receipt):
        raise BuilderWorkflowError("Workspace observation binding receipt has an incompatible typed owner address")


def _bound_widget(webui: Mapping[str, Any], identity: str) -> Mapping[str, Any]:
    from adaos.services.ui_widget_inputs import flatten_widgets

    page = webui["ui"]["application"]["desktop"]["pageSchema"]
    rows = [row for row in flatten_widgets(page["widgets"]) if row.get("id") == identity]
    if len(rows) != 1:
        raise BuilderWorkflowError("Exact workspace observation widget is missing or ambiguous")
    return rows[0]


def verify_workspace_observation_realization(
    root: Path, *, receipt: Mapping[str, Any], reference_webui: Mapping[str, Any],
) -> None:
    """Keep an admitted read-only surface and its semantic lineage intact.

    Automation can change other admitted implementation files. It cannot
    redefine or remove a reviewed owner port (including on a no-model retry).
    """
    try:
        root = Path(root)
        _validate_binding_receipt(receipt)
        prior = dict(receipt)
        supplied = prior.pop("digest", None)
        if (prior.get("schema") != "adaos.builder.workspace_observation_binding.v1"
                or not prior.get("bindings") or supplied != digest(prior)
                or prior.get("mode") != "sandbox_read_only"):
            raise BuilderWorkflowError("Invalid retained workspace observation binding receipt")
        actual = json.loads((root / "workspace.owner-bindings.json").read_text(encoding="utf-8"))
        document = json.loads((root / "semantic.webui.json").read_text(encoding="utf-8"))
        webui = json.loads((root / "webui.json").read_text(encoding="utf-8"))
        meta = webui["ui"]["application"]["desktop"]["pageSchema"]["meta"]["builder"]
        if actual != receipt or digest(document) != prior["semantic_digest"] or meta.get("semantic_digest") != prior["semantic_digest"]:
            raise BuilderWorkflowError("Workspace observation binding no longer has its exact admitted semantic source and receipt")
        capabilities = {f"surface:{surface['id']}": surface["capability_ref"] for surface in document["capability_surfaces"]}
        for binding in prior["bindings"]:
            identity = binding["surface_ref"].removeprefix("surface:")
            if binding.get("owner_effects") != [] or not binding["source_locator"].endswith("@" + identity):
                raise BuilderWorkflowError("Invalid workspace observation source address")
            expected = _bound_widget(reference_webui, identity)
            owner = binding["owner_address"]
            capability = "visual.workspacePreview" if "preview_address" in owner else "feedback.taskProgress"
            if expected.get("type") != capability or expected.get("actions"):
                raise BuilderWorkflowError("Retained workspace observation is not an exact read-only owner port")
            if "preview_address" in owner:
                if expected.get("dataSource") != preview_observation_data_source(owner):
                    raise BuilderWorkflowError("Retained workspace Preview observation is not an exact read-only owner port")
            elif "decision_address" in owner:
                include_question = capabilities.get(binding["surface_ref"]) == "feedback.nextDecision"
                if (expected.get("dataSource") != decision_observation_data_source(owner, include_question=include_question)
                        or expected.get("inputs") != {"taskKey": "task"}):
                    raise BuilderWorkflowError("Retained workspace decision observation is not an exact navigation-only owner port")
            elif (expected.get("dataSource") != {"kind": "stream", "receiver": "applications.operation_activity",
                    "scope": "node", "nodeId": owner["node_id"], "params": {"application_id": owner["application_id"]}}
                    or expected.get("inputs", {}).get("observationOnly") is not True
                    or expected["inputs"].get("collection") is not True
                    or expected["inputs"].get("observedTaskId") != owner["operation_id"]):
                raise BuilderWorkflowError("Retained workspace observation is not an exact read-only owner port")
            if _bound_widget(webui, identity) != expected:
                raise BuilderWorkflowError("Workspace observation owner port changed; return to a reviewed binding transition")
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise BuilderWorkflowError("Workspace observation source or receipt is unavailable") from exc


def verify_snapshot_observations(*, state_dir: Path, reference: Mapping[str, Any], workspace: Path) -> list[str]:
    """Use sealed Core source inputs, not a self-asserted generated receipt."""
    from adaos.services.skill_factory_sources import read_source_snapshot_files, verify_source_snapshot

    if reference and "artifacts" not in reference:
        reference = verify_source_snapshot(state_dir=state_dir, reference=reference)
    relative_roots = [row["path"] for row in reference.get("artifacts", [])
                      if isinstance(row, Mapping) and row.get("kind") == "scenario"]
    if not relative_roots and reference:
        # Older snapshots identify the artifact by its exact path.
        relative_roots = [row["path"] for row in reference.get("artifacts", [])
                          if isinstance(row, Mapping) and str(row.get("path", "")).startswith("scenarios/")]
    candidate_paths = {path.relative_to(workspace).as_posix() for path in
                       Path(workspace).glob("scenarios/*/workspace.owner-bindings.json")}
    if not relative_roots and not candidate_paths:
        return []
    paths = [f"{root}/{name}" for root in relative_roots for name in ("workspace.owner-bindings.json", "webui.json")]
    files = read_source_snapshot_files(state_dir=state_dir, reference=reference, paths=paths) if paths else {}
    admitted = {path for path in files if path.endswith("/workspace.owner-bindings.json")}
    if candidate_paths != admitted:
        raise BuilderWorkflowError("Workspace observation receipt must be retained from the admitted source snapshot")
    for path in sorted(admitted):
        prefix = path.rsplit("/", 1)[0]
        try:
            receipt = json.loads(files[path])
            reference_webui = json.loads(files[f"{prefix}/webui.json"])
        except (KeyError, ValueError, TypeError) as exc:
            raise BuilderWorkflowError("Retained workspace observation source is unavailable") from exc
        verify_workspace_observation_realization(Path(workspace) / prefix, receipt=receipt, reference_webui=reference_webui)
    return sorted(admitted)
