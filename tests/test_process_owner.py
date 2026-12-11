from __future__ import annotations

import os

import psutil
import pytest

from adaos.services.process_owner import observe_process_owner


def test_native_owner_requires_same_process_creation():
    current = psutil.Process(os.getpid())
    identity = {"pid": current.pid, "create_time": current.create_time()}
    live = observe_process_owner(identity)
    assert live.state == "live" and live.process.pid == current.pid
    replaced = observe_process_owner({**identity, "create_time": identity["create_time"] - 60})
    assert replaced.state == "replaced" and replaced.process is None


@pytest.mark.parametrize("value", [None, {}, {"pid": 0, "create_time": 1}, {"pid": 1, "create_time": float("nan")},
                                   {"pid": 1, "create_time": float("inf")}, {"pid": "bad", "create_time": 1}])
def test_unqualified_owner_is_not_proven_exit(value):
    observed = observe_process_owner(value)
    assert observed.state == "unqualified" and observed.process is None


def test_unavailable_os_observation_is_distinct_from_exit(monkeypatch):
    def unavailable(pid):
        raise psutil.AccessDenied(pid)
    monkeypatch.setattr(psutil, "Process", unavailable)
    observed = observe_process_owner({"pid": 1, "create_time": 100})
    assert observed.state == "unavailable" and observed.process is None
