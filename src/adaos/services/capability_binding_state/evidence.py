"""Derived evidence freshness and bounded external-dependency monitoring.

Evidence claims remain immutable historical facts.  This module compares a
claim with current observations and policy, producing a disposable assessment
that can be rebuilt without rewriting either packages or claims.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from adaos.domain.artifact_release import canonical_payload_digest, sha256_digest
from adaos.domain.capability_binding_state import (
    EvidenceAssessment,
    EvidenceClaim,
    ExternalDependencyObservation,
)
from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock, read_atomic_json


_SAFE_TOKEN = re.compile(r"[^A-Za-z0-9._-]+")
_PRESENTABLE_CLAIM_REF = re.compile(r"evidence-claim:[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9][A-Za-z0-9._-]*)*")


class EvidenceFreshnessError(ValueError):
    """The assessment context or external observation is invalid."""


def _utc(value: str, *, field: str) -> datetime:
    token = str(value or "").strip()
    try:
        parsed = datetime.fromisoformat(token.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EvidenceFreshnessError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise EvidenceFreshnessError(f"{field} must include a timezone")
    return parsed.astimezone(timezone.utc)


def _iso(value: datetime) -> str:
    if value.tzinfo is None:
        raise EvidenceFreshnessError("assessment time must include a timezone")
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _policy(value: Mapping[str, Any]) -> dict[str, Any]:
    result = dict(value)
    purpose = str(result.get("purpose") or "production").strip().lower()
    if purpose not in {"semantic", "simulation", "production"}:
        raise EvidenceFreshnessError("evidence policy purpose must be semantic, simulation, or production")
    result["purpose"] = purpose
    result["policy_ref"] = str(result.get("policy_ref") or f"evidence-policy:{purpose}").strip()
    for field in ("max_claim_age_seconds", "max_observation_age_seconds"):
        if result.get(field) is None:
            continue
        result[field] = int(result[field])
        if result[field] < 0:
            raise EvidenceFreshnessError(f"{field} cannot be negative")
    result["allow_stale"] = bool(result.get("allow_stale", purpose != "production"))
    result["trusted_issuers"] = sorted(
        {str(item).strip() for item in result.get("trusted_issuers") or [] if str(item).strip()}
    )
    result["trusted_dependency_domains"] = sorted(
        {
            str(item).strip()
            for item in result.get("trusted_dependency_domains") or []
            if str(item).strip()
        }
    )
    return result


@dataclass(frozen=True, slots=True)
class EvidenceAssessmentResult:
    assessment: EvidenceAssessment
    explanation: Mapping[str, Any]

    @property
    def status(self) -> str:
        return str(self.assessment.to_dict()["status"])

    @property
    def admissible_for_use(self) -> bool:
        return bool(self.explanation["admissible_for_use"])


class EvidenceAssessmentService:
    """Rebuild current trust from immutable claims and observations."""

    def __init__(self, *, now: Callable[[], datetime] | None = None) -> None:
        self._now = now or (lambda: datetime.now(timezone.utc))

    def assess(
        self,
        claim: EvidenceClaim,
        *,
        policy: Mapping[str, Any],
        environment_profile_digest: str,
        subject_digests: Mapping[str, str],
        dependency_observations: Mapping[str, ExternalDependencyObservation],
        revoked_claim_digests: Iterable[str] = (),
        superseding_claims: Iterable[EvidenceClaim] = (),
        source_policy_digest: str | None = None,
    ) -> EvidenceAssessmentResult:
        value = claim.to_dict()
        normalized_policy = _policy(policy)
        policy_digest = canonical_payload_digest(normalized_policy)
        evaluated = self._now().astimezone(timezone.utc)
        reasons: list[str] = []
        status = "admissible"

        revoked = {str(item) for item in revoked_claim_digests}
        if claim.digest in revoked:
            status = "revoked"
            reasons.append("claim explicitly revoked")
        elif value["result"] == "incompatible":
            status = "incompatible"
            reasons.append("verification result is incompatible")
        else:
            issuer = str(value["provenance"]["issuer"])
            trusted_issuers = set(normalized_policy["trusted_issuers"])
            if trusted_issuers and issuer not in trusted_issuers:
                status = "incompatible"
                reasons.append(f"issuer is outside the trusted set: {issuer}")

        if status == "admissible" and self._is_superseded(claim, tuple(superseding_claims)):
            status = "superseded"
            reasons.append("a newer claim covers the same subjects and environment")

        stale_reasons: list[str] = []
        invalidated_by = set(value["freshness"]["invalidated_by"])
        if status == "admissible":
            issued = _utc(value["issued_at"], field="claim.issued_at")
            claim_age = max(0.0, (evaluated - issued).total_seconds())
            declared_age = int(value["freshness"]["max_age_seconds"])
            policy_age = normalized_policy.get("max_claim_age_seconds")
            maximum_age = min(declared_age, int(policy_age)) if policy_age is not None else declared_age
            if claim_age > maximum_age:
                stale_reasons.append(
                    f"claim age {int(claim_age)}s exceeds maximum {maximum_age}s"
                )

            current_environment = str(environment_profile_digest or "").strip()
            if value["environment"]["profile_digest"] != current_environment:
                if "environment_change" in invalidated_by:
                    stale_reasons.append("environment profile digest changed")
                else:
                    status = "incompatible"
                    reasons.append("claim environment does not match the requested environment")

            changed_subjects = [
                str(item["ref"])
                for item in value["subjects"]
                if subject_digests.get(str(item["ref"])) not in {None, str(item["digest"])}
            ]
            if changed_subjects:
                status = "superseded"
                reasons.append("subject digest changed: " + ", ".join(sorted(changed_subjects)))

            if (
                status == "admissible"
                and source_policy_digest
                and source_policy_digest != policy_digest
                and "policy_change" in invalidated_by
            ):
                stale_reasons.append("assessment policy changed")

            if status == "admissible":
                stale_reasons.extend(
                    self._dependency_reasons(
                        value["dependencies"],
                        observations=dependency_observations,
                        evaluated_at=evaluated,
                        policy=normalized_policy,
                        invalidated_by=invalidated_by,
                    )
                )

        if status == "admissible" and stale_reasons:
            status = "stale"
            reasons.extend(stale_reasons)

        admissible_for_use = status == "admissible" or (
            status == "stale" and bool(normalized_policy["allow_stale"])
        )
        short = claim.digest.removeprefix("sha256:")[:16]
        policy_short = policy_digest.removeprefix("sha256:")[:16]
        assessment = EvidenceAssessment.create(
            assessment_ref=f"evidence-assessment:{short}/{policy_short}",
            claim_ref=claim.claim_ref,
            claim_digest=claim.digest,
            evaluated_at=_iso(evaluated),
            policy_digest=policy_digest,
            status=status,
            reasons=tuple(dict.fromkeys(reasons)),
        )
        explanation = {
            "schema": "adaos.evidence.explanation.v1",
            "claim_ref": claim.claim_ref,
            "claim_digest": claim.digest,
            "status": status,
            "purpose": normalized_policy["purpose"],
            "admissible_for_use": admissible_for_use,
            "historically_verified": value["result"] == "verified",
            "requires_reverification": status == "stale",
            "message": self._message(status, reasons, purpose=normalized_policy["purpose"]),
            "reasons": list(dict.fromkeys(reasons)),
            "policy_digest": policy_digest,
        }
        return EvidenceAssessmentResult(assessment=assessment, explanation=explanation)

    @staticmethod
    def _is_superseded(claim: EvidenceClaim, candidates: Sequence[EvidenceClaim]) -> bool:
        value = claim.to_dict()
        subject_refs = {str(item["ref"]) for item in value["subjects"]}
        issued = _utc(value["issued_at"], field="claim.issued_at")
        for candidate in candidates:
            if candidate.digest == claim.digest:
                continue
            other = candidate.to_dict()
            if other["claim_kind"] != value["claim_kind"]:
                continue
            if other["environment"] != value["environment"]:
                continue
            if {str(item["ref"]) for item in other["subjects"]} != subject_refs:
                continue
            if _utc(other["issued_at"], field="claim.issued_at") > issued:
                return True
        return False

    @staticmethod
    def _dependency_reasons(
        dependencies: Sequence[Mapping[str, Any]],
        *,
        observations: Mapping[str, ExternalDependencyObservation],
        evaluated_at: datetime,
        policy: Mapping[str, Any],
        invalidated_by: set[str],
    ) -> list[str]:
        if "dependency_change" not in invalidated_by:
            return []
        reasons: list[str] = []
        trusted_domains = set(policy["trusted_dependency_domains"])
        maximum_age = policy.get("max_observation_age_seconds")
        for dependency in dependencies:
            dependency_ref = str(dependency["ref"])
            observation = observations.get(dependency_ref)
            if observation is None:
                reasons.append(f"current dependency observation is missing: {dependency_ref}")
                continue
            current = observation.to_dict()
            if trusted_domains and current["trust_domain"] not in trusted_domains:
                reasons.append(
                    f"dependency observation has untrusted domain: {dependency_ref}"
                )
                continue
            if maximum_age is not None:
                observed_at = _utc(current["observed_at"], field="observation.observed_at")
                age = max(0.0, (evaluated_at - observed_at).total_seconds())
                if age > int(maximum_age):
                    reasons.append(
                        f"dependency observation is stale: {dependency_ref} ({int(age)}s)"
                    )
                    continue
            expected_version = dependency.get("observed_version")
            if expected_version is not None and current.get("observed_version") != expected_version:
                reasons.append(f"dependency version changed: {dependency_ref}")
            expected_fingerprint = dependency.get("fingerprint")
            if expected_fingerprint is not None and current.get("fingerprint") != expected_fingerprint:
                reasons.append(f"dependency fingerprint changed: {dependency_ref}")
        return reasons

    @staticmethod
    def _message(status: str, reasons: Sequence[str], *, purpose: str) -> str:
        detail = "; ".join(reasons)
        if status == "admissible":
            return f"Evidence is current and admissible for {purpose}."
        if status == "stale":
            return (
                "Evidence was historically verified but is stale"
                + (f": {detail}." if detail else ".")
            )
        if status == "incompatible":
            return "Current verification is incompatible" + (f": {detail}." if detail else ".")
        if status == "superseded":
            return "Evidence is historical and superseded" + (f": {detail}." if detail else ".")
        return "Evidence has been revoked" + (f": {detail}." if detail else ".")


def explain_evidence_assessment(
    claim: EvidenceClaim,
    assessment: EvidenceAssessment,
    *,
    purpose: str = "production",
) -> dict[str, Any]:
    """Project an immutable claim/assessment pair for operator and Builder UI."""

    claim_value = claim.to_dict()
    assessment_value = assessment.to_dict()
    if assessment_value["claim_ref"] != claim.claim_ref:
        raise EvidenceFreshnessError("evidence assessment references another claim")
    if assessment_value["claim_digest"] != claim.digest:
        raise EvidenceFreshnessError("evidence assessment pins another claim digest")
    status = str(assessment_value["status"])
    # Native assessments retain diagnostic prose from their providers. The
    # operator projection renders the declared status with a fixed message.
    historically_verified = claim_value["result"] == "verified"
    newly_proven_incompatible = (
        status == "incompatible" and claim_value["result"] == "incompatible"
    )
    if status == "stale" and historically_verified:
        message = "Evidence was historically verified but is stale; reverify before production use."
    elif newly_proven_incompatible:
        message = "A new verification proved this binding incompatible."
    elif status == "incompatible" and historically_verified:
        message = "Historical verification is currently inadmissible under the active trust policy."
    else:
        message = EvidenceAssessmentService._message(status, (), purpose=purpose)
    evaluated_at = assessment_value["evaluated_at"]
    try:
        _utc(evaluated_at, field="assessment.evaluated_at")
    except EvidenceFreshnessError:
        evaluated_at = None
    return {
        "schema": "adaos.evidence.explanation.v1",
        "claim_ref": claim.claim_ref if _PRESENTABLE_CLAIM_REF.fullmatch(claim.claim_ref) else None,
        "claim_digest": claim.digest,
        "claim_kind": claim_value["claim_kind"],
        "status": status,
        "purpose": str(purpose),
        "historically_verified": historically_verified,
        "newly_proven_incompatible": newly_proven_incompatible,
        "requires_reverification": status == "stale",
        "admissible_for_use": status == "admissible",
        "message": message,
        "reasons": [],
        "evaluated_at": evaluated_at,
    }


class ExternalChangeMonitorStore:
    """Content-addressed store for immutable external observations."""

    def __init__(
        self,
        root: Path,
        *,
        event_sink: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        self.root = Path(root)
        self.observations_dir = self.root / "observations"
        self.current_dir = self.root / "current"
        self._profile_path = self.current_dir / "profile.json"
        self._writer_lock = self.root / ".writer.lock"
        self.event_sink = event_sink

    @classmethod
    def for_node(
        cls, state_dir: Path, *, event_sink: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> "ExternalChangeMonitorStore":
        return cls(Path(state_dir) / "capability-binding-state" / "external-dependencies", event_sink=event_sink)

    def get_exact(self, observation_digest: str) -> ExternalDependencyObservation:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", observation_digest):
            raise EvidenceFreshnessError("invalid external observation digest")
        path = self.observations_dir / f"{observation_digest.removeprefix('sha256:')}.json"
        value = ExternalDependencyObservation.from_mapping(read_atomic_json(path))
        if value.digest != observation_digest:
            raise EvidenceFreshnessError("external observation address does not match the record")
        return value

    def observe(
        self,
        *,
        dependency_ref: str,
        observed_at: str,
        trust_domain: str,
        source: Mapping[str, Any],
        provenance: Mapping[str, Any],
        observed_version: str | None = None,
        fingerprint: str | None = None,
    ) -> ExternalDependencyObservation:
        seed = {
            "dependency_ref": str(dependency_ref).strip(),
            "observed_at": observed_at,
            "trust_domain": str(trust_domain).strip(),
            "source": dict(source),
            "provenance": dict(provenance),
            "observed_version": observed_version,
            "fingerprint": fingerprint,
        }
        token = canonical_payload_digest(seed).removeprefix("sha256:")[:24]
        observation = ExternalDependencyObservation.create(
            observation_ref=f"external-observation:{token}",
            dependency_ref=dependency_ref,
            observed_at=observed_at,
            trust_domain=trust_domain,
            source=source,
            provenance=provenance,
            observed_version=observed_version,
            fingerprint=fingerprint,
        )
        self._order(observation)
        with mutation_lock(self._writer_lock):
            self._prepare_current_locked()
            self._write_once(observation)
            self._publish_current(observation)
        if self.event_sink is not None:
            self.event_sink(
                {
                    "type": "cbs.external_dependency.observed",
                    "dependency_ref": observation.dependency_ref,
                    "observation_digest": observation.digest,
                    "observed_at": observation.to_dict()["observed_at"],
                }
            )
        return observation

    def history(self, dependency_ref: str) -> tuple[ExternalDependencyObservation, ...]:
        if not self.observations_dir.exists():
            return ()
        result: list[ExternalDependencyObservation] = []
        for path in self.observations_dir.glob("*.json"):
            try:
                item = ExternalDependencyObservation.from_mapping(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            if item.dependency_ref == dependency_ref:
                result.append(item)
        return tuple(
            sorted(
                result,
                key=lambda item: (item.to_dict()["observed_at"], item.digest),
            )
        )

    def latest(self, dependency_ref: str) -> ExternalDependencyObservation | None:
        items = self.history(dependency_ref)
        return items[-1] if items else None

    def latest_map(self) -> dict[str, ExternalDependencyObservation]:
        latest: dict[str, ExternalDependencyObservation] = {}
        if not self.observations_dir.exists():
            return latest
        for path in self.observations_dir.glob("*.json"):
            try:
                item = ExternalDependencyObservation.from_mapping(
                    json.loads(path.read_text(encoding="utf-8"))
                )
            except (OSError, json.JSONDecodeError, ValueError):
                continue
            current = latest.get(item.dependency_ref)
            if current is None or (
                item.to_dict()["observed_at"], item.digest
            ) > (current.to_dict()["observed_at"], current.digest):
                latest[item.dependency_ref] = item
        return latest

    @staticmethod
    def _address(reference: str) -> str:
        return sha256_digest(reference.encode("utf-8"))

    @staticmethod
    def _order(observation: ExternalDependencyObservation) -> tuple[datetime, str]:
        return _utc(observation.to_dict()["observed_at"], field="observation.observed_at"), observation.digest

    def current_file_address(self, path: Path) -> str | None:
        if path.parent == self.current_dir and re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
            return "sha256:" + path.stem
        return None

    def history_file_address(self, path: Path) -> str | None:
        if path.parent == self.observations_dir and re.fullmatch(r"[0-9a-f]{64}\.json", path.name):
            return "sha256:" + path.stem
        return None

    def project_retained_observations(self, digests: Iterable[str]) -> None:
        """Repair the current head from exact facts written by an older local producer."""
        with mutation_lock(self._writer_lock):
            self._prepare_current_locked()
            for digest in digests:
                try:
                    observation = self.get_exact(digest)
                    self._order(observation)
                except (OSError, ValueError):
                    continue
                self._publish_current(observation)

    def _current_path(self, address: str) -> Path:
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", address):
            raise EvidenceFreshnessError("invalid external dependency address")
        return self.current_dir / f"{address.removeprefix('sha256:')}.json"

    def _current_digest(self, address: str) -> str | None:
        try:
            value = read_atomic_json(self._current_path(address))
        except FileNotFoundError:
            return None
        digest = value.get("observation_digest") if isinstance(value, Mapping) else None
        if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise EvidenceFreshnessError("invalid current external observation")
        return digest

    def _current_record(self, address: str, digest: str) -> ExternalDependencyObservation:
        record = self.get_exact(digest)
        if self._address(record.dependency_ref) != address:
            raise EvidenceFreshnessError("current external observation names another dependency")
        return record

    def observe_current(self, references: Iterable[str]) -> dict[str, ExternalDependencyObservation]:
        """Read exact committed observations without enumerating history."""
        addresses = {ref: self._address(ref) for ref in references}
        if not addresses:
            return {}
        if not self._profile_path.is_file() and self.observations_dir.is_dir():
            raise EvidenceFreshnessError("current external observations are preparing")
        before = {ref: self._current_digest(key) for ref, key in addresses.items()}
        records = {ref: self._current_record(addresses[ref], digest) for ref, digest in before.items() if digest is not None}
        if before != {ref: self._current_digest(key) for ref, key in addresses.items()}:
            raise EvidenceFreshnessError("current external observations changed during the read")
        return records

    def observe_current_reference(self, address: str) -> str | None:
        """Validate the precise observation that caused an owner notification."""
        digest = self._current_digest(address)
        if digest is None:
            return None
        record = self._current_record(address, digest)
        return record.dependency_ref if digest == self._current_digest(address) else None

    def prepare_current(self) -> None:
        """Prepare the addressed heads of legacy observations before ordinary reads."""
        if self._profile_path.is_file():
            return
        with mutation_lock(self._writer_lock):
            self._prepare_current_locked()

    def _prepare_current_locked(self) -> None:
        if self._profile_path.is_file():
            return
        latest: dict[str, ExternalDependencyObservation] = {}
        for path in self.observations_dir.glob("*.json"):
            try:
                record = self.get_exact("sha256:" + path.stem)
                order = self._order(record)
                current = latest.get(record.dependency_ref)
                if current is None or order > self._order(current):
                    latest[record.dependency_ref] = record
            except (OSError, ValueError):
                continue
        for record in latest.values():
            self._publish_current(record)
        atomic_write_json(self._profile_path, {"schema": "adaos.external_observation.current.v1"})

    def _publish_current(self, observation: ExternalDependencyObservation) -> None:
        address = self._address(observation.dependency_ref)
        digest = self._current_digest(address)
        if digest is not None and self._order(self._current_record(address, digest)) >= self._order(observation):
            return
        atomic_write_json(self._current_path(address), {"observation_digest": observation.digest})

    def _write_once(self, observation: ExternalDependencyObservation) -> None:
        path = self.observations_dir / f"{observation.digest.removeprefix('sha256:')}.json"
        if path.exists():
            if self.get_exact(observation.digest) != observation:
                raise EvidenceFreshnessError("external observation digest collision")
            return
        atomic_write_json(path, observation.to_dict())


def build_reverification_claim(
    previous: EvidenceClaim,
    *,
    observation: ExternalDependencyObservation,
    issued_at: str,
    result: str,
    suite_digest: str,
    evidence_digest: str,
    provenance: Mapping[str, Any],
) -> EvidenceClaim:
    """Emit a new claim; never mutate the historically verified source claim."""

    value = previous.to_dict()
    observed = observation.to_dict()
    dependencies: list[dict[str, Any]] = []
    replaced = False
    for dependency in value["dependencies"]:
        item = dict(dependency)
        if item["ref"] == observed["dependency_ref"]:
            item = {"ref": observed["dependency_ref"]}
            if observed.get("observed_version"):
                item["observed_version"] = observed["observed_version"]
            if observed.get("fingerprint"):
                item["fingerprint"] = observed["fingerprint"]
            replaced = True
        dependencies.append(item)
    if not replaced:
        raise EvidenceFreshnessError("observation does not match a dependency in the source claim")
    seed = canonical_payload_digest(
        {
            "previous_claim_digest": previous.digest,
            "observation_digest": observation.digest,
            "issued_at": issued_at,
            "result": result,
            "evidence_digest": evidence_digest,
        }
    ).removeprefix("sha256:")[:24]
    return EvidenceClaim.create(
        claim_ref=f"evidence-claim:reverify/{seed}",
        claim_kind=value["claim_kind"],
        subjects=value["subjects"],
        environment=value["environment"],
        dependencies=dependencies,
        suite_digest=suite_digest,
        evidence_digest=evidence_digest,
        provenance=provenance,
        issued_at=issued_at,
        freshness=value["freshness"],
        result=result,
        redaction=value["redaction"],
        portability_scope=value["portability_scope"],
    )


def dependency_evidence_impact(
    dependency_ref: str,
    *,
    claims: Iterable[EvidenceClaim],
    resolutions: Iterable[Mapping[str, Any]] = (),
    plans: Iterable[Mapping[str, Any]] = (),
    applications: Iterable[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Return a rebuildable dependency-to-installation impact projection."""

    affected_claims = [
        item
        for item in claims
        if any(
            str(dependency.get("ref")) == dependency_ref
            for dependency in item.to_dict()["dependencies"]
        )
    ]
    claim_digests = {item.digest for item in affected_claims}
    affected_resolutions = [
        dict(item)
        for item in resolutions
        if any(
            str(evidence.get("claim_digest")) in claim_digests
            for evidence in item.get("evidence") or []
        )
    ]
    resolution_digests = {
        str(item.get("resolution_digest") or item.get("application_resolution_digest") or "")
        for item in affected_resolutions
    }
    affected_plans = [
        dict(item)
        for item in plans
        if str(item.get("application_resolution_digest") or "") in resolution_digests
        or any(str(entry.get("claim_digest")) in claim_digests for entry in item.get("evidence") or [])
    ]
    affected_applications = [
        dict(item)
        for item in applications
        if str(item.get("application_resolution_digest") or item.get("resolution_digest") or "")
        in resolution_digests
    ]
    return {
        "schema": "adaos.evidence.dependency_impact.v1",
        "dependency_ref": dependency_ref,
        "claims": [
            {
                "claim_ref": item.claim_ref,
                "claim_digest": item.digest,
                "subjects": item.to_dict()["subjects"],
            }
            for item in affected_claims
        ],
        "resolutions": affected_resolutions,
        "plans": affected_plans,
        "applications": affected_applications,
        "rebuildable": True,
    }


__all__ = [
    "EvidenceAssessmentResult",
    "EvidenceAssessmentService",
    "EvidenceFreshnessError",
    "ExternalChangeMonitorStore",
    "build_reverification_claim",
    "dependency_evidence_impact",
]
