"""Bounded semantic successors through the existing immutable Prototype owner."""
from __future__ import annotations

import copy
import re
from pathlib import Path
from typing import Any, Mapping

from adaos.services.artifact_pipeline.storage import atomic_write_json

from .publication_edit_basis import PublicationEditBasis, canonical_document
from .prototype_publications import PrototypePublications
from .semantic_graph import JOURNAL_SCHEMA, MOMENT_ADVICE_COPY, REVIEWED_ACTIVITY_OPERATIONS, _read, digest, reduce_graph
from .semantic_ui import _operation_root
from .workflow import BuilderWorkflowError, BuilderWorkflowService


NATIVE_JOURNAL = "immutable_prototype_publication"
_ADDRESS_SCHEMA = "adaos.builder.prototype_edit_receipt_address.v1"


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
    if _reviewed_activity_edit(request["ops"]):
        prior = owner.load(request["base_publication_ref"])
        successor = owner.load(result["publication_ref"])
        before, after = canonical_document(prior), canonical_document(successor)
        # A committed effect can outlive the compiler that admitted it. Verify
        # the small derivation directly from immutable bytes, without replay,
        # normalizing a document under today's rules, or recompiling.
        unsealed_layout = {**after, "brief_ref": before["brief_ref"], "brief_digest": before["brief_digest"]}
        derived = _derive_activity_revision(before, prior["brief"], request["ops"][0],
                                            reduced={"semantic_document": unsealed_layout})
        design_revision = _activity_decision_proof(workflow, request, derived.layout_receipt)
        if (result.get("design_revision") != design_revision
                or prior["seed"]["project_ref"] != request["project_ref"]
                or digest(before) != request["base_hash"] or before["brief_ref"] != design_revision["previous_brief_ref"]
                or result.get("semantic_digest") != design_revision["semantic_digest"]
                or successor["document"] != derived.document or successor["brief"] != derived.brief
                or after != derived.document):
            raise BuilderWorkflowError("Prepared activity presentation differs from its reviewed design/source")


def _reviewed_activity_edit(ops):
    return len(ops) == 1 and ops[0]["kind"] in REVIEWED_ACTIVITY_OPERATIONS


def _derive_activity_revision(document, brief, operation, *, reduced):
    from .activity_advice_revision import derive_advice_revision
    from .activity_order_revision import derive_order_revision

    derive = derive_advice_revision if operation["kind"] == MOMENT_ADVICE_COPY else derive_order_revision
    return derive(document, brief, operation, reduced=reduced)


def _activity_decision_proof(workflow, request, receipt):
    from .semantic_admission import SemanticAdmissionService
    from .semantic_graph import SemanticGraphService

    selected = SemanticAdmissionService(SemanticGraphService(workflow)).selected_activity_decision(request)
    return {**{key: value for key, value in receipt.items() if key != "captions"}, "decision": selected}


def _replay_source(workflow, request, document, brief):
    """Keep the one write and its mechanically derived source identity distinct."""
    reduced = reduce_graph(document, request["ops"], write_refs=request["write_refs"])
    if not _reviewed_activity_edit(request["ops"]):
        return reduced, brief, None
    from .semantic_graph_model import semantic_document_to_graph, semantic_graph_diff, semantic_graph_receipt

    derived = _derive_activity_revision(document, brief, request["ops"][0], reduced=reduced)
    graph = semantic_document_to_graph(derived.document)
    # The canonical graph explains both the authored property and the two
    # derived Brief refs. The admitted property write set remains singular.
    actual_diff = semantic_graph_diff(semantic_document_to_graph(document), graph)
    design_revision = _activity_decision_proof(workflow, request, derived.layout_receipt)
    return {**reduced, "semantic_document": derived.document, "semantic_digest": design_revision["semantic_digest"],
            "semantic_graph_receipt": semantic_graph_receipt(graph), "graph_diff": actual_diff}, derived.brief, design_revision


