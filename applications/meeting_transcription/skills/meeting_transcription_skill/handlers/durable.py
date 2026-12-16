"""Short caller-authorized steps. Only the detached worker runs inference."""
from __future__ import annotations

import hashlib
import json
import time
import uuid

from filelock import FileLock, Timeout
from adaos.sdk import access, continuations, execution

LIMIT = 3
TTL = 86400
ACTIVE = ("queued", "running")


def _key(action):
    call = access.invocation() or {}
    identity = call.get("idempotency_key") or call.get("request_id")
    if not identity:
        raise RuntimeError("Missing Core invocation identity")
    scope = [action, call.get("webspace_id"), identity]
    return "cpu-" + hashlib.sha256(json.dumps(scope).encode()).hexdigest()[:40]


def _snapshot(store, action, key, capture, replay):
    with store.admission() as db:
        row = db.execute("SELECT snapshot FROM cpu_requests WHERE request_key=?", (key,)).fetchone()
        if row:
            return json.loads(row[0])
        if replay:
            raise RuntimeError("Missing original CPU request")
        if db.execute("SELECT 1 FROM cpu_fence").fetchone():
            raise RuntimeError("Смена версии приложения")
        pairs = []
        for job in capture():
            if action == "resume":
                # requeue advanced the revision in this same transaction.
                revision = db.execute("SELECT revision FROM jobs WHERE id=?", (job,)).fetchone()[0]
                db.execute("DELETE FROM cpu_attempts WHERE job_id=?", (job,))
                generation = f"resume:{revision}"
            else:
                generation = uuid.uuid4().hex
            db.execute("INSERT OR IGNORE INTO cpu_attempts(job_id,generation) VALUES (?,?)",
                       (job, generation))
            generation = db.execute("SELECT generation FROM cpu_attempts WHERE job_id=?", (job,)).fetchone()[0]
            pairs.append([job, generation])
        db.execute("INSERT INTO cpu_requests VALUES (?,?)", (key, json.dumps(pairs)))
        return pairs


def _step(store, job, generation):
    with store.connect() as db:
        row = db.execute(
            """SELECT a.*, j.state, j.cancel_requested FROM cpu_attempts a
               JOIN jobs j ON j.id=a.job_id WHERE job_id=? AND generation=?""",
            (job, generation)).fetchone()
    if not row:
        return None
    status = None
    if row["attempt_id"]:
        status = execution.reconcile(row["attempt_id"]).status
    if row["state"] not in ACTIVE:
        return row["state"]
    if status and status not in {"lost", "failed", "cancelled", "succeeded", "completed", "timed_out"}:
        return "pending"

    # A confirmed exit without a business commit can be retried. Recheck
    # SQLite after reconcile, including cancellation racing process death.
    with store.connect(write=True) as db:
        state, cancel = db.execute("SELECT state,cancel_requested FROM jobs WHERE id=?", (job,)).fetchone()
        if state not in ACTIVE:
            return state
        if cancel or (status and row["ordinal"] >= LIMIT):
            state = "cancelled" if cancel else "failed"
            error = None if cancel else "Исчерпаны попытки CPU. Продолжите с контрольной точки."
            db.execute("""UPDATE jobs SET state=?,error=?,revision=revision+1,updated=? WHERE id=?""",
                       (state, error, time.time(), job))
            return state
        token = row["token"]
        if status or not token:
            token = "cpu-" + uuid.uuid4().hex
            db.execute("""UPDATE cpu_attempts SET token=?,ordinal=ordinal+1,attempt_id=NULL
                          WHERE job_id=?""", (token, job))

    # If Core stopped between submit and the receipt commit, repeat exactly
    # this spec/key. Never invent another key for an ambiguous submission.
    execution.capabilities()
    spec = execution.python_spec(
        token, "handlers.worker", [job, token], run_id=job,
        # Legacy UUID snapshots used Core's default generation.
        sample_generation=int(generation.removeprefix("resume:")) if generation.startswith("resume:") else 0,
        budget=execution.ExecutionBudget(max_attempts=LIMIT, max_compute_seconds=TTL),
        resources=execution.ExecutionResourceRequest(cpu_cores=2, wall_time_s=TTL),
    )
    receipt = execution.submit(spec, idempotency_key=token)
    with store.connect(write=True) as db:
        db.execute("UPDATE cpu_attempts SET attempt_id=? WHERE job_id=? AND token=?",
                   (receipt.attempt_id, job, token))
    return "pending"


def dispatch(store, action, capture):
    key = _key(action)
    with FileLock(store.root / "dispatch.lock", timeout=10):
        replay = continuations.is_replay()
        pairs = _snapshot(store, action, key, capture, replay)
        jobs = [job for job, _ in pairs]
        if not jobs:
            return jobs
        receipt = continuations.get(key)
        with store.connect() as db:
            if db.execute("SELECT 1 FROM cpu_fence").fetchone():
                return jobs
        terminal = receipt and receipt.get("status") in {"completed", "blocked", "cancelled"}
        if not terminal:
            continuations.defer_current(key=key, retry_after_s=3, ttl_s=TTL)
        outcomes = []
        for job, generation in pairs:
            result = _step(store, job, generation)
            outcomes.append(result)
            if result == "pending":
                break
        if store.on_commit:
            store.on_commit()
        if not terminal and "pending" not in outcomes:
            outcome = "blocked" if "failed" in outcomes else "cancelled" if "cancelled" in outcomes else "completed"
            continuations.complete(key, outcome=outcome)
        return jobs


def drain(store):
    with FileLock(store.root / "dispatch.lock", timeout=10):
        with store.connect(write=True) as db:
            db.execute("INSERT OR IGNORE INTO cpu_fence VALUES (1)")
        try:
            with FileLock(store.root / "worker.lock", timeout=30):
                with store.connect(write=True) as db:
                    db.execute("""UPDATE jobs SET state=CASE cancel_requested WHEN 1 THEN 'cancelled'
                                  ELSE 'queued' END,revision=revision+1,updated=? WHERE state='running'""",
                               (time.time(),))
                    db.execute("""DELETE FROM cpu_attempts WHERE job_id IN
                                  (SELECT id FROM jobs WHERE state='queued')""")
                return True
        except Timeout:
            return False


def rehydrate(store):
    # Owner activation has no caller. Only a drained placement invalidated
    # its attempts. Ordinary restart leaves reconciliation to Core replay.
    with FileLock(store.root / "dispatch.lock", timeout=10):
        with store.connect(write=True) as db:
            if db.execute("DELETE FROM cpu_fence").rowcount:
                db.execute("""UPDATE jobs SET state='cancelled', revision=revision+1, updated=?
                              WHERE state='queued' AND NOT EXISTS
                              (SELECT 1 FROM cpu_attempts WHERE job_id=jobs.id)""",
                           (time.time(),))
        # Existing observers refresh now. New webspaces bind on processing_options.
        if store.on_commit:
            store.on_commit()
