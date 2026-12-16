# src\adaos\adapters\db\sqlite_store.py
# соединение SQLite (SQLite) + простое KV (SQLiteKV)
from __future__ import annotations

from contextlib import closing
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Final

from adaos.ports import KV, SQL
from adaos.ports.paths import PathProvider
from . import sqlite_metrology as metrology

_DB_FILE = "adaos.db"
_MAX_IDLE_READERS = 4
_log = logging.getLogger("adaos.sqlite")
_SQLITE_DIAGNOSTICS_LOCK = threading.RLock()
_SQLITE_WRITE_GATES_LOCK = threading.RLock()
_SQLITE_WRITE_GATES: dict[str, "_WriteGate"] = {}
_ACTIVE_CONNECTIONS: dict[int, dict[str, Any]] = {}
_SQLITE_DIAGNOSTICS: dict[str, Any] = {
    "connections_opened_total": 0,
    "connections_closed_total": 0,
    "max_active_connections": 0,
    "slow_connection_total": 0,
    "lock_error_total": 0,
    "write_statement_total": 0,
    "write_gate_wait_total": 0,
    "write_gate_slow_wait_total": 0,
    "last_write_gate_wait": None,
    "last_lock_error": "",
    "last_lock_error_at": None,
    "last_lock_caller": "",
    "last_slow_connection": None,
}


def _connection_caller(depth: int = 2) -> str:
    try:
        frame = sys._getframe(depth)
        module = str(frame.f_globals.get("__name__") or "")
        function = str(frame.f_code.co_name or "")
        return f"{module}.{function}:{frame.f_lineno}"
    except Exception:
        return "unknown"


def _callsite_chain(depth: int = 2) -> tuple[str, ...]:
    """Bounded, source-only context: don't retain frames, arguments or locals."""
    chain = []
    try:
        frame = sys._getframe(depth)
        for _ in range(12):
            if frame is None or len(chain) >= 4:
                break
            module = str(frame.f_globals.get("__name__") or "")
            if module != "contextlib":
                chain.append(f"{module}.{frame.f_code.co_qualname}:{frame.f_lineno}"[:256])
            frame = frame.f_back
    except (AttributeError, ValueError):
        pass
    return tuple(chain)


def _measurement_caller(depth: int = 2) -> str:
    try:
        frame = sys._getframe(depth)
        return f"{frame.f_globals.get('__name__', '')}.{frame.f_code.co_qualname}:{frame.f_lineno}"[:256]
    except (ValueError, AttributeError):
        return "unknown"


def _sqlite_busy_or_locked(error: BaseException | None) -> bool:
    if not isinstance(error, sqlite3.Error):
        return False
    code = getattr(error, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xff) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
    )


def _sqlite_connection_warn_s() -> float:
    try:
        return max(0.0, float(os.getenv("ADAOS_SQLITE_CONNECTION_WARN_S", "2.0") or "2.0"))
    except (TypeError, ValueError):
        return 2.0


def _statement_kind(statement: Any) -> str:
    token = str(statement or "").lstrip().split(None, 1)
    return token[0].upper()[:24] if token else "UNKNOWN"


def _register_connection(con: sqlite3.Connection, *, caller: str) -> None:
    connection_id = id(con)
    opened_at = time.time()
    with _SQLITE_DIAGNOSTICS_LOCK:
        _ACTIVE_CONNECTIONS[connection_id] = {
            "connection_id": connection_id,
            "caller": caller,
            "thread_id": threading.get_ident(),
            "thread_name": threading.current_thread().name,
            "opened_at": opened_at,
            "last_statement_kind": "",
            "last_statement_at": None,
            "current_statement_kind": "",
            "current_statement_started_at": None,
            "in_transaction": False,
            "write_transaction_started_at": None,
            "write_gate_wait_started_at": None,
            "write_gate_acquired_at": None,
            "measurement": getattr(con, "_adaos_measurement", None),
            "reusable_reader": getattr(con, "_adaos_reusable_reader", False),
        }
        _SQLITE_DIAGNOSTICS["connections_opened_total"] = int(
            _SQLITE_DIAGNOSTICS.get("connections_opened_total") or 0
        ) + 1
        _SQLITE_DIAGNOSTICS["max_active_connections"] = max(
            int(_SQLITE_DIAGNOSTICS.get("max_active_connections") or 0),
            len(_ACTIVE_CONNECTIONS),
        )


def _is_write_statement(kind: str) -> bool:
    return kind in {
        "ALTER",
        "BEGIN",
        "CREATE",
        "DELETE",
        "DROP",
        "INSERT",
        "REINDEX",
        "REPLACE",
        "UPDATE",
        "VACUUM",
    }


def _sqlite_write_gate_warn_s() -> float:
    try:
        return max(0.0, float(os.getenv("ADAOS_SQLITE_WRITE_GATE_WARN_S", "0.1") or "0.1"))
    except (TypeError, ValueError):
        return 0.1


def _sqlite_process_write_gate_timeout_s() -> float:
    try:
        timeout_s = float(
            os.getenv("ADAOS_SQLITE_PROCESS_WRITE_GATE_TIMEOUT_S", "120.0") or "120.0"
        )
    except Exception:
        timeout_s = 120.0
    return max(1.0, min(900.0, timeout_s))


def _try_lock_file(handle: Any) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        return

    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(handle: Any) -> None:
    handle.seek(0)
    if os.name == "nt":
        import msvcrt

        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