def _address_path(operation_root: Path, publication_ref: str) -> Path:
    identity = publication_ref.removeprefix("prototype-publication:")
    if identity == publication_ref or not re.fullmatch(r"[a-f0-9]{24}", identity):
        raise BuilderWorkflowError("Invalid semantic transaction publication address")
    return operation_root / "publication-edit-receipts" / (identity + ".json")


def _address(journal: Mapping[str, Any]) -> dict[str, Any]:
    request, result = journal["request"], journal["result"]
    return {"schema": _ADDRESS_SCHEMA, "publication_ref": result["publication_ref"], "project_ref": request["project_ref"],
            "change_id": request["change_id"], "transaction_id": request["transaction_id"],
            "request_digest": journal["request_digest"], "result_digest": journal["result_digest"]}


def write_receipt_address(operation_root: Path, journal: Mapping[str, Any]) -> None:
    address = _address(journal)
    path = _address_path(operation_root, address["publication_ref"])
    if path.is_file():
        if _read(path) != address:
            raise BuilderWorkflowError("Immutable publication already has another semantic receipt address")
        return
    atomic_write_json(path, address)


def read_current_edit(workflow: BuilderWorkflowService, published: PublicationEditBasis) -> dict[str, Any] | None:
    """Look up the exact bounded edit of this committed head; perform no recovery or writes."""
    root = _operation_root(workflow, published.workflow_ref)
    path = _address_path(root, published.publication_ref)
    if not path.is_file():
        return None  # Older heads and full native generations are not bounded transactions.
    address = _read(path)
    if (address.get("schema") != _ADDRESS_SCHEMA or address.get("publication_ref") != published.publication_ref
            or address.get("project_ref") != published.workflow_ref):
        raise BuilderWorkflowError("Immutable publication edit address does not match the current owner")
    journal_path = root / (digest([address["change_id"], address["transaction_id"]])[7:] + ".json")
    journal = _read(journal_path)
    validate_journal(journal, published.workflow_ref)
    validate_prepared_result(workflow, journal)
    if (_address(journal) != address or journal.get("status") not in {"prepared", "committed"}):
        raise BuilderWorkflowError("Immutable publication edit receipt does not match its exact address")
    request, result = journal["request"], journal["result"]
    from .semantic_graph import _contract
    from jsonschema import Draft202012Validator

    Draft202012Validator(_contract()).validate(request)
    prior = PrototypePublications(workflow.state_dir).load(request["base_publication_ref"])
    before = canonical_document(prior)
    if (prior["seed"]["project_ref"] != published.workflow_ref or prior["seed"]["revision"] != request["source_revision"]
            or prior["seed"].get("source_scope") != published.source_scope
            or published.revision != result["revision"] or digest(before) != request["base_hash"]):
        raise BuilderWorkflowError("Immutable publication edit receipt does not match its canonical predecessor")
    replayed, brief, design_revision = _replay_source(workflow, request, before, prior["brief"])
    if (replayed["semantic_document"] != published.document or replayed["semantic_digest"] != result["semantic_digest"]
            or replayed["inverse_ops"] != result["inverse_ops"] or replayed["write_set"] != result["write_set"]
            or replayed["semantic_graph_receipt"]["graph_digest"] != result["semantic_graph_digest"]
            or replayed["graph_diff"] != result["semantic_graph_diff"] or request["write_refs"] != result["write_refs"]
            or published.brief != brief or result.get("design_revision") != design_revision):
        raise BuilderWorkflowError("Immutable publication edit receipt does not replay to the committed head")
    # Authority is observed in the published head, even if an interrupted
    # caller has not recorded the final journal status yet.
    return {"request": request, "result": result, "before": before, "status": "committed"}


