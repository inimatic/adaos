from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos import build_info


def _clear_build_env(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_BUILD_SOURCE_BRANCH", raising=False)
    monkeypatch.delenv("ADAOS_BASE_VERSION", raising=False)
    monkeypatch.delenv("ADAOS_BUILD_VERSION", raising=False)
    monkeypatch.delenv("ADAOS_BUILD_DATE", raising=False)
    monkeypatch.delenv("ADAOS_GIT_COMMIT", raising=False)
    monkeypatch.delenv("ADAOS_ACTIVE_CORE_SLOT_DIR", raising=False)
    monkeypatch.delenv("ADAOS_SLOT_REPO_ROOT", raising=False)
    monkeypatch.delenv("ADAOS_BASE_DIR", raising=False)
    monkeypatch.delenv("ADAOS_ACTIVE_CORE_SLOT", raising=False)


def test_runtime_source_uses_boot_identity_and_ignores_unbound_slot_history(monkeypatch):
    _clear_build_env(monkeypatch)
    identity = build_info.BuildInfo('0.1.1208', '2026-11-18', 'a' * 40, 'dev2027', True)
    monkeypatch.setattr(build_info, 'BUILD_INFO', identity)
    monkeypatch.setattr(build_info, '_active_slot_manifest', lambda: None)
    result = build_info.runtime_source_identity()
    assert result == {'branch': 'dev2027', 'commit': 'a' * 40, 'version': '0.1.1208',
                      'source_dirty': True, 'package_digest': None, 'slot': None, 'mode': 'checkout'}


def test_source_branch_is_provenance_and_does_not_inherit_delivery_selection(monkeypatch):
    _clear_build_env(monkeypatch)
    monkeypatch.setenv('SRC_BRANCH', 'main')
    monkeypatch.setattr(build_info, '_active_slot_manifest', lambda: None)
    monkeypatch.setattr(build_info, '_git', lambda *args: 'dev2027' if args[0] == 'symbolic-ref' else '')
    assert build_info._compute_source_branch() == 'dev2027'


def test_base_version_reads_pyproject(monkeypatch, tmp_path: Path) -> None:
    _clear_build_env(monkeypatch)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "adaos"\nversion = "2.3.4"\n',
        encoding="utf-8",
    )

    assert build_info.base_version(tmp_path) == "2.3.4"


def test_base_version_checkout_wins_over_inherited_env(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADAOS_BASE_VERSION", "9.8.7")
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "adaos"\nversion = "2.3.4"\n',
        encoding="utf-8",
    )

    assert build_info.base_version(tmp_path) == "2.3.4"


