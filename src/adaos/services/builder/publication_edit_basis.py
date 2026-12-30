"""The exact, read-only semantic basis of an immutable Prototype head."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from adaos.services.builder_context import digest

from .prototype_publications import PrototypePublications
from .semantic_prototype import compile_semantic_prototype
from .workflow import BuilderWorkflowError, BuilderWorkflowService


def canonical_document(snapshot: dict[str, Any]) -> dict[str, Any]:
    # A preparation seals both the submitted source and the actual canonical
    # document it compiled. Edits address the latter, not a reconstruction
    # of the old source with today's compiler.
    compiled = snapshot["compiled"]
    document = compiled.get("semantic_document")
    if (not isinstance(document, dict) or document.get("schema") != "adaos.webui.semantic.v2"
            or compiled.get("semantic_digest") != digest(document)):
        raise BuilderWorkflowError("Immutable Prototype needs a canonical semantic-v2 edit basis")
    return document


@dataclass(frozen=True, slots=True)
class PublicationEditBasis:
    publication_ref: str
    workflow_ref: str
    revision: str
    document: dict[str, Any]
    webui: dict[str, Any]
    locale_dictionaries: dict[str, dict[str, Any]]
    brief: dict[str, Any] | None
    source_scope: dict[str, Any] | None

    @classmethod
    def current(cls, workflow: BuilderWorkflowService, object_id: str, *, observe_history=False) -> PublicationEditBasis | None:
        value = workflow._committed_prototype_publication("scenario", object_id)
        if value is None:
            return None
        seed, compiled = value["seed"], value["compiled"]
        document, locales = canonical_document(value), compiled.get("locale_dictionaries")
        if (not isinstance(locales, dict) or not locales
                or not all(isinstance(dictionary, dict) and dictionary
                           and all(isinstance(key, str) and isinstance(text, str) for key, text in dictionary.items())
                           for dictionary in locales.values())):
            raise BuilderWorkflowError("Immutable Prototype needs a localized semantic-v2 edit basis")
        source_scope = seed.get("source_scope")
        if source_scope is not None and not observe_history:
            from .authoring_scope import verify_frozen_authoring_scope

            verify_frozen_authoring_scope(workflow, source_scope)
        return cls(value["publication_ref"], seed["project_ref"], seed["revision"], document,
                   compiled["webui"], locales, value.get("brief"), source_scope)

    def preview_compile(self, candidate: dict[str, Any], *, derived_brief: dict[str, Any] | None = None) -> dict[str, Any]:
        """Check the effective Brief in the current namespace, without staging a successor."""
        return compile_semantic_prototype(
            candidate, brief=self.brief if derived_brief is None else derived_brief, project_ref=PrototypePublications._runtime_project_ref(
                {"project_ref": self.workflow_ref, "source_scope": self.source_scope}),
            runtime_scope_ref=self.publication_ref,
        )