def _head_contains(workflow: BuilderWorkflowService, current: Mapping[str, Any],
                   project_ref: str, publication_ref: str) -> bool:
    head = (current.get("prototype") or {}).get("publication_ref")
    return bool(head and any(row["publication_ref"] == publication_ref for row in
        PrototypePublications(workflow.state_dir).lineage(head, project_ref=project_ref)))


def reconcile_journal(workflow: BuilderWorkflowService, object_id: str, path: Path,
                      journal: dict[str, Any], current: Mapping[str, Any]) -> None:
    """A completed commit is recoverable; polling never initiates an edit."""
    validate_journal(journal, f"scenario:{object_id}")
    request, result = journal["request"], journal["result"]
    new_ref = result["publication_ref"]
    head = (current.get("prototype") or {}).get("publication_ref")
    if _head_contains(workflow, current, request["project_ref"], new_ref):
        validate_prepared_result(workflow, journal)
        journal["status"] = "committed"
    elif (head == request["base_publication_ref"] and current["generation"] == request["expected_generation"]
          and (current.get("change") or {}).get("change_id") == request["change_id"]):
        return  # Only the same admitted request may finish this uncommitted preparation.
    else:
        journal["status"] = "aborted"
    atomic_write_json(path, journal)


def observe_committed_replay(workflow: BuilderWorkflowService, object_id: str, path: Path,
                             request: Mapping[str, Any]) -> dict[str, Any] | None:
    """Prove this exact already-committed effect without compiling or applying any operation."""
    if not path.is_file():
        return None
    journal = _read(path)
    validate_journal(journal, request["project_ref"])
    if journal["request_digest"] != digest(request):
        raise BuilderWorkflowError("Immutable semantic replay does not match the retained request identity")
    current = workflow.lifecycle_state("scenario", object_id)
    if journal["status"] == "prepared":
        reconcile_journal(workflow, object_id, path, journal, current)
    if journal["status"] != "committed":
        return None
    if not _head_contains(workflow, current, request["project_ref"], journal["result"]["publication_ref"]):
        raise BuilderWorkflowError("The retained semantic effect is not in the committed publication lineage")
    validate_prepared_result(workflow, journal)
    return journal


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
        journal = _read(path)
        validate_journal(journal, base.workflow_ref)
        if journal["status"] != "prepared" or journal["request_digest"] != digest(request):
            raise BuilderWorkflowError("Immutable semantic transaction requires its exact prepared identity")
        validate_prepared_result(workflow, journal)
        result = journal["result"]
    else:
        reduced, brief, design_revision = _replay_source(workflow, request, base.document, base.brief)
        if reduced["semantic_digest"] == request["base_hash"]:
            raise BuilderWorkflowError("An immutable semantic transaction must change the admitted source")
        successor = f"{int(base.revision) + 1:03d}"
        publications = PrototypePublications(workflow.state_dir)
        prepared = publications.prepare(reduced["semantic_document"], project_ref=base.workflow_ref,
            change_id=request["change_id"], revision=successor, base_revision=base.revision,
            previous_publication_ref=base.publication_ref, brief=brief, source_scope=base.source_scope)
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
        if design_revision is not None:
            result["design_revision"] = design_revision
        journal = {"schema": JOURNAL_SCHEMA, "authority": NATIVE_JOURNAL, "status": "prepared",
                   "request": dict(request), "request_digest": digest(request),
                   "result": result, "result_digest": digest(result)}
        atomic_write_json(path, journal)

    # The exact address is durable before moving the head, so read-only
    # inspection can explain a completed publication even after lost response.
    write_receipt_address(path.parent, journal)

    outcome = workflow.commit_prepared_prototype("scenario", object_id, result["publication_ref"],
                                                  expected_generation=gate["generation"])
    if not outcome.get("committed") or outcome.get("publication_ref") != result["publication_ref"]:
        raise BuilderWorkflowError("Immutable semantic transaction did not observe its exact committed publication")
    journal["status"] = "committed"
    atomic_write_json(path, journal)
    return result
