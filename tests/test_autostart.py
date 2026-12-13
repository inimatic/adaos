from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.apps.autostart_runner import _slot_launch_spec
from adaos.services.autostart import default_spec, disable, enable, status


@pytest.fixture(autouse=True)
def _local_cli_shim(monkeypatch, tmp_path: Path) -> None:
    from adaos.services import autostart

    monkeypatch.setattr(autostart, "_linux_cli_shim_path", lambda: tmp_path / "bin" / "adaos")


@pytest.mark.parametrize(
    "argv,managed,child,same_base,expected",
    [
        (["python.exe", "-m", "adaos.services.realtime_sidecar"], "1", "1", True, "realtime_sidecar"),
        (["adaosd.exe", "realtime-sidecar"], "1", "1", True, "realtime_sidecar"),
        (["python.exe", "-m", "adaos.services.realtime_sidecar"], "1", "1", False, None),
        (["python.exe", "-m", "adaos.services.realtime_sidecar"], "0", "1", True, None),
        (["adaosd.exe", "realtime-sidecar"], "1", "0", True, None),
        (["python.exe", "-c", "print('adaos.services.realtime_sidecar')"], "1", "1", True, None),
        (["unrelated.exe", "realtime-sidecar"], "1", "1", True, None),
    ],
)
def test_managed_orphan_sidecar_matches_only_its_installation(tmp_path, argv, managed, child, same_base, expected):
    from adaos.services import autostart

    base = tmp_path / "node"
    process = SimpleNamespace(
        cmdline=lambda: argv,
        environ=lambda: {
            "ADAOS_BASE_DIR": str(base if same_base else tmp_path / "another-node"),
            "ADAOS_AUTOSTART_MANAGED": managed,
            "ADAOS_REALTIME_CHILD": child,
        },
    )
    assert autostart._autostart_process_match_reason(process, base_dir=base, wrapper=base / "bin" / "adaos-autostart.ps1") == expected


class _FakePaths:
    def __init__(self, base_dir: Path) -> None:
        self._base_dir = base_dir

    def base_dir(self) -> Path:
        return self._base_dir


class _FakeSettings:
    profile = "default"


class _FakeCtx:
    def __init__(self, base_dir: Path) -> None:
        self.paths = _FakePaths(base_dir)
        self.settings = _FakeSettings()


def test_checkout_autostart_persists_realtime_implementation(monkeypatch, tmp_path):
    from adaos.apps.supervisor_runtime.source import CheckoutRuntimeSource
    from adaos.services import autostart

    checkout = CheckoutRuntimeSource(tmp_path / "repo", tmp_path / "python")
    dotenv = tmp_path / ".env"
    for key in ("ADAOS_REALTIME_IMPLEMENTATION", "ADAOS_REALTIME_GO_BINARY", "ADAOS_REALTIME_RTC_OWNER"):
        monkeypatch.delenv(key, raising=False)
    dotenv.write_text(
        "ADAOS_REALTIME_IMPLEMENTATION=go\nADAOS_REALTIME_GO_BINARY=qualified-adaosd\n"
        "ADAOS_REALTIME_RTC_OWNER=sidecar\nADAOS_SUPERVISOR_ENABLED=0\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(autostart, "_shared_dotenv_path", lambda ctx: dotenv)
    spec = autostart.default_spec(_FakeCtx(tmp_path / "base"), checkout=checkout)
    assert spec.env["ADAOS_SUPERVISOR_ENABLED"] == "1"
    assert spec.env["ADAOS_REALTIME_IMPLEMENTATION"] == "go"
    assert spec.env["ADAOS_REALTIME_GO_BINARY"] == "qualified-adaosd"
    assert spec.env["ADAOS_REALTIME_RTC_OWNER"] == "sidecar"
    assert "--checkout" in spec.argv
    wrapper = tmp_path / "autostart.ps1"
    autostart._write_wrapper_windows(wrapper, argv=spec.argv, env=spec.env)
    assert autostart._parse_wrapper_env(wrapper)["ADAOS_REALTIME_IMPLEMENTATION"] == "go"


def test_autostart_rejects_unretired_go_authority_before_service_work(monkeypatch, tmp_path):
    from adaos.services import autostart
    dotenv = tmp_path / ".env"
    dotenv.write_text("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES=desktop\n", encoding="utf-8")
    spec = autostart.AutostartSpec("adaos", ("python",), {
        "ADAOS_BASE_DIR": str(tmp_path / "base"), "ADAOS_REALTIME_IMPLEMENTATION": "python",
        "ADAOS_SHARED_DOTENV_PATH": str(dotenv),
    })
    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: pytest.fail("must not allocate a slot"))
    monkeypatch.setattr(autostart, "_run", lambda *args, **kwargs: pytest.fail("must not change service"))
    with pytest.raises(RuntimeError, match="Yjs shadow/authority"):
        autostart.enable(_FakeCtx(tmp_path), spec)


class _FakeProc:
    def __init__(
        self,
        pid: int,
        *,
        cmdline: list[str],
        env: dict[str, str] | None = None,
        parent: "_FakeProc | None" = None,
    ) -> None:
        self.pid = pid
        self._cmdline = cmdline
        self._env = env or {}
        self._parent = parent

    def cmdline(self) -> list[str]:
        return self._cmdline

    def environ(self) -> dict[str, str]:
        return self._env

    def parent(self) -> "_FakeProc | None":
        return self._parent


def test_default_autostart_spec_uses_runner(tmp_path: Path) -> None:
    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8779, token="t1")
    assert spec.argv[:3] == (spec.argv[0], "-m", "adaos.apps.supervisor")
    assert "--host" in spec.argv
    assert "--port" in spec.argv
    assert spec.env["ADAOS_BASE_DIR"] == str(tmp_path)
    assert spec.env["ADAOS_PROFILE"] == "default"
    assert spec.env["ADAOS_AUTOSTART_MANAGED"] == "1"
    assert spec.env["ADAOS_TOKEN"] == "t1"


