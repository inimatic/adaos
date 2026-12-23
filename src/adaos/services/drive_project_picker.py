"""Use AdaOS Drive's connected local folders to select a project archive or destination."""

from __future__ import annotations

import os
import re
import secrets
import time
from pathlib import Path, PurePosixPath
from typing import Any

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock, read_atomic_json
from adaos.services.application_project_archive import ARCHIVE_SUFFIX


class DriveProjectPickerError(ValueError):
    """The selected source, file, or desktop is no longer available."""


class DriveProjectPicker:
    def __init__(self, state_dir: Path, drive_environment: Path):
        self.store = state_dir / "drive_project_picker" / "selections.json"
        self.drive_environment = drive_environment

    @classmethod
    def from_context(cls):
        from adaos.sdk.data.skill_env import _runtime_env_path_from_root
        from adaos.services.agent_context import get_ctx

        paths = get_ctx().paths
        return cls(paths.state_dir(), _runtime_env_path_from_root(paths.skills_dir(), "adaos_drive"))

    def _sources(self) -> dict[str, dict[str, Any]]:
        if not self.drive_environment.is_file():
            return {}
        env = read_atomic_json(self.drive_environment)
        sources = env.get("adaos_drive.state.v1.sources") or []
        return {item["id"]: item for item in sources if isinstance(item, dict)
                and isinstance(item.get("id"), str) and isinstance(item.get("path"), str)}

    def _target(self, source_id: str, relative: str) -> Path:
        source = self._sources().get(source_id)
        if source is None:
            raise DriveProjectPickerError("The Drive source is no longer connected")
        requested = PurePosixPath(relative)
        if ("\\" in relative or ":" in relative or requested.is_absolute()
                or ".." in requested.parts):
            raise DriveProjectPickerError("Invalid Drive location")
        try:
            root = Path(source["path"]).resolve(strict=True)
            path = root.joinpath(*requested.parts).resolve(strict=True)
            if not root.is_dir() or not path.is_relative_to(root):
                raise DriveProjectPickerError("The location is outside the connected Drive source")
            return path
        except OSError as exc:
            raise DriveProjectPickerError("The Drive location is unavailable") from exc

    def browse(self, source_id: str | None, relative: str) -> dict[str, Any]:
        if not source_id:
            return {"sources": [{"id": key, "label": item.get("label") or key}
                                for key, item in self._sources().items()]}
        directory = self._target(source_id, relative)
        if not directory.is_dir():
            raise DriveProjectPickerError("Choose a Drive folder")
        entries = []
        with os.scandir(directory) as children:
            for entry in children:
                try:
                    folder = entry.is_dir(follow_symlinks=False)
                    if folder or (entry.name.lower().endswith(ARCHIVE_SUFFIX)
                                  and entry.is_file(follow_symlinks=False)):
                        entries.append({"name": entry.name, "folder": folder})
                except FileNotFoundError:
                    continue
        entries.sort(key=lambda item: (not item["folder"], item["name"].casefold()))
        return {"entries": entries[:1000], "truncated": len(entries) > 1000}

    def select(self, *, source_id: str, relative: str, mode: str, user: str,
               webspace_id: str, scenario_id: str, selection_revision: str | None) -> str:
        target = self._target(source_id, relative)
        if mode == "import":
            allowed = target.is_file() and target.suffix.lower() == ARCHIVE_SUFFIX
        else:
            allowed = mode == "export" and target.is_dir()
        if not allowed:
            raise DriveProjectPickerError("Select an archive for import or a folder for export")
        now = time.time()
        token = secrets.token_hex(24)
        with mutation_lock(self.store.with_suffix(".lock")):
            selections = read_atomic_json(self.store) if self.store.is_file() else {}
            active = {key: value for key, value in selections.items() if value.get("expires_at", 0) > now}
            if len(active) >= 256:
                raise DriveProjectPickerError("Too many active Drive selections")
            active[token] = {"mode": mode, "user": user, "webspace_id": webspace_id, "scenario_id": scenario_id,
                             "selection_revision": selection_revision,
                             "relative": relative, "source_id": source_id, "path": str(target),
                             "expires_at": now + 900}
            atomic_write_json(self.store, active)
        return "drive-selection:" + token

    def resolve(self, selection: str, *, mode: str, user: str, webspace_id: str,
                scenario_id: str, selection_revision: str | None) -> Path:
        match = re.fullmatch(r"drive-selection:([a-f0-9]{48})", selection)
        selections = read_atomic_json(self.store) if match and self.store.is_file() else {}
        record = selections.get(match[1]) if match else None
        if (not record or record["expires_at"] <= time.time()
                or (record["mode"], record["user"], record["webspace_id"], record["scenario_id"],
                    record["selection_revision"]) != (mode, user, webspace_id, scenario_id, selection_revision)):
            raise DriveProjectPickerError("Select the Drive location again")
        path = self._target(record["source_id"], record["relative"])
        if str(path) != record["path"]:
            raise DriveProjectPickerError("The Drive source has changed")
        return path
