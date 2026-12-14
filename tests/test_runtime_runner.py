from __future__ import annotations

import importlib
import os
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from adaos.skills import runtime_runner as runtime_runner_module
from adaos.sdk.core import decorators as sdk_decorators
from adaos.services import skills_loader_importlib as skills_loader_module


def test_per_invocation_load_timings_are_correlated_not_global(tmp_path):
    root = tmp_path / "timing_skill"
    (root / "handlers").mkdir(parents=True)
    (root / "handlers" / "main.py").write_text("def ping():\n    return {'ok': True}\n", encoding="utf-8")
    timings = {}
    with runtime_runner_module.capture_skill_call_timings(timings):
        assert runtime_runner_module.execute_tool(root, module="handlers.main", attr="ping", payload={}) == {"ok": True}
    assert set(timings) == {
        "module_lock_ms",
        "module_load_ms",
        "runner_admission_ms",
        "handler_setup_ms",
        "handler_invoke_ms",
        "handler_invoke_cpu_ms",
        "handler_invoke_off_cpu_ms",
    }
    assert all(value >= 0 for value in timings.values())
    assert timings["handler_invoke_off_cpu_ms"] == pytest.approx(
        max(0, timings["handler_invoke_ms"] - timings["handler_invoke_cpu_ms"]),
    )
    previous = dict(timings)
    runtime_runner_module.execute_tool(root, module="handlers.main", attr="ping", payload={})
    assert timings == previous


def test_prioritize_import_paths_does_not_resolve_unrelated_entries(tmp_path, monkeypatch):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    original_resolve = Path.resolve
    resolved = []

    def resolve(path, *args, **kwargs):
        resolved.append(path)
        return original_resolve(path, *args, **kwargs)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "path", ["", "./first", str(second), "unrelated.zip", "absent"])
    monkeypatch.setattr(Path, "resolve", resolve)
    runtime_runner_module._prioritize_import_paths([first, second, first])
    assert sys.path == [str(first), str(second), "", "unrelated.zip", "absent"]
    assert resolved == [first, second, first]


def _write_skill(root: Path, name: str, marker: str) -> Path:
    skill_dir = root / name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "handlers" / "main.py").write_text(
        "def get_snapshot(**kwargs):\n"
        f"    return {{'skill': '{name}', 'marker': '{marker}', 'kwargs': dict(kwargs)}}\n",
        encoding="utf-8",
    )
    return skill_dir


def _write_bare_tool_skill(root: Path, name: str) -> Path:
    skill_dir = root / name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "handlers" / "main.py").write_text(
        "from adaos.sdk.core.decorators import tool\n\n"
        "@tool\n"
        "def detach_link(node_id=None, target_node_id=None, webspace_id=None):\n"
        "    return {\n"
        "        'node_id': node_id,\n"
        "        'target_node_id': target_node_id,\n"
        "        'webspace_id': webspace_id,\n"
        "    }\n\n"
        "@tool\n"
        "def refresh_snapshot(webspace_id=None):\n"
        "    return {'webspace_id': webspace_id}\n\n"
        "@tool\n"
        "def ping():\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    return skill_dir


def _write_skill_with_service_helper(root: Path, name: str, marker: str) -> Path:
    skill_dir = root / name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "service").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "service" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "service" / "helper.py").write_text(f"MARKER = '{marker}'\n", encoding="utf-8")
    (skill_dir / "handlers" / "main.py").write_text(
        "from service.helper import MARKER\n\n"
        "def get_snapshot(**kwargs):\n"
        "    return {'marker': MARKER}\n",
        encoding="utf-8",
    )
    return skill_dir


def _write_skill_with_shared_package_name(root: Path, name: str, marker: str) -> Path:
    skill_dir = root / name
    (skill_dir / "handlers").mkdir(parents=True, exist_ok=True)
    (skill_dir / "research").mkdir(parents=True, exist_ok=True)
    (skill_dir / "handlers" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "research" / "__init__.py").write_text("", encoding="utf-8")
    (skill_dir / "research" / "local.py").write_text(f"MARKER = '{marker}'\n", encoding="utf-8")
    (skill_dir / "handlers" / "main.py").write_text(
        "from research.local import MARKER\n\n"
        "def get_snapshot():\n"
        "    return {'marker': MARKER}\n",
        encoding="utf-8",
    )
    return skill_dir


