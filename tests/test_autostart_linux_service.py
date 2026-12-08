from __future__ import annotations

from pathlib import Path

from adaos.services import autostart


class _FakePaths:
    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir

    def base_dir(self) -> Path:
        return self._base_dir


class _FakeCtx:
    def __init__(self, base_dir: Path) -> None:
        self.paths = _FakePaths(base_dir)


def test_linux_autostart_service_restarts_after_clean_exit(monkeypatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    ctx = _FakeCtx(tmp_path / "base")
    spec = autostart.AutostartSpec(
        name="adaos",
        argv=("python", "-m", "adaos.apps.autostart_runner", "--host", "127.0.0.1", "--port", "8777"),
        env={"ADAOS_BASE_DIR": str((tmp_path / "base").resolve())},
    )

    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: False)
    monkeypatch.setattr(autostart, "_home", lambda: home)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: None)
    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda ctx, token=None: None)

    autostart.enable(ctx, spec)

    service_path = home / ".config" / "systemd" / "user" / "adaos.service"
    text = service_path.read_text(encoding="utf-8")
    assert "Restart=always" in text
    assert "StartLimitIntervalSec=300" in text
    assert "StartLimitBurst=10" in text
    assert "MemoryMax=" not in text
    assert "Nice=0" in text
    assert "IOSchedulingClass=best-effort" in text
    assert "IOSchedulingPriority=4" in text


def test_linux_system_service_sets_memory_limits(tmp_path: Path) -> None:
    service_path = tmp_path / "adaos.service"
    wrapper = tmp_path / "adaos-autostart.sh"
    wrapper.write_text("#!/bin/sh\n", encoding="utf-8")

    autostart._linux_write_service_file(service_path, wrapper=wrapper, scope="system")

    text = service_path.read_text(encoding="utf-8")
    assert "LimitNOFILE=524288" in text
    assert "MemoryHigh=2200M" in text
    assert "MemoryMax=3000M" in text
    assert "MemorySwapMax=1024M" in text
    assert "OOMPolicy=stop" in text
    assert "KillMode=process" in text
    assert "StartLimitIntervalSec=300" in text
    assert "StartLimitBurst=10" in text
    assert "WantedBy=multi-user.target" in text


def test_linux_handoff_unit_migration_adds_process_kill_mode(monkeypatch, tmp_path: Path) -> None:
    service_path = tmp_path / "adaos.service"
    service_path.write_text(
        "[Unit]\nDescription=AdaOS\n[Service]\nType=simple\nExecStart=/tmp/adaos-autostart.sh\n",
        encoding="utf-8",
    )
    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: True)
    monkeypatch.setattr(autostart, "_linux_has_systemd_pid1", lambda: True)
    monkeypatch.setattr(autostart, "_linux_service_path_system", lambda: service_path)
    monkeypatch.setattr(autostart, "_run", lambda command: calls.append(command) or _Result())

    result = autostart.ensure_linux_process_handoff_unit()

    assert result["ok"] is True
    assert result["changed"] is True
    assert "KillMode=process" in service_path.read_text(encoding="utf-8")
    assert "Nice=0" in service_path.read_text(encoding="utf-8")
    assert calls == [["systemctl", "daemon-reload"]]
    assert autostart.ensure_linux_process_handoff_unit()["changed"] is False
    assert calls == [["systemctl", "daemon-reload"]]