def test_base_version_env_override_is_used_for_packaged_layout(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADAOS_BASE_VERSION", "9.8.7")

    assert build_info.base_version(tmp_path) == "9.8.7"


def test_compute_version_uses_pyproject_base(monkeypatch, tmp_path: Path) -> None:
    _clear_build_env(monkeypatch)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nname = "adaos"\nversion = "2.3.4"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(build_info, "_repo_root", lambda: tmp_path)
    monkeypatch.setattr(
        build_info,
        "_git",
        lambda *args: {"rev-list": "42", "rev-parse": "abc1234"}.get(args[0]),
    )

    assert build_info._compute_version() == "2.3.4+42.abc1234"


def test_build_info_uses_active_slot_manifest_without_parent_git_discovery(monkeypatch, tmp_path: Path) -> None:
    _clear_build_env(monkeypatch)
    slot_dir = tmp_path / "state" / "core_slots" / "slots" / "B"
    slot_dir.mkdir(parents=True)
    (slot_dir / "manifest.json").write_text(
        (
            '{"base_version":"0.1.391",'
            '"build_version":"0.1.391+1.6076dcd",'
            '"build_date":"2026-06-23T14:05:15+00:00",'
            '"git_commit":"6076dcd123456789"}'
        ),
        encoding="utf-8",
    )
    package_root = tmp_path / "venv" / "lib" / "python3.11" / "site-packages"
    package_root.mkdir(parents=True)
    monkeypatch.setenv("ADAOS_ACTIVE_CORE_SLOT_DIR", str(slot_dir))
    monkeypatch.setattr(build_info, "_repo_root", lambda: package_root)
    monkeypatch.setattr(
        build_info,
        "_git",
        lambda *args: (_ for _ in ()).throw(AssertionError("slot identity must not probe parent Git")),
    )
    monkeypatch.setattr(build_info, "_installed_distribution_version", lambda: None)

    assert build_info.base_version() == "0.1.391"
    assert build_info._compute_version() == "0.1.391+1.6076dcd"
    assert build_info._compute_build_date() == "2026-06-23T14:05:15+00:00"
    assert build_info._compute_git_commit() == "6076dcd123456789"


def test_unslotted_installed_build_never_discovers_ancestor_checkout(monkeypatch, tmp_path: Path) -> None:
    _clear_build_env(monkeypatch)
    (tmp_path / ".git").mkdir()
    installed = tmp_path / ".venv" / "Lib" / "site-packages"
    installed.mkdir(parents=True)
    monkeypatch.setattr(build_info, "_repo_root", lambda: installed)
    monkeypatch.setattr(build_info, "_installed_distribution_version", lambda: "2.5.0")
    probes = []

    def run(command, **_kwargs):
        probes.append(command)
        return SimpleNamespace(stdout="ancestor")

    monkeypatch.setattr(build_info.subprocess, "run", run)
    observed = build_info._load_build_info()
    assert probes == []
    assert observed.version == "2.5.0"
    assert (observed.git_commit, observed.source_branch, observed.source_dirty) == ("", "", None)


@pytest.mark.parametrize("worktree", [False, True])
def test_build_info_git_probe_uses_the_source_root_marker(monkeypatch, tmp_path: Path, worktree: bool) -> None:
    marker = tmp_path / ".git"
    if worktree:
        marker.write_text("gitdir: ../main/.git/worktrees/checkout\n", encoding="utf-8")
    else:
        marker.mkdir()
    monkeypatch.setattr(build_info, "_repo_root", lambda: tmp_path)
    probes = []

    def run(command, *, cwd, **_kwargs):
        probes.append((command, cwd))
        return SimpleNamespace(stdout="abc123\n")

    monkeypatch.setattr(build_info.subprocess, "run", run)
    assert build_info._git("rev-parse", "HEAD") == "abc123"
    assert probes == [(("git", "rev-parse", "HEAD"), tmp_path)]


def test_compute_git_commit_prefers_explicit_identity(monkeypatch) -> None:
    _clear_build_env(monkeypatch)
    monkeypatch.setenv("ADAOS_GIT_COMMIT", "abcdef123456")
    monkeypatch.setattr(build_info, "_git", lambda *args: "ignored")

    assert build_info._compute_git_commit() == "abcdef123456"


def test_runtime_source_reports_only_the_consumed_slot_package_digest(monkeypatch):
    monkeypatch.setattr(build_info, 'BUILD_INFO', build_info.BuildInfo('1.0.0', 'date', 'a' * 40, 'main'))
    manifest = {'git_commit': 'a' * 40, 'source_kind': 'source_archive',
        'source_archive_sha256': 'b' * 64,
        'source_checkout': {'attempts': [{'source': 'source_archive', 'state': 'succeeded', 'archive_sha256': 'b' * 64}]}}
    monkeypatch.setattr(build_info, '_active_slot_manifest', lambda: manifest)
    assert build_info.runtime_source_identity()['package_digest'] == 'sha256:' + 'b' * 64
    manifest['source_archive_sha256'] = 'c' * 64
    assert build_info.runtime_source_identity()['package_digest'] is None
    manifest['source_checkout'] = None
    assert build_info.runtime_source_identity()['package_digest'] is None
    manifest['source_kind'] = 'local_source_tree'
    assert build_info.runtime_source_identity()['package_digest'] is None