def test_execute_tool_isolates_generic_handlers_main_between_skills(tmp_path: Path) -> None:
    alpha = _write_skill(tmp_path, "alpha_skill", "alpha")
    beta = _write_skill(tmp_path, "beta_skill", "beta")

    before = {key: sys.modules[key] for key in list(sys.modules.keys()) if key == "handlers" or key.startswith("handlers.")}
    try:
        first = runtime_runner_module.execute_tool(alpha, module="handlers.main", attr="get_snapshot", payload={"city": "Berlin"})
        second = runtime_runner_module.execute_tool(beta, module="handlers.main", attr="get_snapshot", payload={"city": "Moscow"})
    finally:
        for key in list(sys.modules.keys()):
            if key == "handlers" or key.startswith("handlers."):
                sys.modules.pop(key, None)
        sys.modules.update(before)

    assert first["skill"] == "alpha_skill"
    assert second["skill"] == "beta_skill"
    assert second["marker"] == "beta"


def test_execute_tool_allows_parent_package_to_reexport_lifecycle_hook(
    tmp_path: Path,
) -> None:
    skill_dir = tmp_path / "lifecycle_skill"
    handlers = skill_dir / "handlers"
    handlers.mkdir(parents=True)
    (handlers / "__init__.py").write_text(
        "from .main import dispose\n",
        encoding="utf-8",
    )
    (handlers / "main.py").write_text(
        "def dispose(reason=None, **_kwargs):\n"
        "    return {'status': 'ok', 'reason': reason}\n",
        encoding="utf-8",
    )

    result = runtime_runner_module.execute_tool(
        skill_dir,
        module="handlers.main",
        attr="dispose",
        payload={"reason": "slot_switch"},
    )

    assert result == {"status": "ok", "reason": "slot_switch"}


def test_execute_tool_reuses_active_subscription_module_for_lifecycle_state(tmp_path: Path) -> None:
    skill_dir = tmp_path / "stateful_skill"
    handler = skill_dir / "handlers" / "main.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "STATE = {'active': 0}\n"
        "def start_worker():\n"
        "    STATE['active'] += 1\n"
        "def drain(**_kwargs):\n"
        "    previous = STATE['active']\n"
        "    STATE['active'] = 0\n"
        "    return {'previous': previous, 'active': STATE['active']}\n",
        encoding="utf-8",
    )
    before_sources = dict(skills_loader_module._LOADED_HANDLER_SOURCES)
    before_modules = dict(sys.modules)
    before_snapshots = dict(runtime_runner_module._SKILL_SOURCE_SNAPSHOTS)
    try:
        loader = object.__new__(skills_loader_module.ImportlibSkillsLoader)
        loader._load_handler(handler)
        loaded = skills_loader_module.loaded_handler_module_for_path(handler)
        assert loaded is not None
        loaded.start_worker()

        result = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="drain",
            payload={"reason": "test"},
        )

        assert result == {"previous": 1, "active": 0}
        assert loaded.STATE == {"active": 0}
    finally:
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.clear()
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.update(before_snapshots)
        skills_loader_module._LOADED_HANDLER_SOURCES.clear()
        skills_loader_module._LOADED_HANDLER_SOURCES.update(before_sources)
        for key in list(sys.modules):
            if key not in before_modules:
                sys.modules.pop(key, None)
        sys.modules.update(before_modules)


def test_execute_tool_does_not_reuse_active_module_after_source_drift(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "drifting_skill", "loaded")
    handler = skill_dir / "handlers" / "main.py"
    before_sources = dict(skills_loader_module._LOADED_HANDLER_SOURCES)
    before_modules = dict(sys.modules)
    before_snapshots = dict(runtime_runner_module._SKILL_SOURCE_SNAPSHOTS)
    try:
        loader = object.__new__(skills_loader_module.ImportlibSkillsLoader)
        loader._load_handler(handler)
        loaded = skills_loader_module.loaded_handler_module_for_path(handler)
        assert loaded is not None
        assert loaded.get_snapshot()["marker"] == "loaded"

        handler.write_text(
            "def get_snapshot(**kwargs):\n"
            "    return {'skill': 'drifting_skill', 'marker': 'changed', 'kwargs': dict(kwargs)}\n",
            encoding="utf-8",
        )
        future = time.time() + 2
        os.utime(handler, (future, future))

        result = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
        )

        assert result["marker"] == "changed"
        assert skills_loader_module.loaded_handler_module_for_path(handler) is None
    finally:
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.clear()
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.update(before_snapshots)
        skills_loader_module._LOADED_HANDLER_SOURCES.clear()
        skills_loader_module._LOADED_HANDLER_SOURCES.update(before_sources)
        for key in list(sys.modules):
            if key not in before_modules:
                sys.modules.pop(key, None)
        sys.modules.update(before_modules)