def test_default_spec_exports_shared_dotenv(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ADAOS_SHARED_DOTENV_PATH", raising=False)
    repo_root = tmp_path / "repo"
    package_dir = repo_root / "src" / "adaos"
    package_dir.mkdir(parents=True)
    dotenv_path = repo_root / ".env"
    dotenv_path.write_text("NATS_URL=test\n", encoding="utf-8")

    class _Paths(_FakePaths):
        def package_path(self) -> Path:
            return package_dir

        def repo_root(self) -> Path:
            return repo_root

    class _CtxWithPackage(_FakeCtx):
        def __init__(self, base_dir: Path) -> None:
            self.paths = _Paths(base_dir)
            self.settings = type("Settings", (), {"profile": "default"})()

    spec = autostart.default_spec(_CtxWithPackage(tmp_path / "base"))
    assert spec.env["ADAOS_SHARED_DOTENV_PATH"] == str(dotenv_path.resolve())
    assert spec.env["ADAOS_ROOT_REPO_ROOT"] == str(repo_root.resolve())


def test_linux_wrapper_sources_shared_dotenv(tmp_path: Path) -> None:
    wrapper = tmp_path / "adaos-autostart.sh"
    dotenv = tmp_path / ".env"
    autostart._write_wrapper_sh(
        wrapper,
        argv=("python", "-m", "adaos.apps.supervisor"),
        env={"ADAOS_SHARED_DOTENV_PATH": str(dotenv)},
    )

    text = wrapper.read_text(encoding="utf-8")
    assert "ADAOS_SHARED_DOTENV_PATH" in text
    assert '. "${ADAOS_SHARED_DOTENV_PATH}"' in text
    assert "set -a" in text
    assert "ulimit -H -n" in text
    assert 'ulimit -n "${max_nofile}"' in text


def test_bootstrap_core_slot_uses_explicit_revision(monkeypatch, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    package_dir = repo_root / "src" / "adaos"
    package_dir.mkdir(parents=True)
    base_dir = tmp_path / "base"

    class _Paths(_FakePaths):
        def package_path(self) -> Path:
            return package_dir

        def repo_root(self) -> Path:
            return repo_root

    class _CtxWithPackage(_FakeCtx):
        def __init__(self, base_dir: Path) -> None:
            self.paths = _Paths(base_dir)
            self.settings = type("Settings", (), {"profile": "default"})()

    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.setenv("ADAOS_REV", "rev2026")
    monkeypatch.setattr(autostart, "active_slot", lambda: None)
    monkeypatch.setattr(autostart, "read_slot_manifest", lambda slot: None)
    monkeypatch.setattr(autostart, "activate_slot", lambda slot: None)
    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _Result()

    monkeypatch.setattr(autostart, "subprocess", type("Subprocess", (), {"run": staticmethod(_fake_run)})())

    autostart._bootstrap_core_slot(_CtxWithPackage(base_dir))

    joined = " ".join(calls[0])
    assert "--target-rev rev2026" in joined


def test_bootstrap_core_slot_disables_remote_repo_for_archive_install(monkeypatch, tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    package_dir = repo_root / "src" / "adaos"
    package_dir.mkdir(parents=True)
    base_dir = tmp_path / "base"

    class _Paths(_FakePaths):
        def package_path(self) -> Path:
            return package_dir

        def repo_root(self) -> Path:
            return repo_root

    class _CtxWithPackage(_FakeCtx):
        def __init__(self, base_dir: Path) -> None:
            self.paths = _Paths(base_dir)
            self.settings = type("Settings", (), {"profile": "default"})()

    calls: list[list[str]] = []

    class _Result:
        returncode = 0
        stdout = ""
        stderr = ""

    monkeypatch.delenv("ADAOS_REV", raising=False)
    monkeypatch.setattr(autostart, "active_slot", lambda: None)
    monkeypatch.setattr(autostart, "read_slot_manifest", lambda slot: None)
    monkeypatch.setattr(autostart, "activate_slot", lambda slot: None)

    def _fake_run(cmd, **kwargs):
        calls.append(list(cmd))
        return _Result()

    monkeypatch.setattr(autostart, "subprocess", type("Subprocess", (), {"run": staticmethod(_fake_run)})())

    autostart._bootstrap_core_slot(_CtxWithPackage(base_dir))

    assert "--repo-url" in calls[0]
    idx = calls[0].index("--repo-url")
    assert calls[0][idx + 1] == ""
    assert "--source-mode" in calls[0]
    source_mode_idx = calls[0].index("--source-mode")
    assert calls[0][source_mode_idx + 1] == "local-copy"
