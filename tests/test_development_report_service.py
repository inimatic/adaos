from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from jsonschema import validate

from adaos.domain.application import Application, ApplicationInstallation, ApplicationRelease
from adaos.domain.artifact_release import ArtifactPackageRef, ArtifactSourceRef, ProjectRelease
from adaos.services.applications.development_reports import DevelopmentReportService
from adaos.services.applications.report_directory import SubnetKeyDirectoryAuthority, SubnetKeyDirectoryClient
from adaos.services.applications.report_keys import SubnetPurposeKeyStore
from adaos.services.applications.report_relay import DurableDevelopmentReportRelay
from adaos.services.applications.report_triage import DevelopmentReportTriageService
from adaos.services.applications.store import ApplicationStore
from adaos.services.builder.work_plans import BuilderWorkPlans
from adaos.services.builder.workspace import BuilderWorkspaceService
from adaos.services.development_tickets import DevelopmentTicketService


DIGEST_A = "sha256:" + "a" * 64
DIGEST_B = "sha256:" + "b" * 64
DIGEST_C = "sha256:" + "c" * 64


def test_acceptance_status_delivery_is_deferred_without_rolling_back_local_acceptance() -> None:
    service = object.__new__(DevelopmentReportService)
    service._next_event = lambda _report, **_: {"status": "accepted"}

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("directory unavailable")

    service._send_status = unavailable

    result = service._best_effort_acceptance_status(
        SimpleNamespace(report_id="report.deferred")
    )

    assert result == {
        "status_delivery": {
            "status": "deferred",
            "retryable": True,
            "error_type": "RuntimeError",
        }
    }


def _application() -> Application:
    return Application(
        application_id="app_recipes", legacy_project_id="recipes", publisher_ref="subnet:publisher",
        slug="recipes", display={"title": "Recipes", "summary": "Recipes"}, visibility="public",
        entrypoints=({"entrypoint_id": "main", "presentation_ref": "scenario:recipes"},),
        publisher={"publisher_ref": "subnet:publisher", "display_name": "Publisher", "subnet_short_ref": "publisher", "release_key_ref": "release:1", "release_key_fingerprint": DIGEST_C, "home_zone": "zone_a", "trust_relation": "local"},
    )


def _release(version: str, package_digest: str, *, lifecycle: str = "stable", addresses: tuple[str, ...] = ()) -> ApplicationRelease:
    source = ArtifactSourceRef(forge="github", repository="inimatic/recipes", revision="0123456789abcdef0123456789abcdef01234567", path_scope=("scenarios/recipes/",))
    package = ArtifactPackageRef(kind="scenario", artifact_id="recipes", version=version, digest=package_digest, manifest_digest=DIGEST_C, source_ref=source)
    project = ProjectRelease(project_id="recipes", version=version, source_ref=source, components=(package,), validation_evidence=({"status": "passed"},)).seal()
    return ApplicationRelease(
        application_id="app_recipes", publisher_ref="subnet:publisher", project_release=project,
        accepted_candidate_id=f"candidate.recipes.{version}", acceptance_evidence=({"decision": "accepted"},),
        provenance_refs=(DIGEST_C,), addresses_report_ids=addresses, lifecycle=lifecycle,
    )


def _prepare_application(store: ApplicationStore, release: ApplicationRelease, *, install: bool) -> None:
    store.save_application(_application(), expected_revision=0)
    store.put_release(release)
    if install:
        store.save_installation(ApplicationInstallation(
            installation_id="installation:recipes", application_id="app_recipes",
            installed_release_digest=release.release_digest,
            component_refs=({"component_ref": "scenario:recipes", "package_digest": DIGEST_A, "lifecycle": "bound"},),
            data_policy="retain", status="active", revision=1,
        ), expected_revision=0)


