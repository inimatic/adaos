from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from adaos.domain.artifact_release import canonical_json_bytes
from adaos.domain.development_report import (
    DevelopmentReport,
    DevelopmentReportAck,
    DevelopmentReportAppeal,
    DevelopmentReportIntake,
    DevelopmentReportResync,
    DevelopmentReportStatusEvent,
)
from adaos.services.applications.report_admission import (
    DevelopmentReportAdmissionService,
    DevelopmentReportClassifier,
    normalize_report_text,
)
from adaos.services.applications.report_crypto import DevelopmentReportEnvelopeCrypto
from adaos.services.applications.report_directory import (
    SubnetDirectoryError,
    SubnetKeyDirectoryClient,
)
from adaos.services.applications.report_keys import SubnetPurposeKeyStore
from adaos.services.applications.report_relay import (
    DevelopmentReportRelayPeer,
    DevelopmentReportRelayError,
)
from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.development_tickets import DevelopmentTicketService


class DevelopmentReportServiceError(ValueError):
    pass


_LOG = logging.getLogger(__name__)
_REVIEWABLE = {"prerelease_available", "released", "awaiting_local_verification"}


_PUBLISHER_TRANSITIONS = {
    "received": {"triaged", "accepted", "declined", "duplicate"},
    "triaged": {"accepted", "declined", "duplicate"},
    "accepted": {"planned"},
    "planned": {"deferred", "prerelease_available", "released"},
    "deferred": {"planned"},
    "prerelease_available": {"prerelease_available", "released"},
    "released": {"released"},
    "declined": {"triaged"},
    "duplicate": {"triaged"},
    "still_reproduces": {"planned", "prerelease_available", "released"},
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _id(prefix: str, *parts: Any) -> str:
    digest = hashlib.sha256("\x1f".join(str(item) for item in parts).encode("utf-8")).hexdigest()
    return f"{prefix}.{digest[:32]}"


class DevelopmentReportStore:
    def __init__(self, state_dir: Path, *, subnet_ref: str) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.subnet_ref = str(subnet_ref).strip().lower()

    @property
    def root(self) -> Path:
        path = self.state_dir / "applications" / "development_reports" / self.subnet_ref.replace(":", "_")
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def state_path(self) -> Path:
        return self.root / "state.json"

    @property
    def lock_path(self) -> Path:
        return self.root / ".mutation.lock"

    def read(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {
                "schema": "adaos.application.development_report_store.v1",
                "reports": {}, "intakes": {}, "raw_intake": {}, "events": {},
                "processed_messages": {}, "outbound_messages": {}, "outbox": {},
                "appeals": {}, "report_recipients": {}, "pending_status": {}, "verification_notices": {},
            }
        try:
            state = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise DevelopmentReportServiceError("Development Report store is unreadable") from exc
        if not isinstance(state, dict) or state.get("schema") != "adaos.application.development_report_store.v1":
            raise DevelopmentReportServiceError("Development Report store is invalid")
        for field in ("outbox", "appeals", "report_recipients", "pending_status", "verification_notices"):
            state.setdefault(field, {})
        for field in ("reports", "intakes", "raw_intake", "events", "processed_messages", "outbound_messages",
                      "outbox", "appeals", "report_recipients", "pending_status", "verification_notices"):
            if not isinstance(state.get(field), dict):
                raise DevelopmentReportServiceError(f"Development Report {field} state is invalid")
        return state

    def accepted_ticket_reports(self, application_id: str, ticket_ids: list[str]) -> dict[str, str]:
        """Resolve selected tickets through the publisher's committed intake decisions."""
        selected = set(ticket_ids)
        reports = {
            ticket_id: intake["report_id"]
            for intake in self.read()["intakes"].values()
            if intake["application_id"] == application_id and intake["status"] == "accepted"
            for ticket_id in intake["internal_ticket_refs"] if ticket_id in selected
        }
        if reports.keys() != selected:
            raise DevelopmentReportServiceError("Choose only tickets from accepted reports for this Application")
        return reports

    def mutate(self, callback: Callable[[dict[str, Any]], Any]) -> Any:
        with mutation_lock(self.lock_path, timeout_s=30.0):
            state = self.read()
            result = callback(state)
            atomic_write_json(self.state_path, state)
            return result


class DevelopmentReportService:
    def __init__(
        self,
        state_dir: Path,
        *,
        subnet_ref: str,
        application_store: ApplicationStore,
        key_store: SubnetPurposeKeyStore,
        directory: SubnetKeyDirectoryClient,
        relay: Any,
        ticket_service: DevelopmentTicketService | None = None,
        classifier: DevelopmentReportClassifier | None = None,
        relay_peers: Mapping[str, DevelopmentReportRelayPeer] | None = None,
        directory_refresher: Callable[[], Mapping[str, Any]] | None = None,
        verification_notice: Callable[..., None] | None = None,
        now: Callable[[], datetime] = _now,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser().resolve()
        self.subnet_ref = str(subnet_ref or "").strip().lower()
        if not self.subnet_ref.startswith("subnet:"):
            raise DevelopmentReportServiceError("subnet_ref must use subnet:<id>")
        self.application_store = application_store
        self.key_store = key_store
        self.directory = directory
        self.directory_refresher = directory_refresher
        self.verification_notice = verification_notice
        self.relay = relay
        self.relay_peers = {
            str(zone).strip().lower(): peer
            for zone, peer in dict(relay_peers or {}).items()
        }
        self.ticket_service = ticket_service or DevelopmentTicketService(state_dir=self.state_dir)
        self.admission = DevelopmentReportAdmissionService(application_store=application_store, classifier=classifier)
        self.crypto = DevelopmentReportEnvelopeCrypto(key_store=key_store, directory=directory, now=now)
        self.store = DevelopmentReportStore(self.state_dir, subnet_ref=self.subnet_ref)
        self.now = now

    def _seal(self, *args: Any, **kwargs: Any):
        if self.directory_refresher is not None:
            self.directory.update(self.directory_refresher())
        return self.crypto.seal(*args, **kwargs)

    def _open(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Open an envelope against a fresh signed directory when required.

        Publisher processes can keep a valid directory projection that predates
        a newly enrolled reporter subnet.  Refresh exactly once after a typed
        directory lookup failure, then repeat the complete cryptographic open.
        The retry never weakens signature, generation, key-purpose, expiry, or
        recipient checks.
        """

        try:
            return self.crypto.open(envelope, recipient_subnet_ref=self.subnet_ref)
        except SubnetDirectoryError:
            if self.directory_refresher is None:
                raise
            self.directory.update(self.directory_refresher())
            return self.crypto.open(envelope, recipient_subnet_ref=self.subnet_ref)

    def ensure_message_keys(self) -> tuple[dict[str, Any], dict[str, Any]]:
        signing = self.key_store.ensure_key(self.subnet_ref, "message_signing")
        encryption = self.key_store.ensure_key(self.subnet_ref, "message_encryption")
        return signing.to_dict(), encryption.to_dict()

    def list_reports(self) -> list[dict[str, Any]]:
        state = self.store.read()
        return [dict(state["reports"][key]) for key in sorted(state["reports"])]

    def reporter_reviews(self, principal_ref: str | None) -> list[dict[str, Any]]:
        """Return the initiating user's reports and the exact local verification offer."""
        state = self.store.read()
        rows = []
        for report_id, raw in sorted(state["reports"].items()):
            bound = state["report_recipients"].get(report_id)
            if bound and bound != principal_ref:
                continue
            row = dict(raw)
            history = state["events"].get(report_id) or []
            if history:
                current = history[-1]
                row["status"] = current["status"]
                release_digest = current.get("release_digest")
                if release_digest and current["status"] in _REVIEWABLE:
                    outcomes = {_id("msg", report_id, "verification", release_digest, outcome)
                                for outcome in ("verified", "still_reproduces")}
                    if outcomes & state["outbound_messages"].keys():
                        verification_state = "submitted"
                    elif outcomes & state["outbox"].keys():
                        verification_state = "queued"
                    else:
                        report = DevelopmentReport.from_mapping(raw)
                        verification_state = "ready" if self._installed_for_review(report, release_digest) else "install_required"
                    row["verification"] = {"release_digest": release_digest, "state": verification_state}
            rows.append(row)
        return rows

    def get_report(self, report_id: str) -> dict[str, Any] | None:
        value = self.store.read()["reports"].get(report_id)
        return dict(value) if isinstance(value, dict) else None

    def list_publisher_intakes(self) -> list[dict[str, Any]]:
        state = self.store.read()
        return [dict(state["intakes"][key]) for key in sorted(state["intakes"])]

    def publication_reports(self, application_id: str) -> list[dict[str, Any]]:
        """Candidates for the publisher to attest during an exact release review."""
        if self.application_store.get_application(application_id).publisher_ref != self.subnet_ref:
            raise PermissionError("Only the publisher can review reports for a release")
        state = self.store.read()
        offered = []
        for intake in state["intakes"].values():
            if intake["application_id"] != application_id or intake["status"] != "accepted":
                continue
            history = state["events"].get(intake["report_id"]) or []
            if history and history[-1]["status"] in {"planned", "still_reproduces"}:
                offered.append({"report_id": intake["report_id"], "summary": intake["normalized_summary"],
                                "status": history[-1]["status"], "application_id": application_id})
        return offered[:100]

    def reconcile_planned_tickets(self, *, limit: int = 50) -> None:
        """Advance accepted reports after the publisher has approved their work."""
        from adaos.services.builder.work_plans import BuilderWorkPlans

        state = self.store.read()
        if not state["intakes"]:
            return
        service = BuilderWorkPlans(self.state_dir, self.subnet_ref)
        planned_by_application = {}
        attempts = 0
        for intake in state["intakes"].values():
            report_id = intake["report_id"]
            history = state["events"].get(report_id) or []
            if intake["status"] != "accepted" or not history or history[-1]["status"] != "accepted":
                continue
            application_id = intake["application_id"]
            if application_id not in planned_by_application:
                try:
                    planned_by_application[application_id] = service.planned_ticket_ids(application_id)
                except (ValueError, KeyError, PermissionError, OSError):
                    planned_by_application[application_id] = set()
            if not set(intake["internal_ticket_refs"]) & planned_by_application[application_id]:
                continue
            attempts += 1
            try:
                self.set_public_status(report_id, status="planned")
            except (ValueError, OSError, RuntimeError):
                _LOG.debug("Development Report planning status will be retried", exc_info=True)
            if attempts >= limit:
                break

    def publisher_inbox(self, application_id: str, *, actor: str, before_batch_id: str | None = None) -> dict[str, Any]:
        if not actor or self.application_store.get_application(application_id).publisher_ref != self.subnet_ref:
            raise DevelopmentReportServiceError("Only the publisher can recover a report review")
        state = self.store.read()
        batches = sorted(
            (batch for batch in state.get("review_batches", {}).values()
             if isinstance(batch, dict) and batch["application_id"] == application_id and batch["actor"] == actor),
            key=lambda batch: (batch["created_at"], batch["batch_id"]), reverse=True,
        )
        if before_batch_id:
            position = next((i for i, batch in enumerate(batches) if batch["batch_id"] == before_batch_id), None)
            if position is None:
                raise DevelopmentReportServiceError("Reload the publisher inbox to obtain a current review cursor")
            batches = batches[position + 1:]
        reviews = []
        receipts = state.get("decision_receipts", {})
        for batch in batches[:10]:
            results = []
            for row in batch["decisions"]:
                report_id = row["report_id"]
                receipt = receipts.get(_id("decision", batch["batch_id"], report_id))
                result = batch.get("outcomes", {}).get(report_id, {"report_id": report_id, "ok": False, "code": "awaiting_result"})
                if receipt:
                    result = {**(result if result.get("ok") else {}), **receipt, "ok": True}
                results.append(result)
            reviews.append({**{key: batch[key] for key in ("batch_id", "application_id", "created_at", "idempotency_key", "decisions")},
                            "results": results, "complete": all(row["ok"] for row in results)})
        return {"intakes": [row for _, row in sorted(state["intakes"].items()) if row["application_id"] == application_id],
                "review_batches": reviews, "next_batch_cursor": reviews[-1]["batch_id"] if len(batches) > len(reviews) else None}

    def list_appeals(self, report_id: str | None = None) -> list[dict[str, Any]]:
        appeals = self.store.read()["appeals"].values()
        return [
            dict(item)
            for item in sorted(appeals, key=lambda value: str(value.get("appeal_id") or ""))
            if report_id is None or item.get("report_id") == report_id
        ]

    def list_local_appeals(self, report_id: str | None = None) -> list[dict[str, Any]]:
        state = self.store.read()
        local_report_ids = set(state["reports"])
        return [
            item for item in self.list_appeals(report_id)
            if item.get("report_id") in local_report_ids
        ]

    def list_publisher_appeals(self, report_id: str | None = None) -> list[dict[str, Any]]:
        state = self.store.read()
        intake_report_ids = set(state["intakes"])
        return [
            item for item in self.list_appeals(report_id)
            if item.get("report_id") in intake_report_ids
        ]

    def public_status(self, report_id: str) -> dict[str, Any] | None:
        events = self.store.read()["events"].get(report_id) or []
        return dict(events[-1]) if events else None

    def _known_idempotency(self, state: Mapping[str, Any], reporter_subnet_ref: str) -> list[str]:
        values: list[str] = []
        for report in state["raw_intake"].values():
            if report.get("reporter_subnet_ref") == reporter_subnet_ref:
                values.append(str(report.get("idempotency_key") or ""))
        for report in state["reports"].values():
            if report.get("reporter_subnet_ref") == reporter_subnet_ref:
                values.append(str(report.get("idempotency_key") or ""))
        return values

    def _recent_count(self, state: Mapping[str, Any], reporter_subnet_ref: str) -> int:
        cutoff = self.now() - timedelta(days=1)
        values = list(state["raw_intake"].values()) + list(state["reports"].values())
        return sum(1 for item in values if item.get("reporter_subnet_ref") == reporter_subnet_ref and datetime.fromisoformat(str(item["created_at"]).replace("Z", "+00:00")) >= cutoff)

    def _same_report_request(
        self,
        raw: Mapping[str, Any],
        *,
        application_id: str,
        summary: str,
        details: str,
        idempotency_key: str,
        evidence: Sequence[Mapping[str, Any]],
        installed_release_digest: str | None,
    ) -> bool:
        expected = {
            "application_id": application_id,
            "reporter_subnet_ref": self.subnet_ref,
            "idempotency_key": idempotency_key,
            "summary": summary,
            "details": details,
            "evidence": [dict(item) for item in evidence],
        }
        if any(raw.get(field) != value for field, value in expected.items()):
            return False
        return (
            installed_release_digest is None
            or raw.get("installed_release_digest") == installed_release_digest
        )

    def create_report(
        self,
        *,
        application_id: str,
        summary: str,
        details: str,
        idempotency_key: str,
        evidence: Sequence[Mapping[str, Any]] = (),
        installed_release_digest: str | None = None,
        reporter_ref: str | None = None,
    ) -> dict[str, Any]:
        application_id = str(application_id or "").strip().lower()
        idempotency_key = str(idempotency_key or "").strip()
        if not application_id:
            raise DevelopmentReportServiceError("application_id is required")
        if not idempotency_key:
            raise DevelopmentReportServiceError("idempotency_key is required")
        if reporter_ref is not None and (not reporter_ref.startswith("user:") or not reporter_ref[5:]):
            raise DevelopmentReportServiceError("A local user is required for reporter notifications")
        summary = str(summary or "").strip()
        details = str(details or "").strip()
        bounded_evidence = tuple(dict(item) for item in evidence)
        requested_release_digest = (
            str(installed_release_digest).strip().lower()
            if installed_release_digest is not None
            else None
        )
        state = self.store.read()
        for raw in state["reports"].values():
            if raw.get("idempotency_key") == idempotency_key:
                self._require_reporter(state, raw["report_id"], reporter_ref)
                if not self._same_report_request(
                    raw,
                    application_id=application_id,
                    summary=summary,
                    details=details,
                    idempotency_key=idempotency_key,
                    evidence=bounded_evidence,
                    installed_release_digest=requested_release_digest,
                ):
                    raise DevelopmentReportServiceError(
                        "DevelopmentReport idempotency identity collision"
                    )
                return {
                    "report": dict(raw),
                    "duplicate": True,
                    "message_id": state["outbound_messages"].get(raw["report_id"]),
                }
        application = self.application_store.get_application(application_id)
        installation = self.application_store.get_installation(application_id)
        release_digest = str(requested_release_digest or installation.installed_release_digest)
        signing = self.key_store.active_key(self.subnet_ref, "message_signing")
        report_id = _id("report", self.subnet_ref, application_id, idempotency_key)
        report = DevelopmentReport(
            report_id=report_id, application_id=application_id, publisher_ref=application.publisher_ref,
            reporter_subnet_ref=self.subnet_ref, reporter_key_id=signing.key_id,
            installed_release_digest=release_digest,
            installation_proof={"installation_id": installation.installation_id, "application_id": application_id, "release_digest": release_digest, "installation_revision": installation.revision},
            idempotency_key=idempotency_key, summary=summary, details=details,
            evidence=bounded_evidence, status="queued", revision=1,
        )
        self.admission.admit(
            report, recent_report_count=self._recent_count(state, self.subnet_ref),
            known_idempotency_keys=self._known_idempotency(state, self.subnet_ref),
            verify_local_installation=True,
        )
        message_id = _id("msg", report.report_id, "report", report.revision)
        envelope = self._seal(
            report.to_dict(), message_kind="report", sender_subnet_ref=self.subnet_ref,
            recipient_subnet_ref=application.publisher_ref, message_id=message_id,
        )
        report_payload = report.to_dict()

        def persist(current: dict[str, Any]) -> dict[str, Any]:
            existing = next(
                (
                    raw
                    for raw in current["reports"].values()
                    if raw.get("reporter_subnet_ref") == self.subnet_ref
                    and raw.get("idempotency_key") == idempotency_key
                ),
                None,
            )
            if existing is not None:
                self._require_reporter(current, existing["report_id"], reporter_ref)
                if not self._same_report_request(
                    existing,
                    application_id=application_id,
                    summary=summary,
                    details=details,
                    idempotency_key=idempotency_key,
                    evidence=bounded_evidence,
                    installed_release_digest=requested_release_digest,
                ):
                    raise DevelopmentReportServiceError(
                        "DevelopmentReport idempotency identity collision"
                    )
                return {
                    "report": dict(existing),
                    "duplicate": True,
                    "message_id": current["outbound_messages"].get(existing["report_id"]),
                }
            current["reports"][report.report_id] = report_payload
            if reporter_ref:
                current["report_recipients"][report.report_id] = reporter_ref
            current["outbound_messages"][report.report_id] = message_id
            current["outbox"].setdefault(message_id, {"kind": "report", "envelope": envelope.to_dict(), "status": "queued", "created_at": _iso(self.now())})
            return {
                "report": report_payload,
                "duplicate": False,
                "message_id": message_id,
            }

        persisted = self.store.mutate(persist)
        if persisted["duplicate"]:
            return persisted
        return {
            **persisted,
            "relay": self._dispatch_outbox(message_id),
        }

    def _dispatch_outbox(self, message_id: str) -> dict[str, Any]:
        item = self.store.read()["outbox"].get(message_id)
        if item is None:
            return {"accepted": True, "duplicate": True, "message_id": message_id, "local_status": "sent"}
        try:
            result = self.relay.enqueue(item["envelope"])
        except DevelopmentReportRelayError as exc:
            return {"accepted": False, "duplicate": False, "message_id": message_id, "local_status": "queued", "reason": str(exc)}
        destination_zone = str(item["envelope"].get("destination_zone") or "").lower()
        if destination_zone and destination_zone != self.relay.zone_id:
            peer = self.relay_peers.get(destination_zone)
            if peer is None:
                result = {**result, "forward_status": "queued", "forward_reason": "peer_not_configured"}
            else:
                try:
                    receipt = self.relay.forward(message_id, peer)
                    result = {**result, "forward_status": "forwarded", "forward_receipt": receipt}
                except Exception as exc:
                    result = {
                        **result,
                        "forward_status": "queued",
                        "forward_reason": (
                            str(exc)
                            if isinstance(exc, DevelopmentReportRelayError)
                            else "peer_transport_unavailable"
                        ),
                    }

        def mark_sent(state: dict[str, Any]) -> None:
            current = state["outbox"].get(message_id)
            if current is None:
                return
            state["outbox"].pop(message_id, None)
            state["outbound_messages"][message_id] = {
                "status": "sent", "kind": current["kind"], "sent_at": _iso(self.now()),
            }
        self.store.mutate(mark_sent)
        return {**result, "local_status": "sent"}

    def flush_outbox(self, *, limit: int = 100) -> dict[str, Any]:
        message_ids = list(sorted(self.store.read()["outbox"]))[:max(1, min(int(limit), 500))]
        results = []
        for message_id in message_ids:
            result = self._dispatch_outbox(message_id)
            results.append(result)
            if result.get("local_status") == "queued":
                break
        return {
            "attempted": len(results),
            "remaining": len(self.store.read()["outbox"]),
            "results": results,
            "relay": self.flush_relay_forwards(limit=limit),
        }

    def flush_relay_forwards(self, *, limit: int = 100) -> dict[str, Any]:
        results: list[dict[str, Any]] = []
        for item in self.relay.pending_forwards(limit=limit):
            peer = self.relay_peers.get(item["destination_zone"])
            if peer is None:
                results.append({**item, "status": "queued", "reason": "peer_not_configured"})
                continue
            try:
                receipt = self.relay.forward(item["message_id"], peer)
            except Exception as exc:
                results.append(
                    {
                        **item,
                        "status": "queued",
                        "reason": (
                            str(exc)
                            if isinstance(exc, DevelopmentReportRelayError)
                            else "peer_transport_unavailable"
                        ),
                    }
                )
                continue
            results.append({**item, "status": "forwarded", "receipt": receipt})
        return {
            "attempted": len(results),
            "remaining": len(self.relay.pending_forwards(limit=500)),
            "results": results,
        }

    def _append_event(self, state: dict[str, Any], event: DevelopmentReportStatusEvent) -> None:
        events = state["events"].setdefault(event.report_id, [])
        if events:
            current = DevelopmentReportStatusEvent.from_mapping(events[-1])
            if event.revision <= current.revision:
                if event.to_dict() == current.to_dict():
                    return
                raise DevelopmentReportServiceError("public report status rollback or fork detected")
            if event.revision != current.revision + 1:
                raise DevelopmentReportServiceError("public report status cursor gap detected")
        elif event.revision != 1:
            raise DevelopmentReportServiceError("public report status must start at revision 1")
        events.append(event.to_dict())

    def _next_event(
        self,
        report: DevelopmentReport,
        *,
        status: str,
        reason_code: str | None = None,
        release_digest: str | None = None,
        expected_previous_revision: int | None = None,
    ) -> DevelopmentReportStatusEvent:
        state = self.store.read()
        events = state["events"].get(report.report_id) or []
        revision = int(events[-1]["revision"]) + 1 if events else 1
        if expected_previous_revision is not None and revision != expected_previous_revision + 1:
            raise DevelopmentReportServiceError("public report advanced. Review its current status before retrying")
        return DevelopmentReportStatusEvent(
            event_id=_id("report_event", report.report_id, revision, status, release_digest or ""),
            report_id=report.report_id, application_id=report.application_id,
            publisher_ref=report.publisher_ref, reporter_subnet_ref=report.reporter_subnet_ref,
            status=status, revision=revision, reason_code=reason_code,
            release_digest=release_digest, occurred_at=_iso(self.now()),
        )

    def _send_status(self, report: DevelopmentReport, event: DevelopmentReportStatusEvent) -> dict[str, Any]:
        message_id = _id("msg", report.report_id, "status", event.revision)
        envelope = self._seal(
            event.to_dict(), message_kind="status", sender_subnet_ref=self.subnet_ref,
            recipient_subnet_ref=report.reporter_subnet_ref, message_id=message_id,
        )
        def persist(state: dict[str, Any]) -> dict[str, Any] | None:
            history = state["events"].get(report.report_id) or []
            if event.status == "accepted" and history and history[-1]["status"] not in {"received", "triaged"}:
                # Another command can advance the report while the envelope is being sealed.
                return history[-1]
            self._append_event(state, event)
            state["outbox"].setdefault(message_id, {"kind": "status", "envelope": envelope.to_dict(), "status": "queued", "created_at": _iso(self.now())})
            return None
        existing = self.store.mutate(persist)
        if existing is not None:
            return {"event": existing, "message_id": _id("msg", report.report_id, "status", existing["revision"]), "duplicate": True}
        result = self._dispatch_outbox(message_id)
        return {"event": event.to_dict(), "message_id": message_id, "relay": result}

    def receive(self, *, limit: int = 20) -> list[dict[str, Any]]:
        with mutation_lock(self.store.root / ".receive.lock", timeout_s=30):
            results = self._receive_once(limit=limit)
        self.reconcile_report_status(limit=limit)
        self.reconcile_ticket_verification(limit=limit)
        return results

    def _receive_once(self, *, limit: int) -> list[dict[str, Any]]:
        deliveries = self.relay.poll(self.subnet_ref, limit=limit)
        results: list[dict[str, Any]] = []
        for delivery in deliveries:
            envelope = delivery["envelope"]
            message_id = envelope["message_id"]
            state = self.store.read()
            processed = state["processed_messages"].get(message_id)
            if processed is not None:
                disposition = "duplicate"
                result = dict(processed)
            else:
                try:
                    payload = self._open(envelope)
                    result = self._consume(envelope, payload)
                    disposition = "accepted"
                except Exception as exc:
                    result = {"ok": False, "message_id": message_id, "error": type(exc).__name__, "detail": str(exc)}
                    disposition = "rejected"
                self.store.mutate(lambda current: current["processed_messages"].__setitem__(message_id, dict(result)))
            ack = DevelopmentReportAck(
                message_id=message_id, recipient_subnet_ref=self.subnet_ref,
                disposition=disposition, delivery_id=delivery["delivery_id"], accepted_at=_iso(self.now()),
            )
            self.relay.acknowledge(ack)
            results.append({**result, "delivery_disposition": disposition})
        return results

    def reconcile_ticket_verification(self, *, limit: int = 50) -> None:
        """Return the reporter's outcome to the private ticket that owned the repair."""
        state = self.store.read()
        attempted = 0
        for intake in state["intakes"].values():
            history = state["events"].get(intake["report_id"]) or []
            if intake["status"] != "accepted" or not history or history[-1]["status"] not in {"verified", "still_reproduces"}:
                continue
            event = history[-1]
            for ticket_id in intake["internal_ticket_refs"]:
                ticket = self.ticket_service.get_ticket(ticket_id)
                if not ticket:
                    continue
                link = (ticket.get("metadata") or {}).get("development_report") or {}
                origin = ticket.get("origin_scope") or {}
                origin_report = origin.get("id") if origin.get("type") == "development_report" else None
                if (link.get("report_id") or origin_report) != event["report_id"] or (
                    link.get("status") == event["status"] and link.get("revision") == event["revision"]
                ):
                    continue
                attempted += 1
                try:
                    if event["status"] == "still_reproduces" and ticket["status"] in {"resolved", "verified", "closed"}:
                        self.ticket_service.reopen_ticket(
                            ticket_id, actor="system:development_report", expected_revision=ticket["revision"],
                            reason="The reporter still reproduces the issue on the addressed release",
                            evidence_refs=[{"type": "development_report_status", "id": event["event_id"],
                                            "release_digest": event["release_digest"]}],
                        )
                    self.ticket_service.link_development_report(ticket_id, report=event, relay={"local_status": "synced"})
                except (KeyError, ValueError, OSError):
                    _LOG.debug("Dev Ticket verification reconciliation will retry for %s", ticket_id, exc_info=True)
                if attempted >= limit:
                    return

    def _consume(self, envelope: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        kind = envelope["message_kind"]
        if kind == "report":
            return self._consume_report(envelope, payload)
        if kind == "status":
            return self._consume_status(envelope, payload)
        if kind == "verification":
            return self._consume_verification(envelope, payload)
        if kind == "resync":
            return self._consume_resync(envelope, payload)
        if kind == "resync_snapshot":
            return self._consume_resync_snapshot(envelope, payload)
        if kind == "appeal":
            return self._consume_appeal(envelope, payload)
        if kind == "appeal_response":
            return self._consume_appeal_response(envelope, payload)
        raise DevelopmentReportServiceError("unsupported report relay message kind")

    def _consume_report(self, envelope: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        report = DevelopmentReport.from_mapping(payload)
        if report.reporter_subnet_ref != envelope["sender_subnet_ref"] or report.publisher_ref != self.subnet_ref:
            raise DevelopmentReportServiceError("DevelopmentReport envelope identity does not match payload")
        state = self.store.read()
        existing = state["raw_intake"].get(report.report_id)
        raw_digest = f"sha256:{hashlib.sha256(canonical_json_bytes(report.to_dict())).hexdigest()}"
        if existing is not None:
            if f"sha256:{hashlib.sha256(canonical_json_bytes(existing)).hexdigest()}" != raw_digest:
                raise DevelopmentReportServiceError("DevelopmentReport identity collision")
            return {"ok": True, "duplicate": True, "report_id": report.report_id}
        admission = self.admission.admit(
            report, recent_report_count=self._recent_count(state, report.reporter_subnet_ref),
            known_idempotency_keys=self._known_idempotency(state, report.reporter_subnet_ref),
        )
        intake = DevelopmentReportIntake(
            intake_id=_id("intake", self.subnet_ref, report.report_id), report_id=report.report_id,
            application_id=report.application_id, reporter_subnet_ref=report.reporter_subnet_ref,
            raw_payload_digest=admission.raw_payload_digest,
            normalized_summary=admission.normalized_summary, normalized_details=admission.normalized_details,
            redaction_findings=admission.redaction_findings,
            model_classification=admission.model_classification, admission=admission.to_dict(),
            status="quarantined", revision=1, received_at=_iso(self.now()), updated_at=_iso(self.now()),
        )

        def persist(current: dict[str, Any]) -> None:
            current["raw_intake"][report.report_id] = report.to_dict()
            current["intakes"][report.report_id] = intake.to_dict()
        self.store.mutate(persist)
        event = self._next_event(report, status="received")
        self._send_status(report, event)
        return {"ok": True, "duplicate": False, "report_id": report.report_id, "intake_id": intake.intake_id}

    def _consume_status(self, envelope: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        event = DevelopmentReportStatusEvent.from_mapping(payload)
        report_raw = self.store.read()["reports"].get(event.report_id)
        if report_raw is None:
            raise DevelopmentReportServiceError("status event references an unknown local report")
        report = DevelopmentReport.from_mapping(report_raw)
        if (envelope["sender_subnet_ref"] != report.publisher_ref or event.publisher_ref != report.publisher_ref
                or event.reporter_subnet_ref != self.subnet_ref or event.application_id != report.application_id):
            raise DevelopmentReportServiceError("status event publisher identity is invalid")
        return self._record_reporter_status(event)

    def _record_reporter_status(self, event: DevelopmentReportStatusEvent) -> dict[str, Any]:
        value = event.to_dict()
        missing_release = False
        if event.release_digest is not None:
            try:
                release = self.application_store.get_release(event.application_id, event.release_digest)
            except FileNotFoundError:
                missing_release = True
            else:
                if event.report_id not in release.addresses_report_ids:
                    raise DevelopmentReportServiceError("status release does not address this report")

        def persist(state: dict[str, Any]) -> str:
            events = state["events"].get(event.report_id) or []
            if event.revision <= len(events):
                if events[event.revision - 1] != value:
                    raise DevelopmentReportServiceError("public report status rollback or fork detected")
                state["pending_status"].pop(event.event_id, None)
                return event.status
            saved = state["pending_status"].get(event.event_id)
            if saved is not None and saved != value:
                raise DevelopmentReportServiceError("deferred report status identity changed")
            if missing_release or event.revision != len(events) + 1:
                state["pending_status"][event.event_id] = value
                return "awaiting_release_metadata" if missing_release else "awaiting_status_history"
            self._append_event(state, event)
            current = DevelopmentReport.from_mapping(state["reports"][event.report_id])
            state["reports"][event.report_id] = replace(current, status=event.status, revision=max(current.revision + 1, event.revision), updated_at=_iso(self.now())).to_dict()
            state["pending_status"].pop(event.event_id, None)
            return event.status

        return {"ok": True, "report_id": event.report_id, "status": self.store.mutate(persist), "revision": event.revision}

    def reconcile_report_status(self, *, limit: int = 50) -> None:
        state = self.store.read()
        pending = sorted(state["pending_status"].values(), key=lambda event: (event["revision"], event["report_id"]))
        for event in pending[:limit]:
            try:
                self._record_reporter_status(DevelopmentReportStatusEvent.from_mapping(event))
            except DevelopmentReportServiceError:
                _LOG.warning("Rejected deferred Development Report status %s", event["event_id"])
                self.store.mutate(lambda current: current["pending_status"].pop(event["event_id"], None))
        if not self.verification_notice:
            return
        state = self.store.read()
        attempts = 0
        for report_id, principal in state["report_recipients"].items():
            history = state["events"].get(report_id) or []
            if not history or history[-1]["status"] not in _REVIEWABLE:
                continue
            raw = state["reports"].get(report_id)
            release_digest = history[-1].get("release_digest")
            notice_id = _id("report_notice", report_id, release_digest)
            if not raw or not release_digest or notice_id in state["verification_notices"]:
                continue
            attempts += 1
            try:
                report = DevelopmentReport.from_mapping(raw)
                release = self.application_store.get_release(report.application_id, release_digest)
                self.verification_notice(principal_ref=principal, subnet_ref=self.subnet_ref,
                                         notice_id=notice_id, report=report, release=release,
                                         application_title=str(self.application_store.get_application(
                                             report.application_id).display.get("title") or report.application_id))
            except Exception:
                _LOG.debug("Development Report notice will be retried for %s", report_id, exc_info=True)
            else:
                self.store.mutate(lambda current: current["verification_notices"].setdefault(notice_id, True))
            if attempts >= limit:
                break

    @staticmethod
    def _require_reporter(state, report_id, reporter_ref):
        bound = state["report_recipients"].get(report_id)
        if bound and bound != reporter_ref:
            raise PermissionError("This Development Report belongs to another user")

    def _intake_lock(self, report_id: str):
        return mutation_lock(self.store.root / (_id("decision", report_id) + ".lock"), timeout_s=30.0)

    def triage(self, report_id: str, *, outcome: str = "triaged", reason_code: str | None = None) -> dict[str, Any]:
        with self._intake_lock(report_id):
            return self._triage(report_id, outcome=outcome, reason_code=reason_code)

    def _triage(self, report_id: str, *, outcome: str, reason_code: str | None, receipt: str | None = None) -> dict[str, Any]:
        if outcome not in {"triaged", "declined", "duplicate"}:
            raise DevelopmentReportServiceError("triage outcome is invalid")
        report, intake = self._publisher_records(report_id)
        current_event = self.public_status(report_id)
        if (
            intake.status == outcome
            and current_event is not None
            and current_event.get("status") == outcome
            and current_event.get("reason_code") == reason_code
        ):
            return {
                "event": dict(current_event),
                "message_id": _id("msg", report.report_id, "status", current_event["revision"]),
                "duplicate": True,
            }
        if intake.status not in {"quarantined", "triaged"}:
            raise DevelopmentReportServiceError("publisher intake cannot be triaged from current state")
        updated = replace(intake, status=outcome, revision=intake.revision + 1, updated_at=_iso(self.now()))
        self._commit_intake(updated, receipt)
        return self._send_status(report, self._next_event(report, status=outcome, reason_code=reason_code))

    def _publisher_records(self, report_id: str) -> tuple[DevelopmentReport, DevelopmentReportIntake]:
        state = self.store.read()
        report_raw = state["raw_intake"].get(report_id)
        intake_raw = state["intakes"].get(report_id)
        if report_raw is None or intake_raw is None:
            raise DevelopmentReportServiceError("publisher intake is unknown")
        return DevelopmentReport.from_mapping(report_raw), DevelopmentReportIntake.from_mapping(intake_raw)

    def accept(self, report_id: str, *, actor: str, policy_ref: str | None = None) -> dict[str, Any]:
        with self._intake_lock(report_id):
            return self._accept(report_id, actor=actor, policy_ref=policy_ref)

    def _accept(self, report_id: str, *, actor: str, policy_ref: str | None = None, receipt: str | None = None) -> dict[str, Any]:
        report, intake = self._publisher_records(report_id)
        if intake.status == "accepted":
            result = {"accepted": True, "duplicate": True, "intake": intake.to_dict(), "ticket_refs": list(intake.internal_ticket_refs)}
            current = self.public_status(report_id)
            if current is None or current.get("status") in {"received", "triaged"}:
                result.update(self._best_effort_acceptance_status(report))
            return result
        if intake.status not in {"quarantined", "triaged"}:
            raise DevelopmentReportServiceError("publisher intake cannot be accepted from current state")
        metadata = {
            "external_development_report": {
                "report_id": report.report_id, "reporter_subnet_ref": report.reporter_subnet_ref,
                "application_id": report.application_id, "installed_release_digest": report.installed_release_digest,
                "normalized_details": intake.normalized_details,
                "redaction_findings": list(intake.redaction_findings),
                "model_classification": dict(intake.model_classification) if intake.model_classification is not None else None,
                "raw_payload_digest": intake.raw_payload_digest,
            }
        }
        signal_result = self.ticket_service.capture_signal(
            kind="development_request", summary=intake.normalized_summary,
            owner_scope={"type": "application_publisher", "id": self.subnet_ref},
            origin_scope={"type": "development_report", "id": report.report_id, "subnet_ref": report.reporter_subnet_ref},
            target_scope={"type": "application", "id": report.application_id, "release_digest": report.installed_release_digest},
            source="application_report", dedup_key=f"external-report:{self.subnet_ref}:{report.report_id}",
            evidence_refs=tuple(dict(item) for item in intake.admission.get("normalized_evidence") or ()),
            metadata=metadata, policy={"accepted_by": actor, "policy_ref": policy_ref},
            relation_refs=({"type": "development_report", "id": report.report_id},),
        )
        ticket_result = self.ticket_service.ensure_ticket_for_signal(
            signal_result["signal"], kind="development_request", status="proposed",
            source="application_report", dedup_key=f"external-report-ticket:{self.subnet_ref}:{report.report_id}",
            metadata=metadata, policy={"accepted_by": actor, "policy_ref": policy_ref},
            relation_refs=({"type": "development_report", "id": report.report_id},),
        )
        refs = (str(ticket_result["ticket"]["ticket_id"]),)
        updated = replace(intake, status="accepted", revision=intake.revision + 1, internal_ticket_refs=refs, updated_at=_iso(self.now()))
        self._commit_intake(updated, receipt)
        public = self._best_effort_acceptance_status(report)
        return {"accepted": True, "duplicate": False, "intake": updated.to_dict(), "ticket_refs": list(refs), **public}

    def _commit_intake(self, intake: DevelopmentReportIntake, receipt: str | None) -> None:
        def commit(state: dict[str, Any]) -> None:
            previous = state["intakes"][intake.report_id]
            if previous["revision"] != intake.revision - 1:
                raise DevelopmentReportServiceError("publisher intake revision conflict")
            state["intakes"][intake.report_id] = intake.to_dict()
            if receipt:
                state.setdefault("decision_receipts", {})[receipt] = {
                    "report_id": intake.report_id, "status": intake.status, "revision": intake.revision,
                    "ticket_refs": list(intake.internal_ticket_refs),
                }
        self.store.mutate(commit)

    def review_batch(
        self, application_id: str, decisions: Sequence[Mapping[str, Any]], *, actor: str, idempotency_key: str,
    ) -> dict[str, Any]:
        """Review each publisher record independently and resume a partially delivered batch."""
        if not application_id or not actor or not isinstance(idempotency_key, str) or not 1 <= len(idempotency_key) <= 200 or not 1 <= len(decisions) <= 50:
            raise DevelopmentReportServiceError("application, actor, command key and 1 to 50 decisions are required")
        if not all(isinstance(row, Mapping) and isinstance(row.get("report_id"), str)
                   and 1 <= len(row["report_id"]) <= 200 for row in decisions):
            raise DevelopmentReportServiceError("every decision needs a bounded report ID")
        rows = [dict(row) for row in decisions]
        if len({row.get("report_id") for row in rows}) != len(rows):
            raise DevelopmentReportServiceError("a batch must contain distinct report IDs")
        batch_id = _id("review", self.subnet_ref, actor, idempotency_key)
        fingerprint = hashlib.sha256(canonical_json_bytes([application_id, rows])).hexdigest()

        def reserve(state: dict[str, Any]) -> None:
            batches = state.setdefault("review_batches", {})
            previous = batches.get(batch_id)
            previous_digest = previous["digest"] if isinstance(previous, dict) else previous
            if previous_digest is not None and previous_digest != fingerprint:
                raise DevelopmentReportServiceError("review command key was already used for different decisions")
            if previous is None:
                batches[batch_id] = fingerprint
            if not isinstance(previous, dict) and all(
                not (row.keys() - {"report_id", "expected_revision", "decision", "reason_code"})
                and type(row.get("expected_revision")) is int and row["expected_revision"] >= 1
                and row.get("decision") in ("accept", "declined", "duplicate")
                and (row.get("reason_code") is None or isinstance(row["reason_code"], str) and len(row["reason_code"]) <= 128)
                for row in rows
            ):
                # The earlier store retained only the fingerprint. An exact replay
                # supplies its original payload; the existing row receipts stay in place.
                batches[batch_id] = {"batch_id": batch_id, "digest": fingerprint, "application_id": application_id,
                                     "actor": actor, "created_at": self.now().isoformat(), "idempotency_key": idempotency_key,
                                     "decisions": rows}
        self.store.mutate(reserve)
        results = []
        for row in rows:
            report_id = str(row.get("report_id") or "")
            receipt = _id("decision", batch_id, report_id)
            try:
                with self._intake_lock(report_id):
                    report, intake = self._publisher_records(report_id)
                    if report.application_id != application_id or report.publisher_ref != self.subnet_ref:
                        raise DevelopmentReportServiceError("report is outside the publisher Application scope")
                    committed = self.store.read().get("decision_receipts", {}).get(receipt)
                    delivery = {}
                    if committed is None:
                        if type(row.get("expected_revision")) is not int or row["expected_revision"] != intake.revision:
                            results.append({
                                "ok": False, "report_id": report_id, "code": "revision_conflict",
                                "reason": "publisher intake revision conflict", "current_revision": intake.revision,
                            })
                            continue
                        if intake.status not in {"quarantined", "triaged"}:
                            raise DevelopmentReportServiceError("report has already been decided")
                        decision, reason = row.get("decision"), row.get("reason_code")
                        if decision == "accept":
                            accepted = self._accept(report_id, actor=actor, receipt=receipt)
                            if (accepted.get("status_delivery") or {}).get("retryable"):
                                delivery["status_delivery"] = accepted["status_delivery"]
                        elif decision in ("declined", "duplicate") and isinstance(reason, str) and reason:
                            # Validate the public reason before committing the publisher disposition.
                            self._next_event(report, status=decision, reason_code=reason)
                            self._triage(report_id, outcome=decision, reason_code=reason, receipt=receipt)
                        else:
                            raise DevelopmentReportServiceError("choose accept, declined or duplicate and give a reason for an adverse decision")
                        committed = self.store.read()["decision_receipts"][receipt]
                    elif intake.revision == committed["revision"]:
                        public = self.public_status(report_id)
                        if public is None or public["status"] in {"received", "triaged"}:
                            self._send_status(report, self._next_event(report, status=committed["status"], reason_code=row.get("reason_code") if committed["status"] != "accepted" else None))
                    results.append({"ok": True, **committed, **delivery})
            except ValueError as exc:
                committed = self.store.read().get("decision_receipts", {}).get(receipt)
                if committed:
                    results.append({"ok": True, **committed, "status_delivery": {"status": "deferred", "retryable": True, "error_type": type(exc).__name__}})
                else:
                    results.append({"ok": False, "report_id": report_id, "reason": str(exc)})
            except OSError as exc:
                committed = self.store.read().get("decision_receipts", {}).get(receipt)
                results.append({"ok": bool(committed), "report_id": report_id, **(committed or {}),
                                "status_delivery": {"status": "deferred", "retryable": True, "error_type": type(exc).__name__}})
        def finish(state: dict[str, Any]) -> None:
            batch = state["review_batches"][batch_id]
            if isinstance(batch, dict):
                batch["outcomes"] = {row["report_id"]: row for row in results}
        self.store.mutate(finish)
        return {"batch_id": batch_id, "results": results, "complete": all(row["ok"] for row in results)}

    def _best_effort_acceptance_status(self, report: DevelopmentReport) -> dict[str, Any]:
        """Keep publisher acceptance authoritative when reverse delivery is unavailable.

        The local intake and Dev Ticket are committed before the public status is
        projected. A directory or relay outage must therefore be represented as
        deferred delivery, not as a failed acceptance that invites a duplicate
        operator action. Repeating ``accept`` retries the missing public event.
        """

        try:
            event_result = self._send_status(
                report,
                self._next_event(report, status="accepted"),
            )
        except Exception as exc:
            return {
                "status_delivery": {
                    "status": "deferred",
                    "retryable": True,
                    "error_type": type(exc).__name__,
                }
            }
        return {
            "public": event_result,
            "status_delivery": {"status": "queued", "retryable": False},
        }

    def set_public_status(
        self,
        report_id: str,
        *,
        status: str,
        reason_code: str | None = None,
        release_digest: str | None = None,
    ) -> dict[str, Any]:
        report, intake = self._publisher_records(report_id)
        if intake.status != "accepted":
            raise DevelopmentReportServiceError("only an accepted publisher intake may advance work status")
        current_raw = self.public_status(report_id)
        current = str(current_raw.get("status") if current_raw else "received")
        if (
            current_raw is not None
            and current == status
            and current_raw.get("reason_code") == reason_code
            and current_raw.get("release_digest") == release_digest
        ):
            return {
                "event": dict(current_raw),
                "message_id": _id("msg", report.report_id, "status", current_raw["revision"]),
                "duplicate": True,
            }
        if status not in _PUBLISHER_TRANSITIONS.get(current, set()):
            raise DevelopmentReportServiceError(f"invalid public report transition: {current} -> {status}")
        if status == "deferred" and not reason_code:
            raise DevelopmentReportServiceError("deferring a public plan requires a reporter-visible reason code")
        if release_digest is not None:
            release = self.application_store.get_release(report.application_id, release_digest)
            if report_id not in release.addresses_report_ids:
                raise DevelopmentReportServiceError("exact ApplicationRelease does not address this report")
            channels = self.application_store.get_channels(report.application_id).get("channels") or {}
            expected_status = "released" if channels.get("stable") == release_digest or release.lifecycle == "stable" else "prerelease_available"
            if status != expected_status:
                raise DevelopmentReportServiceError("release lifecycle does not match public status")
        return self._send_status(report, self._next_event(report, status=status, reason_code=reason_code, release_digest=release_digest,
                                 expected_previous_revision=int(current_raw["revision"]) if current_raw else 0))

    def validate_release_addresses(
        self,
        application_id: str,
        release_digest: str,
        report_ids: tuple[str, ...],
    ) -> dict[str, Any]:
        bounded = tuple(sorted({str(item).strip() for item in report_ids if str(item).strip()}))
        if len(bounded) > 200:
            raise DevelopmentReportServiceError("addressed report set exceeds 200 items")
        for report_id in bounded:
            report, intake = self._publisher_records(report_id)
            if report.application_id != application_id or intake.application_id != application_id:
                raise DevelopmentReportServiceError(
                    "addressed report is not an intake for this Application"
                )
            if intake.status != "accepted":
                raise DevelopmentReportServiceError(
                    "addressed report is not an accepted publisher intake"
                )
            current = self.public_status(report_id)
            status = str(current.get("status") if current else "received")
            if status in {"planned", "still_reproduces"}:
                continue
            if (
                status in _REVIEWABLE | {"verified"}
                and current is not None
                and current.get("release_digest") == release_digest
            ):
                continue
            raise DevelopmentReportServiceError(
                f"addressed report is not ready for release: {report_id} ({status})"
            )
        return {
            "ok": True,
            "application_id": application_id,
            "release_digest": release_digest,
            "validated_report_ids": list(bounded),
        }

    def announce_release(self, application_id: str, release_digest: str) -> list[dict[str, Any]]:
        release = self.application_store.get_release(application_id, release_digest)
        channels = self.application_store.get_channels(application_id).get("channels") or {}
        if channels.get("stable") == release_digest or release.lifecycle == "stable":
            status = "released"
        elif channels.get("prerelease") == release_digest or release.lifecycle in {"trial", "prerelease"}:
            status = "prerelease_available"
        else:
            raise DevelopmentReportServiceError("addressed release is not published on an installable channel")
        results = []
        for report_id in release.addresses_report_ids:
            report, intake = self._publisher_records(report_id)
            if report.application_id != application_id or intake.status != "accepted":
                raise DevelopmentReportServiceError("addressed report is not an accepted intake for this Application")
            current = self.public_status(report_id) or {}
            if current.get("release_digest") == release_digest and current.get("status") in {"verified", "still_reproduces"}:
                # Promotion of the same bytes must preserve the reporter's outcome.
                results.append({"event": current, "duplicate": True})
                continue
            results.append(self.set_public_status(report_id, status=status, release_digest=release_digest))
        return results

    def _installed_for_review(self, report: DevelopmentReport, release_digest: str) -> bool:
        try:
            installation = self.application_store.get_installation(report.application_id)
            selection = self.application_store.read_application_runtime_channel(report.application_id).selected_edition
        except FileNotFoundError:
            return False
        return (installation.installed_release_digest == release_digest
                and installation.status in {"active", "degraded"}
                and (selection is None or selection.release_digest == release_digest))

    def verify_release(self, report_id: str, *, outcome: str, release_digest: str,
                       reporter_ref: str | None = None) -> dict[str, Any]:
        if outcome not in {"verified", "still_reproduces"}:
            raise DevelopmentReportServiceError("verification outcome is invalid")
        state = self.store.read()
        self._require_reporter(state, report_id, reporter_ref)
        report_raw = state["reports"].get(report_id)
        if report_raw is None:
            raise DevelopmentReportServiceError("local DevelopmentReport is unknown")
        report = DevelopmentReport.from_mapping(report_raw)
        if not self._installed_for_review(report, release_digest):
            raise DevelopmentReportServiceError("guest must install the exact addressed release before verification")
        release = self.application_store.get_release(report.application_id, release_digest)
        if report_id not in release.addresses_report_ids:
            raise DevelopmentReportServiceError("installed release does not address this report")
        current = self.public_status(report_id)
        if current is None or current.get("release_digest") != release_digest or current.get("status") not in _REVIEWABLE | {outcome}:
            raise DevelopmentReportServiceError("publisher has not announced this addressed release")
        payload = {
            "schema": "adaos.application.development_report_verification.v1",
            "verification_id": _id("verification", report_id, release_digest, outcome),
            "report_id": report_id, "application_id": report.application_id,
            "reporter_subnet_ref": self.subnet_ref, "publisher_ref": report.publisher_ref,
            "release_digest": release_digest, "outcome": outcome, "created_at": _iso(self.now()),
        }
        message_id = _id("msg", report_id, "verification", release_digest, outcome)
        if current["status"] == outcome or message_id in state["outbound_messages"]:
            return {"verification": payload, "message_id": message_id, "duplicate": True}
        envelope = self._seal(payload, message_kind="verification", sender_subnet_ref=self.subnet_ref, recipient_subnet_ref=report.publisher_ref, message_id=message_id)
        other = _id("msg", report_id, "verification", release_digest,
                    "verified" if outcome == "still_reproduces" else "still_reproduces")

        def persist(current_state):
            history = current_state["events"].get(report_id) or []
            if (not history or history[-1] != current or other in current_state["outbox"]
                    or other in current_state["outbound_messages"]):
                raise DevelopmentReportServiceError("Review the current report status before sending another outcome")
            if message_id not in current_state["outbound_messages"]:
                current_state["outbox"].setdefault(message_id, {"kind": "verification", "envelope": envelope.to_dict(),
                                                               "status": "queued", "created_at": _iso(self.now())})

        self.store.mutate(persist)
        result = self._dispatch_outbox(message_id)
        return {"verification": payload, "message_id": message_id, "relay": result}

    def _consume_verification(self, envelope: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        required = {"schema", "verification_id", "report_id", "application_id", "reporter_subnet_ref", "publisher_ref", "release_digest", "outcome", "created_at"}
        if set(payload) != required or payload.get("schema") != "adaos.application.development_report_verification.v1":
            raise DevelopmentReportServiceError("verification payload is invalid")
        report, intake = self._publisher_records(str(payload["report_id"]))
        if (intake.status != "accepted" or payload["reporter_subnet_ref"] != report.reporter_subnet_ref
                or envelope["sender_subnet_ref"] != report.reporter_subnet_ref or payload["publisher_ref"] != self.subnet_ref
                or payload["application_id"] != report.application_id):
            raise DevelopmentReportServiceError("verification identity is invalid")
        release = self.application_store.get_release(report.application_id, str(payload["release_digest"]))
        if report.report_id not in release.addresses_report_ids or payload["outcome"] not in {"verified", "still_reproduces"}:
            raise DevelopmentReportServiceError("verification release or outcome is invalid")
        current = self.public_status(report.report_id) or {}
        if current.get("release_digest") != release.release_digest or current.get("status") not in _REVIEWABLE | {payload["outcome"]}:
            raise DevelopmentReportServiceError("verification does not match the current addressed release")
        if current["status"] == payload["outcome"]:
            return {"ok": True, "report_id": report.report_id, "status": current["status"], "duplicate": True}
        event = self._next_event(report, status=str(payload["outcome"]), release_digest=release.release_digest,
                                 expected_previous_revision=current["revision"])
        self._send_status(report, event)
        return {"ok": True, "report_id": report.report_id, "status": payload["outcome"], "release_digest": release.release_digest}

    def request_resync(self, report_id: str, *, after_revision: int, limit: int = 100) -> dict[str, Any]:
        report_raw = self.store.read()["reports"].get(report_id)
        if report_raw is None:
            raise DevelopmentReportServiceError("local DevelopmentReport is unknown")
        report = DevelopmentReport.from_mapping(report_raw)
        request = DevelopmentReportResync(
            request_id=_id("resync", report_id, after_revision, limit), report_id=report_id,
            requester_subnet_ref=self.subnet_ref, after_revision=after_revision, limit=limit,
            created_at=_iso(self.now()),
        )
        message_id = _id("msg", report_id, "resync", after_revision, limit)
        envelope = self._seal(request.to_dict(), message_kind="resync", sender_subnet_ref=self.subnet_ref, recipient_subnet_ref=report.publisher_ref, message_id=message_id)
        self.store.mutate(lambda state: state["outbox"].setdefault(message_id, {"kind": "resync", "envelope": envelope.to_dict(), "status": "queued", "created_at": _iso(self.now())}))
        return {"request": request.to_dict(), "message_id": message_id, "relay": self._dispatch_outbox(message_id)}

    def _consume_resync(self, envelope: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        request = DevelopmentReportResync.from_mapping(payload)
        report, _ = self._publisher_records(request.report_id)
        if request.requester_subnet_ref != report.reporter_subnet_ref or envelope["sender_subnet_ref"] != report.reporter_subnet_ref:
            raise DevelopmentReportServiceError("resync requester is invalid")
        events = self.store.read()["events"].get(report.report_id) or []
        selected = [dict(item) for item in events if int(item["revision"]) > request.after_revision][:request.limit]
        snapshot = {
            "schema": "adaos.application.development_report_resync_snapshot.v1",
            "request_id": request.request_id, "report_id": report.report_id,
            "from_revision": request.after_revision, "events": selected,
            "has_more": bool(events and selected and int(selected[-1]["revision"]) < int(events[-1]["revision"])),
            "generated_at": _iso(self.now()),
        }
        message_id = _id("msg", report.report_id, "resync_snapshot", request.request_id)
        sealed = self._seal(snapshot, message_kind="resync_snapshot", sender_subnet_ref=self.subnet_ref, recipient_subnet_ref=report.reporter_subnet_ref, message_id=message_id)
        self.store.mutate(lambda state: state["outbox"].setdefault(message_id, {"kind": "resync_snapshot", "envelope": sealed.to_dict(), "status": "queued", "created_at": _iso(self.now())}))
        return {"ok": True, "report_id": report.report_id, "message_id": message_id, "relay": self._dispatch_outbox(message_id)}

    def _consume_resync_snapshot(self, envelope: Mapping[str, Any], payload: Mapping[str, Any]) -> dict[str, Any]:
        required = {"schema", "request_id", "report_id", "from_revision", "events", "has_more", "generated_at"}
        if set(payload) != required or payload.get("schema") != "adaos.application.development_report_resync_snapshot.v1" or not isinstance(payload.get("events"), list):
            raise DevelopmentReportServiceError("resync snapshot is invalid")
        report_raw = self.store.read()["reports"].get(str(payload["report_id"]))
        if report_raw is None:
            raise DevelopmentReportServiceError("resync report is unknown")
        report = DevelopmentReport.from_mapping(report_raw)
        if envelope["sender_subnet_ref"] != report.publisher_ref:
            raise DevelopmentReportServiceError("resync snapshot publisher is invalid")
        events = [DevelopmentReportStatusEvent.from_mapping(item) for item in payload["events"]]
        for event in events:
            if event.report_id != report.report_id or event.application_id != report.application_id or event.publisher_ref != report.publisher_ref or event.reporter_subnet_ref != self.subnet_ref:
                raise DevelopmentReportServiceError("resync status event identity is invalid")
            if event.release_digest is not None:
                release = self.application_store.get_release(report.application_id, event.release_digest)
                if report.report_id not in release.addresses_report_ids:
                    raise DevelopmentReportServiceError("resync status release does not address report")

        def persist(state: dict[str, Any]) -> None:
            for event in events:
                existing = {
                    int(item["revision"]): item
                    for item in state["events"].get(event.report_id) or []
                }
                if event.revision in existing:
                    if existing[event.revision] != event.to_dict():
                        raise DevelopmentReportServiceError("resync snapshot conflicts with local status history")
                    continue
                self._append_event(state, event)
            if events:
                current = DevelopmentReport.from_mapping(state["reports"][report.report_id])
                state["reports"][report.report_id] = replace(current, status=events[-1].status, revision=max(current.revision + 1, events[-1].revision), updated_at=_iso(self.now())).to_dict()
        self.store.mutate(persist)
        return {"ok": True, "report_id": report.report_id, "events_applied": len(events), "has_more": bool(payload["has_more"])}

    def submit_appeal(
        self,
        report_id: str,
        *,
        statement: str,
        idempotency_key: str,
    ) -> dict[str, Any]:
        idempotency_key = str(idempotency_key or "").strip()
        state = self.store.read()
        report_raw = state["reports"].get(report_id)
        if report_raw is None:
            raise DevelopmentReportServiceError("local DevelopmentReport is unknown")
        report = DevelopmentReport.from_mapping(report_raw)
        current = self.public_status(report_id)
        if current is None or current.get("status") not in {"declined", "duplicate"}:
            raise DevelopmentReportServiceError(
                "only a declined or duplicate DevelopmentReport may be appealed"
            )
        normalized_statement, _ = normalize_report_text(statement)
        for raw in state["appeals"].values():
            if raw.get("reporter_subnet_ref") != self.subnet_ref:
                continue
            if raw.get("idempotency_key") != idempotency_key:
                continue
            existing = DevelopmentReportAppeal.from_mapping(raw)
            if existing.report_id != report_id or existing.statement != normalized_statement:
                raise DevelopmentReportServiceError("appeal idempotency identity collision")
            return {
                "appeal": existing.to_dict(),
                "duplicate": True,
                "message_id": _id("msg", existing.appeal_id, "appeal", 1),
            }
        appeal = DevelopmentReportAppeal(
            appeal_id=_id("appeal", self.subnet_ref, report_id, idempotency_key),
            report_id=report_id,
            application_id=report.application_id,
            publisher_ref=report.publisher_ref,
            reporter_subnet_ref=self.subnet_ref,
            idempotency_key=idempotency_key,
            statement=normalized_statement,
            status="submitted",
            revision=1,
            created_at=_iso(self.now()),
            updated_at=_iso(self.now()),
        )
        message_id = _id("msg", appeal.appeal_id, "appeal", appeal.revision)
        envelope = self._seal(
            appeal.to_dict(),
            message_kind="appeal",
            sender_subnet_ref=self.subnet_ref,
            recipient_subnet_ref=report.publisher_ref,
            message_id=message_id,
        )

        def persist(current_state: dict[str, Any]) -> dict[str, Any]:
            existing_raw = next(
                (
                    raw
                    for raw in current_state["appeals"].values()
                    if raw.get("reporter_subnet_ref") == self.subnet_ref
                    and raw.get("idempotency_key") == idempotency_key
                ),
                None,
            )
            if existing_raw is not None:
                existing = DevelopmentReportAppeal.from_mapping(existing_raw)
                if (
                    existing.reporter_subnet_ref != self.subnet_ref
                    or existing.report_id != report_id
                    or existing.idempotency_key != idempotency_key
                    or existing.statement != normalized_statement
                ):
                    raise DevelopmentReportServiceError(
                        "appeal idempotency identity collision"
                    )
                return {
                    "appeal": existing.to_dict(),
                    "duplicate": True,
                    "message_id": _id("msg", existing.appeal_id, "appeal", 1),
                }
            current_state["appeals"][appeal.appeal_id] = appeal.to_dict()
            current_state["outbox"].setdefault(
                message_id,
                {
                    "kind": "appeal", "envelope": envelope.to_dict(),
                    "status": "queued", "created_at": _iso(self.now()),
                },
            )
            return {
                "appeal": appeal.to_dict(),
                "duplicate": False,
                "message_id": message_id,
            }

        persisted = self.store.mutate(persist)
        if persisted["duplicate"]:
            return persisted
        return {
            **persisted,
            "relay": self._dispatch_outbox(message_id),
        }

    def _consume_appeal(
        self, envelope: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        submitted = DevelopmentReportAppeal.from_mapping(payload)
        report, _ = self._publisher_records(submitted.report_id)
        if (
            submitted.status != "submitted"
            or submitted.application_id != report.application_id
            or submitted.publisher_ref != self.subnet_ref
            or submitted.reporter_subnet_ref != report.reporter_subnet_ref
            or envelope["sender_subnet_ref"] != report.reporter_subnet_ref
        ):
            raise DevelopmentReportServiceError("appeal identity is invalid")
        current_status = self.public_status(report.report_id)
        if current_status is None or current_status.get("status") not in {"declined", "duplicate"}:
            raise DevelopmentReportServiceError("appeal does not address an adverse decision")
        normalized_statement, _ = normalize_report_text(submitted.statement)
        received = replace(
            submitted,
            statement=normalized_statement,
            status="received",
            revision=submitted.revision + 1,
            updated_at=_iso(self.now()),
        )

        def persist(state: dict[str, Any]) -> None:
            existing = state["appeals"].get(received.appeal_id)
            if existing is not None:
                current = DevelopmentReportAppeal.from_mapping(existing)
                if current.report_id != received.report_id or current.statement != received.statement:
                    raise DevelopmentReportServiceError("appeal identity collision")
                return
            state["appeals"][received.appeal_id] = received.to_dict()

        self.store.mutate(persist)
        return {"ok": True, "appeal_id": received.appeal_id, "status": "received"}

    def resolve_appeal(
        self,
        appeal_id: str,
        *,
        resolution: str,
        rationale: str,
    ) -> dict[str, Any]:
        if resolution not in {"reopened", "corrected", "upheld"}:
            raise DevelopmentReportServiceError("appeal resolution is invalid")
        state = self.store.read()
        raw = state["appeals"].get(appeal_id)
        if raw is None:
            raise DevelopmentReportServiceError("publisher appeal is unknown")
        appeal = DevelopmentReportAppeal.from_mapping(raw)
        normalized_rationale, _ = normalize_report_text(rationale)
        if appeal.status == "resolved":
            if appeal.resolution != resolution or appeal.rationale != normalized_rationale:
                raise DevelopmentReportServiceError("appeal resolution identity collision")
            return {"appeal": appeal.to_dict(), "duplicate": True}
        if appeal.status != "received" or appeal.publisher_ref != self.subnet_ref:
            raise DevelopmentReportServiceError("appeal cannot be resolved from current state")
        report, intake = self._publisher_records(appeal.report_id)
        if intake.status not in {"declined", "duplicate"}:
            raise DevelopmentReportServiceError("appealed intake no longer has an adverse decision")
        resolved = replace(
            appeal,
            status="resolved",
            resolution=resolution,
            rationale=normalized_rationale,
            revision=appeal.revision + 1,
            updated_at=_iso(self.now()),
        )
        response_message_id = _id(
            "msg", appeal.appeal_id, "appeal_response", resolved.revision
        )
        response_envelope = self._seal(
            resolved.to_dict(),
            message_kind="appeal_response",
            sender_subnet_ref=self.subnet_ref,
            recipient_subnet_ref=report.reporter_subnet_ref,
            message_id=response_message_id,
        )
        reopen = resolution in {"reopened", "corrected"}
        event = self._next_event(report, status="triaged", reason_code="appeal_reopened") if reopen else None
        status_message_id = (
            _id("msg", report.report_id, "status", event.revision) if event is not None else None
        )
        status_envelope = (
            self._seal(
                event.to_dict(),
                message_kind="status",
                sender_subnet_ref=self.subnet_ref,
                recipient_subnet_ref=report.reporter_subnet_ref,
                message_id=status_message_id,
            )
            if event is not None and status_message_id is not None
            else None
        )

        def persist(current: dict[str, Any]) -> None:
            current["appeals"][appeal_id] = resolved.to_dict()
            if event is not None and status_message_id is not None and status_envelope is not None:
                current["intakes"][report.report_id] = replace(
                    intake,
                    status="triaged",
                    revision=intake.revision + 1,
                    updated_at=_iso(self.now()),
                ).to_dict()
                self._append_event(current, event)
                current["outbox"].setdefault(
                    status_message_id,
                    {
                        "kind": "status", "envelope": status_envelope.to_dict(),
                        "status": "queued", "created_at": _iso(self.now()),
                    },
                )
            current["outbox"].setdefault(
                response_message_id,
                {
                    "kind": "appeal_response", "envelope": response_envelope.to_dict(),
                    "status": "queued", "created_at": _iso(self.now()),
                },
            )

        self.store.mutate(persist)
        deliveries = []
        if status_message_id is not None:
            deliveries.append(self._dispatch_outbox(status_message_id))
        deliveries.append(self._dispatch_outbox(response_message_id))
        return {
            "appeal": resolved.to_dict(), "duplicate": False, "deliveries": deliveries,
        }

    def _consume_appeal_response(
        self, envelope: Mapping[str, Any], payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        resolved = DevelopmentReportAppeal.from_mapping(payload)
        raw = self.store.read()["appeals"].get(resolved.appeal_id)
        if raw is None:
            raise DevelopmentReportServiceError("appeal response is unsolicited")
        current = DevelopmentReportAppeal.from_mapping(raw)
        if (
            resolved.status != "resolved"
            or envelope["sender_subnet_ref"] != current.publisher_ref
            or resolved.report_id != current.report_id
            or resolved.application_id != current.application_id
            or resolved.publisher_ref != current.publisher_ref
            or resolved.reporter_subnet_ref != self.subnet_ref
            or resolved.idempotency_key != current.idempotency_key
            or resolved.statement != current.statement
            or resolved.revision <= current.revision
        ):
            raise DevelopmentReportServiceError("appeal response identity is invalid")
        self.store.mutate(
            lambda state: state["appeals"].__setitem__(resolved.appeal_id, resolved.to_dict())
        )
        return {
            "ok": True, "appeal_id": resolved.appeal_id,
            "status": resolved.status, "resolution": resolved.resolution,
        }
