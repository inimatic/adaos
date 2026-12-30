"""Local, exact reviews of immutable evidence claims."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Iterable

from adaos.domain.artifact_release import canonical_payload_digest
from adaos.domain.capability_binding_state import EvidenceAssessment
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock, read_atomic_json


_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
_SCHEMA = "adaos.evidence_review.v1"


class EvidenceReviewConflict(ValueError):
    """The expected current assessment changed or a claim was already revoked."""


class EvidenceReviewStore:
    def __init__(self, state_dir: Path) -> None:
        self.root = Path(state_dir) / "capability-binding-state" / "evidence-reviews"
        self.current_dir = self.root / "current"

    @staticmethod
    def _address(digest: str) -> str:
        if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
            raise ValueError("Invalid evidence digest address")
        return digest.removeprefix("sha256:") + ".json"

    def current_file_address(self, path: Path) -> str | None:
        if path.parent == self.current_dir and path.suffix == ".json" and re.fullmatch(r"[0-9a-f]{64}", path.stem):
            return "sha256:" + path.stem
        return None

    def _head(self, claim_digest: str) -> str | None:
        try:
            row = read_atomic_json(self.current_dir / self._address(claim_digest))
        except FileNotFoundError:
            return None
        if not isinstance(row, dict):
            raise ValueError("Evidence review head is malformed")
        review_digest = row.get("review_digest")
        self._address(review_digest)
        if row.get("claim_digest") != claim_digest:
            raise ValueError("Evidence review head addresses another claim")
        return review_digest

    def read_exact(self, review_digest: str) -> dict[str, Any]:
        record = read_atomic_json(self.root / "records" / self._address(review_digest))
        if not isinstance(record, dict):
            raise ValueError("Evidence review record is malformed")
        payload = {key: value for key, value in record.items() if key != "review_digest"}
        if (record.get("schema") != _SCHEMA or record.get("review_digest") != review_digest
                or canonical_payload_digest(payload) != review_digest):
            raise ValueError("Evidence review address differs from its record")
        EvidenceAssessment.from_mapping(record["assessment"])
        return record

    def _read_current(self, claim_digest: str, review_digest: str) -> dict[str, Any]:
        record = self.read_exact(review_digest)
        if record["assessment"]["claim_digest"] != claim_digest:
            raise ValueError("Evidence review belongs to another claim")
        return record

    def observe_current(self, claim_digests: Iterable[str]) -> dict[str, dict[str, Any]]:
        digests = sorted(set(claim_digests))
        if not digests:
            return {}
        try:
            self.current_dir.stat()
        except FileNotFoundError:
            return {}
        heads = {claim_digest: self._head(claim_digest) for claim_digest in digests}
        reviews = {
            claim_digest: self._read_current(claim_digest, review_digest)
            for claim_digest, review_digest in heads.items() if review_digest is not None
        }
        if heads != {claim_digest: self._head(claim_digest) for claim_digest in digests}:
            raise EvidenceReviewConflict("Current evidence reviews changed during observation")
        return reviews

    def has_nonadmissible_review(self, claims: Iterable[str]) -> bool:
        return any(
            record["assessment"]["status"] != "admissible"
            for record in self.observe_current(claims).values()
        )

    def record_review(
        self,
        assessment: EvidenceAssessment,
        *,
        source_assessment_digest: str,
        actor_ref: str,
        action: str,
        reason: str,
        expected_review_digest: str | None,
    ) -> dict[str, Any]:
        value = assessment.to_dict()
        claim_digest = value["claim_digest"]
        self._address(source_assessment_digest)
        if (action not in {"reassess", "revoke"} or (action == "revoke") != (value["status"] == "revoked")
                or not actor_ref or len(actor_ref) > 256 or len(reason) > 1024
                or (action == "revoke" and not reason.strip())):
            raise ValueError("Invalid evidence review decision")
        if expected_review_digest is not None:
            self._address(expected_review_digest)
        intent = {
            "source_assessment_digest": source_assessment_digest,
            "actor_ref": actor_ref, "action": action, "reason": reason,
        }
        with mutation_lock(self.root / ".writer.lock"):
            head = self._head(claim_digest)
            if head is not None:
                previous = self._read_current(claim_digest, head)
                matches_intent = all(previous[key] == expected for key, expected in intent.items())
                if matches_intent and previous["previous_review_digest"] == expected_review_digest:
                    return previous
                if previous["assessment"]["status"] == "revoked":
                    raise EvidenceReviewConflict("Evidence claim is already revoked")
            if head != expected_review_digest:
                raise EvidenceReviewConflict("Current evidence review differs from the expected revision")
            record = {"schema": _SCHEMA, **intent, "previous_review_digest": head, "assessment": value}
            digest = canonical_payload_digest(record)
            record["review_digest"] = digest
            atomic_write_json(self.root / "records" / self._address(digest), record)
            atomic_write_json(self.current_dir / self._address(claim_digest),
                              {"claim_digest": claim_digest, "review_digest": digest})
            return record
