"""Application-facing relationships over Core release and runtime facts.

No lifecycle writes or authoring-workflow evidence participate in this projection.
Private/Public describe release availability; they do not replace access policy.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from packaging.version import InvalidVersion, Version
from adaos.domain.application import allows_public_application_release
from adaos.domain.artifact_release import canonical_payload_digest
from adaos.services.application_operation_projection import DASHBOARD_OPERATION_KINDS
from .release_contract import installation_plan_kind
from .release_links import share_candidate
from .transition_observation import (
    install_access_review_reason, operation_task, operation_task_action_fields, runtime_transition_task,
)


def _release(value: Any) -> dict:
    return dict(value) if isinstance(value, Mapping) else {}


def _newer_version(candidate, current):
    try:
        return Version(str(candidate)) > Version(str(current))
    except InvalidVersion:
        return False


def _runtime_issues(components):
    return [{"component_ref": item.get("component_ref"), "status": item.get("status"),
             "reasons": item.get("reasons") or [],
             "expected_version": (item.get("expected") or {}).get("version"),
             "observed_version": (item.get("observed") or {}).get("version")}
            for item in components if item.get("status") != "aligned"]


def project_application_dashboard(model: Mapping[str, Any], *, local_subnet_ref: str,
                                  public_stable: Mapping[str, Any] | None = None,
                                  public_channels: Mapping[str, Any] | None = None) -> dict:
    application = model.get("application") or {}
    lifecycle = model.get("lifecycle") or {}
    runtime = lifecycle.get("runtime") or {}
    revisions = model.get("runtime_revisions") or {}
    operation_observation = lifecycle.get("operation_observation") or {}
    operations_preparing = (operation_observation.get("status"), operation_observation.get("reason")) == (
        "preparing", "operation_profile_unprepared",
    )
    if operations_preparing and not runtime:
        # The independent current edition observation still identifies the
        # selected release while its operation index is preparing.
        edition = revisions.get("selected_edition") or {}
        digest = edition.get("release_digest")
        if digest and edition.get("application_id") == application.get("application_id"):
            observed = next((row for row in (revisions.get("stable"), *(revisions.get("beta") or ()))
                             if row and row.get("release_digest") == digest), {})
            runtime = {"release_digest": digest, "source": edition.get("source"), "version": observed.get("version")}
    local = model.get("local_development") or {}
    channels = model.get("channels") or {}
    publisher = bool(local_subnet_ref and application.get("publisher_ref") == local_subnet_ref)
    can_publish = allows_public_application_release(application.get("application_id"), application.get("legacy_project_id"))
    selected = runtime.get("release_digest")
    stable_digest = (lifecycle.get("installation") or {}).get("stable_release_digest") or channels.get("stable")
    prerelease_digest = channels.get("prerelease")
    releases = [_release(model.get(key)) for key in (
        "active_release", "installed_release", "marketplace_release", "local_beta_release", "prerelease_release")]
    retained = list(lifecycle.get("retained_betas") or [])
    releases.extend(_release(row) for row in retained)
    releases.extend(_release(row) for row in model.get("local_beta_releases") or [])
    operation = lifecycle.get("operation") or {}
    transition = lifecycle.get("transition") or {}
    operation_pending = operation.get("status") in {"applying", "unknown", "reconciling"}
    busy = bool(transition or operation_pending or operations_preparing)
    busy_reason = "ApplicationRegistryPreparing" if operations_preparing else "RuntimeOperationPending"

    def action(eligible, *, reason="ExactReviewedOperationRequired", capability="applications.plan", tool=None, arguments=None):
        return {"eligible": bool(eligible and not busy), "reason": busy_reason if busy else reason,
                "required_capability": capability, "requires_authorization": True,
                "requires_review": capability != "applications.read", "tool_id": tool,
                "arguments": arguments or {}}

    def select(position, digest, candidate_id=None, eligible=True):
        arguments = {"action": "select_runtime", "target_position_id": position, "release_digest": digest}
        if candidate_id:
            arguments["candidate_id"] = candidate_id
        return action(eligible, tool="applications.lifecycle.plan", arguments=arguments)

    def find(digest):
        return next((r for r in releases if digest and r.get("release_digest") == digest), {})

    positions = []

    def append(identity, scope, stage, release, *, available_at=None, source=None):
        digest = release.get("release_digest")
        version = release.get("version") or (release.get("project_release") or {}).get("version")
        if not version:
            return None
        active = bool(digest and digest == selected and stage != "alpha")
        row = {"id": identity, "scope": scope, "stage": stage, "version": version,
               "release_digest": digest, "source": source, "active": active,
               "available_at": available_at, "updated_at": None,
               "availability": "ready", "hidden_on_desktop": False, "actions": {}}
        positions.append(row)
        return row

    alpha = revisions.get("alpha")
    if publisher and isinstance(alpha, Mapping):
        row = append("private_alpha", "private", "alpha", alpha, source="development")
        if row is not None:
            row["updated_at"] = alpha.get("updated_at")
            row["active"] = False
            row["availability"] = "development" if alpha.get("status") == "mutable_source" else "unavailable"
            row["actions"] = {name: action(alpha.get("status") == "mutable_source", capability="applications.develop")
                              for name in ("preview", "builder", "dev_tickets")}
            for navigation in row["actions"].values():
                navigation.update(requires_review=False, mode="navigate")

    # The selected Candidate is owned by Core. Historical Builder delivery
    # records may describe another Candidate and must not manufacture this row.
    candidate = lifecycle.get("candidate") or {}
    selected_beta = (runtime.get("source") == "local_trial"
                     or runtime.get("admission_kind") == "installed_prerelease") and selected != stable_digest
    baseline_version = (lifecycle.get('installation') or {}).get('stable_version') or find(stable_digest).get('version')
    # The reviewed Beta remains the source of the acceptance while its local
    # runtime and distribution channel can be at different cutover stages.
    accepting_beta = operation.get("release_digest") if (
        operation_pending and operation.get("action") == "promote_stable" and operation.get("candidate_id")) else None
    selected_private_beta = selected_beta and (not accepting_beta or (
        runtime.get("source") == "local_trial" and selected == accepting_beta))
    beta_digest = accepting_beta or (selected if selected_beta else None)
    beta_fact = next((row for row in retained if row.get("release_digest") == beta_digest), {}) if beta_digest else next(
        (row for row in retained if not baseline_version or _newer_version(row.get('version'), baseline_version)), {})
    if publisher and (selected_beta or beta_fact or accepting_beta):
        beta = find(beta_digest) if beta_digest else beta_fact
        if accepting_beta and not beta:
            beta = {"release_digest": accepting_beta, "version": operation.get("target_version")}
        row = append("private_beta", "private", "beta", beta, source="local_trial",
                     available_at=beta_fact.get("available_at") or candidate.get("created_at") or beta.get("created_at"))
        if row is not None:
            row["candidate_id"] = (operation["candidate_id"] if accepting_beta else
                                   candidate.get("candidate_id") if selected_private_beta else beta_fact.get("candidate_id"))
            row["expires_at"] = runtime.get("expires_at") if selected_private_beta else None
            row["admission_kind"] = runtime.get("admission_kind") if selected_private_beta else "installed_local_beta"
            row["availability"] = ("ready" if runtime.get("admission") in {None, "admitted", "expiring"}
                                   else "expired" if runtime.get("admission") == "expired" else "unavailable") if selected_private_beta else beta_fact.get("availability", "unavailable")
            if selected_private_beta:
                row["actions"] = {name: dict((lifecycle.get("actions") or {}).get(command) or {"eligible": False})
                                  for name, command in (("open", "open"), ("finalize", "promote_stable"),
                                                       ("remove_beta", "deactivate_beta"))}
                for name in ("renew_beta", "restore_stable"):
                    row["actions"][name] = dict((lifecycle.get("actions") or {}).get(name) or {"eligible": False})
                row["actions"]["finalize"].update(tool_id="applications.lifecycle.finalize", requires_review=True,
                    arguments={"application_id": application["application_id"], "candidate_id": row["candidate_id"],
                        "release_digest": row["release_digest"], "expected_revision": lifecycle.get("revision")})
                for name, command in (("remove_beta", "deactivate_beta"),
                                      ("renew_beta", "renew_beta"), ("restore_stable", "restore_stable")):
                    row["actions"][name].update(tool_id="applications.lifecycle.plan", requires_review=True,
                        arguments={"action": command, "candidate_id": row["candidate_id"]})
            else:
                row["actions"] = {"open": select("private_beta", row["release_digest"], row["candidate_id"], row["availability"] == "ready"),
                    "finalize": action(False, reason="SelectBetaBeforeFinalize", capability="applications.publish"),
                    "remove_beta": action(False, reason="ReviewRetainedTrialInRuntimePlacement")}
            newer = next((item for item in retained if item.get("availability") == "ready"
                          and _newer_version(item.get("version"), row["version"])), None)
            if newer:
                row["update_version"] = newer["version"]
                row["update_available_at"] = newer.get("available_at")
                row["actions"]["update"] = select("private_beta", newer["release_digest"], newer["candidate_id"])

    stable = find(stable_digest)
    if publisher and stable:
        row = append("private_stable", "private", "stable", stable, source="stable_installation",
                     available_at=stable.get("published_at") or (model.get("installation") or {}).get("updated_at"))
        if row is not None:
            row["hidden_on_desktop"] = bool(selected_beta)
            row["actions"]["open"] = dict((lifecycle.get("actions") or {}).get("open") or {"eligible": False}) if row["active"] else select(
                "private_stable", stable_digest, eligible=(lifecycle.get("installation") or {}).get("stable_baseline_present", False))

    receipt = local.get("source_registry") or {}
    catalog_receipt = receipt.get("application_catalog_publication") or {}
    stable_known = beta_known = True
    if not can_publish:
        public_stable = None
        prerelease = {}
        public_channels = {name: {"state": "absent"} for name in ("stable", "prerelease")}
    elif public_channels is not None:
        stable_known = public_channels["stable"]["state"] != "unavailable"
        beta_known = public_channels["prerelease"]["state"] != "unavailable"
        public_stable = public_channels["stable"].get("release")
        prerelease = public_channels["prerelease"].get("release") or {}
        prerelease_digest = prerelease.get("release_digest")
    else:
        prerelease = find(prerelease_digest)
    if public_channels is None and public_stable is None:
        if not publisher and application.get("visibility") == "public":
            public_stable = stable
        elif (receipt.get("status") == "published" and receipt.get("release_digest") == stable_digest
              and catalog_receipt.get("release_digest") == stable_digest):
            public_stable = stable
    # Local acceptance and public distribution are independent. An exact public
    # prerelease may coexist with the previously published Public Stable.
    if prerelease and (public_channels is not None or public_stable) and prerelease_digest != (public_stable or {}).get("release_digest"):
        append("public_beta", "public", "beta", prerelease,
               available_at=prerelease.get("published_at"), source="prerelease")
    # Removing/advancing a registry channel does not uninstall its previously
    # delivered Beta. Keep that exact selected installation observable without
    # claiming it is still offered to other recipients.
    if (can_publish and not publisher and application.get("visibility") == "public" and selected_beta
            and runtime.get("source") == "stable_installation"
            and not any(row["id"] == "public_beta" for row in positions)):
        installed_beta = find(selected)
        if installed_beta:
            row = append("public_beta", "public", "beta", installed_beta,
                         available_at=installed_beta.get("published_at"), source="installed_prerelease")
            row["distribution_status"] = "installed_only"
    public_stable_position = None
    if public_stable:
        public_stable_position = append("public_stable", "public", "stable", public_stable,
            available_at=public_stable.get("published_at") or receipt.get("published_at"), source="marketplace")

    if not publisher and application.get("visibility") == "link" and runtime.get("source") == "stable_installation":
        installed_stage = "beta" if selected_beta else "stable"
        row = append(f"private_{installed_stage}", "private", installed_stage, find(selected), source="release_link")
        if row is not None:
            row["actions"]["open"] = dict((lifecycle.get("actions") or {}).get("open") or {"eligible": False})

    exact_stable = lifecycle.get("stable_candidate") or {}
    publishable = bool(exact_stable.get("release_digest") == stable_digest and not exact_stable.get("publication_blocker"))
    for row in positions:
        digest = row.get("release_digest")
        if (row["id"] == "private_alpha" and row["availability"] == "development"
                and public_stable_position and public_stable_position["release_digest"]
                and _newer_version(public_stable_position["version"], row["version"])):
            row["development_notice"] = {
                "code": "DevelopmentVersionBehindPublicStable",
                "public_stable_version": public_stable_position["version"],
                "public_stable_digest": public_stable_position["release_digest"],
                "action": "builder",
            }
        if (publisher and application.get("kind", "application") == "application" and application.get("revision")
                and not (application.get("protection") or {}).get("system_application")
                and row["id"] in {"private_beta", "private_stable"}):
            beta_share = row["stage"] == "beta" and share_candidate(lifecycle, digest) == row.get("candidate_id") and bool(row.get("candidate_id"))
            stable_share = row["stage"] == "stable" and bool(digest and channels.get("stable") == digest)
            if beta_share or stable_share:
                row["actions"]["share_release"] = action(True, capability="applications.publish",
                    reason="ReviewPrivateReleaseRecipient", tool="applications.release_links.issue", arguments={
                        "application_id": application["application_id"], "release_digest": digest,
                        "stage": row["stage"], "expected_revision": application.get("revision")})
                row["actions"]["share_release"]["host_target"] = "applications.release_link.share"
        if can_publish and row["id"] == "private_beta":
            publication_reason = (
                busy_reason if busy else
                "PublicChannelUnavailable" if not stable_known or not beta_known else
                "PublicStableRequired" if not public_stable else
                "PublicVisibilityRequired" if application.get("visibility") != "public" else
                "BetaUnavailable" if row.get("availability") != "ready" else
                "AcceptedBetaRequired" if not candidate.get("accepted") else
                "ExactBetaCandidateRequired" if candidate.get("candidate_id") != row.get("candidate_id") else
                str((candidate.get("publication_blocker") or {}).get("error")) if candidate.get("publication_blocker") else
                "AlreadyPublicBeta" if digest == prerelease_digest else None)
            row["publication_reason"] = publication_reason
            row["actions"]["publish_beta"] = action(beta_known and bool(public_stable) and application.get("visibility") == "public"
                and row.get("availability") == "ready" and candidate.get("accepted")
                and candidate.get("candidate_id") == row.get("candidate_id")
                and not candidate.get("publication_blocker") and digest != prerelease_digest,
                capability="applications.publish", reason=publication_reason or "ExactReviewedBetaPublicationRequired",
                tool="applications.development.publish_prerelease", arguments={"candidate_id": row.get("candidate_id"),
                    "expected_prerelease_digest": prerelease_digest})
        if can_publish and row["id"] == "private_stable":
            row["publication_reason"] = (busy_reason if busy else
                "PublicChannelUnavailable" if not stable_known else
                str((exact_stable.get("publication_blocker") or {}).get("error")) if exact_stable.get("publication_blocker") else
                "ExactStableCandidateRequired" if not publishable else None)
            row["actions"]["publish_initial_stable"] = action(stable_known and publishable and digest != (public_stable or {}).get("release_digest"),
                capability="applications.publish", reason=row["publication_reason"] or "ExactPrivateStablePublicationRequired",
                tool="applications.development.publish_to_registry", arguments={"release_digest": digest})
        if row["scope"] == "public":
            row["actions"]["open"] = dict((lifecycle.get("actions") or {}).get("open") or {"eligible": False}) if row["active"] else action(
                True, reason="ExplicitPrereleaseOptInRequired" if row["stage"] == "beta" else "ExactPublicReleaseInstallReviewRequired",
                tool="applications.plan", arguments={"kind": installation_plan_kind(model),
                    "release_digest": digest, "update_track": "prerelease" if row["stage"] == "beta" else "stable"})
            # A channel advancing does not deselect the installed edition. Only
            # changing between Beta and Stable is a runtime selection; a newer
            # release in the selected edition is an ordinary reviewed update.
            installed = _release(model.get("installed_release"))
            selected_stage = "beta" if selected_beta or (
                selected and selected == prerelease_digest and selected != stable_digest) else "stable"
            retired_beta_upgrade = selected_beta and not prerelease_digest and row["stage"] == "stable"
            if (selected and installed.get("release_digest") and not row["active"]
                    and (row["stage"] == selected_stage or retired_beta_upgrade)):
                row["actions"]["open"] = action(False, reason="InstalledEditionAlreadySelected")
                current_version = runtime.get("version") or find(selected).get("version") or installed.get("version")
                if _newer_version(row["version"], current_version):
                    row["actions"]["update"] = action(True, reason="NewerSelectedEditionReleaseAvailable",
                        tool="applications.plan", arguments={"kind": "update", "release_digest": digest,
                            "update_track": "prerelease" if row["stage"] == "beta" else "stable"})
            row["actions"]["select_release"] = action(row.get("distribution_status") != "installed_only",
                reason="InstalledPrereleaseNoLongerOffered" if row.get("distribution_status") == "installed_only" else "ExactReviewedOperationRequired",
                capability="applications.read", tool="applications.list_releases")

    # Keep the Private Stable that can be published even when the same release
    # already has a Public Beta. A selected Trial still owns its local commands.
    public_digests = {row["release_digest"] for row in positions
                      if row["scope"] == "public" and row.get("release_digest")}
    positions = [row for row in positions if row["scope"] == "public"
                 or row.get("release_digest") not in public_digests
                 or (row["id"] == "private_stable" and row.get("release_digest") != (public_stable or {}).get("release_digest"))
                 or (row["id"] == "private_beta" and (accepting_beta or
                     row["active"] and runtime.get("source") == "local_trial"))]
    active_id = None
    preferred = "private_beta" if selected_private_beta else (
        "private_stable" if publisher and selected == stable_digest else
        "public_beta" if selected and selected == prerelease_digest and selected != stable_digest else
        "private_stable" if publisher else "public_stable")
    if not any(row["id"] == preferred and row.get("release_digest") == selected for row in positions):
        preferred = next((row["id"] for row in positions if row.get("release_digest") == selected and selected), preferred)
    stable_revision = revisions.get("stable") or {}
    stable_drift = (stable_revision.get("release_digest") == stable_digest
                    and stable_revision.get("status") in {"drift", "unavailable"})
    for row in positions:
        row["active"] = bool(row["active"] and row["id"] == preferred)
        if stable_drift and row["stage"] == "stable" and row.get("release_digest") == stable_digest:
            row["availability"] = "unavailable"
            if "open" in row["actions"]:
                row["actions"]["open"].update(eligible=False, reason="StableSourceChanged")
        if busy:
            for name in ("remove_beta", "restore_stable", "renew_beta", "finalize", "update"):
                if name in row["actions"]:
                    row["actions"][name].update(eligible=False, reason=busy_reason)
        finalize = row["actions"].get("finalize")
        if finalize and not finalize.get("eligible"):
            row["finalization_blocker"] = finalize.get("reason")
        if row["active"]:
            active_id = row["id"]
        if "open" in row["actions"] and row["actions"]["open"].get("eligible"):
            row["actions"]["open"]["mode"] = "open" if row.get("release_digest") == selected else "switch_and_open"
        elif "open" in row["actions"]:
            row["actions"]["open"].pop("mode", None)
    installed_release = _release(model.get("installed_release"))
    selected_release = find(selected)
    usage = {"installed_version": installed_release.get("version"),
             "installed_release_digest": installed_release.get("release_digest"),
             "selected_version": runtime.get("version") or selected_release.get("version"),
             "selected_release_digest": selected,
             "selected_stage": "beta" if selected_beta else "stable" if selected else None,
             "source": runtime.get("source"),
             "admission": runtime.get("admission"),
             "integrity": runtime.get("integrity"),
             "update_available": bool(model.get("update_available")),
             "auto_update_enabled": bool(model.get("auto_update_enabled"))}
    issues = _runtime_issues(revisions.get("selected_components") or [])
    installed_observation = revisions.get("stable")
    installed_issues = (_runtime_issues(installed_observation.get("components") or [])
                        if installed_observation is not None else issues if not selected_beta else [])
    issue_reasons = {reason for item in issues for reason in item["reasons"]}
    diagnostic = ("shared_component_changed" if "version_mismatch" in issue_reasons else
                  "component_not_running" if "runtime_not_ready" in issue_reasons else
                  "identity_unverified" if issues else None)
    repair_digest = installed_release.get("release_digest")
    repair_available = bool(installed_issues and repair_digest and (publisher or repair_digest in {
        channels.get("stable"), channels.get("prerelease")}) and not busy
        and operation.get("status") != "planned")
    progress = None
    display_operation = lifecycle.get("test_recovery") if not busy else None
    display_operation = display_operation or operation
    historical_terminal = (operation.get('status') in {'succeeded', 'failed', 'cancelled'}
        and operation.get('release_digest') and selected and operation['release_digest'] != selected and not transition)
    transition_id = transition.get("operation_id")
    operation_id = operation.get("operation_id")
    removing = operation.get("kind") == "remove"
    removal_transition = removing and bool(operation_id) and transition_id == f"application-remove:{operation_id}"
    review_operation_id = transition.get("review_operation_id")
    matches_transition = not transition_id or (
        review_operation_id == display_operation.get("operation_id") if review_operation_id else
        bool(display_operation.get("candidate_id")
             and transition.get("target_release_digest")
             and display_operation.get("release_digest") == transition.get("target_release_digest")
             and transition_id == f"application-stable:{application['application_id']}:{display_operation['candidate_id']}")
    )
    if (display_operation.get("action") == "promote_stable" and matches_transition
            and (display_operation is not operation or not historical_terminal)):
        task = display_operation.get("task") or operation_task(display_operation, transition)
        progress = {"operation_id": display_operation["operation_id"], "action": "finalize", "status": display_operation.get("status"),
                    "candidate_id": display_operation.get("candidate_id"), "release_digest": display_operation.get("release_digest"),
                    "phase": task.get("stage_id") or display_operation.get("execution_status") or display_operation.get("status"),
                    "target_version": display_operation.get("target_version") or runtime.get("version"),
                    "task": task}
        # The compact lifecycle projection deliberately omits the full plan
        # and actor binding. Forward actions derived by Core from the exact
        # operation rather than trying to reconstruct recovery authority.
        for key in ("next_action", "next_actions"):
            if key in display_operation:
                progress[key] = display_operation[key]
        if "next_action" not in progress:
            progress.update(operation_task_action_fields(display_operation))
    elif transition_id and not removal_transition:
        progress = {"operation_id": transition_id, "action": "finalize"
                    if transition_id.startswith("application-stable:") else "prepare_beta"
                    if transition_id.startswith("application-beta:") else "select_runtime",
                    "status": transition.get("status"), "target_version": transition.get("target_version"),
                    "phase": transition.get("phase"), "task": runtime_transition_task(transition)}
    elif operation.get("kind") in DASHBOARD_OPERATION_KINDS and operation_id:
        status = operation.get("status")
        target = operation.get("release_digest")
        effect_is_current = (not (usage["installed_release_digest"] or selected) if removing
                             else bool(target and target == usage["installed_release_digest"]))
        if (status in {"applying", "reconciling", "unknown", "failed", "cancelled", "succeeded"}
                and not operation.get("superseded_by_runtime")
                and (status != "succeeded" or effect_is_current)):
            task = operation_task(operation, transition if removal_transition else None)
            error = operation.get("error") or {}
            reason_code = install_access_review_reason(operation)
            if status == "unknown":
                reason_code = "operation_outcome_unknown"
            elif status == "failed":
                reason_code = {"review": error.get("code"), "admission": "release_admission_failed"}.get(
                    error.get("phase")) or "operation_failed"
            phase = transition.get("phase") if removal_transition else operation.get("phase")
            if removing and phase == "committed_refresh_pending":
                phase = "desktop_refresh_pending"
            progress = {
                "operation_id": operation_id, "action": operation["kind"], "status": status,
                "release_digest": target, "source_version": operation.get("source_version"),
                "target_version": operation.get("target_version"),
                "phase": phase if phase != status else None, "reason_code": reason_code, "task": task,
            }
    result = {"schema": "adaos.application.dashboard.v1", "application_id": application.get("application_id"),
            "lifecycle_revision": lifecycle.get("revision"), "observed_at": lifecycle.get("observed_at"),
            "freshness": lifecycle.get("freshness", "observed"),
            "publisher_local": publisher, "active_position_id": active_id, "positions": positions,
            "busy": busy,
            "runtime": usage,
            "attention": model.get("attention"),
            "runtime_issues": issues,
            "diagnostic": diagnostic,
            "actions": {"review_repair": action(repair_available, reason="ReviewInstalledReleaseRestoration",
                tool="applications.plan", arguments={"kind": "update", "release_digest": repair_digest})},
            "plan_review": operation.get("review") if operation.get("status") == "planned" else None,
            "groups": [{"id": scope, "position_ids": [p["id"] for p in positions if p["scope"] == scope]}
                       for scope in ("private", "public") if any(p["scope"] == scope for p in positions)],
            "operation": {"source_version": transition.get("source_version") or runtime.get("version"),
                          "stable_version": stable.get("version"), **progress} if progress else None,
            "read_only": True}
    if public_channels is not None:
        result["public_channel_status"] = {name: observation["state"] for name, observation in public_channels.items()}
    if operations_preparing:
        result["operation_observation"] = {"status": "preparing", "reason": "operation_profile_unprepared"}
    result["revision"] = canonical_payload_digest({key: value for key, value in result.items() if key != "observed_at"})
    return result
