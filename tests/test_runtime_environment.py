from __future__ import annotations

from types import SimpleNamespace

import pytest
import yaml

from adaos.services.runtime_environment import normalize_env_type, runtime_environment_payload
from adaos.services.root.client import RootHttpClient
from adaos.services.settings import Settings


def test_runtime_environment_payload_uses_settings_env_type(tmp_path):
    settings = Settings(base_dir=tmp_path, env_type="dev", profile="local")

    assert runtime_environment_payload(settings) == {
        "envType": "dev",
        "mode": "dev",
        "debug": True,
        "source": "settings.env_type",
        "profile": "local",
    }


def test_settings_from_sources_preserves_env_type_from_dotenv(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text(f"ENV_TYPE=dev\nADAOS_BASE_DIR={tmp_path / 'base'}\n", encoding="utf-8")
    monkeypatch.delenv("ENV_TYPE", raising=False)

    settings = Settings.from_sources(str(env_file))

    assert settings.env_type == "dev"


@pytest.mark.parametrize(("env_type", "branch", "host"), [
    ("dev", "", "dev2027.inimatic.com"),
    ("dev", "main", "dev2027.inimatic.com"),
    ("dev", "RC1-review", "rc1-review.inimatic.com"),
    ("dev", "feature/one", "dev2027.inimatic.com"),
    ("dev", "other.example", "dev2027.inimatic.com"),
    ("dev", "x" * 64, "dev2027.inimatic.com"),
    ("prod", "rc1-review", "inimatic.com"),
    ("", "dev2027", "inimatic.com"),
])
def test_client_from_shared_dotenv_reaches_navigation_builder_and_drive(tmp_path, monkeypatch, env_type, branch, host):
    from urllib.parse import urlsplit
    from adaos.apps.api.root_endpoints import _drive_public_app_url
    from adaos.sdk import navigation
    from adaos.sdk.builder import preview
    from adaos.services.agent_context import use_ctx

    for key in ("ENV_TYPE", "SRC_BRANCH", "ADAOS_APP_BASE", "ADAOS_PUBLIC_APP_URL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("ENV_TYPE=dev\nSRC_BRANCH=another\n", encoding="utf-8")
    shared = tmp_path / "hub.env"
    shared.write_text(f"ENV_TYPE={env_type}\nSRC_BRANCH={branch}\n", encoding="utf-8")
    monkeypatch.setenv("ADAOS_SHARED_DOTENV_PATH", str(shared))

    settings = Settings.from_sources()
    with use_ctx(SimpleNamespace(settings=settings)):
        assert settings.app_base == preview.public_app_base() == f"https://{host}"
        assert urlsplit(navigation.build_url(navigation.login_destination(zone="ru"))).hostname == host
        assert urlsplit(_drive_public_app_url("example", "ru")).hostname == host


def test_client_overrides_survive_dev_selection(tmp_path, monkeypatch):
    from adaos.sdk import navigation
    from adaos.services.agent_context import use_ctx

    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_BASE_DIR", str(tmp_path))
    monkeypatch.delenv("ADAOS_APP_BASE", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text("SRC_BRANCH=review\n", encoding="utf-8")
    monkeypatch.setenv("SRC_BRANCH", "qa")
    assert Settings.from_sources(str(env_file)).app_base == "https://qa.inimatic.com"
    monkeypatch.setenv("ADAOS_APP_BASE", "https://inimatic.web.app/")
    assert Settings.from_sources(str(env_file)).app_base == "https://qa.inimatic.com"
    monkeypatch.delenv("ADAOS_APP_BASE")
    (tmp_path / "node.yaml").write_text("root:\n  app_base: https://node.example\n", encoding="utf-8")
    assert Settings.from_sources(str(env_file)).app_base == "https://node.example"
    monkeypatch.setenv("ADAOS_APP_BASE", "http://localhost:8100")
    with use_ctx(SimpleNamespace(settings=Settings.from_sources(str(env_file)))):
        assert navigation.public_app_base() == "http://localhost:8100"
        assert navigation.build_url(navigation.login_destination(), base_url="https://explicit.example").startswith("https://explicit.example/")


def test_settings_from_sources_uses_node_root_base_url(tmp_path, monkeypatch):
    base_dir = tmp_path / "base"
    base_dir.mkdir(exist_ok=True)
    (base_dir / "node.yaml").write_text(
        yaml.safe_dump(
            {
                "subnet_id": "sn_test",
                "root": {"base_url": "https://ru.api.inimatic.com"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text(f"ADAOS_BASE_DIR={base_dir}\n", encoding="utf-8")
    monkeypatch.delenv("ADAOS_API_BASE", raising=False)

    settings = Settings.from_sources(str(env_file))

    assert settings.api_base == "https://ru.api.inimatic.com"


def test_settings_from_sources_env_api_base_overrides_node_root_base_url(tmp_path, monkeypatch):
    base_dir = tmp_path / "base"
    base_dir.mkdir(exist_ok=True)
    (base_dir / "node.yaml").write_text(
        yaml.safe_dump(
            {
                "subnet_id": "sn_test",
                "root": {"base_url": "https://ru.api.inimatic.com"},
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"ADAOS_BASE_DIR={base_dir}\nADAOS_API_BASE=https://custom-root.example\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("ADAOS_API_BASE", raising=False)

    settings = Settings.from_sources(str(env_file))

    assert settings.api_base == "https://custom-root.example"


def test_root_http_client_from_settings_prefers_root_settings_base_url():
    settings = SimpleNamespace(
        api_base="https://api.inimatic.com",
        root_settings=SimpleNamespace(base_url="https://ru.api.inimatic.com"),
    )

    client = RootHttpClient.from_settings(settings)

    assert client.base_url == "https://ru.api.inimatic.com"


def test_runtime_environment_normalizes_unknown_values_to_prod():
    assert normalize_env_type("staging") == "prod"
