"""Reconcile a finished whole-Project Trial with its publisher's addressed review."""
from __future__ import annotations

from adaos.services.artifact_pipeline.storage import mutation_lock
from .trial_presentation import review_component, review_notice_id, sealed_skill_modal
from .trial_reviews import current_review


def reconcile(service, state: dict, ctx) -> None:
    from adaos.sdk import navigation
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore
    from adaos.services.trial_permission_actions import owner_ref

    pending = {}
    scopes = set()
    for notice in state["notices"].values():
        candidate = (notice.get("candidate") or {}).get("id")
        selected = notice.get("runtime_selection") or {}
        if (candidate and candidate not in state.get("review_sources", {}) and notice.get("source_kind") == "builder_local_trial"
                and notice.get("review_state") == "pending" and notice.get("status") == "active"
                and selected.get("source") == "local_trial" and selected.get("application_id")):
            pending[candidate] = notice
            scopes.add((selected["application_id"], notice["webspace_id"]))
    if not pending:
        return
    scope = navigation.runtime_scope()
    if not scope.get("subnet_id") or not scope.get("zone"):
        return
    root = service.root.parent
    owner = getattr(ctx, "authority_context", None) or ctx
    coordinator = ApplicationDevelopmentCoordinator(root,
        require_addressed=bool(getattr(owner, "application_registry_profile_required", False)))
    try:
        observed = tuple(coordinator.source_trial_summaries(scopes, subnet_id=scope["subnet_id"]))
    except NavigationProjectionUnavailable:
        # Keep the outstanding exact reviews until their owner cut is ready.
        return
    for facts in observed:
        candidate = facts["candidate_ref"]["candidate_id"]
        notice = pending.get(candidate)
        if not notice:
            continue
        activation = TrialActivationStore(root / "artifact_pipeline/trial-activations").load(candidate) or {}
        target = facts["activation_target"]
        source = {**facts, "reviewer_ref": owner_ref(ctx),
                  "target": {**target, "zone": target.get("zone") or scope["zone"], "subnet_id": scope["subnet_id"]},
                  "changes": list(dict.fromkeys([*(notice.get("changes") or []), *facts.get("changes", [])]))[:12],
                  "ticket_ids": list(dict.fromkeys([*(notice.get("ticket_ids") or []), *facts.get("ticket_ids", [])]))[:50],
                  "tests": "passed", "changed_path_count": None, "verdict": None}
        if (activation.get("project_ref") or {}).get("kind") == "skill":
            source["presentation"] = sealed_skill_modal(root, activation)
        source["source_component"] = list(review_component(source))
        nid = review_notice_id(source)
        with mutation_lock(service.lock_path, timeout_s=30):
            latest = service._read()
            sources = latest.setdefault("review_sources", {})
            selected = latest["notices"].get(nid)
            if (candidate not in sources and selected and selected["version"] == facts["version"]
                    and (selected.get("runtime_selection") or {}).get("application_id") == facts["application_id"]
                    and current_review(root, selected, source)):
                sources[candidate] = source
                service._write(latest)
