"""Persist PM rehearsal turns under their verified Desktop author."""

from __future__ import annotations

from contextlib import closing, contextmanager
import json
from pathlib import Path
import sqlite3
import time

from adaos.sdk import access
from adaos.sdk.core.decorators import tool
from adaos.sdk.data.bus import emit
from adaos.sdk.skill_env import skill_state_dir, skill_state_dir_path


SKILL = "product_manager_rehearsal"
THREAD_TAG = "pm.rehearsal.thread"
LAUNCH_EVENT = "pm_rehearsal.launch_requested"


def _scope() -> tuple[str, str, dict]:
    invocation = access.invocation() or {}
    user = access.current_user() or {}
    actor = str(user.get("id") or "")
    webspace = str(invocation.get("webspace_id") or "")
    if user.get("kind") != "user" or not actor or not webspace:
        raise PermissionError("A verified Desktop user is required for the rehearsal thread")
    return actor, webspace, invocation


@contextmanager
def _database():
    with closing(sqlite3.connect(skill_state_dir() / "rehearsal.sqlite3")) as connection, connection:
        connection.execute("""
            CREATE TABLE IF NOT EXISTS pm_turns (
                actor TEXT NOT NULL, webspace TEXT NOT NULL, request_id TEXT NOT NULL,
                brief TEXT NOT NULL, reply TEXT NOT NULL, timestamp_ms INTEGER NOT NULL,
                UNIQUE(actor, webspace, request_id)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS pm_launches (
                actor TEXT NOT NULL, webspace TEXT NOT NULL,
                brief_ref TEXT NOT NULL, timestamp_ms INTEGER NOT NULL, notified INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY(actor, webspace)
            )
        """)
        yield connection


def _copy(invocation: dict) -> dict:
    locale = str(invocation.get("locale") or "en").split("-")[0]
    translations = Path(__file__).resolve().parents[1] / "locales.json"
    copy = json.loads(translations.read_text(encoding="utf-8"))
    return copy.get(locale, copy["en"])


def _launch(db, actor, webspace):
    return db.execute("""
        SELECT brief_ref, timestamp_ms, notified FROM pm_launches WHERE actor = ? AND webspace = ?
    """, (actor, webspace)).fetchone()


@tool(summary="Read the signed-in author's rehearsal dialogue.", side_effects="read_only")
def read_thread() -> dict:
    actor, webspace, invocation = _scope()
    path = skill_state_dir_path() / "rehearsal.sqlite3"
    if not path.is_file():
        return {"messages": []}
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        if db.execute("SELECT 1 FROM sqlite_schema WHERE name = 'pm_launches' AND type = 'table'").fetchone() is None:
            return {"messages": []}
        turns = db.execute("""
            SELECT request_id, brief, reply, timestamp_ms FROM pm_turns
            WHERE actor = ? AND webspace = ? ORDER BY rowid DESC LIMIT 25
        """, (actor, webspace)).fetchall()
        launched = _launch(db, actor, webspace)
    messages = []
    for request_id, brief, reply, timestamp in reversed(turns):
        messages.extend([
            {"id": f"{request_id}:brief", "from": "user", "text": brief, "ts": timestamp},
            {"id": f"{request_id}:reply", "from": "assistant", "text": reply, "ts": timestamp + 1},
        ])
    copy = _copy(invocation)
    if launched:
        message = "requested" if launched[2] else "retryLaunch"
        messages.append({"id": f"{launched[0]}:launched", "from": "assistant", "text": copy[message], "ts": launched[1]})
    if turns and not (launched and launched[2]):
        brief_ref = launched[0] if launched else turns[0][0]
        messages[-1]["actions"] = [{"id": "launch-rehearsal", "label": copy["launch"],
                                   "action": {"on": "click", "type": "callSkill", "target": f"{SKILL}.launch_rehearsal",
                                              "params": {"brief_ref": brief_ref}, "invalidates": [THREAD_TAG]}}]
    return {"messages": messages}


@tool(summary="Save one brief in the rehearsal dialogue.", side_effects="local_write")
def submit_brief(text: str) -> dict:
    actor, webspace, invocation = _scope()
    request_id = str(invocation.get("request_id") or "")
    text = text.strip()
    if not 1 <= len(text) <= 1200 or not request_id:
        raise ValueError("A brief and its request ID are required")
    with _database() as db:
        db.execute("""
            INSERT INTO pm_turns VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(actor, webspace, request_id) DO NOTHING
        """, (actor, webspace, request_id, text, _copy(invocation)["briefSaved"], time.time_ns() // 1_000_000))
        prior, = db.execute("""
            SELECT brief FROM pm_turns WHERE actor = ? AND webspace = ? AND request_id = ?
        """, (actor, webspace, request_id)).fetchone()
        if prior != text:
            raise ValueError("This rehearsal request ID already belongs to a different brief")
    return {"recorded": True, "request_id": request_id}


@tool(summary="Approve the exact brief and request sandbox work.", side_effects="local_write")
async def launch_rehearsal(brief_ref: str) -> dict:
    actor, webspace, _ = _scope()
    with _database() as db:
        db.execute("BEGIN IMMEDIATE")
        prior = _launch(db, actor, webspace)
        if prior and prior[0] != brief_ref:
            raise ValueError("This rehearsal already has an approved brief")
        if prior and prior[2]:
            return {"brief_ref": brief_ref}
        if not prior:
            latest = db.execute("""
                SELECT request_id FROM pm_turns WHERE actor = ? AND webspace = ? ORDER BY rowid DESC LIMIT 1
            """, (actor, webspace)).fetchone()
            if latest != (brief_ref,):
                raise ValueError("Reopen the current brief before launching the rehearsal")
            db.execute("INSERT INTO pm_launches (actor, webspace, brief_ref, timestamp_ms) VALUES (?, ?, ?, ?)",
                       (actor, webspace, brief_ref, time.time_ns() // 1_000_000))
    # A repeated notification has the same owner request identity. The two
    # stand executors each advance their own reserved operation once.
    await emit(LAUNCH_EVENT, {"actor_ref": f"user:{actor}", "webspace_id": webspace, "brief_ref": brief_ref}, source=SKILL)
    with _database() as db:
        db.execute("UPDATE pm_launches SET notified = 1 WHERE actor = ? AND webspace = ? AND brief_ref = ?",
                   (actor, webspace, brief_ref))
    return {"brief_ref": brief_ref}
