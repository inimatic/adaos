"""Audience-scoped wait projection for an accepted model request in a conversation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from functools import lru_cache

import psutil

from adaos.services import conversation_store as store
from adaos.services.ai.wait_status import admission_observer


VISIBLE_DELAY = 0.75
TEXT = {
    "processing": (
        "Builder обрабатывает запрос.",
        "Builder is working on your request.",
    ),
    "service_demand": (
        "Сейчас на Inimatic повышенный спрос. Ответ может занять больше времени.",
        "Inimatic is experiencing high demand. Your reply may take longer.",
    ),
    "subscription": (
        "Запрос ждёт свободного места по вашей подписке и начнётся автоматически.",
        "Your request is waiting for a slot in your subscription. It will start automatically.",
    ),
    "provider": (
        "Запрос ожидает доступности выбранного провайдера.",
        "Your request is waiting for the selected provider to become available.",
    ),
    "provider_verification": (
        "ChatGPT сообщил об исчерпании лимита. Когда доступ восстановится, откройте Subscription и нажмите «Verify access». Успешная проверка возобновит этот запрос.",
        "ChatGPT reported that your allowance is exhausted. When access returns, open Subscription and choose Verify access. A successful check resumes this request.",
    ),
}


def notice(reason, language, *, personal=False):
    if reason not in TEXT or (
        reason in ("subscription", "provider", "provider_verification") and not personal
    ):
        reason = "processing"
    return TEXT[reason][0 if language == "ru" else 1]


@lru_cache(maxsize=4)
def process_birth(pid):
    return int(psutil.Process(pid).create_time() * 1000)


def _reply_id(source):
    return "m.inference." + hashlib.sha256(source.encode()).hexdigest()


def observer(
    source, *, step=0, locale=None, dialogue_transport=None, context_read=False
):
    """Only the verified human turn and its admitted owner may attach a job."""
    from adaos.services.agent_context import get_ctx, use_ctx
    from adaos.services.builder.dialogue_ingress import router_topic_context
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import (
        current_invocation,
        dialog_source_message_id,
    )
    from adaos.services.conversation_links import (
        BUILDER_SKILL,
        BUILDER_OWNER,
        BUILDER_CHANNEL_ID,
    )

    inv = current_invocation() or {}
    ws = inv.get("webspace_id")
    person = current_caller()
    if (
        not ws
        or not person
        or person.kind != "user"
        or dialog_source_message_id(ws) != source
    ):
        return None
    if getattr(get_ctx().skill_ctx.get(), "name", None) != BUILDER_SKILL:
        return None
    from adaos.sdk.io.context import get_current_meta
    from adaos.services.notifications.endpoints import EndpointService

    meta = get_current_meta() or {}
    transport = meta.get("io_type")
    actor = inv.get("conversation_actor_id", "")
    route = None
    if transport in ("telegram", "max") and actor.startswith(
        "transport:" + transport + ":"
    ):
        if EndpointService().personal_dialog_principal(transport, meta) != person.ref():
            return None
        route = {
            k: str(meta[k])
            for k in ("hub_id", "bot_id", "chat_id", "user_id", "binding_id")
            if meta.get(k)
        }
        route.update(webspace_id=ws, io_type=transport)
    elif actor != person.ref():
        return None
    with router_topic_context(source_id=source):
        if not store.owned_user_turn(
            source, webspace_id=ws, channel_id=BUILDER_CHANNEL_ID, owner=BUILDER_OWNER
        ):
            return None
        ledger_ctx = get_ctx()
    language = (
        "ru"
        if str(locale or meta.get("language_code") or meta.get("locale"))
        .lower()
        .startswith("ru")
        else "en"
    )
    recovery = None
    def record_change(job, reason):
        with use_ctx(ledger_ctx):
            record(source, job, step, reason, language, person.ref(), route, recovery=recovery)

    observe_change = admission_observer(record_change)

    def observe(job):
        nonlocal recovery
        if (
            recovery is None
            and dialogue_transport == "personal"
            and job.get("binding_ref")
        ):
            recovery = {"transport": "personal", "binding": job["binding_ref"]}
        if recovery is None and dialogue_transport == "root":
            # The relay is chosen by the trusted submitting client. Recovery
            # checks it against current configuration before making an exact GET.
            origin = (job.get("_client") or {}).get("base_url")
            if origin:
                recovery = {
                    "transport": "root",
                    "origin": origin,
                    "context_read": context_read,
                }
        observe_change(job)

    return observe


def record(
    source, job, step, reason, language, principal, route=None, *, recovery=None
):
    if reason not in TEXT or not store.ensure_schema():
        return
    now = time.time()
    key = _reply_id(source)
    with store._sql().connect() as con:
        changed = con.execute(
            """INSERT INTO conversation_inference_turns
            (source_id,reply_id,job_id,step,reason,revision,opened_at,language,principal,pid,birth,route_json,next_at,recovery_json)
            SELECT ?,?,?,?,?,1,?,?,?,?,?,?,?,? WHERE EXISTS (
              SELECT 1 FROM conversation_messages WHERE message_id=? AND role='user' AND redaction_state='active')
              AND NOT EXISTS (SELECT 1 FROM conversation_messages WHERE message_id=?)
            ON CONFLICT(source_id) DO UPDATE SET reason=excluded.reason,job_id=excluded.job_id,step=excluded.step,
              revision=revision+1, next_at=min(next_at,excluded.next_at),recovery_json=excluded.recovery_json
            WHERE delivery_done=0 AND principal=excluded.principal AND route_json IS excluded.route_json
              AND (excluded.step>step OR (excluded.step=step AND job_id=excluded.job_id AND reason!=excluded.reason))""",
            (
                source,
                key,
                job,
                step,
                reason,
                now,
                language,
                principal,
                os.getpid(),
                process_birth(os.getpid()),
                json.dumps(route, sort_keys=True) if route else None,
                now + VISIBLE_DELAY,
                json.dumps(recovery) if recovery else None,
                source,
                key,
            ),
        )
        con.commit()
    if changed.rowcount:
        from adaos.services.conversation_delivery import notify_delivery_ready

        notify_delivery_ready()


def reply_for(source, workspace, conversation, owner, *, thread=None):
    if not source or not store.ensure_schema():
        return None
    with store._sql().connect(read_only=True) as con:
        key = _reply_id(source)
        row = con.execute(
            """SELECT COALESCE(t.reply_id, ?) FROM conversation_messages m
            LEFT JOIN conversation_inference_turns t ON t.source_id=m.message_id WHERE m.message_id=? AND
            m.webspace_id=? AND m.conversation_id=? AND m.owner=? AND m.role='user'
            AND m.redaction_state='active' AND (? IS NULL OR m.thread_id=?)
            AND (t.source_id IS NOT NULL
              OR EXISTS (SELECT 1 FROM conversation_messages f WHERE f.message_id=?
                         AND f.conversation_id=m.conversation_id AND f.owner=m.owner))""",
            (key, source, workspace, conversation, owner, thread, thread, key),
        ).fetchone()
    return row[0] if row else None


def release_observer(source, job_id):
    """Hand off an already accepted job after this verified foreground read timed out."""
    from adaos.services.builder.dialogue_ingress import router_topic_context
    from adaos.services.policy.caller import current_caller
    from adaos.services.policy.invocation import (
        current_invocation,
        dialog_source_message_id,
    )

    principal = current_caller()
    ws = (current_invocation() or {}).get("webspace_id")
    if (
        not ws
        or not principal
        or dialog_source_message_id(ws) != source
    ):
        return False
    with router_topic_context(source_id=source):
        return _release_job(source, job_id, principal.ref())


def _release_job(source, job_id, principal):
    if not store.ensure_schema():
        return False
    with store._sql().connect() as con:
        now = time.time()
        written = con.execute(
            """UPDATE conversation_inference_turns SET pid=0,abandoned_since=0,next_at=?
            WHERE source_id=? AND job_id=? AND pid=? AND birth=? AND principal=? AND recovery_json IS NOT NULL
            AND delivery_done=0 AND NOT EXISTS (SELECT 1 FROM conversation_messages m WHERE m.message_id=reply_id)""",
            (
                now,
                source,
                job_id,
                os.getpid(),
                process_birth(os.getpid()),
                principal,
            ),
        )
        con.commit()
    if written.rowcount:
        from adaos.services.conversation_delivery import notify_delivery_ready

        notify_delivery_ready()
    return bool(written.rowcount)


def recover_failed_invocation(source, workspace, conversation, thread):
    """Router observed this exact Builder invocation unwind after admission."""
    if not all((source, workspace, conversation, thread)) or not store.ensure_schema():
        return False
    with store._sql().connect() as con:
        written = con.execute(
            """UPDATE conversation_inference_turns SET pid=0,abandoned_since=0,next_at=?
            WHERE source_id=? AND recovery_json IS NOT NULL AND delivery_done=0
            AND EXISTS (SELECT 1 FROM conversation_messages m JOIN conversation_conversations c
                USING(conversation_id) WHERE m.message_id=source_id AND m.webspace_id=?
                AND m.conversation_id=? AND m.thread_id=? AND m.channel_id='builder'
                AND m.role='user' AND m.redaction_state='active'
                AND m.owner='skill:builder_skill' AND c.owner=m.owner)
            AND NOT EXISTS (SELECT 1 FROM conversation_messages WHERE message_id=reply_id)""",
            (time.time(), source, workspace, conversation, thread),
        )
        con.commit()
    if written.rowcount:
        from adaos.services.conversation_delivery import notify_delivery_ready

        notify_delivery_ready()
        return True
    key = reply_for(
        source, workspace, conversation, "skill:builder_skill", thread=thread
    )
    return bool(key and store.get_message(key))


def overlays(messages, *, now=None, principal=None):
    """Only decorate source turns already present in this authorized UI projection."""
    sources = {
        m["id"]: m
        for m in messages
        if m.get("id") and m.get("from") in ("user", "human")
    }
    if not sources or not store.ensure_schema():
        return messages
    with store._sql().connect(read_only=True) as con:
        con.row_factory = sqlite3.Row
        slots = ",".join("?" for _ in sources)
        rows = con.execute(
            f"""SELECT t.*,m.thread_id,m.conversation_id FROM conversation_inference_turns t
            JOIN conversation_messages m ON m.message_id=t.source_id WHERE t.source_id IN ({slots})
            AND t.opened_at<=? AND m.redaction_state='active'
            AND NOT EXISTS (SELECT 1 FROM conversation_messages a WHERE a.message_id=t.reply_id)""",
            (*sources, (time.time() if now is None else now) - VISIBLE_DELAY),
        ).fetchall()
    waiting = {}
    for row in rows:
        human = sources[row["source_id"]]
        waiting[row["source_id"]] = {
            k: human[k]
            for k in (
                "conversation_id",
                "webspace_id",
                "thread_id",
                "dialog_channel_id",
                "active_agent_id",
                "active_agent_icon",
                "active_agent_label",
            )
            if k in human
        }
        waiting[row["source_id"]].update(
            id=row["reply_id"],
            **{"from": "hub"},
            text=notice(
                row["reason"], row["language"], personal=principal == row["principal"]
            ),
            ts=row["opened_at"],
            transient=True,
            inference_revision=row["revision"],
        )
    result = []
    for item in messages:
        result.append(item)
        if item.get("id") in waiting:
            result.append(waiting[item["id"]])
    return result


def personal_notices(workspace, reply_ids):
    """Return local display text only for this signed-in user's visible turns."""
    from adaos.services.policy.caller import current_caller

    principal = current_caller()
    if (
        not principal
        or principal.kind != "user"
        or not reply_ids
        or not store.ensure_schema()
    ):
        return {}
    keys = list(dict.fromkeys(reply_ids))[:32]
    with store._sql().connect(read_only=True) as con:
        rows = con.execute(
            f"""SELECT t.reply_id,t.reason,t.language FROM conversation_inference_turns t
            JOIN conversation_messages m ON m.message_id=t.source_id WHERE m.webspace_id=?
            AND m.redaction_state='active' AND t.principal=? AND t.reply_id IN ({",".join("?" for _ in keys)})
            AND NOT EXISTS (SELECT 1 FROM conversation_messages f WHERE f.message_id=t.reply_id)""",
            (workspace, principal.ref(), *keys),
        ).fetchall()
    return {key: notice(reason, lang, personal=True) for key, reason, lang in rows}
