"""Join a completed Builder result to the exact runnable Trial awaiting its owner."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore


def record_review_source(state: dict, session: Mapping | None, ready: Mapping, tickets: list[str]) -> bool:
    if not session or not ready.get("ok") or ready.get("mode") != "immutable_candidate_trial_workspace":
        return False
    activation = ready.get("activation") or {}
    trial = ready.get("trial") or {}
    ref = activation.get("candidate_ref") or {}
    target = activation.get("target") or {}
    if (activation.get("audience") != "owner" or not trial.get("version") or not session.get("change_set_id")
            or not target.get("scenario_id") or not target.get("webspace_id")
            or not all(ref.get(key) and ref[key] == trial.get(field) for key, field in (
                ("candidate_id", "candidate_id"), ("package_digest", "candidate_digest"), ("release_digest", "release_digest")))):
        return False
    sources = state.setdefault("review_sources", {})
    previous = sources.get(ref["candidate_id"], {})
    if previous and (previous["candidate_ref"] != ref or previous["target"] != target):
        raise ValueError("Builder review identity changed for an existing Candidate")
    verdict = trial.get("decision") or previous.get("verdict")
    if not previous and (trial.get("status") != "trial" or activation.get("status") != "active" or verdict):
        return False
    summary = session.get("last_result_summary")
    if not isinstance(summary, Mapping):
        summary = {}
    changelog = ready.get("changelog") or {}
    changes = [str(line)[:450] for line in (changelog.get("changes") or [changelog.get("summary")]) if line]
    source = {
        "candidate_ref": dict(ref), "target": dict(target), "version": trial["version"],
        "change_set_id": previous.get("change_set_id") or session["change_set_id"], "verdict": verdict,
        "source_component": previous.get("source_component") or [session.get("object_type"), session.get("object_id")],
        "commit_hash": summary.get("commit_hash") or previous.get("commit_hash"),
        "changes": list(dict.fromkeys([*previous.get("changes", []), *changes]))[:12],
        "ticket_ids": list(dict.fromkeys([*previous.get("ticket_ids", []), *tickets]))[:50],
        "tests": summary.get("tests") or previous.get("tests"),
        "changed_path_count": summary.get("changed_path_count", previous.get("changed_path_count")),
        "started_at": previous.get("started_at") or trial.get("started_at"),
    }
    for field in ("review_intent", "review_receipt"):
        if field in previous:
            source[field] = previous[field]
    if previous == source:
        return False
    sources[ref["candidate_id"]] = source
    return True


def current_review(state_dir: Path, notice: Mapping, source: Mapping) -> dict[str, Any] | None:
    """Only the still-selected, active, owner-addressed package can be reviewed."""
    ref, target = source["candidate_ref"], source["target"]
    selection = notice.get("runtime_selection") or {}
    candidate = notice.get("candidate") or {}
    if (source.get("verdict") or notice.get("source_kind") != "builder_local_trial"
            or notice.get("review_state") != "pending" or notice.get("status") != "active"
            or candidate.get("id") != ref["candidate_id"] or candidate.get("digest") != ref["package_digest"]
            or candidate.get("release_digest") != ref["release_digest"]
            or (notice["component"]["type"], notice["component"]["id"]) != ("scenario", target["scenario_id"])
            or notice["webspace_id"] != target["webspace_id"] or selection.get("source") != "local_trial"
            or not selection.get("application_id")):
        return None
    app_id = selection["application_id"]
    store = ApplicationStore(state_dir)
    pipeline = state_dir / "artifact_pipeline"
    try:
        application = store.get_application(app_id)
        observed = store.get_runtime_selection(target["webspace_id"], app_id)
        release = store.get_release(app_id, ref["release_digest"])
        package = CandidateStore(pipeline / "candidates").load(ref["candidate_id"])
    except FileNotFoundError:
        return None
    active = TrialActivationStore(pipeline / "trial-activations").load(ref["candidate_id"]) or {}
    if (application.publisher_ref != "subnet:" + target["subnet_id"]
            or observed.source != "local_trial" or observed.release_digest != ref["release_digest"]
            or observed.runtime_root_ref != selection.get("runtime_root_ref")
            or release.accepted_candidate_id != ref["candidate_id"] or package.package_digest != ref["package_digest"]
            or package.release_digest != ref["release_digest"] or package.status in {"rejected", "stale", "promoted"}
            or active.get("audience") != "owner" or active.get("status") != "active"
            or active.get("target") != target or active.get("candidate_ref") != ref):
        return None
    expires = active.get("expires_at")
    if expires and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
        return None
    return {**source, "notice_id": notice["notice_id"], "title": notice["title"],
            "application_id": app_id, "expires_at": expires}
