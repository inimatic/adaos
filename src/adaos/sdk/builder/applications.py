"""Bounded Builder facade for the Application development lifecycle."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

import yaml

from adaos.domain.application import Application, allows_public_application_release, utc_now
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.authoring import _authoring_context
from adaos.sdk.developer import compositions, projects
from adaos.services.applications import (
    ApplicationAccessError,
    ApplicationAccessManagementService,
    ApplicationDevelopmentCoordinator,
    ApplicationServiceError,
    StableSourceProjectionService,
    compile_setup_contract,
    get_application_distribution_service,
    get_application_service,
    get_development_report_service,
    get_stable_source_publisher,
)
from adaos.services.applications.distribution import read_candidate_release_projection
from adaos.services.artifact_pipeline.runtime_trust import artifact_signing_public_identity
from adaos.services.applications.publication_readiness import candidate_publication_blocker
from adaos.services.policy.skill_capabilities import require_skill_capability


_ACTION_CAPABILITIES = {
    "create": "applications.develop",
    "update_metadata": "applications.develop",
    "delete": "applications.develop",
    "materialize": "applications.develop",
    "preview": "applications.develop",
    "create_trial": "applications.develop",
    "decide_trial": "applications.develop",
    "publish_trial": "applications.publish",
    "publish_prerelease": "applications.publish",
    "promote_stable": "applications.publish",
    "publish_to_registry": "applications.publish",
    "publish_stable_source": "applications.publish",
    "recover": "applications.recover",
}

_PRESENTATION_RE = re.compile(
    r"^(?:(?:skill|scenario):[A-Za-z0-9][A-Za-z0-9_.-]{0,127}|"
    r"[a-z0-9][a-z0-9_.-]{0,127})$"
)


def _is_application_presentation(value: str) -> bool:
    return bool(_PRESENTATION_RE.fullmatch(str(value or "").strip()))


def _ctx():
    return require_ctx("sdk.builder.applications")


def _state_dir() -> Path:
    return Path(_ctx().paths.state_dir()).expanduser().resolve()


def _application_service():
    return get_application_service(_state_dir())


def list_planning_applications(*, offset: int = 0, limit: int = 100) -> dict[str, Any]:
    from adaos.sdk import development_tickets
    return development_tickets.list_planning_applications(offset=offset, limit=limit)


def get_work_plan(application_id: str) -> dict[str, Any]:
    from adaos.sdk import development_tickets
    return development_tickets.get_work_plan(application_id)


def get_conversation_context(application_id: str, locale: str = "en", *, reference_projects=()) -> dict[str, Any]:
    """Publisher-scoped process observation for interpreting a turn in the active Builder project."""
    from adaos.sdk import development_tickets
    from adaos.sdk.builder import workflow
    from adaos.sdk.developer import compositions
    from adaos.services.builder.dialogue_observation import observe

    plans = development_tickets._publisher_plans("applications.develop")
    app = plans.publisher_application(application_id)
    project = compositions.get(app.legacy_project_id)
    primary = [r["ref"] for r in project.get("components", {}).get("owned", ())
               if r.get("role") == "primary" and r.get("ref")]
    if len(primary) != 1:
        raise ValueError("Select an Application with one primary Builder component")
    kind, _, identity = primary[0].partition(":")
    if kind not in {"skill", "scenario"} or not identity:
        raise ValueError("Unsupported primary Builder component")
    frame = workflow.get_interaction_frame(kind, identity, locale=locale)
    if not isinstance(reference_projects, (list, tuple)) or len(reference_projects) > 8:
        raise ValueError("Select up to eight reference projects for the current conversation")
    return observe(plans, app, frame, kind, identity, reference_projects=reference_projects)


def compare_editions(application_id: str, left_release_digest: str, right_release_digest: str,
                     check_ids: list[str]) -> dict[str, Any]:
    """Compare two exact releases and their retained common ancestor by acceptance check."""
    from adaos.sdk import development_tickets
    return development_tickets.compare_editions(application_id, left_release_digest, right_release_digest, check_ids)


def read_edition_source(application_id: str, release_digest: str, component_ref: str, entry_name: str,
                        start_line: int, line_count: int) -> dict[str, Any]:
    """Inspect one declared file range from a publisher's immutable Project release."""
    from adaos.sdk import development_tickets
    return development_tickets.read_edition_source(application_id, release_digest, component_ref, entry_name, start_line, line_count)


def change_work_plan(application_id: str, track: str, *, action: str, data: Mapping[str, Any],
                     expected_revision: int, actor_ref: str, subnet_ref: str, capability: str,
                     idempotency_key: str) -> dict[str, Any]:
    from adaos.sdk import development_tickets
    from adaos.sdk.applications import _mutation_identity
    actor, _, _, key = _mutation_identity(actor_ref, subnet_ref, capability, idempotency_key,
                                          required_capability="applications.develop")
    return development_tickets.change_work_plan(application_id, track, action=action, data=data,
                                                expected_revision=expected_revision, actor=actor, idempotency_key=key)


def _distribution_service():
    try:
        return get_application_distribution_service()
    except RuntimeError as exc:
        if "not configured" not in str(exc).lower():
            raise
        from adaos.services.project_deployment.default_runtime import (
            configure_default_distributed_runtimes,
        )

        configure_default_distributed_runtimes(_ctx(), authoritative=False)
        return get_application_distribution_service()


def _application_for_project(project_id: str) -> Application | None:
    from adaos.sdk.core.errors import SdkRuntimeNotInitialized

    project_id = str(project_id or "").strip()
    if not project_id:
        return None
    store = _application_service().store
    # A serving Builder read must not reinterpret an unprepared registry as
    # an absent Project association. The actual register command still owns
    # uniqueness under its authority mutation lock.
    try:
        ctx = _ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
    except SdkRuntimeNotInitialized:
        owner = None  # explicitly injected standalone service
    matches = store.list_source_applications(
        "project", project_id,
        require_addressed=bool(getattr(owner, "application_registry_profile_required", False)),
    )
    if len(matches) > 1:
        raise ValueError("Project is bound to multiple Application aggregates")
    return matches[0] if matches else None


def _adopt_legacy_workspace_installation(
    application: Application, *, webspace_id: str = "desktop"
) -> Application:
    """Bind an exact pre-aggregate Workspace slot to its Application identity.

    Project installations predate the Application aggregate on existing
    developer machines.  A later Trial must retain that release as its data
    transition base instead of requiring operators to remove a working slot.
    Adoption records explicit compatibility evidence and verifies the exact
    active package closure before creating the local installation record.
    """

    from adaos.domain.application import ApplicationRelease
    from adaos.domain.artifact_release import WorkspaceLock

    service = _application_service()
    try:
        existing_installation = service.store.get_installation(
            application.application_id
        )
    except FileNotFoundError:
        existing_installation = None
    if (
        existing_installation is not None
        and existing_installation.status == "removed"
    ):
        # A removed installation is an explicit local authority tombstone.
        # The historical WorkspaceLock may still contain its old slot until a
        # later materialization commit rewrites the lock; compatibility
        # adoption must never resurrect it behind the reviewed remove plan.
        return application
    lock_path = Path(_ctx().paths.workspace_dir()) / ".adaos" / "workspace.lock.json"
    if not lock_path.is_file():
        return application
    lock = WorkspaceLock.from_mapping(json.loads(lock_path.read_text(encoding="utf-8")))
    slots = [
        slot
        for slot in lock.slots
        if slot.project_id == application.legacy_project_id
    ]
    if not slots:
        return application
    if len(slots) != 1:
        raise ValueError("Legacy Workspace contains ambiguous Project slots")
    slot = slots[0]
    installation_matches_slot = (
        existing_installation is not None
        and existing_installation.status == "active"
        and existing_installation.installed_release_digest == slot.release_digest
    )
    if not installation_matches_slot:
        try:
            registered_release = service.store.get_release(
                application.application_id, slot.release_digest
            )
        except FileNotFoundError:
            try:
                release = _distribution_service().releases.get_release(
                    application.legacy_project_id, slot.release_digest
                ).release
            except FileNotFoundError as exc:
                raise ValueError(
                    "Legacy Workspace release metadata is unavailable for Application adoption"
                ) from exc
            service.register_release(
                ApplicationRelease(
                    application_id=application.application_id,
                    publisher_ref=application.publisher_ref,
                    project_release=release,
                    accepted_candidate_id=(
                        f"legacy-workspace-{application.legacy_project_id}-{release.version}"
                    ),
                    acceptance_evidence=(
                        {
                            "status": "passed",
                            "kind": "exact_workspace_compatibility_adoption",
                            "release_digest": slot.release_digest,
                        },
                    ),
                    provenance_refs=(slot.release_digest,),
                    lifecycle="stable",
                    published_at=utc_now(),
                )
            )
        else:
            if registered_release.project_release.project_id != application.legacy_project_id:
                raise ValueError(
                    "Legacy Workspace release metadata does not match its Application identity"
                )
        try:
            service.reconcile_workspace_installation(
                application.application_id, slot.release_digest, lock
            )
        except ApplicationServiceError as exc:
            closure_drift = str(exc) in {
                "Workspace Application package closure differs from the release",
                "Workspace Application dependency closure differs from the release",
            }
            if existing_installation is not None or not closure_drift:
                raise
            # A pre-aggregate slot can outlive its original package closure when a
            # shared dependency is independently upgraded.  It is no longer exact
            # adoption evidence, so leave channels and runtime selection untouched.
            # The reviewed candidate may still replace the stale slot atomically.
            return application
    channels = service.store.get_channels(application.application_id).get("channels") or {}
    if not channels.get("stable"):
        service.move_channel(
            application.application_id,
            "stable",
            slot.release_digest,
            publisher_ref=application.publisher_ref,
            expected_release_digest=None,
        )
    cut = service.store.read_application_runtime_channel(application.application_id)
    edition = cut.selected_edition
    if edition is None:
        if cut.edition_revision or cut.placements_revision:
            # A native retirement is not a missing compatibility anchor.
            return application
        service.select_runtime(
            webspace_id=webspace_id,
            application_id=application.application_id,
            source="stable_installation",
            release_digest=slot.release_digest,
            runtime_root_ref="workspace",
            expected_revision=0,
            actor_ref="system:legacy-workspace-adoption",
            subnet_ref=application.publisher_ref,
            capability="applications.apply",
            expected_channel=cut.review_payload(),
        )
    elif edition.source == "local_trial":
        # Re-entering Builder does not place or replace a selected Beta.
        return application
    elif edition.release_digest != slot.release_digest:
        if edition.source != "stable_installation" or edition.runtime_root_ref != "workspace":
            raise ValueError("Legacy Workspace adoption cannot replace an active Trial runtime")
        # A prior Project-only promotion can commit the Workspace lock and
        # installation before the Application lifecycle observes the result.
        # Exact slot evidence makes this a deterministic recovery, not a new
        # release choice.  Keep it compare-and-swap so concurrent placement
        # still fails closed.
        service.reconcile_installed_runtime_edition(
            application.application_id, slot.release_digest,
            expected_channel=cut.review_payload(),
            actor_ref="system:legacy-workspace-adoption",
            subnet_ref=application.publisher_ref,
        )
    return application


def _ensure_application_for_project(
    project_id: str, *, actor_ref: str, webspace_id: str = "desktop"
) -> Application:
    """Adopt an existing DEV Project before release-bound verification."""

    application = _application_for_project(project_id)
    if application is not None:
        return _adopt_legacy_workspace_installation(
            application, webspace_id=webspace_id
        )

    project = compositions.get(project_id)
    catalog = project.get("catalog") or {}
    # Adoption is idempotent for one exact Project revision, not for the
    # lifetime of a logical Project id.  A failed/abandoned adoption may have
    # recorded an intent with older catalog metadata; reusing that key would
    # make a later immutable revision permanently unadoptable.
    project_version = str(project.get("version") or "unversioned").strip()
    publisher = publisher_context()
    create_application(
        project_id,
        title=str(catalog.get("title") or project_id),
        summary=str(catalog.get("description") or ""),
        visibility="private",
        actor_ref=actor_ref,
        subnet_ref=publisher["publisher_ref"],
        capability="applications.develop",
        expected_revision=0,
        idempotency_key=f"trial-adopt:{project_id}:{project_version}",
    )
    application = _application_for_project(project_id)
    if application is None:
        raise ValueError("Created Project has no Application aggregate")
    return _adopt_legacy_workspace_installation(application, webspace_id=webspace_id)


