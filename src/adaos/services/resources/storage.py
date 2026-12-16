"""Addressable resource state and bounded journals with one-time JSON import."""

from __future__ import annotations

from contextlib import closing, contextmanager, suppress
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Mapping

from adaos.services.mutation_lock import mutation_lock


_TRACE_WRITER_LOCK = threading.Lock()
_TRACE_WRITER: tuple[Path, tuple[int, int], sqlite3.Connection] | None = None
_TRACE_WRITER_GENERATION = 0


def _file_identity(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_dev, stat.st_ino) if stat.st_ino else None


def close_cached_resource_trace_writer() -> None:
    """Retire the idle journal connection and fence its current borrowers."""
    global _TRACE_WRITER, _TRACE_WRITER_GENERATION
    with _TRACE_WRITER_LOCK:
        _TRACE_WRITER_GENERATION += 1
        cached, _TRACE_WRITER = _TRACE_WRITER, None
    if cached is not None:
        with suppress(sqlite3.Error):
            cached[2].close()


def _encode(value: Mapping[str, Any]) -> str:
    return json.dumps(dict(value), ensure_ascii=False, separators=(",", ":"))


class ResourceStorage:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "resources.sqlite3"

    @property
    def schema_lock_path(self) -> Path:
        return self.root / ".resources-schema.lock"

    def _initialize(self) -> None:
        """Serialize the one-time WAL/schema transition across threads/processes."""

        with mutation_lock(self.schema_lock_path, timeout_s=30.0):
            with closing(sqlite3.connect(self.path, timeout=30.0)) as connection:
                connection.execute("PRAGMA busy_timeout=30000")
                if connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='resource_imports'"
                ).fetchone():
                    return
                connection.execute("PRAGMA journal_mode=WAL")
                with connection:
                    connection.execute("CREATE TABLE IF NOT EXISTS resource_states (resource_type TEXT PRIMARY KEY, project_ref TEXT, ui_revision TEXT, body TEXT NOT NULL)")
                    connection.execute("CREATE INDEX IF NOT EXISTS resource_project ON resource_states(project_ref, ui_revision)")
                    connection.execute("CREATE TABLE IF NOT EXISTS resource_journal (sequence INTEGER PRIMARY KEY AUTOINCREMENT, stream TEXT NOT NULL, body TEXT NOT NULL)")
                    connection.execute("CREATE INDEX IF NOT EXISTS resource_journal_stream ON resource_journal(stream, sequence)")
                    connection.execute("CREATE TABLE IF NOT EXISTS resource_imports (name TEXT PRIMARY KEY)")

    def _open(self, *, shareable: bool = False) -> sqlite3.Connection:
        self.root.mkdir(parents=True, exist_ok=True)

        def connect() -> sqlite3.Connection:
            connection = sqlite3.connect(self.path, timeout=30.0, check_same_thread=not shareable)
            try:
                connection.execute("PRAGMA busy_timeout=30000")
            except BaseException:
                connection.close()
                raise
            return connection

        connection = connect()
        try:
            initialized = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE name='resource_imports'"
            ).fetchone()
        except BaseException:
            connection.close()
            raise
        if initialized:
            return connection
        # Do not keep the pre-WAL read connection open while another process
        # performs the exclusive journal-mode transition.
        connection.close()
        self._initialize()
        return connect()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        with closing(self._open()) as connection:
            yield connection

    @contextmanager
    def _trace_writer(self) -> Iterator[sqlite3.Connection]:
        """Keep the prepared WAL handle warm across independent durable appends."""
        global _TRACE_WRITER
        path = self.path.absolute()
        with _TRACE_WRITER_LOCK:
            generation = _TRACE_WRITER_GENERATION
            cached, _TRACE_WRITER = _TRACE_WRITER, None
        identity = _file_identity(path)
        if cached is not None and cached[:2] != (path, identity):
            cached[2].close()
            cached = None
        if identity is None:
            with self._connect() as connection:
                yield connection
            return

        connection = cached[2] if cached is not None else self._open(shareable=True)
        try:
            yield connection
            if connection.in_transaction or _file_identity(path) != identity:
                return
            evicted = None
            with _TRACE_WRITER_LOCK:
                if generation == _TRACE_WRITER_GENERATION:
                    evicted, _TRACE_WRITER = _TRACE_WRITER, (path, identity, connection)
                    connection = None
            if evicted is not None:
                with suppress(sqlite3.Error):
                    evicted[2].close()
        finally:
            if connection is not None:
                connection.close()

    def import_json(self, path: Path, *, stream: str | None = None) -> None:
        with self._connect() as connection:
            self._import_json(connection, path, stream=stream)

    def _import_json(self, connection: sqlite3.Connection, path: Path, *, stream: str | None) -> None:
        name = f"journal:{stream}" if stream else "states"
        if connection.execute("SELECT 1 FROM resource_imports WHERE name=?", (name,)).fetchone():
            return
        with connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute("SELECT 1 FROM resource_imports WHERE name=?", (name,)).fetchone():
                return
            value = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
            if not isinstance(value, Mapping):
                raise ValueError(f"invalid resource legacy document: {path.name}")
            if stream:
                items = value.get("items", [])
                if not isinstance(items, list) or any(not isinstance(item, Mapping) for item in items):
                    raise ValueError(f"invalid resource legacy journal: {path.name}")
                connection.executemany("INSERT INTO resource_journal(stream, body) VALUES (?, ?)", [(stream, _encode(item)) for item in items[-1000:]])
            else:
                resources = value.get("resources", {})
                if not isinstance(resources, Mapping) or any(not isinstance(item, Mapping) for item in resources.values()):
                    raise ValueError(f"invalid resource legacy registry: {path.name}")
                for key, state in resources.items():
                    self._put(connection, str(key), state)
            connection.execute("INSERT INTO resource_imports(name) VALUES (?)", (name,))

    @staticmethod
    def _put(connection: sqlite3.Connection, key: str, state: Mapping[str, Any]) -> None:
        connection.execute(
            "INSERT INTO resource_states(resource_type, project_ref, ui_revision, body) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(resource_type) DO UPDATE SET project_ref=excluded.project_ref, ui_revision=excluded.ui_revision, body=excluded.body",
            (key, state.get("project_ref"), state.get("webui_digest"), _encode(state)),
        )

    def put(self, key: str, state: Mapping[str, Any]) -> None:
        with self._connect() as connection, connection:
            self._put(connection, key, state)

    def get(self, key: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT body FROM resource_states WHERE resource_type=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def states(self, *, project_ref: str | None = None, ui_revision: str | None = None) -> dict[str, dict[str, Any]]:
        sql, params, filters = "SELECT resource_type, body FROM resource_states", [], []
        if project_ref is not None:
            filters.append('project_ref=?')
            params.append(project_ref)
        if ui_revision is not None:
            filters.append('ui_revision=?')
            params.append(ui_revision)
        if filters:
            sql += ' WHERE ' + ' AND '.join(filters)
        with self._connect() as connection:
            return {key: json.loads(body) for key, body in connection.execute(sql, params)}

    def append(self, stream: str, payload: Mapping[str, Any], *, legacy_path: Path | None = None,
               reuse_writer: bool = False) -> None:
        connect = self._trace_writer if stream == "traces" and reuse_writer else self._connect
        with connect() as connection:
            if legacy_path is not None:
                self._import_json(connection, legacy_path, stream=stream)
            with connection:
                connection.execute("INSERT INTO resource_journal(stream, body) VALUES (?, ?)", (stream, _encode(payload)))
                connection.execute(
                    "DELETE FROM resource_journal WHERE stream=? AND sequence <= "
                    "(SELECT sequence FROM resource_journal WHERE stream=? ORDER BY sequence DESC LIMIT 1 OFFSET 1000)",
                    (stream, stream),
                )

    def journal(self, stream: str, *, resource_type: str | None = None, limit: int | None = None,
                legacy_path: Path | None = None) -> list[dict[str, Any]]:
        if limit is not None and limit <= 0:
            return []
        sql = "SELECT body FROM resource_journal WHERE stream=?"
        params: list[Any] = [stream]
        if resource_type is not None:
            # This stream already has a hard 1,000-record retention bound.
            # Apply selection before Python payload hydration; no new index
            # or durable schema migration is necessary for this small stream.
            sql += " AND trim(json_extract(body, '$.resource_type'))=?"
            params.append(resource_type)
        if limit is None:
            sql += " ORDER BY sequence"
        else:
            sql += " ORDER BY sequence DESC LIMIT ?"
            params.append(limit)
        with self._connect() as connection:
            if legacy_path is not None:
                self._import_json(connection, legacy_path, stream=stream)
            result = [json.loads(body) for (body,) in connection.execute(sql, params)]
        if limit is not None:
            result.reverse()
        return result
