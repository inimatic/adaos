from __future__ import annotations

import pytest

from adaos.services import runtime_dotenv


def test_runtime_dotenv_allows_realtime_sidecar_keys() -> None:
    assert runtime_dotenv._is_runtime_key("ADAOS_REALTIME_REMOTE_WS_URL")
    assert runtime_dotenv._is_runtime_key("ADAOS_REALTIME_ALLOW_API_FALLBACK")
    assert runtime_dotenv._is_runtime_key("ADAOS_REALTIME_IMPLEMENTATION")
    assert runtime_dotenv._is_runtime_key("ADAOS_YJS_SIDECAR_AUTHORITY_WEBSPACES")


def test_runtime_dotenv_allows_core_owned_automation_transport_keys() -> None:
    assert runtime_dotenv._is_runtime_key("ADAOS_AUTOMATION_ROOT_URL")
    assert runtime_dotenv._is_runtime_key("ADAOS_AUTOMATION_BUILDER_TOKEN_FILE")


def test_supervisor_can_read_cold_boot_budget_from_shared_dotenv(tmp_path) -> None:
    path = tmp_path / ".env"
    boot_budget = "ADAOS_SUPERVISOR_RUNTIME_BOOT_READY_GRACE_SEC"
    steady_timeout = "ADAOS_SUPERVISOR_RUNTIME_API_TIMEOUT_SEC"
    path.write_text(f"{boot_budget}=360\n{steady_timeout}=300\n", encoding="utf-8")

    assert runtime_dotenv.apply_runtime_dotenv_overrides({}, dotenv_path=path) == {
        boot_budget: "360"
    }


def test_storage_profile_selection_but_not_scope_may_come_from_shared_dotenv():
    assert runtime_dotenv._is_runtime_key("ADAOS_STORAGE_OWNER_ENABLED")
    assert not runtime_dotenv._is_runtime_key("ADAOS_STORAGE_OWNER_STATE_DIR")


def test_sqlite_metrology_profile_is_explicitly_allowed():
    assert runtime_dotenv._is_runtime_key("ADAOS_SQLITE_METROLOGY_ENABLED")
    assert runtime_dotenv._is_runtime_key("ADAOS_SQLITE_METROLOGY_ITERATION_ENABLED")
    assert runtime_dotenv._is_runtime_key("ADAOS_SQLITE_METROLOGY_EXPORT_INTERVAL_S")
    assert not runtime_dotenv._is_runtime_key("ADAOS_SQLITE_METROLOGY_OUTPUT_DIRECTORY")


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("final_newline", [True, False])
def test_cli_dotenv_writer_separates_appended_settings(tmp_path, newline, final_newline) -> None:
    from adaos.apps.cli.app import _write_env_var
    from dotenv import dotenv_values

    path = tmp_path / ".env"
    original = newline.join(["# local settings", "ENV_TYPE=dev"])
    path.write_bytes((original + (newline if final_newline else "")).encode("utf-8"))
    _write_env_var("ADAOS_LANG", "en", path)
    _write_env_var("ADAOS_PROFILE", "default", path)
    _write_env_var("ADAOS_LANG", "ru", path)
    assert dotenv_values(path) == {"ENV_TYPE": "dev", "ADAOS_LANG": "ru", "ADAOS_PROFILE": "default"}
    assert len(path.read_text(encoding="utf-8").splitlines()) == 4

