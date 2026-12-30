import hashlib
import json

import pytest

from adaos.services.builder.automation_snapshot import read_automation_ui


@pytest.fixture
def snapshot(tmp_path):
    ui = {"ui": {"application": {"desktop": {"pageSchema": {"id": "example"}}}}}
    raw = json.dumps(ui).encode("utf-8")
    (tmp_path / "webui.json").write_bytes(raw)
    (tmp_path / "snapshot.json").write_text(json.dumps({"object_type": "scenario", "object_id": "example",
        "task_id": "task.current", "file_digests": {"webui.json": hashlib.sha256(raw).hexdigest()}}), encoding="utf-8")
    return tmp_path, ui


def test_exact_task_snapshot(snapshot):
    root, ui = snapshot
    assert read_automation_ui(root, "example", "task.current") == ui
    for scenario, task in [("another", "task.current"), ("example", "task.previous")]:
        with pytest.raises(ValueError, match="exact retained"):
            read_automation_ui(root, scenario, task)


def test_missing_snapshot_never_uses_live_source(snapshot):
    root, _ = snapshot
    (root / "snapshot.json").unlink()
    with pytest.raises(ValueError, match="requires the exact retained task revision"):
        read_automation_ui(root, "example", "task.current")


def test_changed_snapshot_never_receives_old_task_label(snapshot):
    root, _ = snapshot
    (root / "webui.json").write_text('{}', encoding="utf-8")
    with pytest.raises(ValueError, match="content changed"):
        read_automation_ui(root, "example", "task.current")


def test_runtime_locale_projection_is_exact_and_does_not_change_authored_snapshot(snapshot):
    root, ui = snapshot
    page=ui["ui"]["application"]["desktop"]["pageSchema"]
    page["title_i18n"]={"key":"page.title","fallback":"Original"}
    raw=json.dumps(ui).encode()
    (root/"webui.json").write_bytes(raw)
    relative="assets/i18n/ru.json"
    path=root/relative;path.parent.mkdir(parents=True)
    locale=json.dumps({"page.title":"Длинное название"}).encode()
    path.write_bytes(locale)
    meta=json.loads((root/"snapshot.json").read_text(encoding="utf-8"))
    meta["file_digests"]["webui.json"]=hashlib.sha256(raw).hexdigest()
    meta["file_digests"][relative]=hashlib.sha256(locale).hexdigest()
    (root/"snapshot.json").write_text(json.dumps(meta),encoding="utf-8")
    assert read_automation_ui(root,"example","task.current")==ui
    runtime=read_automation_ui(root,"example","task.current",runtime_presentation=True)
    assert runtime["ui"]["application"]["desktop"]["pageSchema"]["title_i18n"]["translations"]=={"ru":"Длинное название"}
    assert (root/"webui.json").read_bytes()==raw
    path.write_text('{"page.title":"wrong"}',encoding="utf-8")
    with pytest.raises(ValueError,match="locale snapshot content changed"):
        read_automation_ui(root,"example","task.current",runtime_presentation=True)