def _review_accepted_intake_in_draft(tmp_path: Path, monkeypatch, report_id: str, ticket_ids: list[str]) -> None:
    """Follow the Applications result-row command through an approved development iteration."""
    plans = BuilderWorkPlans(tmp_path / "publisher", "subnet:publisher")

    def add_selected(ids, track="development"):
        return plans.command("app_recipes", track, action="add", expected_revision=0,
                             idempotency_key="intake-draft", actor="user:publisher", data={"ticket_ids": ids})

    for rejected in ([*ticket_ids, "other-ticket"], ticket_ids * 2):
        with pytest.raises(ValueError):
            add_selected(rejected)
    with pytest.raises(ValueError):
        add_selected(ticket_ids, track="maintenance")
    receipt = add_selected(ticket_ids)
    assert receipt == add_selected(ticket_ids)
    monkeypatch.setattr("adaos.services.development_tickets.current_authority_state_dir", lambda: tmp_path / "publisher")
    owner_tickets = DevelopmentTicketService()
    assert owner_tickets.planning_scope(ticket_ids[0], resolve_target=False)["project_id"] == "recipes"
    assert owner_tickets.bind_ticket_project_scope(ticket_ids[0], project_id="recipes")["ticket_id"] == ticket_ids[0]
    with pytest.raises(ValueError, match="different Project"):
        owner_tickets.bind_ticket_project_scope(ticket_ids[0], project_id="other-project")
    draft = plans.board("app_recipes")["tracks"]["development"]
    assert [card["ticket_id"] for card in draft["draft"]["cards"]] == ticket_ids
    assert draft["draft"]["cards"][0]["report_id"] == report_id
    assert draft["revision"] == 1 and not draft["iterations"] and not plans.repairs.list()
    assert draft["draft"]["cards"][0]["outcome"] == ""

    def edit_draft(action, revision, data):
        return plans.command("app_recipes", "development", action=action, expected_revision=revision,
                             idempotency_key=f"{action}-{revision}", actor="user:publisher", data=data)

    workspace = BuilderWorkspaceService(state_dir=tmp_path / "publisher", workspace_root=tmp_path / "workspace",
                                       dev_skills_root=tmp_path / "dev/skills", dev_scenarios_root=tmp_path / "dev/scenarios")
    manifest = tmp_path / "workspace/projects/recipes/project.yaml"
    manifest.parent.mkdir(parents=True)
    manifest.write_text("""schema: adaos.project.v1
kind: project
id: recipes
version: 1.0.0
profiles: []
catalog: {title: Recipes, description: Recipe imports, categories: [], tags: []}
lifecycle: {uninstall: {components: remove_if_unreferenced, runtime_data: retain, source_artifacts: retain}}
components: {owned: [{ref: 'scenario:recipes', role: primary}], dependencies: []}
entrypoints: [{id: main, presentation: 'scenario:recipes', default: true, bindings: {}}]
""", encoding="utf-8")
    monkeypatch.setattr(BuilderWorkspaceService, "from_context", classmethod(lambda cls: workspace))
    edit_draft("configure", 1, {"goal": "Repair the accepted import report", "max_tokens": 2000})
    with pytest.raises(ValueError):
        edit_draft("approve", 2, {})
    check = "A submitted recipe import opens after reconnecting."
    checks = [check, "A second open preserves the imported fields."]
    ticket = plans.tickets.get_ticket(ticket_ids[0])
    plans.tickets.requalify_builder_repair(ticket_ids[0], actor="user:publisher", reason="Confirm the import regression",
        expected_revision=ticket["revision"], expected_updated_at=ticket["updated_at"], builder_repair={
            "profile": "surgical_ui", "target_files": ["scenarios/recipes/webui.json"],
            "target_refs": ["widget:import"], "target_object_type": "scenario", "target_object_id": "recipes",
            "max_changed_files": 1, "acceptance_checks": checks})
    assert plans.board("app_recipes")["tracks"]["development"]["draft"]["cards"][0]["outcome"] == check
    edit_draft("approve", 2, {})
    approved, = plans.board("app_recipes")["tracks"]["development"]["iterations"]
    card, = approved["packages"][0]["cards"]
    assert (card["report_id"], card["outcome"], card["checks"]) == (report_id, check, checks)
    assert approved["state"] == "approved" and not plans.repairs.list()


