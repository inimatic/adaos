from __future__ import annotations

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from adaos.sdk.data import blob, projects
from adaos.services.application_project_archive import (
    ProjectArchiveError,
    ProjectSnapshot,
    declared_project_archives,
    prepare_project_archive,
    write_project_archive,
)
from adaos.services.storage.upload_context import VerifiedToolUpload, verified_tool_upload


def store_archive(path, snapshot, *, data_version=1):
    with path.open("xb") as output:
        return write_project_archive(output, snapshot, project_type="meetings.event", data_version=data_version)


def test_project_archive_restores_verified_snapshot_and_has_repeatable_identity(tmp_path):
    recording = tmp_path / "audio.wav"
    recording.write_bytes(b"synthetic recording")
    snapshot = ProjectSnapshot("meeting-1", "3", {"title": "Review", "revision": 3}, {"audio": recording})
    package = tmp_path / "review.adaosproj"
    snapshot_id = store_archive(package, snapshot)
    copy = tmp_path / "review-copy.adaosproj"
    assert store_archive(copy, snapshot) == snapshot_id
    assert copy.read_bytes() == package.read_bytes()

    staging = tmp_path / "staging"
    staging.mkdir()
    with prepare_project_archive(package, staging, project_type="meetings.event", readable_versions=(1, 2)) as result:
        assert result.snapshot_id == snapshot_id
        assert result.snapshot.project_id == "meeting-1"
        assert result.snapshot.revision == "3"
        assert result.snapshot.data == snapshot.data
        assert result.snapshot.assets["audio"].read_bytes() == recording.read_bytes()


def test_project_archive_checks_edition_compatibility_and_data_integrity(tmp_path):
    snapshot = ProjectSnapshot("meeting-1", "1", {"title": "Review"}, {})
    package = tmp_path / "review.adaosproj"
    store_archive(package, snapshot, data_version=2)
    with pytest.raises(ProjectArchiveError, match="cannot read the project data format"):
        with prepare_project_archive(package, tmp_path, project_type="meetings.event", readable_versions=(1,)):
            pytest.fail("Version selection should happen before restore")

    damaged = tmp_path / "damaged.adaosproj"
    with ZipFile(package) as source, ZipFile(damaged, "w") as copy:
        copy.writestr("manifest.json", source.read("manifest.json"))
        data = source.read("project.json").replace(b"Review", b"Damage")
        copy.writestr("project.json", data)
        assert json.loads(data)["title"] == "Damage"
    with pytest.raises(ProjectArchiveError, match="data checksum mismatch"):
        with prepare_project_archive(damaged, tmp_path, project_type="meetings.event", readable_versions=(2,)):
            pytest.fail("Validation must precede application writes")


def test_builder_gets_public_project_archive_contract():
    from adaos.services.prompt_rules import select_prompt_rules
    from adaos.services.skill_factory_worker import _implementation_sdk_contract_bundle

    bundle = _implementation_sdk_contract_bundle()
    contract = bundle["manifest_contracts"]["application_project_archives"]
    assert contract["archive"]["extension"] == projects.ARCHIVE_SUFFIX
    assert declared_project_archives(contract["manifest"]) == {"example.project": (1, (1,))}
    methods = {item["name"] for item in bundle["contracts"]}
    assert {f"adaos.sdk.data.projects.{method}" for method in ("export_project", "stage_import", "import_project")} <= methods
    rules = select_prompt_rules(target_type="skill", evidence="Экспорт проекта в .adaosproj")
    assert "adaos.application.project_archives.v1" in {item["id"] for item in rules}