class _WriteGate:
    def __init__(self, database_path: Path) -> None:
        self._thread_lock = threading.RLock()
        self._lock_path = database_path.with_name(f"{database_path.name}.write.lock")
        self._waiter_dir = database_path.with_name(f"{database_path.name}.write.waiters")
        self._owner_thread_id: int | None = None
        self._depth = 0
        self._handle: Any | None = None
        self._measured_span: metrology.GateSpan | None = None

    def measured_span_for_current_thread(self) -> metrology.GateSpan | None:
        span = self._measured_span
        if span is not None and self._owner_thread_id == threading.get_ident() and span.pid == os.getpid():
            return span
        return None

    @staticmethod
    def _process_is_alive(pid: int) -> bool:
        if pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if os.name == "nt":
            import ctypes

            process_query_limited_information = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                process_query_limited_information,
                False,
                pid,
            )
            if not handle:
                return False
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except (PermissionError, OSError):
            return True
        return True

    def _waiter_path(self) -> Path:
        self._waiter_dir.mkdir(parents=True, exist_ok=True)
        return self._waiter_dir / (
            f"{time.time_ns():020d}-{os.getpid():010d}-{uuid.uuid4().hex}.waiter"
        )

    def _first_live_waiter(self) -> Path | None:
        try:
            waiters = sorted(self._waiter_dir.glob("*.waiter"), key=lambda item: item.name)
        except OSError:
            return None
        for waiter in waiters:
            try:
                pid = int(waiter.name.split("-", 2)[1])
            except (IndexError, ValueError):
                pid = 0
            if self._process_is_alive(pid):
                return waiter
            try:
                waiter.unlink()
            except OSError:
                pass
        return None

    def acquire(self, *, timeout_s: float | None = None,
                attempt: metrology.GateAttempt | None = None) -> None:
        # A navigation's bounded SQLite busy_timeout must also bound the
        # application's own writer gate, including the in-process FIFO wait.
        # Other durability paths retain their existing wait/serialization rules.
        deadline = None if timeout_s is None else time.monotonic() + max(0.0, timeout_s)
        if attempt is not None:
            holder = self._measured_span
            if holder is not None and holder.pid == os.getpid() and holder.thread_id != threading.get_ident():
                attempt.observed_local_holder = holder.observation()
            thread_started_ns = time.perf_counter_ns()
        if deadline is None:
            self._thread_lock.acquire()
        elif not self._thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
            if attempt is not None:
                attempt.finished_ns = time.perf_counter_ns()
                attempt.thread_wait_ns = attempt.finished_ns - thread_started_ns
                attempt.outcome = "thread_timeout"
            raise sqlite3.OperationalError("database is locked: timed out waiting for the AdaOS thread write gate")
        if attempt is not None:
            attempt.thread_wait_ns = time.perf_counter_ns() - thread_started_ns
            attempt.phase = "gate_process_admission"
            process_started_ns = time.perf_counter_ns()
        handle = None
        waiter_path = None
        try:
            thread_id = threading.get_ident()
            if self._owner_thread_id == thread_id:
                self._depth += 1
                if attempt is not None:
                    attempt.reentrant = True
                    attempt.finished_ns = time.perf_counter_ns()
                    attempt.span = self._measured_span
                    if attempt.span is not None:
                        attempt.span.add_attempt(attempt)
                return

            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            handle = self._lock_path.open("a+b")
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()

            # flock does not promise fair wakeups. A busy runtime can otherwise
            # release and immediately reacquire the database lock forever while
            # a migration process starves. The ordered waiter files establish a
            # cross-process FIFO before contenders enter the kernel lock.
            waiter_path = self._waiter_path()
            waiter_path.touch(exist_ok=False)
            process_timeout_s = _sqlite_process_write_gate_timeout_s()
            process_deadline = time.monotonic() + process_timeout_s
            if deadline is not None:
                process_deadline = min(process_deadline, deadline)
            bounded_timeout = "database is locked: timed out waiting for the bounded AdaOS write gate"
            while True:
                if deadline is not None and time.monotonic() >= process_deadline:
                    raise sqlite3.OperationalError(bounded_timeout)
                first_waiter = self._first_live_waiter()
                if first_waiter == waiter_path:
                    if deadline is not None and time.monotonic() >= process_deadline:
                        raise sqlite3.OperationalError(bounded_timeout)
                    try:
                        _try_lock_file(handle)
                    except (BlockingIOError, OSError):
                        pass
                    else:
                        if attempt is not None:
                            acquired_ns = time.perf_counter_ns()
                            acquired_at_ns = time.time_ns()
                        try:
                            waiter_path.unlink()
                        except OSError:
                            pass
                        waiter_path = None
                        # The queue scan and kernel call can stall on a
                        # loaded host. An expired contender retires its
                        # handle through the same cleanup as a failed wait.
                        if deadline is not None and time.monotonic() >= process_deadline:
                            raise sqlite3.OperationalError(bounded_timeout)
                        self._owner_thread_id = thread_id
                        self._depth = 1
                        self._handle = handle
                        if attempt is not None:
                            attempt.finished_ns = acquired_ns
                            attempt.process_wait_ns = acquired_ns - process_started_ns
                            span = metrology.GateSpan(attempt, acquired_ns, acquired_at_ns)
                            attempt.span = span
                            self._measured_span = span
                            span.add_attempt(attempt)
                        return
                if time.monotonic() >= process_deadline:
                    raise sqlite3.OperationalError(
                        "database is locked: timed out waiting for the AdaOS process write gate "
                        f"after {process_timeout_s:.1f} seconds"
                    )
                time.sleep(0.025)
        except BaseException as exc:
            if attempt is not None:
                attempt.finished_ns = time.perf_counter_ns()
                attempt.process_wait_ns = attempt.finished_ns - process_started_ns
                attempt.outcome = (
                    "process_timeout" if isinstance(exc, sqlite3.OperationalError)
                    else "process_error"
                )
            if waiter_path is not None:
                try:
                    waiter_path.unlink()
                except OSError:
                    pass
            if handle is not None:
                handle.close()
            self._thread_lock.release()
            raise

    def release(self) -> None:
        span = None
        released = False
        try:
            if self._owner_thread_id != threading.get_ident() or self._depth <= 0:
                raise RuntimeError("SQLite write gate released by a non-owner thread")
            self._depth -= 1
            if self._depth == 0:
                span = self._measured_span
                self._measured_span = None
                handle = self._handle
                self._handle = None
                self._owner_thread_id = None
                if handle is not None:
                    try:
                        _unlock_file(handle)
                    finally:
                        handle.close()
            released = True
        finally:
            released_ns = time.perf_counter_ns() if span is not None else 0
            self._thread_lock.release()
            # Nothing is published under either writer lock.
            if span is not None:
                span.complete(released_ns, released=released)