def test_execute_tool_isolates_same_named_local_packages_between_skills(tmp_path: Path) -> None:
    alpha = _write_skill_with_shared_package_name(tmp_path, "alpha_skill", "alpha")
    beta = _write_skill_with_shared_package_name(tmp_path, "beta_skill", "beta")
    tracked_prefixes = ("handlers", "research", "_adaos_runtime.alpha_skill", "_adaos_runtime.beta_skill")
    before_modules = {
        key: sys.modules[key]
        for key in list(sys.modules.keys())
        if key.startswith(tracked_prefixes)
    }
    before_path = list(sys.path)
    try:
        first = runtime_runner_module.execute_tool(
            alpha, module="handlers.main", attr="get_snapshot", payload={}
        )
        second = runtime_runner_module.execute_tool(
            beta, module="handlers.main", attr="get_snapshot", payload={}
        )
        first_again = runtime_runner_module.execute_tool(
            alpha, module="handlers.main", attr="get_snapshot", payload={}
        )
    finally:
        sys.path[:] = before_path
        for key in list(sys.modules.keys()):
            if key.startswith(tracked_prefixes):
                sys.modules.pop(key, None)
        sys.modules.update(before_modules)

    assert first["marker"] == "alpha"
    assert second["marker"] == "beta"
    assert first_again["marker"] == "alpha"


def test_execute_tool_reloads_skill_modules_when_source_changes(tmp_path: Path) -> None:
    skill_dir = _write_skill_with_service_helper(tmp_path, "delta_skill", "one")

    first = runtime_runner_module.execute_tool(skill_dir, module="handlers.main", attr="get_snapshot", payload={})

    helper = skill_dir / "service" / "helper.py"
    helper.write_text("MARKER = 'two'\n", encoding="utf-8")
    future = time.time() + 2
    os.utime(helper, (future, future))

    second = runtime_runner_module.execute_tool(skill_dir, module="handlers.main", attr="get_snapshot", payload={})

    assert first["marker"] == "one"
    assert second["marker"] == "two"


def test_execute_tool_reuses_prepared_import_context_for_immutable_revision(
    tmp_path: Path, monkeypatch
) -> None:
    skill_dir = _write_skill(tmp_path, "immutable_skill", "one")
    monotonic = [100.0]
    monkeypatch.setattr(
        runtime_runner_module.time, "monotonic", lambda: monotonic[0]
    )
    purge_calls = 0
    module_load_calls = 0
    original_purge = runtime_runner_module._purge_conflicting_local_modules
    original_module_load = runtime_runner_module._load_skill_module

    def counted_purge(skill_path: Path) -> None:
        nonlocal purge_calls
        purge_calls += 1
        original_purge(skill_path)

    def counted_module_load(skill_path: Path, module_name: str):
        nonlocal module_load_calls
        module_load_calls += 1
        return original_module_load(skill_path, module_name)

    monkeypatch.setattr(
        runtime_runner_module,
        "_purge_conflicting_local_modules",
        counted_purge,
    )
    monkeypatch.setattr(
        runtime_runner_module,
        "_load_skill_module",
        counted_module_load,
    )
    previous_context = runtime_runner_module._PREPARED_IMPORT_CONTEXT
    runtime_runner_module._PREPARED_IMPORT_CONTEXT = None
    try:
        first = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:one",
        )
        second = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:one",
        )
        monotonic[0] += runtime_runner_module._PREPARED_MODULE_CACHE_TTL_SECONDS + 1.0
        third = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:one",
        )
    finally:
        runtime_runner_module._PREPARED_IMPORT_CONTEXT = previous_context

    assert first["marker"] == "one"
    assert second["marker"] == "one"
    assert third["marker"] == "one"
    assert purge_calls == 1
    assert module_load_calls == 2