def test_sdk_moves_an_attachment_between_isolated_skill_datasets(_autocontext, monkeypatch):
    ctx = _autocontext
    alpha, beta = (Path(ctx.paths.skills_dir()) / name for name in ("archive_alpha", "archive_beta"))
    for source in (alpha, beta):
        source.mkdir(parents=True, exist_ok=True)
        (source / "skill.yaml").write_text(
            f"name: {source.name}\nversion: 0.1.0\ncapabilities: [storage.blob]\n"
            "project_archives:\n  schema: adaos.skill.project_archives.v1\n"
            "  types: [{project_type: meetings.event, data_version: 1, readable_versions: [1]}]\n",
            encoding="utf-8",
        )
    permissions = []
    monkeypatch.setattr(projects.access, "require", permissions.append)
    monkeypatch.setattr(projects.access, "_recheck_current", permissions.append)

    class Adapter:
        project_type = "meetings.event"
        data_version = 1
        readable_versions = (1,)

        def capture(self, project_id):
            return ProjectSnapshot(project_id, "1", {"title": "Alpha"}, {})

        def restore(self, project):
            assert project.snapshot.project_id == "alpha-project"
            assert project.snapshot.data == {"title": "Alpha"}
            return projects.ProjectImport("beta-project", True)

    assert ctx.skill_ctx.set(alpha.name, alpha)
    receipt = projects.export_project(Adapter(), "alpha-project")
    assert projects.read_attachment(receipt["digest"]) == {"ok": True, "ref": receipt["digest"]}
    archive = blob.store(projects.EXPORT_STORE).materialize_path(receipt)
    assert ctx.skill_ctx.set(beta.name, beta)
    with pytest.raises(FileNotFoundError):
        projects.read_attachment(receipt["digest"])
    upload = VerifiedToolUpload(receipt["filename"], "projectArchive", projects.ARCHIVE_MEDIA_TYPE, archive.read_bytes())
    with verified_tool_upload(upload):
        incoming = projects.stage_import(receipt["filename"])
    assert incoming["logical_name"] == projects.IMPORT_STORE
    assert projects.import_project(Adapter(), incoming["digest"]) == projects.ProjectImport("beta-project", True)
    assert {permission for permission in permissions} == {"workspace.read", "workspace.write"}


def test_sdk_saves_to_and_restores_from_the_selected_drive_folder(tmp_path, monkeypatch):
    destination = tmp_path / "drive"
    destination.mkdir()
    monkeypatch.setattr(projects.access, "require", lambda _: None)
    monkeypatch.setattr(projects.access, "_recheck_current", lambda _: None)
    monkeypatch.setattr(projects, "_declare", lambda _: None)
    monkeypatch.setattr(projects, "_staging", lambda: tmp_path)
    monkeypatch.setattr(projects, "runtime_scope", lambda: {"subnet_id": "test-subnet"})

    class Adapter:
        project_type = "meetings.event"
        data_version = 1
        readable_versions = (1,)

        def capture(self, project_id):
            return ProjectSnapshot(project_id, "1", {"title": "Review"}, {})

        def restore(self, project):
            assert project.snapshot.project_id == "meeting-1"
            assert project.snapshot.data == {"title": "Review"}
            return projects.ProjectImport("meeting-copy", True)

    monkeypatch.setattr(projects, "_drive_path", lambda selection, mode: destination)
    original = projects.export_project(Adapter(), "meeting-1", drive_selection="folder-selection")
    assert original == projects.export_project(Adapter(), "meeting-1", drive_selection="folder-selection")
    archive = destination / original["filename"]
    assert list(destination.iterdir()) == [archive]
    monkeypatch.setattr(projects, "_drive_path", lambda selection, mode: archive)
    assert projects.import_project(Adapter(), drive_selection="archive-selection") == projects.ProjectImport(
        "meeting-copy", True,
    )


def test_drive_picker_selection_authorizes_only_the_pinned_desktop(tmp_path):
    from adaos.services.drive_project_picker import DriveProjectPicker, DriveProjectPickerError

    drive = tmp_path / "drive"
    drive.mkdir()
    source = drive / "meeting.adaosproj"
    store_archive(source, ProjectSnapshot("meeting-1", "1", {"title": "Review"}, {}))
    (drive / "ordinary.txt").write_text("Unrelated file", encoding="utf-8")
    environment = tmp_path / "skill_env.json"
    environment.write_text(json.dumps({"adaos_drive.state.v1.sources": [
        {"id": "local", "label": "Drive folder", "path": str(drive)},
    ]}), encoding="utf-8")
    picker = DriveProjectPicker(tmp_path, environment)
    assert picker.browse(None, "") == {"sources": [{"id": "local", "label": "Drive folder"}]}
    assert picker.browse("local", "") == {
        "entries": [{"name": source.name, "folder": False}], "truncated": False,
    }
    scope = {"mode": "import", "user": "owner", "webspace_id": "desktop",
             "scenario_id": "meetings", "selection_revision": "alpha"}
    selection = picker.select(source_id="local", relative=source.name, **scope)
    assert picker.resolve(selection, **scope) == source.resolve()
    with pytest.raises(DriveProjectPickerError):
        picker.resolve(selection, **{**scope, "selection_revision": "beta"})
    with pytest.raises(DriveProjectPickerError):
        picker.select(source_id="local", relative="../skill_env.json", **scope)
    environment.write_text("{}", encoding="utf-8")
    with pytest.raises(DriveProjectPickerError):
        picker.resolve(selection, **scope)
