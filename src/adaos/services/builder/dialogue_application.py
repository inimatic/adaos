"""Bounded, exact Application and UI observations for the Builder conversation.

Workflow history is not runtime identity. Package and Prototype declarations
are evidence of their own revisions, never proof of a browser interaction.
"""
from __future__ import annotations

import io
import json
import zipfile
from functools import lru_cache
from hashlib import sha256
from pathlib import Path


def _labels(widget):
    names = []
    for key in ("title", "label"):
        value = widget.get(key)
        if isinstance(value, str) and value.strip():
            names.append(value.strip()[:100])
    config = widget.get("config")
    config = config if isinstance(config, dict) else {}
    # Labels in declared actions/forms are useful UI evidence. Do not include
    # initial state, user records, arbitrary expressions, prompts or handlers.
    for source in (widget, config):
        for key in ("actions", "buttons", "fields", "items", "tabs"):
            for item in (source.get(key) if isinstance(source.get(key), list) else [])[:20]:
                if isinstance(item, dict):
                    label = item.get("label") or item.get("title")
                    if isinstance(label, str) and label.strip():
                        names.append(label.strip()[:100])
    return list(dict.fromkeys(names))[:12]


def outline(document, *, project_ref, revision, source_ref, edition):
    """Describe static UI declarations, with explicit bounds on screen and widget count."""
    ui = (document.get("ui") or {}).get("application") or {}
    pages = []
    for key in ("desktop", "mobile"):
        page = (ui.get(key) or {}).get("pageSchema")
        if isinstance(page, dict):
            pages.append((key, page))
    rows = []
    for layout, page in pages:
        widgets = page.get("widgets") or []
        if not isinstance(widgets, list):
            continue
        prefix = f"{edition}; {layout}; page {str(page.get('title') or page.get('id') or '')[:100]}; "
        entries = []
        for widget in widgets[:60]:
            if not isinstance(widget, dict):
                continue
            name = str(widget.get("id") or "")[:80]
            kind = str(widget.get("type") or "")[:40]
            labels = _labels(widget)
            entries.append(f"{name} ({kind})" + (": " + ", ".join(labels) if labels else ""))
        chunks = []
        chunk = prefix
        for entry in entries:
            if len(chunk) + len(entry) + 2 > 740:
                chunks.append(chunk)
                chunk = f"{edition}; {layout} (continued): "
            chunk += entry[:min(500, 740-len(chunk))] + "; "
        chunks.append(chunk)
        for index, summary in enumerate(chunks[:4]):
            rows.append({"project_ref": project_ref, "revision": revision,
                         "source_ref": f"{source_ref}#ui:{layout}:{index}", "summary": summary[:768]})
    return rows[:6]


@lru_cache(maxsize=32)
def _verified_webui(path, digest, size, mtime_ns):
    from adaos.services.artifact_pipeline.packages import verify_artifact_package
    raw = Path(path).read_bytes()
    verified = verify_artifact_package(raw, expected_digest=digest)
    if "webui.json" not in verified.file_names:
        return None
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        info = archive.getinfo("webui.json")
        if info.file_size > 2 * 1024 * 1024:
            return None
        return json.loads(archive.read(info).decode("utf-8-sig"))