def _publisher_owner_role_ids(release) -> tuple[tuple[str, ...], str]:
    from adaos.services.applications.publisher_owner_access import publisher_owner_role_ids
    return publisher_owner_role_ids(release)


def _ensure_publisher_owner_access(application_id: str, *, release_digest: str) -> dict[str, Any]:
    from adaos.services.applications.publisher_owner_access import ensure_publisher_owner_access
    service = _application_service()
    return ensure_publisher_owner_access(_ctx(), service, application_id,
        release_digest=release_digest, management=ApplicationAccessManagementService(service))


def project_access_contract(
    component_ref: str,
    *,
    project_ref: str | None = None,
) -> dict[str, Any]:
    """Project the trusted DEV permission declaration for Builder review."""

    from adaos.services.builder.application_permissions import (
        application_permissions_context,
    )

    ctx = _ctx()
    paths = ctx.paths
    projects_method = getattr(paths, "dev_projects_dir", None)
    skills_method = getattr(paths, "dev_skills_dir", None)
    dev_root = Path(paths.dev_dir()).resolve()
    projects_root = Path(
        projects_method() if callable(projects_method) else dev_root / "projects"
    ).resolve()
    skills_root = Path(
        skills_method() if callable(skills_method) else dev_root / "skills"
    ).resolve()
    return application_permissions_context(
        component_ref=str(component_ref or "").strip(),
        requested_project_ref=(str(project_ref or "").strip() or None),
        dev_projects_root=projects_root,
        dev_skills_root=skills_root,
    )


def verify_candidate_access(
    project_id: str,
    candidate_id: str,
    *,
    evidence: Mapping[str, Any] | None,
    actor_ref: str,
    webspace_id: str = "desktop",
    application_id: str | None = None,
    publication_webspace_id: str | None = None,
) -> dict[str, Any]:
    """Run access-aware Builder verification before a Candidate becomes Trial."""

    payload = dict(evidence) if isinstance(evidence, Mapping) else {}
    release_scope = str(payload.get("release_scope") or "trial").strip().lower()
    with _authoring_context(
        "builder.applications.verify_candidate_access",
        effect="external_write" if release_scope == "trial" else "primary",
    ):
        return _verify_candidate_access(
            project_id, candidate_id, payload=payload, release_scope=release_scope,
            actor_ref=actor_ref, webspace_id=webspace_id, application_id=application_id,
            publication_webspace_id=publication_webspace_id,
        )


def _verify_candidate_access(
    project_id: str,
    candidate_id: str,
    *,
    payload: Mapping[str, Any],
    release_scope: str,
    actor_ref: str,
    webspace_id: str,
    application_id: str | None,
    publication_webspace_id: str | None,
) -> dict[str, Any]:
    if application_id is not None:
        application = _application_service().store.get_application(application_id)
        if application.legacy_project_id != project_id:
            raise ValueError('Candidate source belongs to another existing Application')
    else:
        application = _ensure_application_for_project(
            project_id, actor_ref=actor_ref, webspace_id=webspace_id)
    applications = _application_service()
    release = read_candidate_release_projection(
        applications,
        application.application_id,
        candidate_id,
        publisher_ref=application.publisher_ref,
    )
    composition = release.project_release.composition_lock
    if composition is None or composition.permission_profile is None:
        return {
            "required": False,
            "status": "not_applicable",
            "reason": "legacy_application_contract",
            "application_id": application.application_id,
            "release_digest": release.release_digest,
        }
    management = ApplicationAccessManagementService(applications)
    if release_scope == "publication":
        # Publication must promote the Final Verification that admitted the
        # exact healthy Trial.  Re-running the trial evidence under the
        # publication profile loses that binding and incorrectly asks the
        # caller for a second, differently labelled regression artifact.
        from adaos.services.artifact_pipeline.trial_activation import (
            TrialActivationStore,
        )

        activation = TrialActivationStore(
            _state_dir() / "artifact_pipeline/trial-activations"
        ).load(candidate_id)
        # An explicit scoped request still verifies that actual placement.
        # Otherwise publisher review concerns the logical selected edition;
        # the activation's original room is provenance only.
        target_webspace_id = str(publication_webspace_id or "").strip() or None
        candidate_digest = str(
            (activation.get("candidate_ref") or {}).get("package_digest") or ""
        ).strip()
        if not candidate_digest:
            raise ValueError(
                "The exact healthy Trial identity is unavailable for publication"
            )
        verification = _promote_local_trial_final_verification(
            management,
            application_id=application.application_id,
            webspace_id=target_webspace_id,
            candidate_id=candidate_id,
            candidate_digest=candidate_digest,
            release_digest=release.release_digest,
            actor_ref=actor_ref,
            allow_completed=True,
            candidate_release=release,
        )
        profiler = management.permission_profiler(
            application.application_id,
            release_digest=release.release_digest,
            candidate_release=release,
        )
        return {
            "required": True,
            "status": "passed",
            "application_id": application.application_id,
            "release_digest": release.release_digest,
            "permission_profile": profiler,
            "verification": verification,
        }
    if not payload:
        # A Candidate can be prepared again after an interrupted UI delivery.
        # Final Verification is durable Core evidence, so requiring the browser
        # to resubmit its original evidence makes a valid retry impossible.  Let
        # the access service validate the exact release/profile binding, then
        # return the immutable report that supplied that admission.
        try:
            admission = management.admit_release_stage(
                application.application_id,
                release_digest=release.release_digest,
                stage="trial",
                candidate_release=release,
            )
        except ApplicationAccessError as exc:
            raise ValueError(
                "Access-aware Trial requires Builder Final Verification evidence"
            ) from exc
        report_digest = str(admission.get("report_digest") or "").strip()
        reports = [
            item
            for item in management.list_verification_reports(
                application.application_id
            )
            if str(item.get("report_digest") or "").strip() == report_digest
        ]
        if len(reports) != 1:
            raise ValueError(
                "Access-aware Trial Final Verification report cannot be resolved"
            )
        report = reports[0]
        profiler = management.permission_profiler(
            application.application_id,
            release_digest=release.release_digest,
            candidate_release=release,
        )
        profiler = {
            **profiler,
            "verification_source": "stored_final_verification",
            "verification_report_digest": report_digest,
            "observed_capabilities_digest": report.get(
                "observed_capabilities_digest"
            ),
        }
        return {
            "required": True,
            "status": "passed",
            "reused": True,
            "application_id": application.application_id,
            "release_digest": release.release_digest,
            "permission_profile": profiler,
            "verification": {
                "required": True,
                "publication_allowed": True,
                "reused": True,
                "admission": admission,
                "report": report,
            },
        }
    observed = tuple(payload.get("observed_capabilities") or ())
    inferred = tuple(payload.get("inferred_capabilities") or ())
    profiler = management.permission_profiler(
        application.application_id,
        release_digest=release.release_digest,
        observed_capabilities=observed,
        inferred_capabilities=inferred,
        candidate_release=release,
    )
    verification = management.final_verification(
        application.application_id,
        release_digest=release.release_digest,
        source_commit=str(payload.get("source_commit") or "").strip(),
        observed_capabilities=observed,
        inferred_capabilities=inferred,
        regression_evidence=tuple(payload.get("regression_evidence") or ()),
        access_matrix_evidence=tuple(payload.get("access_matrix_evidence") or ()),
        pending_action_evidence=tuple(payload.get("pending_action_evidence") or ()),
        audit_evidence=tuple(payload.get("audit_evidence") or ()),
        disclosure_evidence=tuple(payload.get("disclosure_evidence") or ()),
        redaction_evidence=tuple(payload.get("redaction_evidence") or ()),
        release_scope=release_scope,
        actor_ref=actor_ref,
        candidate_release=release,
    )
    if not verification.get("publication_allowed"):
        failed = [
            item["id"]
            for item in verification.get("checklist") or ()
            if item.get("result") in {"failed", "inconclusive"}
        ]
        raise ValueError(
            "Application Final Verification did not pass: "
            + ", ".join(failed)
        )
    return {
        "required": True,
        "status": "passed",
        "application_id": application.application_id,
        "release_digest": release.release_digest,
        "permission_profile": profiler,
        "verification": verification,
    }


def _coordinator() -> ApplicationDevelopmentCoordinator:
    from adaos.sdk.core.errors import SdkRuntimeNotInitialized
    try:
        ctx = _ctx()
        owner = getattr(ctx, "authority_context", None) or ctx
    except SdkRuntimeNotInitialized:
        owner = None
    return ApplicationDevelopmentCoordinator(_state_dir(),
        require_addressed=bool(getattr(owner, "application_registry_profile_required", False)))


def _local_subnet_ref() -> str:
    config = _ctx().config
    subnet_id = str(
        config.subnet_id_value if hasattr(config, "subnet_id_value") else config.subnet_id
    ).strip()
    return subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"


def _admit_builder_mutation(
    action: str,
    application_id: str,
    *,
    subnet_ref: str,
    capability: str,
) -> None:
    required = _ACTION_CAPABILITIES[action]
    if capability != required:
        raise ValueError(f"{required} capability is required")
    if str(subnet_ref).strip().lower() != _local_subnet_ref().lower():
        raise ValueError("Builder subnet does not match the local publisher identity")
    ctx = _ctx()
    current = ctx.skill_ctx.get()
    if str(getattr(current, "name", "") or "").strip():
        require_skill_capability(ctx, required)
    if action not in {"create", "recover"}:
        application = _application_service().store.get_application(application_id)
        if application.publisher_ref.lower() != str(subnet_ref).strip().lower():
            raise ValueError("only the local Application publisher may develop this Application")


def _execute_development(
    action: str,
    application_id: str,
    **arguments: Any,
) -> dict[str, Any]:
    _admit_builder_mutation(
        action,
        application_id,
        subnet_ref=str(arguments.get("subnet_ref") or ""),
        capability=str(arguments.get("capability") or ""),
    )
    return _coordinator().execute(action, application_id, **arguments)


def _development_project_snapshot(application: Application) -> dict[str, Any]:
    from adaos.sdk.developer import compositions

    project = compositions.get(application.legacy_project_id)
    primary = next(
        (
            item
            for item in project.get("components", {}).get("owned", ())
            if item.get("role") == "primary"
        ),
        None,
    )
    primary_ref = str((primary or {}).get("ref") or "").strip()
    if not primary_ref:
        raise ValueError("Application DEV Project has no primary component")
    owned_refs = tuple(
        str(item.get("ref") or "").strip()
        for item in project.get("components", {}).get("owned", ())
        if str(item.get("ref") or "").strip()
    )
    dependents = []
    owned_set = set(owned_refs)
    for candidate in compositions.list_projects(limit=500):
        candidate_id = str(candidate.get("id") or "").strip()
        if not candidate_id or candidate_id == application.legacy_project_id:
            continue
        try:
            candidate_project = compositions.get(candidate_id)
        except (FileNotFoundError, compositions.ProjectCompositionNotFound):
            continue
        dependencies = {
            str(item.get("ref") or "").strip()
            for item in candidate_project.get("components", {}).get("dependencies", ())
        }
        if owned_set.intersection(dependencies):
            dependents.append(candidate_id)
    if dependents:
        raise ValueError(
            "Application DEV components are dependencies of: " + ", ".join(sorted(dependents))
        )
    return {
        "project_id": application.legacy_project_id,
        "manifest_digest": str(project["manifest_digest"]),
        "primary_ref": primary_ref,
        "owned_refs": list(owned_refs),
    }


def _application(application_id: str, expected_revision: int) -> Application:
    application = _application_service().store.get_application(application_id)
    if application.revision != expected_revision:
        raise ValueError(
            f"Application revision conflict: expected {expected_revision}, observed {application.revision}"
        )
    return application


def _primary_scenario(application: Application) -> str:
    refs = [
        str(item.get("presentation_ref") or "")
        for item in application.entrypoints
        if str(item.get("presentation_ref") or "").startswith("scenario:")
    ]
    if not refs:
        raise ValueError("Application has no scenario entrypoint for Builder Preview")
    return refs[0].split(":", 1)[1]


