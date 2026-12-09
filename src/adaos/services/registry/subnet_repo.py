from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional

from adaos.adapters.db.sqlite_store import SQLite
from adaos.ports.resource_registry import (
    MAX_REGISTRY_CHANGE_BATCH_ITEMS,
    MAX_REGISTRY_PAGE_ITEMS,
)
from adaos.services.node_display import node_color_palette


def _now() -> float:
    return time.time()


def _sqlite_locked(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


_DURABLE_HEARTBEAT_INTERVAL_S = 120.0
_NODE_CHANGE_RETENTION = 10_000


def _configure_reconstructible_projection_write(con: Any) -> None:
    """Avoid a FULL-sync fsync for state rebuilt from live node reports.

    Subnet liveness, capacity, and runtime snapshots are materialized
    projections. WAL/NORMAL keeps the database corruption-safe while allowing
    the most recent projection transaction to be replayed by the next report
    after an OS-level power loss. Authority-bearing stores retain SQLite's
    default FULL durability.
    """

    con.execute("PRAGMA synchronous=NORMAL")


def _normalize_runtime_projection_payload(payload: Any) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    snapshot = data.get("snapshot") if isinstance(data.get("snapshot"), dict) else data
    snapshot = dict(snapshot) if isinstance(snapshot, dict) else {}
    build = snapshot.get("build") if isinstance(snapshot.get("build"), dict) else {}
    update_status = snapshot.get("update_status") if isinstance(snapshot.get("update_status"), dict) else {}
    last_result = snapshot.get("last_result") if isinstance(snapshot.get("last_result"), dict) else {}
    hub_control_request = (
        snapshot.get("hub_control_request")
        if isinstance(snapshot.get("hub_control_request"), dict)
        else {}
    )
    node_names = [
        str(item or "").strip()
        for item in list(snapshot.get("node_names") or [])
        if str(item or "").strip()
    ]
    captured_at = snapshot.get("captured_at")
    try:
        captured_at_value = float(captured_at) if captured_at is not None else None
    except Exception:
        captured_at_value = None
    ready = snapshot.get("ready")
    connected_to_subnet = snapshot.get("connected_to_subnet")
    if not isinstance(connected_to_subnet, bool):
        connected_to_subnet = snapshot.get("connected_to_hub")
    return {
        "captured_at": captured_at_value,
        "node_names": node_names,
        "primary_node_name": str(snapshot.get("primary_node_name") or "").strip(),
        "ready": bool(ready) if isinstance(ready, bool) else None,
        "node_state": str(snapshot.get("node_state") or "").strip(),
        "route_mode": str(snapshot.get("route_mode") or "").strip(),
        "connected_to_subnet": (
            bool(connected_to_subnet)
            if isinstance(connected_to_subnet, bool)
            else None
        ),
        "build": dict(build),
        "update_status": dict(update_status),
        "last_result": dict(last_result),
        "hub_control_request": dict(hub_control_request),
        "snapshot": dict(snapshot),
    }


def _normalize_capacity_snapshot(payload: Any) -> dict[str, Any]:
    data = payload if isinstance(payload, dict) else {}
    io_items: list[dict[str, Any]] = []
    for item in list(data.get("io") or []):
        if not isinstance(item, dict):
            continue
        io_items.append(
            {
                "io_type": str(item.get("io_type") or item.get("type") or "").strip(),
                "capabilities": sorted(str(cap or "").strip() for cap in list(item.get("capabilities") or []) if str(cap or "").strip()),
                "priority": int(item.get("priority") or 50),
                "id_hint": str(item.get("id_hint") or "").strip(),
            }
        )
    io_items.sort(key=lambda item: (item["io_type"], item["id_hint"], item["priority"], json.dumps(item["capabilities"], ensure_ascii=False)))

    skill_items: list[dict[str, Any]] = []
    for item in list(data.get("skills") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            continue
        skill_items.append(
            {
                "name": name,
                "version": str(item.get("version") or "").strip() or "unknown",
                "active": bool(item.get("active", True)),
                "dev": bool(item.get("dev", False)),
            }
        )
    skill_items.sort(key=lambda item: item["name"])

    scenario_items: list[dict[str, Any]] = []
    for item in list(data.get("scenarios") or []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("id") or "").strip()
        if not name:
            continue
        scenario_items.append(
            {
                "name": name,
                "version": str(item.get("version") or "").strip() or "unknown",
                "active": bool(item.get("active", True)),
                "dev": bool(item.get("dev", False)),
            }
        )
    scenario_items.sort(key=lambda item: item["name"])

    return {
        "io": io_items,
        "skills": skill_items,
        "scenarios": scenario_items,
    }


class SubnetRepo:
    """SQLite-backed repository for subnet nodes and their capacity.

    Persists directory data across hub restarts. Capacity is stored long-term;
    liveness stays in-memory at the directory layer.
    """

    def __init__(self, sql: SQLite) -> None:
        self.sql = sql
        self._runtime_projection_cache: dict[str, tuple[tuple[Any, ...], Dict[str, Any]]] = {}
        self._io_capacity_cache: dict[str, List[Dict[str, Any]]] = {}
        self._skill_capacity_cache: dict[str, List[Dict[str, Any]]] = {}
        self._scenario_capacity_cache: dict[str, List[Dict[str, Any]]] = {}
        self._ensure_schema()

    def invalidate_capacity_cache(self, node_id: str | None = None) -> None:
        """
        Drop cached per-node capacity rows.

        Capacity may be updated by a separate CLI process that writes to the
        shared SQLite database. Long-running API processes must be able to
        refresh their in-process view before rebuilding webspace projections.
        """
        token = str(node_id or "").strip()
        if token:
            self._io_capacity_cache.pop(token, None)
            self._skill_capacity_cache.pop(token, None)
            self._scenario_capacity_cache.pop(token, None)
            return
        self._io_capacity_cache.clear()
        self._skill_capacity_cache.clear()
        self._scenario_capacity_cache.clear()

    @staticmethod
    def _capacity_snapshot_from_connection(con: Any, node_id: str) -> dict[str, Any]:
        io_rows = con.execute(
            "SELECT io_type, capabilities_json, priority, id_hint "
            "FROM subnet_capacity_io WHERE node_id=?",
            (node_id,),
        ).fetchall()
        skill_rows = con.execute(
            "SELECT name, version, active, dev "
            "FROM subnet_capacity_skills WHERE node_id=?",
            (node_id,),
        ).fetchall()
        scenario_rows = con.execute(
            "SELECT name, version, active, dev "
            "FROM subnet_capacity_scenarios WHERE node_id=?",
            (node_id,),
        ).fetchall()
        return _normalize_capacity_snapshot(
            {
                "io": [
                    {
                        "io_type": row[0],
                        "capabilities": json.loads(row[1] or "[]"),
                        "priority": row[2],
                        "id_hint": row[3],
                    }
                    for row in io_rows
                ],
                "skills": [
                    {
                        "name": row[0],
                        "version": row[1],
                        "active": bool(row[2]),
                        "dev": bool(row[3]),
                    }
                    for row in skill_rows
                ],
                "scenarios": [
                    {
                        "name": row[0],
                        "version": row[1],
                        "active": bool(row[2]),
                        "dev": bool(row[3]),
                    }
                    for row in scenario_rows
                ],
            }
        )

    @staticmethod
    def _replace_capacity_tables(
        con: Any,
        node_id: str,
        snapshot: dict[str, Any],
        *,
        collections: set[str],
        updated_at: float,
    ) -> None:
        if "io" in collections:
            con.execute("DELETE FROM subnet_capacity_io WHERE node_id=?", (node_id,))
            for item in snapshot["io"]:
                con.execute(
                    """
                    INSERT INTO subnet_capacity_io(
                      node_id, io_type, capabilities_json, priority, id_hint, updated_at
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        node_id,
                        item["io_type"],
                        json.dumps(item["capabilities"], ensure_ascii=False),
                        item["priority"],
                        item["id_hint"],
                        updated_at,
                    ),
                )
        if "skills" in collections:
            con.execute("DELETE FROM subnet_capacity_skills WHERE node_id=?", (node_id,))
            for item in snapshot["skills"]:
                con.execute(
                    """
                    INSERT INTO subnet_capacity_skills(
                      node_id, name, version, active, updated_at, dev
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        node_id,
                        item["name"],
                        item["version"],
                        1 if item["active"] else 0,
                        updated_at,
                        1 if item["dev"] else 0,
                    ),
                )
        if "scenarios" in collections:
            con.execute("DELETE FROM subnet_capacity_scenarios WHERE node_id=?", (node_id,))
            for item in snapshot["scenarios"]:
                con.execute(
                    """
                    INSERT INTO subnet_capacity_scenarios(
                      node_id, name, version, active, updated_at, dev
                    ) VALUES(?,?,?,?,?,?)
                    """,
                    (
                        node_id,
                        item["name"],
                        item["version"],
                        1 if item["active"] else 0,
                        updated_at,
                        1 if item["dev"] else 0,
                    ),
                )

    @staticmethod
    def _merged_capacity_snapshot(
        current: dict[str, Any],
        capacity: Dict[str, Any],
        *,
        partial: bool,
    ) -> tuple[dict[str, Any], set[str]]:
        incoming = _normalize_capacity_snapshot(capacity)
        requested = (
            {key for key in ("io", "skills", "scenarios") if key in capacity}
            if partial
            else {"io", "skills", "scenarios"}
        )
        target = {key: list(current[key]) for key in ("io", "skills", "scenarios")}
        for key in requested:
            target[key] = list(incoming[key])
        changed = {key for key in requested if target[key] != current[key]}
        return target, changed

    def replace_capacity_snapshot(
        self,
        node_id: str,
        capacity: Dict[str, Any],
        *,
        partial: bool = False,
    ) -> bool:
        """Persist a capacity projection with at most one durable transaction.

        Heartbeats and startup discovery commonly carry all three collections.
        Keeping them in one commit avoids three FULL-sync fsync cycles while
        retaining an atomic, fail-closed projection.
        """

        with self.sql.connect() as con:
            current = self._capacity_snapshot_from_connection(con, node_id)
            target, changed = self._merged_capacity_snapshot(
                current,
                capacity,
                partial=partial,
            )
            if not changed:
                return False
            _configure_reconstructible_projection_write(con)
            self._replace_capacity_tables(
                con,
                node_id,
                target,
                collections=changed,
                updated_at=_now(),
            )
            con.commit()
        if "io" in changed:
            self._io_capacity_cache.pop(node_id, None)
        if "skills" in changed:
            self._skill_capacity_cache.pop(node_id, None)
        if "scenarios" in changed:
            self._scenario_capacity_cache.pop(node_id, None)
        return True

    # -------------------- schema --------------------
    _SCHEMA_COLUMNS = {
        "subnet_nodes": {
            "node_id",
            "subnet_id",
            "roles_json",
            "hostname",
            "base_url",
            "node_state",
            "last_seen",
            "display_index",
            "accent_index",
            "created_at",
            "updated_at",
            "resource_revision",
        },
        "subnet_node_registry_state": {"singleton", "epoch_id", "sequence"},
        "subnet_node_registry_changes": {
            "sequence", "node_id", "kind", "resource_revision", "changed_at",
        },
        "subnet_node_registry_scope_state": {
            "subnet_id", "epoch_id", "sequence",
        },
        "subnet_node_registry_scope_changes": {
            "subnet_id", "sequence", "node_id", "kind", "resource_revision", "changed_at",
        },
        "subnet_capacity_io": {
            "node_id",
            "io_type",
            "capabilities_json",
            "priority",
            "id_hint",
            "updated_at",
        },
        "subnet_capacity_skills": {
            "node_id",
            "name",
            "version",
            "active",
            "updated_at",
            "dev",
        },
        "subnet_capacity_scenarios": {
            "node_id",
            "name",
            "version",
            "active",
            "updated_at",
            "dev",
        },
        "subnet_runtime_projection": {
            "node_id",
            "captured_at",
            "node_names_json",
            "primary_node_name",
            "ready",
            "node_state",
            "route_mode",
            "connected_to_hub",
            "build_json",
            "update_status_json",
            "last_result_json",
            "hub_control_request_json",
            "snapshot_json",
            "updated_at",
        },
    }

    @classmethod
    def _schema_is_current(cls, con) -> bool:
        for table, required in cls._SCHEMA_COLUMNS.items():
            columns = {
                str(row[1])
                for row in con.execute(f'PRAGMA table_info("{table}")').fetchall()
            }
            if not required.issubset(columns):
                return False
        indexes = {
            str(row[1])
            for row in con.execute('PRAGMA index_list("subnet_nodes")').fetchall()
        }
        if "idx_subnet_nodes_subnet_node_id" not in indexes:
            return False
        return True

    def _ensure_schema(self) -> None:
        with self.sql.connect() as con:
            if self._schema_is_current(con):
                return
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_nodes (
                  node_id     TEXT PRIMARY KEY,
                  subnet_id   TEXT NOT NULL,
                  roles_json  TEXT NOT NULL,
                  hostname    TEXT,
                  base_url    TEXT,
                  node_state  TEXT NOT NULL DEFAULT 'ready',
                  last_seen   REAL,
                  created_at  REAL NOT NULL,
                  updated_at  REAL NOT NULL,
                  resource_revision INTEGER NOT NULL DEFAULT 1
                )
                """
            )
            try:
                con.execute(
                    "ALTER TABLE subnet_nodes ADD COLUMN resource_revision INTEGER NOT NULL DEFAULT 1"
                )
            except Exception:
                pass
            try:
                con.execute("ALTER TABLE subnet_nodes ADD COLUMN node_state TEXT NOT NULL DEFAULT 'ready'")
            except Exception:
                pass
            try:
                con.execute("ALTER TABLE subnet_nodes ADD COLUMN display_index INTEGER")
            except Exception:
                pass
            try:
                con.execute("ALTER TABLE subnet_nodes ADD COLUMN accent_index INTEGER")
            except Exception:
                pass
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_capacity_io (
                  node_id     TEXT NOT NULL,
                  io_type     TEXT NOT NULL,
                  capabilities_json TEXT NOT NULL,
                  priority    INTEGER NOT NULL DEFAULT 50,
                  id_hint     TEXT NOT NULL DEFAULT '',
                  updated_at  REAL NOT NULL,
                  PRIMARY KEY (node_id, io_type, id_hint)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_capacity_skills (
                  node_id     TEXT NOT NULL,
                  name        TEXT NOT NULL,
                  version     TEXT NOT NULL,
                  active      INTEGER NOT NULL,
                  updated_at  REAL NOT NULL,
                  PRIMARY KEY (node_id, name)
                )
                """
            )
            # best-effort add dev flag for existing DBs
            try:
                con.execute("ALTER TABLE subnet_capacity_skills ADD COLUMN dev INTEGER NOT NULL DEFAULT 0")
            except Exception:
                pass
            # scenarios capacity table
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_capacity_scenarios (
                  node_id     TEXT NOT NULL,
                  name        TEXT NOT NULL,
                  version     TEXT NOT NULL,
                  active      INTEGER NOT NULL,
                  updated_at  REAL NOT NULL,
                  dev         INTEGER NOT NULL DEFAULT 0,
                  PRIMARY KEY (node_id, name)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_runtime_projection (
                  node_id                  TEXT PRIMARY KEY,
                  captured_at              REAL,
                  node_names_json          TEXT NOT NULL DEFAULT '[]',
                  primary_node_name        TEXT,
                  ready                    INTEGER,
                  node_state               TEXT,
                  route_mode               TEXT,
                  connected_to_hub         INTEGER,
                  build_json               TEXT NOT NULL DEFAULT '{}',
                  update_status_json       TEXT NOT NULL DEFAULT '{}',
                  last_result_json         TEXT NOT NULL DEFAULT '{}',
                  hub_control_request_json TEXT NOT NULL DEFAULT '{}',
                  snapshot_json            TEXT NOT NULL DEFAULT '{}',
                  updated_at               REAL NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_node_registry_state (
                  singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                  epoch_id TEXT NOT NULL,
                  sequence INTEGER NOT NULL CHECK (sequence >= 0)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_node_registry_changes (
                  sequence INTEGER PRIMARY KEY,
                  node_id TEXT NOT NULL,
                  kind TEXT NOT NULL CHECK (kind IN ('upsert', 'remove')),
                  resource_revision INTEGER NOT NULL CHECK (resource_revision >= 1),
                  changed_at REAL NOT NULL
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_node_registry_scope_state (
                  subnet_id TEXT PRIMARY KEY,
                  epoch_id TEXT NOT NULL,
                  sequence INTEGER NOT NULL CHECK (sequence >= 0)
                )
                """
            )
            con.execute(
                """
                CREATE TABLE IF NOT EXISTS subnet_node_registry_scope_changes (
                  subnet_id TEXT NOT NULL,
                  sequence INTEGER NOT NULL CHECK (sequence >= 1),
                  node_id TEXT NOT NULL,
                  kind TEXT NOT NULL CHECK (kind IN ('upsert', 'remove')),
                  resource_revision INTEGER NOT NULL CHECK (resource_revision >= 1),
                  changed_at REAL NOT NULL,
                  PRIMARY KEY (subnet_id, sequence)
                )
                """
            )
            con.execute(
                "INSERT OR IGNORE INTO subnet_node_registry_state(singleton, epoch_id, sequence) VALUES(1, ?, 0)",
                (uuid.uuid4().hex,),
            )
            con.execute(
                "INSERT OR IGNORE INTO subnet_node_registry_scope_state(subnet_id, epoch_id, sequence) "
                "SELECT DISTINCT subnet_id, (SELECT epoch_id FROM subnet_node_registry_state WHERE singleton=1), 0 "
                "FROM subnet_nodes WHERE TRIM(subnet_id) <> ''"
            )
            con.execute(
                "CREATE INDEX IF NOT EXISTS idx_subnet_nodes_subnet_node_id "
                "ON subnet_nodes(subnet_id, node_id)"
            )
            con.commit()

    def _next_display_index(self, con) -> int:
        cur = con.execute("SELECT MAX(display_index) FROM subnet_nodes WHERE display_index IS NOT NULL AND display_index >= 1")
        row = cur.fetchone()
        try:
            current = int(row[0]) if row and row[0] is not None else 0
        except Exception:
            current = 0
        return max(1, current + 1)

    def _assigned_display_fields(self, con, *, node_id: str, roles: list[str]) -> tuple[int, int]:
        cur = con.execute("SELECT display_index, accent_index FROM subnet_nodes WHERE node_id=?", (node_id,))
        row = cur.fetchone()
        existing_index = None
        existing_accent = None
        if row:
            try:
                existing_index = int(row[0]) if row[0] is not None else None
            except Exception:
                existing_index = None
            try:
                existing_accent = int(row[1]) if row[1] is not None else None
            except Exception:
                existing_accent = None
        if existing_index is None:
            role_tokens = {str(item or "").strip().lower() for item in roles if str(item or "").strip()}
            existing_index = 0 if "hub" in role_tokens and "member" not in role_tokens else self._next_display_index(con)
        palette_len = max(1, len(node_color_palette()))
        if existing_accent is None:
            existing_accent = existing_index % palette_len
        return existing_index, existing_accent

    # -------------------- nodes --------------------
    @staticmethod
    def _node_descriptor(
        node_id: str, subnet_id: str, roles: list[str], hostname: Any,
    ) -> tuple[Any, ...]:
        # Liveness, runtime, capacity and endpoint observations have independent
        # freshness. This owner revision covers only stable directory identity.
        return (node_id, subnet_id, tuple(sorted(set(roles))), str(hostname or "").strip())

    @staticmethod
    def _append_node_registry_change(
        con: Any, *, node_id: str, kind: str, resource_revision: int, changed_at: float,
    ) -> int:
        row = con.execute(
            "SELECT epoch_id, sequence FROM subnet_node_registry_state WHERE singleton=1"
        ).fetchone()
        if row is None:
            raise RuntimeError("subnet node registry state is unavailable")
        sequence = int(row[1]) + 1
        con.execute(
            "UPDATE subnet_node_registry_state SET sequence=? WHERE singleton=1",
            (sequence,),
        )
        con.execute(
            "INSERT INTO subnet_node_registry_changes("
            "sequence, node_id, kind, resource_revision, changed_at) VALUES(?,?,?,?,?)",
            (sequence, node_id, kind, resource_revision, changed_at),
        )
        if sequence > _NODE_CHANGE_RETENTION:
            con.execute(
                "DELETE FROM subnet_node_registry_changes WHERE sequence<=?",
                (sequence - _NODE_CHANGE_RETENTION,),
            )
        return sequence

    @staticmethod
    def _append_node_registry_scope_change(
        con: Any,
        *,
        subnet_id: str,
        node_id: str,
        kind: str,
        resource_revision: int,
        changed_at: float,
    ) -> int:
        scope = str(subnet_id or "").strip()
        if not scope:
            raise ValueError("scoped node change requires a subnet id")
        owner = con.execute(
            "SELECT epoch_id FROM subnet_node_registry_state WHERE singleton=1"
        ).fetchone()
        if owner is None:
            raise RuntimeError("subnet node registry state is unavailable")
        con.execute(
            "INSERT OR IGNORE INTO subnet_node_registry_scope_state(subnet_id, epoch_id, sequence) "
            "VALUES(?,?,0)",
            (scope, str(owner[0])),
        )
        row = con.execute(
            "SELECT sequence FROM subnet_node_registry_scope_state WHERE subnet_id=?",
            (scope,),
        ).fetchone()
        if row is None:
            raise RuntimeError("subnet node scoped registry state is unavailable")
        sequence = int(row[0]) + 1
        con.execute(
            "UPDATE subnet_node_registry_scope_state SET sequence=? WHERE subnet_id=?",
            (sequence, scope),
        )
        con.execute(
            "INSERT INTO subnet_node_registry_scope_changes("
            "subnet_id, sequence, node_id, kind, resource_revision, changed_at) "
            "VALUES(?,?,?,?,?,?)",
            (scope, sequence, node_id, kind, resource_revision, changed_at),
        )
        if sequence > _NODE_CHANGE_RETENTION:
            con.execute(
                "DELETE FROM subnet_node_registry_scope_changes "
                "WHERE subnet_id=? AND sequence<=?",
                (scope, sequence - _NODE_CHANGE_RETENTION),
            )
        return sequence

    def upsert_node(self, node: Dict[str, Any]) -> None:
        node_id = str(node.get("node_id") or "").strip()
        if not node_id:
            raise ValueError("node_id is required")
        subnet_id = str(node.get("subnet_id") or "").strip()
        role_items = [str(item or "").strip().lower() for item in list(node.get("roles") or []) if str(item or "").strip()]
        roles = json.dumps(role_items, ensure_ascii=False)
        hostname = node.get("hostname")
        base_url = node.get("base_url")
        node_state = str(node.get("node_state") or "ready")
        last_seen = float(node.get("last_seen") or 0.0)
        now = _now()
        with self.sql.connect() as con:
            _configure_reconstructible_projection_write(con)
            con.execute("BEGIN IMMEDIATE")
            previous = con.execute(
                "SELECT subnet_id, roles_json, hostname, resource_revision FROM subnet_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
            previous_descriptor = None
            previous_revision = 0
            if previous is not None:
                previous_roles = json.loads(previous[1] or "[]")
                previous_descriptor = self._node_descriptor(
                    node_id, str(previous[0] or ""), previous_roles, previous[2],
                )
                previous_revision = int(previous[3] or 1)
            descriptor = self._node_descriptor(node_id, subnet_id, role_items, hostname)
            changed = previous_descriptor != descriptor
            resource_revision = (
                1 if previous is None else previous_revision + (1 if changed else 0)
            )
            display_index, accent_index = self._assigned_display_fields(
                con,
                node_id=node_id,
                roles=role_items,
            )
            con.execute(
                """
                INSERT INTO subnet_nodes(node_id, subnet_id, roles_json, hostname, base_url, node_state, last_seen, display_index, accent_index, created_at, updated_at, resource_revision)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(node_id) DO UPDATE SET
                  subnet_id=excluded.subnet_id,
                  roles_json=excluded.roles_json,
                  hostname=excluded.hostname,
                  base_url=excluded.base_url,
                  node_state=excluded.node_state,
                  last_seen=excluded.last_seen,
                  display_index=COALESCE(subnet_nodes.display_index, excluded.display_index),
                  accent_index=COALESCE(subnet_nodes.accent_index, excluded.accent_index),
                  updated_at=excluded.updated_at,
                  resource_revision=excluded.resource_revision
                """,
                (
                    node_id,
                    subnet_id,
                    roles,
                    hostname,
                    base_url,
                    node_state,
                    last_seen,
                    display_index,
                    accent_index,
                    now,
                    now,
                    resource_revision,
                ),
            )
            if changed:
                self._append_node_registry_change(
                    con,
                    node_id=node_id,
                    kind="upsert",
                    resource_revision=resource_revision,
                    changed_at=now,
                )
                previous_subnet_id = str(previous[0] or "").strip() if previous is not None else ""
                current_subnet_id = subnet_id.strip()
                if previous_subnet_id and previous_subnet_id != current_subnet_id:
                    self._append_node_registry_scope_change(
                        con,
                        subnet_id=previous_subnet_id,
                        node_id=node_id,
                        kind="remove",
                        resource_revision=max(1, previous_revision),
                        changed_at=now,
                    )
                if current_subnet_id:
                    self._append_node_registry_scope_change(
                        con,
                        subnet_id=current_subnet_id,
                        node_id=node_id,
                        kind="upsert",
                        resource_revision=resource_revision,
                        changed_at=now,
                    )
            con.commit()

    def node_registry_snapshot(self) -> dict[str, Any]:
        """Read stable node descriptors and their owner cut in one SQLite snapshot."""
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            state = con.execute(
                "SELECT epoch_id, sequence FROM subnet_node_registry_state WHERE singleton=1"
            ).fetchone()
            rows = con.execute(
                "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                "FROM subnet_nodes ORDER BY node_id"
            ).fetchall()
            if state is None:
                raise RuntimeError("subnet node registry state is unavailable")
        return {
            "epoch_id": str(state[0]),
            "sequence": int(state[1]),
            "records": self._node_registry_records(rows),
        }

    @staticmethod
    def _node_registry_records(rows: list[Any] | tuple[Any, ...]) -> tuple[dict[str, Any], ...]:
        return tuple(
            {
                "node_id": str(row[0]),
                "subnet_id": str(row[1]),
                "roles": tuple(sorted(set(json.loads(row[2] or "[]")))),
                "hostname": str(row[3] or "").strip() or None,
                "resource_revision": int(row[4]),
            }
            for row in rows
        )

    def node_registry_page(
        self, *, epoch_id: str | None = None, sequence: int | None = None,
        after_node_id: str | None = None, limit: int = MAX_REGISTRY_PAGE_ITEMS,
        subnet_id: str | None = None,
    ) -> dict[str, Any]:
        """Read a bounded keyset page pinned to one owner descriptor cut.

        Subsequent pages supply both the returned epoch/sequence and the
        previous page's last node id. Any owner mutation forces a resnapshot.
        An optional subnet filter uses the stable (subnet_id, node_id) index;
        the cut remains owner-local and therefore invalidates on any descriptor
        mutation in this SubnetRepo.
        """
        if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS:
            raise ValueError("invalid node registry page limit")
        if (epoch_id is None) != (sequence is None):
            raise ValueError("node registry page cut is incomplete")
        if epoch_id is not None and (not isinstance(epoch_id, str) or not epoch_id.strip()):
            raise ValueError("invalid node registry page epoch")
        if sequence is not None and (type(sequence) is not int or sequence < 0):
            raise ValueError("invalid node registry page sequence")
        if after_node_id is not None and (
            not isinstance(after_node_id, str) or not after_node_id.strip() or epoch_id is None
        ):
            raise ValueError("invalid node registry page anchor")
        if subnet_id is not None and (not isinstance(subnet_id, str) or not subnet_id.strip()):
            raise ValueError("invalid node registry subnet scope")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            state = con.execute(
                "SELECT epoch_id, sequence FROM subnet_node_registry_state WHERE singleton=1"
            ).fetchone()
            if state is None:
                raise RuntimeError("subnet node registry state is unavailable")
            current_epoch, current_sequence = str(state[0]), int(state[1])
            if epoch_id is not None and (
                epoch_id != current_epoch or sequence != current_sequence
            ):
                return {
                    "status": "resync_required", "epoch_id": current_epoch,
                    "sequence": current_sequence, "records": (),
                    "next_anchor": None, "has_more": False,
                }
            if subnet_id is None:
                rows = con.execute(
                    "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                    "FROM subnet_nodes WHERE node_id>? ORDER BY node_id LIMIT ?",
                    (after_node_id or "", limit + 1),
                ).fetchall()
            else:
                rows = con.execute(
                    "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                    "FROM subnet_nodes WHERE subnet_id=? AND node_id>? ORDER BY node_id LIMIT ?",
                    (subnet_id.strip(), after_node_id or "", limit + 1),
                ).fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        return {
            "status": "ready", "epoch_id": current_epoch,
            "sequence": current_sequence,
            "records": self._node_registry_records(page_rows),
            "next_anchor": str(page_rows[-1][0]) if has_more and page_rows else None,
            "has_more": has_more,
        }

    def node_registry_get(
        self, node_id: str, *, epoch_id: str | None = None,
        sequence: int | None = None, subnet_id: str | None = None,
    ) -> dict[str, Any]:
        """Address one stable node descriptor at the current or exact owner cut."""
        identity = str(node_id or "").strip()
        if not identity:
            raise ValueError("node_id is required")
        if (epoch_id is None) != (sequence is None):
            raise ValueError("node registry get cut is incomplete")
        if epoch_id is not None and (not isinstance(epoch_id, str) or not epoch_id.strip()):
            raise ValueError("invalid node registry get epoch")
        if sequence is not None and (type(sequence) is not int or sequence < 0):
            raise ValueError("invalid node registry get sequence")
        if subnet_id is not None and (not isinstance(subnet_id, str) or not subnet_id.strip()):
            raise ValueError("invalid node registry subnet scope")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            state = con.execute(
                "SELECT epoch_id, sequence FROM subnet_node_registry_state WHERE singleton=1"
            ).fetchone()
            if state is None:
                raise RuntimeError("subnet node registry state is unavailable")
            current_epoch, current_sequence = str(state[0]), int(state[1])
            if epoch_id is not None and (
                epoch_id != current_epoch or sequence != current_sequence
            ):
                return {
                    "status": "resync_required", "epoch_id": current_epoch,
                    "sequence": current_sequence, "record": None,
                }
            if subnet_id is None:
                row = con.execute(
                    "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                    "FROM subnet_nodes WHERE node_id=?",
                    (identity,),
                ).fetchone()
            else:
                row = con.execute(
                    "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                    "FROM subnet_nodes WHERE node_id=? AND subnet_id=?",
                    (identity, subnet_id.strip()),
                ).fetchone()
        record = self._node_registry_records([row])[0] if row is not None else None
        return {
            "status": "ready" if record is not None else "not_found",
            "epoch_id": current_epoch, "sequence": current_sequence,
            "record": record,
        }

    def node_registry_changes(
        self, *, epoch_id: str, after_sequence: int, limit: int,
    ) -> dict[str, Any]:
        """Read a bounded owner-local change slice; stale cuts require resync."""
        if not isinstance(epoch_id, str) or not epoch_id.strip():
            raise ValueError("node registry epoch is required")
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("invalid node registry sequence")
        if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_CHANGE_BATCH_ITEMS:
            raise ValueError("invalid node registry change limit")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            state = con.execute(
                "SELECT epoch_id, sequence FROM subnet_node_registry_state WHERE singleton=1"
            ).fetchone()
            if state is None:
                raise RuntimeError("subnet node registry state is unavailable")
            current_epoch, current_sequence = str(state[0]), int(state[1])
            minimum = con.execute(
                "SELECT MIN(sequence) FROM subnet_node_registry_changes"
            ).fetchone()[0]
            if current_epoch != epoch_id or after_sequence > current_sequence:
                resync = True
            elif minimum is not None and after_sequence < int(minimum) - 1:
                resync = True
            else:
                resync = False
                rows = con.execute(
                    "SELECT sequence, node_id, kind, resource_revision, changed_at "
                    "FROM subnet_node_registry_changes WHERE sequence>? ORDER BY sequence LIMIT ?",
                    (after_sequence, limit + 1),
                ).fetchall()
                expected_rows = min(limit + 1, current_sequence - after_sequence)
                if len(rows) != expected_rows:
                    resync = True
                expected_sequence = after_sequence + 1
                for row in rows:
                    if int(row[0]) != expected_sequence or int(row[0]) > current_sequence:
                        resync = True
                        break
                    expected_sequence += 1
                if not rows and after_sequence < current_sequence:
                    resync = True
        if resync:
            return {
                "status": "resync_required", "epoch_id": current_epoch,
                "sequence": current_sequence, "current_sequence": current_sequence,
                "changes": (), "has_more": False,
            }
        has_more = len(rows) > limit
        changes = rows[:limit]
        next_sequence = int(changes[-1][0]) if changes else after_sequence
        return {
            "status": "ready", "epoch_id": current_epoch,
            "sequence": next_sequence, "current_sequence": current_sequence,
            "changes": tuple({
                "sequence": int(row[0]), "node_id": str(row[1]), "kind": str(row[2]),
                "resource_revision": int(row[3]), "changed_at": float(row[4]),
            } for row in changes),
            "has_more": has_more,
        }

    @staticmethod
    def _node_registry_scope_state(con: Any, subnet_id: str) -> tuple[str, int]:
        owner = con.execute(
            "SELECT epoch_id FROM subnet_node_registry_state WHERE singleton=1"
        ).fetchone()
        if owner is None:
            raise RuntimeError("subnet node registry state is unavailable")
        row = con.execute(
            "SELECT epoch_id, sequence FROM subnet_node_registry_scope_state WHERE subnet_id=?",
            (subnet_id,),
        ).fetchone()
        if row is None:
            # Empty scopes start at the current owner epoch and sequence zero.
            # The first scoped mutation creates the explicit state row.
            return str(owner[0]), 0
        return str(row[0]), int(row[1])

    def node_registry_scope_state(self, subnet_id: str) -> dict[str, Any]:
        """Read the scope-local descriptor checkpoint without exposing changes."""
        scope = str(subnet_id or "").strip()
        if not scope:
            raise ValueError("node registry subnet scope is required")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            epoch_id, sequence = self._node_registry_scope_state(con, scope)
        return {"status": "ready", "epoch_id": epoch_id, "sequence": sequence}

    def node_registry_scoped_page(
        self,
        subnet_id: str,
        *,
        epoch_id: str | None = None,
        sequence: int | None = None,
        after_node_id: str | None = None,
        limit: int = MAX_REGISTRY_PAGE_ITEMS,
    ) -> dict[str, Any]:
        """Read a bounded subnet-local page pinned to its own change sequence."""
        scope = str(subnet_id or "").strip()
        if not scope:
            raise ValueError("node registry subnet scope is required")
        if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_PAGE_ITEMS:
            raise ValueError("invalid node registry page limit")
        if (epoch_id is None) != (sequence is None):
            raise ValueError("node registry page cut is incomplete")
        if epoch_id is not None and (not isinstance(epoch_id, str) or not epoch_id.strip()):
            raise ValueError("invalid node registry page epoch")
        if sequence is not None and (type(sequence) is not int or sequence < 0):
            raise ValueError("invalid node registry page sequence")
        if after_node_id is not None and (
            not isinstance(after_node_id, str) or not after_node_id.strip() or epoch_id is None
        ):
            raise ValueError("invalid node registry page anchor")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            current_epoch, current_sequence = self._node_registry_scope_state(con, scope)
            if epoch_id is not None and (epoch_id != current_epoch or sequence != current_sequence):
                return {
                    "status": "resync_required", "epoch_id": current_epoch,
                    "sequence": current_sequence, "records": (),
                    "next_anchor": None, "has_more": False,
                }
            rows = con.execute(
                "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                "FROM subnet_nodes WHERE subnet_id=? AND node_id>? ORDER BY node_id LIMIT ?",
                (scope, after_node_id or "", limit + 1),
            ).fetchall()
        has_more = len(rows) > limit
        page_rows = rows[:limit]
        return {
            "status": "ready", "epoch_id": current_epoch,
            "sequence": current_sequence,
            "records": self._node_registry_records(page_rows),
            "next_anchor": str(page_rows[-1][0]) if has_more and page_rows else None,
            "has_more": has_more,
        }

    def node_registry_scoped_get(
        self,
        subnet_id: str,
        node_id: str,
        *,
        epoch_id: str | None = None,
        sequence: int | None = None,
    ) -> dict[str, Any]:
        """Address one node only inside its subnet and optional exact cut."""
        scope = str(subnet_id or "").strip()
        identity = str(node_id or "").strip()
        if not scope or not identity:
            raise ValueError("node registry subnet and node ids are required")
        if (epoch_id is None) != (sequence is None):
            raise ValueError("node registry get cut is incomplete")
        if epoch_id is not None and (not isinstance(epoch_id, str) or not epoch_id.strip()):
            raise ValueError("invalid node registry get epoch")
        if sequence is not None and (type(sequence) is not int or sequence < 0):
            raise ValueError("invalid node registry get sequence")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            current_epoch, current_sequence = self._node_registry_scope_state(con, scope)
            if epoch_id is not None and (epoch_id != current_epoch or sequence != current_sequence):
                return {
                    "status": "resync_required", "epoch_id": current_epoch,
                    "sequence": current_sequence, "record": None,
                }
            row = con.execute(
                "SELECT node_id, subnet_id, roles_json, hostname, resource_revision "
                "FROM subnet_nodes WHERE subnet_id=? AND node_id=?",
                (scope, identity),
            ).fetchone()
        record = self._node_registry_records([row])[0] if row is not None else None
        return {
            "status": "ready" if record is not None else "not_found",
            "epoch_id": current_epoch, "sequence": current_sequence,
            "record": record,
        }

    def node_registry_scoped_changes(
        self,
        subnet_id: str,
        *,
        epoch_id: str,
        after_sequence: int,
        limit: int,
    ) -> dict[str, Any]:
        """Read only this subnet's ordered changes; gaps require resnapshot."""
        scope = str(subnet_id or "").strip()
        if not scope or not isinstance(epoch_id, str) or not epoch_id.strip():
            raise ValueError("node registry subnet and epoch are required")
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("invalid node registry sequence")
        if type(limit) is not int or not 1 <= limit <= MAX_REGISTRY_CHANGE_BATCH_ITEMS:
            raise ValueError("invalid node registry change limit")
        with self.sql.connect(read_only=True) as con:
            con.execute("BEGIN")
            current_epoch, current_sequence = self._node_registry_scope_state(con, scope)
            minimum = con.execute(
                "SELECT MIN(sequence) FROM subnet_node_registry_scope_changes WHERE subnet_id=?",
                (scope,),
            ).fetchone()[0]
            if epoch_id != current_epoch or after_sequence > current_sequence:
                resync = True
            elif minimum is not None and after_sequence < int(minimum) - 1:
                resync = True
            else:
                resync = False
                rows = con.execute(
                    "SELECT sequence, node_id, kind, resource_revision, changed_at "
                    "FROM subnet_node_registry_scope_changes "
                    "WHERE subnet_id=? AND sequence>? ORDER BY sequence LIMIT ?",
                    (scope, after_sequence, limit + 1),
                ).fetchall()
                expected_rows = min(limit + 1, current_sequence - after_sequence)
                if len(rows) != expected_rows:
                    resync = True
                expected_sequence = after_sequence + 1
                for row in rows:
                    if int(row[0]) != expected_sequence or int(row[0]) > current_sequence:
                        resync = True
                        break
                    expected_sequence += 1
                if not rows and after_sequence < current_sequence:
                    resync = True
        if resync:
            return {
                "status": "resync_required", "epoch_id": current_epoch,
                "sequence": current_sequence, "current_sequence": current_sequence,
                "changes": (), "has_more": False,
            }
        has_more = len(rows) > limit
        changes = rows[:limit]
        next_sequence = int(changes[-1][0]) if changes else after_sequence
        return {
            "status": "ready", "epoch_id": current_epoch,
            "sequence": next_sequence, "current_sequence": current_sequence,
            "changes": tuple({
                "sequence": int(row[0]), "node_id": str(row[1]), "kind": str(row[2]),
                "resource_revision": int(row[3]), "changed_at": float(row[4]),
            } for row in changes),
            "has_more": has_more,
        }

    def touch_heartbeat(
        self,
        node_id: str,
        last_seen: float,
        capacity: Optional[Dict[str, Any]] = None,
        *,
        node_state: str | None = None,
        base_url: str | None = None,
    ) -> None:
        for attempt in range(4):
            try:
                with self.sql.connect() as con:
                    changed: set[str] = set()
                    target: dict[str, Any] | None = None
                    if capacity:
                        current = self._capacity_snapshot_from_connection(con, node_id)
                        target, changed = self._merged_capacity_snapshot(
                            current,
                            capacity,
                            partial=True,
                        )
                    persisted = con.execute(
                        "SELECT last_seen, node_state, base_url FROM subnet_nodes WHERE node_id=?",
                        (node_id,),
                    ).fetchone()
                    previous_last_seen = (
                        float(persisted[0] or 0.0) if persisted is not None else 0.0
                    )
                    state_changed = bool(
                        persisted is not None
                        and node_state is not None
                        and str(persisted[1] or "ready") != str(node_state or "ready")
                    )
                    normalized_base_url = str(base_url or "").strip() or None
                    base_url_changed = bool(
                        persisted is not None
                        and base_url is not None
                        and (str(persisted[2] or "").strip() or None)
                        != normalized_base_url
                    )
                    heartbeat_age = float(last_seen) - previous_last_seen
                    if (
                        persisted is not None
                        and not changed
                        and not state_changed
                        and not base_url_changed
                        and heartbeat_age < _DURABLE_HEARTBEAT_INTERVAL_S
                    ):
                        return
                    _configure_reconstructible_projection_write(con)
                    if node_state is not None and base_url is not None:
                        con.execute(
                            "UPDATE subnet_nodes SET last_seen=?, node_state=?, base_url=?, updated_at=? WHERE node_id=?",
                            (float(last_seen), str(node_state or "ready"), normalized_base_url, _now(), node_id),
                        )
                    elif node_state is not None:
                        con.execute(
                            "UPDATE subnet_nodes SET last_seen=?, node_state=?, updated_at=? WHERE node_id=?",
                            (float(last_seen), str(node_state or "ready"), _now(), node_id),
                        )
                    elif base_url is not None:
                        con.execute(
                            "UPDATE subnet_nodes SET last_seen=?, base_url=?, updated_at=? WHERE node_id=?",
                            (float(last_seen), str(base_url or "").strip() or None, _now(), node_id),
                        )
                    else:
                        con.execute(
                            "UPDATE subnet_nodes SET last_seen=?, updated_at=? WHERE node_id=?",
                            (float(last_seen), _now(), node_id),
                        )
                    if target is not None and changed:
                        self._replace_capacity_tables(
                            con,
                            node_id,
                            target,
                            collections=changed,
                            updated_at=_now(),
                        )
                    con.commit()
                break
            except sqlite3.OperationalError as exc:
                if not _sqlite_locked(exc) or attempt >= 3:
                    raise
                time.sleep(0.05 * (attempt + 1))
        if "io" in changed:
            self._io_capacity_cache.pop(node_id, None)
        if "skills" in changed:
            self._skill_capacity_cache.pop(node_id, None)
        if "scenarios" in changed:
            self._scenario_capacity_cache.pop(node_id, None)

    def list_nodes(self) -> List[Dict[str, Any]]:
        with self.sql.connect() as con:
            cur = con.execute(
                "SELECT node_id, subnet_id, roles_json, hostname, base_url, node_state, last_seen, display_index, accent_index, created_at, updated_at FROM subnet_nodes"
            )
            rows = []
            for r in cur.fetchall():
                rows.append(
                    {
                        "node_id": r[0],
                        "subnet_id": r[1],
                        "roles": json.loads(r[2] or "[]"),
                        "hostname": r[3],
                        "base_url": r[4],
                        "node_state": r[5] or "ready",
                        "last_seen": r[6],
                        "display_index": r[7],
                        "accent_index": r[8],
                        "created_at": r[9],
                        "updated_at": r[10],
                    }
                )
            return rows

    def get_node(self, node_id: str) -> Optional[Dict[str, Any]]:
        with self.sql.connect() as con:
            cur = con.execute(
                "SELECT node_id, subnet_id, roles_json, hostname, base_url, node_state, last_seen, display_index, accent_index, created_at, updated_at FROM subnet_nodes WHERE node_id=?",
                (node_id,),
            )
            r = cur.fetchone()
            if not r:
                return None
            return {
                "node_id": r[0],
                "subnet_id": r[1],
                "roles": json.loads(r[2] or "[]"),
                "hostname": r[3],
                "base_url": r[4],
                "node_state": r[5] or "ready",
                "last_seen": r[6],
                "display_index": r[7],
                "accent_index": r[8],
                "created_at": r[9],
                "updated_at": r[10],
            }

    def upsert_runtime_projection(self, node_id: str, payload: Dict[str, Any] | None) -> None:
        projection = _normalize_runtime_projection_payload(payload)
        now = _now()
        ready = projection.get("ready")
        connected_to_subnet = projection.get("connected_to_subnet")
        with self.sql.connect() as con:
            _configure_reconstructible_projection_write(con)
            con.execute(
                """
                INSERT INTO subnet_runtime_projection(
                  node_id,
                  captured_at,
                  node_names_json,
                  primary_node_name,
                  ready,
                  node_state,
                  route_mode,
                  connected_to_hub,
                  build_json,
                  update_status_json,
                  last_result_json,
                  hub_control_request_json,
                  snapshot_json,
                  updated_at
                )
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(node_id) DO UPDATE SET
                  captured_at=excluded.captured_at,
                  node_names_json=excluded.node_names_json,
                  primary_node_name=excluded.primary_node_name,
                  ready=excluded.ready,
                  node_state=excluded.node_state,
                  route_mode=excluded.route_mode,
                  connected_to_hub=excluded.connected_to_hub,
                  build_json=excluded.build_json,
                  update_status_json=excluded.update_status_json,
                  last_result_json=excluded.last_result_json,
                  hub_control_request_json=excluded.hub_control_request_json,
                  snapshot_json=excluded.snapshot_json,
                  updated_at=excluded.updated_at
                """,
                (
                    node_id,
                    projection.get("captured_at"),
                    json.dumps(list(projection.get("node_names") or []), ensure_ascii=False),
                    projection.get("primary_node_name") or None,
                    (1 if ready is True else 0 if ready is False else None),
                    projection.get("node_state") or None,
                    projection.get("route_mode") or None,
                    (
                        1
                        if connected_to_subnet is True
                        else 0
                        if connected_to_subnet is False
                        else None
                    ),
                    json.dumps(projection.get("build") or {}, ensure_ascii=False),
                    json.dumps(projection.get("update_status") or {}, ensure_ascii=False),
                    json.dumps(projection.get("last_result") or {}, ensure_ascii=False),
                    json.dumps(projection.get("hub_control_request") or {}, ensure_ascii=False),
                    json.dumps(projection.get("snapshot") or {}, ensure_ascii=False),
                    now,
                ),
            )
            con.commit()
        self._runtime_projection_cache.pop(node_id, None)

    def touch_runtime_projection(self, node_id: str, *, captured_at: float | None = None, node_state: str | None = None) -> None:
        fields: list[str] = []
        params: list[Any] = []
        if captured_at is not None:
            try:
                params.append(float(captured_at))
            except Exception:
                params.append(None)
            fields.append("captured_at=?")
        if node_state is not None:
            fields.append("node_state=?")
            params.append(str(node_state or "ready"))
        fields.append("updated_at=?")
        params.append(_now())
        params.append(node_id)
        with self.sql.connect() as con:
            _configure_reconstructible_projection_write(con)
            con.execute(
                f"UPDATE subnet_runtime_projection SET {', '.join(fields)} WHERE node_id=?",
                tuple(params),
            )
            con.commit()
        self._runtime_projection_cache.pop(node_id, None)

    def touch_heartbeat_and_runtime_projection(
        self,
        node_id: str,
        last_seen: float,
        *,
        captured_at: float | None = None,
        node_state: str | None = None,
    ) -> None:
        """Refresh member liveness and its runtime projection in one commit."""

        projection_fields: list[str] = []
        projection_params: list[Any] = []
        if captured_at is not None:
            try:
                projection_params.append(float(captured_at))
            except Exception:
                projection_params.append(None)
            projection_fields.append("captured_at=?")
        if node_state is not None:
            projection_fields.append("node_state=?")
            projection_params.append(str(node_state or "ready"))
        projection_fields.append("updated_at=?")
        projection_params.append(_now())
        projection_params.append(node_id)
        with self.sql.connect() as con:
            persisted = con.execute(
                "SELECT last_seen, node_state FROM subnet_nodes WHERE node_id=?",
                (node_id,),
            ).fetchone()
            projection_exists = con.execute(
                "SELECT 1 FROM subnet_runtime_projection WHERE node_id=?",
                (node_id,),
            ).fetchone()
            previous_last_seen = (
                float(persisted[0] or 0.0) if persisted is not None else 0.0
            )
            state_changed = bool(
                persisted is not None
                and node_state is not None
                and str(persisted[1] or "ready") != str(node_state or "ready")
            )
            if (
                persisted is not None
                and projection_exists is not None
                and not state_changed
                and float(last_seen) - previous_last_seen
                < _DURABLE_HEARTBEAT_INTERVAL_S
            ):
                return
            _configure_reconstructible_projection_write(con)
            if node_state is not None:
                con.execute(
                    "UPDATE subnet_nodes SET last_seen=?, node_state=?, updated_at=? WHERE node_id=?",
                    (float(last_seen), str(node_state or "ready"), _now(), node_id),
                )
            else:
                con.execute(
                    "UPDATE subnet_nodes SET last_seen=?, updated_at=? WHERE node_id=?",
                    (float(last_seen), _now(), node_id),
                )
            con.execute(
                f"UPDATE subnet_runtime_projection SET {', '.join(projection_fields)} WHERE node_id=?",
                tuple(projection_params),
            )
            con.commit()
        self._runtime_projection_cache.pop(node_id, None)

    def runtime_projection_for_node(self, node_id: str) -> Dict[str, Any]:
        with self.sql.connect() as con:
            cur = con.execute(
                """
                SELECT
                  captured_at,
                  node_names_json,
                  primary_node_name,
                  ready,
                  node_state,
                  route_mode,
                  connected_to_hub,
                  build_json,
                  update_status_json,
                  last_result_json,
                  hub_control_request_json,
                  snapshot_json,
                  updated_at
                FROM subnet_runtime_projection
                WHERE node_id=?
                """,
                (node_id,),
            )
            row = cur.fetchone()
        if not row:
            self._runtime_projection_cache.pop(node_id, None)
            return {}
        cache_key = tuple(row)
        cached = self._runtime_projection_cache.get(node_id)
        if cached is not None and cached[0] == cache_key:
            return dict(cached[1])
        result = {
            "captured_at": row[0],
            "node_names": json.loads(row[1] or "[]"),
            "primary_node_name": row[2] or "",
            "ready": (bool(row[3]) if row[3] is not None else None),
            "node_state": row[4] or "",
            "route_mode": row[5] or "",
            "connected_to_subnet": (bool(row[6]) if row[6] is not None else None),
            "connected_to_hub": (bool(row[6]) if row[6] is not None else None),
            "build": json.loads(row[7] or "{}"),
            "update_status": json.loads(row[8] or "{}"),
            "last_result": json.loads(row[9] or "{}"),
            "hub_control_request": json.loads(row[10] or "{}"),
            "snapshot": json.loads(row[11] or "{}"),
            "updated_at": row[12],
        }
        if len(self._runtime_projection_cache) > 512:
            self._runtime_projection_cache.clear()
        self._runtime_projection_cache[node_id] = (cache_key, result)
        return dict(result)

    # -------------------- capacity --------------------
    def replace_io_capacity(self, node_id: str, io_list: List[Dict[str, Any]]) -> None:
        self.replace_capacity_snapshot(node_id, {"io": io_list or []}, partial=True)

    def replace_skill_capacity(self, node_id: str, skills: List[Dict[str, Any]]) -> None:
        self.replace_capacity_snapshot(node_id, {"skills": skills or []}, partial=True)

    def nodes_with_skill(self, name: str) -> List[Dict[str, Any]]:
        q = (
            "SELECT n.node_id, n.subnet_id, n.roles_json, n.hostname, n.base_url, n.node_state, n.last_seen, n.display_index, n.accent_index, s.version, s.active "
            "FROM subnet_nodes n JOIN subnet_capacity_skills s ON n.node_id=s.node_id WHERE s.name=?"
        )
        with self.sql.connect() as con:
            cur = con.execute(q, (name,))
            out: List[Dict[str, Any]] = []
            for r in cur.fetchall():
                out.append(
                    {
                        "node_id": r[0],
                        "subnet_id": r[1],
                        "roles": json.loads(r[2] or "[]"),
                        "hostname": r[3],
                        "base_url": r[4],
                        "node_state": r[5] or "ready",
                        "last_seen": r[6],
                        "display_index": r[7],
                        "accent_index": r[8],
                        "version": r[9],
                        "active": bool(r[10]),
                    }
                )
            return out

    def clear_all(self) -> None:
        with self.sql.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            new_epoch = uuid.uuid4().hex
            con.execute("DELETE FROM subnet_capacity_io")
            con.execute("DELETE FROM subnet_capacity_skills")
            con.execute("DELETE FROM subnet_capacity_scenarios")
            con.execute("DELETE FROM subnet_runtime_projection")
            con.execute("DELETE FROM subnet_nodes")
            con.execute("DELETE FROM subnet_node_registry_changes")
            con.execute("DELETE FROM subnet_node_registry_scope_changes")
            con.execute(
                "UPDATE subnet_node_registry_state SET epoch_id=?, sequence=0 WHERE singleton=1",
                (new_epoch,),
            )
            con.execute(
                "UPDATE subnet_node_registry_scope_state SET epoch_id=?, sequence=0",
                (new_epoch,),
            )
            con.commit()
        self._runtime_projection_cache.clear()
        self._io_capacity_cache.clear()
        self._skill_capacity_cache.clear()
        self._scenario_capacity_cache.clear()

    def io_for_node(self, node_id: str) -> List[Dict[str, Any]]:
        cached = self._io_capacity_cache.get(node_id)
        if cached is not None:
            return [dict(item) for item in cached]
        with self.sql.connect() as con:
            cur = con.execute(
                "SELECT io_type, capabilities_json, priority, id_hint, updated_at FROM subnet_capacity_io WHERE node_id=?",
                (node_id,),
            )
            out: List[Dict[str, Any]] = []
            for r in cur.fetchall():
                out.append(
                    {
                        "io_type": r[0],
                        "capabilities": json.loads(r[1] or "[]"),
                        "priority": int(r[2] or 50),
                        "id_hint": r[3],
                        "updated_at": r[4],
                    }
                )
            if len(self._io_capacity_cache) > 512:
                self._io_capacity_cache.clear()
            self._io_capacity_cache[node_id] = [dict(item) for item in out]
            return out

    def skills_for_node(self, node_id: str) -> List[Dict[str, Any]]:
        cached = self._skill_capacity_cache.get(node_id)
        if cached is not None:
            return [dict(item) for item in cached]
        with self.sql.connect() as con:
            cur = con.execute(
                "SELECT name, version, active, updated_at, dev FROM subnet_capacity_skills WHERE node_id=?",
                (node_id,),
            )
            out: List[Dict[str, Any]] = []
            for r in cur.fetchall():
                out.append(
                    {
                        "name": r[0],
                        "version": r[1],
                        "active": bool(r[2]),
                        "updated_at": r[3],
                        "dev": bool(r[4]) if len(r) > 4 else False,
                    }
                )
            if len(self._skill_capacity_cache) > 512:
                self._skill_capacity_cache.clear()
            self._skill_capacity_cache[node_id] = [dict(item) for item in out]
            return out

    def replace_scenario_capacity(self, node_id: str, scenarios: List[Dict[str, Any]]) -> None:
        self.replace_capacity_snapshot(
            node_id,
            {"scenarios": scenarios or []},
            partial=True,
        )

    def scenarios_for_node(self, node_id: str) -> List[Dict[str, Any]]:
        cached = self._scenario_capacity_cache.get(node_id)
        if cached is not None:
            return [dict(item) for item in cached]
        with self.sql.connect() as con:
            cur = con.execute(
                "SELECT name, version, active, updated_at, dev FROM subnet_capacity_scenarios WHERE node_id=?",
                (node_id,),
            )
            out: List[Dict[str, Any]] = []
            for r in cur.fetchall():
                out.append(
                    {
                        "name": r[0],
                        "version": r[1],
                        "active": bool(r[2]),
                        "updated_at": r[3],
                        "dev": bool(r[4]) if len(r) > 4 else False,
                    }
                )
            if len(self._scenario_capacity_cache) > 512:
                self._scenario_capacity_cache.clear()
            self._scenario_capacity_cache[node_id] = [dict(item) for item in out]
            return out
