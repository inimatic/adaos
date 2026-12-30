"""Builder draft and preview services."""

from importlib import import_module

# Passive ticket and discovery readers import specific Builder submodules.
# Load the public services when their caller asks for them.
_EXPORTS = {
    "BuilderAutomationService": "automation",
    "BuilderProjectCatalogService": "project_catalog",
    "BuilderProjectSourceService": "sources",
    "BuilderSemanticUIService": "semantic_ui",
    "BuilderSourceRecoveryRequired": "workspace",
    "BuilderWorkspaceService": "workspace",
    "BuilderWorkbenchService": "workbench",
    "BuilderWorkflowError": "errors",
    "BuilderWorkflowService": "workflow",
    "PrototypeDataRuntime": "prototype_runtime",
    "extract_composition_slice": "composition",
    "validate_conversational_workflow_slice": "conversational_prototype",
    "build_automation_handoff": "prototype_handoff",
    "admit_automation_handoff": "prototype_handoff",
    "compile_prototype_cbs": "cbs",
    "validate_cbs_compilation": "cbs",
    "validate_cbs_intent": "cbs_intent",
    "BuilderUIStudioError": "ui_studio",
    "BuilderUIStudioService": "ui_studio",
}
__all__ = list(_EXPORTS)


def __getattr__(name: str):
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{module}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()).union(_EXPORTS))