def _project_application_entrypoints(project: Mapping[str, Any]) -> tuple[dict[str, str], ...]:
    """Project entrypoints projected into the portable Application identity.

    Application presentations may be owned by either a Scenario or a Skill.
    Builder's interactive preview remains Scenario-specific, but adoption and
    release distribution must not manufacture a Scenario for a skill-owned UI.
    """

    result: list[dict[str, str]] = []
    for raw in project.get("entrypoints") or ():
        if not isinstance(raw, Mapping):
            continue
        entrypoint_id = str(raw.get("id") or "").strip()
        presentation_ref = str(raw.get("presentation") or "").strip()
        if not entrypoint_id or not _is_application_presentation(presentation_ref):
            continue
        result.append(
            {
                "entrypoint_id": entrypoint_id,
                "presentation_ref": presentation_ref,
            }
        )
    if not result:
        owned = [
            str(item.get("ref") or "").strip()
            for item in ((project.get("components") or {}).get("owned") or ())
            if isinstance(item, Mapping)
            and str(item.get("ref") or "").startswith(("scenario:", "skill:"))
            and str(item.get("exposure") or "") in {"application", "advanced"}
        ]
        if len(owned) == 1:
            result.append({"entrypoint_id": "main", "presentation_ref": owned[0]})
    if not result:
        raise ValueError("existing Project has no unambiguous Application entrypoint")
    return tuple(result)


def _release_application_entrypoints(release: Any) -> tuple[dict[str, str], ...]:
    """Project exact release entrypoints into the public Application identity.

    Publication is the authority boundary at which a stale mutable Application
    aggregate must stop advertising presentations that the immutable release
    no longer delivers. Unlike legacy Project adoption, this projection is
    deliberately strict: malformed, empty, or duplicate release entrypoints
    fail closed instead of being guessed from owned components.
    """

    composition = release.project_release.composition_lock
    raw_entrypoints = tuple(composition.entrypoints)
    if not raw_entrypoints:
        raise ValueError("exact Application release has no public entrypoints")
    result: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in raw_entrypoints:
        if not isinstance(raw, Mapping):
            raise ValueError("exact Application release entrypoints must be objects")
        entrypoint_id = str(raw.get("id") or "").strip()
        presentation_ref = str(raw.get("presentation") or "").strip()
        if not entrypoint_id or not _is_application_presentation(presentation_ref):
            raise ValueError(
                "exact Application release contains an invalid public entrypoint"
            )
        if entrypoint_id in seen:
            raise ValueError(
                "exact Application release contains duplicate public entrypoints"
            )
        seen.add(entrypoint_id)
        result.append(
            {
                "entrypoint_id": entrypoint_id,
                "presentation_ref": presentation_ref,
            }
        )
    return tuple(result)


def publisher_context() -> dict[str, Any]:
    ctx = _ctx()
    config = ctx.config
    subnet_id = str(config.subnet_id_value if hasattr(config, "subnet_id_value") else config.subnet_id)
    subnet_ref = subnet_id if subnet_id.startswith("subnet:") else f"subnet:{subnet_id}"
    zone_id = str(getattr(config, "zone_id", None) or "local").strip().lower()
    try:
        from adaos.services.subnet_alias import load_subnet_alias

        display_name = str(load_subnet_alias(subnet_id=subnet_id) or "").strip()
    except Exception:
        display_name = ""
    short_ref = subnet_id[-12:] if len(subnet_id) > 12 else subnet_id
    signing = artifact_signing_public_identity()
    return {
        "schema": "adaos.application.publisher_context.v1",
        "publisher_ref": subnet_ref,
        "display_name": display_name or f"Publisher {short_ref}",
        "subnet_short_ref": short_ref,
        "home_zone": zone_id,
        "release_key_ref": signing["release_key_ref"],
        "release_key_fingerprint": signing["key_id"],
        "release_key_algorithm": signing["algorithm"],
        "release_key_issuer": signing["issuer"],
        "trust_relation": "local",
    }


def production_webspace_id(webspace_id: str) -> str:
    from adaos.services.workspaces.relations import WebspaceRelationshipRegistry

    return WebspaceRelationshipRegistry.from_context().resolve_production_host(webspace_id)


def _sync_local_trial_home(application_id: str, *, webspace_id: str) -> dict[str, Any]:
    """Project an admitted local Beta as an installed, pinned Home application."""

    from adaos.sdk.applications import _sync_home_installation

    return _sync_home_installation(
        application_id,
        installed=True,
        webspace_id=webspace_id,
    )


def _with_release_setup_contract(envelope, runtime):
    from adaos.services.applications.release_setup import with_release_setup_contract
    return with_release_setup_contract(envelope, runtime)


def place_local_trial(
    candidate_id: str,
    *,
    webspace_id: str,
    actor_ref: str,
    beta_data_source: str | None = None,
    acknowledge_beta_data_reset: bool = False,
    application_id: str | None = None,
) -> dict[str, Any]:
    """Compatibility adapter; Core owns exact Trial/data admission."""
    from adaos.services.applications.local_runtime import prepare_local_trial
    candidate = projects.get_candidate(candidate_id)["candidate"]
    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    runtime = NativeTrialRuntime._resolve_immutable(_ctx(), candidate_id, candidate["release_digest"])
    if application_id is not None:
        application = _application_service().store.get_application(application_id)
        if application.legacy_project_id != runtime.project_id:
            raise ValueError('Candidate source belongs to another existing Application')
    else:
        application = _ensure_application_for_project(runtime.project_id, actor_ref=actor_ref)
    publisher = publisher_context()
    result = prepare_local_trial(_ctx(), application.application_id, candidate_id,
        webspace_id=webspace_id, actor_ref=actor_ref, subnet_ref=publisher["publisher_ref"],
        capability="applications.develop", beta_data_source=beta_data_source,
        acknowledge_beta_data_reset=acknowledge_beta_data_reset)
    if result.get("status") != "superseded_runtime_selection":
        result["home"] = _sync_local_trial_home(application.application_id, webspace_id=webspace_id)
        result["runtime_refresh"] = _refresh_application_placements(application.application_id, webspace_id=webspace_id)
    return result


def _refresh_application_placements(application_id: str, *, webspace_id: str = "desktop") -> dict[str, Any]:
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.applications.materialization import request_materialization
    updates = ComponentUpdateService(state_dir=_state_dir())
    # Page metadata must observe the selected release before materialization.
    # Opening the notifications panel is not a prerequisite for Beta acceptance.
    updates.reconcile_local_trials(webspace_id, application_id=application_id)
    # A committed cutover is acknowledged immediately. Core's durable queue
    # converges all placements and prioritizes the caller. Synchronous nested
    # HTTP over offline rooms could return "Trial retained" AFTER Workspace
    # commit, and tied publication latency to the number of historical rooms.
    return request_materialization(_ctx(), application_id, webspace_ids=(webspace_id,))


def abort_local_trial_preparation(candidate_id: str, *, release_digest: str, actor_ref: str) -> dict[str, Any]:
    """Compatibility adapter to the Core recovery authority."""
    from adaos.services.applications.lifecycle_recovery import abort_local_trial_preparation as recover
    return recover(_ctx(), candidate_id, release_digest=release_digest, actor_ref=actor_ref,
                   subnet_ref=_local_subnet_ref(), capability="applications.recover")


def retire_failed_local_publication_preflight(candidate_id: str, *, release_digest: str, actor_ref: str) -> dict[str, Any]:
    """Compatibility adapter to the Core recovery authority."""
    from adaos.services.applications.lifecycle_recovery import retire_failed_local_publication_preflight as recover
    return recover(_ctx(), candidate_id, release_digest=release_digest, actor_ref=actor_ref,
                   subnet_ref=_local_subnet_ref(), capability="applications.recover")


def refresh_placement(webspace_id: str) -> dict[str, Any]:
    """Refresh derived room state through its owner, without changing navigation."""
    import requests

    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token

    base = resolve_control_base_url(prefer_local=True)
    with requests.Session() as session:
        session.trust_env = False
        try:
            response = session.post(f"{base.rstrip('/')}/api/node/yjs/webspaces/{webspace_id}/refresh",
                headers={"X-AdaOS-Token": resolve_control_token(base_url=base)}, timeout=30)
        except requests.Timeout:
            return {"ok": False, "error": "webspace_rebuild_timeout", "materialization": {"ready": False}}
        response.raise_for_status()
        result = response.json()
        # Builder records the owner's reason and request ID and reconciles
        # transient room rebuilds independently of a committed publication.
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise ValueError("Invalid desktop refresh receipt")
        return result


def _finalize_local_application_channel(application_id: str, candidate_id: str, *,
                                        release_digest: str, actor_ref: str) -> dict[str, Any]:
    """Join local Workspace acceptance to the same exact Stable channel as Finalize."""
    service = _application_service()
    application = service.store.get_application(application_id)
    channels = service.store.get_channels(application_id).get("channels") or {}
    if channels.get("stable") == release_digest:
        return {"status": "already_finalized", "release_digest": release_digest}
    result = _promote_stable_effect(application_id, candidate_id,
        expected_stable_digest=channels.get("stable"), actor_ref=actor_ref,
        subnet_ref=application.publisher_ref, expected_revision=application.revision)
    if (not result.get("ok", True) or result.get("error")
            or service.store.get_channels(application_id).get("channels", {}).get("stable") != release_digest):
        raise ValueError("Exact Application Stable channel is not confirmed; recover this publication")
    return result


def accept_local_trial(application_id: str, *, webspace_id: str, candidate_id: str,
                       candidate_digest: str, actor_ref: str) -> dict[str, Any]:
    """Compatibility facade to Core's exact selected-Candidate acceptance."""
    from adaos.services.applications.candidate_acceptance import accept_selected_candidate

    publisher = _local_subnet_ref()
    _admit_builder_mutation("promote_stable", application_id,
        subnet_ref=publisher, capability="applications.publish")
    return accept_selected_candidate(_ctx(), application_id, webspace_id=webspace_id,
        candidate_id=candidate_id, candidate_digest=candidate_digest,
        actor_ref=actor_ref, subnet_ref=publisher)


def _promote_local_trial_final_verification(
    management: ApplicationAccessManagementService,
    *,
    application_id: str,
    webspace_id: str | None,
    candidate_id: str,
    candidate_digest: str,
    release_digest: str,
    actor_ref: str,
    allow_completed: bool = False,
    candidate_release=None,
) -> dict[str, Any]:
    """Qualify the exact healthy Trial review for publication admission."""

    from adaos.services.applications.trial_runtime import NativeTrialRuntime
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    runtime = NativeTrialRuntime.resolve(_ctx(), candidate_id, release_digest)
    activation = TrialActivationStore(
        _state_dir() / "artifact_pipeline/trial-activations"
    ).load(candidate_id)
    from adaos.services.applications.publication_readiness import (
        PublicationPreconditionFailed, verify_trial_publication,
    )
    if runtime.project_id != management.applications.store.get_application(application_id).legacy_project_id:
        raise PublicationPreconditionFailed("TrialIdentityMismatch")
    lock_digest = verify_trial_publication(
        management.applications.store, activation or {}, application_id=application_id,
        webspace_id=webspace_id, candidate_id=candidate_id, package_digest=candidate_digest,
        release_digest=release_digest, allow_completed=allow_completed,
    )
    evidence_ref = (
        f"release:trial-runtime:{candidate_id}#"
        f"{lock_digest.removeprefix('sha256:')}"
    )
    return management.promote_trial_verification_for_publication(
        application_id,
        release_digest=release_digest,
        publication_evidence=evidence_ref,
        actor_ref=actor_ref,
        candidate_release=candidate_release,
    )