def test_checkout_autostart_has_no_slot_bootstrap_or_fallback(monkeypatch, tmp_path):
    from adaos.services import autostart
    from adaos.apps.supervisor_runtime.source import CheckoutRuntimeSource

    root = tmp_path / "checkout"
    root.mkdir()
    source = CheckoutRuntimeSource(root, tmp_path / "selected-python")
    ctx = _FakeCtx(tmp_path / "node")
    monkeypatch.setattr(autostart, "_shared_dotenv_path", lambda _: None)
    spec = autostart.default_spec(ctx, checkout=source, token="fixture")
    assert spec.argv[-4:] == ("--checkout", str(root), "--checkout-python", str(source.python))
    assert spec.argv[0] == str(source.python)
    assert spec.env["ADAOS_SUPERVISOR_SOURCE_MODE"] == "checkout"
    assert spec.env["PYTHONPATH"] == str(root / "src")
    assert spec.env["ADAOS_DISABLE_ACTIVE_SLOT_ENV_APPLY"] == "1"
    assert spec.env["ADAOS_REALTIME_CODE_UPGRADE_POLICY"] == "maintenance"

    sh = tmp_path / "checkout-autostart.sh"
    autostart._write_wrapper_sh(sh, argv=spec.argv, env=spec.env)
    script = sh.read_text()
    assert "--checkout-python" in script
    assert "core_slots" not in script and "root_import_preflight_failed" not in script
    assert autostart._wrapper_control_plane_payload(sh, base_dir=tmp_path / "node")["supervisor_source_mode"] == "checkout"

    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(autostart, "_is_linux", lambda: False)
    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *_, **__: pytest.fail("checkout must not bootstrap a slot"))
    monkeypatch.setattr(autostart, "status", lambda _ctx: {"enabled": False, "listening": False})
    monkeypatch.setattr(CheckoutRuntimeSource, "resolve", classmethod(lambda cls, *args: source))
    preflights = []
    monkeypatch.setattr(CheckoutRuntimeSource, "preflight", lambda self, *, base_dir: preflights.append(base_dir))
    calls = []
    monkeypatch.setattr(autostart, "_run", lambda argv: calls.append(argv) or SimpleNamespace(returncode=0))
    result = autostart.enable(ctx, spec)
    wrapper = Path(result["wrapper"])
    text = wrapper.read_text()
    assert "--checkout" in text and "Set-Location -LiteralPath" in text and "while ($true)" in text
    assert preflights == [(tmp_path / "node").resolve()]
    assert len(calls) == 1 and "Register-ScheduledTask" in calls[0][-1]

    # Root/control refresh is not permission to replace the selected source.
    monkeypatch.setattr(autostart, "status", lambda _ctx: {"enabled": True, "wrapper": str(wrapper)})
    with pytest.raises(RuntimeError, match="cannot replace explicit checkout"):
        autostart.refresh_wrapper(ctx, default_spec(ctx, token="fixture"))
    assert wrapper.read_text() == text

    other = tmp_path / "other-node" / "adaos-autostart.ps1"
    monkeypatch.setattr(autostart, "status", lambda _ctx: {"enabled": True, "wrapper": str(other)})
    with pytest.raises(RuntimeError, match="another source profile"):
        autostart.enable(ctx, spec)
    assert len(calls) == 1


@pytest.mark.parametrize("options, expected", [([], True), (["--managed-slot"], False), (["--checkout"], True)])
def test_autostart_cli_selects_the_same_checkout_profile(monkeypatch, tmp_path, options, expected):
    from typer.testing import CliRunner
    from adaos.apps.cli.commands import setup
    from adaos.apps.cli import supervised_node
    from adaos.apps.supervisor_runtime.source import CheckoutRuntimeSource

    source = CheckoutRuntimeSource(tmp_path / "source", tmp_path / "python")
    ctx = SimpleNamespace(settings=SimpleNamespace(env_type="dev"))
    monkeypatch.setattr(setup, "get_ctx", lambda: ctx)
    monkeypatch.setattr(supervised_node, "checkout_source", lambda: source)
    specs = []
    def make_spec(_owner, **kwargs):
        specs.append(kwargs["checkout"])
        return SimpleNamespace(env={})
    monkeypatch.setattr(setup, "default_autostart_spec", make_spec)
    monkeypatch.setattr(setup, "autostart_enable", lambda *_args, **_kwargs: {"ok": True})
    result = CliRunner().invoke(setup.autostart_app, ["enable", "--json", *options])
    assert result.exit_code == 0, result.output
    assert specs == [source if expected else None]


def test_refresh_runtime_wrapper_uses_path_only_context(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    observed: dict[str, object] = {}
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path / "live"))
    monkeypatch.setenv("ADAOS_ROOT_REPO_ROOT", str(Path.cwd()))
    monkeypatch.setenv("ADAOS_TOKEN", "runtime-token")
    monkeypatch.setattr(
        autostart,
        "get_ctx",
        lambda: (_ for _ in ()).throw(AssertionError("database context must not be loaded")),
    )
    monkeypatch.setattr(
        autostart,
        "load_config",
        lambda *, ctx=None: SimpleNamespace(role="hub", token="runtime-token"),
    )

    def _refresh(ctx, spec):
        observed["ctx"] = ctx
        observed["spec"] = spec
        return {"ok": True}

    monkeypatch.setattr(autostart, "refresh_wrapper", _refresh)

    result = autostart.refresh_runtime_wrapper(
        base_dir=tmp_path / "live",
        host="127.0.0.1",
        port=8777,
    )

    ctx = observed["ctx"]
    spec = observed["spec"]
    assert result == {"ok": True}
    assert not hasattr(ctx, "kv")
    assert ctx.paths.base_dir() == (tmp_path / "live").resolve()
    assert spec.env["ADAOS_BASE_DIR"] == str((tmp_path / "live").resolve())
    assert spec.env["ADAOS_TOKEN"] == "runtime-token"


def test_default_autostart_spec_passes_explicit_dev_update_permission(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("ADAOS_DEV_ALLOW_CORE_UPDATE", "1")
    monkeypatch.setenv("ADAOS_UNRELATED_RUNTIME_FLAG", "must-not-pass")

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8779, token="t1")

    assert spec.env["ADAOS_DEV_ALLOW_CORE_UPDATE"] == "1"
    assert "ADAOS_UNRELATED_RUNTIME_FLAG" not in spec.env


def test_windows_wrapper_keeps_managed_supervisor_restartable(tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "adaos-autostart.ps1"
    autostart._write_wrapper_windows(
        wrapper,
        argv=("C:\\adaos\\python.exe", "-m", "adaos.apps.supervisor"),
        env={"ADAOS_AUTOSTART_MANAGED": "1"},
    )

    text = wrapper.read_text(encoding="utf-8")
    assert "$env:ADAOS_AUTOSTART_SELF_RESTART = '1'" in text
    assert "while ($true)" in text
    assert "Start-Sleep -Seconds 2" in text
    assert "-File $launcher -AdaosLaunchOnce" in text
    assert text.index("if (-not $AdaosLaunchOnce)") < text.index("$env:ADAOS_AUTOSTART_MANAGED")


def test_windows_enable_registers_runtime_wrapper(monkeypatch, tmp_path: Path) -> None:
    from adaos.services import autostart

    calls = []
    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(autostart, "_is_linux", lambda: False)
    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: None)
    monkeypatch.setattr(autostart, "_run", lambda cmd: calls.append(cmd) or SimpleNamespace(returncode=0))
    ctx = _FakeCtx(tmp_path)

    result = enable(ctx, default_spec(ctx, host="127.0.0.1", port=8779, token="test-token"))

    wrapper = tmp_path / "runtime" / "autostart" / "adaos-autostart.ps1"
    assert wrapper.is_file()
    assert result["wrapper"] == str(wrapper)
    executable, arguments = autostart._windows_task_action(wrapper)
    assert arguments in calls[0][-1].replace("''", "'")
    if Path(executable).name == "pythonw.exe":
        assert "CREATE_NO_WINDOW" in wrapper.with_suffix(".pyw").read_text(encoding="utf-8")
        assert autostart._extract_task_wrapper_from_command(f'"{executable}" {arguments}') == str(wrapper)
        process = _FakeProc(100, cmdline=[executable, "-I", "-S", str(wrapper.with_suffix(".pyw"))])
        assert autostart._autostart_process_match_reason(process, base_dir=tmp_path, wrapper=wrapper) == "wrapper"
    assert "Register-ScheduledTask" in calls[0][-1]
    assert not (tmp_path / "bin").exists()
    process = _FakeProc(100, cmdline=["powershell.exe", "-File", str(wrapper)])
    legacy_wrapper = tmp_path / "bin" / "adaos-autostart.ps1"
    assert autostart._autostart_process_match_reason(process, base_dir=tmp_path, wrapper=legacy_wrapper) == "wrapper"