@pytest.mark.parametrize("outcome", ["verified", "still_reproduces"])
def test_offline_report_accept_release_verify_round_trip(tmp_path: Path, monkeypatch, outcome: str) -> None:
    clock = [datetime(2026, 9, 5, 12, tzinfo=timezone.utc)]
    base_release = _release("1.0.0", DIGEST_A)
    guest_store = ApplicationStore(tmp_path / "guest")
    publisher_store = ApplicationStore(tmp_path / "publisher")
    _prepare_application(guest_store, base_release, install=True)
    _prepare_application(publisher_store, base_release, install=False)

    guest_keys = SubnetPurposeKeyStore(tmp_path / "guest", now=lambda: clock[0])
    publisher_keys = SubnetPurposeKeyStore(tmp_path / "publisher", now=lambda: clock[0])
    for store, subnet in ((guest_keys, "subnet:guest"), (publisher_keys, "subnet:publisher")):
        store.ensure_key(subnet, "message_signing")
        store.ensure_key(subnet, "message_encryption")
    authority = SubnetKeyDirectoryAuthority(tmp_path / "directory", zone_id="zone_a", now=lambda: clock[0])
    authority.publish_subnet("subnet:guest", home_zone="zone_a", keys=guest_keys.list_public("subnet:guest"))
    projection = authority.publish_subnet("subnet:publisher", home_zone="zone_a", keys=publisher_keys.list_public("subnet:publisher"))
    guest_directory = SubnetKeyDirectoryClient()
    publisher_directory = SubnetKeyDirectoryClient()
    relay_directory = SubnetKeyDirectoryClient()
    for client in (guest_directory, publisher_directory, relay_directory):
        client.update(projection)
    relay = DurableDevelopmentReportRelay(tmp_path / "root", zone_id="zone_a", directory=relay_directory, now=lambda: clock[0])
    notices = []
    guest = DevelopmentReportService(tmp_path / "guest", subnet_ref="subnet:guest", application_store=guest_store, key_store=guest_keys, directory=guest_directory, relay=relay, now=lambda: clock[0],
                                     verification_notice=lambda **notice: notices.append(notice))
    publisher = DevelopmentReportService(tmp_path / "publisher", subnet_ref="subnet:publisher", application_store=publisher_store, key_store=publisher_keys, directory=publisher_directory, relay=relay, now=lambda: clock[0])

    submitted = guest.create_report(
        application_id="app_recipes", summary="Import fails",
        details="Authorization: Bearer abcdefghijklmnopqrstuvwxyz should not enter Builder.",
        idempotency_key="report-import-1",
        reporter_ref="user:reporter",
    )
    report_id = submitted["report"]["report_id"]
    assert guest.create_report(
        application_id="app_recipes", summary="Import fails",
        details="Authorization: Bearer abcdefghijklmnopqrstuvwxyz should not enter Builder.",
        idempotency_key="report-import-1",
        reporter_ref="user:reporter",
    )["duplicate"] is True
    with pytest.raises(ValueError, match="idempotency identity collision"):
        guest.create_report(
            application_id="app_recipes", summary="Changed request",
            details="The same key must not identify changed report content.",
            idempotency_key="report-import-1",
            reporter_ref="user:reporter",
        )
    with pytest.raises(ValueError, match="unknown release"):
        guest.create_report(
            application_id="app_recipes", summary="Wrong release", details="Not installed",
            idempotency_key="wrong-release", installed_release_digest=DIGEST_C,
        )
    assert publisher.list_publisher_intakes() == []

    delivered = publisher.receive()
    assert delivered[0]["delivery_disposition"] == "accepted"
    intake = publisher.list_publisher_intakes()[0]
    assert intake["status"] == "quarantined"
    assert "Bearer abcdefghijklmnopqrstuvwxyz" not in intake["normalized_details"]
    assert publisher.ticket_service.list_tickets() == []

    guest.receive()
    assert guest.public_status(report_id)["status"] == "received"
    decisions = [
        {"report_id": report_id, "expected_revision": intake["revision"], "decision": "accept"},
        {"report_id": "report.missing", "expected_revision": 1, "decision": "accept"},
    ]
    def review():
        return publisher.review_batch("app_recipes", decisions, actor="user:publisher", idempotency_key="selection-1")

    stale = publisher.review_batch("app_recipes", [{**decisions[0], "expected_revision": intake["revision"] + 1}],
                                   actor="user:publisher", idempotency_key="stale-selection")
    assert stale["results"] == [{"ok": False, "report_id": report_id, "code": "revision_conflict",
                                 "reason": "publisher intake revision conflict", "current_revision": intake["revision"]}]
    assert not publisher.ticket_service.list_tickets()
    decision = review()
    from adaos.services.root_mcp.applications_plane import contracts
    schema = next(c.output_schema["properties"]["result"] for c in contracts() if c.id == "applications.review_development_reports")
    validate(stale, schema)
    validate(decision, schema)
    assert not decision["complete"]
    assert len(decision["results"][0]["ticket_refs"]) == 1
    assert not decision["results"][1]["ok"]
    _review_accepted_intake_in_draft(tmp_path, monkeypatch, report_id, decision["results"][0]["ticket_refs"])

    def recovered():
        inbox = publisher.publisher_inbox("app_recipes", actor="user:publisher")
        shape = next(c.output_schema["properties"]["result"] for c in contracts() if c.id == "applications.list_development_report_intakes")
        validate(inbox, shape)
        return {batch["batch_id"]: batch for batch in inbox["review_batches"]}
    original = recovered()[decision["batch_id"]]
    assert original["decisions"] == decisions and original["idempotency_key"] == "selection-1"
    assert original["results"] == decision["results"] and not original["complete"]
    assert recovered()[stale["batch_id"]]["results"][0]["current_revision"] == intake["revision"]
    assert not publisher.publisher_inbox("app_recipes", actor="user:someone-else")["review_batches"]
    with pytest.raises(ValueError, match="cursor"):
        publisher.publisher_inbox("app_recipes", actor="user:someone-else", before_batch_id=decision["batch_id"])
    with pytest.raises(ValueError, match="publisher"):
        guest.publisher_inbox("app_recipes", actor="user:publisher")
    # A worker can stop after committing the ticket and before recording its final response.
    publisher.store.mutate(lambda state: state["review_batches"][decision["batch_id"]].pop("outcomes"))
    interrupted = recovered()[decision["batch_id"]]
    assert interrupted["results"][0]["ticket_refs"] == decision["results"][0]["ticket_refs"]
    assert interrupted["results"][1]["code"] == "awaiting_result"
    # Older stores held only a fingerprint. The caller must supply the original payload to recover it.
    def older_format(state):
        batches = state["review_batches"]
        batches[decision["batch_id"]] = batches[decision["batch_id"]]["digest"]
    publisher.store.mutate(older_format)
    assert decision["batch_id"] not in recovered()
    assert review() == decision and recovered()[decision["batch_id"]]["decisions"] == decisions
    ticket = publisher.ticket_service.list_tickets()[0]
    assert ticket["metadata"]["external_development_report"]["report_id"] == report_id
    assert "Bearer abcdefghijklmnopqrstuvwxyz" not in str(ticket)
    guest.receive()
    assert guest.public_status(report_id)["status"] == "accepted"

    with pytest.raises(ValueError, match="not ready for release"):
        publisher.validate_release_addresses(
            "app_recipes", DIGEST_B, (report_id,)
        )
    publisher.set_public_status(report_id, status="planned")
    assert publisher.accept(report_id, actor="user:publisher")["duplicate"]
    assert publisher.public_status(report_id)["status"] == "planned"
    assert review() == decision
    with pytest.raises(ValueError, match="different decisions"):
        publisher.review_batch("app_recipes", decisions[:1], actor="user:publisher", idempotency_key="selection-1")
    with pytest.raises(ValueError, match="reason code"):
        publisher.set_public_status(report_id, status="deferred")
    publisher.set_public_status(report_id, status="deferred", reason_code="iteration_changed")
    guest.receive()
    assert guest.public_status(report_id)["reason_code"] == "iteration_changed"
    publisher.set_public_status(report_id, status="planned")
    validation = publisher.validate_release_addresses(
        "app_recipes", DIGEST_B, (report_id,)
    )
    assert validation["validated_report_ids"] == [report_id]
    guest.receive()
    addressed_release = _release("1.1.0", DIGEST_B, addresses=(report_id,))
    publisher_store.put_release(addressed_release)
    publisher.announce_release("app_recipes", addressed_release.release_digest)
    publisher.validate_release_addresses(
        "app_recipes", addressed_release.release_digest, (report_id,)
    )
    with pytest.raises(ValueError, match="not ready for release"):
        publisher.validate_release_addresses("app_recipes", DIGEST_C, (report_id,))
    assert guest.receive()[0]["status"] == "awaiting_release_metadata"
    assert not notices
    guest_store.put_release(addressed_release)
    guest.receive()
    guest.receive()
    assert guest.public_status(report_id)["release_digest"] == addressed_release.release_digest
    assert len(notices) == 1
    assert (notices[0]["principal_ref"], notices[0]["subnet_ref"]) == ("user:reporter", "subnet:guest")
    assert not guest.reporter_reviews("user:other")
    assert guest.reporter_reviews("user:reporter")[0]["verification"]["state"] == "install_required"

    current_installation = guest_store.get_installation("app_recipes")
    guest_store.save_installation(replace(
        current_installation, installed_release_digest=addressed_release.release_digest,
        component_refs=({"component_ref": "scenario:recipes", "package_digest": DIGEST_B, "lifecycle": "bound"},),
        revision=2,
    ), expected_revision=1)
    assert guest.reporter_reviews("user:reporter")[0]["verification"]["state"] == "ready"
    publisher_ticket_id = publisher.ticket_service.list_tickets()[0]["ticket_id"]
    publisher.ticket_service.record_resolution(
        publisher_ticket_id, actor="user:publisher", resolved_by_version="1.1.0",
        evidence_refs=[{"type": "release_verification", "id": "test-notes-import",
                        "release_digest": addressed_release.release_digest, "status": "passed"}],
    )
    with pytest.raises(PermissionError, match="another user"):
        guest.verify_release(report_id, outcome=outcome, release_digest=addressed_release.release_digest,
                             reporter_ref="user:other")
    guest.verify_release(report_id, outcome=outcome, release_digest=addressed_release.release_digest,
                         reporter_ref="user:reporter")
    assert guest.reporter_reviews("user:reporter")[0]["verification"]["state"] == "submitted"
    other_outcome = "still_reproduces" if outcome == "verified" else "verified"
    with pytest.raises(ValueError, match="another outcome"):
        guest.verify_release(report_id, outcome=other_outcome, release_digest=addressed_release.release_digest,
                             reporter_ref="user:reporter")
    publisher.receive()
    guest.receive()
    assert guest.public_status(report_id)["status"] == outcome
    publisher_ticket = publisher.ticket_service.get_ticket(publisher_ticket_id)
    assert publisher_ticket["metadata"]["development_report"]["status"] == outcome
    assert publisher_ticket["status"] == ("resolved" if outcome == "verified" else "accepted")
    assert publisher.validate_release_addresses("app_recipes", addressed_release.release_digest, (report_id,))["ok"]
    assert publisher.announce_release("app_recipes", addressed_release.release_digest)[0]["event"]["status"] == outcome

    verified = publisher.public_status(report_id)
    assert review() == decision
    assert publisher.accept(report_id, actor="user:publisher")["duplicate"]
    assert publisher.public_status(report_id) == verified
    assert len(publisher.ticket_service.list_tickets()) == 1

    guest.store.mutate(lambda state: state["events"].__setitem__(report_id, []))
    guest.request_resync(report_id, after_revision=0)
    publisher.receive()
    guest.receive()
    assert guest.public_status(report_id)["status"] == outcome