def test_execute_tool_reuses_revisioned_module_across_intervening_skill(
    tmp_path: Path, monkeypatch
) -> None:
    first_skill = _write_skill(tmp_path, "first_revisioned_skill", "first")
    second_skill = _write_skill(tmp_path, "second_revisioned_skill", "second")
    monotonic = [100.0]
    monkeypatch.setattr(runtime_runner_module.time, "monotonic", lambda: monotonic[0])
    load_counts: dict[str, int] = {}
    original_module_load = runtime_runner_module._load_skill_module

    def counted_module_load(skill_path: Path, module_name: str):
        key = skill_path.name
        load_counts[key] = load_counts.get(key, 0) + 1
        return original_module_load(skill_path, module_name)

    monkeypatch.setattr(runtime_runner_module, "_load_skill_module", counted_module_load)
    previous_context = runtime_runner_module._PREPARED_IMPORT_CONTEXT
    runtime_runner_module._PREPARED_IMPORT_CONTEXT = None
    try:
        first = runtime_runner_module.execute_tool(
            first_skill,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:first",
        )
        second = runtime_runner_module.execute_tool(
            second_skill,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:second",
        )
        first_again = runtime_runner_module.execute_tool(
            first_skill,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:first",
        )
    finally:
        runtime_runner_module._PREPARED_IMPORT_CONTEXT = previous_context

    assert first["marker"] == "first"
    assert second["marker"] == "second"
    assert first_again["marker"] == "first"
    assert load_counts == {
        "first_revisioned_skill": 1,
        "second_revisioned_skill": 1,
    }


def test_execute_tool_revision_change_reloads_even_with_preserved_mtime(tmp_path: Path) -> None:
    skill_dir = _write_skill(tmp_path, "revisioned_skill", "one")
    handler = skill_dir / "handlers" / "main.py"
    original_mtime_ns = handler.stat().st_mtime_ns
    previous_context = runtime_runner_module._PREPARED_IMPORT_CONTEXT
    runtime_runner_module._PREPARED_IMPORT_CONTEXT = None
    try:
        first = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:one",
        )
        handler.write_text(
            "def get_snapshot(**kwargs):\n"
            "    return {'skill': 'revisioned_skill', 'marker': 'two', 'kwargs': dict(kwargs)}\n",
            encoding="utf-8",
        )
        os.utime(handler, ns=(original_mtime_ns, original_mtime_ns))
        second = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
            source_revision="sha256:two",
        )
    finally:
        runtime_runner_module._PREPARED_IMPORT_CONTEXT = previous_context

    assert first["marker"] == "one"
    assert second["marker"] == "two"


def test_execute_tool_does_not_reuse_stale_skill_module_across_slot_paths(tmp_path: Path) -> None:
    slot_a = tmp_path / "slots" / "A" / "src" / "skills"
    slot_b = tmp_path / "slots" / "B" / "src" / "skills"
    first_slot = _write_skill(slot_a, "redevice_settings", "old-slot")
    second_slot = _write_skill(slot_b, "redevice_settings", "new-slot")

    tracked_prefixes = ("skills.redevice_settings", "redevice_settings", "handlers")
    before_modules = {
        key: sys.modules[key]
        for key in list(sys.modules.keys())
        if key == "skills" or key.startswith(tracked_prefixes)
    }
    before_snapshots = dict(runtime_runner_module._SKILL_SOURCE_SNAPSHOTS)
    try:
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.clear()
        first = runtime_runner_module.execute_tool(
            first_slot,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
        )
        second = runtime_runner_module.execute_tool(
            second_slot,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
        )
    finally:
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.clear()
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.update(before_snapshots)
        for key in list(sys.modules.keys()):
            if key == "skills" or key.startswith(tracked_prefixes):
                sys.modules.pop(key, None)
        sys.modules.update(before_modules)

    assert first["marker"] == "old-slot"
    assert second["marker"] == "new-slot"


