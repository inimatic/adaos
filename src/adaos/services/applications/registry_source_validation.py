"""Private validation evidence for exact native Application records."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
import json
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping, TYPE_CHECKING

from adaos.domain.application import APPLICATION_INSTALLATION_SCHEMA, ApplicationInstallation, utc_now
from adaos.domain.application_access import canonical_payload_digest

if TYPE_CHECKING:
    from adaos.services.application_registry_projection import ApplicationRegistryProjection


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
CURRENT_VALIDATION_REPORT_JOIN = """JOIN validation_report r ON r.report_id=(
    SELECT report_id FROM validation_report WHERE source_id=s.source_id
    AND checked_at=s.validated_at AND status=s.validation_status AND checked_digest IS s.content_digest
    ORDER BY rowid DESC LIMIT 1
)"""


class ApplicationRecordFact(StrEnum):
    DEFINITION = "definition"
    INSTALLATION = "installation"


@dataclass(frozen=True, slots=True)
class InstallationProjectionRecord:
    application_id: str
    installed_release_digest: str
    revision: int
    status: str
    record_digest: str
    payload: dict[str, Any] | None
    source_bytes_digest: str | None = None

    @classmethod
    def from_installation(
        cls, value: ApplicationInstallation, source_bytes_digest: str | None = None,
    ) -> "InstallationProjectionRecord":
        payload = value.to_dict()
        return cls(value.application_id, value.installed_release_digest, value.revision, value.status,
                   canonical_payload_digest(payload), payload if value.status != "removed" else None, source_bytes_digest)

    @property
    def source_witness(self) -> str:
        return canonical_payload_digest({
            "validator": f"{APPLICATION_INSTALLATION_SCHEMA}/1", "source_bytes_digest": self.source_bytes_digest,
            "application_id": self.application_id, "release_digest": self.installed_release_digest,
            "revision": self.revision, "status": self.status, "record_digest": self.record_digest,
        })


@dataclass(frozen=True, slots=True)
class NativeSourceValidation:
    fact: str
    resource_ref: str
    path: Path
    validator_version: str
    extra_binding_digests: tuple[str, ...] = ()

    @property
    def source_kind(self) -> str:
        return f"application_store_{self.fact}_record"

    @property
    def source_id(self) -> str:
        token = canonical_payload_digest({"kind": self.source_kind, "ref": self.resource_ref})
        return "source." + token.split(":", 1)[1]

    def read(self, con: sqlite3.Connection) -> dict[str, Any] | None:
        row = con.execute(
            f"""SELECT s.payload_json, r.status, r.checked_digest, r.validator_version, r.last_known_good_digest
                FROM projection_source s {CURRENT_VALIDATION_REPORT_JOIN}
                WHERE s.source_id=? AND s.source_kind=?""",
            (self.source_id, self.source_kind),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            payload = None
        retained = payload.get("last_known_good_binding") if isinstance(payload, dict) else None
        keys = ("source_bytes_digest", "source_record_digest", *self.extra_binding_digests)
        binding = None
        if (isinstance(retained, dict) and retained.get("source_bytes_digest") == row["last_known_good_digest"]
                and all(_DIGEST.fullmatch(str(retained.get(key) or "")) for key in keys)):
            binding = {key: retained[key] for key in keys}
            if type(retained.get("revision")) is int and retained["revision"] > 0:
                binding["revision"] = retained["revision"]
        return {"validation_status": row["status"], "checked_digest": row["checked_digest"],
                "validator_version": row["validator_version"], "binding": binding}

    def record(
        self, registry: ApplicationRegistryProjection, con: sqlite3.Connection, *, status: str,
        checked_digest: str | None = None, binding: Mapping[str, Any] | None = None,
    ) -> bool:
        previous = self.read(con)
        if binding is not None:
            binding = {"source_bytes_digest": checked_digest, **binding}
        elif previous is not None and status != "removed":
            binding = previous["binding"]
        if previous == {"validation_status": status, "checked_digest": checked_digest,
                        "validator_version": self.validator_version, "binding": binding}:
            return False
        observed_at = utc_now()
        registry._upsert_source(con, {
            "schema": "adaos.application.registry_projection_source.v1", "source_id": self.source_id,
            "source_kind": self.source_kind, "source_ref": self.resource_ref, "source_path": str(self.path),
            "content_digest": checked_digest, "parse_status": "parsed" if status == "valid" else status,
            "validation_status": status, "observed_at": observed_at, "validated_at": observed_at,
            "last_known_good_binding": binding,
        })
        registry._insert_validation_report(con, registry._validation_report(
            source_id=self.source_id, validator_version=self.validator_version, status=status,
            checked_digest=checked_digest, checked_at=observed_at,
            errors=(f"application_{self.fact}_source_invalid",) if status == "invalid" else (),
            last_known_good_digest=binding["source_bytes_digest"] if binding else None,
            exact_source_observation=checked_digest is not None,
        ))
        return True

    def view(self, record: dict[str, Any] | None, current_bytes_digest: str | None) -> dict[str, Any]:
        if record is None:
            return {"status": "unavailable", "reason": f"{self.fact}_validation_report_unavailable"}
        binding = record.pop("binding")
        current = (binding is not None and record["validation_status"] == "valid"
                   and record["validator_version"] == self.validator_version and current_bytes_digest is not None
                   and record["checked_digest"] == current_bytes_digest == binding["source_bytes_digest"])
        if binding:
            record["last_known_good_binding"] = {"status": "current" if current else "stale", **binding}
        return {"status": "current" if current else "stale", **record}