def _write_gate_for_path(path: Path) -> _WriteGate:
    key = str(path.resolve())
    with _SQLITE_WRITE_GATES_LOCK:
        gate = _SQLITE_WRITE_GATES.get(key)
        if gate is None:
            gate = _WriteGate(path.resolve())
            _SQLITE_WRITE_GATES[key] = gate
        return gate


def _record_write_gate_wait_start(con: sqlite3.Connection, *, kind: str) -> None:
    now = time.time()
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.get(id(con))
        if row is not None:
            row["current_statement_kind"] = kind
            row["current_statement_started_at"] = now
            row["write_gate_wait_started_at"] = now


def _record_write_gate_acquired(
    con: sqlite3.Connection,
    *,
    kind: str,
    waited_s: float,
) -> None:
    now = time.time()
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.get(id(con))
        if row is not None:
            row["write_gate_wait_started_at"] = None
            row["write_gate_acquired_at"] = now
            caller = str(row.get("caller") or "unknown")
            thread_name = str(row.get("thread_name") or "")
        else:
            caller = "unknown"
            thread_name = threading.current_thread().name
        _SQLITE_DIAGNOSTICS["write_gate_wait_total"] = int(
            _SQLITE_DIAGNOSTICS.get("write_gate_wait_total") or 0
        ) + 1
        wait = {
            "caller": caller,
            "thread_name": thread_name,
            "statement_kind": kind,
            "wait_s": round(max(0.0, waited_s), 6),
            "acquired_at": now,
        }
        _SQLITE_DIAGNOSTICS["last_write_gate_wait"] = wait
        warn_s = _sqlite_write_gate_warn_s()
        if waited_s >= warn_s:
            _SQLITE_DIAGNOSTICS["write_gate_slow_wait_total"] = int(
                _SQLITE_DIAGNOSTICS.get("write_gate_slow_wait_total") or 0
            ) + 1
            _log.warning(
                "SQLite write gate wait caller=%s duration_s=%.3f statement=%s thread=%s",
                caller,
                waited_s,
                kind,
                thread_name or "-",
            )


def _record_write_gate_released(con: sqlite3.Connection) -> None:
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.get(id(con))
        if row is not None:
            row["write_gate_wait_started_at"] = None
            row["write_gate_acquired_at"] = None


def _record_statement_start(con: sqlite3.Connection, statement: Any) -> None:
    kind = _statement_kind(statement)
    now = time.time()
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.get(id(con))
        if row is not None:
            row["last_statement_kind"] = kind
            row["current_statement_kind"] = kind
            row["current_statement_started_at"] = now
        if _is_write_statement(kind):
            _SQLITE_DIAGNOSTICS["write_statement_total"] = int(
                _SQLITE_DIAGNOSTICS.get("write_statement_total") or 0
            ) + 1


def _record_statement_finish(
    con: sqlite3.Connection,
    statement: Any,
    *,
    error: BaseException | None = None,
) -> None:
    connection_id = id(con)
    kind = _statement_kind(statement)
    now = time.time()
    write_statement = _is_write_statement(kind)
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.get(connection_id)
        if row is not None:
            row["last_statement_kind"] = kind
            row["last_statement_at"] = now
            row["current_statement_kind"] = ""
            row["current_statement_started_at"] = None
            try:
                in_transaction = bool(con.in_transaction)
            except Exception:
                in_transaction = bool(row.get("in_transaction"))
            row["in_transaction"] = in_transaction
            if write_statement and in_transaction and row.get("write_transaction_started_at") is None:
                row["write_transaction_started_at"] = now
            caller = str(row.get("caller") or "unknown")
        else:
            caller = "unknown"
        if isinstance(error, sqlite3.OperationalError) and "locked" in str(error).lower():
            _SQLITE_DIAGNOSTICS["lock_error_total"] = int(
                _SQLITE_DIAGNOSTICS.get("lock_error_total") or 0
            ) + 1
            _SQLITE_DIAGNOSTICS["last_lock_error"] = f"{type(error).__name__}: {error}"
            _SQLITE_DIAGNOSTICS["last_lock_error_at"] = now
            _SQLITE_DIAGNOSTICS["last_lock_caller"] = caller


