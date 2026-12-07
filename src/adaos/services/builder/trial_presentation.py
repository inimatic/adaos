"""Address an owner review using the presentation in the sealed primary package."""
from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from typing import Mapping


def _object(value) -> Mapping:
    return value if isinstance(value, Mapping) else {}


def _id(value) -> bool:
    # Registry identifiers are opaque, including names with ':'; only local
    # registry keys can be used in the modal/address lookup.
    return (isinstance(value, str) and bool(value.strip()) and value == value.strip()
            and not any(char in "/\\?#" or ord(char) < 32 for char in value)
            and not value.lower().startswith(("http:", "https:", "file:", "data:", "javascript:", "mailto:")))


def _modal_opens_view(value, view, *, navigate):
    modal = _object(value)
    contract = modal.get("interface")
    if not isinstance(contract, Mapping):
        contract = _object(_object(modal.get("schema")).get("interface"))
    routes = _object(contract.get("routes"))
    if navigate:
        matching = [route for route, spec in routes.items() if _object(spec).get("view") == view and _id(route)]
        if matching:
            return len(matching) == 1
    route = contract.get("defaultRoute")
    if _id(route) and _object(routes.get(route)).get("view") == view:
        return True
    implementation = modal.get("implements")
    return (implementation == view or isinstance(implementation, list) and view in implementation) and not routes


def primary_skill(activation: Mapping) -> str | None:
    """Match the primary skill to the Candidate's verified package digest."""
    digest = _object(activation.get("candidate_ref")).get("package_digest")
    packages = activation.get("package_refs")
    if (not digest or not isinstance(packages, (list, tuple))
            or _object(activation.get("project_ref")).get("kind") != "skill"):
        return None
    matches = [item for item in packages if _object(item).get("digest") == digest]
    if len(matches) != 1 or matches[0].get("kind") != "skill":
        return None
    component_id = matches[0].get("artifact_id")
    return component_id if _id(component_id) else None


def sealed_skill_modal(state_dir: Path, activation: Mapping) -> dict | None:
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore, PackageVerificationError

    ref = activation["candidate_ref"]
    component_id = primary_skill(activation)
    if not component_id:
        return None
    try:
        content, verified = ContentAddressedPackageStore(
            state_dir / "artifact_pipeline" / "packages").read_verified(ref["package_digest"])
        if (verified.ref.kind, verified.ref.artifact_id, verified.ref.digest) != ("skill", component_id, ref["package_digest"]):
            return None
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            ui = json.loads(archive.read("webui.json"))
    except (FileNotFoundError, KeyError, ValueError, PackageVerificationError, zipfile.BadZipFile):
        return None
    ui = _object(ui)
    interface = _object(ui.get("interface"))
    view = interface.get("defaultView")
    if not _id(view):
        return None
    views = _object(interface.get("views"))
    if not isinstance(views.get(view), Mapping):
        return None
    surfaces = views[view].get("surfaces")
    if surfaces is not None and (not isinstance(surfaces, list) or "modal" not in surfaces):
        return None
    modals = _object(_object(ui.get("registry")).get("modals"))
    apps = ui.get("apps")
    if not isinstance(apps, list):
        return None
    addressed = set()
    for app in apps:
        app = _object(app)
        action = _object(app.get("action"))
        navigate = action.get("navigate")
        if (navigate is not None and navigate != view) or app.get("url") or any(action.get(k) for k in ("url", "openOverlay", "openWorkspace")):
            continue
        declared = [value for value in (action.get("openModal"), app.get("launchModal")) if value is not None]
        if any(not _id(value) for value in declared) or len(set(declared)) > 1:
            continue
        candidates = declared or (modals.keys() if navigate else ())
        for modal in candidates:
            if _id(modal) and _modal_opens_view(modals.get(modal), view, navigate=bool(navigate)):
                addressed.add(modal)
    if len(addressed) != 1:
        return None
    return {"kind": "skill_modal", "component": {"type": "skill", "id": component_id},
            "view_id": view, "modal_id": addressed.pop()}


def review_component(source: Mapping) -> tuple[str, str]:
    presentation = _object(source.get("presentation"))
    if presentation.get("kind") == "skill_modal":
        return "skill", _object(presentation.get("component")).get("id", "")
    return "scenario", _object(source.get("target")).get("scenario_id", "")


def review_notice_id(source: Mapping) -> str:
    from adaos.services.component_updates import _notice_id

    return _notice_id(*review_component(source), (source.get("candidate_ref") or {}).get("candidate_id", ""))


def review_target(source: Mapping) -> dict:
    target = dict(_object(source.get("target")))
    if _object(source.get("presentation")).get("kind") == "skill_modal":
        target["scenario_id"] = "web_desktop"
    return target