def observe_application(plans, app, project_ref, focus, *, webspace_id):
    from adaos.sdk import applications, navigation
    from adaos.services.artifact_pipeline.packages import ContentAddressedPackageStore
    from adaos.services.builder.workflow import BuilderWorkflowService
    from adaos.services.builder.prototype_history import PrototypeHistoryService
    from adaos.services.builder.workbench import BuilderWorkbenchService

    result = {"application_id": app.application_id, "webspace_id": webspace_id,
              "observation": "unavailable"}
    evidence = []
    kind, _, identity = project_ref.partition(":")
    try:
        lifecycle = applications.get_lifecycle(app.application_id, webspace_id=webspace_id)
        runtime, install = lifecycle["runtime"], lifecycle["installation"]
        result.update(observation="observed", selected=bool(runtime["selected"]), selected_version=runtime.get("version"),
                      selected_release_digest=runtime.get("release_digest"), selected_source=runtime.get("source"),
                      installed_stable_version=install.get("stable_version"), installed_stable_digest=install.get("stable_release_digest"),
                      admission=runtime.get("admission"), reason=runtime.get("reason"), integrity=runtime.get("integrity"))
        # Applications calls this selected local Trial Private Beta. It is
        # not a preliminary step before a separate private channel release.
        if runtime.get("source") == "local_trial" and runtime["selected"]:
            result["selected_edition"] = "private_beta"
        open_action = lifecycle.get("actions", {}).get("open") or {}
        if open_action.get("eligible") and kind == "scenario":
            scope = navigation.runtime_scope()
            if scope.get("zone") and scope.get("subnet_id"):
                result["selected_open_url"] = navigation.build_url(navigation.webspace_destination(
                    zone=scope["zone"], subnet_id=scope["subnet_id"], webspace_id=webspace_id,
                    space_kind="workspace", expected_scenario_id=identity))
            if result.get("selected_edition") == "private_beta":
                from adaos.sdk import access
                from adaos.services.agent_context import get_ctx
                from adaos.services.builder.trial_review_actions import review_url
                from adaos.services.component_updates import ComponentUpdateService
                from adaos.services.trial_permission_actions import owner_ref

                caller = access.caller() or {}
                principal = "user:" + caller.get("id", "")
                owner = get_ctx()
                owner = getattr(owner, "authority_context", None) or owner
                candidate_id = (lifecycle.get("candidate") or {}).get("candidate_id")
                if caller.get("kind") == "user" and principal == owner_ref(owner) and candidate_id:
                    review = ComponentUpdateService(plans.state_dir).trial_review_for_candidate(candidate_id)
                    if (review and review["application_id"] == app.application_id
                            and review.get("reviewer_ref", principal) == principal
                            and review["target"]["webspace_id"] == webspace_id
                            and review["candidate_ref"]["release_digest"] == runtime.get("release_digest")):
                        destination = review_url(review)
                        result.update(selected_review_notice_id=review["notice_id"], selected_open_url=destination)
        if runtime.get("release_digest") and kind == "scenario":
            release = plans.applications.get_release(app.application_id, runtime["release_digest"])
            component = next((item for item in release.project_release.components
                              if item.kind == kind and item.artifact_id == identity), None)
            if component:
                result["selected_component_version"] = component.version
                store = ContentAddressedPackageStore(plans.state_dir / "artifact_pipeline/packages")
                path = store.package_path(component.digest)
                stat = path.stat()
                if stat.st_size <= 4 * 1024 * 1024:
                    document = _verified_webui(str(path), component.digest, stat.st_size, stat.st_mtime_ns)
                    if isinstance(document, dict):
                        evidence.extend(outline(document, project_ref=project_ref, revision=component.version,
                            source_ref="release:" + runtime["release_digest"], edition="Selected Application package declaration"))
                        result["selected_ui_evidence"] = "package_declaration"
                if "selected_ui_evidence" not in result:
                    result["selected_ui_evidence"] = "not_available_within_read_budget"
    except (OSError, ValueError, RuntimeError, KeyError, TypeError):
        # Keep independently observed identity even if its optional UI package
        # is unavailable. Do not substitute a different revision.
        if result["observation"] == "observed":
            result["selected_ui_evidence"] = "unavailable"
    if kind == "scenario":
        if focus.get("prototype_revision"):
            result["workflow_prototype_revision"] = focus["prototype_revision"]
        try:
            from adaos.services.yaml_documents import load_safe_yaml
            workflow = BuilderWorkflowService.from_context()
            project_id = app.legacy_project_id
            try:
                manifest = workflow.project_root("project", project_id) / "project.yaml"
                if manifest.stat().st_size <= 128 * 1024:
                    declaration = load_safe_yaml(manifest.read_text(encoding="utf-8-sig")) or {}
                    if declaration.get("id") == project_id and declaration.get("version"):
                        result["alpha_application_version"] = str(declaration["version"])
            except (OSError, ValueError, RuntimeError, KeyError):
                pass
            history = workflow.lifecycle_state(kind, identity).get("publication") or {}
            release_record = history.get("release_record") or {}
            if history.get("current_version"):
                published_project = release_record.get("project_id")
                result.update(history_publication_version=history["current_version"],
                    history_publication_project=published_project,
                    history_publication_kind=("application" if published_project == project_id else
                                              "legacy_component" if published_project == identity else "unqualified"),
                    history_publication_at=history.get("published_at"))
            root = workflow.project_root(kind, identity)
            revision = workflow.current_prototype_revision(kind, identity)
            if revision:
                result["alpha_revision"] = revision
            declaration = root / "webui.json"
            manifest = root / "scenario.yaml"
            if declaration.stat().st_size <= 2 * 1024 * 1024 and manifest.stat().st_size <= 128 * 1024:
                raw = declaration.read_bytes()
                version = str((load_safe_yaml(manifest.read_text(encoding="utf-8-sig")) or {}).get("version") or "")
                identity_digest = "sha256:" + sha256(raw).hexdigest()
                result.update(alpha_source_version=version, alpha_source_digest=identity_digest,
                              alpha_ui_evidence="working_declaration")
                document = json.loads(raw.decode("utf-8-sig"))
                evidence.extend(outline(document, project_ref=project_ref, revision=version or revision or identity_digest,
                    source_ref=f"alpha:{identity}:{identity_digest}", edition="Current working Alpha source declaration")[:4])
                if revision:
                    # After Automation the working UI need not equal its older
                    # Prototype snapshot. Never give that snapshot Alpha authority.
                    from adaos.services.resources.prototype import prototype_webui_digest
                    retained = PrototypeHistoryService(workflow).read(kind, identity, revision)
                    if isinstance(retained.get("after_webui"), dict):
                        result["alpha_matches_retained_prototype"] = (
                            prototype_webui_digest(document) == prototype_webui_digest(retained["after_webui"]))
        except (OSError, ValueError, RuntimeError, KeyError):
            result.setdefault("alpha_ui_evidence", "unavailable")
        try:
            preview = BuilderWorkbenchService().observed_prototype_preview(webspace_id, identity, result.get("alpha_revision") or "")
            result["preview_status"] = preview["status"]
            if preview["status"] == "ready":
                result["preview_url"] = preview["url"]
        except (OSError, ValueError, RuntimeError, KeyError):
            result["preview_status"] = "unavailable"
    return {key: value for key, value in result.items() if value is not None}, evidence[:10]
