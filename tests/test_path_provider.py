"""Tests covering path resolution helpers exposed through the global context."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from adaos.adapters.fs.path_provider import PathProvider
from adaos.sdk.data import fs as sdk_fs
from adaos.services.agent_context import get_ctx
from adaos.services.settings import Settings


class _Config:
    subnet_id = "sn_path_test"


class _Ctx:
    config = _Config()


def test_path_provider_locales_base_dir(tmp_path):
    settings = Settings.from_sources().with_overrides(base_dir=tmp_path / "adaos-test", profile="test")
    provider = PathProvider(settings)

    expected = (Path(settings.base_dir).expanduser().resolve() / "i18n")
    assert provider.locales_base_dir() == expected
    assert provider.skills_locales_dir() == expected
    assert provider.scenarios_locales_dir() == expected


def test_path_provider_workspace_layout(tmp_path):
    settings = Settings.from_sources().with_overrides(base_dir=tmp_path / "adaos-test", profile="test")
    provider = PathProvider(settings)

    base = Path(settings.base_dir).expanduser().resolve()
    assert provider.workspace_dir() == base / "workspace"
    assert provider.skills_workspace_dir() == base / "workspace" / "skills"
    assert provider.scenarios_workspace_dir() == base / "workspace" / "scenarios"
    assert provider.skills_cache_dir() == base / "skills"
    assert provider.scenarios_cache_dir() == base / "scenarios"
    # Compatibility aliases
    assert provider.skills_dir() == provider.skills_workspace_dir()
    assert provider.scenarios_dir() == provider.scenarios_workspace_dir()


def test_path_provider_resolves_base_only_once(tmp_path, monkeypatch):
    settings = Settings.from_sources().with_overrides(base_dir=tmp_path / "adaos-test", profile="test")
    provider = PathProvider(settings)

    monkeypatch.setattr(
        Path,
        "resolve",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("child path must remain lexical")),
    )

    assert provider.workspace_dir() == provider.base / "workspace"
    assert provider.skills_workspace_dir() == provider.base / "workspace" / "skills"
    assert provider.repo_root() == provider.package_dir.parents[1]
    assert provider.skill_runtime_log_path("demo") == provider.base / "logs" / "service.demo.runtime.log"


def test_temporary_storage_is_created_on_demand(tmp_path, monkeypatch):
    provider = PathProvider(tmp_path / "adaos-test")
    provider.ensure_tree()

    assert not provider.cache_dir().exists()
    assert not provider.tmp_dir().exists()

    monkeypatch.setattr(sdk_fs, "require_ctx", lambda _: SimpleNamespace(paths=provider))
    path = sdk_fs.save_bytes("sample.bin", b"sample")
    assert path == provider.tmp_dir() / "sample.bin"
    assert path.read_bytes() == b"sample"


def test_path_provider_dev_dir_uses_attached_config_subnet_when_settings_is_empty(tmp_path):
    settings = Settings.from_sources().with_overrides(base_dir=tmp_path / "adaos-test", profile="test")
    settings = replace(settings, subnet_id=None)
    provider = PathProvider(settings)
    provider.ctx = _Ctx()

    base = Path(settings.base_dir).expanduser().resolve()
    assert provider.dev_dir() == base / "dev" / "sn_path_test"
    assert provider.dev_scenarios_dir() == base / "dev" / "sn_path_test" / "scenarios"


def test_agent_context_exposes_locales_from_provider():
    ctx = get_ctx()

    base_locales = Path(ctx.paths.locales_base_dir())
    assert base_locales == Path(ctx.paths.skills_locales_dir())
    assert base_locales == Path(ctx.paths.scenarios_locales_dir())

    # ensure the directory lives under the base dir from the context
    assert base_locales.parent == Path(ctx.paths.base_dir())
