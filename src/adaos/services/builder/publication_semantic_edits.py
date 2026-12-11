"""Bounded semantic successors through the existing immutable Prototype owner."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any, Mapping

from adaos.services.artifact_pipeline.storage import atomic_write_json

from .publication_edit_basis import PublicationEditBasis
from .prototype_publications import PrototypePublications
from .semantic_graph import JOURNAL_SCHEMA, digest, reduce_graph
from .workflow import BuilderWorkflowError, BuilderWorkflowService


NATIVE_JOURNAL = "immutable_prototype_publication"


def require_direct_source_request(request: Mapping[str, Any], document: Mapping[str, Any]) -> None:
    """The direct path executes only the exact deterministic language plan."""
    from .semantic_edit_requests import parse_request, plan

    source = request["source_request"]
    parsed = parse_request(source["instruction"])
    if not parsed or parsed["kind"] == "undo":
        raise BuilderWorkflowError("Immutable edit requires a supported verbatim request or a reviewed admission")
    planned = plan(document, parsed)
    prefix = "label-request-" if parsed["kind"] == "rename" else "semantic-request-"
    identity = prefix + digest([request["project_ref"], source["source_message_id"]])[7:39]
    if (planned["status"] != "planned" or planned["ops"] != request["ops"]
            or planned["write_refs"] != request["write_refs"] or identity != request["transaction_id"]):
        raise BuilderWorkflowError("Immutable edit differs from the exact deterministic user request")


def validate_journal(journal: Mapping[str, Any], owner_ref: str) -> None:
    request, result = journal["request"], journal["result"]
    if (journal.get("schema") != JOURNAL_SCHEMA or journal.get("authority") != NATIVE_JOURNAL
            or request.get("project_ref") != owner_ref or journal.get("request_digest") != digest(request)
            or journal.get("result_digest") != digest(result)
            or result.get("base_publication_ref") != request.get("base_publication_ref")
            or result.get("transaction_id") != request.get("transaction_id")):
        raise BuilderWorkflowError("Immutable semantic transaction journal identity mismatch")


def validate_prepared_result(workflow: BuilderWorkflowService, journal: Mapping[str, Any]) -> None:
    request, result = journal["request"], journal["result"]
    owner = PrototypePublications(workflow.state_dir)
    prepared = owner.index(result["publication_ref"])
    if (prepared["seed"]["project_ref"] != request["project_ref"]
            or prepared["seed"]["change_id"] != request["change_id"]
            or prepared["seed"]["previous_publication_ref"] != request["base_publication_ref"]
            or prepared["seed"]["base_revision"] != request["source_revision"]
            or prepared["seed"]["revision"] != result["revision"]
            or prepared["webui_digest"] != result["artifact_digest"]
            or prepared["preparation_ref"] != result["preparation_ref"]):
        raise BuilderWorkflowError("Immutable semantic transaction differs from its prepared publication")


def reconcile_journal(workflow: BuilderWorkflowService, object_id: str, path: Path,
                      journal: dict[str, Any], current: Mapping[str, Any]) -> None:
    """A completed commit is recoverable; polling never initiates an edit."""
    validate_journal(journal, f"scenario:{object_id}")
    request, result = journal["request"], journal["result"]
    new_ref = result["publication_ref"]
    head = (current.get("prototype") or {}).get("publication_ref")
    if head and new_ref in {row["publication_ref"] for row in PrototypePublications(workflow.state_dir).lineage(
            head, project_ref=request["project_ref"])}:
        validate_prepared_result(workflow, journal)
        journal["status"] = "committed"
    elif (head == request["base_publication_ref"] and current["generation"] == request["expected_generation"]
          and (current.get("change") or {}).get("change_id") == request["change_id"]):
        return  # Only the same admitted request may finish this uncommitted preparation.
    else:
        journal["status"] = "aborted"
    atomic_write_json(path, journal)


def apply_publication_edit(
    workflow: BuilderWorkflowService, object_id: str, request: Mapping[str, Any], *,
    path: Path, gate: Mapping[str, Any], metrics: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Prepare and move only the immutable owner head, never generate a DEV mirror."""
    base = PublicationEditBasis.current(workflow, object_id)
    if (base is None or base.publication_ref != request["base_publication_ref"]
            or base.revision != request["source_revision"] or digest(base.document) != request["base_hash"]
            or gate["generation"] != request["expected_generation"]):
        raise BuilderWorkflowError("Stale immutable semantic transaction base or workflow generation")
    if "admission" not in request:
        require_direct_source_request(request, base.document)
    if path.is_file():
        from .semantic_graph import _read

        journal = _read(path)
        validate_journal(journal, base.workflow_ref)
        if journal["status"] != "prepared" or journal["request_digest"] != digest(request):
            raise BuilderWorkflowError("Immutable semantic transaction requires its exact prepared identity")
        validate_prepared_result(workflow, journal)
        result = journal["result"]
    else:
        reduced = reduce_graph(base.document, request["ops"], write_refs=request["write_refs"])
        if reduced["semantic_digest"] == request["base_hash"]:
            raise BuilderWorkflowError("An immutable semantic transaction must change the admitted source")
        successor = f"{int(base.revision) + 1:03d}"
        publications = PrototypePublications(workflow.state_dir)
        prepared = publications.prepare(reduced["semantic_document"], project_ref=base.workflow_ref,
            change_id=request["change_id"], revision=successor, base_revision=base.revision,
            previous_publication_ref=base.publication_ref, brief=base.brief, source_scope=base.source_scope)
        if prepared["compiled"]["semantic_digest"] != reduced["semantic_digest"]:
            raise BuilderWorkflowError("Immutable publication would change semantics outside the admitted write set")
        publications.materialize(prepared["publication_ref"])
        result = {"ok": True, "revision": successor, "revision_ref": f"ui_revision:{successor}",
                  "source_revision": base.revision, "base_hash": request["base_hash"],
                  "base_publication_ref": base.publication_ref, "publication_ref": prepared["publication_ref"],
                  "preparation_ref": prepared["preparation_id"], "semantic_digest": reduced["semantic_digest"],
                  "artifact_digest": prepared["webui_digest"],
                  "semantic_graph_digest": reduced["semantic_graph_receipt"]["graph_digest"],
                  "semantic_graph_diff": reduced["graph_diff"], "inverse_ops": reduced["inverse_ops"],
                  "write_refs": request["write_refs"], "transaction_id": request["transaction_id"],
                  "reducer": reduced["reducer"], "model_calls": (metrics or {}).get("llm_calls", 0),
                  "write_set": reduced["write_set"], "source_request": copy.deepcopy(request["source_request"])}
        journal = {"schema": JOURNAL_SCHEMA, "authority": NATIVE_JOURNAL, "status": "prepared",
                   "request": dict(request), "request_digest": digest(request),
                   "result": result, "result_digest": digest(result)}
        atomic_write_json(path, journal)

    outcome = workflow.commit_prepared_prototype("scenario", object_id, result["publication_ref"],
                                                  expected_generation=gate["generation"])
    if not outcome.get("committed") or outcome.get("publication_ref") != result["publication_ref"]:
        raise BuilderWorkflowError("Immutable semantic transaction did not observe its exact committed publication")
    journal["status"] = "committed"
    atomic_write_json(path, journal)
    return result
