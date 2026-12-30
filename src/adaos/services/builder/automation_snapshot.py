"""Read the retained Automation UI with exact task identity, never DEV fallback."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

from packaging.version import Version

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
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
        return _saved_application(root, snapshot, metadata)


def _application_checkpoint_path(root: Path, metadata: dict) -> Path:
    task_id = str(metadata.get("task_id") or "")
    if not _TASK_ID.fullmatch(task_id):
        raise ValueError("Invalid Automation Application checkpoint task")
    return root.parent / "automation_application_checkpoints" / f"{task_id}.json"


def _application_checkpoint(root: Path, metadata: dict) -> dict:
    path = _application_checkpoint_path(root, metadata)
    if not path.is_file():
        return {}
    record = json.loads(path.read_bytes())
    if (not isinstance(record, dict) or record.get("task_id") != metadata.get("task_id")
            or record.get("project_ref") != metadata.get("project_ref")
            or record.get("file_digests") != metadata.get("file_digests")):
        raise ValueError("Application checkpoint does not match the retained Automation source")
    return record


def _accepted_application_path(root: Path) -> Path:
    return root.parent / "accepted_application.json"


def read_accepted_application(root: Path, scenario_id: str) -> dict:
    """Resolve the accepted task independently of the newest candidate snapshot."""
    with mutation_lock(snapshot_lock_path(root)):
        path = _accepted_application_path(root)
        if path.is_file():
            saved = json.loads(path.read_bytes())
            _, metadata = _read_snapshot(root, scenario_id, saved["task_id"])
            if _application_checkpoint(root, metadata) != saved:
                raise ValueError("The accepted Application pointer does not match its task checkpoint")
            return saved
        _, metadata = _read_snapshot(root, scenario_id, None)
        saved = _application_checkpoint(root, metadata)
        if saved:
            atomic_write_json(path, saved)
        return saved


def bind_application_checkpoint(root: Path, scenario_id: str, task_id: str, checkpoint: dict) -> dict:
    """Persist the accepted Project version alongside the exact validated UI."""
    project_ref = str(checkpoint.get("project_ref") or "")
    version = str(checkpoint.get("version") or "")
    if (checkpoint.get("schema") != "adaos.builder.project_composition_checkpoint.v1"
            or checkpoint.get("status") != "applied" or checkpoint.get("task_id") != task_id
            or not project_ref.startswith("project:") or not version or not checkpoint.get("manifest_digest")):
        raise ValueError("An applied Project checkpoint for this Automation task is required")
    with mutation_lock(snapshot_lock_path(root)):
        snapshot, metadata = _read_snapshot(root, scenario_id, task_id)
        application = _saved_application(root, snapshot, metadata) or {}
        if (metadata.get("project_ref") != project_ref
                or application.get("id") != project_ref.removeprefix("project:")
                or application.get("version") not in {version, checkpoint.get("previous_version")}):
            raise ValueError("Project checkpoint does not match the retained Automation source")
        accepted = {**application, "version": version}
        # Keep the frozen source readable by exact-digest continuations.
        record = {key: checkpoint[key] for key in ("project_ref", "task_id", "version", "manifest_digest")}
        record.update(application=accepted, file_digests=metadata.get("file_digests"))
        pointer = _accepted_application_path(root)
        current = json.loads(pointer.read_bytes()) if pointer.is_file() else {}
        if current.get("version") == version and current.get("task_id") != task_id:
            raise ValueError("Another Automation task already owns this Application version")
        if _application_checkpoint(root, metadata) != record:
            atomic_write_json(_application_checkpoint_path(root, metadata), record)
        if not current or Version(version) >= Version(current["version"]):
            atomic_write_json(pointer, record)
        return accepted


def _saved_application(root: Path, snapshot: Path, metadata: dict) -> dict | None:
    checkpoint = _application_checkpoint(root, metadata)
    if checkpoint:
        return checkpoint["application"]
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
            snapshot, metadata = _read_snapshot(root, scenario_id, task_id)
            raw = (snapshot / "webui.json").read_bytes()
            application = _saved_application(root, snapshot, metadata) if include_application else None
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
                    path = snapshot / relative
                    if path.is_symlink() or not path.resolve().is_relative_to(snapshot.resolve()) or path.stat().st_size > 1024*1024:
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