def _record_transaction_end(con: sqlite3.Connection) -> None:
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.get(id(con))
        if row is not None:
            row["in_transaction"] = False
            row["write_transaction_started_at"] = None


def _record_connection_close(
    con: sqlite3.Connection,
    *,
    in_transaction_before_close: bool,
) -> None:
    now = time.time()
    with _SQLITE_DIAGNOSTICS_LOCK:
        row = _ACTIVE_CONNECTIONS.pop(id(con), None)
        if row is None:
            return
        duration_s = max(0.0, now - float(row.get("opened_at") or now))
        _SQLITE_DIAGNOSTICS["connections_closed_total"] = int(
            _SQLITE_DIAGNOSTICS.get("connections_closed_total") or 0
        ) + 1
        warn_s = _sqlite_connection_warn_s()
        if duration_s >= warn_s and (not row["reusable_reader"] or in_transaction_before_close):
            slow = {
                "caller": str(row.get("caller") or "unknown"),
                "duration_s": round(duration_s, 3),
                "last_statement_kind": str(row.get("last_statement_kind") or ""),
                "in_transaction_before_close": bool(in_transaction_before_close),
                "closed_at": now,
            }
            _SQLITE_DIAGNOSTICS["slow_connection_total"] = int(
                _SQLITE_DIAGNOSTICS.get("slow_connection_total") or 0
            ) + 1
            _SQLITE_DIAGNOSTICS["last_slow_connection"] = slow
            _log.warning(
                "SQLite connection held too long caller=%s duration_s=%.3f last_statement=%s in_transaction=%s",
                slow["caller"],
                duration_s,
                slow["last_statement_kind"] or "-",
                bool(in_transaction_before_close),
            )


def sqlite_connection_diagnostics_snapshot() -> dict[str, Any]:
    now = time.time()
    with _SQLITE_DIAGNOSTICS_LOCK:
        active = []
        for row in sorted(
            _ACTIVE_CONNECTIONS.values(),
            key=lambda item: float(item.get("opened_at") or now),
        )[:20]:
            opened_at = float(row.get("opened_at") or now)
            write_started_at = row.get("write_transaction_started_at")
            statement_started_at = row.get("current_statement_started_at")
            active.append(
                {
                    "connection_id": int(row.get("connection_id") or 0),
                    "caller": str(row.get("caller") or "unknown"),
                    "thread_id": int(row.get("thread_id") or 0),
                    "thread_name": str(row.get("thread_name") or ""),
                    "age_s": round(max(0.0, now - opened_at), 3),
                    "last_statement_kind": str(row.get("last_statement_kind") or ""),
                    "current_statement_kind": str(row.get("current_statement_kind") or ""),
                    "current_statement_age_s": (
                        round(max(0.0, now - float(statement_started_at)), 3)
                        if statement_started_at is not None
                        else None
                    ),
                    "in_transaction": bool(row.get("in_transaction")),
                    "reusable_reader": bool(row.get("reusable_reader")),
                    "write_transaction_age_s": (
                        round(max(0.0, now - float(write_started_at)), 3)
                        if write_started_at is not None
                        else None
                    ),
                    "write_gate_wait_age_s": (
                        round(max(0.0, now - float(row["write_gate_wait_started_at"])), 3)
                        if row.get("write_gate_wait_started_at") is not None
                        else None
                    ),
                    "write_gate_held_age_s": (
                        round(max(0.0, now - float(row["write_gate_acquired_at"])), 3)
                        if row.get("write_gate_acquired_at") is not None
                        else None
                    ),
                }
            )
        result = {
            "schema": "adaos.sqlite.connection_diagnostics.v1",
            **dict(_SQLITE_DIAGNOSTICS),
            "active_connection_total": len(_ACTIVE_CONNECTIONS),
            "active_connections": active,
        }
    result["metrology"] = (metrology.get_metrology().summary() if metrology.enabled()
                           else {"schema": metrology.SCHEMA, "enabled": False})
    return result


def sqlite_metrology_snapshot(*, quantiles=True) -> dict[str, Any]:
    """Detailed local receipt. Never enter a SQLite connection or writer gate."""
    with _SQLITE_DIAGNOSTICS_LOCK:
        pid = os.getpid()
        active = [(row["caller"], row["thread_name"], row["thread_id"], row["measurement"])
                  for row in _ACTIVE_CONNECTIONS.values()
                  if row.get("measurement") is not None and row["measurement"].pid == pid]
    with _SQLITE_WRITE_GATES_LOCK:
        holders = []
        for gate in _SQLITE_WRITE_GATES.values():
            span = gate._measured_span
            if span is not None and span.pid == pid:
                observation = span.observation()
                if gate._measured_span is span:
                    holders.append(observation)
    result = metrology.get_metrology().snapshot(quantiles=quantiles)
    result["active_connection_count"] = len(active)
    result["active_connections"] = [
        {"connection_origin": caller, "thread_name": name, "thread_id": thread_id,
         **measurement.active_snapshot()}
        for caller, name, thread_id, measurement in sorted(active, key=lambda row: row[3].opened_ns)[:64]
    ]
    result["active_gate_count"] = len(holders)
    result["active_gate_holders"] = sorted(holders, key=lambda item: item["held_ns"], reverse=True)[:64]
    result["active_sampled_at_ns"] = time.time_ns()
    return result


