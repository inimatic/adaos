"""Private routing and delivery views over admitted decision notifications."""
from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from adaos.domain.notifications import NotificationConflict, NotificationError, token
from adaos.services.durable_delivery import _expired
from adaos.services.notifications.actions import decision_application, decision_generation, decision_refs
from adaos.services.notifications.delivery import _enqueue, live_application_authority
from adaos.services.notifications.endpoints import EndpointService
from adaos.services.notifications.policy import effective_choice
from adaos.services.notifications.runtime import NotificationService
from adaos.services.notifications.source_controls import rule_view, set_rule
from adaos.services.trial_permission_notifications import APPLICATION, CATEGORY, notice_authority, notice_content
from adaos.services import core_capability_notifications as core_notice


_RECORD_LIMIT = 100
_OUTPUT_LIMIT = 500
_QUEUED = {"pending", "leased", "retry_wait", "awaiting_endpoint", "accepted_by_root", "reconciling"}
_ALREADY_SENT = _QUEUED | {"delivered", "needs_review"}
_LOG = logging.getLogger(__name__)


class PendingActionChannels:
    def __init__(self, principal, subnet, *, service=None):
        self.service = service or NotificationService()
        self.principal = principal
        self.subnet = subnet

    def _records(self, con, *, action_id=None, canonical=False):
        params = [self.principal, self.subnet, self.service.clock()]
        filters = """((n.application_id=? AND n.category_id=?) OR
            json_array_length(n.record_json, '$.decision_refs') > 0 OR
            EXISTS (SELECT 1 FROM json_each(n.record_json, '$.actions') a
                WHERE json_extract(a.value, '$.kind')='interaction'))"""
        if action_id is None:
            params.extend((APPLICATION, CATEGORY))
        elif canonical:
            filters = """(EXISTS (SELECT 1 FROM json_each(n.record_json, '$.decision_refs') d WHERE d.value=?) OR
                EXISTS (SELECT 1 FROM json_each(n.record_json, '$.actions') a
                    WHERE json_extract(a.value, '$.kind')='interaction' AND json_extract(a.value, '$.target')=?))"""
            params.extend((action_id, action_id))
        else:
            filters = "n.application_id=? AND n.category_id IN (?,?) AND n.source_id=?"
            params.extend((APPLICATION, CATEGORY, core_notice.CATEGORY, action_id))
        rows = con.execute(
            """SELECT n.* FROM notification_records n
            WHERE n.principal_ref=? AND n.subnet_ref=? AND n.expires_at>? AND """ + filters
            + " ORDER BY n.updated_at DESC, n.notification_id LIMIT ?",
            (*params, _RECORD_LIMIT + 1),
        )
        return [self.service.store.record(row) for row in rows]

    def _outputs(self, con, records):
        if not records:
            return []
        marks = ",".join("?" for _ in records)
        return con.execute(
            """SELECT i.intent_id, o.endpoint_id, i.status, i.updated_at, o.endpoint_revision,
                member.content_revision, o.digest_window_id, member.notification_id,
                json_extract(e.payload_json, '$.payload.data.one_shot.policy_revision') AS one_shot_revision
            FROM notification_output_members member
            JOIN notification_outputs o ON o.intent_id=member.intent_id
            JOIN conversation_output_intents i ON i.intent_id=o.intent_id
            JOIN conversation_response_outbox e ON e.envelope_id=i.envelope_id
            LEFT JOIN notification_message_updates u ON u.update_intent_id=i.intent_id
            WHERE u.update_intent_id IS NULL AND member.notification_id IN (""" + marks + ") ORDER BY i.updated_at DESC, i.intent_id LIMIT ?",
            (*[record["notification_id"] for record in records], _OUTPUT_LIMIT + 1),
        ).fetchall()

    def _endpoints(self, con):
        rows = con.execute(
            """SELECT e.*, r.status AS route_status, r.expires_at AS route_expires_at
            FROM notification_endpoints e LEFT JOIN conversation_reply_routes r ON r.route_id=e.route_id
            WHERE e.principal_ref=? AND e.subnet_ref=? AND e.transport IN ('telegram','max')
            ORDER BY e.endpoint_id LIMIT 100""",
            (self.principal, self.subnet),
        )
        return [dict(row) for row in rows]

    def _scope(self, application_id):
        scope = {"subnet_ref": self.subnet, "pending_actions": True}
        if application_id:
            token(application_id, "application id")
            scope["application_id"] = application_id
        return scope

    def _discover_failed(self, discover):
        if not discover:
            return False
        try:
            EndpointService(self.service.ctx).discover_messengers(self.principal, self.subnet)
        except (NotificationError, OSError, ValueError) as exc:
            _LOG.warning("Pending Action messenger discovery failed (%s)", type(exc).__name__)
            return True
        return False

    @staticmethod
    def _public_endpoint(endpoint, *, now):
        public = EndpointService.public(endpoint)
        if endpoint["expires_at"] is not None and endpoint["expires_at"] <= now:
            public["status"] = "expired"
        elif endpoint["status"] == "active" and not PendingActionChannels._route_active(endpoint, now):
            public["status"] = "unavailable"
        elif endpoint["status"] == "active" and public["capabilities"].get("source_audience") != "personal":
            public["status"] = "unverified"
        return public

    def settings(self, application_id=None, *, discover=False):
        scope = self._scope(application_id)
        discovery_failed = self._discover_failed(discover)
        with self.service.store.connect(read_only=True) as con:
            prefs = self.service.preferences.read(self.principal, self.subnet, connection=con)
            endpoints = self._endpoints(con)
            records = self._records(con)
            matched = [record for record in records[:_RECORD_LIMIT]
                       if decision_refs(record) and (not application_id or decision_application(record) == application_id)]
            outputs = self._outputs(con, matched)

        routing = rule_view(self.service, self.principal, self.subnet, scope, preferences=prefs)
        now = self.service.clock()
        return {
            "subnet_ref": self.subnet,
            "application_id": application_id,
            "revision": prefs["revision"],
            "rule": routing["rule"],
            "inherited": routing["inherited"],
            "effective": routing["effective"],
            "has_application_rules": any(
                item["scope"].get("pending_actions") and item["scope"].get("application_id")
                for item in prefs["rules"]
            ),
            "queue_count": len({row["intent_id"] for row in outputs if row["status"] in _QUEUED}),
            "sample_limited": len(records) > _RECORD_LIMIT or len(outputs) > _OUTPUT_LIMIT,
            "discovery_failed": discovery_failed,
            "endpoints": [
                {**self._public_endpoint(endpoint, now=now), "last_delivered_at": next(
                    (row["updated_at"] for row in outputs
                     if row["endpoint_id"] == endpoint["endpoint_id"] and row["status"] == "delivered"),
                    None,
                )}
                for endpoint in endpoints
            ],
        }

    def write(self, application_id, choice, *, expected_revision):
        scope = self._scope(application_id)
        with self.service.store.connect(read_only=True) as con:
            prefs = self.service.preferences.read(self.principal, self.subnet, connection=con)
            owned = {row["endpoint_id"] for row in self._endpoints(con)
                     if json.loads(row["capabilities_json"]).get("source_audience") == "personal"}
        if prefs["revision"] != expected_revision:
            raise NotificationConflict("pending action routing settings changed")
        previous = rule_view(self.service, self.principal, self.subnet, scope, preferences=prefs)["rule"] or {}
        if choice and choice["mode"] in {"off", "center_only"}:
            choice = {**choice, "endpoint_ids": []}
        elif choice and not choice["endpoint_ids"]:
            choice = {**choice, "mode": "center_only"}
        if choice and set(choice["endpoint_ids"]) - set(previous.get("endpoint_ids", [])) - owned:
            raise PermissionError("pending action routing needs a personal messenger destination")
        set_rule(self.service, self.principal, self.subnet, scope,
                 {**previous, **choice} if choice is not None else None, expected_revision=expected_revision)
        return self.settings(application_id)

    def _available(self, con, record, action_id):
        if record["source_state"] != "active" or decision_refs(record) != (action_id,):
            return False
        if notice_authority(record) or core_notice.notice_authority(record):
            return live_application_authority(record, self.service.ctx)
        return (bool(record["text"]) and decision_generation(con, record, action_id, now=self.service.clock()) is not None
                and live_application_authority(record, self.service.ctx))

    @staticmethod
    def _route_active(endpoint, now):
        return endpoint["route_status"] == "active" and not _expired(
            endpoint["route_expires_at"], now=datetime.fromtimestamp(now, timezone.utc).isoformat(),
        )

    @staticmethod
    def _endpoint_allows(endpoint, record, now):
        expires = endpoint["expires_at"]
        caps = json.loads(endpoint["capabilities_json"])
        levels = ("public", "private", "sensitive")
        return (endpoint["status"] == "active" and (expires is None or expires > now)
                and PendingActionChannels._route_active(endpoint, now)
                and caps.get("source_audience") == "personal"
                and levels.index(record["sensitivity"]) <= levels.index(caps.get("maximum_sensitivity", "public")))

    def delivery(self, action_id, *, canonical, discover=False):
        token(action_id, "pending action id")
        discovery_failed = self._discover_failed(discover)
        with self.service.store.connect(read_only=True) as con:
            records = [record for record in self._records(con, action_id=action_id, canonical=canonical)
                       if action_id in decision_refs(record)]
            outputs = self._outputs(con, records)
            endpoints = self._endpoints(con)
            prefs = self.service.preferences.read(self.principal, self.subnet, connection=con)
            source = next((record for record in records if self._available(con, record, action_id)), None)
        now = self.service.clock()
        trial = bool(source and notice_authority(source))
        automatic = effective_choice(source, prefs, now=now) if trial else None
        automatic_targets = automatic["endpoint_ids"] + automatic.get("fallback_endpoint_ids", []) if automatic else []
        items = []
        for endpoint in endpoints:
            matching = [row for row in outputs if row["endpoint_id"] == endpoint["endpoint_id"]]
            latest = matching[0] if matching else None
            already = source and self._already_sent(matching, source, endpoint, prefs["revision"])
            allowed = source and self._endpoint_allows(endpoint, source, now)
            can_send = bool(allowed and not already)
            can_answer = bool(trial and allowed and (
                can_send or (latest and latest["endpoint_revision"] == endpoint["revision"]
                             and not latest["digest_window_id"]
                             and (latest["one_shot_revision"] == prefs["revision"] or
                                  (latest["one_shot_revision"] is None and automatic["mode"] == "immediate"
                                   and endpoint["endpoint_id"] in automatic_targets)))
            ))
            items.append({
                **self._public_endpoint(endpoint, now=now),
                "delivery_status": latest["status"] if latest else None,
                "delivery_updated_at": latest["updated_at"] if latest else None,
                "in_digest": bool(latest and latest["digest_window_id"]),
                "can_send": can_send,
                "response_surface": "button" if can_answer else "desktop",
            })
        routing_scope = self._scope(decision_application(source)) if source else None
        result = {"items": items, "source_available": source is not None, "discovery_failed": discovery_failed}
        if routing_scope:
            result.update(routing_scope=routing_scope,
                          routing=rule_view(self.service, self.principal, self.subnet, routing_scope, preferences=prefs))
        return result

    @staticmethod
    def _already_sent(outputs, record, endpoint, policy_revision):
        return any(
            row["notification_id"] == record["notification_id"] and row["content_revision"] == record["content_revision"]
            and row["endpoint_id"] == endpoint["endpoint_id"] and row["endpoint_revision"] == endpoint["revision"]
            and not row["digest_window_id"]
            and (row["status"] in _ALREADY_SENT or row["one_shot_revision"] == policy_revision)
            for row in outputs
        )

    def send(self, action_id, *, canonical, endpoint_id, expected_revision, locale=None):
        token(action_id, "pending action id")
        token(endpoint_id, "endpoint id")
        with self.service.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            endpoint = next((item for item in self._endpoints(con) if item["endpoint_id"] == endpoint_id), None)
            if not endpoint:
                raise PermissionError("pending action destination is not owned by this user")
            if endpoint["revision"] != expected_revision:
                raise NotificationConflict("pending action destination changed")
            records = self._records(con, action_id=action_id, canonical=canonical)
            record = next((item for item in records if self._available(con, item, action_id)), None)
            if not record or not self._endpoint_allows(endpoint, record, self.service.clock()):
                raise PermissionError("pending action cannot be delivered to this destination")
            prefs = self.service.preferences.read(self.principal, self.subnet, connection=con)
            if not self._already_sent(self._outputs(con, [record]), record, endpoint, prefs["revision"]):
                trial = notice_authority(record)
                legacy = trial or core_notice.notice_authority(record)
                generation = None if legacy else decision_generation(con, record, action_id, now=self.service.clock())
                if not legacy and generation is None:
                    raise NotificationConflict("pending action no longer waits for an answer")
                labels = None
                if trial:
                    content = notice_content(record, self.service.ctx, locale=locale)
                    if not content:
                        raise NotificationConflict("pending action wording is unavailable")
                    text, labels = content
                    record = {**record, "text": text}
                if not _enqueue(self.service, con, record, endpoint, one_shot={
                    "decision_ref": action_id, "generation": generation, "policy_revision": prefs["revision"],
                }, trial_labels=labels, presentation_locale=locale):
                    raise NotificationError("pending action delivery could not be queued")
            con.commit()
        return self.delivery(action_id, canonical=canonical)
