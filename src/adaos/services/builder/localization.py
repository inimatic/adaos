"""Review and commit an exact localization delta using the existing Prototype owners."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.development_source_admission import source_write_admission

from .current_webui import read_basis
from .errors import BuilderWorkflowError
from .interface_locales import locale_code
from .localization_delta import admit_translations, build_delta, document_inventory, insert_graph_translations, key_inventory
from .prototype_publications import PrototypePublications
from .publication_edit_basis import PublicationEditBasis
from .semantic_graph import SemanticGraphService, _LOCK, _operation_root, _read, digest
from .semantic_locale_projection import read_semantic_locale_dictionaries
from .webui_continuation import _encoded


class BuilderLocalization:
    def __init__(self, workflow):
        self.workflow = workflow
        self.graph = SemanticGraphService(workflow)

    def _basis(self, object_id, *, observe_history):
        root = self.workflow.project_root("scenario", object_id)
        publication = PublicationEditBasis.current(self.workflow, object_id, observe_history=observe_history)
        if publication is not None:
            return root, publication, publication.webui, None, publication.locale_dictionaries, publication.revision
        basis = read_basis(self.graph, root)
        revision = self.workflow.current_prototype_revision("scenario", object_id)
        if basis is None or not revision:
            raise BuilderWorkflowError("Open a working Prototype before preparing localization")
        webui, mirror = basis
        return root, None, webui, mirror, read_semantic_locale_dictionaries(root), revision

    def _delta(self, object_id, basis, locale):
        _root, publication, webui, _mirror, dictionaries, revision = basis
        attach_resource = False
        if publication is None:
            inventory = key_inventory(webui, dictionaries)
            source = digest({"webui": webui, "dictionaries": dictionaries})
            target = locale_code(locale)
            resources = webui["ui"]["application"].get("resources", {})
            attach_resource = bool(dictionaries.get(target)) and not any(
                isinstance(value, dict) and value.get("role") == "i18n" and value.get("locale") == target
                for value in resources.values()
            )
        else:
            inventory = document_inventory(publication.document)
            source = digest({"publication_ref": publication.publication_ref, "document": publication.document})
        if not inventory:
            raise BuilderWorkflowError("The selected interface does not expose any owned localization keys")
        return build_delta(project_ref=f"scenario:{object_id}", revision=revision, source_digest=source,
                           locale=locale, inventory=inventory, attach_resource=attach_resource)

    def plan(self, object_id, locale):
        return self._delta(object_id, self._basis(object_id, observe_history=True), locale)

    def apply(self, object_id, *, change_id, locale, expected_delta_digest, translations):
        if not (locale := locale_code(locale)):
            raise BuilderWorkflowError("Choose a supported interface language")
        root = self.workflow.project_root("scenario", object_id)
        project_ref = f"scenario:{object_id}"
        operation_root = _operation_root(self.workflow, project_ref)
        transaction_id = "localization-" + digest([project_ref, change_id, expected_delta_digest])[7:39]
        path = operation_root / (digest([change_id, transaction_id])[7:] + ".json")
        native_path = operation_root / "localization" / path.name
        incoming = digest({"locale": locale, "translations": translations})
        with source_write_admission(self.workflow.dev_projects_root), _LOCK, mutation_lock(operation_root / ".mutation.lock"):
            self.graph._recover(root, object_id)
            gate = self.workflow.prototype_edit_context("scenario", object_id)
            if (gate.get("change") or {}).get("change_id") != change_id:
                raise BuilderWorkflowError("The localization belongs to a different Change")
            for record_path in (path, native_path):
                if record_path.is_file():
                    saved = _read(record_path)
                    if (saved.get("request_digest") != digest(saved["request"])
                            or saved["request"].get("proposal_digest") != incoming
                            or saved["request"].get("transaction_id") != transaction_id
                            or saved["request"].get("project_ref") != project_ref
                            or (record_path == native_path and saved.get("result_digest") != digest(saved["result"]))):
                        raise BuilderWorkflowError("This localization delta already has a different proposal")
                    if saved.get("status") == "committed":
                        return saved["result"]
                    if record_path == native_path:
                        return self._commit_native(object_id, saved, native_path, gate)
                    raise BuilderWorkflowError("Reopen the localization delta after a recovered edit")
            if not gate["capabilities"]["can_edit_prototype"]:
                raise BuilderWorkflowError("The current Change cannot edit its Prototype")

            basis = self._basis(object_id, observe_history=False)
            delta = self._delta(object_id, basis, locale)
            admitted = admit_translations(delta, translations, expected_delta_digest=expected_delta_digest)
            if not admitted and not delta["attach_resource"]:
                return {"status": "current", "revision": delta["revision"], "locale": delta["locale"]}
            request = {"project_ref": project_ref, "change_id": change_id, "transaction_id": transaction_id,
                       "expected_generation": gate["generation"], "proposal_digest": incoming, "delta_digest": expected_delta_digest}
            if basis[1] is not None:
                return self._prepare_native(object_id, basis[1], request, delta, admitted, native_path, gate)
            return self._apply_working(object_id, basis, request, delta, admitted, path)

    def _apply_working(self, object_id, basis, request, delta, translations, journal):
        root, _publication, webui, mirror, dictionaries, revision = basis
        locale = delta["locale"]
        relative = f"assets/i18n/{locale}.json"
        candidate = deepcopy(webui)
        application = candidate["ui"]["application"]
        resources = application.setdefault("resources", {})
        declarations = [value for value in resources.values() if isinstance(value, dict)
                        and value.get("role") == "i18n" and value.get("locale") == locale]
        if len(declarations) > 1 or any(value.get("path") != relative for value in declarations):
            raise BuilderWorkflowError("The target language has a different declared locale resource")
        if not declarations:
            key = f"{application['desktop']['pageSchema']['id']}.i18n.{locale}"
            if key in resources:
                raise BuilderWorkflowError("The locale resource identity is already in use")
            resources[key] = {"kind": "data", "role": "i18n", "locale": locale, "path": relative,
                              "mime": "application/json", "delivery": "core"}
        existing = dictionaries.get(locale)
        if existing is None and self.graph._file(root, relative).exists():
            raise BuilderWorkflowError("The existing locale resource could not be verified")
        if set(translations) & (existing or {}).keys():
            raise BuilderWorkflowError("A localization delta cannot replace approved wording")

        if not revision.isdigit():
            raise BuilderWorkflowError("The working Prototype revision is invalid")
        known = [int(file.stem) for file in (root / "ui_revisions").glob("*.json") if file.stem.isdigit()]
        successor = f"{max([int(revision), *known]) + 1:03d}"
        result = self._result(delta, successor, translations)
        executable = _encoded(candidate)
        after = {
            "webui.json": executable, relative: (_encoded({**(existing or {}), **translations}) if translations
                                                   else self.graph._file(root, relative).read_bytes()),
            "ui_revisions/current.txt": (successor + "\n").encode("utf-8"),
            f"ui_revisions/{successor}.json": _encoded({"schema": "adaos.builder.ui_revision.v1", "scenario_id": object_id,
                "revision": successor, "change_id": request["change_id"], "after_webui": candidate,
                "patch": {"operation": "add_interface_language", "id": request["transaction_id"]}, "localization": result}),
        }
        before = {"webui.json": digest(webui), relative: digest(existing) if existing is not None else None}
        if mirror is not None:
            after["scenario.json"] = _encoded({**mirror, "ui": candidate["ui"]})
            before["scenario.json"] = digest(mirror)
        return self.graph._commit_working_edit(root, object_id, journal, request, result, after,
            actor="builder.localization", base_artifacts=before, metadata={"revision": successor,
                "change_id": request["change_id"], "run_id": request["transaction_id"],
                "input_refs": [f"ui_revision:{revision}"], "output_refs": [f"ui_revision:{successor}"],
                "evidence_refs": [delta["delta_digest"], "sha256:" + hashlib.sha256(executable).hexdigest()],
                "prototype_acceptance_required": True})

    def _prepare_native(self, object_id, base, request, delta, translations, journal, gate):
        successor = f"{int(base.revision) + 1:03d}"
        document = insert_graph_translations(base.document, delta["locale"], translations)
        publications = PrototypePublications(self.workflow.state_dir)
        prepared = publications.prepare(document, project_ref=base.workflow_ref, change_id=request["change_id"],
            revision=successor, base_revision=base.revision, previous_publication_ref=base.publication_ref,
            brief=base.brief, source_scope=base.source_scope)
        dictionaries = prepared["compiled"]["locale_dictionaries"]
        if any(dictionaries.get(locale, {}).get(key) != text for locale, dictionary in base.locale_dictionaries.items()
               for key, text in dictionary.items()):
            raise BuilderWorkflowError("The localized candidate changes previously approved wording")
        projected = document_inventory(prepared["compiled"]["semantic_document"])
        if any((projected.get(key) or {}).get("texts", {}).get(delta["locale"]) != text for key, text in translations.items()):
            raise BuilderWorkflowError("Some approved translations did not reach the compiled Prototype")
        result = {**self._result(delta, successor, translations), "publication_ref": prepared["publication_ref"]}
        request = {**request, "previous_publication_ref": base.publication_ref}
        record = {"status": "prepared", "request": request, "request_digest": digest(request),
                  "result": result, "result_digest": digest(result)}
        atomic_write_json(journal, record)
        return self._commit_native(object_id, record, journal, gate)

    def _commit_native(self, object_id, record, journal, gate):
        request, result = record["request"], record["result"]
        publications = PrototypePublications(self.workflow.state_dir)
        prepared = publications.load(result["publication_ref"])
        seed = prepared["seed"]
        if (seed["project_ref"] != request["project_ref"] or seed["change_id"] != request["change_id"]
                or seed["previous_publication_ref"] != request["previous_publication_ref"] or seed["revision"] != result["revision"]):
            raise BuilderWorkflowError("The localization publication belongs to a different operation")
        head = self.workflow._committed_prototype_publication("scenario", object_id, include_snapshot=False)
        if (head or {}).get("publication_ref") != result["publication_ref"]:
            if (gate["generation"] != request["expected_generation"]
                    or (head or {}).get("publication_ref") != request["previous_publication_ref"]):
                raise BuilderWorkflowError("The Prototype changed before localization was committed")
            publications.materialize(result["publication_ref"])
            outcome = self.workflow.commit_prepared_prototype("scenario", object_id, result["publication_ref"],
                                                             expected_generation=request["expected_generation"])
            if outcome.get("publication_ref") != result["publication_ref"] or not outcome.get("committed"):
                raise BuilderWorkflowError("The localized Prototype could not be confirmed")
        record["status"] = "committed"
        atomic_write_json(journal, record)
        return result

    @staticmethod
    def _result(delta, revision, translations):
        return {"status": "applied", "revision": revision, "previous_revision": delta["revision"], "locale": delta["locale"],
                "delta_digest": delta["delta_digest"], "added_keys": sorted(translations),
                "translations_digest": digest(translations), "preserved_key_count": delta["preserved_key_count"]}
