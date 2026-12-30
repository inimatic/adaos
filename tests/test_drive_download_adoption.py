import json
from types import SimpleNamespace

import pytest

from adaos.services import drive_download_adoption as adoption
from adaos.services import drive_public_links as drive


@pytest.fixture
def history(tmp_path, monkeypatch):
    runtime = tmp_path / "workspace/skills/.runtime/web_desktop_runtime_skill/v0.1/data"
    source = runtime / "files/public_downloads"
    target = tmp_path / "drive/public_downloads"
    owner = SimpleNamespace(paths=SimpleNamespace(base_dir=lambda: tmp_path))
    lifecycle = SimpleNamespace(application_id="web_desktop", private=tmp_path,
        recovery=tmp_path / "recovery/applications/desktop/trial",
        components=[SimpleNamespace(component_ref="skill:web_desktop_runtime_skill", stable_root=runtime)])
    monkeypatch.setenv("ADAOS_DRIVE_PUBLIC_DOWNLOAD_DIR", str(source))
    record = {"public_token": drive.issue_public_token(), "filename": "sample"}
    original = drive.record_hub_public_download_event(record, status="completed", bytes_sent=12, ctx=owner)
    monkeypatch.setenv("ADAOS_DRIVE_PUBLIC_DOWNLOAD_DIR", str(target))
    other = drive.record_hub_public_download_event({"public_token": drive.issue_public_token()},
        status="completed", bytes_sent=8, ctx=owner)
    return owner, lifecycle, source, target, record, original, other


def test_adoption_resumes_after_partial_commit_and_preserves_a_new_download(history, monkeypatch):
    owner, lifecycle, source, target, record, original, other = history
    before = {p.name: p.read_bytes() for p in source.iterdir()}
    real_write = adoption.atomic_write_bytes

    def interrupt(path, data):
        if path == target / "events.jsonl":
            raise OSError("interrupted")
        real_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(adoption, "atomic_write_bytes", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            adoption.adopt_desktop_downloads(owner, lifecycle)
    assert before == {p.name: p.read_bytes() for p in source.iterdir()}
    later = drive.record_hub_public_download_event(record, status="completed", bytes_sent=9, ctx=owner)
    for _ in range(2):
        assert adoption.adopt_desktop_downloads(owner, lifecycle)["ok"]
    result = drive.list_hub_public_download_events(ctx=owner)
    assert {event["id"] for event in result["events"]} == {original["id"], other["id"], later["id"]}
    assert result["summary"]["completed_total"] == 3
    assert result["summary"]["bytes_completed"] == 29
    assert not source.exists()
    assert all((lifecycle.recovery / "drive-public-downloads" / name).read_bytes() == body for name, body in before.items())


def test_drive_adoption_switches_to_node_owner_before_retiring_the_legacy_copy(tmp_path, monkeypatch):
    owner = SimpleNamespace(paths=SimpleNamespace(base_dir=lambda: tmp_path))
    source = drive._legacy_download_skill_root(owner)
    record = {"public_token": drive.issue_public_token(), "filename": "sample"}
    with monkeypatch.context() as patch:
        patch.setenv("ADAOS_DRIVE_PUBLIC_DOWNLOAD_DIR", str(source))
        original = drive.record_hub_public_download_event(record, status="completed", bytes_sent=12, ctx=owner)
    lifecycle = SimpleNamespace(
        application_id="adaos_drive",
        private=tmp_path,
        recovery=tmp_path / "recovery/applications/drive/trial",
        components=[SimpleNamespace(
            component_ref="skill:adaos_drive", stable_root=source.parent.parent, beta_source_root=None,
        )],
    )
    expected = {path.name: path.read_bytes() for path in source.iterdir()}
    assert drive.list_hub_public_download_events(ctx=owner)["events"] == [original]
    real_write = adoption.atomic_write_json

    def interrupt_after_owner_change(path, data):
        real_write(path, data)
        if path == drive._node_download_owner_record(owner):
            raise OSError("interrupted after committing the node owner")

    with monkeypatch.context() as patch:
        patch.setattr(adoption, "atomic_write_json", interrupt_after_owner_change)
        with pytest.raises(OSError, match="committing the node owner"):
            adoption.adopt_application_downloads(owner, lifecycle)
    assert {path.name: path.read_bytes() for path in source.iterdir()} == expected

    subsequent = drive.record_hub_public_download_event(record, status="completed", bytes_sent=8, ctx=owner)
    for _ in range(2):
        assert adoption.adopt_application_downloads(owner, lifecycle)["ok"]
    result = drive.list_hub_public_download_events(ctx=owner)
    assert {event["id"] for event in result["events"]} == {original["id"], subsequent["id"]}
    assert result["summary"]["bytes_completed"] == 20
    assert not source.exists()
    recovery = lifecycle.recovery / "drive-node-downloads-stable"
    assert all((recovery / name).read_bytes() == body for name, body in expected.items())


@pytest.mark.parametrize("conflict", ["event", "summary", "unknown_file", "different_application"])
def test_adoption_preserves_unrecognized_or_conflicting_data(history, conflict):
    owner, lifecycle, source, target, record, original, _ = history
    if conflict == "summary":
        drive.record_hub_public_download_event(record, status="started", ctx=owner)
    elif conflict == "event":
        with (target / "events.jsonl").open("a", encoding="utf-8") as stream:
            stream.write(json.dumps({**original, "epoch": 1}) + "\n")
    elif conflict == "unknown_file":
        (source / "notes.txt").write_text("keep", encoding="utf-8")
    else:
        lifecycle.application_id = "another-app"
    before_source = {p.name: p.read_bytes() for p in source.iterdir()}
    before_target = {p.name: p.read_bytes() for p in target.iterdir()}
    if conflict == "different_application":
        adoption.adopt_desktop_downloads(owner, lifecycle)
    else:
        with pytest.raises(ValueError, match="Conflicting|Overlapping|Unexpected"):
            adoption.adopt_desktop_downloads(owner, lifecycle)
    assert before_source == {p.name: p.read_bytes() for p in source.iterdir()}
    assert before_target == {p.name: p.read_bytes() for p in target.iterdir()}
