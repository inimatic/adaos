"""Read the retained Automation UI with exact task identity, never DEV fallback."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from adaos.services.artifact_pipeline.storage import mutation_lock
from adaos.services.yaml_documents import load_safe_yaml


_TASK_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,159}")
_PROJECT_MANIFEST = "project/project.yaml"


def snapshot_lock_path(root: Path) -> Path:
    return root.parent / ".automation-snapshot.lock"


def automation_snapshot_root(state_dir: Path, scenario_id: str) -> Path:
    if not _TASK_ID.fullmatch(scenario_id):
        raise ValueError("Invalid Automation scenario ID")
    return state_dir / "builder" / "workflow_snapshots" / "scenario" / scenario_id / "automation"


def automation_revision_path(root: Path, task_id: str) -> Path:
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError("Invalid Automation task revision")
    return root.parent / "automation_revisions" / task_id


def _read_snapshot(root: Path, scenario_id: str, task_id: str | None) -> tuple[Path, dict]:
    candidates = (root, automation_revision_path(root, task_id)) if task_id else (root,)
    for candidate in candidates:
        try:
            metadata = json.loads((candidate / "snapshot.json").read_text(encoding="utf-8-sig"))
        except FileNotFoundError:
            continue
        if (isinstance(metadata, dict) and metadata.get("object_type") == "scenario"
                and metadata.get("object_id") == scenario_id and metadata.get("task_id")
                and (not task_id or metadata["task_id"] == task_id)):
            return candidate, metadata
    raise ValueError("Automation Preview requires the exact retained task revision")


def _project_application(content: bytes, project_ref: str) -> dict | None:
    project_id = project_ref.removeprefix("project:")
    manifest = load_safe_yaml(content.decode("utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("id") != project_id:
        raise ValueError("Automation snapshot Project identity mismatch")
    version = str(manifest.get("version") or "").strip()
    return {"id": project_id, "version": version, "stage": "alpha"} if version else None


def snapshot_application(root: Path, project_ref: str) -> dict | None:
    """Capture the application version from the Project manifest in this snapshot."""
    return _project_application((root / _PROJECT_MANIFEST).read_bytes(), project_ref)


def read_automation_application(root: Path, scenario_id: str, task_id: str) -> dict | None:
    with mutation_lock(snapshot_lock_path(root)):
        snapshot, metadata = _read_snapshot(root, scenario_id, task_id)
        return _saved_application(snapshot, metadata)


def _saved_application(snapshot: Path, metadata: dict) -> dict | None:
    if "application" in metadata:
        return metadata["application"]
    project_ref = str(metadata.get("project_ref") or "")
    expected = (metadata.get("file_digests") or {}).get(_PROJECT_MANIFEST)
    if not project_ref.startswith("project:") or not expected:
        return None
    content = (snapshot / _PROJECT_MANIFEST).read_bytes()
    if hashlib.sha256(content).hexdigest() != expected:
        raise ValueError("Automation snapshot Project manifest content changed")
    return _project_application(content, project_ref)


def read_automation_ui(root: Path, scenario_id: str, task_id: str | None, *, runtime_presentation: bool = False) -> dict:
    content, _ = _read_automation_ui(root, scenario_id, task_id, runtime_presentation=runtime_presentation)
    return content


def read_automation_preview(root: Path, scenario_id: str, task_id: str | None) -> tuple[dict, dict | None]:
    """Resolve the UI and its version together inside the snapshot read cut."""
    return _read_automation_ui(root, scenario_id, task_id, runtime_presentation=True, include_application=True)


def _read_automation_ui(
    root: Path, scenario_id: str, task_id: str | None, *,
    runtime_presentation: bool, include_application: bool = False,
) -> tuple[dict, dict | None]:
    with mutation_lock(snapshot_lock_path(root)):
        try:
            root, metadata = _read_snapshot(root, scenario_id, task_id)
            raw = (root / "webui.json").read_bytes()
            application = _saved_application(root, metadata) if include_application else None
            digests = metadata.get("file_digests")
            if isinstance(digests, dict) and digests.get("webui.json") != hashlib.sha256(raw).hexdigest():
                raise ValueError("Automation Preview snapshot content changed")
            content = json.loads(raw.decode("utf-8-sig"))
            if runtime_presentation and isinstance(digests, dict):
                dictionaries = {}
                for locale in ("en", "ru"):
                    relative = f"assets/i18n/{locale}.json"
                    if relative not in digests:
                        continue
                    path = root / relative
                    if path.is_symlink() or not path.resolve().is_relative_to(root.resolve()) or path.stat().st_size > 1024*1024:
                        raise ValueError("Automation Preview locale snapshot is unavailable")
                    locale_raw = path.read_bytes()
                    if hashlib.sha256(locale_raw).hexdigest() != digests[relative]:
                        raise ValueError("Automation Preview locale snapshot content changed")
                    dictionary = json.loads(locale_raw.decode("utf-8-sig"))
                    if not isinstance(dictionary, dict) or any(not isinstance(value, str) for value in dictionary.values()):
                        raise ValueError("Automation Preview locale snapshot is invalid")
                    dictionaries[locale] = dictionary
                if dictionaries:
                    from .semantic_locale_projection import apply_display_localizations
                    apply_display_localizations(content, dictionaries)
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValueError("Automation Preview snapshot is unavailable; no DEV fallback is allowed") from exc
        if (not isinstance(content, dict) or not isinstance(content.get("ui"), dict)
                or not isinstance(content["ui"].get("application"), dict)):
            raise ValueError("Automation Preview snapshot has no application UI")
        return content, application