def _total_changes(con: sqlite3.Connection) -> int | None:
    try:
        return con.total_changes
    except sqlite3.Error:
        return None


class _ClosingConnection(sqlite3.Connection):
    _adaos_write_gate: _WriteGate | None = None
    _adaos_write_gate_acquired = False
    _adaos_write_gate_timeout_s: float | None = None
    _adaos_measurement: metrology.ConnectionMeasurement | None = None
    _adaos_cursor_factory = None

    def set_write_gate_timeout(self, timeout_s: float) -> None:
        """Opt one secondary-persistence connection into bounded admission."""
        self._adaos_write_gate_timeout_s = max(0.0, float(timeout_s))

    def _acquire_write_gate(self, statement: Any, caller: str | None = None) -> None:
        kind = _statement_kind(statement)
        gate = self._adaos_write_gate
        if not _is_write_statement(kind) or gate is None or self._adaos_write_gate_acquired:
            return
        _record_write_gate_wait_start(self, kind=kind)
        started_at = time.monotonic()
        measurement = self._adaos_measurement
        attempt = None
        if measurement is not None and not measurement.closed:
            attempt = metrology.GateAttempt(
                measurement.database_id, caller or measurement.origin,
                measurement.origin, measurement.origin_chain,
                metrology.statement_kind(kind), measurement.connection_id,
                measurement.on_event_loop,
            )
            measurement.gate_attempt = attempt
        try:
            gate.acquire(timeout_s=self._adaos_write_gate_timeout_s, attempt=attempt)
        except BaseException as exc:
            if attempt is not None:
                if not attempt.finished_ns:
                    attempt.finished_ns = time.perf_counter_ns()
                    attempt.outcome = "admission_error"
                measurement.gate_wait_ns += attempt.record(measurement.local)
                measurement.standalone_gate_attempts += 1
                measurement.gate_failures += 1
            _record_statement_finish(self, statement, error=exc)
            raise
        finally:
            if attempt is not None:
                measurement.gate_attempt = None
        waited_s = max(0.0, time.monotonic() - started_at)
        self._adaos_write_gate_acquired = True
        if attempt is not None:
            measurement.gate_wait_ns += max(0, attempt.finished_ns - attempt.started_ns)
            if attempt.span is None:
                attempt.record(measurement.local)
                measurement.standalone_gate_attempts += 1
        _record_write_gate_acquired(self, kind=kind, waited_s=waited_s)

    def _release_write_gate(self) -> None:
        gate = self._adaos_write_gate
        if gate is None or not self._adaos_write_gate_acquired:
            return
        self._adaos_write_gate_acquired = False
        _record_write_gate_released(self)
        gate.release()

    def execute(self, sql: Any, parameters: Any = (), /) -> sqlite3.Cursor:
        if self._adaos_measurement is not None:
            return self._measured_statement(None, sqlite3.Cursor.execute, "sql_execute", sql,
                                            (parameters,), _measurement_caller(2), admit=True)
        self._acquire_write_gate(sql)
        _record_statement_start(self, sql)
        try:
            cursor = super().execute(sql, parameters)
        except BaseException as exc:
            _record_statement_finish(self, sql, error=exc)
            raise
        _record_statement_finish(self, sql)
        return cursor

    def executemany(self, sql: Any, seq_of_parameters: Any, /) -> sqlite3.Cursor:
        if self._adaos_measurement is not None:
            return self._measured_statement(None, sqlite3.Cursor.executemany, "sql_executemany", sql,
                                            (seq_of_parameters,), _measurement_caller(2), admit=True)
        self._acquire_write_gate(sql)
        _record_statement_start(self, sql)
        try:
            cursor = super().executemany(sql, seq_of_parameters)
        except BaseException as exc:
            _record_statement_finish(self, sql, error=exc)
            raise
        _record_statement_finish(self, sql)
        return cursor

    def executescript(self, sql_script: str, /) -> sqlite3.Cursor:
        if self._adaos_measurement is not None:
            return self._measured_statement(None, sqlite3.Cursor.executescript, "sql_executescript",
                                            sql_script, (), _measurement_caller(2), admit=True)
        self._acquire_write_gate(sql_script)
        _record_statement_start(self, sql_script)
        try:
            cursor = super().executescript(sql_script)
        except BaseException as exc:
            _record_statement_finish(self, sql_script, error=exc)
            raise
        _record_statement_finish(self, sql_script)
        return cursor

    def cursor(self, *args, **kwargs) -> sqlite3.Cursor:
        measurement = self._adaos_measurement
        if measurement is None or measurement.closed:
            return super().cursor(*args, **kwargs)
        if args or kwargs:
            # Preserve caller-defined cursor factories exactly. Their own API
            # timings are outside this metrology's coverage.
            measurement.custom_cursors += 1
            return super().cursor(*args, **kwargs)
        return super().cursor(self._adaos_cursor_factory)

    def _measured_statement(self, cursor, native, phase, sql, args, caller, *, admit):
        measurement = self._adaos_measurement
        if measurement is None or measurement.closed:
            if cursor is None:
                cursor = sqlite3.Connection.cursor(self)
            return native(cursor, sql, *args)
        if admit:
            self._acquire_write_gate(sql, caller=caller)
        raw_kind = _statement_kind(sql)
        kind = metrology.statement_kind(raw_kind)
        if (not measurement.read_only and _is_write_statement(raw_kind)
                and self._adaos_write_gate is not None
                and self._adaos_write_gate.measured_span_for_current_thread() is None):
            measurement.unguarded_writes += 1
        _record_statement_start(self, sql)
        before = _total_changes(self)
        started = measurement.start(phase, caller, kind)
        error = None
        try:
            if cursor is None:
                cursor = sqlite3.Connection.cursor(self, self._adaos_cursor_factory)
            cursor._statement_caller = caller
            cursor._statement_kind = kind
            cursor._iteration_distribution = None
            result = native(cursor, sql, *args)
        except BaseException as exc:
            error = exc
            raise
        finally:
            ended = time.perf_counter_ns(), time.thread_time_ns()
            after = _total_changes(self)
            changed = max(0, after - before) if before is not None and after is not None else None
            measurement.finish(
                phase, caller, kind, started, ended=ended,
                failed=error is not None, busy=_sqlite_busy_or_locked(error),
                changed=changed, statement=True,
                dml_completed=(error is None and cursor is not None and cursor.description is None
                               and phase != "sql_executescript"),
            )
            _record_statement_finish(self, sql, error=error)
            try:
                measurement.observe_transaction(self.in_transaction, now=ended[0])
            except sqlite3.Error:
                pass
        return result

    def _measured_api(self, phase, native, caller, *args):
        measurement = self._adaos_measurement
        if measurement is None or measurement.closed:
            return native(*args)
        started = measurement.start(phase, caller)
        error = None
        try:
            return native(*args)
        except BaseException as exc:
            error = exc
            raise
        finally:
            ended = time.perf_counter_ns(), time.thread_time_ns()
            measurement.finish(phase, caller, "", started, ended=ended,
                               failed=error is not None, busy=_sqlite_busy_or_locked(error))
            if phase != "sql_close":
                try:
                    measurement.observe_transaction(self.in_transaction, now=ended[0])
                except sqlite3.Error:
                    pass

    def commit(self) -> None:
        try:
            if self._adaos_measurement is None:
                super().commit()
            else:
                self._measured_api("sql_commit", super().commit, _measurement_caller(2))
        except BaseException:
            raise
        else:
            _record_transaction_end(self)
            self._release_write_gate()

    def rollback(self) -> None:
        try:
            if self._adaos_measurement is None:
                super().rollback()
            else:
                self._measured_api("sql_rollback", super().rollback, _measurement_caller(2))
        except BaseException:
            raise
        else:
            _record_transaction_end(self)
            self._release_write_gate()

    def close(self) -> None:
        try:
            in_transaction = bool(self.in_transaction)
        except Exception:
            in_transaction = False
        if self._adaos_measurement is not None:
            self._close_measured(_measurement_caller(2), in_transaction)
            return
        try:
            _record_connection_close(self, in_transaction_before_close=in_transaction)
            super().close()
        finally:
            self._release_write_gate()

    def __exit__(self, exc_type: object, exc: object, tb: object) -> bool:
        try:
            in_transaction = bool(self.in_transaction)
        except Exception:
            in_transaction = False
        if self._adaos_measurement is not None:
            caller = _measurement_caller(2)
            try:
                return bool(self._measured_api("sql_context_exit", super().__exit__, caller,
                                               exc_type, exc, tb))
            finally:
                self._close_measured(caller, in_transaction)
        try:
            return bool(super().__exit__(exc_type, exc, tb))
        finally:
            _record_connection_close(self, in_transaction_before_close=in_transaction)
            try:
                sqlite3.Connection.close(self)
            finally:
                self._release_write_gate()

    def _close_measured(self, caller: str, in_transaction: bool) -> None:
        measurement = self._adaos_measurement
        failed = True
        try:
            self._measured_api("sql_close", super().close, caller)
            failed = False
        finally:
            closed_ns = time.perf_counter_ns()
            try:
                _record_connection_close(self, in_transaction_before_close=in_transaction)
            finally:
                try:
                    self._release_write_gate()
                finally:
                    measurement.complete(closed_ns, close_failed=failed)