def test_windows_task_registration_is_current_user_and_reliable(monkeypatch, tmp_path) -> None:
    import adaos.services.autostart as autostart

    captured: dict[str, list[str]] = {}

    def _run(argv: list[str]):
        captured["argv"] = argv
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(autostart, "_run", _run)
    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    pythonw = tmp_path / "pythonw.exe"
    pythonw.touch()
    monkeypatch.setattr(autostart.sys, "_base_executable", str(tmp_path / "python.exe"), raising=False)

    wrapper = tmp_path / "AdaOS supervisor.ps1"
    result = autostart._register_windows_task("AdaOS", wrapper=wrapper, working_directory=tmp_path, force=True)

    argv = captured["argv"]
    assert argv[:4] == ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command"]
    assert len(argv) == 5
    assert "-AllowStartIfOnBatteries" in argv[4]
    assert "-DontStopIfGoingOnBatteries" in argv[4]
    assert "-DontStopOnIdleEnd" in argv[4]
    assert "-ExecutionTimeLimit ([TimeSpan]::Zero)" in argv[4]
    assert "-RestartCount 999" in argv[4]
    assert "-Priority 4" in argv[4]
    assert "[Security.Principal.WindowsIdentity]::GetCurrent().Name" in argv[4]
    assert "-AtLogOn -User $user" in argv[4]
    assert "-RepetitionInterval (New-TimeSpan -Minutes 1)" in argv[4]
    assert "$recovery.Id = 'AdaOSSupervisorRecovery'" in argv[4]
    assert "-Trigger @($trigger,$recovery)" in argv[4]
    assert "-LogonType Interactive -RunLevel Limited" in argv[4]
    assert "-MultipleInstances IgnoreNew" in argv[4]
    assert "Register-ScheduledTask -TaskName 'AdaOS'" in argv[4]
    assert "-Force" in argv[4]
    assert "Set-ScheduledTask" not in argv[4]
    assert f"-Execute '{pythonw}'" in argv[4]
    assert str(wrapper.with_suffix(".pyw")) in argv[4]
    assert 'CREATE_NO_WINDOW' in wrapper.with_suffix(".pyw").read_text(encoding="utf-8")
    assert result["execution_time_limit"] == "PT0S"
    assert result["restart_count"] == 999
    assert result["recovery_trigger_interval"] == "PT1M"
    assert result["run_level"] == "limited"
    assert result["priority"] == 4
    assert result["multiple_instances"] == "IgnoreNew"
    assert result["enabled"] is True

    autostart._register_windows_task("AdaOS", wrapper=wrapper, working_directory=tmp_path, force=False)
    assert "-Force" not in captured["argv"][4]


@pytest.mark.parametrize("outcome", ["updated", "unchanged", "disabled", "not_registered", "not_owned"])
def test_windows_task_policy_refresh_respects_existing_ownership(monkeypatch, tmp_path, outcome):
    from adaos.services import autostart

    calls = []
    monkeypatch.setattr(autostart, "_run", lambda argv: calls.append(argv) or SimpleNamespace(
        returncode=0, stdout=outcome, stderr="",
    ))
    result = autostart._ensure_windows_task_reliability("AdaOS", wrapper=tmp_path / "supervisor.ps1")
    assert result["state"] == outcome
    assert result["changed"] == (outcome == "updated")
    assert result["ok"] == (outcome != "not_owned")
    script = calls[0][-1]
    assert script.index("'not_owned'; exit") < script.index("'disabled'; exit") < script.index("$changes =")
    assert "Set-ScheduledTask " in script and "Register-ScheduledTask " not in script
    assert "Start-ScheduledTask" not in script and "Stop-ScheduledTask" not in script
    assert "Where-Object { $_.Id -ne 'AdaOSSupervisorRecovery' }" in script
    assert "$t.Settings.MultipleInstances = 'IgnoreNew'" in script


@pytest.mark.skipif(os.name != "nt" or os.getenv("ADAOS_E2E_WINDOWS_AUTOSTART") != "1",
                    reason="opt-in real current-user Task Scheduler registration")
def test_windows_current_user_task_registration_round_trip(tmp_path) -> None:
    import json
    import subprocess
    import uuid
    from adaos.services import autostart

    name = "AdaOS-RC1-Registration-Fixture-" + uuid.uuid4().hex[:12]
    wrapper = tmp_path / "supervisor's fixture.ps1"
    wrapper.write_text("exit 0\n", encoding="utf-8")

    def powershell(command):
        return subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )

    try:
        before = powershell(f"(Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue).TaskName")
        assert not before.stdout.strip()
        autostart._register_windows_task(name, wrapper=wrapper, working_directory=tmp_path, force=False)
        autostart._register_windows_task(name, wrapper=wrapper, working_directory=tmp_path, force=True)
        probe = powershell(
            f"$t=Get-ScheduledTask -TaskName '{name}' -ErrorAction Stop; "
            "[pscustomobject]@{state=$t.State.ToString();logon=$t.Principal.LogonType.ToString();"
            "run_level=$t.Principal.RunLevel.ToString();arguments=$t.Actions[0].Arguments;"
            "working_directory=$t.Actions[0].WorkingDirectory;execution_limit=$t.Settings.ExecutionTimeLimit;"
            "restart_count=$t.Settings.RestartCount;multiple_instances=$t.Settings.MultipleInstances.ToString();"
            "priority=$t.Settings.Priority;triggers=@($t.Triggers | ForEach-Object {"
            "[pscustomobject]@{id=$_.Id;interval=$_.Repetition.Interval;duration=$_.Repetition.Duration;enabled=$_.Enabled}})}"
            "|ConvertTo-Json -Compress"
        )
        assert probe.returncode == 0, probe.stderr
        observed = json.loads(probe.stdout)
        assert observed["state"] == "Ready" and observed["logon"] == "Interactive"
        assert observed["run_level"] == "Limited" and observed["execution_limit"] == "PT0S"
        assert observed["restart_count"] == 999 and observed["multiple_instances"] == "IgnoreNew"
        assert observed["priority"] == 4
        assert len(observed["triggers"]) == 2
        repeating = next(t for t in observed["triggers"] if t["id"] == "AdaOSSupervisorRecovery")
        assert repeating["interval"] == "PT1M" and not repeating["duration"] and repeating["enabled"]
        assert observed["arguments"] == autostart._windows_task_action(wrapper)[1]
        assert Path(observed["working_directory"]).resolve() == tmp_path.resolve()
        # Repair a previously registered logon-only task, without recreating
        # or starting it, and preserve the existing logon trigger.
        old = powershell(
            f"$t=Get-ScheduledTask -TaskName '{name}'; $t.Settings.Priority=7; "
            "$t.Settings.MultipleInstances='Parallel'; $triggers=@($t.Triggers | Where-Object { $_.Id -ne 'AdaOSSupervisorRecovery' }); "
            "$legacy = New-ScheduledTaskAction -Execute 'powershell.exe' -WorkingDirectory $t.Actions[0].WorkingDirectory "
            f"-Argument '{autostart._windows_legacy_task_arguments(wrapper).replace(chr(39), chr(39) * 2)}'; "
            f"Set-ScheduledTask -TaskName '{name}' -Settings $t.Settings -Trigger $triggers -Action $legacy | Out-Null"
        )
        assert old.returncode == 0, old.stderr
        assert autostart._ensure_windows_task_reliability(name, wrapper=wrapper)["state"] == "updated"
        assert autostart._ensure_windows_task_reliability(name, wrapper=wrapper)["state"] == "unchanged"
        assert autostart._ensure_windows_task_reliability(name, wrapper=tmp_path / "other.ps1")["state"] == "not_owned"
        repaired = powershell(f"$t=Get-ScheduledTask -TaskName '{name}'; "
                              "'{0}:{1}:{2}:{3}' -f $t.State,$t.Settings.Priority,$t.Settings.MultipleInstances,$t.Triggers.Count")
        assert repaired.stdout.strip() == "Ready:4:IgnoreNew:2"
        repaired_action = powershell(f"(Get-ScheduledTask -TaskName '{name}').Actions[0].Arguments")
        assert repaired_action.stdout.strip() == autostart._windows_task_action(wrapper)[1]
        assert powershell(f"Disable-ScheduledTask -TaskName '{name}' | Out-Null").returncode == 0
        assert autostart._ensure_windows_task_reliability(name, wrapper=wrapper)["state"] == "disabled"
        assert powershell(f"(Get-ScheduledTask -TaskName '{name}').State.ToString()").stdout.strip() == "Disabled"
        removed = subprocess.run(["schtasks.exe", "/Delete", "/F", "/TN", name],
                                 capture_output=True, timeout=30)
        assert removed.returncode == 0, "The current-user task must also support normal disable"
    finally:
        powershell(f"if (Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue) "
                   f"{{ Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false }}")


