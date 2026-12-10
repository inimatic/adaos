from __future__ import annotations

import json
import logging
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from adaos.adapters.fs.path_provider import PathProvider
from adaos.adapters.sdk.inproc_skill_context import InprocSkillContext
from adaos.services.agent_context import clear_ctx, set_ctx
from adaos.services.logging import (
    _parse_hide_rules,
    append_rotating_json_lines,
    configure_skill_module_logging,
    logging_queue_snapshot,
    setup_logging,
)
from adaos.services.root_mcp.logs import list_local_logs
from adaos.services.policy.application import bind_application, clear_application
from adaos.services.skill.service_supervisor import ServiceSkillSupervisor
from adaos.services.ui_runtime_diagnostics import ingest_ui_runtime_diagnostics
import adaos.services.ui_runtime_diagnostics as ui_runtime_diagnostics


def test_ui_runtime_json_lines_are_rotated_and_bounded(tmp_path: Path) -> None:
    path = tmp_path / "ui-runtime.jsonl"
    path.write_text("x" * 128, encoding="utf-8")

    append_rotating_json_lines(
        path,
        [{"code": "runtime.warning", "message": "bounded"}],
        max_bytes=64,
        backup_count=2,
    )

    assert path.with_name("ui-runtime.jsonl.1").read_text(encoding="utf-8") == "x" * 128
    assert json.loads(path.read_text(encoding="utf-8"))["message"] == "bounded"


