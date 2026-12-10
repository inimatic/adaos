import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from adaos.services.artifact_pipeline import storage
from adaos.services.skill.runtime_env import SkillRuntimeEnvironment


def test_metadata_write_retries_only_the_filesystem_switch(tmp_path, monkeypatch):
    path = tmp_path / 'meta.json'
    path.write_text('{"version":"old"}', encoding='utf8')
    original = storage._replace_once
    attempts = []
    def sharing_then_replace(source, target):
        attempts.append(source)
        if len(attempts) == 1:
            raise PermissionError('Windows sharing conflict')
        original(source, target)
    monkeypatch.setattr(storage, '_replace_once', sharing_then_replace)
    monkeypatch.setattr(storage.time, 'sleep', lambda _: None)
    SkillRuntimeEnvironment._write_metadata_path(path, {'version': 'new'})
    assert len(attempts) == 2 and attempts[0] == attempts[1]
    assert json.loads(path.read_text('utf8')) == {'version': 'new'}
    assert [item for item in tmp_path.iterdir() if item.is_file()] == [path]


def test_concurrent_metadata_writers_never_share_temporary_files(tmp_path):
    path = tmp_path / 'meta.json'
    payloads = [{'writer': n, 'version': str(n), 'history': [n] * 100} for n in range(32)]
    with ThreadPoolExecutor(max_workers=8) as executor:
        list(executor.map(lambda payload: SkillRuntimeEnvironment._write_metadata_path(path, payload), payloads))
    assert json.loads(path.read_text('utf8')) in payloads
    assert [item for item in tmp_path.iterdir() if item.is_file()] == [path]


def test_current_marker_reads_preserve_legacy_fallback_and_do_not_scan_history(tmp_path, monkeypatch):
    environment = SkillRuntimeEnvironment(skills_root=tmp_path, skill_name="skill")
    environment.ensure_base()
    path = environment.metadata_path("1.2.3")
    environment._write_metadata_path(path, {"version": "1.2.3"})
    assert environment.resolve_active_version() == "1.2.3"
    assert environment.read_active_slot("1.2.3") == "A"
    environment.active_version_marker().write_text("1.2.3", encoding="utf-8")
    environment.active_marker("1.2.3").write_text(" b ", encoding="utf-8")
    monkeypatch.setattr(SkillRuntimeEnvironment, "list_versions",
                        lambda *_: pytest.fail("present current marker scanned history"))
    assert environment.resolve_active_version() == "1.2.3"
    assert environment.read_active_slot("1.2.3") == "B"
    environment.active_marker("1.2.3").write_text("invalid", encoding="utf-8")
    assert environment.read_active_slot("1.2.3") == "A"
    environment.active_version_marker().write_text("", encoding="utf-8")
    assert environment.resolve_active_version() is None