@pytest.mark.skipif(os.name != "nt" or os.getenv("ADAOS_E2E_WINDOWS_AUTOSTART_RECOVERY") != "1",
                    reason="opt-in actual recurrence after an interrupted test-only service")
def test_windows_repeating_trigger_recovers_interrupted_wrapper(tmp_path):
    import subprocess
    import time
    import uuid
    from adaos.services import autostart

    name = "AdaOS-RC1-Recovery-Fixture-" + uuid.uuid4().hex[:12]
    wrapper = tmp_path / "supervisor-recovery-fixture.ps1"
    starts = tmp_path / "starts.txt"
    escaped_starts = str(starts).replace("'", "''")
    wrapper.write_text(
        f"Add-Content -LiteralPath '{escaped_starts}' -Value $PID\n"
        "Start-Sleep -Seconds 180\n",
        encoding="utf-8",
    )

    def powershell(command):
        result = subprocess.run(
            ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", "$ErrorActionPreference='Stop'; " + command],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def await_starts(count, *, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            lines = starts.read_text(encoding="utf-8").splitlines() if starts.exists() else []
            if len(lines) >= count:
                return lines
            time.sleep(0.5)
        pytest.fail(f"Expected {count} wrapper starts, observed {lines}")

    try:
        assert not powershell(f"(Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue).TaskName")
        autostart._register_windows_task(name, wrapper=wrapper, working_directory=tmp_path, force=False)
        powershell(f"Start-ScheduledTask -TaskName '{name}'")
        first = await_starts(1, timeout=20)[0]
        powershell(f"Stop-ScheduledTask -TaskName '{name}'")
        interrupted_at = time.monotonic()
        restarted = await_starts(2, timeout=100)
        assert len(restarted) == 2 and restarted[1] != first
        assert time.monotonic() - interrupted_at <= 100
        assert powershell(f"(Get-ScheduledTask -TaskName '{name}').State.ToString()") == "Running"
        print(f"Recovery trigger restarted interrupted fixture after {time.monotonic()-interrupted_at:.2f}s")
    finally:
        powershell(f"if (Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue) {{ "
                   f"Disable-ScheduledTask -TaskName '{name}' | Out-Null; "
                   f"Stop-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue; "
                   f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false }}")


@pytest.mark.skipif(os.name != "nt" or os.getenv("ADAOS_E2E_WINDOWS_AUTOSTART") != "1",
                    reason="opt-in actual Windows launcher refresh")
