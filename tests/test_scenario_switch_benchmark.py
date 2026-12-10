from types import SimpleNamespace

from tools import scenario_switch_benchmark as benchmark


def test_ready_noop_does_not_wait_for_a_rebuild_that_was_skipped(monkeypatch):
    monkeypatch.setattr(benchmark, "_materialization", lambda *args, **kwargs: {
        "materialization": {"current_scenario": "applications", "ready": True},
        "rebuild": {"status": "ready", "pending": False, "started_at": 1, "finished_at": 2},
    })
    result = benchmark._wait_ready("http://localhost", "token", webspace="test",
        target="applications", request_id="nav:noop", since_epoch=100, timeout_s=1, poll_interval_s=.01,
        allow_existing=True)
    assert result["timeout"] is False
    assert result["polls"] == 1
    assert result["existing_materialization"] is True
    assert result["server_rebuild_ms"] is None
    assert result["server_accept_to_finish_ms"] is None


def test_new_switch_cannot_pass_with_a_stale_rebuild(monkeypatch):
    snapshots = iter([
        {"materialization": {"current_scenario": "applications", "ready": True},
         "rebuild": {"status": "ready", "request_id": "nav:other", "scenario_id": "applications", "finished_at": 101}},
        {"materialization": {"current_scenario": "applications", "ready": False},
         "rebuild": {"status": "ready", "request_id": "nav:new", "scenario_id": "applications", "finished_at": 101}},
        {"materialization": {"current_scenario": "applications", "ready": True},
         "rebuild": {"status": "ready", "request_id": "nav:new", "scenario_id": "applications", "started_at": 100, "finished_at": 101}},
    ])
    monkeypatch.setattr(benchmark, "_materialization", lambda *args, **kwargs: next(snapshots))
    result = benchmark._wait_ready("http://localhost", "token", webspace="test",
        target="applications", request_id="nav:new", since_epoch=100, timeout_s=1, poll_interval_s=.01)
    assert result["timeout"] is False
    assert result["polls"] == 3
    assert result["existing_materialization"] is False
    assert result["server_rebuild_ms"] == 1000


def test_noop_still_waits_for_the_requested_ready_projection(monkeypatch):
    snapshots = iter([
        {"materialization": {"current_scenario": "other", "ready": True}},
        {"materialization": {"current_scenario": "applications", "ready": False}},
        {"materialization": {"current_scenario": "applications", "ready": True}},
    ])
    monkeypatch.setattr(benchmark, "_materialization", lambda *args, **kwargs: next(snapshots))
    result = benchmark._wait_ready("http://localhost", "token", webspace="test",
        target="applications", request_id="nav:noop", since_epoch=100, timeout_s=1, poll_interval_s=.01,
        allow_existing=True)
    assert result["timeout"] is False
    assert result["polls"] == 3


def test_terminal_failure_belongs_to_the_exact_switch(monkeypatch):
    snapshots = iter([
        {"rebuild": {"request_id": "nav:other", "scenario_id": "applications", "status": "failed"}},
        {"rebuild": {"request_id": "nav:new", "scenario_id": "applications", "status": "failed",
                     "pending": False, "error": "scenario_switch_timeout"}},
    ])
    monkeypatch.setattr(benchmark, "_materialization", lambda *args, **kwargs: next(snapshots))
    result = benchmark._wait_ready("http://localhost", "token", webspace="test",
        target="applications", request_id="nav:new", since_epoch=100, timeout_s=1, poll_interval_s=.01)
    assert result["timeout"] is False and result["failed"] is True
    assert result["reason"] == "scenario_switch_timeout" and result["polls"] == 2


def test_rejected_navigation_does_not_poll_for_readiness(monkeypatch):
    monkeypatch.setattr(benchmark, "_find_listening_pid", lambda port: None)
    monkeypatch.setattr(benchmark, "_materialization", lambda *args, **kwargs: {})
    monkeypatch.setattr(benchmark, "_request", lambda *args, **kwargs: {
        "ok": False, "accepted": False, "error": "scenario_not_found",
    })
    monkeypatch.setattr(benchmark, "_wait_ready", lambda *args, **kwargs: (_ for _ in ()).throw(
        AssertionError("rejected switch must not poll")))
    args = SimpleNamespace(base_url="http://localhost:8777", token="token", webspace="test",
        memory_port=0, memory_pid=0, request_source="test", timeout=1, label="test",
        sequence=["missing"], restore_current=True, cooldown=0, poll_timeout=1, poll_interval=.01)
    report = benchmark.run(args)
    assert report["actions"][0]["ready_wait"]["reason"] == "switch_rejected"


def test_cli_reports_rejected_navigation_as_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(benchmark, "run", lambda args: {"actions": [{
        "post": {"ok": False, "accepted": False, "error": "scenario_not_found"},
        "ready_wait": {"skipped": True},
    }]})
    monkeypatch.setattr("sys.argv", ["scenario_switch_benchmark", "--out", str(tmp_path / "report.json")])
    assert benchmark.main() == 1


def test_cold_gate_rejects_materialization_cache_and_shared_core_cache():
    for resolver in ({"source": "materialization_cache"}, {"cache_hit": True},
                     {"cache_hit": False, "core_cache_hit": True}):
        assert benchmark._cache_temperature({"ready_wait": {"rebuild": {"resolver": resolver}}}) == "warm"
    assert benchmark._cache_temperature({}) == "unknown"
    assert benchmark._cache_temperature({"ready_wait": {"rebuild": {
        "resolver": {"cache_hit": False, "core_cache_hit": False},
    }}}) == "cold"


def test_require_cold_does_not_pass_a_fast_existing_projection(monkeypatch, tmp_path):
    monkeypatch.setattr(benchmark, "run", lambda args: {"actions": [{
        "post": {"ok": True, "accepted": True},
        "ready_wait": {"existing_materialization": True, "elapsed_ms": 1},
    }]})
    monkeypatch.setattr("sys.argv", ["scenario_switch_benchmark", "--require-resolver-miss", "--out", str(tmp_path / "report.json")])
    assert benchmark.main() == 1


def test_switch_cohorts_exclude_noops_and_keep_memory_disk_and_failure_separate():
    def action(source, elapsed):
        return {"target": "applications", "post": {"accepted": True}, "post_duration_ms": 10,
            "ready_wait": {"timeout": False, "elapsed_ms": elapsed, "rebuild": {"resolver": {
                "source": "materialization_cache", "materialization_cache_source": source,
            }}}}

    values = [action("memory", 20), action("memory", 40), action("disk", 80),
              {"post": {"accepted": True}, "ready_wait": {"existing_materialization": True}},
              {"post": {"accepted": True}, "ready_wait": {"failed": True}},
              {"post": {"accepted": False}, "ready_wait": {"skipped": True}}]
    summary = benchmark._switch_cohorts(values)
    assert summary["measure"] == "command_to_core_ready_ms"
    assert summary["process_source_temperature"] == "unproven"
    assert summary["noops"] == 1 and summary["failures"] == 2
    cohorts = {row["materialized_payload_source"]: row for row in summary["cohorts"]}
    assert cohorts["memory"]["count"] == 2 and cohorts["memory"]["p50_ms"] == 40
    assert cohorts["memory"]["p95_ms"] == 50 and cohorts["disk"]["p95_ms"] == 90
