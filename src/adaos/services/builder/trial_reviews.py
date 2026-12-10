"""Join a completed Builder result to the exact runnable Trial awaiting its owner."""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline.candidates import CandidateStore
from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
from .trial_presentation import review_component, review_notice_id, review_target, sealed_skill_modal


def record_review_source(state: dict, session: Mapping | None, ready: Mapping, tickets: list[str], *, state_dir: Path) -> bool:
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
    if previous and (previous["candidate_ref"] != ref or previous.get("activation_target", previous["target"]) != target):
        raise ValueError("Builder review identity changed for an existing Candidate")
    if previous.get("source_operation_id"):
        # A mutable Builder session cannot take ownership of an already addressed Project review.
        # A canonical workflow that originated the same operation can report
        # its exact verdict without replacing source custody or reviewer identity.
        verdict = trial.get("decision")
        if (previous.get("workflow_component") == [session.get("object_type"), session.get("object_id")]
                and previous.get("change_set_id") in {session.get("change_set_id"), session.get("canonical_change_id")}
                and verdict in {"accept_result", "accept", "revise", "rollback"}
                and not previous.get("verdict")):
            previous["verdict"] = verdict
            return True
        return False
    verdict = trial.get("decision") or previous.get("verdict")
    if not previous and (trial.get("status") != "trial" or activation.get("status") != "active" or verdict):
        return False
    presentation = previous.get("presentation")
    if not presentation and (activation.get("project_ref") or {}).get("kind") == "skill":
        presentation = sealed_skill_modal(state_dir, activation)
        if not presentation:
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
    if presentation:
        source["presentation"] = presentation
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
            or (notice["component"]["type"], notice["component"]["id"]) != review_component(source)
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
    if (active.get("project_ref") or {}).get("kind") == "skill" and not source.get("presentation"):
        return None
    if source.get("presentation"):
        entrypoints = getattr(application, "entrypoints", ())
        if sum(item.get("presentation_ref") == ":".join(review_component(source)) for item in entrypoints) != 1:
            return None
    if (not target.get("subnet_id") or application.publisher_ref != "subnet:" + target["subnet_id"]
            or observed.source != "local_trial" or observed.release_digest != ref["release_digest"]
            or observed.runtime_root_ref != selection.get("runtime_root_ref")
            or release.accepted_candidate_id != ref["candidate_id"] or package.package_digest != ref["package_digest"]
            or package.release_digest != ref["release_digest"] or package.status in {"rejected", "stale", "promoted"}
            or active.get("audience") != "owner" or active.get("status") != "active"
            or active.get("target") != source.get("activation_target", target) or active.get("candidate_ref") != ref):
        return None
    expires = active.get("expires_at")
    if expires and datetime.fromisoformat(expires.replace("Z", "+00:00")) <= datetime.now(timezone.utc):
        return None
    return {**source, "target": review_target(source), "notice_id": notice["notice_id"], "title": notice["title"],
            "application_id": app_id, "expires_at": expires}


def review_outcome(state_dir: Path, notice: Mapping, source: Mapping, *, subnet_id: str) -> dict | None:
    """Resolve the recorded decision and any currently reachable Stable for this exact review."""
    from adaos.sdk import navigation

    ref = source.get("candidate_ref") or {}
    target = review_target(source)
    candidate = notice.get("candidate") or {}
    component = notice.get("component") or {}
    app_id = (notice.get("runtime_selection") or {}).get("application_id")
    cid = ref.get("candidate_id")
    scenario = target.get("scenario_id")
    if (not cid or not app_id or not scenario or not target.get("zone") or not target.get("webspace_id") or not source.get("version")
            or not subnet_id or target.get("subnet_id") != subnet_id
            or notice.get("source_kind") != "builder_local_trial"
            or notice.get("notice_id") != review_notice_id(source)
            or (component.get("type"), component.get("id")) != review_component(source) or notice.get("webspace_id") != target["webspace_id"]
            or candidate.get("id") != cid or not ref.get("package_digest") or not ref.get("release_digest")
            or candidate.get("digest") != ref["package_digest"] or candidate.get("release_digest") != ref["release_digest"]):
        return None

    verdict = source.get("verdict")
    status = notice.get("review_state")
    if verdict in {"revise", "changes_requested"} or status == "changes_requested":
        outcome = "changes_requested"
    elif verdict in {"rollback", "rolled_back"} or status == "rolled_back":
        outcome = "rolled_back"
    elif status in {"publication_failed", "publication_unknown"}:
        outcome = status
    elif verdict == "accept_result" or status in {"accepted", "reviewed"}:
        outcome = "reviewed"
    elif status == "publishing" or verdict in {"accept", "accepted", "publishing"}:
        outcome = "publishing"
    elif notice.get("status") in {"superseded", "withdrawn"}:
        outcome = "superseded"
    else:
        return None
    store = ApplicationStore(state_dir)
    try:
        app = store.get_application(app_id)
    except FileNotFoundError:
        return None
    if app.publisher_ref != "subnet:" + subnet_id:
        return None
    try:
        release = store.get_verified_release_projection(app_id, ref["release_digest"])
    except FileNotFoundError:
        # The owner's signed-in review can outlive the locally retained release.
        receipt = source.get("review_receipt") or {}
        intent = source.get("review_intent") or {}
        if (
            receipt.get("status") != "reviewed" or receipt.get("ok") is not True
            or receipt.get("candidate_id") != cid or receipt.get("candidate_digest") != ref["package_digest"]
            or intent.get("candidate_id") != cid or intent.get("candidate_digest") != ref["package_digest"]
            or intent.get("notice_id") != notice["notice_id"] or intent.get("webspace_id") != target["webspace_id"]
        ):
            return None
        release = None
    if release and release["accepted_candidate_id"] != cid:
        return None
    result = {"state": outcome, "notice_id": notice["notice_id"], "application_id": app_id,
              "candidate_ref": {key: ref[key] for key in ("candidate_id", "package_digest", "release_digest")},
              "target": {key: target[key] for key in ("zone", "subnet_id", "webspace_id", "scenario_id")},
              "version": source["version"], "title": notice["title"]}
    if source.get("presentation"):
        result["presentation"] = dict(source["presentation"])
    if release and outcome in {"reviewed", "publishing", "publication_failed", "publication_unknown"}:
        try:
            selected = store.get_runtime_selection(target["webspace_id"], app_id)
            installed = store.get_installation(app_id)
        except FileNotFoundError:
            return result
        if (selected.source == "stable_installation" and installed.status == "active"
                and selected.release_digest == installed.installed_release_digest == ref["release_digest"]
                and release["version"] == source["version"]):
            result["state"] = "stable"
            result["stable_destination"] = navigation.webspace_destination(zone=target["zone"], subnet_id=subnet_id,
                webspace_id=target["webspace_id"], expected_scenario_id=scenario, space_kind="workspace",
                **({"trial_review_id": notice["notice_id"]} if source.get("presentation") else {}))
    return result