class _MeasuredCursor(sqlite3.Cursor):
    """Native cursor semantics with opt-in, local timing of execute and step APIs."""
    def __init__(self, connection):
        super().__init__(connection)
        self._measurement = connection._adaos_measurement
        self._statement_caller = self._measurement.origin
        self._statement_kind = ""
        self._iteration_distribution = None

    def execute(self, sql, parameters=(), /):
        return self.connection._measured_statement(
            self, sqlite3.Cursor.execute, "sql_execute", sql, (parameters,),
            _measurement_caller(2), admit=False,
        )

    def executemany(self, sql, seq_of_parameters, /):
        return self.connection._measured_statement(
            self, sqlite3.Cursor.executemany, "sql_executemany", sql, (seq_of_parameters,),
            _measurement_caller(2), admit=False,
        )

    def executescript(self, sql_script, /):
        return self.connection._measured_statement(
            self, sqlite3.Cursor.executescript, "sql_executescript", sql_script, (),
            _measurement_caller(2), admit=False,
        )

    def _fetch(self, native, single, *args, **kwargs):
        measurement = self._measurement
        if measurement.closed:
            return native(*args, **kwargs)
        caller, kind = self._statement_caller, self._statement_kind
        started = measurement.start("sql_fetch", caller, kind)
        try:
            result = native(*args, **kwargs)
        except BaseException as exc:
            measurement.finish("sql_fetch", caller, kind, started, failed=True,
                               busy=_sqlite_busy_or_locked(exc))
            raise
        ended = time.perf_counter_ns(), time.thread_time_ns()
        measurement.finish("sql_fetch", caller, kind, started, ended=ended,
                           rows=int(result is not None) if single else len(result))
        return result

    def fetchone(self):
        return self._fetch(super().fetchone, True)

    def fetchmany(self, *args, **kwargs):
        return self._fetch(super().fetchmany, False, *args, **kwargs)

    def fetchall(self):
        return self._fetch(super().fetchall, False)

    def close(self):
        return self.connection._measured_api("sql_cursor_close", super().close, _measurement_caller(2))

    def __iter__(self):
        # Native __next__ is deliberately not wrapped in the normal profile.
        # Mark this coverage gap once per iteration, without per-row work.
        if not self._measurement.closed:
            self._measurement.note_native_iteration(self._statement_caller, self._statement_kind)
        return super().__iter__()