def test_receive_refreshes_signed_directory_for_new_reporter(tmp_path: Path) -> None:
    clock = [datetime(2026, 9, 5, 12, tzinfo=timezone.utc)]
    release = _release("1.0.0", DIGEST_A)
    guest_store = ApplicationStore(tmp_path / "guest")
    publisher_store = ApplicationStore(tmp_path / "publisher")
    _prepare_application(guest_store, release, install=True)
    _prepare_application(publisher_store, release, install=False)
    guest_keys = SubnetPurposeKeyStore(tmp_path / "guest", now=lambda: clock[0])
    publisher_keys = SubnetPurposeKeyStore(
        tmp_path / "publisher", now=lambda: clock[0]
    )
    for key_store, subnet in (
        (guest_keys, "subnet:guest"),
        (publisher_keys, "subnet:publisher"),
    ):
        key_store.ensure_key(subnet, "message_signing")
        key_store.ensure_key(subnet, "message_encryption")
    authority = SubnetKeyDirectoryAuthority(
        tmp_path / "directory", zone_id="zone_a", now=lambda: clock[0]
    )
    stale_projection = authority.publish_subnet(
        "subnet:publisher",
        home_zone="zone_a",
        keys=publisher_keys.list_public("subnet:publisher"),
    )
    fresh_projection = authority.publish_subnet(
        "subnet:guest",
        home_zone="zone_a",
        keys=guest_keys.list_public("subnet:guest"),
    )
    guest_directory = SubnetKeyDirectoryClient()
    guest_directory.update(fresh_projection)
    publisher_directory = SubnetKeyDirectoryClient()
    publisher_directory.update(stale_projection)
    relay_directory = SubnetKeyDirectoryClient()
    relay_directory.update(fresh_projection)
    relay = DurableDevelopmentReportRelay(
        tmp_path / "root",
        zone_id="zone_a",
        directory=relay_directory,
        now=lambda: clock[0],
    )
    guest = DevelopmentReportService(
        tmp_path / "guest",
        subnet_ref="subnet:guest",
        application_store=guest_store,
        key_store=guest_keys,
        directory=guest_directory,
        relay=relay,
        now=lambda: clock[0],
    )
    refresh_calls: list[None] = []
    publisher = DevelopmentReportService(
        tmp_path / "publisher",
        subnet_ref="subnet:publisher",
        application_store=publisher_store,
        key_store=publisher_keys,
        directory=publisher_directory,
        relay=relay,
        directory_refresher=lambda: (
            refresh_calls.append(None) or fresh_projection
        ),
        now=lambda: clock[0],
    )

    report_id = guest.create_report(
        application_id="app_recipes",
        summary="New reporter",
        details="The publisher must refresh its signed directory once.",
        idempotency_key="new-reporter-1",
    )["report"]["report_id"]

    delivered = publisher.receive()

    # One refresh admits the previously unknown sender; the second is the
    # existing fail-closed refresh before sealing the initial status event.
    assert refresh_calls == [None, None]
    assert delivered == [
        {
            "ok": True,
            "duplicate": False,
            "report_id": report_id,
            "intake_id": publisher.list_publisher_intakes()[0]["intake_id"],
            "delivery_disposition": "accepted",
        }
    ]

