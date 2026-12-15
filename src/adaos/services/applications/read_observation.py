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


def observe_read(operation: str):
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
                emit = _log.info if elapsed >= 100 else _log.debug
                emit("application management read operation=%s total_ms=%.3f failed=%s phase_thread_cpu_ms=%s phases_ms=%s",
                     operation, elapsed, failed, cpu_phases, phases)
        return measured
    return decorate