class _IterationMeasuredCursor(_MeasuredCursor):
    """Separate high-detail profile for an explicitly qualified drill-down."""
    def __iter__(self):
        return self

    def __next__(self):
        measurement = self._measurement
        if measurement.closed:
            return super().__next__()
        caller, kind = self._statement_caller, self._statement_kind
        if self._iteration_distribution is None:
            self._iteration_distribution = measurement.local.distribution(caller, "sql_iterate", kind)
        started = time.perf_counter_ns()
        measurement.active = ("sql_iterate", caller, kind, started)
        try:
            row = super().__next__()
        except StopIteration:
            measurement.observe_iteration(self._iteration_distribution, caller, kind, started, rows=0)
            raise
        except BaseException as exc:
            measurement.observe_iteration(self._iteration_distribution, caller, kind, started,
                                          rows=0, failed=True, busy=_sqlite_busy_or_locked(exc))
            raise
        measurement.observe_iteration(self._iteration_distribution, caller, kind, started, rows=1)
        return row


def _sqlite_timeout_s() -> float:
    try:
        timeout_s = float(os.getenv("ADAOS_SQLITE_TIMEOUT_S", "5.0") or "5.0")
    except Exception:
        timeout_s = 5.0
    if timeout_s < 0.1:
        timeout_s = 0.1
    return timeout_s


def _configure_connection(con: sqlite3.Connection, *, foreign_keys: bool) -> None:
    timeout_ms = int(_sqlite_timeout_s() * 1000)
    try:
        con.execute(f"PRAGMA busy_timeout={timeout_ms}")
    except Exception:
        pass
    if foreign_keys:
        con.execute("PRAGMA foreign_keys=ON")


