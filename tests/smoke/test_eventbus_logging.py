# tests/smoke/test_eventbus_logging.py
from adaos.services.agent_context import get_ctx
from adaos.services.eventbus import emit


def test_emit_event():
    ctx = get_ctx()
    emit(ctx.bus, "demo.started", {"x": 1}, "smoke")
    assert (ctx.paths.logs_dir() / "core" / "adaos.log").is_file()