def test_publisher_triage_is_explainable_and_appeal_reopens_without_auto_accept(
    tmp_path: Path,
) -> None:
    clock = [datetime(2026, 9, 5, 12, tzinfo=timezone.utc)]
    release = _release("1.0.0", DIGEST_A)
    guest_store = ApplicationStore(tmp_path / "guest")
    publisher_store = ApplicationStore(tmp_path / "publisher")
    _prepare_application(guest_store, release, install=True)
    _prepare_application(publisher_store, release, install=False)
    guest_keys = SubnetPurposeKeyStore(tmp_path / "guest", now=lambda: clock[0])
    publisher_keys = SubnetPurposeKeyStore(tmp_path / "publisher", now=lambda: clock[0])
    for key_store, subnet in (
        (guest_keys, "subnet:guest"),
        (publisher_keys, "subnet:publisher"),
    ):
        key_store.ensure_key(subnet, "message_signing")
        key_store.ensure_key(subnet, "message_encryption")
    authority = SubnetKeyDirectoryAuthority(
        tmp_path / "directory", zone_id="zone_a", now=lambda: clock[0]
    )
    authority.publish_subnet(
        "subnet:guest", home_zone="zone_a", keys=guest_keys.list_public("subnet:guest")
    )
    projection = authority.publish_subnet(
        "subnet:publisher",
        home_zone="zone_a",
        keys=publisher_keys.list_public("subnet:publisher"),
    )
    guest_directory = SubnetKeyDirectoryClient()
    publisher_directory = SubnetKeyDirectoryClient()
    relay_directory = SubnetKeyDirectoryClient()
    for client in (guest_directory, publisher_directory, relay_directory):
        client.update(projection)
    relay = DurableDevelopmentReportRelay(
        tmp_path / "root", zone_id="zone_a", directory=relay_directory,
        now=lambda: clock[0],
    )
    guest = DevelopmentReportService(
        tmp_path / "guest", subnet_ref="subnet:guest", application_store=guest_store,
        key_store=guest_keys, directory=guest_directory, relay=relay, now=lambda: clock[0],
    )
    publisher = DevelopmentReportService(
        tmp_path / "publisher", subnet_ref="subnet:publisher",
        application_store=publisher_store, key_store=publisher_keys,
        directory=publisher_directory, relay=relay, now=lambda: clock[0],
    )

    first = guest.create_report(
        application_id="app_recipes", summary="CSV import fails",
        details="Importing a UTF-8 CSV file fails after selecting the recipe list.",
        idempotency_key="csv-import-1",
    )["report"]
    second = guest.create_report(
        application_id="app_recipes", summary="CSV import failure",
        details="Selecting the recipe list and importing a UTF-8 CSV file fails.",
        idempotency_key="csv-import-2",
    )["report"]
    publisher.receive(limit=10)
    guest.receive(limit=10)

    triage = DevelopmentReportTriageService(publisher, now=lambda: clock[0])
    policy = triage.privacy_policy()
    assert policy["scope"] == "publisher_local_same_application"
    assert policy["automatic_actions"] == []
    before = publisher._publisher_records(first["report_id"])[1]
    candidates = triage.duplicate_candidates(first["report_id"], threshold=0.5)
    assert candidates["authority"] == "advisory_only"
    assert candidates["candidates"][0]["report_id"] == second["report_id"]
    assert candidates["candidates"][0]["shared_terms"]
    assert publisher._publisher_records(first["report_id"])[1] == before
    history = triage.reporter_history(first["report_id"])
    assert history["report_count"] == 2
    assert history["score"] is None and history["rank"] is None

    publisher.triage(first["report_id"], outcome="declined", reason_code="not_reproduced")
    guest.receive()
    submitted = guest.submit_appeal(
        first["report_id"],
        statement="Bearer abcdefghijklmnopqrstuvwxyz was unrelated; new reproduction attached.",
        idempotency_key="appeal-csv-1",
    )
    assert "abcdefghijklmnopqrstuvwxyz" not in submitted["appeal"]["statement"]
    assert guest.submit_appeal(
        first["report_id"], statement=submitted["appeal"]["statement"],
        idempotency_key="appeal-csv-1",
    )["duplicate"] is True
    with pytest.raises(ValueError, match="appeal idempotency identity collision"):
        guest.submit_appeal(
            first["report_id"], statement="A different appeal statement.",
            idempotency_key="appeal-csv-1",
        )
    publisher.receive()
    publisher_appeal = publisher.list_appeals(first["report_id"])[0]
    assert publisher_appeal["status"] == "received"

    resolved = publisher.resolve_appeal(
        publisher_appeal["appeal_id"], resolution="corrected",
        rationale="The added reproduction corrects the earlier assessment.",
    )
    assert resolved["appeal"]["resolution"] == "corrected"
    assert publisher._publisher_records(first["report_id"])[1].status == "triaged"
    assert publisher.ticket_service.list_tickets() == []
    guest.receive(limit=10)
    assert guest.public_status(first["report_id"])["status"] == "triaged"
    assert guest.list_appeals(first["report_id"])[0]["status"] == "resolved"
    assert guest.list_appeals(first["report_id"])[0]["rationale"] == (
        "The added reproduction corrects the earlier assessment."
    )
