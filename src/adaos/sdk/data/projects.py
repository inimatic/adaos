"""Export and restore application projects through the current skill's owned storage."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory

import yaml

from adaos.sdk import access
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.data import blob, skill_env
from adaos.sdk.navigation import runtime_scope
from adaos.services.application_project_archive import (
    ARCHIVE_MEDIA_TYPE,
    ARCHIVE_SUFFIX,
    MAX_ARCHIVE_BYTES,
    PreparedProject,
    ProjectArchiveAdapter,
    ProjectArchiveError,
    ProjectImport,
    ProjectSnapshot,
    declared_project_archives,
    prepare_project_archive,
    write_project_archive,
)
from adaos.services.policy.skill_capabilities import require_skill_capability
from adaos.services.storage.upload_context import StagedToolUpload


EXPORT_STORE = "project-exports"
IMPORT_STORE = "project-imports"


def _declare(adapter: ProjectArchiveAdapter | None = None) -> None:
    ctx = require_ctx("sdk.data.projects")
    admitted = require_skill_capability(ctx, "storage.blob")
    manifest = yaml.safe_load(Path(admitted.manifest_path).read_text(encoding="utf-8"))
    declarations = declared_project_archives(manifest)
    if not declarations:
        raise ProjectArchiveError("The skill has no declared project archive types")
    if adapter is not None and declarations.get(adapter.project_type) != (adapter.data_version, adapter.readable_versions):
        raise ProjectArchiveError("The project archive adapter does not match the admitted skill declaration")


def _staging() -> Path:
    root = skill_env.skill_data_root_path().resolve() / "attachment_ingress"
    if root.resolve() != root:
        raise ProjectArchiveError("Project archive staging must be in the current skill data root")
    root.mkdir(parents=True, exist_ok=True)
    return root


def _drive_path(selection: str, mode: str) -> Path:
    from adaos.services.drive_project_picker import DriveProjectPicker
    from adaos.services.workspaces.index import observe_workspace_manifest

    user = access.current_user()
    invocation = access.invocation() or {}
    webspace_id = str(invocation.get("webspace_id") or "")
    manifest = observe_workspace_manifest(webspace_id) if webspace_id else None
    if not user or not manifest or not manifest.current_scenario_overlay:
        raise ProjectArchiveError("Select the Drive location from the current desktop")
    return DriveProjectPicker.from_context().resolve(
        selection, mode=mode, user=user["id"], webspace_id=webspace_id,
        scenario_id=manifest.current_scenario_overlay, selection_revision=manifest.selection_revision,
    )


def export_project(adapter: ProjectArchiveAdapter, project_id: str, *, drive_selection: str | None = None) -> dict:
    """Export one revision as a private .adaosproj attachment in the current edition.

    Requires workspace.write and the skill's storage.blob capability. The adapter
    captures a consistent project and its immutable owned attachments. Call from a
    synchronous tool or off the asyncio loop. The receipt contains snapshot_id and
    an owned blob digest suitable for a separately admitted read tool.
    """
    access.require("workspace.write")
    _declare(adapter)
    destination = _drive_path(drive_selection, "export") if drive_selection else None
    snapshot = adapter.capture(project_id)
    if snapshot.project_id != project_id:
        raise ProjectArchiveError("Capture returned a different project")
    subnet_id = runtime_scope()["subnet_id"]
    subnet_ref = f"subnet:{subnet_id.removeprefix('subnet:')}" if subnet_id else None
    with NamedTemporaryFile(dir=destination or _staging(), suffix=".partial", delete=False) as output:
        path = Path(output.name).resolve()
        try:
            snapshot_id = write_project_archive(
                output, snapshot, project_type=adapter.project_type, data_version=adapter.data_version, source_subnet_ref=subnet_ref,
            )
            output.close()
            size = path.stat().st_size
            if size > MAX_ARCHIVE_BYTES:
                raise ProjectArchiveError("Project exceeds the maximum transferable archive size")
            with path.open("rb") as stream:
                digest = "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()
            access._recheck_current("workspace.write")
            filename = snapshot.project_id + ARCHIVE_SUFFIX
            if destination is not None:
                # The completed archive is linked into place on the Drive volume.
                # A failed write never replaces a previously exported archive.
                if _drive_path(drive_selection, "export") != destination:
                    raise ProjectArchiveError("The chosen Drive folder has changed")
                filename = f"{snapshot.project_id}-{snapshot_id.removeprefix('sha256:')[:12]}{ARCHIVE_SUFFIX}"
                target = destination / filename
                try:
                    os.link(path, target)
                except FileExistsError:
                    with target.open("rb") as stream:
                        if digest != "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest():
                            raise ProjectArchiveError("An archive with the same name already exists")
                return {"filename": filename, "snapshot_id": snapshot_id, "digest": digest,
                        "size_bytes": size, "destination": "adaos_drive"}
            staged = StagedToolUpload(path=path, size_bytes=size, digest=digest)
            receipt = blob.store(EXPORT_STORE)._put_staged_upload(filename, staged, media_type=ARCHIVE_MEDIA_TYPE)
            return {**receipt, "filename": filename, "snapshot_id": snapshot_id}
        finally:
            output.close()
            path.unlink(missing_ok=True)


def export_file(adapter: ProjectArchiveAdapter, project_id: str, destination: Path) -> str:
    """Write a .adaosproj file from an operating-system owner's local adapter.

    The local command owns its explicit data and output paths. Tool handlers use
    export_project so Core can enforce caller permissions and issue an attachment
    receipt. Existing files are preserved.
    """
    if destination.suffix.lower() != ARCHIVE_SUFFIX:
        raise ProjectArchiveError("Use a .adaosproj output filename")
    snapshot = adapter.capture(project_id)
    if snapshot.project_id != project_id:
        raise ProjectArchiveError("Capture returned a different project")
    output = destination.open("xb")
    try:
        with output:
            return write_project_archive(output, snapshot, project_type=adapter.project_type, data_version=adapter.data_version)
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def stage_import(filename: str) -> dict:
    """Accept the verified .adaosproj binary attachment into owned import staging.

    Use a declared binary upload tool. Its filename comes from that invocation;
    bytes come from the existing one-use Core upload context. This only stages the
    file. The application's import tool applies it using the returned digest.
    """
    access.require("workspace.write")
    _declare()
    if not filename.lower().endswith(ARCHIVE_SUFFIX):
        raise ProjectArchiveError("Choose an AdaOS project archive (.adaosproj)")
    return blob.put_upload(IMPORT_STORE)


def read_attachment(ref: str, *, uploaded: bool = False) -> dict:
    """Admit an owned archive digest for the authenticated attachment route."""
    access.require("workspace.read")
    _declare()
    blob.store(IMPORT_STORE if uploaded else EXPORT_STORE).materialize_digest(ref)
    return {"ok": True, "ref": ref}


def import_project(adapter: ProjectArchiveAdapter, ref: str | None = None, *,
                   drive_selection: str | None = None) -> ProjectImport:
    """Validate the attached archive and restore it transactionally as a copy.

    Requires workspace.write and storage.blob. Core verifies the full inventory
    before the adapter starts writing. Persist the destination project ID and
    snapshot_id together in the domain transaction, including on an automatic retry.
    Archive provenance does not grant access or set the destination owner.
    """
    access.require("workspace.write")
    _declare(adapter)
    if bool(ref) == bool(drive_selection):
        raise ProjectArchiveError("Select exactly one project archive")
    source = (_drive_path(drive_selection, "import") if drive_selection
              else blob.store(IMPORT_STORE).materialize_digest(ref))
    with TemporaryDirectory(dir=_staging(), prefix="project-import-") as temporary:
        with prepare_project_archive(
            source, Path(temporary), project_type=adapter.project_type, readable_versions=adapter.readable_versions,
        ) as project:
            access._recheck_current("workspace.write")
            return adapter.restore(project)


__all__ = [
    "ARCHIVE_MEDIA_TYPE",
    "ARCHIVE_SUFFIX",
    "EXPORT_STORE",
    "IMPORT_STORE",
    "MAX_ARCHIVE_BYTES",
    "PreparedProject",
    "ProjectArchiveAdapter",
    "ProjectArchiveError",
    "ProjectImport",
    "ProjectSnapshot",
    "export_file",
    "export_project",
    "import_project",
    "read_attachment",
    "stage_import",
]