def test_transport_debug_noise_is_suppressed_by_default(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_LOG_HIDE", raising=False)
    monkeypatch.delenv("ADAOS_LOG_TRANSPORT_DEBUG", raising=False)

    rules = dict(_parse_hide_rules())

    assert rules["aiortc"] == logging.WARNING
    assert rules["aioice"] == logging.WARNING
    assert rules["httpcore"] == logging.INFO


def test_transport_debug_noise_can_be_explicitly_enabled(monkeypatch) -> None:
    monkeypatch.delenv("ADAOS_LOG_HIDE", raising=False)
    monkeypatch.setenv("ADAOS_LOG_TRANSPORT_DEBUG", "1")

    assert _parse_hide_rules() == []


def test_local_log_content_search_is_bounded_paginated_and_cursor_scoped(
    tmp_path: Path,
) -> None:
    log_path = tmp_path / "events.log"
    log_path.write_text(
        "unrelated\nNeedle first\nmore context\nneedle second\n",
        encoding="utf-8",
    )

    first = list_local_logs(
        category="events",
        logs_dir=tmp_path,
        query="NEEDLE",
        page_size=1,
    )
    search = first["content_search"]
    assert [item["text"] for item in search["matches"]] == ["needle second"]
    assert search["has_more"] is True
    assert search["next_cursor"]
    assert "tail" not in first["items"][0]
    assert "path" not in first["items"][0]
    assert "path" not in search["matches"][0]

    second = list_local_logs(
        category="events",
        logs_dir=tmp_path,
        query="needle",
        cursor=search["next_cursor"],
        page_size=1,
    )
    assert [item["text"] for item in second["content_search"]["matches"]] == [
        "Needle first"
    ]
    assert second["content_search"]["has_more"] is False

    with pytest.raises(ValueError, match="invalid_log_search_cursor"):
        list_local_logs(
            category="adaos",
            logs_dir=tmp_path,
            query="needle",
            cursor=search["next_cursor"],
            page_size=1,
        )


def test_local_log_content_search_returns_context_around_match(tmp_path: Path) -> None:
    prefix = "p" * 5000
    suffix = "s" * 5000
    (tmp_path / "events.log").write_text(
        f"{prefix}diagnostic-needle{suffix}\n",
        encoding="utf-8",
    )

    payload = list_local_logs(
        category="events",
        logs_dir=tmp_path,
        query="diagnostic-needle",
        page_size=1,
    )

    match = payload["content_search"]["matches"][0]
    assert "diagnostic-needle" in match["text"]
    assert len(match["text"]) == 1024
    assert match["text_start"] > 0
    assert match["text_truncated"] is True


def test_local_log_read_rejects_paths_outside_managed_directory(tmp_path: Path) -> None:
    payload = list_local_logs(
        category="events",
        logs_dir=tmp_path,
        file="../events.log",
    )

    assert payload["available"] is False
    assert payload["error"] == "path_outside_logs_dir"
    assert payload["items"] == []


def test_application_logs_survive_slot_changes_and_keep_release_identity(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    skill_context = InprocSkillContext()
    ctx = SimpleNamespace(paths=paths, skill_ctx=skill_context, application_log_identity=("media", "1.3.2"))
    set_ctx(ctx)
    try:
        for slot in ("A", "B"):
            source = tmp_path / "slots" / slot / "example"
            source.mkdir(parents=True)
            assert skill_context.set("example", source)
            current = skill_context.get()
            log = current.runtime_log_path
            assert log.parent == paths.logs_dir() / "applications/media/1.3.2/example"
            append_rotating_json_lines(log, [{"slot": slot}])
        assert [json.loads(line)["slot"] for line in log.read_text(encoding="utf-8").splitlines()] == ["A", "B"]

        supervisor = ServiceSkillSupervisor.__new__(ServiceSkillSupervisor)
        supervisor._ctx = ctx
        supervisor._application_services = {"example": {
            "ADAOS_APPLICATION_ID": "media", "ADAOS_APPLICATION_RELEASE_VERSION": "1.3.2",
        }}
        assert supervisor._service_log_path("example", None).parent == log.parent

        ctx.application_log_identity = None
        bind_application({
            "application_id": "media", "application_release_version": "1.3.3",
            "component_ref": "skill:example",
        })
        assert skill_context.set("example", source)
        assert skill_context.get().runtime_log_path.parent == paths.logs_dir() / "applications/media/1.3.3/example"
        payload = list_local_logs(category="skills", logs_dir=paths.logs_dir(), query="slot")
        assert payload["items"][0]["rel"] == "applications/media/1.3.2/example/service.example.runtime.log"
        assert payload["content_search"]["matches"][0]["rel"] == payload["items"][0]["rel"]
    finally:
        clear_application()
        skill_context.clear()
        clear_ctx()


@pytest.mark.asyncio
async def test_ui_runtime_diagnostics_resolves_log_paths_off_event_loop(tmp_path: Path, monkeypatch) -> None:
    main_thread_id = threading.get_ident()
    path_threads: list[int] = []

    def _log_path(skill_id: str) -> Path:
        path_threads.append(threading.get_ident())
        return tmp_path / f"{skill_id}.jsonl"

    monkeypatch.setattr(ui_runtime_diagnostics, "_log_path_for_skill", _log_path)
    result = await ingest_ui_runtime_diagnostics(
        {
            "webspace_id": "desktop",
            "events": [
                {
                    "level": "warning",
                    "source": "ui.modal",
                    "code": "modal.not_found",
                    "message": "Modal missing.",
                    "skillId": "browsers_skill",
                }
            ],
        }
    )

    assert result["accepted"] == 1
    assert path_threads and all(thread_id != main_thread_id for thread_id in path_threads)


@pytest.mark.asyncio
async def test_ui_diagnostics_resolve_ready_plain_attribution_once_after_filtering(monkeypatch, tmp_path):
    owner = threading.get_ident()
    lookups = []
    records = []

    def materialized(webspace_id):
        assert threading.get_ident() != owner
        lookups.append(webspace_id)
        return {"scenario_id": "desktop", "application": {"modals": {"modal-1": {"originSkill": "example_skill"}}}}

    def append(batch):
        assert threading.get_ident() != owner
        records.extend(batch)

    monkeypatch.setattr(ui_runtime_diagnostics, "_materialized_attribution", materialized)
    monkeypatch.setattr(ui_runtime_diagnostics, "_append_records", append)
    noisy = {"level": "info", "source": "ui.runtime_debug", "code": "render.ok", "message": "noise", "modalId": "modal-1"}
    useful = {"level": "warning", "source": "ui.modal", "code": "modal.failure", "message": "failure", "modalId": "modal-1", "currentScenario": "desktop"}
    result = await ingest_ui_runtime_diagnostics({"webspace_id": "desktop", "events": [noisy] * 5})
    assert result["accepted"] == 0 and lookups == []
    result = await ingest_ui_runtime_diagnostics({"webspace_id": "desktop", "events": [useful] * 30})
    assert result["accepted"] == 30 and lookups == ["desktop"]
    assert {skill for skill, _record in records} == {"example_skill"}
    result = await ingest_ui_runtime_diagnostics({"webspace_id": "desktop", "events": [{**useful, "currentScenario": "other"}]})
    assert result["events"][0]["skill_id"] == "__ui_runtime__"


@pytest.mark.asyncio
async def test_ui_runtime_diagnostics_write_skill_scoped_log_and_mcp_can_read_it(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    set_ctx(SimpleNamespace(paths=paths, skill_ctx=InprocSkillContext()))
    try:
        result = await ingest_ui_runtime_diagnostics(
            {
                "webspace_id": "desktop",
                "events": [
                    {
                        "level": "warning",
                        "source": "ui.modal",
                        "code": "modal.not_found",
                        "message": "Modal missing.",
                        "skillId": "browsers_skill",
                        "details": {
                            "requestedId": "browser_link_settings_modal",
                            "browser_identity": {
                                "device_id": "dev-browser-1",
                                "browser_family": "Chrome",
                                "os_name": "Windows",
                                "form_factor": "Desktop",
                            },
                            "runtime_debug": {
                                "session_id": "brs-1",
                                "tab_id": "tab-1",
                                "details": {"client_attempt_id": "cyws-1"},
                            },
                        },
                    }
                ],
            }
        )
        assert result["accepted"] == 1

        log_path = paths.skill_ui_diagnostics_log_path("browsers_skill")
        assert log_path.exists()
        line = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
        assert line["skill_id"] == "browsers_skill"
        assert line["code"] == "modal.not_found"
        assert line["webspace_id"] == "desktop"
        assert line["browser_device_id"] == "dev-browser-1"
        assert line["browser_family"] == "Chrome"
        assert line["browser_os_name"] == "Windows"
        assert line["browser_form_factor"] == "Desktop"
        assert line["browser_session_id"] == "brs-1"
        assert line["browser_tab_id"] == "tab-1"
        assert line["client_yws_attempt_id"] == "cyws-1"

        payload = list_local_logs(
            category="skills",
            skill="browsers_skill",
            logs_dir=paths.logs_dir(),
            lines=5,
        )
        assert [item["name"] for item in payload["items"]] == ["service.browsers_skill.ui_runtime.log"]
    finally:
        clear_ctx()


@pytest.mark.asyncio
async def test_ui_runtime_diagnostics_preserve_unattributed_fallback_log_name(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    set_ctx(SimpleNamespace(paths=paths, skill_ctx=InprocSkillContext()))
    try:
        result = await ingest_ui_runtime_diagnostics(
            {
                "webspace_id": "desktop",
                "events": [
                    {
                        "level": "warning",
                        "source": "ui.modal",
                        "code": "modal.missing_id",
                        "message": "Cannot open modal: modal id is missing.",
                        "details": {"options": {"nodeId": "node-1"}},
                    }
                ],
            }
        )
        assert result["accepted"] == 1

        log_path = paths.skill_ui_diagnostics_log_path("__ui_runtime__")
        assert log_path.name == "service.__ui_runtime__.ui_runtime.log"
        assert log_path.exists()
        line = json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])
        assert line["skill_id"] == "__ui_runtime__"
        assert line["code"] == "modal.missing_id"
    finally:
        clear_ctx()


@pytest.mark.asyncio
async def test_ui_runtime_diagnostics_drop_noisy_runtime_debug_events(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    set_ctx(SimpleNamespace(paths=paths, skill_ctx=InprocSkillContext()))
    try:
        result = await ingest_ui_runtime_diagnostics(
            {
                "webspace_id": "desktop",
                "events": [
                    {
                        "level": "debug",
                        "source": "ui.runtime_debug",
                        "code": "webio.event",
                        "message": "webio.event",
                        "details": {
                            "runtime_debug": {
                                "kind": "webio.event",
                                "session_id": "brs-1",
                                "tab_id": "tab-1",
                                "details": {
                                    "receiver": "slideshow_skill.session",
                                    "topic": "webio.stream.desktop.slideshow_skill.session",
                                },
                            }
                        },
                    },
                    {
                        "level": "info",
                        "source": "ui.runtime_debug",
                        "code": "webio.subscribe",
                        "message": "webio.subscribe",
                        "details": {
                            "runtime_debug": {
                                "kind": "webio.subscribe",
                                "session_id": "brs-1",
                                "tab_id": "tab-1",
                                "details": {"receiver": "voice_chat.messages"},
                            }
                        },
                    },
                    {
                        "level": "info",
                        "source": "ui.runtime_debug",
                        "code": "yjs.provider.status",
                        "message": "yjs.provider.status",
                        "details": {
                            "runtime_debug": {
                                "kind": "yjs.provider.status",
                                "session_id": "brs-1",
                                "tab_id": "tab-1",
                                "details": {"path": "yws", "status": "connected"},
                            }
                        },
                    },
                    {
                        "level": "debug",
                        "source": "ui.runtime_debug",
                        "code": "runtime_debug.cursor",
                        "message": "runtime_debug.cursor",
                        "details": {"runtime_debug_cursor": {"latest_seq": 42}},
                    },
                ],
            }
        )
        assert result["accepted"] == 1

        log_path = paths.skill_ui_diagnostics_log_path("__ui_runtime__")
        lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        assert [line["code"] for line in lines] == ["runtime_debug.cursor"]
    finally:
        clear_ctx()


@pytest.mark.asyncio
async def test_ui_runtime_diagnostics_deduplicates_stable_runtime_debug_cursors(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    set_ctx(SimpleNamespace(paths=paths, skill_ctx=InprocSkillContext()))
    ui_runtime_diagnostics._CURSOR_DEDUP.clear()
    try:
        cursor_event = {
            "level": "debug",
            "source": "ui.runtime_debug",
            "code": "runtime_debug.cursor",
            "message": "runtime_debug.cursor",
            "currentScenario": "prompt_engineer_scenario",
            "details": {
                "runtime_debug_cursor": {
                    "session_id": "brs-1",
                    "tab_id": "tab-1",
                    "latest_seq": 42,
                    "yjs_status": {"state": "green", "reason": "ready"},
                    "yjs_channel_guarantee": {
                        "state": "green",
                        "reason": "channel_guarantee_ready",
                        "runtime": {"connectionState": "connected", "currentPath": "webrtc_data:yjs"},
                    },
                }
            },
        }
        result = await ingest_ui_runtime_diagnostics(
            {"webspace_id": "desktop", "events": [cursor_event, cursor_event]}
        )
        assert result["accepted"] == 1

        result = await ingest_ui_runtime_diagnostics(
            {"webspace_id": "desktop", "events": [cursor_event]}
        )
        assert result["accepted"] == 0

        log_path = paths.skill_ui_diagnostics_log_path("__ui_runtime__")
        lines = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        assert [line["code"] for line in lines] == ["runtime_debug.cursor"]
    finally:
        ui_runtime_diagnostics._CURSOR_DEDUP.clear()
        clear_ctx()


def test_skill_context_logs_route_to_skill_runtime_log_not_platform_log(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    skill_ctx = InprocSkillContext()
    set_ctx(SimpleNamespace(paths=paths, skill_ctx=skill_ctx))
    adaos_logger = logging.getLogger("adaos")
    previous_handlers = list(adaos_logger.handlers)
    previous_level = adaos_logger.level
    previous_propagate = adaos_logger.propagate
    logger = setup_logging(paths, level="DEBUG")
    try:
        assert skill_ctx.set("demo_skill", skill_dir)
        logging.getLogger("adaos.demo.skill").warning("skill-only")
        skill_ctx.clear()
        logging.getLogger("adaos.demo.platform").warning("platform")
        for handler in logger.handlers:
            handler.flush()

        platform_log = paths.logs_dir() / "core" / "adaos.log"
        skill_log = paths.skill_runtime_log_path("demo_skill")
        assert "platform" in platform_log.read_text(encoding="utf-8")
        assert "skill-only" not in platform_log.read_text(encoding="utf-8")
        assert "skill-only" in skill_log.read_text(encoding="utf-8")
    finally:
        for handler in list(logger.handlers):
            handler.close()
        logger.handlers.clear()
        logger.handlers[:] = previous_handlers
        logger.setLevel(previous_level)
        logger.propagate = previous_propagate
        clear_ctx()


def test_trial_runtime_log_releases_workspace_and_retains_late_queue_records(tmp_path: Path) -> None:
    from adaos.services.applications.trial_runtime import TrialPaths
    from adaos.services.artifact_pipeline.storage import replace_with_retry
    from adaos.services.logging import SkillContextCaptureFilter, SkillContextLogRouter

    node_paths = PathProvider(tmp_path / "node")
    root = tmp_path / "trial"
    source = root / "skills" / "scan"
    source.mkdir(parents=True)
    paths = TrialPaths(SimpleNamespace(paths=node_paths), root)
    skill_ctx = InprocSkillContext()
    ctx = SimpleNamespace(paths=paths, skill_ctx=skill_ctx, application_log_identity=("media", "1.2.3"))
    router = SkillContextLogRouter(node_paths, level=logging.DEBUG)
    try:
        set_ctx(ctx)
        assert skill_ctx.set("scan", source)
        log_path = skill_ctx.get().runtime_log_path
        record = logging.makeLogRecord({"name": "adaos.scan", "levelno": logging.INFO, "msg": "scan checkpoint"})
        SkillContextCaptureFilter().filter(record)
        assert record.adaos_skill_log_root == str(root)
        skill_ctx.clear()
        clear_ctx()
        router.handle(record)
        assert not router._handlers
        archived = tmp_path / "archive"
        replace_with_retry(root, archived, attempts=1)
        record.msg = "scan stopped"
        router.handle(record)
        assert not root.exists()
        evidence = (archived / log_path.relative_to(root)).read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["msg"] for line in evidence] == ["scan checkpoint"]
        late_log, = (node_paths.logs_dir() / "detached").glob("*/" + log_path.relative_to(root).as_posix())
        assert json.loads(late_log.read_text(encoding="utf-8"))["msg"] == "scan stopped"
    finally:
        router.close()
        skill_ctx.clear()
        clear_ctx()


def test_skill_exception_capture_avoids_traceback_formatter_and_cross_thread_frames(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    skill_dir = tmp_path / "skill"
    skill_dir.mkdir()
    skill_ctx = InprocSkillContext()
    set_ctx(SimpleNamespace(paths=paths, skill_ctx=skill_ctx))
    logger = setup_logging(paths, level="DEBUG")
    monkeypatch.setattr(
        logging.Formatter,
        "formatException",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("queued exception must not retain or format traceback objects")
        ),
    )
    configure_skill_module_logging("adaos_skill_slow_logging_test")
    skill_logger = logging.getLogger("adaos_skill_slow_logging_test")
    try:
        assert skill_ctx.set("demo_skill", skill_dir)
        try:
            raise RuntimeError("slow traceback source")
        except RuntimeError:
            skill_logger.warning("deferred traceback", exc_info=True)
        for handler in logger.handlers:
            handler.flush()

        records = [
            json.loads(line)
            for line in paths.skill_runtime_log_path("demo_skill").read_text(encoding="utf-8").splitlines()
        ]
        captured = next(item for item in records if item.get("msg") == "deferred traceback")
        assert captured["exception"]["type"] == "RuntimeError"
        assert captured["exception"]["message"] == "slow traceback source"
        assert captured["exception"]["frames"][-1]["function"].startswith("test_skill_exception_capture")
        snapshot = logging_queue_snapshot()
        assert snapshot["configured"] is True
        assert snapshot["enqueued_total"] >= 1
        assert snapshot["dropped_total"] == 0
    finally:
        for handler in logger.handlers:
            handler.flush()
        skill_ctx.clear()
        clear_ctx()


def test_logging_queue_survives_output_handler_failure(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    logger = setup_logging(paths, level="DEBUG")
    queue_handler = logger.handlers[0]
    listener = queue_handler._listener
    output_handler = listener.handlers[0]
    original_handle = output_handler.handle
    failed = False

    def fail_once(record: logging.LogRecord) -> bool:
        nonlocal failed
        if not failed:
            failed = True
            raise OSError("synthetic log sink failure")
        return original_handle(record)

    output_handler.handle = fail_once
    try:
        logger.info("first record triggers sink failure")
        logger.info("second record remains observable")
        queue_handler.flush()

        snapshot = logging_queue_snapshot()
        assert snapshot["listener_alive"] is True
        assert snapshot["listener_failure_total"] == 1
        assert snapshot["last_listener_failure"]["error_type"] == "OSError"
        assert "second record remains observable" in (paths.logs_dir() / "core" / "adaos.log").read_text(encoding="utf-8")
    finally:
        output_handler.handle = original_handle


def test_setup_logging_removes_direct_output_handlers(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    root_logger = logging.getLogger()
    direct_root = logging.StreamHandler()
    direct_library = logging.StreamHandler()
    library_logger = logging.getLogger("test.direct.library")
    root_logger.addHandler(direct_root)
    library_logger.handlers[:] = [direct_library]
    library_logger.propagate = False

    logger = setup_logging(paths, level="DEBUG")
    queue_handler = logger.handlers[0]

    assert root_logger.handlers == [queue_handler]
    assert library_logger.handlers == [queue_handler]
    assert logging_queue_snapshot()["unsafe_direct_handlers"] == []


def test_logging_queue_redirects_handlers_added_after_setup(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    logger = setup_logging(paths, level="DEBUG")
    queue_handler = logger.handlers[0]
    library_logger = logging.getLogger("test.direct.late")
    direct_path = tmp_path / "late-direct.log"
    before = int(logging_queue_snapshot()["redirected_direct_handler_total"])

    library_logger.addHandler(logging.FileHandler(direct_path, encoding="utf-8"))
    library_logger.warning("record after direct handler attempt")
    queue_handler.flush()

    snapshot = logging_queue_snapshot()
    assert library_logger.handlers == [queue_handler]
    assert library_logger.propagate is False
    assert snapshot["redirected_direct_handler_total"] == before + 1
    assert snapshot["recent_direct_handler_redirects"][-1]["logger"] == "test.direct.late"
    assert snapshot["recent_direct_handler_redirects"][-1]["handler"] == "FileHandler"
    assert snapshot["unsafe_direct_handlers"] == []
    assert not direct_path.exists() or direct_path.read_text(encoding="utf-8") == ""


def test_scenario_logs_use_shared_nonblocking_listener(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    set_ctx(SimpleNamespace(paths=paths, settings=SimpleNamespace(scenario_log_level="INFO")))
    logger = setup_logging(paths, level="DEBUG")
    queue_handler = logger.handlers[0]
    try:
        from adaos.sdk.core.logging import setup_scenario_logger

        scenario_logger, log_path = setup_scenario_logger("demo_scenario")
        scenario_logger.info("scenario record")
        queue_handler.flush()

        assert scenario_logger.handlers == [queue_handler]
        assert json.loads(log_path.read_text(encoding="utf-8").splitlines()[-1])["msg"] == "scenario record"
        assert logging_queue_snapshot()["unsafe_direct_handlers"] == []
    finally:
        clear_ctx()


def test_logging_queue_restarts_unexpectedly_stopped_listener(tmp_path: Path) -> None:
    paths = PathProvider(tmp_path)
    paths.ensure_tree()
    logger = setup_logging(paths, level="DEBUG")
    queue_handler = logger.handlers[0]
    listener = queue_handler._listener
    listener.enqueue_sentinel()
    listener._thread.join(timeout=2.0)
    assert listener._thread.is_alive() is False

    logger.info("record after listener restart")
    queue_handler.flush()

    snapshot = logging_queue_snapshot()
    assert snapshot["listener_alive"] is True
    assert snapshot["listener_restart_total"] == 1
    assert "record after listener restart" in (paths.logs_dir() / "core" / "adaos.log").read_text(encoding="utf-8")