def place_local_stable(application_id: str, *, webspace_id: str, candidate_id: str,
                       candidate_digest: str, actor_ref: str,
                       publication_result: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Compatibility facade to Core's verified Workspace adoption."""
    from adaos.services.applications.workspace_adoption import adopt_published_workspace

    if production_webspace_id(webspace_id) != webspace_id:
        raise ValueError("Stable placement requires a production Webspace")
    publisher = _local_subnet_ref()
    _admit_builder_mutation("promote_stable", application_id,
        subnet_ref=publisher, capability="applications.publish")
    service = _application_service()
    selection = service.store.get_runtime_selection(webspace_id, application_id)
    if publication_result is not None:
        receipt = dict(publication_result)
        if (not receipt.get("ok", True) or receipt.get("error")
                or receipt.get("candidate_id") != candidate_id
                or receipt.get("package_digest") != candidate_digest
                or receipt.get("release_digest") != selection.release_digest):
            raise ValueError("The exact Candidate has not been accepted into Workspace")
    return adopt_published_workspace(_ctx(), application_id,
        candidate_id=candidate_id, package_digest=candidate_digest,
        release_digest=selection.release_digest, webspace_id=webspace_id,
        actor_ref=actor_ref, subnet_ref=publisher, capability="applications.publish",
        management=ApplicationAccessManagementService(service))


def open_trial_placement(candidate_id: str, *, webspace_id: str, scenario_id: str) -> dict[str, Any]:
    """Ask the running room owner to open an already admitted production Trial."""
    import requests

    from adaos.apps.cli.active_control import resolve_control_base_url, resolve_control_token
    from adaos.services.applications.lifecycle import trial_launcher_blocker
    from adaos.services.applications.runtime_selection import addressed_scenario_release_observation

    release = addressed_scenario_release_observation(_ctx(), webspace_id, scenario_id, observe_admission=True)
    if (release is None or release.release.accepted_candidate_id != candidate_id
            or release.admission_fact is None or trial_launcher_blocker(release.admission_fact)):
        raise ValueError("Trial placement is not the selected Application release")
    base = resolve_control_base_url(prefer_local=True)
    with requests.Session() as session:
        session.trust_env = False
        response = session.post(f"{base.rstrip('/')}/api/node/yjs/webspaces/{webspace_id}/scenario",
            headers={"X-AdaOS-Token": resolve_control_token(base_url=base)},
            json={"scenario_id": scenario_id, "set_home": False,
                  "expected_application_id": release.authority.application_id,
                  "expected_release_digest": release.authority.release_digest,
                  "request_source": "builder.trial.placement", "wait_for_rebuild": False}, timeout=30)
        response.raise_for_status()
        return response.json()


def _create_application_effect(
    application_id: str,
    *,
    title: str,
    summary: str,
    template: str,
    visibility: str,
    actor_ref: str,
    subnet_ref: str,
    expected_revision: int,
    publisher: Mapping[str, Any],
    protection: Mapping[str, Any] | None,
    kind: str,
    owner_application_id: str | None,
    existing_project_digest: str | None = None,
) -> Mapping[str, Any]:
    from adaos.sdk.developer import compositions

    service = _application_service()
    try:
        existing = service.store.get_application(application_id)
    except FileNotFoundError:
        existing = None
    project: Mapping[str, Any] | None = None
    if existing_project_digest is not None:
        project = compositions.get(application_id)
        if project["manifest_digest"] != existing_project_digest:
            raise ValueError("Project changed before Application registration")
    elif existing is None:
        try:
            project = compositions.get(application_id)
        except compositions.ProjectCompositionNotFound:
            pass
    expected_entrypoints = (
        tuple(existing.entrypoints)
        if existing is not None
        else _project_application_entrypoints(project)
        if project is not None
        else ({"entrypoint_id": "main", "presentation_ref": f"scenario:{application_id}"},)
    )
    if existing is not None:
        expected_identity = (
            existing.revision == 1
            and expected_revision == 0
            and existing.legacy_project_id == application_id
            and existing.publisher_ref == subnet_ref
            and existing.slug == application_id
            and existing.visibility == visibility
            and existing.kind == kind
            and existing.owner_application_id == owner_application_id
            and existing.display.get("title") == title.strip()
            and existing.display.get("summary") == (summary.strip() or None)
            and tuple(existing.entrypoints) == expected_entrypoints
            and dict(existing.protection) == dict(Application(
                application_id=application_id,
                legacy_project_id=application_id,
                publisher_ref=subnet_ref,
                slug=application_id,
                display={"title": title, "summary": summary},
                visibility=visibility,  # type: ignore[arg-type]
                kind=kind,  # type: ignore[arg-type]
                owner_application_id=owner_application_id,
                entrypoints=expected_entrypoints,
                publisher={key: publisher[key] for key in (
                    "publisher_ref", "display_name", "subnet_short_ref", "release_key_ref",
                    "release_key_fingerprint", "home_zone", "trust_relation",
                )},
                protection=dict(protection or {}),
            ).protection)
        )
        if not expected_identity:
            raise ValueError("Application already exists with another identity or revision")
        return {"ok": True, "duplicate": True, "application": existing.to_dict()}
    if expected_revision != 0:
        raise ValueError("new Application expected_revision must be zero")
    if project is not None:
        composition = {"ok": True, "project": project, "created_component": False}
    else:
        composition = compositions.create_with_primary_component(
            application_id,
            kind="scenario",
            component_id=application_id,
            template=template,
            title=title,
            description=summary,
            entrypoints=(
                {
                    "id": "main",
                    "presentation": f"scenario:{application_id}",
                    "default": True,
                    "bindings": {},
                },
            ),
            compatibility={"required_entrypoints": ["main"]},
            actor=actor_ref,
        )
    application = Application(
        application_id=application_id,
        legacy_project_id=application_id,
        publisher_ref=subnet_ref,
        slug=application_id,
        display={"title": title, "summary": summary},
        visibility=visibility,  # type: ignore[arg-type]
        kind=kind,  # type: ignore[arg-type]
        owner_application_id=owner_application_id,
        entrypoints=expected_entrypoints,
        publisher={
            key: publisher[key]
            for key in (
                "publisher_ref",
                "display_name",
                "subnet_short_ref",
                "release_key_ref",
                "release_key_fingerprint",
                "home_zone",
                "trust_relation",
            )
        },
        protection=dict(protection or {}),
    )
    saved = service.register(application, expected_revision=0)
    return {"ok": True, "application": saved.to_dict(), "composition": composition}


def create_application(
    application_id: str,
    *,
    title: str,
    summary: str,
    template: str = "empty",
    visibility: str = "private",
    kind: str = "application",
    owner_application_id: str | None = None,
    protection: Mapping[str, Any] | None = None,
    source_webspace_id: str = "desktop",
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
    existing_project_digest: str | None = None,
) -> dict[str, Any]:
    """Create a publisher-owned Application with the supplied title, brief and visibility.

    The returned durable operation has operation_id and status. On success decision_receipt has
    status=succeeded, receipt_ref=operation_id and selected_project_ref from the persisted
    result.application.legacy_project_id. Use the reviewed title and visibility='private' for a chat draft.
    A component ID or proposed slug alone is insufficient to identify its owning Project.
    An existing Project digest requires that exact source and prevents scaffolding a replacement.
    """
    publisher = publisher_context()
    if subnet_ref != publisher["publisher_ref"]:
        raise ValueError("Builder subnet does not match the local publisher identity")
    intent = {
        "title": str(title),
        "summary": str(summary),
        "template": str(template),
        "visibility": str(visibility),
        "kind": str(kind),
        "owner_application_id": str(owner_application_id or "").strip() or None,
        "publisher_key_fingerprint": publisher["release_key_fingerprint"],
        "publisher": dict(publisher),
        "protection": dict(protection or {}),
        "source_webspace_id": str(source_webspace_id or "").strip() or "desktop",
    }
    if existing_project_digest is not None:
        intent["existing_project_digest"] = existing_project_digest

    def execute() -> Mapping[str, Any]:
        return _create_application_effect(
            application_id,
            title=title,
            summary=summary,
            template=template,
            visibility=visibility,
            kind=str(kind),
            owner_application_id=(
                str(owner_application_id or "").strip() or None
            ),
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            expected_revision=expected_revision,
            publisher=publisher,
            protection=protection,
            existing_project_digest=existing_project_digest,
        )

    operation = _execute_development(
        "create",
        application_id,
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability=capability,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
        intent=intent,
        callback=execute,
    )
    saved = (operation.get("result") or {}).get("application") or {}
    if (operation.get("status") == "succeeded" and operation.get("operation_id")
            and saved.get("application_id") == application_id and saved.get("legacy_project_id")):
        return {**operation, "decision_receipt": {"status": "succeeded", "receipt_ref": operation["operation_id"],
                                                 "selected_project_ref": "project:" + saved["legacy_project_id"]}}
    return operation


def register_project_draft(project_id: str, *, primary_ref: str, source_webspace_id: str) -> dict[str, Any]:
    """Complete an explicit Project creation before handing it to Builder chat."""
    from adaos.sdk import access

    access.require("applications.develop")
    project = compositions.get(project_id)
    primary = [entry["ref"] for entry in project["components"]["owned"] if entry.get("role") == "primary"]
    owner = compositions.project_for_component(primary_ref)
    if primary != [primary_ref] or not owner or owner["id"] != project_id or owner["primary_ref"] != primary_ref:
        raise ValueError("The Project no longer owns the selected primary component")

    application = _application_for_project(project_id)
    subnet_ref = _local_subnet_ref()
    if application is not None:
        if application.publisher_ref != subnet_ref or application.lifecycle != "active":
            raise PermissionError("The local publisher cannot develop this Application")
        return {"status": "succeeded", "application_id": application.application_id}

    caller = access.caller()
    invocation = access.invocation() or {}
    if not caller or not invocation.get("idempotency_key"):
        raise PermissionError("Project draft registration requires an authenticated creation request")
    catalog = project["catalog"]
    operation = create_application(
        project_id,
        title=str(catalog.get("title") or project_id).strip()[:160],
        summary=str(catalog.get("description") or "").strip()[:500],
        source_webspace_id=source_webspace_id,
        actor_ref=f"{caller['kind']}:{caller['id']}",
        subnet_ref=subnet_ref,
        capability="applications.develop",
        expected_revision=0,
        idempotency_key=f"project-draft:{invocation['idempotency_key']}",
        existing_project_digest=project["manifest_digest"],
    )
    return {"status": operation["status"], "application_id": project_id, "operation_id": operation["operation_id"]}


def _delete_application_development_effect(
    application_id: str,
    *,
    expected_revision: int,
    project_id: str,
    manifest_digest: str,
    primary_ref: str,
    owned_refs: Sequence[str],
) -> Mapping[str, Any]:
    from adaos.sdk.developer import compositions, projects

    service = _application_service()
    try:
        application = service.store.get_application(application_id)
    except FileNotFoundError:
        application = None
    if application is not None:
        if application.protection.get("system_application"):
            raise ValueError("system Application development cannot be deleted")
        if application.legacy_project_id != project_id:
            raise ValueError("Application DEV Project identity changed")
        definition = service.store.delete_unpublished_application(
            application_id,
            expected_revision=expected_revision,
        )
    else:
        definition = {
            "ok": True,
            "application_id": application_id,
            "definition_removed": True,
            "duplicate": True,
        }

    try:
        project = compositions.get(project_id)
    except (FileNotFoundError, compositions.ProjectCompositionNotFound):
        project = None
    if project is not None:
        observed_refs = [
            str(item.get("ref") or "").strip()
            for item in project.get("components", {}).get("owned", ())
        ]
        if observed_refs != list(owned_refs):
            raise ValueError("Application DEV Project ownership changed")
        composition = compositions.delete(
            project_id,
            expected_manifest_digest=manifest_digest,
            expected_primary_ref=primary_ref,
        )
    else:
        composition = {
            "ok": True,
            "project_id": project_id,
            "local_removed": True,
            "duplicate": True,
        }

    components = []
    for ref in owned_refs:
        kind, separator, component_id = str(ref).partition(":")
        if separator != ":" or kind not in {"skill", "scenario"} or not component_id:
            raise ValueError("Application DEV Project contains an unsupported owned component")
        try:
            result = projects.delete(kind, component_id, remove_local=True)
        except (FileNotFoundError, projects.ProjectNotFoundError):
            result = {
                "ok": True,
                "kind": kind,
                "project_id": component_id,
                "local_removed": True,
                "duplicate": True,
            }
        components.append(result)
    return {
        "ok": True,
        "application_id": application_id,
        "definition": definition,
        "project": composition,
        "components": components,
    }


def delete_application_development(
    application_id: str,
    *,
    expected_manifest_digest: str,
    expected_primary_ref: str,
    confirmed: bool,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    if confirmed is not True:
        raise ValueError("explicit deletion confirmation is required")
    application = _application(application_id, expected_revision)
    if application.protection.get("system_application"):
        raise ValueError("system Application development cannot be deleted")
    snapshot = _development_project_snapshot(application)
    if snapshot["manifest_digest"] != str(expected_manifest_digest or "").strip():
        raise ValueError("Application DEV Project changed since confirmation")
    if snapshot["primary_ref"] != str(expected_primary_ref or "").strip():
        raise ValueError("Application DEV primary component changed since confirmation")
    intent = {
        **snapshot,
        "confirmed": True,
    }

    def execute() -> Mapping[str, Any]:
        return _delete_application_development_effect(
            application_id,
            expected_revision=expected_revision,
            project_id=str(snapshot["project_id"]),
            manifest_digest=str(snapshot["manifest_digest"]),
            primary_ref=str(snapshot["primary_ref"]),
            owned_refs=tuple(snapshot["owned_refs"]),
        )

    return _execute_development(
        "delete",
        application_id,
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability=capability,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
        intent=intent,
        callback=execute,
    )


def _update_application_metadata_effect(
    application_id: str,
    *,
    title: str,
    summary: str,
    categories: Sequence[str],
    expected_revision: int,
) -> Mapping[str, Any]:
    service = _application_service()
    application = service.store.get_application(application_id)
    updated = replace(
        application,
        display={
            **dict(application.display),
            "title": str(title),
            "summary": str(summary),
            "categories": [str(item) for item in categories],
        },
        revision=application.revision + 1,
        updated_at=utc_now(),
    )
    if application.revision == expected_revision + 1:
        if dict(application.display) != dict(updated.display):
            raise ValueError(
                "Application revision advanced with different catalog metadata"
            )
        return {"ok": True, "duplicate": True, "application": application.to_dict()}
    if application.revision != expected_revision:
        raise ValueError(
            f"Application revision conflict: expected {expected_revision}, "
            f"observed {application.revision}"
        )
    saved = service.register(updated, expected_revision=expected_revision)
    return {"ok": True, "application": saved.to_dict()}


def update_application_metadata(
    application_id: str,
    *,
    title: str,
    summary: str,
    categories: Sequence[str] = (),
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    intent = {
        "title": str(title),
        "summary": str(summary),
        "categories": [str(item) for item in categories],
    }

    def execute() -> Mapping[str, Any]:
        return _update_application_metadata_effect(
            application_id,
            title=str(intent["title"]),
            summary=str(intent["summary"]),
            categories=tuple(intent["categories"]),
            expected_revision=expected_revision,
        )

    return _execute_development(
        "update_metadata",
        application_id,
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability=capability,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
        intent=intent,
        callback=execute,
    )


def materialize_application(
    application_id: str,
    *,
    revision: str,
    source_webspace_id: str = "desktop",
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    intent = {"revision": revision, "source_webspace_id": source_webspace_id}

    def execute() -> Mapping[str, Any]:
        from . import preview

        application = _application(application_id, expected_revision)
        scenario_id = _primary_scenario(application)
        ready = preview.ensure(
            source_webspace_id,
            active_draft_id=scenario_id,
            runtime_scenario_id=scenario_id,
            wait_for_rebuild=True,
        )
        result = preview.materialize_revision(
            webspace_id=preview.dev_webspace_id(source_webspace_id),
            scenario_id=scenario_id,
            revision=str(revision or "").strip() or None,
            preview_stage="prototype",
            preview_label=f"proto: {scenario_id}",
        )
        return {"ok": bool(result.get("ok", True)), "preview": ready, "materialization": result}

    return _execute_development(
        "materialize", application_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
        capability=capability, expected_revision=expected_revision,
        idempotency_key=idempotency_key, intent=intent, callback=execute,
    )


def preview_development(
    application_id: str,
    *,
    source_webspace_id: str = "desktop",
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    intent = {"source_webspace_id": source_webspace_id, "stage": "development"}

    def execute() -> Mapping[str, Any]:
        from . import preview

        application = _application(application_id, expected_revision)
        return preview.select_project(
            "scenario",
            _primary_scenario(application),
            source_webspace_id=source_webspace_id,
            ensure_ready=True,
            wait_for_rebuild=True,
        )

    return _execute_development(
        "preview", application_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
        capability=capability, expected_revision=expected_revision,
        idempotency_key=idempotency_key, intent=intent, callback=execute,
    )


def create_trial(
    application_id: str,
    *,
    source_webspace_id: str = "desktop",
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
    permission_decision: bool | Mapping[str, Any] | None = None,
    verification_evidence: Mapping[str, Any] | None = None,
    source_checkpoint: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    # Observe an exact request before reading a later DEV/workflow generation.
    # The coordinator still checks complete authority/intent and owns unknown
    # outcomes; this cannot silently restart an interrupted operation.
    _admit_builder_mutation('create_trial', application_id, subnet_ref=subnet_ref, capability=capability)
    prior = _coordinator().find_idempotency(idempotency_key)
    if prior is not None:
        retained = prior.get('intent') or {}
        decision = dict(permission_decision) if isinstance(permission_decision, Mapping) else permission_decision
        if (retained.get('source_webspace_id') != source_webspace_id
                or retained.get('permission_decision') != decision
                or retained.get('source_checkpoint') != source_checkpoint
                or (verification_evidence is not None and retained.get('verification_evidence') != dict(verification_evidence))):
            raise ValueError('Trial request key names another source, target or decision')
        return _execute_development('create_trial', application_id, actor_ref=actor_ref,
            subnet_ref=subnet_ref, capability=capability, expected_revision=expected_revision,
            idempotency_key=idempotency_key, intent=retained,
            callback=lambda: _replay_development_operation(prior))
    application = _application(application_id, expected_revision)
    resolved_verification_evidence = (
        dict(verification_evidence)
        if isinstance(verification_evidence, Mapping) and verification_evidence
        else None
    )
    if source_checkpoint is not None:
        from .source_trials import checkpoint_identity
        source_checkpoint = checkpoint_identity(source_checkpoint)
        if resolved_verification_evidence is None:
            raise ValueError('Source Trial requires explicit frozen-source verification evidence')
    if resolved_verification_evidence is None:
        from . import automation

        resolved_verification_evidence = automation.trial_verification_evidence(
            object_type="scenario",
            object_id=_primary_scenario(application),
            webspace_id=source_webspace_id,
        )
        if resolved_verification_evidence.get("ok") is not True:
            raise ValueError(
                "Builder Trial verification evidence is unavailable: "
                + str(
                    resolved_verification_evidence.get("reason")
                    or resolved_verification_evidence.get("status")
                    or "unknown"
                )
            )
    intent = {
        "source_webspace_id": source_webspace_id,
        "permission_decision": (
            dict(permission_decision)
            if isinstance(permission_decision, Mapping)
            else permission_decision
        ),
        "verification_evidence": resolved_verification_evidence,
    }
    if source_checkpoint is not None:
        intent['source_checkpoint'] = dict(source_checkpoint)
    else:
        from . import workflow
        state = workflow.get_state('scenario', _primary_scenario(application))
        intent['workflow_basis'] = json.loads(json.dumps({key: state.get(key) for key in
            ('change', 'change_set', 'delivery', 'automation', 'prototype')}))

    def execute() -> Mapping[str, Any]:
        application = _application(application_id, expected_revision)
        if source_checkpoint is not None:
            from .source_trials import prepare_source_trial
            return prepare_source_trial(application, source_checkpoint=source_checkpoint,
                verification_evidence=resolved_verification_evidence, source_webspace_id=source_webspace_id,
                actor_ref=actor_ref, idempotency_key=idempotency_key, permission_decision=permission_decision)
        from . import lifecycle
        return lifecycle.prepare_trial(
            "scenario",
            _primary_scenario(application),
            actor=actor_ref,
            idempotency_key=idempotency_key,
            source_webspace_id=source_webspace_id,
            publication_project_ref=f"project:{application.legacy_project_id}",
            permission_decision=permission_decision,
            verification_evidence=resolved_verification_evidence,
            application_id=application.application_id,
            _workflow_basis=intent['workflow_basis'],
        )

    return _execute_development(
        "create_trial", application_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
        capability=capability, expected_revision=expected_revision,
        idempotency_key=idempotency_key, intent=intent, callback=execute,
    )


def decide_trial(
    application_id: str,
    *,
    accepted: bool,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    intent = {"accepted": bool(accepted)}

    def execute() -> Mapping[str, Any]:
        from . import lifecycle

        application = _application(application_id, expected_revision)
        return lifecycle.decide_trial(
            "scenario", _primary_scenario(application), accepted=accepted,
            actor=actor_ref, idempotency_key=idempotency_key,
        )

    return _execute_development(
        "decide_trial", application_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
        capability=capability, expected_revision=expected_revision,
        idempotency_key=idempotency_key, intent=intent, callback=execute,
    )


def _complete_prerelease_publication(application_id: str, result: Mapping[str, Any], *, subnet_ref: str,
                                    release_notes: str = "") -> dict[str, Any]:
    """A Beta is published only after its installable catalog is sealed too."""
    completed = dict(result)
    release_digest = str((completed.get("release") or {}).get("release_digest") or "")
    if not release_digest:
        raise ValueError("prerelease publication did not return its exact release")
    completed["registry_publication"] = StableSourceProjectionService(
        _application_service(), publisher=get_stable_source_publisher()).publish(
            application_id, release_digest, publisher_ref=subnet_ref,
            release_notes=release_notes, require_application_catalog=True, channel="prerelease")
    return completed


def list_publication_reports(application_id: str) -> list[dict[str, Any]]:
    from adaos.sdk.applications import _admit_active_skill_capability

    _admit_active_skill_capability("applications.publish")
    return get_development_report_service().publication_reports(application_id)


def _publish_trial(
    application_id: str,
    candidate_id: str,
    *,
    mode: str,
    expected_prerelease_digest: str | None,
    addresses_report_ids: Sequence[str],
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
    release_notes: str = "",
    queue: bool = False,
    source_webspace_id: str = "desktop",
) -> dict[str, Any]:
    if not isinstance(release_notes, str) or len(release_notes) > 20_000:
        raise ValueError('release_notes must be text of at most 20000 characters')
    action = "publish_prerelease" if mode == "prerelease" else "publish_trial"
    bounded_reports = tuple(sorted({str(item).strip() for item in addresses_report_ids if str(item).strip()}))
    if len(bounded_reports) > 200:
        raise ValueError("addresses_report_ids exceeds 200 items")
    intent = {
        "candidate_id": candidate_id,
        "mode": mode,
        "expected_prerelease_digest": expected_prerelease_digest,
        "addresses_report_ids": list(bounded_reports),
    }
    if release_notes:
        intent['release_notes'] = release_notes
    if queue:
        # A queued acknowledgement also confirms the exact runtime review scope.
        _application(application_id, expected_revision)
        intent["source_webspace_id"] = source_webspace_id

    def execute() -> Mapping[str, Any]:
        application = _application(application_id, expected_revision)
        if application.publisher_ref != subnet_ref:
            raise ValueError("only the local Application publisher may publish a Trial")
        result = _distribution_service().publish_trial(
            application_id,
            candidate_id,
            publisher_ref=subnet_ref,
            mode=mode,
            expected_prerelease_digest=expected_prerelease_digest,
            addresses_report_ids=bounded_reports,
            **({"release_notes": release_notes} if mode == "prerelease" else {}),
        )
        if mode == "prerelease":
            result = _complete_prerelease_publication(application_id, result, subnet_ref=subnet_ref,
                release_notes=release_notes)
        return result

    return _execute_development(
        action, application_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
        capability=capability, expected_revision=expected_revision,
        idempotency_key=idempotency_key, intent=intent, callback=execute, queue=queue,
    )


def publish_link_trial(
    application_id: str,
    candidate_id: str,
    *,
    addresses_report_ids: Sequence[str] = (),
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    return _publish_trial(
        application_id, candidate_id, mode="link_only", expected_prerelease_digest=None,
        addresses_report_ids=addresses_report_ids, actor_ref=actor_ref,
        subnet_ref=subnet_ref, capability=capability,
        expected_revision=expected_revision, idempotency_key=idempotency_key,
    )


def publish_prerelease(
    application_id: str,
    candidate_id: str,
    *,
    expected_prerelease_digest: str | None,
    addresses_report_ids: Sequence[str] = (),
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
    release_notes: str = "",
    queue: bool = False,
    source_webspace_id: str = "desktop",
) -> dict[str, Any]:
    return _publish_trial(
        application_id, candidate_id, mode="prerelease",
        expected_prerelease_digest=expected_prerelease_digest,
        addresses_report_ids=addresses_report_ids, actor_ref=actor_ref,
        subnet_ref=subnet_ref, capability=capability,
        expected_revision=expected_revision, idempotency_key=idempotency_key,
        release_notes=release_notes, queue=queue, source_webspace_id=source_webspace_id,
    )


def _reconcile_promoted_project_runtime(
    distribution,
    *,
    application_id: str,
    candidate_id: str,
    candidate,
    actor_ref: str,
) -> dict[str, Any] | None:
    """Adopt an exact Project promotion into the lagging Application plane.

    Project publication and Application distribution are deliberately separate
    authorities.  A crash or an older publication path can therefore leave the
    accepted Project release active in Workspace while the Application still
    selects its previous stable release.  Recovery is safe only when all three
    immutable observations agree: the accepted ApplicationRelease, the
    completed TrialActivation, and the active WorkspaceLock.
    """

    from adaos.domain.artifact_release import WorkspaceLock
    from adaos.services.artifact_pipeline.trial_activation import TrialActivationStore

    if not (
        distribution.project_release_is_current(candidate_id)
        or _completed_project_promotion_is_current(candidate_id, candidate)
    ):
        return None
    try:
        release = distribution.applications.store.get_release(
            application_id, candidate.release_digest
        )
    except FileNotFoundError:
        return None
    if release.accepted_candidate_id != candidate_id:
        raise ValueError(
            "Active Project release is not bound to the accepted Application Candidate"
        )

    activation = TrialActivationStore(
        _state_dir() / "artifact_pipeline/trial-activations"
    ).load(candidate_id)
    identity = dict(activation.get("candidate_ref") or {})
    target = dict(activation.get("target") or {})
    health = dict(activation.get("health_evidence") or {})
    binding = dict(activation.get("runtime_binding") or {})
    trial_webspace_id = str(target.get("webspace_id") or "").strip()
    if (
        activation.get("status") not in {"active", "completed"}
        or identity.get("candidate_id") != candidate_id
        or identity.get("release_digest") != candidate.release_digest
        or identity.get("package_digest") != candidate.package_digest
        or health.get("status") != "passed"
        or binding.get("authority") != "immutable_candidate"
        or not trial_webspace_id
    ):
        raise ValueError(
            "Completed exact Trial evidence is required for Application recovery"
        )

    lock_path = Path(_ctx().paths.workspace_dir()) / ".adaos/workspace.lock.json"
    if not lock_path.is_file():
        raise ValueError("Active WorkspaceLock is unavailable for Application recovery")
    lock = WorkspaceLock.from_mapping(json.loads(lock_path.read_text(encoding="utf-8")))
    trial_lock_digest = str(binding.get("workspace_lock_digest") or "").strip()
    promotion_lock_digest = _completed_project_promotion_lock_digest(
        candidate_id, candidate
    )
    observed_lock_digest = str(lock.to_dict().get("lock_digest") or "").strip()
    expected_lock_digests = {
        value for value in (trial_lock_digest, promotion_lock_digest) if value
    }
    if not expected_lock_digests or observed_lock_digest not in expected_lock_digests:
        raise ValueError(
            "Active WorkspaceLock differs from the accepted Trial and Project promotion"
        )

    store = distribution.applications.store
    cut = store.read_application_runtime_channel(application_id)
    edition = cut.selected_edition
    from adaos.services.applications.publication_attempts import current_publication_channel_review
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
    reviewed = current_publication_channel_review(application_id, candidate_id)
    if (reviewed is not None and not cut.matches_review(reviewed.placements, reviewed.review_payload())
            and not (edition and edition.source == "stable_installation"
                     and edition.release_digest == candidate.release_digest)):
        raise PublicationPreconditionFailed("ReviewedApplicationChannelChanged")
    if edition is None and (cut.edition_revision or cut.placements_revision):
        raise ValueError("Completed promotion cannot revive a retired Application channel")
    if (edition is not None and edition.source != "stable_installation"
            and (edition.source, edition.runtime_root_ref, edition.release_digest) != (
                "local_trial", f"trial:{candidate_id}", candidate.release_digest)):
        raise ValueError("Application recovery cannot replace a different selected Trial")
    # Activation target is provenance for an existing edition. A deleted
    # origin room neither blocks logical recovery nor gets recreated.
    webspace_id = (trial_webspace_id if edition and cut.placement(trial_webspace_id) else
                   production_webspace_id(trial_webspace_id) if edition is None else None)
    installation = distribution.applications.reconcile_workspace_installation(
        application_id, candidate.release_digest, lock
    )
    from adaos.services.applications.cbs import ApplicationCBSService
    from adaos.services.applications.cbs_admission import (
        NativeApplicationCBSAdmissionService,
    )

    application_ref = f"application:{application_id}"
    semantic_source = ApplicationCBSService(_state_dir()).inspect_requirement_source(
        application_ref,
        project_release_digest=candidate.release_digest,
    )
    native_admission = NativeApplicationCBSAdmissionService(
        _state_dir()
    ).find_by_project_release(
        candidate.release_digest,
        application_ref=application_ref,
    )
    if semantic_source is not None and native_admission is None:
        raise ValueError(
            "Application runtime recovery requires exact native CBS admission"
        )
    native_activation = None
    if native_admission is not None:
        native_activation = (
            distribution.applications.reconcile_native_runtime_selection(
                application_id=application_id,
                release_digest=candidate.release_digest,
                admission=native_admission,
                webspace_id=webspace_id or "",
                actor_ref=actor_ref,
                subnet_ref=release.publisher_ref,
                allow_exact_trial_transition=True,
                expected_channel=cut.review_payload(),
            )
        )
        if native_activation.get("status") not in {"activated", "current"}:
            raise ValueError(
                "Native CBS admission did not activate the stable runtime"
            )
    elif edition is not None:
        if (edition.source, edition.release_digest, edition.runtime_root_ref) != (
                "stable_installation", candidate.release_digest, "workspace"):
            distribution.applications.reconcile_installed_runtime_edition(
                application_id, candidate.release_digest, expected_channel=cut.review_payload(),
                actor_ref=actor_ref, subnet_ref=release.publisher_ref,
                allow_exact_trial_transition=True)
    else:
        distribution.applications.select_runtime(
            webspace_id=webspace_id,
            application_id=application_id,
            source="stable_installation",
            release_digest=candidate.release_digest,
            runtime_root_ref="workspace",
            expected_revision=0,
            actor_ref=actor_ref,
            subnet_ref=release.publisher_ref,
            capability="applications.apply",
            expected_channel=cut.review_payload(),
        )
    observed = store.read_application_runtime_channel(application_id)
    edition = observed.selected_edition
    if edition is None or (edition.source, edition.release_digest, edition.runtime_root_ref) != (
            "stable_installation", candidate.release_digest, "workspace"):
        raise ValueError("Exact completed Project edition is not reconciled")
    selection = observed.placement(webspace_id) if webspace_id else None
    return {
        "status": "native_cbs_reconciled" if native_admission is not None else "reconciled",
        "candidate_id": candidate_id,
        "release_digest": candidate.release_digest,
        "workspace_lock_digest": observed_lock_digest,
        "installation_revision": installation.revision,
        "runtime_selection_revision": selection.revision if selection else None,
        "webspace_id": selection.webspace_id if selection else None,
        "selected_edition": edition.to_dict(),
        "runtime_channel_cut": observed.review_payload(),
        "native_cbs_activation": native_activation,
        "admission_digest": (
            native_admission.get("admission_digest")
            if native_admission is not None
            else None
        ),
    }


def _completed_project_promotion_lock_digest(
    candidate_id: str, candidate
) -> str | None:
    """Observe the exact durable Project promotion after a Root restart.

    The shared channel is normally the preferred observation.  A completed
    Project promotion can, however, already have committed Workspace and then
    become temporarily invisible through a restarting Root repository.  Its
    journal remains admissible only when the candidate, channel receipt,
    activation receipt, and attestation binding all name the same digest.
    WorkspaceLock equality is checked again by the reconciliation step.
    """

    path = (
        _state_dir()
        / "artifact_pipeline/promotions"
        / f"{candidate_id}.json"
    )
    if not path.is_file():
        return None
    try:
        operation = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    receipts = dict(operation.get("receipts") or {})
    channel = dict((receipts.get("channel_moved") or {}).get("pointer") or {})
    activation = dict(receipts.get("workspace_activated") or {})
    binding = dict(operation.get("attestation_binding") or {})
    attestation_set = dict(binding.get("attestation_set") or {})
    exact = bool(
        operation.get("schema") == "adaos.artifact.promotion_operation.v1"
        and operation.get("status") == "completed"
        and operation.get("phase") == "completed"
        and operation.get("candidate_id") == candidate_id
        and operation.get("project_id") == candidate.project_id
        and operation.get("release_digest") == candidate.release_digest
        and channel.get("project_id") == candidate.project_id
        and channel.get("channel") == "stable"
        and channel.get("release_digest") == candidate.release_digest
        and activation.get("lock_digest")
        and binding.get("status") == "completed"
        and attestation_set.get("project_id") == candidate.project_id
        and attestation_set.get("release_digest") == candidate.release_digest
    )
    return str(activation.get("lock_digest") or "").strip() if exact else None


def _completed_project_promotion_is_current(
    candidate_id: str, candidate
) -> bool:
    return bool(_completed_project_promotion_lock_digest(candidate_id, candidate))


def _carry_forward_unchanged_access_verification(
    management: ApplicationAccessManagementService,
    distribution,
    *,
    application_id: str,
    candidate,
    candidate_release,
    actor_ref: str,
) -> dict[str, Any]:
    """Rebind passed access evidence when the permission contract is unchanged."""

    previous_release = distribution.applications.store.get_release(
        application_id, candidate.base_release_digest
    )
    if (
        previous_release.permission_profile.digest
        != candidate_release.permission_profile.digest
    ):
        raise ApplicationAccessError(
            "Project-only recovery cannot carry access verification across permission drift"
        )
    previous_reports = [
        item
        for item in management.list_verification_reports(application_id)
        if item.get("release_digest") == candidate.base_release_digest
        and item.get("overall") == "passed"
        and item.get("permission_profile_digest")
        == candidate_release.permission_profile.digest
    ]
    if not previous_reports:
        raise ApplicationAccessError(
            "Project-only recovery requires passed verification for the exact base permission contract"
        )
    selected = sorted(
        previous_reports,
        key=lambda item: (
            item.get("release_scope") == "publication",
            str(item.get("created_at") or ""),
        ),
        reverse=True,
    )[0]
    validation_refs = tuple(
        sorted(
            {
                str(ref).strip()
                for evidence in candidate.validation_evidence
                if evidence.get("status") == "passed"
                for ref in evidence.get("refs") or ()
                if str(ref).strip()
            }
        )
    )
    frozen_refs = {
        'source-validation:' + str(source['receipt_digest'])
        for evidence in candidate.validation_evidence
        if evidence.get('status') == 'passed'
        and isinstance(source := evidence.get('source_validation'), Mapping)
        and source.get('status') == 'passed'
        and (evidence.get('source_custody') or {}).get('commit') == candidate.source_ref.revision
        and source.get('source_snapshot_digest') == (evidence.get('source_custody') or {}).get('snapshot_digest')
        and re.fullmatch(r'sha256:[0-9a-f]{64}', str(source.get('receipt_digest') or ''))
    }
    validation_refs = tuple(sorted(set(validation_refs) | frozen_refs))
    if not validation_refs:
        raise ApplicationAccessError(
            "Project-only recovery requires passed exact Candidate validation evidence"
        )
    prior_ref = f"verification:{selected['report_digest']}"
    verification = management.final_verification(
        application_id,
        release_digest=candidate.release_digest,
        source_commit=candidate.source_ref.revision,
        observed_capabilities=candidate_release.permission_profile.flat_permissions,
        inferred_capabilities=(),
        regression_evidence=validation_refs,
        access_matrix_evidence=(prior_ref + "#access-matrix",),
        pending_action_evidence=(prior_ref + "#pending-action-fallback",),
        audit_evidence=(prior_ref + "#auditability",),
        disclosure_evidence=(prior_ref + "#external-effects-disclosure",),
        redaction_evidence=(prior_ref + "#secret-redaction",),
        release_scope="trial",
        actor_ref=actor_ref,
        candidate_release=candidate_release,
    )
    if verification.get("publication_allowed") is not True:
        raise ApplicationAccessError(
            "Carried-forward Application Final Verification did not pass"
        )
    return {
        "status": "carried_forward",
        "base_release_digest": candidate.base_release_digest,
        "base_report_digest": selected["report_digest"],
        "candidate_report_digest": verification["report"]["report_digest"],
        "permission_profile_digest": candidate_release.permission_profile.digest,
        "validation_refs": list(validation_refs),
    }


def _promote_stable_effect(
    application_id: str,
    candidate_id: str,
    *,
    expected_stable_digest: str | None,
    actor_ref: str,
    subnet_ref: str,
    expected_revision: int,
) -> Mapping[str, Any]:
    """Run complete Candidate publication for both initial calls and recovery."""

    application = _application(application_id, expected_revision)
    if application.publisher_ref != subnet_ref:
        raise ValueError("only the local Application publisher may promote stable")
    distribution = _distribution_service()
    candidate = distribution.candidates.load(candidate_id)
    if getattr(candidate, "verification_source_ref", None) is not None or getattr(candidate, "source_ref", None) is not None:
        blocker = candidate_publication_blocker(candidate, _state_dir())
        if blocker is not None:
            return blocker
    management = ApplicationAccessManagementService(distribution.applications)
    channels = (
        distribution.applications.store.get_channels(application_id).get(
            "channels"
        )
        or {}
    )
    project_release_is_current = distribution.project_release_is_current(candidate_id)
    project_promotion_is_current = (
        project_release_is_current
        or _completed_project_promotion_is_current(candidate_id, candidate)
    )
    from adaos.services.applications.publication_attempts import current_publication_channel_review
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed
    store = distribution.applications.store
    def exact_edition(snapshot):
        edition = snapshot.selected_edition
        return edition if (edition and edition.release_digest == candidate.release_digest
            and (edition.source, edition.runtime_root_ref) in {
                ("local_trial", f"trial:{candidate_id}"), ("stable_installation", "workspace")}) else None

    cut = store.read_application_runtime_channel(application_id)
    trial_selection = exact_edition(cut)
    reviewed = current_publication_channel_review(application_id, candidate_id)
    committed_exact = bool(project_promotion_is_current and trial_selection
                           and trial_selection.source == "stable_installation")
    if not committed_exact and (
            reviewed is not None and not cut.matches_review(reviewed.placements, reviewed.review_payload())
            or reviewed is None and cut.selected_edition is not None and not cut.placements):
        raise PublicationPreconditionFailed("ReviewedApplicationChannelChanged")
    runtime_reconciliation = None
    access_verification_recovery = None
    recovery_publication_verification = None
    recovery_trial_publication = None
    if trial_selection is None:
        runtime_reconciliation = _reconcile_promoted_project_runtime(
            distribution,
            application_id=application_id,
            candidate_id=candidate_id,
            candidate=candidate,
            actor_ref=actor_ref,
        )
        trial_selection = exact_edition(store.read_application_runtime_channel(application_id))
    if trial_selection is None and project_promotion_is_current:
        from adaos.services.artifact_pipeline.trial_activation import (
            TrialActivationStore,
        )

        activation = TrialActivationStore(
            _state_dir() / "artifact_pipeline/trial-activations"
        ).load(candidate_id)
        recovery_webspace_id = str(
            (activation.get("target") or {}).get("webspace_id") or ""
        ).strip()
        if not recovery_webspace_id:
            raise ValueError(
                "Completed Trial target is unavailable for Application recovery"
            )
        candidate_release = distribution.candidate_release_projection(
            application_id,
            candidate_id,
            publisher_ref=subnet_ref,
        )
        candidate_reports = [
            item
            for item in management.list_verification_reports(application_id)
            if item.get("release_digest") == candidate.release_digest
            and item.get("overall") == "passed"
            and item.get("release_scope") in {"trial", "publication"}
        ]
        if not candidate_reports:
            access_verification_recovery = (
                _carry_forward_unchanged_access_verification(
                    management,
                    distribution,
                    application_id=application_id,
                    candidate=candidate,
                    candidate_release=candidate_release,
                    actor_ref=actor_ref,
                )
            )
        recovery_publication_verification = (
            _promote_local_trial_final_verification(
                management,
                application_id=application_id,
                webspace_id=None,
                candidate_id=candidate_id,
                candidate_digest=candidate.package_digest,
                release_digest=candidate.release_digest,
                actor_ref=actor_ref,
                allow_completed=True,
                candidate_release=candidate_release,
            )
        )
        recovery_trial_publication = distribution.publish_trial(
            application_id,
            candidate_id,
            publisher_ref=subnet_ref,
            mode="link_only",
            for_stabilization=True,
        )
        runtime_reconciliation = _reconcile_promoted_project_runtime(
            distribution,
            application_id=application_id,
            candidate_id=candidate_id,
            candidate=candidate,
            actor_ref=actor_ref,
        )
        trial_selection = exact_edition(store.read_application_runtime_channel(application_id))
    if trial_selection is None:
        raise ValueError(
            "Application stable promotion requires an exact selected RuntimeEdition"
        )
    publication_verification = (
        recovery_publication_verification
        or _promote_local_trial_final_verification(
            management,
            application_id=application_id,
            webspace_id=None,
            candidate_id=candidate_id,
            candidate_digest=candidate.package_digest,
            release_digest=candidate.release_digest,
            actor_ref=actor_ref,
            allow_completed=True,
        )
    )
    # A Builder Candidate initially exists only in the publisher's local
    # release cache.  Project publication is what uploads its immutable
    # closure, attestations and exact attestation-set binding.  Application
    # distribution intentionally verifies those remote facts, so Finalize
    # must establish them before it creates the link/prerelease projection.
    if project_release_is_current:
        project_publication = {
            "ok": True,
            "status": "already_promoted",
            "completed_via": "exact_project_channel_observation",
            "candidate_id": candidate_id,
            "release_digest": candidate.release_digest,
            "package_digest": candidate.package_digest,
        }
    else:
        project_publication = projects.promote_candidate(
            candidate_id,
            permission_decision={
                "approved": True,
                "actor": actor_ref,
                "actor_type": "user",
                "approval_id": f"application:{application_id}:{candidate_id}:stable",
            },
        )
    project_status = str(project_publication.get("status") or "").strip().lower()
    if project_status == "stale" or project_publication.get("error"):
        raise ValueError(
            "Application stable promotion could not publish the exact Project "
            f"Candidate: {project_status or project_publication.get('error')}"
        )

    promoted = distribution.promote_stable(
        application_id,
        candidate_id,
        publisher_ref=subnet_ref,
        expected_stable_digest=expected_stable_digest,
        local_stabilization=True,
    )
    return {
        **dict(promoted),
        "publication_verification": dict(publication_verification),
        "project_publication": dict(project_publication),
        "trial_publication": recovery_trial_publication,
        "visibility_transition": None,
        "runtime_reconciliation": runtime_reconciliation,
        "access_verification_recovery": access_verification_recovery,
    }


def promote_stable(
    application_id: str,
    candidate_id: str,
    *,
    expected_stable_digest: str | None,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    intent = {"candidate_id": candidate_id, "expected_stable_digest": expected_stable_digest}

    def execute() -> Mapping[str, Any]:
        return _promote_stable_effect(
            application_id,
            candidate_id,
            expected_stable_digest=expected_stable_digest,
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            expected_revision=expected_revision,
        )

    return _execute_development(
        "promote_stable", application_id, actor_ref=actor_ref, subnet_ref=subnet_ref,
        capability=capability, expected_revision=expected_revision,
        idempotency_key=idempotency_key, intent=intent, callback=execute,
    )


def publish_stable_source(
    application_id: str,
    release_digest: str,
    *,
    release_notes: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict[str, Any]:
    if len(str(release_notes)) > 20_000:
        raise ValueError("release_notes exceeds 20000 characters")
    intent = {"release_digest": release_digest, "release_notes": str(release_notes)}

    def execute() -> Mapping[str, Any]:
        _application(application_id, expected_revision)
        return StableSourceProjectionService(
            _application_service(), publisher=get_stable_source_publisher()
        ).publish(
            application_id,
            release_digest,
            publisher_ref=subnet_ref,
            release_notes=release_notes,
        )

    return _execute_development(
        "publish_stable_source", application_id, actor_ref=actor_ref,
        subnet_ref=subnet_ref, capability=capability,
        expected_revision=expected_revision, idempotency_key=idempotency_key,
        intent=intent, callback=execute,
    )


def _publish_to_registry_effect(
    application_id: str,
    release_digest: str,
    *,
    release_notes: str,
    subnet_ref: str,
    expected_revision: int,
) -> Mapping[str, Any]:
    """Make one publisher-owned stable Application public and project it.

    The visibility transition is deliberately resumable.  If publication loses
    its response after the Application became public, recovery observes the
    exact next revision and retries only the idempotent registry projection.
    """

    from adaos.services.applications.development import publication_stage

    publication_stage("testing")
    service = _application_service()
    application = service.store.get_application(application_id)
    if application.publisher_ref != subnet_ref:
        raise ValueError("only the local Application publisher may publish to registry")
    channels = service.store.get_channels(application_id).get("channels") or {}
    if channels.get("stable") != release_digest:
        raise ValueError("source projection requires the exact current stable release")
    if not allows_public_application_release(application_id, application.legacy_project_id):
        raise ValueError("This Application is private-only")
    release = service.store.get_release(application_id, release_digest)
    if release.project_release.project_id != application.legacy_project_id:
        raise ValueError("exact Application release does not match Application identity")
    desired_entrypoints = _release_application_entrypoints(release)
    if application.visibility == "public":
        if application.revision not in {expected_revision, expected_revision + 1}:
            raise ValueError(
                f"Application revision conflict: expected {expected_revision} or "
                f"{expected_revision + 1}, observed {application.revision}"
            )
        if application.revision == expected_revision + 1:
            if application.entrypoints != desired_entrypoints:
                raise ValueError(
                    "resumed public Application revision does not match exact release entrypoints"
                )
        elif application.entrypoints != desired_entrypoints:
            application = service.register(
                replace(
                    application,
                    entrypoints=desired_entrypoints,
                    revision=application.revision + 1,
                    updated_at=utc_now(),
                ),
                expected_revision=expected_revision,
            )
    else:
        if application.revision != expected_revision:
            raise ValueError(
                f"Application revision conflict: expected {expected_revision}, "
                f"observed {application.revision}"
            )
        application = service.register(
            replace(
                application,
                visibility="public",
                entrypoints=desired_entrypoints,
                revision=application.revision + 1,
                updated_at=utc_now(),
            ),
            expected_revision=expected_revision,
        )
    receipt = StableSourceProjectionService(
        service, publisher=get_stable_source_publisher()
    ).publish(
        application_id,
        release_digest,
        publisher_ref=subnet_ref,
        release_notes=release_notes,
        require_application_catalog=True,
    )
    publication_stage("confirming")
    return {
        "ok": True,
        "application": application.to_dict(),
        "registry_publication": receipt,
    }


def publish_to_registry(
    application_id: str,
    release_digest: str,
    *,
    release_notes: str,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    expected_revision: int,
    idempotency_key: str,
    queue: bool = False,
) -> dict[str, Any]:
    """Publish one exact stable Application and its portable CBS projection."""
    if not allows_public_application_release(application_id):
        raise ValueError("This Application is private-only")
    if len(str(release_notes)) > 20_000:
        raise ValueError("release_notes exceeds 20000 characters")
    intent = {"release_digest": release_digest, "release_notes": str(release_notes)}

    def execute() -> Mapping[str, Any]:
        return _publish_to_registry_effect(
            application_id,
            release_digest,
            release_notes=release_notes,
            subnet_ref=subnet_ref,
            expected_revision=expected_revision,
        )

    return _execute_development(
        "publish_to_registry", application_id, actor_ref=actor_ref,
        subnet_ref=subnet_ref, capability=capability,
        expected_revision=expected_revision, idempotency_key=idempotency_key,
        intent=intent, callback=execute, queue=queue,
    )


def _replay_development_operation(operation: Mapping[str, Any]) -> Mapping[str, Any]:
    action = str(operation.get("action") or "")
    application_id = str(operation.get("application_id") or "")
    actor_ref = str(operation.get("actor_ref") or "")
    subnet_ref = str(operation.get("subnet_ref") or "")
    expected_revision = int(operation.get("expected_revision") or 0)
    idempotency_key = str(operation.get("idempotency_key") or "")
    raw_intent = operation.get("intent")
    if not application_id or not isinstance(raw_intent, Mapping):
        raise ValueError("stored Application development intent is invalid")
    intent = dict(raw_intent)

    if action == "create":
        current_publisher = publisher_context()
        stored_publisher = intent.get("publisher")
        publisher = (
            dict(stored_publisher)
            if isinstance(stored_publisher, Mapping)
            else current_publisher
        )
        if (
            publisher.get("publisher_ref") != subnet_ref
            or publisher.get("release_key_fingerprint")
            != intent.get("publisher_key_fingerprint")
        ):
            raise ValueError("stored publisher identity no longer matches the create intent")
        return _create_application_effect(
            application_id,
            title=str(intent.get("title") or ""),
            summary=str(intent.get("summary") or ""),
            template=str(intent.get("template") or "empty"),
            visibility=str(intent.get("visibility") or "private"),
            kind=str(intent.get("kind") or "application"),
            owner_application_id=(
                str(intent.get("owner_application_id") or "").strip() or None
            ),
            actor_ref=actor_ref,
            subnet_ref=subnet_ref,
            expected_revision=expected_revision,
            publisher=publisher,
            protection=(
                dict(intent["protection"])
                if isinstance(intent.get("protection"), Mapping)
                else None
            ),
            existing_project_digest=intent.get("existing_project_digest"),
        )
    if action == "update_metadata":
        return _update_application_metadata_effect(
            application_id,
            title=str(intent.get("title") or ""),
            summary=str(intent.get("summary") or ""),
            categories=tuple(intent.get("categories") or ()),
            expected_revision=expected_revision,
        )
    if action == "delete":
        return _delete_application_development_effect(
            application_id,
            expected_revision=expected_revision,
            project_id=str(intent.get("project_id") or ""),
            manifest_digest=str(intent.get("manifest_digest") or ""),
            primary_ref=str(intent.get("primary_ref") or ""),
            owned_refs=tuple(intent.get("owned_refs") or ()),
        )
    if action in {"materialize", "preview"}:
        from . import preview

        application = _application(application_id, expected_revision)
        scenario_id = _primary_scenario(application)
        source_webspace_id = str(intent.get("source_webspace_id") or "desktop")
        if action == "preview":
            return preview.select_project(
                "scenario",
                scenario_id,
                source_webspace_id=source_webspace_id,
                ensure_ready=True,
                wait_for_rebuild=True,
            )
        ready = preview.ensure(
            source_webspace_id,
            active_draft_id=scenario_id,
            runtime_scenario_id=scenario_id,
            wait_for_rebuild=True,
        )
        result = preview.materialize_revision(
            webspace_id=preview.dev_webspace_id(source_webspace_id),
            scenario_id=scenario_id,
            revision=str(intent.get("revision") or "").strip() or None,
            preview_stage="prototype",
            preview_label=f"proto: {scenario_id}",
        )
        return {
            "ok": bool(result.get("ok", True)),
            "preview": ready,
            "materialization": result,
        }
    if action in {"create_trial", "decide_trial"}:
        application = _application(application_id, expected_revision)
        if action == 'create_trial' and intent.get('source_checkpoint') is not None:
            from .source_trials import prepare_source_trial
            decision = intent.get('permission_decision')
            if operation.get('source_trial_permission') and operation.get('source_trial_review'):
                decision = {**operation['source_trial_permission'], **operation['source_trial_review']}
            return prepare_source_trial(application, source_checkpoint=intent['source_checkpoint'],
                verification_evidence=intent.get('verification_evidence'),
                source_webspace_id=str(intent.get('source_webspace_id') or 'desktop'),
                actor_ref=actor_ref, idempotency_key=idempotency_key,
                permission_decision=decision)
        from . import lifecycle
        scenario_id = _primary_scenario(application)
        if action == "create_trial":
            verification_evidence = (
                dict(intent["verification_evidence"])
                if isinstance(intent.get("verification_evidence"), Mapping)
                and intent.get("verification_evidence")
                else None
            )
            if verification_evidence is None:
                from . import automation

                verification_evidence = automation.trial_verification_evidence(
                    object_type="scenario",
                    object_id=scenario_id,
                    webspace_id=str(
                        intent.get("source_webspace_id") or "desktop"
                    ),
                )
                if verification_evidence.get("ok") is not True:
                    raise ValueError(
                        "Builder Trial verification evidence is unavailable: "
                        + str(
                            verification_evidence.get("reason")
                            or verification_evidence.get("status")
                            or "unknown"
                        )
                    )
            permission = intent.get("permission_decision")
            if operation.get("source_trial_permission") and operation.get("source_trial_review"):
                permission = {**operation["source_trial_permission"], **operation["source_trial_review"]}
            return lifecycle.prepare_trial(
                "scenario",
                scenario_id,
                actor=actor_ref,
                idempotency_key=idempotency_key,
                source_webspace_id=str(intent.get("source_webspace_id") or "desktop"),
                publication_project_ref=f"project:{application.legacy_project_id}",
                application_id=application.application_id,
                _workflow_basis=intent.get('workflow_basis'),
                permission_decision=permission if isinstance(permission, (bool, Mapping)) else None,
                verification_evidence=verification_evidence,
            )
        return lifecycle.decide_trial(
            "scenario",
            scenario_id,
            accepted=bool(intent.get("accepted")),
            actor=actor_ref,
            idempotency_key=idempotency_key,
        )
    if action in {"publish_trial", "publish_prerelease", "promote_stable"}:
        if action == "publish_prerelease":
            # A later confirmed local Stable acceptance supersedes an older
            # Beta publication request for those same immutable bytes. Closing
            # that original request must not advertise Stable as a new Beta.
            service = _application_service()
            current = service.store.get_application(application_id)
            if current.publisher_ref != subnet_ref:
                raise ValueError("only the local Application publisher may recover publication")
            from adaos.services.artifact_pipeline.candidates import CandidateStore
            candidate = CandidateStore(_state_dir() / "artifact_pipeline/candidates").load(str(intent.get("candidate_id") or ""))
            try:
                installed = service.store.get_installation(application_id)
            except FileNotFoundError:
                installed = None
            if (installed is not None and installed.status == "active"
                    and installed.installed_release_digest == candidate.release_digest
                    and candidate.project_id == current.legacy_project_id):
                release = service.store.get_release(application_id, candidate.release_digest)
                channels = service.store.get_channels(application_id).get("channels") or {}
                if (channels.get("stable") == candidate.release_digest
                        and release.accepted_candidate_id == candidate.candidate_id):
                    return {"ok": True, "status": "superseded", "reason": "beta_accepted_as_stable",
                            "application_id": application_id, "release_digest": candidate.release_digest}
        application = _application(application_id, expected_revision)
        if application.publisher_ref != subnet_ref:
            raise ValueError("only the local Application publisher may recover publication")
        distribution = _distribution_service()
        candidate_id = str(intent.get("candidate_id") or "")
        if action == "publish_prerelease" and operation.get("queued_for_core"):
            from adaos.services.applications.access_management import ApplicationAccessError
            from adaos.services.applications.development import publication_stage
            from adaos.services.applications.publication_readiness import (
                PublicationPreconditionFailed, verify_candidate_publication_tests,
            )
            from adaos.services.applications.trial_runtime import reviewed_beta_runtime

            try:
                verify_candidate_access(application.legacy_project_id, candidate_id,
                    evidence={"release_scope": "publication"}, actor_ref=actor_ref,
                    application_id=application_id, publication_webspace_id=intent.get("source_webspace_id"))
            except ApplicationAccessError as exc:
                raise PublicationPreconditionFailed("PublicationVerificationRequired") from exc
            publication_stage("testing")
            try:
                with reviewed_beta_runtime(_ctx(), candidate_id, candidate.release_digest):
                    verify_candidate_publication_tests(_ctx(), candidate)
            except PublicationPreconditionFailed as exc:
                if exc.code not in {"CandidateTestsFailed", "CandidateTestPlanMissing", "CandidateTestSourceUnavailable"}:
                    raise
                from adaos.services.applications.publication_followup import record_test_qualification_ticket

                try:
                    ticket = record_test_qualification_ticket(_state_dir(), project_id=candidate.project_id,
                        application_id=application_id, version=candidate.version, operation_id=operation["operation_id"],
                        input_digest=candidate.release_digest, failure={"code": exc.code, **exc.evidence},
                        effects_started=bool(operation.get("effects_started")), candidate_id=candidate_id,
                        source="applications.development.publish_prerelease")
                except (OSError, ValueError, RuntimeError):
                    raise exc
                raise PublicationPreconditionFailed(exc.code, evidence={
                    **exc.evidence, "development_ticket_id": ticket,
                }) from exc
            publication_stage("publishing")
        try:
            distribution.reconcile(candidate_id)
        except FileNotFoundError:
            pass
        if action == "promote_stable":
            return _promote_stable_effect(
                application_id,
                candidate_id,
                expected_stable_digest=(
                    str(intent.get("expected_stable_digest") or "").strip() or None
                ),
                actor_ref=actor_ref,
                subnet_ref=subnet_ref,
                expected_revision=expected_revision,
            )
        result = distribution.publish_trial(
            application_id,
            candidate_id,
            publisher_ref=subnet_ref,
            mode=str(intent.get("mode") or "link_only"),
            expected_prerelease_digest=(
                str(intent.get("expected_prerelease_digest") or "").strip() or None
            ),
            addresses_report_ids=tuple(intent.get("addresses_report_ids") or ()),
            **({"release_notes": str(intent.get("release_notes") or "")} if action == "publish_prerelease" else {}),
        )
        if action == "publish_prerelease":
            from adaos.services.applications.development import publication_stage
            publication_stage("confirming")
            result = _complete_prerelease_publication(application_id, result, subnet_ref=subnet_ref,
                release_notes=str(intent.get('release_notes') or ''))
        return result
    if action == "publish_stable_source":
        _application(application_id, expected_revision)
        return StableSourceProjectionService(
            _application_service(), publisher=get_stable_source_publisher()
        ).publish(
            application_id,
            str(intent.get("release_digest") or ""),
            publisher_ref=subnet_ref,
            release_notes=str(intent.get("release_notes") or ""),
        )
    if action == "publish_to_registry":
        return _publish_to_registry_effect(
            application_id,
            str(intent.get("release_digest") or ""),
            release_notes=str(intent.get("release_notes") or ""),
            subnet_ref=subnet_ref,
            expected_revision=expected_revision,
        )
    raise ValueError(f"unsupported stored Application development action: {action}")


def reconcile_development_operation(
    operation_id: str,
    *,
    actor_ref: str,
    subnet_ref: str,
    capability: str,
    queue: bool = False,
) -> dict[str, Any]:
    coordinator = _coordinator()
    operation = coordinator.get(operation_id)
    _admit_builder_mutation(
        "recover",
        str(operation.get("application_id") or ""),
        subnet_ref=subnet_ref,
        capability=capability,
    )
    if queue:
        return coordinator.queue_publication_recovery(
            operation_id, actor_ref=actor_ref, subnet_ref=subnet_ref, capability=capability)
    return coordinator.recover(
        operation_id,
        actor_ref=actor_ref,
        subnet_ref=subnet_ref,
        capability=capability,
        callback=_replay_development_operation,
    )


def get_development_operation(operation_id: str | None = None, *,
                              application_id: str | None = None,
                              idempotency_key: str | None = None) -> dict[str, Any] | None:
    if bool(operation_id) == bool(idempotency_key):
        raise ValueError("provide an operation id or an exact request idempotency key")
    if idempotency_key and not application_id:
        raise ValueError("application_id is required to observe an exact request")
    operation = (_coordinator().get(operation_id) if operation_id
                 else _coordinator().find_idempotency(idempotency_key))
    if operation is not None and application_id and operation["application_id"] != application_id:
        raise ValueError("development operation belongs to another Application")
    return operation


def list_development_operations(application_id: str | None = None) -> list[dict[str, Any]]:
    return _coordinator().list(application_id)


__all__ = [
    "get_work_plan",
    "get_conversation_context",
    "list_planning_applications",
    "change_work_plan",
    "compare_editions",
    "read_edition_source",
    "abort_local_trial_preparation",
    "accept_local_trial",
    "production_webspace_id",
    "project_access_contract",
    "place_local_trial",
    "place_local_stable",
    "refresh_placement",
    "retire_failed_local_publication_preflight",
    "open_trial_placement",
    "create_application",
    "delete_application_development",
    "create_trial",
    "decide_trial",
    "get_development_operation",
    "list_development_operations",
    "materialize_application",
    "preview_development",
    "promote_stable",
    "publish_link_trial",
    "publish_prerelease",
    "list_publication_reports",
    "publish_to_registry",
    "publish_stable_source",
    "publisher_context",
    "reconcile_development_operation",
    "update_application_metadata",
    "verify_candidate_access",
]