def test_execute_tool_uses_exact_active_slot_when_old_skills_package_is_loaded(tmp_path: Path) -> None:
    slot_a = tmp_path / "slots" / "A" / "src"
    slot_b = tmp_path / "slots" / "B" / "src"
    (slot_a / "skills").mkdir(parents=True, exist_ok=True)
    (slot_a / "skills" / "__init__.py").write_text("", encoding="utf-8")
    _write_skill(slot_a / "skills", "builder_skill", "old-slot")
    new_skill = _write_skill(slot_b / "skills", "builder_skill", "new-slot")

    tracked_prefixes = ("skills", "builder_skill", "handlers", "_adaos_runtime.builder_skill")
    before_modules = {
        key: sys.modules[key]
        for key in list(sys.modules.keys())
        if key == "skills" or key.startswith(tracked_prefixes)
    }
    before_path = list(sys.path)
    before_snapshots = dict(runtime_runner_module._SKILL_SOURCE_SNAPSHOTS)
    try:
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.clear()
        for key in list(sys.modules.keys()):
            if key == "skills" or key.startswith(tracked_prefixes):
                sys.modules.pop(key, None)
        sys.path.insert(0, str(slot_a))
        old_module = importlib.import_module("skills.builder_skill.handlers.main")
        assert old_module.get_snapshot()["marker"] == "old-slot"

        current = runtime_runner_module.execute_tool(
            new_skill,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
        )
    finally:
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.clear()
        runtime_runner_module._SKILL_SOURCE_SNAPSHOTS.update(before_snapshots)
        sys.path[:] = before_path
        for key in list(sys.modules.keys()):
            if key == "skills" or key.startswith(tracked_prefixes):
                sys.modules.pop(key, None)
        sys.modules.update(before_modules)

    assert current["marker"] == "new-slot"


def test_execute_tool_supports_bare_tool_decorator(tmp_path: Path) -> None:
    skill_dir = _write_bare_tool_skill(tmp_path, "gamma_skill")

    before = {key: sys.modules[key] for key in list(sys.modules.keys()) if key == "handlers" or key.startswith("handlers.")}
    try:
        detach_result = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="detach_link",
            payload={
                "node_id": "node-a",
                "target_node_id": "node-b",
                "webspace_id": "ws-1",
                "_meta": {
                    "webspace_id": "ws-1",
                    "target_node_id": "node-b",
                },
            },
        )
        refresh_result = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="refresh_snapshot",
            payload={
                "webspace_id": "ws-2",
                "_meta": {
                    "webspace_id": "ws-2",
                },
            },
        )
        ping_result = runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="ping",
            payload={
                "_meta": {
                    "webspace_id": "ws-3",
                },
            },
        )
    finally:
        for key in list(sys.modules.keys()):
            if key == "handlers" or key.startswith("handlers."):
                sys.modules.pop(key, None)
        sys.modules.update(before)

    assert detach_result == {
        "node_id": "node-a",
        "target_node_id": "node-b",
        "webspace_id": "ws-1",
    }
    assert refresh_result == {
        "webspace_id": "ws-2",
    }
    assert ping_result == {
        "ok": True,
    }


def test_execute_tool_discards_a_partially_imported_skill_module(tmp_path: Path) -> None:
    skill_dir = tmp_path / "recoverable_skill"
    (skill_dir / "handlers").mkdir(parents=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "import builtins\n"
        "from adaos.sdk.core.decorators import subscribe\n"
        "@subscribe('test.partial_import')\n"
        "def on_event(_event): return None\n"
        "if not getattr(builtins, '_adaos_runtime_allow_test_import', False):\n"
        "    raise RuntimeError('first import fails')\n"
        "def get_snapshot():\n"
        "    return {'ok': True}\n",
        encoding="utf-8",
    )
    marker = "_adaos_runtime_allow_test_import"
    before = getattr(__import__("builtins"), marker, None)
    had_before = hasattr(__import__("builtins"), marker)
    try:
        with pytest.raises(RuntimeError, match="first import fails"):
            runtime_runner_module.execute_tool(
                skill_dir,
                module="handlers.main",
                attr="get_snapshot",
                payload={},
            )
        synthetic_prefix = f"_adaos_runtime.{skill_dir.name}."
        assert not any(
            str(getattr(fn, "__module__", "")).startswith(synthetic_prefix)
            for _topic, fn in sdk_decorators.subscriptions
        )
        setattr(__import__("builtins"), marker, True)

        assert runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={},
        ) == {"ok": True}
    finally:
        if had_before:
            setattr(__import__("builtins"), marker, before)
        else:
            delattr(__import__("builtins"), marker)


