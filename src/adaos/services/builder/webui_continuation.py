"""Commit a checked presentation edit through the ordinary Prototype lifecycle."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import re

from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.development_source_admission import source_write_admission

from .current_webui import label_preview, menu_preview, menu_request, read_basis
from .errors import BuilderWorkflowError
from .semantic_graph import SemanticGraphService, _LOCK, _operation_root, _read, digest
from .semantic_label_requests import parse_request
from .semantic_locale_projection import read_semantic_locale_dictionaries
from .semantic_source_migration import plan_for_working_source, read_committed_migration, stamp_working_source


_MIGRATE_SOURCE = re.compile(r"(?:migrate (?:the )?(?:prototype|semantic) source|мигрируй семантический источник(?: прототипа)?)\s*[.!]?", re.I)


def _encoded(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")


def continue_reviewed_webui(submission, *, locale, original_brief_missing=False):
    from adaos.sdk.core.authoring import _authoring_context, _require_authoring_access

    text = submission["input_text"]
    menu = menu_request(text)
    rename = parse_request(text)
    rename = rename if rename and rename["kind"] == "rename" and rename["target_kind"] == "field" else None
    migrate = bool(_MIGRATE_SOURCE.fullmatch(text.strip()))
    if not (menu or rename or migrate):
        return None

    with _authoring_context("builder.prototype.continue_current_webui", effect="mutate"):
        _require_authoring_access(effect="mutate")
        service = SemanticGraphService.from_context()
        workflow = service.workflow
        project_ref = submission["project_ref"]
        object_id = project_ref.partition(":")[2]
        root = workflow.project_root("scenario", object_id)
        operation_root = _operation_root(workflow, project_ref)
        transaction_id = "webui-edit-" + digest([project_ref, submission["source_message_id"]])[7:39]
        requested_change = submission["change_ref"].removeprefix("change:")
        path = operation_root / (digest([requested_change, transaction_id])[7:] + ".json")
        with source_write_admission(workflow.dev_projects_root), _LOCK, mutation_lock(operation_root / ".mutation.lock"):
            service._recover(root, object_id)
            gate = workflow.prototype_edit_context("scenario", object_id)
            change_id = (gate.get("change") or {}).get("change_id")
            if (submission["change_ref"] != "change:" + str(change_id)
                    or not gate["capabilities"]["can_edit_prototype"]
                    or workflow._committed_prototype_publication("scenario", object_id, include_snapshot=False)):
                return None
            origin = {"source_message_id": submission["source_message_id"], "instruction": text,
                      "source_revision": submission["prototype_revision"]}
            if path.is_file():
                saved = _read(path)
                saved_request = saved["request"]
                if (saved_request.get("origin") != origin or saved_request.get("project_ref") != project_ref
                        or saved_request.get("transaction_id") != transaction_id or saved_request.get("change_id") != change_id
                        or saved["request_digest"] != digest(saved_request)):
                    raise BuilderWorkflowError("The confirmed edit differs from its retained transaction")
                if saved["status"] == "committed":
                    return saved["result"]
                raise BuilderWorkflowError("Retry the Prototype edit from its current review")
            old_revision = workflow.current_prototype_revision("scenario", object_id)
            if not old_revision or not old_revision.isdigit() or old_revision != origin["source_revision"]:
                return None
            semantic_present = service._file(root, "semantic.webui.json").is_file()
            try:
                basis = read_basis(service, root, allow_semantic_source=semantic_present and not original_brief_missing)
            except (OSError, ValueError) as exc:
                if semantic_present and not migrate:
                    return None
                return {"ok": False, "status": "prototype_current_source_unavailable",
                        "source_diagnostic": {"code": "working_webui_invalid", "error_type": type(exc).__name__}}
            if basis is None:
                if original_brief_missing or (semantic_present and not migrate):
                    return None  # The caller retains the original Brief reference and digest.
                return {"ok": False, "status": "prototype_current_source_unavailable",
                        "source_diagnostic": {"code": "working_webui_unverified"}}
            document, inline_manifest = basis
            committed = read_committed_migration(service, root, document, project_ref)
            migration = None
            if semantic_present and not committed and not original_brief_missing:
                migration = plan_for_working_source(service, root, document, project_ref, check_compilation=True)
                if not migration and not migrate:
                    return None
            if migrate and not migration:
                if committed:
                    return {"ok": True, "status": "source_already_migrated", "scenario_id": object_id,
                            "ui_revision": {"revision": old_revision}, "migration_ref": committed["receipt_id"]}
                return {"ok": False, "status": "prototype_current_source_unavailable"}

            if migrate:
                preview = deepcopy(document), []
            else:
                dictionaries = read_semantic_locale_dictionaries(root)
                preview = (menu_preview(document, menu, locale=locale) if menu else
                           label_preview(document, rename, locale=locale, dictionaries=dictionaries))
            if preview is None:
                return {"ok": False, "status": "prototype_visible_target_required"}
            candidate, refs = preview
            if candidate == document and not migration:
                return None
            if migration:
                semantic, receipt = migration
                stamp_working_source(candidate, change_id=change_id, transaction_id=transaction_id, receipt=receipt)

            known = [int(file.stem) for file in (root / "ui_revisions").glob("*.json") if file.stem.isdigit()]
            revision = f"{max([int(old_revision), *known]) + 1:03d}"
            if len(revision) > 6:
                raise BuilderWorkflowError("Prototype revision capacity exceeded")
            request = {
                "project_ref": project_ref, "change_id": change_id, "transaction_id": transaction_id, "origin": origin,
                "expected_generation": gate["generation"], "source_revision": old_revision, "source_digest": digest(document),
            }
            evidence = {
                "authority": "current_webui", "status": "current", "source_revision": old_revision,
                "source_digest": request["source_digest"], "candidate_digest": digest(candidate), "affected_refs": refs,
                **({"retained_semantic_diagnostic": "prototype_brief_unavailable"} if original_brief_missing else {}),
            }
            if migration:
                request["semantic_source_digest"] = receipt["source_digest"]
                evidence["migration"] = receipt
            result = {
                "ok": True, "status": "applied", "scenario_id": object_id, "revision": revision,
                "ui_revision": {"revision": revision}, "patch": {"status": "applied", "revision": revision},
                "source_basis": evidence, "model_calls": 0,
            }
            executable = _encoded(candidate)
            after = {
                "webui.json": executable, "ui_revisions/current.txt": (revision + "\n").encode("utf-8"),
                f"ui_revisions/{revision}.json": _encoded({
                    "schema": "adaos.builder.ui_revision.v1", "revision": revision, "scenario_id": object_id,
                    "change_id": change_id, "request": {"text": text}, "after_webui": candidate, "source_basis": evidence,
                    "patch": {"id": transaction_id, "operation": "current_webui", "status": "applied"},
                }),
            }
            if inline_manifest is not None:
                after["scenario.json"] = _encoded({**inline_manifest, "ui": candidate["ui"]})
            evidence_refs = [f"ui_revision:{revision}", "sha256:" + hashlib.sha256(executable).hexdigest()]
            base_artifacts = {"webui.json": request["source_digest"]}
            if migration:
                after["semantic.webui.json"] = _encoded(semantic)
                base_artifacts["semantic.webui.json"] = receipt["source_digest"]
                evidence_refs.append(receipt["receipt_id"])
            if inline_manifest is not None:
                base_artifacts["scenario.json"] = digest(inline_manifest)
            return service._commit_working_edit(root, object_id, path, request, result, after,
                actor="builder.current_webui", base_artifacts=base_artifacts, metadata={
                    "revision": revision, "change_id": change_id, "run_id": transaction_id,
                    "input_refs": [f"ui_revision:{old_revision}"], "output_refs": [f"ui_revision:{revision}"],
                    "evidence_refs": evidence_refs, "prototype_acceptance_required": True,
                })