def test_windows_wrapper_self_restart_reads_refreshed_source_and_environment(tmp_path) -> None:
    import json
    import subprocess
    import sys
    import time
    import psutil
    from adaos.services import autostart

    root = tmp_path / "launcher's fixture"
    root.mkdir()
    wrapper = root / "adaos-autostart.ps1"
    worker = root / "worker.py"
    worker.write_text(
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "root, generation = Path(sys.argv[1]), sys.argv[2]\n"
        "receipt = root / (generation + '.json')\n"
        "stage = receipt.with_suffix('.writing')\n"
        "stage.write_text(json.dumps({'generation': generation, 'current': os.getenv('ADAOS_TEST_LAUNCH_VALUE'),"
        " 'retired': os.getenv('ADAOS_TEST_RETIRED_LAUNCH_VALUE')}))\n"
        "stage.replace(receipt)\n"
        "while not (root / (generation + '.release')).exists(): time.sleep(0.1)\n",
        encoding="utf-8",
    )
    env = dict(os.environ)
    for key in ("ADAOS_TEST_LAUNCH_VALUE", "ADAOS_TEST_RETIRED_LAUNCH_VALUE"):
        env.pop(key, None)

    def write(generation, values):
        autostart._write_wrapper_windows(
            wrapper, argv=[sys.executable, str(worker), str(root), generation], env=values,
        )

    def receipt(generation, timeout=30):
        path = root / (generation + ".json")
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if path.is_file():
                return json.loads(path.read_text())
            time.sleep(0.1)
        raise AssertionError(f"launcher did not start generation {generation}")

    write("first", {"ADAOS_TEST_LAUNCH_VALUE": "old", "ADAOS_TEST_RETIRED_LAUNCH_VALUE": "remove-me"})
    parent = subprocess.Popen(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File", str(wrapper)],
        env=env, creationflags=subprocess.CREATE_NO_WINDOW,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        assert receipt("first") == {"generation": "first", "current": "old", "retired": "remove-me"}
        write("second", {"ADAOS_TEST_LAUNCH_VALUE": "new"})
        (root / "first.release").touch()
        assert receipt("second") == {"generation": "second", "current": "new", "retired": None}
        assert parent.poll() is None
    finally:
        # Only this fixture's verified process family, never the real AdaOS task.
        children = psutil.Process(parent.pid).children(recursive=True) if parent.poll() is None else []
        if parent.poll() is None:
            parent.terminate()
        (root / "first.release").touch()
        (root / "second.release").touch()
        for child in reversed(children):
            try:
                child.terminate()
            except psutil.NoSuchProcess:
                pass
        parent.wait(timeout=15)
        psutil.wait_procs(children, timeout=15)


def test_windows_status_distinguishes_running_task_from_enabled_state(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(
        autostart,
        "_run",
        lambda _argv: SimpleNamespace(
            returncode=0,
            stdout=(
                "Status: Running\n"
                "Scheduled Task State: Enabled\n"
                'Task To Run: powershell.exe -File "C:\\\\adaos-autostart.ps1"\n'
            ),
        ),
    )
    monkeypatch.setattr(autostart, "_discover_live_control_bind", lambda _host, _port: ("127.0.0.1", 8778))
    monkeypatch.setattr(autostart, "_attach_server_owner", lambda _payload: None)

    payload = status(_FakeCtx(tmp_path))

    assert payload["enabled"] is True
    assert payload["active"] is True
    assert payload["listening"] is True
    assert payload["url"] == "http://127.0.0.1:8778"
    assert payload["configured_url"] == "http://127.0.0.1:8777"
    assert payload["task_state"] == "running"
    assert payload["scheduled_task_state"] == "enabled"


def test_windows_status_uses_live_bind_when_task_output_is_localized(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(
        autostart,
        "_run",
        lambda _argv: SimpleNamespace(returncode=0, stdout="\ufffd\ufffd\ufffd\ufffd\ufffd: \ufffd\ufffd\ufffd\ufffd\ufffd\ufffd\n"),
    )
    monkeypatch.setattr(autostart, "_discover_live_control_bind", lambda _host, _port: ("127.0.0.1", 8777))
    monkeypatch.setattr(autostart, "_attach_server_owner", lambda _payload: None)

    payload = status(_FakeCtx(tmp_path))

    assert payload["active"] is True
    assert payload["active_basis"] == "live_control_bind"
    assert payload["listening"] is True


def test_default_autostart_spec_deduplicates_root_and_rejects_slot_pythonpath(
    monkeypatch,
    tmp_path: Path,
) -> None:
    import adaos.services.autostart as autostart

    repo_root = tmp_path / "repo"
    package_dir = repo_root / "src" / "adaos"
    package_dir.mkdir(parents=True)
    slot_source = tmp_path / "base" / "state" / "core_slots" / "slots" / "A" / "repo" / "src"
    external_source = tmp_path / "external-src"
    monkeypatch.setenv("ADAOS_ROOT_REPO_ROOT", str(repo_root))
    monkeypatch.setenv(
        "PYTHONPATH",
        os.pathsep.join(
            (str(repo_root / "src"), str(repo_root / "src"), str(slot_source), str(external_source))
        ),
    )

    spec = autostart.default_spec(_FakeCtx(tmp_path / "base"))
    entries = spec.env["PYTHONPATH"].split(os.pathsep)

    assert entries == [str((repo_root / "src").resolve()), str(external_source)]


def test_shell_wrapper_sources_dotenv_before_managed_exports(tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "adaos-autostart.sh"
    shared_dotenv = tmp_path / ".env"

    autostart._write_wrapper_sh(
        wrapper,
        argv=["/venv/bin/python", "-m", "adaos.apps.supervisor"],
        env={
            "ADAOS_BASE_DIR": "/var/lib/adaos",
            "ADAOS_SHARED_DOTENV_PATH": str(shared_dotenv),
            "ADAOS_SUPERVISOR_PORT": "8776",
        },
    )

    text = wrapper.read_text(encoding="utf-8")

    assert text.index('. "${ADAOS_SHARED_DOTENV_PATH}"') < text.rindex("export ADAOS_BASE_DIR='/var/lib/adaos'")
    assert text.index('. "${ADAOS_SHARED_DOTENV_PATH}"') < text.rindex("export ADAOS_SUPERVISOR_PORT='8776'")


def test_shell_wrapper_uses_verified_slot_when_root_import_preflight_fails(tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "adaos-autostart.sh"

    autostart._write_wrapper_sh(
        wrapper,
        argv=["/venv/bin/python", "-m", "adaos.apps.supervisor"],
        env={
            "ADAOS_BASE_DIR": "/var/lib/adaos",
            "ADAOS_ROOT_REPO_ROOT": "/srv/adaos",
        },
    )

    text = wrapper.read_text(encoding="utf-8")

    assert "root_import_preflight_failed" in text
    assert "ADAOS_ROOT_RECOVERY_FALLBACK=1" in text
    assert 'state/core_slots/slots/${slot}/venv/bin/python' in text
    assert 'state/core_slots/slots/${slot}/repo' in text
    assert "import adaos.apps.supervisor,adaos.apps.cli.app,adaos.apps.autostart_runner" in text
    assert "bounded_io.py" not in text


def test_windows_disable_stops_live_autostart_wrapper_tree(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "bin" / "adaos-autostart.ps1"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("", encoding="utf-8")
    wrapper_proc = _FakeProc(100, cmdline=["powershell.exe", "-File", str(wrapper)])
    supervisor_proc = _FakeProc(
        200,
        cmdline=["python.exe", "-m", "adaos.apps.supervisor", "--host", "127.0.0.1", "--port", "8777"],
        env={"ADAOS_AUTOSTART_MANAGED": "1", "ADAOS_BASE_DIR": str(tmp_path)},
        parent=wrapper_proc,
    )
    runner_proc = _FakeProc(
        300,
        cmdline=["python.exe", "-m", "adaos.apps.autostart_runner", "--host", "127.0.0.1", "--port", "8777"],
        env={"ADAOS_AUTOSTART_MANAGED": "1", "ADAOS_BASE_DIR": str(tmp_path)},
        parent=supervisor_proc,
    )

    class _Proc:
        def __init__(self, returncode: int = 0) -> None:
            self.returncode = returncode
            self.stdout = ""
            self.stderr = ""

    calls: list[list[str]] = []

    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(autostart, "_is_linux", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_current_process_family_pids", lambda: {999})
    monkeypatch.setattr(autostart.psutil, "process_iter", lambda attrs=None: [wrapper_proc, supervisor_proc, runner_proc])
    monkeypatch.setattr(autostart, "_run", lambda cmd: calls.append(cmd) or _Proc())

    result = disable(_FakeCtx(tmp_path))

    assert ["schtasks", "/Delete", "/F", "/TN", "AdaOS"] in calls
    assert ["taskkill", "/PID", "100", "/T", "/F"] in calls
    assert result["worker"]["status"] == "stopped"
    assert result["worker"]["pids"] == [100]
    assert result["worker"]["stopped_pids"] == [100]
    assert not wrapper.exists()


def test_windows_disable_reports_no_live_autostart_worker(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    manual_api_proc = _FakeProc(
        400,
        cmdline=["adaos", "api", "serve", "--host", "127.0.0.1", "--port", "8777"],
    )

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    calls: list[list[str]] = []

    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(autostart, "_is_linux", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_current_process_family_pids", lambda: {999})
    monkeypatch.setattr(autostart.psutil, "process_iter", lambda attrs=None: [manual_api_proc])
    monkeypatch.setattr(autostart, "_run", lambda cmd: calls.append(cmd) or _Proc())

    result = disable(_FakeCtx(tmp_path))

    assert ["schtasks", "/Delete", "/F", "/TN", "AdaOS"] in calls
    assert not any(call[:1] == ["taskkill"] for call in calls)
    assert result["worker"] == {"status": "not_found", "pids": []}


def test_default_autostart_spec_falls_back_to_loaded_runtime_token(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.delenv("ADAOS_TOKEN", raising=False)
    monkeypatch.delenv("ADAOS_HUB_TOKEN", raising=False)
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    monkeypatch.setattr(
        autostart,
        "load_config",
        lambda *, ctx=None: SimpleNamespace(token="runtime-token"),
    )

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8779)

    assert spec.env["ADAOS_TOKEN"] == "runtime-token"


def test_default_autostart_spec_omits_token_when_no_runtime_or_env_token(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.delenv("ADAOS_TOKEN", raising=False)
    monkeypatch.delenv("ADAOS_HUB_TOKEN", raising=False)
    monkeypatch.delenv("HUB_TOKEN", raising=False)
    monkeypatch.setattr(autostart, "load_config", lambda *, ctx=None: SimpleNamespace(token=""))

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8779)

    assert "ADAOS_TOKEN" not in spec.env


def test_default_autostart_spec_keeps_context_base_dir_when_shared_dotenv_is_dev(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    shared_dotenv = repo_root / ".env"
    shared_dotenv.write_text("ENV_TYPE=dev\nADAOS_PROFILE=from-dotenv\n", encoding="utf-8")

    monkeypatch.setattr(autostart, "_shared_dotenv_path", lambda ctx: shared_dotenv)

    ctx = _FakeCtx(tmp_path / "active-base")
    spec = default_spec(ctx, host="127.0.0.1", port=8779, token="t1")

    assert spec.env["ADAOS_BASE_DIR"] == str((tmp_path / "active-base").resolve())
    assert spec.env["ADAOS_PROFILE"] == "from-dotenv"
    assert spec.env["ADAOS_SHARED_DOTENV_PATH"] == str(shared_dotenv.resolve())


def test_default_autostart_spec_respects_explicit_base_dir_from_shared_dotenv(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    shared_dotenv = repo_root / ".env"
    shared_dotenv.write_text(
        f"ENV_TYPE=dev\nADAOS_PROFILE=from-dotenv\nADAOS_BASE_DIR={tmp_path / 'service-base'}\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(autostart, "_shared_dotenv_path", lambda ctx: shared_dotenv)

    ctx = _FakeCtx(tmp_path / "active-base")
    spec = default_spec(ctx, host="127.0.0.1", port=8779, token="t1")

    assert spec.env["ADAOS_BASE_DIR"] == str((tmp_path / "service-base").resolve())
    assert spec.env["ADAOS_PROFILE"] == "from-dotenv"
    assert spec.env["ADAOS_SHARED_DOTENV_PATH"] == str(shared_dotenv.resolve())


def test_default_autostart_spec_omits_hub_default_sidecar_env_from_shared_dotenv(
    monkeypatch, tmp_path: Path
) -> None:
    import adaos.services.autostart as autostart

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    shared_dotenv = repo_root / ".env"
    shared_dotenv.write_text(
        "ADAOS_REALTIME_ENABLE=1\n"
        "HUB_REALTIME_ENABLE=1\n"
        "ADAOS_REALTIME_ROUTE_PROXY_ENABLE=1\n"
        "ADAOS_REALTIME_ALLOW_API_FALLBACK=1\n"
        "HUB_NATS_TRANSPORT=ws\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(autostart, "_shared_dotenv_path", lambda ctx: shared_dotenv)
    monkeypatch.setattr(
        autostart,
        "load_config",
        lambda *, ctx=None: SimpleNamespace(role="hub"),
    )

    spec = default_spec(_FakeCtx(tmp_path / "base"), host="127.0.0.1", port=8779, token="t1")

    assert "ADAOS_REALTIME_ENABLE" not in spec.env
    assert "HUB_REALTIME_ENABLE" not in spec.env
    assert "ADAOS_REALTIME_ROUTE_PROXY_ENABLE" not in spec.env
    assert spec.env["ADAOS_REALTIME_ALLOW_API_FALLBACK"] == "1"
    assert spec.env["HUB_NATS_TRANSPORT"] == "ws"


def test_default_autostart_spec_preserves_hub_sidecar_opt_out_from_shared_dotenv(
    monkeypatch, tmp_path: Path
) -> None:
    import adaos.services.autostart as autostart

    repo_root = tmp_path / "repo"
    repo_root.mkdir(parents=True, exist_ok=True)
    shared_dotenv = repo_root / ".env"
    shared_dotenv.write_text(
        "ADAOS_REALTIME_ENABLE=0\nADAOS_REALTIME_ROUTE_PROXY_ENABLE=0\n",
        encoding="utf-8",
    )

    monkeypatch.setattr(autostart, "_shared_dotenv_path", lambda ctx: shared_dotenv)
    monkeypatch.setattr(autostart, "load_config", lambda: SimpleNamespace(role="hub"))

    spec = default_spec(_FakeCtx(tmp_path / "base"), host="127.0.0.1", port=8779, token="t1")

    assert spec.env["ADAOS_REALTIME_ENABLE"] == "0"
    assert spec.env["ADAOS_REALTIME_ROUTE_PROXY_ENABLE"] == "0"


def test_default_autostart_spec_prefers_stable_root_venv_over_slot_context(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    base_dir = tmp_path / "base"
    project_root = tmp_path / "adaos"
    (project_root / "src" / "adaos").mkdir(parents=True)
    shared_dotenv = project_root / ".env"
    shared_dotenv.write_text("ADAOS_PROFILE=from-dotenv\n", encoding="utf-8")
    python_rel = Path("Scripts") / "python.exe" if os.name == "nt" else Path("bin") / "python"
    root_python = project_root / ".venv" / python_rel
    root_python.parent.mkdir(parents=True)
    root_python.write_text("", encoding="utf-8")

    slot_repo = base_dir / "state" / "core_slots" / "slots" / "A" / "repo"
    (slot_repo / "src" / "adaos").mkdir(parents=True)

    class _Paths(_FakePaths):
        def repo_root(self) -> Path:
            return slot_repo

    class _Ctx(_FakeCtx):
        def __init__(self, base_dir: Path) -> None:
            self.paths = _Paths(base_dir)
            self.settings = _FakeSettings()

    monkeypatch.setenv("ADAOS_SHARED_DOTENV_PATH", str(shared_dotenv))
    monkeypatch.setenv("ADAOS_ROOT_REPO_ROOT", str(slot_repo))
    monkeypatch.setattr(autostart, "load_config", lambda: SimpleNamespace(token=""))

    spec = default_spec(_Ctx(base_dir), host="127.0.0.1", port=8779, token="t1")

    assert Path(spec.argv[0]).resolve() == root_python.resolve()
    assert spec.env["ADAOS_ROOT_REPO_ROOT"] == str(project_root.resolve())
    assert spec.env["ADAOS_SHARED_DOTENV_PATH"] == str(shared_dotenv.resolve())
    assert str(project_root / "src") in spec.env["PYTHONPATH"].split(os.pathsep)


def test_slot_launch_spec_formats_placeholders() -> None:
    argv, command = _slot_launch_spec(
        {
            "slot": "B",
            "argv": ["python", "-m", "adaos.apps.autostart_runner", "--host", "{host}", "--port", "{port}"],
        },
        host="127.0.0.1",
        port=8777,
        token="tok",
    )
    assert command is None
    assert argv is not None
    assert argv[-1] == "8777"


def test_parse_wrapper_python_reports_core_slot_source(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    base_dir = tmp_path / "base"
    wrapper = base_dir / "bin" / "adaos-autostart.sh"
    wrapper.parent.mkdir(parents=True)
    slot_python = base_dir / "state" / "core_slots" / "slots" / "A" / "venv" / "bin" / "python"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "set -euo pipefail\n"
        f"exec '{slot_python}' '-m' 'adaos.apps.supervisor' '--host' '127.0.0.1' '--port' '8777'\n",
        encoding="utf-8",
    )

    payload = autostart._wrapper_control_plane_payload(wrapper, base_dir=base_dir)

    assert payload["wrapper_python"] == str(slot_python)
    assert payload["wrapper_python_is_core_slot"] is True


def test_linux_status_without_user_bus_uses_service_file(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: False)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: "/bin/systemctl" if cmd == "systemctl" else None)
    monkeypatch.setattr(autostart, "_linux_user_bus_path", lambda: None)

    calls: list[list[str]] = []

    def _boom(cmd: list[str]):
        calls.append(cmd)
        raise AssertionError("status() must not call systemctl --user when the user bus is missing")

    monkeypatch.setattr(autostart, "_run", _boom)

    service_path = tmp_path / ".config" / "systemd" / "user" / "adaos.service"
    service_path.parent.mkdir(parents=True, exist_ok=True)
    service_path.write_text("[Unit]\nDescription=test\n", encoding="utf-8")

    payload = status(_FakeCtx(tmp_path))
    assert payload["enabled"] is True
    assert payload["active"] is None
    assert calls == []


def test_restart_service_uses_unit_name_on_linux(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart.sys, "platform", "linux")
    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(
        autostart,
        "status",
        lambda ctx: {
            "scope": "system",
            "service": "/etc/systemd/system/adaos.service",
            "host": "127.0.0.1",
            "port": 8778,
            "service_main_pid": 111,
        },
    )

    captured_calls: list[dict[str, object]] = []

    class _Proc:
        returncode = 0
        stdout = ""
        stderr = ""

    def _run(cmd, capture_output, text, timeout, encoding=None, errors=None):
        captured_calls.append(
            {
                "cmd": cmd,
                "capture_output": capture_output,
                "text": text,
                "timeout": timeout,
                "encoding": encoding,
                "errors": errors,
            }
        )
        return _Proc()

    monkeypatch.setattr(autostart.subprocess, "run", _run)
    active_calls = {"count": 0}

    class _RunProc:
        def __init__(self, *, returncode=0, stdout="", stderr="") -> None:
            self.returncode = returncode
            self.stdout = stdout
            self.stderr = stderr

    def _fake_run(cmd: list[str]):
        if cmd == ["systemctl", "is-active", "adaos.service"]:
            active_calls["count"] += 1
            if active_calls["count"] == 1:
                return _RunProc(returncode=3, stdout="activating")
            return _RunProc(returncode=0, stdout="active")
        raise AssertionError(f"unexpected _run command: {cmd}")

    monkeypatch.setattr(autostart, "_run", _fake_run)
    pid_values = iter([111, 222])
    monkeypatch.setattr(autostart, "_linux_service_main_pid", lambda scope: next(pid_values))
    monkeypatch.setattr(autostart, "_discover_live_control_bind", lambda host, port: ("127.0.0.1", 8778))
    monkeypatch.setattr(
        autostart,
        "time",
        SimpleNamespace(monotonic=autostart.time.monotonic, sleep=lambda _: None),
    )

    payload = autostart.restart_service(_FakeCtx(tmp_path))

    assert captured_calls[0]["cmd"] == ["systemctl", "restart", "adaos.service", "--no-block"]
    assert captured_calls[1]["cmd"] == [
        "systemctl",
        "show",
        "adaos.service",
        "-p",
        "TimeoutStopUSec",
        "-p",
        "TimeoutStartUSec",
        "-p",
        "RestartUSec",
        "--value",
    ]
    assert payload["service"] == "adaos.service"
    assert payload["service_ref"] == "/etc/systemd/system/adaos.service"
    assert captured_calls[0]["encoding"] == "utf-8"
    assert captured_calls[0]["errors"] == "replace"
    assert payload["service_main_pid"] == 222
    assert payload["listening"] is True
    assert payload["url"] == "http://127.0.0.1:8778"


def test_restart_service_restarts_windows_task_and_waits_for_new_worker(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "bin" / "adaos-autostart.ps1"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("# test\n", encoding="utf-8")
    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(
        autostart,
        "status",
        lambda ctx: {
            "platform": "windows",
            "active": True,
            "task": "AdaOS",
            "wrapper": str(wrapper),
            "base_dir": str(tmp_path),
            "host": "127.0.0.1",
            "port": 8777,
            "supervisor_url": "http://127.0.0.1:8776",
            "wrapper_env": {
                "ADAOS_AUTOSTART_SELF_RESTART": "1",
                "ADAOS_TOKEN": "dev-token",
            },
        },
    )

    class _Response:
        def raise_for_status(self) -> None:
            return None

        def json(self) -> dict[str, object]:
            return {"ok": True, "accepted": True}

    posted: dict[str, object] = {}

    def _post(self, url, **kwargs):
        posted["url"] = url
        posted.update(kwargs)
        return _Response()

    monkeypatch.setattr(autostart.requests.Session, "post", _post)
    monkeypatch.setattr(
        autostart,
        "_find_live_autostart_worker_roots",
        lambda **kwargs: [{"pid": 222, "kind": "wrapper"}],
    )
    monkeypatch.setattr(autostart, "_discover_live_control_bind", lambda host, port: (host, port))
    monkeypatch.setattr(autostart, "_tcp_probe", lambda host, port, timeout: True)
    listener_pids = iter([111, 222])
    monkeypatch.setattr(autostart, "_find_listening_pid", lambda host, port: next(listener_pids))

    payload = autostart.restart_service(_FakeCtx(tmp_path))

    assert posted["url"] == "http://127.0.0.1:8776/api/supervisor/service/restart"
    assert posted["headers"]["X-AdaOS-Token"] == "dev-token"
    assert payload["previous_supervisor_pid"] == 111
    assert payload["worker_pids"] == [222]
    assert payload["supervisor_pid"] == 222
    assert payload["supervisor_listening"] is True
    assert payload["url"] == "http://127.0.0.1:8777"


def test_restart_service_reconciles_windows_response_reset(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "bin" / "adaos-autostart.ps1"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text("# test\n", encoding="utf-8")
    monkeypatch.setattr(autostart, "_is_windows", lambda: True)
    monkeypatch.setattr(
        autostart,
        "status",
        lambda ctx: {
            "platform": "windows",
            "active": True,
            "task": "AdaOS",
            "wrapper": str(wrapper),
            "base_dir": str(tmp_path),
            "host": "127.0.0.1",
            "port": 8777,
            "supervisor_url": "http://127.0.0.1:8776",
            "wrapper_env": {"ADAOS_AUTOSTART_SELF_RESTART": "1", "ADAOS_TOKEN": "dev-token"},
        },
    )
    monkeypatch.setattr(
        autostart.requests.Session,
        "post",
        lambda *args, **kwargs: (_ for _ in ()).throw(autostart.requests.ConnectionError("response reset")),
    )
    monkeypatch.setattr(
        autostart,
        "_find_live_autostart_worker_roots",
        lambda **kwargs: [{"pid": 222, "kind": "wrapper"}],
    )
    monkeypatch.setattr(autostart, "_discover_live_control_bind", lambda host, port: (host, port))
    monkeypatch.setattr(autostart, "_tcp_probe", lambda host, port, timeout: True)
    listener_pids = iter([111, 222])
    monkeypatch.setattr(autostart, "_find_listening_pid", lambda host, port: next(listener_pids))

    payload = autostart.restart_service(_FakeCtx(tmp_path))

    assert payload["ok"] is True
    assert payload["request_acknowledged"] is False
    assert payload["request_error"] == "ConnectionError: response reset"
    assert payload["supervisor_pid"] == 222


def test_linux_enable_without_user_bus_raises_helpful_error(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: None)
    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: "/bin/systemctl" if cmd == "systemctl" else None)
    monkeypatch.setattr(autostart, "_linux_user_bus_path", lambda: None)
    monkeypatch.setattr(autostart, "_linux_has_systemd_pid1", lambda: False)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: False)

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8777, token="t1")
    try:
        enable(_FakeCtx(tmp_path), spec, scope="user")
    except RuntimeError as exc:
        msg = str(exc)
        assert "systemctl --user is not available" in msg
        assert "Generated files" in msg
    else:
        raise AssertionError("expected enable() to raise when systemctl --user is unavailable")

    assert (tmp_path / "bin" / "adaos-autostart.sh").exists()
    assert (tmp_path / ".config" / "systemd" / "user" / "adaos.service").exists()


def test_linux_enable_root_falls_back_to_system_service(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: None)
    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: "/bin/systemctl" if cmd == "systemctl" else None)
    monkeypatch.setattr(autostart, "_linux_user_bus_path", lambda: None)
    monkeypatch.setattr(autostart, "_linux_has_systemd_pid1", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: True)
    monkeypatch.setattr(autostart, "_linux_service_path_system", lambda: (tmp_path / "etc" / "systemd" / "system" / "adaos.service").resolve())

    calls: list[list[str]] = []

    class _Proc:
        def __init__(self) -> None:
            self.returncode = 0
            self.stdout = ""
            self.stderr = ""

    def _run(cmd: list[str]):
        calls.append(cmd)
        return _Proc()

    monkeypatch.setattr(autostart, "_run", _run)

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8777, token="t1")
    res = enable(_FakeCtx(tmp_path), spec)
    assert res["scope"] == "system"
    assert (tmp_path / "etc" / "systemd" / "system" / "adaos.service").exists()
    assert ["systemctl", "enable", "--now", "adaos.service"] in calls
    shim = tmp_path / "bin" / "adaos"
    assert res["cli_shim"]["ok"] is True
    assert res["cli_shim"]["path"] == str(shim.resolve())
    shim_text = shim.read_text(encoding="utf-8")
    assert "Managed by AdaOS autostart" in shim_text
    assert "adaos.apps.cli.app" in shim_text
    assert ' "$@"' in shim_text
    assert "ADAOS_TOKEN" not in shim_text


def test_linux_refresh_wrapper_updates_cli_shim(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "bin" / "adaos-autostart.sh"
    wrapper.parent.mkdir(parents=True, exist_ok=True)
    wrapper.write_text("exec '/old/python'\n", encoding="utf-8")

    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: True)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "status", lambda ctx: {"wrapper": str(wrapper), "scope": "system"})

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8777, token="t1")
    res = autostart.refresh_wrapper(_FakeCtx(tmp_path), spec)

    shim = tmp_path / "bin" / "adaos"
    assert shim.exists()
    assert res["cli_shim"]["install"]["ok"] is True
    assert res["cli_shim"]["changed"] is True
    assert "adaos.apps.cli.app" in shim.read_text(encoding="utf-8")


def test_shell_wrapper_atomic_write_preserves_previous_file_on_replace_failure(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    wrapper = tmp_path / "adaos-autostart.sh"
    wrapper.write_text("#!/usr/bin/env bash\necho previous\n", encoding="utf-8")
    monkeypatch.setattr(autostart.os, "replace", lambda *args: (_ for _ in ()).throw(OSError("replace failed")))

    with pytest.raises(OSError, match="replace failed"):
        autostart._write_wrapper_sh(
            wrapper,
            argv=("/root/adaos/.venv/bin/python", "-m", "adaos.apps.supervisor"),
            env={"ADAOS_ROOT_REPO_ROOT": "/root/adaos", "ADAOS_BASE_DIR": "/root/.adaos"},
        )

    assert wrapper.read_text(encoding="utf-8") == "#!/usr/bin/env bash\necho previous\n"
    assert list(tmp_path.glob(".adaos-autostart.sh.*")) == []


def test_linux_enable_root_prefers_system_service_even_with_user_bus(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: None)
    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: "/bin/systemctl" if cmd == "systemctl" else None)
    monkeypatch.setattr(autostart, "_linux_user_bus_path", lambda: tmp_path / "bus")
    monkeypatch.setattr(autostart, "_linux_has_systemd_pid1", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: True)
    monkeypatch.setattr(autostart, "_linux_service_path_system", lambda: (tmp_path / "etc" / "systemd" / "system" / "adaos.service").resolve())

    stale_user_service = tmp_path / ".config" / "systemd" / "user" / "adaos.service"
    stale_user_service.parent.mkdir(parents=True, exist_ok=True)
    stale_user_service.write_text("[Unit]\nDescription=stale\n", encoding="utf-8")

    calls: list[list[str]] = []

    class _Proc:
        def __init__(self) -> None:
            self.returncode = 0
            self.stdout = ""
            self.stderr = ""

    monkeypatch.setattr(autostart, "_run", lambda cmd: calls.append(cmd) or _Proc())

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8777, token="t1")
    res = enable(_FakeCtx(tmp_path), spec)

    assert res["scope"] == "system"
    assert ["systemctl", "enable", "--now", "adaos.service"] in calls
    assert ["systemctl", "--user", "disable", "--now", "adaos.service"] in calls
    assert not stale_user_service.exists()


def test_linux_enable_system_run_as_user_rejects_root_paths(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart
    from adaos.services import realtime_profile

    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: pytest.fail("must not allocate a slot"))
    monkeypatch.setattr(realtime_profile, "validate_realtime_profile", lambda *args, **kwargs: pytest.fail("must not inspect inaccessible state"))
    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: "/bin/systemctl" if cmd == "systemctl" else None)
    monkeypatch.setattr(autostart, "_linux_user_bus_path", lambda: None)
    monkeypatch.setattr(autostart, "_linux_has_systemd_pid1", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: True)

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8777, token="t1")
    spec = type(spec)(  # keep dataclass type but override fields
        name=spec.name,
        argv=("/root/adaos/.venv/bin/python3",) + tuple(spec.argv[1:]),
        env={**spec.env, "ADAOS_BASE_DIR": "/root/adaos/.adaos"},
    )

    try:
        enable(_FakeCtx(tmp_path), spec, scope="system", run_as="adaos", create_user=True)
    except RuntimeError as exc:
        assert "paths point to /root" in str(exc)
    else:
        raise AssertionError("expected enable() to reject running as user with /root paths")


def test_linux_enable_system_can_create_user(monkeypatch, tmp_path: Path) -> None:
    import adaos.services.autostart as autostart

    monkeypatch.setattr(autostart, "_bootstrap_core_slot", lambda *args, **kwargs: None)
    monkeypatch.setattr(autostart, "_is_windows", lambda: False)
    monkeypatch.setattr(autostart, "_is_macos", lambda: False)
    monkeypatch.setattr(autostart, "_is_linux", lambda: True)
    monkeypatch.setattr(autostart, "_home", lambda: tmp_path)
    monkeypatch.setattr(autostart, "shutil_which", lambda cmd: "/bin/systemctl" if cmd == "systemctl" else None)
    monkeypatch.setattr(autostart, "_linux_user_bus_path", lambda: None)
    monkeypatch.setattr(autostart, "_linux_has_systemd_pid1", lambda: True)
    monkeypatch.setattr(autostart, "_linux_is_root", lambda: True)
    monkeypatch.setattr(autostart, "_linux_service_path_system", lambda: (tmp_path / "etc" / "systemd" / "system" / "adaos.service").resolve())
    monkeypatch.setattr(autostart, "_linux_paths_safe_for_run_as", lambda *args, **kwargs: (True, ""))

    created: list[str] = []
    monkeypatch.setattr(autostart, "_linux_user_exists", lambda u: False)
    monkeypatch.setattr(autostart, "_linux_create_system_user", lambda u: created.append(u))

    calls: list[list[str]] = []

    class _Proc:
        def __init__(self) -> None:
            self.returncode = 0
            self.stdout = ""
            self.stderr = ""

    monkeypatch.setattr(autostart, "_run", lambda cmd: calls.append(cmd) or _Proc())

    spec = default_spec(_FakeCtx(tmp_path), host="127.0.0.1", port=8777, token="t1")
    res = enable(_FakeCtx(tmp_path), spec, scope="system", run_as="adaos", create_user=True)
    assert res["scope"] == "system"
    assert res["run_as"] == "adaos"
    assert created == ["adaos"]