def test_execute_tool_does_not_leak_handler_declarations(tmp_path: Path) -> None:
    skill_dir = tmp_path / "declaration_skill"
    handler = skill_dir / "handlers" / "main.py"
    handler.parent.mkdir(parents=True)
    handler.write_text(
        "from adaos.sdk.core.decorators import subscribe, tool\n"
        "@subscribe('test.execution_only')\n"
        "def on_event(_event): return None\n"
        "@tool('read_state', side_effects='none')\n"
        "def read_state(_payload=None): return {'ok': True}\n",
        encoding="utf-8",
    )
    snapshot = sdk_decorators._registry_snapshot()
    try:
        assert runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="read_state",
            payload={},
        ) == {"ok": True}

        synthetic_prefix = f"_adaos_runtime.{skill_dir.name}."
        assert not any(
            str(getattr(fn, "__module__", "")).startswith(synthetic_prefix)
            for _topic, fn in sdk_decorators.subscriptions
        )
        assert not any(name.startswith(synthetic_prefix) for name in sdk_decorators.tools_registry)
    finally:
        sdk_decorators._restore_registry_snapshot(snapshot)


def test_execute_tool_serializes_concurrent_first_imports(tmp_path: Path) -> None:
    skill_dir = tmp_path / "concurrent_skill"
    (skill_dir / "handlers").mkdir(parents=True)
    (skill_dir / "handlers" / "main.py").write_text(
        "import time\n"
        "time.sleep(0.15)\n"
        "def get_snapshot(value=None):\n"
        "    return {'value': value}\n",
        encoding="utf-8",
    )
    start = threading.Barrier(2)

    def invoke(value: int) -> dict[str, int]:
        start.wait(timeout=2)
        return runtime_runner_module.execute_tool(
            skill_dir,
            module="handlers.main",
            attr="get_snapshot",
            payload={"value": value},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(invoke, (1, 2)))

    assert sorted(item["value"] for item in results) == [1, 2]


@pytest.mark.parametrize("regular_package", [True, False])
def test_relative_helpers_are_isolated_and_reload_after_source_change(tmp_path, regular_package):
    def create(name, value):
        root = tmp_path / name
        handlers = root / "handlers"
        handlers.mkdir(parents=True)
        if regular_package:
            (handlers / "__init__.py").write_text("INITIALIZED = True\n", encoding="utf-8")
        (root / "shared.py").write_text(f"VALUE = {value!r}\n", encoding="utf-8")
        (handlers / "helper.py").write_text("from ..shared import VALUE\n", encoding="utf-8")
        (handlers / "main.py").write_text(
            "from .helper import VALUE as EAGER\n"
            "def read():\n"
            "    from . import helper\n"
            "    return EAGER, helper.VALUE\n", encoding="utf-8")
        return root
    alpha, beta = create("relative_alpha", "alpha"), create("relative_beta", "beta")
    def invoke(root):
        return runtime_runner_module.execute_tool(root, module="handlers.main", attr="read", payload={})
    assert invoke(alpha) == ("alpha", "alpha")
    assert invoke(beta) == ("beta", "beta")
    assert invoke(alpha) == ("alpha", "alpha")
    if regular_package:
        assert sys.modules[runtime_runner_module._skill_namespace(alpha) + ".handlers"].INITIALIZED
    (alpha / "shared.py").write_text("VALUE = 'changed'\n", encoding="utf-8")
    future = time.time() + 2
    os.utime(alpha / "shared.py", (future, future))
    assert invoke(alpha) == ("changed", "changed")
    assert invoke(beta) == ("beta", "beta")


def test_absolute_namespace_helpers_do_not_resolve_to_another_skill(tmp_path):
    def create(name, value):
        root = tmp_path / name
        (root / "handlers").mkdir(parents=True)
        (root / "handlers" / "helper.py").write_text(f"VALUE = {value!r}\n", encoding="utf-8")
        (root / "handlers" / "main.py").write_text(
            "from handlers.helper import VALUE\ndef read(): return VALUE\n", encoding="utf-8")
        return root
    alpha, beta = create("namespace_alpha", "alpha"), create("namespace_beta", "beta")
    for root, expected in ((alpha, "alpha"), (beta, "beta"), (alpha, "alpha")):
        assert runtime_runner_module.execute_tool(root, module="handlers.main", attr="read", payload={}) == expected
def test_module_file_containment_is_lexical_and_boundary_safe(tmp_path: Path) -> None:
    skill = tmp_path / "skill"
    inside = skill / "handlers" / "main.py"
    sibling = tmp_path / "skill-other" / "handlers" / "main.py"

    assert runtime_runner_module._module_file_is_under(
        type("Module", (), {"__file__": str(inside)})(),
        skill,
    ) is True
    assert runtime_runner_module._module_file_is_under(
        type("Module", (), {"__file__": str(sibling)})(),
        skill,
    ) is False
