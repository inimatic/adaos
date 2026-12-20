from __future__ import annotations

from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from adaos.ports.skill_context import CurrentSkill
from adaos.sdk.data import context as sdk_context
from adaos.services.skill.context import SkillContextService
from adaos.services.workspace_registry import write_workspace_registry


def test_background_callback_uses_captured_skill_revision_and_preview_data(tmp_path):
    from adaos.adapters.sdk.inproc_skill_context import InprocSkillContext
    from adaos.sdk.data.preview_binding import _bind_preview_data_binding, _preview_data_root_path
    from adaos.sdk.data.projections import get_projection_runtime
    from adaos.services.agent_context import get_ctx, use_ctx
    from adaos.services.execution.python_runtime import bind_python_runtime
    from adaos.services.scenario.projection_registry import ProjectionRegistry, bind_skill_projection_manifest

    owner = SimpleNamespace(
        paths=SimpleNamespace(state_dir=lambda: tmp_path / "state"), skill_ctx=InprocSkillContext(),
    )
    skill_dir = tmp_path / "dev" / "skills" / "weather_skill"
    preview_root = tmp_path / "test-data"
    registry = ProjectionRegistry()

    def manifest(path):
        return {"data_projections": [{"scope": "subnet", "slot": "weather.snapshot",
                                      "targets": [{"backend": "yjs", "path": path}]}]}

    registry.replace_skill_manifest("weather_skill", manifest("data/weather/work"))
    with use_ctx(owner):
        owner.skill_ctx.set_loaded("weather_skill", skill_dir)
        default = get_projection_runtime("weather_skill")
        with _bind_preview_data_binding({"_data_root": str(preview_root)}):
            with (
                bind_python_runtime(skill_dir, None, (), source_revision="first"),
                bind_skill_projection_manifest("weather_skill", manifest("data/weather/dev")),
            ):
                binding = sdk_context.capture_runtime_binding()
                loaded = get_projection_runtime("weather_skill")
            with bind_python_runtime(skill_dir, None, (), source_revision="second"):
                assert get_projection_runtime("weather_skill") is not loaded
        assert get_projection_runtime("weather_skill") is default
        owner.skill_ctx.set_loaded("weather_skill", tmp_path / "installed" / "skills" / "weather_skill")
        assert get_projection_runtime("weather_skill") is not default
        owner.skill_ctx.clear()

    def observe():
        target, = registry.resolve("subnet", "weather.snapshot")
        return (get_ctx(), sdk_context.get_current_skill().path, _preview_data_root_path(),
                get_projection_runtime("weather_skill"), target.path)

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(binding.run, observe).result() == (
            owner, skill_dir.resolve(), preview_root.resolve(), loaded, "data/weather/dev",
        )
        assert pool.submit(owner.skill_ctx.get).result() is None
        assert registry.resolve("subnet", "weather.snapshot")[0].path == "data/weather/work"


def test_dev_source_declaration_keeps_installed_receiver_patterns(tmp_path):
    from adaos.services.skill.declarations import (
        clear_runtime_skill_declarations, load_runtime_skill_declarations, runtime_skill_declarations_snapshot,
        runtime_stream_receiver_patterns,
    )

    name = "scoped_receiver_fixture"
    dev = tmp_path / "dev"
    try:
        load_runtime_skill_declarations(
            name, {"data_routes": [{"route": "stream", "receiver": "work.events"}]}, artifact_root=tmp_path / "work",
        )
        load_runtime_skill_declarations(
            name, {"data_routes": [{"route": "stream", "receiver": "dev.events"}]},
            artifact_root=dev, source_scoped=True,
        )
        assert runtime_stream_receiver_patterns(name) == ("work.events",)
        assert runtime_skill_declarations_snapshot(name, artifact_root=dev)["receiver_patterns"] == ("dev.events",)
    finally:
        clear_runtime_skill_declarations(name)