class SQLite(SQL):
    def __init__(self, paths: PathProvider):
        self._db_path: Final[Path] = Path(paths.state_dir()) / _DB_FILE
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        # ленивое создание файла
        self._write_gate = _write_gate_for_path(self._db_path)
        self._reader_lock = threading.Lock()
        self._idle_readers: list[tuple[tuple[int, int], _ClosingConnection]] = []
        self._reader_reuse_enabled = True
        self._metrology_enabled = metrology.enabled()
        self._metrology_iteration = self._metrology_enabled and metrology.iteration_enabled()
        self._database_id = metrology.database_identity(self._db_path) if self._metrology_enabled else ""
        if self._metrology_enabled:
            # The interval reader computes quantiles from bucket deltas.
            # Don't calculate/sort cumulative quantiles on the node.
            metrology.start_reporter(self._db_path.parent,
                                    lambda: sqlite_metrology_snapshot(quantiles=False))
        with self._connect_configured(read_only=False, foreign_keys=False,
                                      caller="adaos.sqlite.bootstrap",
                                      chain=("adaos.sqlite.bootstrap",)) as con:
            try:
                con.execute("PRAGMA journal_mode=WAL")
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc).lower():
                    raise

    def connect(self, *, read_only: bool = False) -> sqlite3.Connection:
        """Open a normal connection or an engine-enforced read-only WAL reader.

        Read-only BEGIN establishes a consistent snapshot without acquiring the
        runtime writer gate. SQLite mode=ro also prevents writes via raw cursors
        or after disabling query_only; this is not merely an advisory flag.
        """
        caller = _connection_caller(2)
        chain = _callsite_chain(2) if self._metrology_enabled else ()
        return self._connect_configured(read_only=read_only, foreign_keys=True,
                                        caller=caller, chain=chain)

    def fetch_readonly(self, statement: str, parameters: tuple[Any, ...]) -> list[tuple[Any, ...]]:
        """Complete one addressed read on a reusable engine-enforced reader."""
        if _statement_kind(statement) != "SELECT":
            raise ValueError("a reusable SQLite reader requires a SELECT")
        caller = _connection_caller(2)
        chain = _callsite_chain(2) if self._metrology_enabled else ()
        for _attempt in range(2):
            source = self._db_path.stat()
            identity = (source.st_dev, source.st_ino)
            with self._reader_lock:
                cached = self._idle_readers.pop() if self._idle_readers else None
                reuse = self._reader_reuse_enabled and bool(source.st_ino)
            con = None
            if cached is not None:
                if cached[0] == identity and reuse:
                    con = cached[1]
                else:
                    cached[1].close()
            if con is None:
                con = self._connect_configured(read_only=True, foreign_keys=True, caller=caller, chain=chain,
                                               reusable_reader=reuse)
            try:
                with closing(con.execute(statement, parameters)) as cursor:
                    rows = cursor.fetchall()
                if con.in_transaction:
                    raise sqlite3.OperationalError("reusable SQLite reader retained a transaction")
                current = self._db_path.stat()
                if (current.st_dev, current.st_ino) != identity:
                    continue
                with self._reader_lock:
                    if reuse and self._reader_reuse_enabled and len(self._idle_readers) < _MAX_IDLE_READERS:
                        self._idle_readers.append((identity, con))
                        con = None
                return rows
            finally:
                if con is not None:
                    con.close()
        raise sqlite3.OperationalError("SQLite database changed during addressed read")

    def close_cached_readers(self) -> None:
        """Retire the idle readers and let outstanding reads close on return."""
        with self._reader_lock:
            self._reader_reuse_enabled = False
            readers, self._idle_readers = self._idle_readers, []
        for _identity, con in readers:
            try:
                con.close()
            except sqlite3.Error:
                _log.warning("Could not close a reusable SQLite reader", exc_info=True)

    def _connect_configured(self, *, read_only: bool, foreign_keys: bool, caller: str,
                            chain: tuple[str, ...], reusable_reader: bool = False) -> _ClosingConnection:
        if not self._metrology_enabled:
            con = self._connect_raw(read_only=read_only, reusable_reader=reusable_reader)
            _configure_connection(con, foreign_keys=foreign_keys)
            _register_connection(con, caller=caller)
            return con
        opened_ns, opened_at_ns = time.perf_counter_ns(), time.time_ns()
        enclosing_span = self._write_gate.measured_span_for_current_thread()
        connected_ns = None
        con = None
        try:
            con = self._connect_raw(read_only=read_only, reusable_reader=reusable_reader)
            connected_ns = time.perf_counter_ns()
            _configure_connection(con, foreign_keys=foreign_keys)
            configured_ns = time.perf_counter_ns()
        except BaseException as exc:
            ended_ns = time.perf_counter_ns()
            if enclosing_span is not None:
                enclosing_span.setup_ns += ended_ns - opened_ns
            local = metrology.LocalMeasurements(self._database_id, metrology.on_event_loop_thread())
            if connected_ns is not None:
                local.observe(caller, "connection_open", connected_ns - opened_ns, synchronous=True)
            local.observe(caller, "connection_open" if connected_ns is None else "connection_configure",
                          ended_ns - (connected_ns if connected_ns is not None else opened_ns),
                          failed=True, busy=_sqlite_busy_or_locked(exc), synchronous=True)
            span = self._write_gate.measured_span_for_current_thread()
            if span is not None:
                span.defer(local, connection_setup_failures=1)
            else:
                metrology.get_metrology().publish(local, connection_setup_failures=1)
            if con is not None:
                con.close()
            raise
        if enclosing_span is not None:
            enclosing_span.setup_ns += configured_ns - opened_ns
        con._adaos_cursor_factory = _IterationMeasuredCursor if self._metrology_iteration else _MeasuredCursor
        con._adaos_measurement = metrology.ConnectionMeasurement(
            database_id=self._database_id, origin=caller, origin_chain=chain,
            connection_id=metrology.get_metrology().next_id(), read_only=read_only,
            opened_ns=opened_ns, opened_at_ns=opened_at_ns, connect_ns=connected_ns - opened_ns,
            configuration_ns=configured_ns - connected_ns, gate=self._write_gate,
        )
        _register_connection(con, caller=caller)
        return con

    def _connect_raw(self, *, read_only: bool = False, reusable_reader: bool = False) -> _ClosingConnection:
        con = sqlite3.connect(
            self._db_path.resolve().as_uri() + "?mode=ro" if read_only else self._db_path,
            timeout=_sqlite_timeout_s(),
            factory=_ClosingConnection,
            uri=read_only,
            check_same_thread=not reusable_reader,
        )
        con._adaos_write_gate = None if read_only else self._write_gate
        con._adaos_reusable_reader = reusable_reader
        return con


class SQLiteKV(KV):
    def __init__(self, sql: SQLite, namespace: str = "kv"):
        self.sql = sql
        self.ns = namespace
        self._ensure()

    def _ensure(self) -> None:
        with self.sql.connect() as con:
            if con.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='kv'"
            ).fetchone():
                return
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS kv (
                    ns TEXT NOT NULL,
                    k  TEXT NOT NULL,
                    v  BLOB,
                    PRIMARY KEY (ns, k)
                )
            """
            )

    def get(self, key: str, default: Any = None) -> Any:
        with self.sql.connect() as con:
            cur = con.execute("SELECT v FROM kv WHERE ns=? AND k=?", (self.ns, key))
            row = cur.fetchone()
            if not row:
                return default
            try:
                return json.loads(row[0])
            except Exception:
                return row[0]

    def set(self, key: str, value: Any) -> None:
        data = json.dumps(value, ensure_ascii=False)
        with self.sql.connect() as con:
            con.execute(
                "INSERT INTO kv(ns,k,v) VALUES(?,?,?) ON CONFLICT(ns,k) DO UPDATE SET v=excluded.v",
                (self.ns, key, data),
            )
            con.commit()

    def delete(self, key: str) -> None:
        with self.sql.connect() as con:
            con.execute("DELETE FROM kv WHERE ns=? AND k=?", (self.ns, key))
            con.commit()

    def list(self, prefix: str = "") -> list[str]:
        pattern = f"{prefix}%" if prefix else "%"
        with self.sql.connect() as con:
            cur = con.execute("SELECT k FROM kv WHERE ns=? AND k LIKE ?", (self.ns, pattern))
            return [row[0] for row in cur.fetchall()]
