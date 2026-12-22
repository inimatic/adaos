"""Phase timings for management reads, independent of result caching."""

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import logging
import time


_log = logging.getLogger("adaos.applications.reads")
_phases: ContextVar[tuple[dict[str, float], dict[str, float]] | None] = ContextVar(
    "application_read_phases", default=None,
)
_timing_destination: ContextVar[tuple[dict[str, float], str] | None] = ContextVar(
    "application_read_timing_destination", default=None,
)


@contextmanager
def collect_read_timings(timing_sink: dict[str, float] | None, *, prefix: str):
    """Include completed owner reads in an enclosing operation's timing record."""
    if timing_sink is None:
        yield
        return
    token = _timing_destination.set((timing_sink, prefix))
    try:
        yield
    finally:
        _timing_destination.reset(token)


@contextmanager
def read_phase(name: str, *, measure_thread_cpu: bool = False):
    timing = _phases.get()
    if timing is None:
        yield
        return
    phases, cpu_phases = timing
    started = time.perf_counter()
    cpu_started = time.thread_time() if measure_thread_cpu else None
    try:
        yield
    finally:
        phases[name] = round(phases.get(name, 0.0) + (time.perf_counter() - started) * 1000, 3)
        if cpu_started is not None:
            cpu_phases[name] = round(cpu_phases.get(name, 0.0) + (time.thread_time() - cpu_started) * 1000, 3)


def observe_read(operation: str, *, log: bool = True):
    """Log cold work as well as warm work; never record inputs or payloads."""
    def decorate(function):
        @wraps(function)
        def measured(*args, **kwargs):
            phases: dict[str, float] = {}
            cpu_phases: dict[str, float] = {}
            token = _phases.set((phases, cpu_phases))
            started = time.perf_counter()
            failed = True
            try:
                result = function(*args, **kwargs)
                failed = False
                return result
            finally:
                elapsed = (time.perf_counter() - started) * 1000
                _phases.reset(token)
                destination = _timing_destination.get()
                if destination is not None:
                    timing_sink, prefix = destination
                    for category, values in (("", {"total": elapsed, **phases}), ("thread_cpu.", cpu_phases)):
                        for phase, duration in values.items():
                            key = f"{prefix}.{operation}.{category}{phase}"
                            timing_sink[key] = round(timing_sink.get(key, 0.0) + duration, 3)
                if log:
                    emit = _log.info if elapsed >= 100 else _log.debug
                    emit("application management read operation=%s total_ms=%.3f failed=%s phase_thread_cpu_ms=%s phases_ms=%s",
                         operation, elapsed, failed, cpu_phases, phases)
        return measured
    return decorate