class _SkillCtx:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Path]] = []
        self.current = None

    def set(self, name: str, path: Path) -> bool:
        self.calls.append((name, path))
        if not path.exists():
            return False
        self.current = CurrentSkill(name=name, path=path)
        return True

    def set_loaded(self, name: str, path: Path, **kwargs) -> bool:
        self.calls.append((name, path))
        self.current = CurrentSkill(name=name, path=path, **kwargs)
        return True

    def clear(self) -> None:
        self.current = None

    def get(self):
        return self.current


class _ExplodingRepo:
    def get(self, name: str):
        raise AssertionError("skills_repo.get should not be used when registry metadata is available")


def test_set_current_skill_prefers_workspace_registry(tmp_path: Path):
    workspace = tmp_path / "workspace"
    skill_dir = workspace / "skills" / "weather_skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "skill.yaml").write_text("id: weather_skill\nversion: '1.0.0'\n", encoding="utf-8")

    write_workspace_registry(
        workspace,
        {
            "version": 1,
            "updated_at": "2026-04-18T00:00:00+00:00",
            "skills": [
                {
                    "kind": "skill",
                    "id": "weather_skill",
                    "name": "weather_skill",
                    "path": "skills/weather_skill",
                    "source": {"path": "skills/weather_skill", "manifest": "skills/weather_skill/skill.yaml"},
                }
            ],
            "scenarios": [],
        },
    )

    skill_ctx = _SkillCtx()
    service = SkillContextService(
        ctx=SimpleNamespace(
            paths=SimpleNamespace(workspace_dir=lambda: workspace),
            skill_ctx=skill_ctx,
            skills_repo=_ExplodingRepo(),
        )
    )

    assert service.set_current_skill("weather_skill") is True
    assert skill_ctx.calls == [("weather_skill", skill_dir.resolve())]


def test_use_current_skill_restores_outer_loaded_context(tmp_path: Path, monkeypatch) -> None:
    outer_dir = tmp_path / "outer"
    inner_dir = tmp_path / "inner"
    outer_dir.mkdir()
    inner_dir.mkdir()
    skill_ctx = _SkillCtx()
    outer = CurrentSkill(
        name="outer_skill",
        path=outer_dir,
        runtime_log_path=tmp_path / "outer.runtime.log",
    )
    skill_ctx.set_loaded(
        outer.name,
        outer.path,
        runtime_log_path=outer.runtime_log_path,
    )

    class _Service:
        def get_current_skill(self):
            return skill_ctx.get()

        def set_current_skill(self, name: str) -> bool:
            return skill_ctx.set_loaded(name, inner_dir)

        def restore_current_skill(self, current) -> bool:
            service = SkillContextService(ctx=SimpleNamespace(skill_ctx=skill_ctx))
            return service.restore_current_skill(current)

    monkeypatch.setattr(sdk_context, "_service", lambda: _Service())

    with sdk_context.use_current_skill("inner_skill") as pushed:
        assert pushed is True
        assert skill_ctx.get().name == "inner_skill"

    restored = skill_ctx.get()
    assert restored.name == "outer_skill"
    assert restored.path == outer_dir
    assert restored.runtime_log_path == tmp_path / "outer.runtime.log"


def test_use_current_skill_same_binding_is_noop(tmp_path: Path, monkeypatch) -> None:
    skill_dir = tmp_path / "weather_skill"
    skill_dir.mkdir()
    skill_ctx = _SkillCtx()
    skill_ctx.set_loaded("weather_skill", skill_dir)
    calls_before = list(skill_ctx.calls)

    service = SimpleNamespace(
        get_current_skill=skill_ctx.get,
        set_current_skill=lambda _name: (_ for _ in ()).throw(AssertionError("must not rebind")),
        restore_current_skill=lambda _current: (_ for _ in ()).throw(AssertionError("must not restore")),
    )
    monkeypatch.setattr(sdk_context, "_service", lambda: service)

    with sdk_context.use_current_skill("weather_skill") as pushed:
        assert pushed is True

    assert skill_ctx.calls == calls_before
