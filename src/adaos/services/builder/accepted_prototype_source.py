"""Retain the exact source reviewed at Prototype acceptance."""

from __future__ import annotations

import json
import re
from pathlib import Path

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.builder_context import digest
from adaos.services.resources.prototype import prototype_webui_digest

from .errors import BuilderWorkflowError
from .workflow_authority import WorkflowAuthority

_SCHEMA = "adaos.builder.accepted_prototype_source.v1"
_MAX_BYTES = 32 * 1024 * 1024


def _address(workflow, acceptance):
    fingerprint = (acceptance or {}).get("digest")
    if not isinstance(fingerprint, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", fingerprint):
        return None
    return WorkflowAuthority._safe(
        Path(workflow.state_dir).absolute() / "builder" / "accepted_prototype_sources" / (fingerprint[7:] + ".json")
    )


def _identity(object_type, object_id, acceptance):
    return {
        "project_ref": f"{object_type}:{object_id}",
        "acceptance_digest": acceptance["digest"],
        "revision": acceptance["revision"],
        "change_id": acceptance["change_id"],
        "webui_digest": acceptance["webui_digest"],
    }


def read_accepted_source(workflow, object_type, object_id, acceptance):
    """Resolve only a packet owned by the supplied acceptance."""
    path = _address(workflow, acceptance)
    if path is None or not path.is_file():
        return None
    with path.open("rb") as stream:
        raw = stream.read(_MAX_BYTES + 1)
    if len(raw) > _MAX_BYTES:
        raise BuilderWorkflowError("Accepted Prototype source exceeds its storage bound")
    try:
        record = json.loads(raw)
        payload = record["payload"]
        if (record["digest"] != digest(payload) or payload["schema"] != _SCHEMA
                or payload["identity"] != _identity(object_type, object_id, acceptance)
                or prototype_webui_digest(payload["after_webui"]) != acceptance["webui_digest"]):
            raise ValueError("Accepted source identity differs")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise BuilderWorkflowError("Accepted Prototype source evidence is invalid") from exc
    return payload


def retain_accepted_source(workflow, object_type, object_id, acceptance, webui, *, locale_dictionaries=None):
    """Freeze the reviewed executable and any verified legacy semantic basis."""
    path = _address(workflow, acceptance)
    if path is None or acceptance.get("decision") != "accepted":
        raise BuilderWorkflowError("Accepted Prototype source requires an exact acceptance")
    identity = _identity(object_type, object_id, acceptance)
    if (acceptance["project_ref"] != identity["project_ref"]
            or prototype_webui_digest(webui) != identity["webui_digest"]):
        raise BuilderWorkflowError("Accepted Prototype source differs from the review")
    if locale_dictionaries is not None:
        locale_evidence = next((row for row in acceptance.get("prototype_resources", ())
                                if row["resource_type"] == "prototype.locale_dictionaries"), None)
        if (bool(locale_dictionaries) != bool(locale_evidence) or locale_evidence
                and canonical_payload_digest(locale_dictionaries) != locale_evidence["records_digest"]):
            raise BuilderWorkflowError("Accepted locale dictionaries differ from the review")

    scenario_id = (object_id if object_type == "scenario" else
                   (workflow._project_presentation(object_type, object_id) or {}).get("scenario_id"))
    if not scenario_id or workflow._committed_prototype_publication(object_type, object_id, include_snapshot=False):
        return
    with mutation_lock(WorkflowAuthority._safe(path.with_suffix(".lock"))):
        if read_accepted_source(workflow, object_type, object_id, acceptance) is not None:
            return
        payload = {"schema": _SCHEMA, "identity": identity, "scenario_id": scenario_id,
                   "source_kind": "webui", "after_webui": webui}
        if locale_dictionaries is not None:
            payload["locale_dictionaries"] = locale_dictionaries
        page = webui.get("ui", {}).get("application", {}).get("desktop", {}).get("pageSchema", {})
        marker = (page.get("meta", {}).get("builder") or {}).get("semantic_digest")
        if marker:
            from .semantic_admission import compiler_digest
            from .semantic_graph import SemanticGraphService, _read, verify_baseline

            root = workflow.project_root("scenario", scenario_id)
            source = SemanticGraphService._file(root, "semantic.webui.json")
            if not source.is_file():
                raise BuilderWorkflowError("The reviewed WebUI requires its semantic source")
            document = _read(source)
            if digest(document) != marker:
                raise BuilderWorkflowError("The reviewed WebUI points to another semantic source")
            baseline = verify_baseline(document, webui, project_ref=f"project:{scenario_id}", runtime_root=root)
            payload.update(source_kind="semantic", semantic_source={
                "document": document, "brief": baseline["brief"], "compiler_digest": compiler_digest(),
                "source_map": baseline["compiled"]["source_map"],
            })
        record = {"payload": payload, "digest": digest(payload)}
        if len((json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode()) > _MAX_BYTES:
            raise BuilderWorkflowError("Accepted Prototype source exceeds its storage bound")
        atomic_write_json(path, record)
