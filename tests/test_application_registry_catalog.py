"""Bounded catalog candidate page through the existing SDK consumer."""
from contextlib import closing
from dataclasses import replace
import json
import sqlite3
from types import SimpleNamespace

import pytest

from adaos.sdk import applications as sdk
from adaos.sdk.developer import compositions
from adaos.services.application_registry_projection import ApplicationRegistryProjection
from adaos.services.applications.registry_navigation import NavigationProjectionUnavailable
from adaos.services.applications.service import ApplicationService
from adaos.services.applications.store import ApplicationStore
from adaos.services.artifact_pipeline.storage import atomic_write_json
from test_application_registry_navigation import application, digest, installation, release, selection
from test_application_registry_projection import _project, _write_project


def ready(projection, value):
    # Fixture-only switch between the retained unprepared compatibility
    # consumer and the current indexed page over exactly the same authorities.
    with sqlite3.connect(projection.db_path) as con:
        con.execute("UPDATE application_navigation_state SET ready=? WHERE singleton=1", (value,))


@pytest.fixture
def catalog(tmp_path, monkeypatch):
    state = tmp_path / "state"
    store = ApplicationStore(state)
    projection = ApplicationRegistryProjection(state)
    public = replace(application("alpha", "alpha_screen"), visibility="public",
                     display={"title": "Straße alpha", "summary": "Public catalog"})
    private = replace(application("beta", "beta_screen"), legacy_project_id="claimed_legacy")
    trial = application("trial_app", "trial_screen")
    managed = replace(application("managed", "managed_screen"), kind="project",
                      owner_application_id="alpha")
    for value in (public, private, trial, managed):
        store.save_application(value, expected_revision=0)
    public_release = release(public, "alpha_screen")
    store.put_release(public_release)
    store.set_channel("alpha", "stable", public_release.release_digest, expected_release_digest=None)
    store.save_installation(installation(public_release), expected_revision=0)
    trial_release = release(trial, "trial_screen")
    store.put_release(trial_release)
    store.save_runtime_selection(selection(trial_release), expected_revision=0)
    private_release = release(private, "beta_screen")
    store.put_release(private_release)
    store.save_installation(installation(private_release, status="removed"), expected_revision=0)
    projects = tmp_path / "projects"
    for identity in ("alpha", "claimed_legacy", "legacy_a", "legacy_z"):
        _write_project(projects, _project(identity, f"scenario:{identity}"))
    projection.rebuild_workspace_projects(
        projects, parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes(),
    )
    projection.navigation.rebuild(store)
    service = ApplicationService(store)
    monkeypatch.setattr(sdk, "_state_dir", lambda: state)
    monkeypatch.setattr(sdk, "_service", lambda: service)
    monkeypatch.setattr(sdk, "_local_subnet_ref", lambda: "subnet:publisher")
    # Keep this proof on candidate membership and existing service hydration;
    # placement, contract-evolution and Home enrichment have their own tests.
    monkeypatch.setattr(sdk, "_enrich_application_models", lambda models, **kwargs: models)
    return store, projection, service


def identities(rows):
    return [(
        value["application"]["application_id"], value["application"].get("aggregate_backed"),
        value.get("installed"), value.get("local_beta_active"),
        (value.get("channels") or {}).get("stable"),
    ) for value in rows]


@pytest.mark.parametrize("options", [{}, {"view": "summary"}, {"view": "full", "limit": 2},
                                      {"view": "summary", "developed_only": True}])
def test_serving_sdk_catalog_waits_for_its_prepared_membership(catalog, monkeypatch, options):
    _, projection, service = catalog
    ready(projection, 0)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    monkeypatch.setattr(sdk, "_local_development_index", lambda: {"alpha": {"updated_at": "2026-12-01"}})
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("serving read expanded native catalog"))
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_unprepared"):
        sdk.list_applications(**options)


def test_serving_summary_does_not_scan_operation_history_before_preparation(catalog, monkeypatch):
    from test_application_registry_operations import operation

    store, projection, _ = catalog
    store.put_operation(operation("alpha_current", app_id="alpha"))
    previous = sdk.list_applications(view="summary", installed_only=True)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("serving read expanded operation history"))

    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        sdk.list_applications(view="summary", installed_only=True)
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        sdk.get_application("alpha", view="summary")
    assert sdk.list_system_application_summaries()

    projection.navigation.rebuild_operations(store)
    assert sdk.list_applications(view="summary", installed_only=True) == previous


def test_full_catalog_pages_hydrate_only_the_prepared_membership(catalog, monkeypatch):
    from test_application_registry_operations import operation

    store, projection, service = catalog
    for record in (
        operation("alpha_old", app_id="alpha"),
        operation("alpha_current", app_id="alpha", day=2),
        operation("beta_current", app_id="beta", day=3),
    ):
        store.put_operation(record)
    cases = (
        {"limit": 2},
        {"installed_only": True, "offset": 1, "limit": 2},
        {"available_only": True, "offset": 1, "limit": 4},
        {"catalog_only": True, "query": "STRASSE"},
        {"owner_application_id": "alpha", "limit": 1},
        {"query": "claimed_legacy"},
        {"query": "legacy_z"},
        {"owner_application_id": "alpha"},
        {"catalog_only": True},
        {"available_only": True},
    )
    ready(projection, 0)
    previous = [sdk.list_applications(view="full", include_development=False, **case) for case in cases]
    exact_previous = sdk._application_models(installed_only=False, application_id="alpha")
    assert previous[3][0]["application"]["application_id"] == "alpha"
    assert previous[4][0]["application"]["application_id"] == "managed"
    assert previous[5][0]["application"]["application_id"] == "beta"
    assert previous[6][0]["application"]["aggregate_backed"] is False
    ready(projection, 1)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        sdk.list_applications(view="full", include_development=False, limit=2)
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        sdk.get_application("alpha")
    projection.navigation.rebuild_operations(store)
    assert sdk._application_models(installed_only=False, application_id="alpha") == exact_previous
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("full page hydrated the whole catalog"))
    monkeypatch.setattr(store, "list_applications", lambda: pytest.fail("full page traversed all definitions"))
    monkeypatch.setattr(store, "list_operations", lambda **_: pytest.fail("full page loaded operations separately"))
    monkeypatch.setattr(store, "get_channels", lambda *_: pytest.fail("full page reopened a hydrated definition"))
    monkeypatch.setattr(store, "observe_application_runtime_channel",
                        lambda *_args, **_kwargs: pytest.fail("full page observed a channel separately"))
    expanded = []
    batches = []
    runtime_batches = []
    original_model = service.get_model
    original_operations = store.list_latest_operations_for_ids
    observe_runtime = store.observe_catalog_runtime_sources

    def observe(application_id, **options):
        expanded.append(application_id)
        return original_model(application_id, **options)

    def observe_operations(application_ids, *, require_addressed):
        batches.append(tuple(application_ids))
        assert require_addressed
        return original_operations(application_ids, require_addressed=True)

    def observe_runtime_batch(application_ids, sources, *, pending_application_ids):
        runtime_batches.append(application_ids)
        assert set(sources.channel_application_ids) <= set(application_ids)
        assert {item.application_id for item in sources.installations} <= set(application_ids)
        return observe_runtime(application_ids, sources, pending_application_ids=pending_application_ids)

    monkeypatch.setattr(service, "get_model", observe)
    monkeypatch.setattr(store, "list_latest_operations_for_ids", observe_operations)
    monkeypatch.setattr(store, "observe_catalog_runtime_sources", observe_runtime_batch)
    for case, expected in zip(cases, previous):
        expanded.clear()
        batches.clear()
        runtime_batches.clear()
        assert sdk.list_applications(view="full", include_development=False, **case) == expected
        assert expanded == [row["application"]["application_id"] for row in expected
                            if row["application"]["aggregate_backed"]]
        assert batches == ([tuple(expanded)] if expanded else [])
        assert runtime_batches == batches


def test_full_catalog_page_repeats_when_a_channel_enters_its_cut(catalog, monkeypatch):
    store, projection, _ = catalog
    projection.navigation.rebuild_operations(store)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    release_digest = store.get_installation("beta").installed_release_digest
    placement = selection(store.get_release("beta", release_digest))
    observe_runtime = store.observe_catalog_runtime_sources
    channel_scopes = []

    def change_after_observation(application_ids, sources, *, pending_application_ids):
        values = observe_runtime(application_ids, sources, pending_application_ids=pending_application_ids)
        assert application_ids == ("beta",)
        channel_scopes.append(sources.channel_application_ids)
        if len(channel_scopes) == 1:
            store.save_runtime_selection(placement, expected_revision=0)
        return values

    monkeypatch.setattr(store, "observe_catalog_runtime_sources", change_after_observation)
    (model,) = sdk.list_applications(query="claimed_legacy", view="full", include_development=False)
    assert model["application"]["application_id"] == "beta"
    assert model["local_beta_active"] is True
    assert model["selected_edition"]["release_digest"] == release_digest
    assert channel_scopes == [(), ("beta",)]


def test_full_catalog_page_reads_only_the_requested_authoring_states(catalog, monkeypatch):
    from adaos.services.applications.development import ApplicationDevelopmentCoordinator
    from test_application_registry_owner_operations import _publish

    store, projection, _ = catalog
    development = ApplicationDevelopmentCoordinator(store.state_dir)
    _publish(development, "alpha", "known-alpha", subnet="subnet:publisher")
    other = _publish(development, "beta", "unrelated-beta", subnet="subnet:publisher")
    projection.navigation.rebuild_operations(store)
    projection.navigation.rebuild_owner_operations(store, "authoring")
    expected = sdk._local_development_index()["alpha"]
    projection.navigation.begin_owner_operation("authoring", other)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    monkeypatch.setattr(ApplicationDevelopmentCoordinator, "summaries",
                        lambda *_, **__: pytest.fail("a pending unrelated record rebuilt the authoring view"))
    opened = []

    def enrich(models, *, development, **options):
        opened.append(development)
        return models

    monkeypatch.setattr(sdk, "_enrich_application_models", enrich)
    rows = sdk.list_applications(view="full", limit=1)
    assert [item["application"]["application_id"] for item in rows] == ["alpha"]
    assert opened == [{"alpha": expected}]


def test_full_model_reuses_its_native_channel_subscription_and_exact_release(catalog, monkeypatch):
    store, _, service = catalog
    installed = store.get_installation("alpha")
    observed = {"get_channels": [], "get_subscription": [], "get_release": []}

    def track(method, original):
        def read(*address):
            observed[method].append(address)
            return original(*address)
        return read

    for method in observed:
        monkeypatch.setattr(store, method, track(method, getattr(store, method)))
    model = service.get_model("alpha", _include_relationships=False)
    assert model["effective_release"]["release"] == model["marketplace_release"] == model["installed_release"]
    assert model["effective_release"]["release"] is not model["installed_release"]
    assert observed == {
        "get_channels": [("alpha",)],
        "get_subscription": [("alpha",)],
        "get_release": [("alpha", installed.installed_release_digest)],
    }


def test_automatic_update_intake_keeps_native_installation_guards_without_operation_history(catalog, monkeypatch):
    from adaos.services.applications.auto_update import ApplicationAutoUpdateService

    store, _, service = catalog
    installed = store.get_installation("alpha")
    unresolved = replace(installed, revision=installed.revision + 1,
                         uncertain_operation_refs=("appop.unconfirmed",))
    store.save_installation(unresolved, expected_revision=installed.revision)
    monkeypatch.setattr(store, "list_operations", lambda **_: pytest.fail("update intake read operation history"))
    result = ApplicationAutoUpdateService(store.state_dir, service).run(
        subnet_ref="subnet:publisher", trigger="fixture", application_ids=["alpha"],
    )
    assert result["status"] == "completed" and result["candidate_count"] == 0
    assert result["skipped"] == [{"application_id": "alpha", "reason": "uncertain_operation_present"}]


def test_installed_models_address_native_channels_and_include_a_concurrent_trial(catalog, monkeypatch):
    from adaos.services.applications.runtime_channel import runtime_channel_record_key

    store, projection, service = catalog
    scopes = []
    original = store.runtime_channel_catalog_snapshot

    def observe(**options):
        scopes.append(options.get("channel_record_keys"))
        return original(**options)

    monkeypatch.setattr(store, "runtime_channel_catalog_snapshot", observe)
    prepared = service.list_models(installed_only=True, include_operations=False)
    assert scopes == [{runtime_channel_record_key(identity) for identity in ("alpha", "trial_app")}]

    ready(projection, 0)
    scopes.clear()
    assert service.list_models(installed_only=True, include_operations=False) == prepared
    assert scopes == [None]
    ready(projection, 1)

    incoming = store.save_application(application("incoming", "incoming_screen"), expected_revision=0)
    value = store.put_release(release(incoming, "incoming_screen"))
    scopes.clear()

    def observe_during_commit(**options):
        if not scopes and options.get("channel_record_keys") is not None:
            store.save_runtime_selection(selection(value, room="incoming_trial"), expected_revision=0)
        return observe(**options)

    monkeypatch.setattr(store, "runtime_channel_catalog_snapshot", observe_during_commit)
    models = service.list_models(installed_only=True, include_operations=False)
    assert [row["application"]["application_id"] for row in models] == ["alpha", "incoming", "trial_app"]
    original_scope = {runtime_channel_record_key(identity) for identity in ("alpha", "trial_app")}
    assert scopes == [original_scope, original_scope | {runtime_channel_record_key("incoming")}]


def test_serving_full_installed_catalog_uses_verified_current_installation_membership(catalog, monkeypatch):
    store, projection, _ = catalog
    projection.navigation.rebuild_operations(store)
    ready(projection, 0)
    expected = sdk.list_applications(view="full", installed_only=True, include_development=False)
    ready(projection, 1)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    monkeypatch.setattr(store, "list_installations", lambda: pytest.fail("installed list opened retired records"))
    opened = []
    get_installation = store.get_installation

    def observe(application_id):
        opened.append(application_id)
        return get_installation(application_id)

    monkeypatch.setattr(store, "get_installation", observe)
    assert sdk.list_applications(view="full", installed_only=True, include_development=False) == expected
    assert opened == ["alpha"]

    ready(projection, 0)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_unprepared"):
        sdk.list_applications(view="full", installed_only=True, include_development=False)
    counts = projection.navigation.diagnostics()["process_lookup_counts"]
    assert counts.get("installed_catalog.unprepared_fallback", 0) == 1


def test_serving_full_catalog_reads_only_its_addressed_legacy_placements(catalog, monkeypatch):
    store, projection, _ = catalog
    app = store.save_application(application("legacy_trial", "legacy_screen"), expected_revision=0)
    exact = store.put_release(release(app, "legacy_screen"))
    placement = selection(exact, room="legacy_desktop")
    current = store._current_path("runtime_selections", f"{placement.webspace_id}:{app.application_id}")
    atomic_write_json(current, placement.to_dict())
    projection.navigation.rebuild(store)
    projection.navigation.rebuild_operations(store)

    unrelated = store._current_path("runtime_selections", "unrelated:outside_catalog")
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("{", encoding="utf-8")
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)

    def observe():
        return sdk.list_applications(view="full", installed_only=True, include_development=False)

    rows = {model["application"]["application_id"]: model for model in observe()}
    assert rows[app.application_id]["runtime_selections"] == [placement.to_dict()]
    assert rows[app.application_id]["local_beta_active"]

    changed = replace(placement, revision=placement.revision + 1)
    atomic_write_json(current, changed.to_dict())
    with pytest.raises(NavigationProjectionUnavailable, match="installation_catalog_source_unavailable"):
        observe()


def test_definition_identity_read_only_hydrates_matching_current_definitions(catalog, monkeypatch):
    store, projection, _ = catalog
    matches = (
        ("beta", "mail-reader", "scenario:MailReader"),
        ("managed", "other", "skill:MailReader"),
    )
    for application_id, slug, presentation in matches:
        original = store.get_application(application_id)
        store.save_application(
            replace(original, slug=slug, revision=original.revision + 1,
                    entrypoints=({"entrypoint_id": "main", "presentation_ref": presentation},)),
            expected_revision=original.revision,
        )
    open_definition = store.get_application
    opened = []

    def observe(application_id):
        opened.append(application_id)
        return open_definition(application_id)

    monkeypatch.setattr(store, "get_application", observe)
    monkeypatch.setattr(store, "list_applications", lambda: pytest.fail("identity lookup opened the definition inventory"))
    assert tuple(item.application_id for item in store.application_definitions_for_identities(
        ("claimed_legacy", "mail-reader", "mailreader", "missing"),
    )) == ("beta", "managed")
    assert opened == ["beta", "managed"]
    assert store.application_definitions_for_identities(("missing",)) == ()
    assert opened == ["beta", "managed"]
    ready(projection, 0)
    with pytest.raises(NavigationProjectionUnavailable, match="definition_identity_profile_unprepared"):
        store.application_definitions_for_identities(("beta",))


def test_definition_identity_read_rejects_changed_membership(catalog, monkeypatch):
    store, _, _ = catalog
    candidate = store.get_application("managed")
    open_definition = store.get_application
    changed = False

    def observe(application_id):
        nonlocal changed
        if not changed:
            changed = True
            store.save_application(
                replace(candidate, slug="alpha", revision=candidate.revision + 1), expected_revision=candidate.revision,
            )
        return open_definition(application_id)

    monkeypatch.setattr(store, "get_application", observe)
    with pytest.raises(NavigationProjectionUnavailable, match="definition_identity_membership_changed"):
        store.application_definitions_for_identities(("alpha",))


def test_serving_full_catalog_preserves_all_models_without_opening_retired_installations(catalog, monkeypatch):
    from adaos.services.applications import store as native
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, runtime_channel_record_key
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    store, projection, service = catalog
    prior = store.get_release("beta", store.get_installation("beta").installed_release_digest)
    retired_placement = selection(prior)
    store.save_runtime_selection(retired_placement, expected_revision=0)
    retired = ApplicationRuntimeChannel(store.state_dir, "beta")
    retired.retire()
    retired_revision = retired.read_snapshot().edition_revision
    managed = store.put_release(release(store.get_application("managed"), "managed_screen"))
    for placement in (retired_placement, selection(managed)):
        identity = store._selection_identity(placement.webspace_id, placement.application_id)
        atomic_write_json(store._current_path("runtime_selections", identity), placement.to_dict())
    projection.navigation.rebuild(store)

    options = {"view": "full", "include_development": False, "include_projects": True}
    expected = sdk.list_applications(**options)
    by_id = {row["application"]["application_id"]: row for row in expected}
    assert by_id["alpha"]["installed"]
    assert by_id["trial_app"]["local_beta_active"] and by_id["managed"]["local_beta_active"]
    assert by_id["beta"]["edition_revision"] == retired_revision
    assert by_id["beta"]["runtime_selections"] == []
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    monkeypatch.setattr(store, "list_installations", lambda: pytest.fail("full catalog opened retired records"))
    monkeypatch.setattr(store, "list_applications", lambda: pytest.fail("full catalog walked the definition inventory"))
    monkeypatch.setattr(store, "_operation_summaries", lambda: pytest.fail("serving catalog scanned operation history"))
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        sdk.list_applications(**options)
    with pytest.raises(NavigationProjectionUnavailable, match="operation_profile_unprepared"):
        service.list_models(summary=True, require_addressed=True)
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("serving read bypassed catalog membership"))
    projection.navigation.rebuild_operations(store)
    opened = []
    scopes = []
    definitions = []
    publishers = []
    get_installation = store.get_installation
    channel_snapshot = store.runtime_channel_catalog_snapshot
    observe_publisher_channels = store.observe_publisher_channels
    read_record = native._read

    def observe(application_id):
        opened.append(application_id)
        return get_installation(application_id)

    def observe_record(path, **kwargs):
        if path.name == "current.json" and path.parent.parent.name == "definitions":
            definitions.append(path)
        return read_record(path, **kwargs)

    def observe_publisher(application):
        definitions_before = len(definitions)
        publishers.append(application.application_id)
        channels = observe_publisher_channels(application)
        assert len(definitions) == definitions_before
        return channels

    def observe_channels(**options):
        scopes.append(options["channel_record_keys"])
        return channel_snapshot(**options)

    monkeypatch.setattr(store, "get_installation", observe)
    monkeypatch.setattr(native, "_read", observe_record)
    monkeypatch.setattr(store, "observe_publisher_channels", observe_publisher)
    monkeypatch.setattr(store, "runtime_channel_catalog_snapshot", observe_channels)
    assert sdk.list_applications(**options) == expected
    assert opened == ["alpha"]
    assert publishers == ["alpha", "beta", "managed", "trial_app"]
    assert scopes == [{runtime_channel_record_key(app_id) for app_id in ("alpha", "managed", "trial_app")}]

    ready(projection, 0)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_unprepared"):
        sdk.list_applications(**options)


def test_full_catalog_definitions_repeat_after_a_concurrent_application_creation(catalog, monkeypatch):
    store, _, _ = catalog
    get_application = store.get_application
    opened = []

    def create_after_first_observation(application_id):
        value = get_application(application_id)
        opened.append(application_id)
        if len(opened) == 1:
            store.save_application(application("new_application"), expected_revision=0)
        return value

    monkeypatch.setattr(store, "get_application", create_after_first_observation)
    definitions = store.observe_catalog_definitions()
    assert [value.application_id for value in definitions] == ["alpha", "beta", "managed", "new_application", "trial_app"]
    assert opened.count("alpha") == 2


def test_full_catalog_reobserves_a_retired_channel_after_concurrent_selection(catalog, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, runtime_channel_record_key

    store, _, _ = catalog
    value = store.get_release("beta", store.get_installation("beta").installed_release_digest)
    placement = selection(value)
    store.save_runtime_selection(placement, expected_revision=0)
    ApplicationRuntimeChannel(store.state_dir, "beta").retire()
    channel_snapshot = store.runtime_channel_catalog_snapshot
    scopes = []

    def select_during_read(**options):
        keys = options["channel_record_keys"]
        if not scopes:
            store.save_runtime_selection(placement, expected_revision=0)
        scopes.append(keys)
        return channel_snapshot(**options)

    monkeypatch.setattr(store, "runtime_channel_catalog_snapshot", select_during_read)
    _, snapshots = store.observe_installed_catalog(
        pending_application_ids=set(), require_addressed=True, include_all_channels=True,
    )
    beta = next(channel for channel in snapshots if channel.application_id == "beta")
    assert beta.selected_edition is not None
    assert beta.selected_edition.release_digest == value.release_digest
    assert len(scopes) == 2 and scopes[1] - scopes[0] == {runtime_channel_record_key("beta")}


def test_serving_installed_catalog_distinguishes_changed_native_record_from_absence(catalog, monkeypatch):
    from adaos.services.artifact_pipeline.storage import atomic_write_json

    store, _, service = catalog
    current = store.get_installation("alpha")
    changed = replace(current, revision=current.revision + 1, status="degraded")
    atomic_write_json(store._current_path("installations", current.application_id), changed.to_dict())
    monkeypatch.setattr(store, "list_installations", lambda: pytest.fail("installed list opened retired records"))
    with pytest.raises(NavigationProjectionUnavailable, match="installation_catalog_source_changed"):
        service.list_models(installed_only=True, include_operations=False, require_addressed=True)


def test_installed_compatibility_cut_tracks_catalog_changes_and_fences_old_writers(catalog, tmp_path, monkeypatch):
    from adaos.services import application_launcher_events
    from adaos.services.application_registry_projection import WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND

    _, projection, _ = catalog
    projects = tmp_path / "projects"
    manifest = projects / "legacy_a" / "project.yaml"
    schema = compositions._schema_path().read_bytes()
    options = {"parser": compositions._parse_project, "schema_bytes": schema}
    published = []
    monkeypatch.setattr(application_launcher_events, "publish_application_catalog_changed",
                        lambda _state, views: published.append(views))

    def installed():
        return sdk._indexed_summary_page(installed_only=True, catalog_only=False, available_only=False,
                                         include_projects=False, owner_application_id=None, query=None,
                                         offset=0, limit=10, enrich=False, catalog_cards_only=True)

    before = installed()
    projection.refresh_workspace_manifest(manifest, **options)
    projection.rebuild_workspace_projects(projects, **options)
    unchanged = installed()
    assert unchanged.workspace_project_generation == before.workspace_project_generation
    assert identities(unchanged.models) == identities(before.models)
    assert published == []

    claimed = _project("alpha", "scenario:alpha")
    claimed["catalog"]["title"] = "Underlying Project behind the installed Application"
    _write_project(projects, claimed)
    projection.refresh_workspace_manifest(projects / "alpha" / "project.yaml", **options)
    hidden = _project("hidden_project", "scenario:hidden_project")
    hidden["publication"]["visibility"] = "hidden"
    _write_project(projects, hidden)
    claimed["catalog"]["title"] = "Corrected underlying Project"
    _write_project(projects, claimed)
    repaired = projection.rebuild_workspace_projects(projects, **options)
    assert repaired["catalog_changed"] and not repaired["installed_catalog_changed"]
    assert installed().workspace_project_generation == before.workspace_project_generation
    assert published == []

    changed = _project("legacy_a", "scenario:legacy_a")
    changed["catalog"]["title"] = "Current compatibility title"
    _write_project(projects, changed)
    projection.refresh_workspace_manifest(manifest, **options)
    current = installed()
    assert current.workspace_project_generation > before.workspace_project_generation
    assert current.models != before.models and published == [("installed",)]
    changes = projection.navigation.catalog_changes(
        after=before.card_change_sequence, limit=10, installed_only=True,
        include_workspace_projects=True, catalog_cards_only=True,
    )
    manifest_digest = next(row["manifest_digest"] for row in projection.list_workspace_projects() if row["id"] == "legacy_a")
    assert [(event.resource_kind, event.application_id, event.kind, event.revision) for event in changes.changes] == [
        ("project", "legacy_a", "upsert", manifest_digest),
    ]
    assert changes.workspace_project_generation == current.workspace_project_generation
    assert changes.workspace_project_journal_generation == before.workspace_project_journal_generation

    with closing(projection._connect()) as con, con:
        # A previous Core can still move the source revision without
        # certifying that installed compatibility membership stayed fixed.
        source = projection._project_source_generation(con, WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND)
        projection._set_meta(con, f"project_source_generation:{WORKSPACE_PROJECT_MANIFEST_SOURCE_KIND}", source + 1)
    legacy_generation = installed().workspace_project_generation
    assert legacy_generation > current.workspace_project_generation
    assert installed().workspace_project_journal_generation == legacy_generation
    projection.refresh_workspace_manifest(manifest, **options)
    assert installed().workspace_project_generation == legacy_generation
    assert published == [("installed",)]


def test_catalog_wake_checkpoint_coalesces_only_the_affected_membership(catalog, tmp_path):
    store, projection, _ = catalog
    navigation = projection.navigation
    initial, views = navigation.catalog_wake_checkpoint(None)
    assert views == ("installed", "marketplace")
    assert navigation.catalog_wake_checkpoint(initial) == (initial, ())

    beta = store.get_application("beta")
    store.save_application(replace(beta, revision=2, display={"title": "Private edit"}), expected_revision=1)
    private, views = navigation.catalog_wake_checkpoint(initial)
    assert private.sequence > initial.sequence and views == ()

    project = _project("legacy_a", "scenario:legacy_a")
    project["catalog"]["title"] = "Changed local Project"
    projects = tmp_path / "projects"
    _write_project(projects, project)
    projection.refresh_workspace_manifest(projects / "legacy_a" / "project.yaml",
        parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes())
    compatibility, views = navigation.catalog_wake_checkpoint(private)
    assert compatibility.sequence == private.sequence + 1 and views == ("installed",)
    assert navigation.catalog_wake_checkpoint(compatibility) == (compatibility, ())

    alpha = store.get_application("alpha")
    store.save_application(replace(alpha, revision=2, display={"title": "Public edit"}), expected_revision=1)
    public, views = navigation.catalog_wake_checkpoint(compatibility)
    assert public.sequence == compatibility.sequence + 1 and views == ("installed", "marketplace")
    with navigation._write() as con:
        con.execute("DELETE FROM application_catalog_card_change WHERE sequence=?", (public.sequence,))
    assert navigation.catalog_wake_checkpoint(compatibility) == (public, ("installed", "marketplace"))


@pytest.mark.parametrize("filters", [
    {},
    {"catalog_only": True},
    {"installed_only": True},
    {"available_only": True, "query": "legacy", "offset": 1},
    {"owner_application_id": "alpha"},
])
def test_complete_sdk_summary_reuses_the_same_prepared_pages(catalog, monkeypatch, filters):
    _, projection, service = catalog
    ready(projection, 0)
    expected = sdk.list_applications(view="summary", **filters)
    ready(projection, 1)
    monkeypatch.setattr(sdk, "_MAX_INDEXED_SUMMARY_BATCH", 2)
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("native catalog inventory was read"))
    assert sdk.list_applications(view="summary", **filters) == expected


def test_complete_sdk_summary_withholds_pages_from_a_changed_cut(catalog, monkeypatch):
    store, _, _ = catalog
    monkeypatch.setattr(sdk, "_MAX_INDEXED_SUMMARY_BATCH", 2)
    original = sdk._indexed_summary_page

    def update_after_first_page(**options):
        page = original(**options)
        if options["offset"] == 0:
            alpha = store.get_application("alpha")
            store.save_application(replace(alpha, revision=2, display={"title": "Changed catalog"}), expected_revision=1)
        return page

    monkeypatch.setattr(sdk, "_indexed_summary_page", update_after_first_page)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_changed_during_read"):
        sdk.list_applications(view="summary")


def _development_membership(monkeypatch, application_ids):
    development = {
        identity: {"exists": True, "updated_at": f"2026-12-15T00:00:{ordinal:02d}+00:00"}
        for ordinal, identity in enumerate(application_ids)
    }
    monkeypatch.setattr(sdk, "_local_development_index", lambda: development)

    def enrich(models, *, development, **options):
        for model in models:
            model["local_development"] = development.get(model["application"]["application_id"])
        return models

    monkeypatch.setattr(sdk, "_enrich_application_models", enrich)


@pytest.mark.parametrize("options", ({}, {"installed_only": True}, {"include_projects": True, "offset": 1, "limit": 2}))
@pytest.mark.parametrize("view", ("summary", "full"))
def test_development_catalog_addresses_only_its_current_applications(catalog, monkeypatch, options, view):
    store, projection, service = catalog
    _development_membership(monkeypatch, ("alpha", "legacy_a", "claimed_legacy", "trial_app", "managed"))
    request = {"view": view, "developed_only": True, **options}
    ready(projection, False)
    expected = sdk.list_applications(**request)
    assert expected
    ready(projection, True)
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("development read enumerated the catalog"))
    read = store.get_application
    definition_ids = []

    def observe(identity):
        definition_ids.append(identity)
        return read(identity)

    monkeypatch.setattr(store, "get_application", observe)
    assert sdk.list_applications(**request) == expected
    assert set(definition_ids) == ({"alpha", "trial_app"} if options.get("installed_only")
                                   else {"alpha", "trial_app", "managed"})


def test_development_catalog_fences_pending_claims_at_compatibility_addresses(catalog, monkeypatch):
    _, projection, _ = catalog
    _development_membership(monkeypatch, ("legacy_a",))
    navigation = projection.navigation
    unrelated = application("unrelated", "unrelated_screen")
    navigation.begin_definition(unrelated.application_id, unrelated)
    assert [row[0] for row in identities(sdk.list_applications(view="summary", developed_only=True))] == ["legacy_a"]

    claimant = replace(application("claimant", "claimant_screen"), legacy_project_id="legacy_a")
    navigation.begin_definition(claimant.application_id, claimant)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_pending"):
        sdk.list_applications(view="summary", developed_only=True)


def test_update_assessment_observes_only_requested_installed_applications(catalog, monkeypatch):
    store, projection, service = catalog
    alpha = store.get_application("alpha")
    update = release(alpha, "alpha_screen", version="1.1.0")
    store.put_release(update)
    previous_digest = store.get_channels("alpha")["channels"]["stable"]
    store.set_channel("alpha", "stable", update.release_digest, expected_release_digest=previous_digest)
    request = {"application_ids": (" alpha ", "trial_app", "legacy_a", "alpha", "missing"), "webspace_id": "desktop"}

    ready(projection, False)
    expected = sdk.assess_updates(**request)
    ready(projection, True)
    assert {item["application_id"] for item in expected["items"]} == {"alpha", "trial_app", "legacy_a"}
    assert expected["items"][0]["target_release_digest"] == update.release_digest
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("addressed assessment enumerated the catalog"))
    addresses = []
    original = store.get_application

    def observe(identity):
        addresses.append(identity)
        return original(identity)

    monkeypatch.setattr(store, "get_application", observe)
    projection.navigation.begin_definition("unrelated", application("unrelated", "unrelated_screen"))
    assert sdk.assess_updates(**request) == expected
    assert set(addresses) == {"alpha", "trial_app"}

    projection.navigation.begin_definition("alpha", alpha)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_pending"):
        sdk.assess_updates(**request)
    ready(projection, False)
    monkeypatch.setattr(sdk, "require_ctx", lambda _: SimpleNamespace(application_registry_profile_required=True))
    with pytest.raises(NavigationProjectionUnavailable, match="registry_profile_unprepared"):
        sdk.assess_updates(**request)


def test_installed_compatibility_checks_are_addressed_on_a_fresh_projection(tmp_path):
    from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND, WORKSPACE_PROJECT_SOURCE_KIND
    from adaos.services.applications.registry_catalog import catalog_candidates

    with closing(sqlite3.connect(":memory:")) as con:
        ApplicationRegistryProjection(tmp_path)._ensure_schema(con)
        records = []
        for ordinal in range(500):
            project = f"project_{ordinal:04d}"
            direct = ordinal % 2 == 0
            native = project if direct else f"application_{ordinal:04d}"
            legacy = "" if direct else project
            records.extend((
                (APPLICATION_STORE_SOURCE_KIND, native, native, "application", native, native, legacy,
                 int(direct), int(ordinal % 4 == 1), json.dumps({"application_id": native})),
                (WORKSPACE_PROJECT_SOURCE_KIND, project, project, "project", project, project, project,
                 0, 0, json.dumps({"id": project})),
            ))
        con.executemany(
            """INSERT INTO application_index(source_kind,application_id,source_ref,kind,title,title_folded,
               legacy_project_id,installed,local_beta,payload_json,validation_status,visibility,
               description,search_text,payload_digest,updated_at)
               VALUES(?,?,?,?,?,?,?,?,?,?,'valid','private','','','','')""",
            records,
        )
        progress_ticks = 0

        def measure_progress():
            nonlocal progress_ticks
            progress_ticks += 1
            return 0

        con.set_progress_handler(measure_progress, 1000)
        result = catalog_candidates(
            con, generation=1, installed_only=True, catalog_only=False, available_only=False,
            include_projects=True, owner_application_id="", query="", offset=0, limit=6,
            local_publisher_ref="subnet:fixture", installed_presentation={"title": "project_", "sort": "application"},
        )
        con.set_progress_handler(None, 0)
        assert result.record_order == (
            "project_0000", "project_0002", "project_0003", "project_0004", "project_0006", "project_0007",
        )
        assert [row["id"] for row in result.workspace_projects] == ["project_0003", "project_0007"]
        assert progress_ticks < 120, "Workspace aliases must probe the two owner indexes without ANALYZE"


@pytest.mark.parametrize("installed", (False, True), ids=("marketplace", "installed"))
def test_catalog_recency_pages_use_the_index_and_keep_definition_order(tmp_path, installed):
    from adaos.services.application_registry_projection import APPLICATION_STORE_SOURCE_KIND, WORKSPACE_PROJECT_SOURCE_KIND
    from adaos.services.applications.registry_catalog import catalog_candidates

    with closing(sqlite3.connect(":memory:")) as con:
        ApplicationRegistryProjection(tmp_path)._ensure_schema(con)
        dates = ("2026-12-19T13:00:00+02:00", "2026-12-19T12:00:00+00:00", "2026-12-19T22:00:00+10:00", None)
        records = []
        for ordinal in range(2000):
            app_id = f"app_{ordinal:04d}"
            records.append((APPLICATION_STORE_SOURCE_KIND, app_id, app_id, app_id, ordinal % 2,
                            json.dumps({"application": {"updated_at": dates[ordinal % len(dates)]}})))
        con.executemany(
            """INSERT INTO application_index(source_kind,application_id,source_ref,title,installed,payload_json,
                      kind,visibility,stable_release_digest,validation_status,description,search_text,payload_digest,updated_at)
               VALUES(?,?,?,?,?,?,'application','public','sha256:fixture','valid','','','','')""",
            records,
        )
        offset, limit = 3, 5
        membership = " WHERE installed=1" if installed else ""
        expected = tuple(row[0] for row in con.execute(
            f"""SELECT application_id FROM application_index{membership}
                ORDER BY julianday(json_extract(payload_json,'$.application.updated_at')) DESC, application_id
                LIMIT ? OFFSET ?""", (limit, offset),
        ))
        if installed:
            con.executemany(
                """INSERT INTO application_index(source_kind,application_id,source_ref,title,payload_json,
                          kind,visibility,validation_status,description,search_text,payload_digest,updated_at)
                   VALUES(?,?,?,?,?,'project','private','valid','','','','')""",
                ((WORKSPACE_PROJECT_SOURCE_KIND, identity, identity, identity, json.dumps({"id": identity}))
                 for identity in (f"project_{ordinal:04d}" for ordinal in range(2000))),
            )
        options = {"sort": "updated", "title": ""}
        presentation = {"installed_presentation": options} if installed else {
            "marketplace": {**options, "installed": None}, "include_workspace_compatibility": False,
        }
        progress_ticks = 0

        def measure_progress():
            nonlocal progress_ticks
            progress_ticks += 1
            return 0

        con.set_progress_handler(measure_progress, 100)
        result = catalog_candidates(
            con, generation=1, installed_only=installed, catalog_only=not installed, available_only=False,
            include_projects=True, owner_application_id="", query="", offset=offset, limit=limit,
            local_publisher_ref="subnet:fixture", **presentation,
        )
        con.set_progress_handler(None, 0)
        assert result.application_ids == expected
        assert progress_ticks < 15, "recency paging should stop at the requested range"


def test_installed_recency_page_crosses_into_the_undated_compatibility_tail(catalog):
    _, projection, _ = catalog
    with closing(projection._connect()) as con, con:
        con.execute("""UPDATE application_index
                       SET payload_json=json_remove(payload_json,'$.application.updated_at')
                       WHERE source_kind='application_store' AND application_id='trial_app'""")
        con.execute("""UPDATE application_index
                       SET payload_json=json_set(payload_json,'$.application.updated_at','2026-12-20T00:00:00Z')
                       WHERE source_kind='application_store' AND application_id='alpha'""")

    def page(offset, limit):
        return projection.navigation.catalog_candidates(
            installed_only=True, catalog_only=False, available_only=False, include_projects=False,
            owner_application_id="", query="", offset=offset, limit=limit, local_publisher_ref="subnet:publisher",
            installed_presentation={"title": "", "sort": "updated"},
        ).record_order

    assert page(0, 3) == ("alpha", "claimed_legacy", "legacy_a")
    assert page(1, 3) == ("claimed_legacy", "legacy_a", "legacy_z")
    assert page(3, 3) == ("legacy_z", "trial_app")
    assert page(5, 3) == ()


def test_prepared_catalog_adds_order_indexes_without_resetting_its_cut(catalog):
    from adaos.services.applications.registry_catalog import (
        CATALOG_TITLE_INDEX, INSTALLED_RECENCY_INDEX, MARKETPLACE_RECENCY_INDEX,
    )
    indexes = {CATALOG_TITLE_INDEX, INSTALLED_RECENCY_INDEX, MARKETPLACE_RECENCY_INDEX}

    _, projection, _ = catalog
    before = projection.navigation.diagnostics()
    with sqlite3.connect(projection.db_path) as con:
        for index in indexes:
            con.execute(f"DROP INDEX {index}")
    with closing(projection._connect()) as con:
        names = {row[1] for row in con.execute("PRAGMA index_list(application_index)")}
    assert indexes <= names
    after = projection.navigation.diagnostics()
    assert after["status"] == "ready"
    assert after["generation"] == before["generation"]
    assert after["card_change_sequence"] == before["card_change_sequence"]


def test_full_catalog_rebuild_keeps_search_rows_bound_to_their_sources(catalog, tmp_path):
    store, projection, _ = catalog

    def search_rows():
        with projection.navigation._read() as con:
            if not projection._get_meta(con, "fts5_available", False):
                pytest.skip("SQLite build does not provide FTS5")
            rows = con.execute("""SELECT a.source_kind,a.application_id,f.title,f.search_text,a.search_text
                FROM application_index a LEFT JOIN application_index_fts f ON f.rowid=a.rowid
                ORDER BY a.source_kind,a.application_id""").fetchall()
            assert all(row[3] == row[4] for row in rows)
            assert len({row[0] for row in rows}) == 2
            return {(row[0], row[1]): row[2] for row in rows}

    previous = search_rows()
    app = store.get_application("alpha")
    store.save_application(replace(app, revision=app.revision + 1, display={"title": "Refreshed Alpha"}),
                           expected_revision=app.revision)
    expected = {**previous, ("application_store", "alpha"): "Refreshed Alpha"}
    assert search_rows() == expected
    assert projection.navigation.rebuild(store)["catalog_headers_written"] == 4
    assert search_rows() == expected

    projects = tmp_path / "projects"
    project = _project("alpha", "scenario:alpha")
    project["catalog"]["title"] = "Workspace Project Alpha"
    _write_project(projects, project)
    (projects / "legacy_a" / "project.yaml").unlink()
    projection.rebuild_workspace_projects(
        projects, parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes(),
    )
    expected[("workspace_project", "alpha")] = "Workspace Project Alpha"
    del expected[("workspace_project", "legacy_a")]
    assert search_rows() == expected
    assert [row["id"] for row in projection.list_workspace_projects(query="Workspace Project Alpha")] == ["alpha"]

    # Bulk repair has always used the last observed source of a duplicate
    # legacy id. Its lookup relations must match that same source.
    project["components"]["owned"][0]["ref"] = "scenario:other_alpha"
    project["entrypoints"][0]["presentation"] = "scenario:other_alpha"
    project["catalog"]["title"] = "Workspace Project Alternate"
    alternate = projects / "zz_legacy_alias"
    alternate.mkdir()
    (alternate / "project.yaml").write_text(json.dumps(project), encoding="utf-8")
    projection.rebuild_workspace_projects(
        projects, parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes(),
    )
    expected[("workspace_project", "alpha")] = "Workspace Project Alternate"
    assert search_rows() == expected
    matches = projection.list_workspace_projects(query="Alternate")
    assert [row["primary_ref"] for row in matches] == ["scenario:other_alpha"]
    with projection.navigation._read() as con:
        rows = con.execute("""SELECT component_ref FROM application_component_index
                              WHERE source_kind='workspace_project' AND application_id='alpha'""").fetchall()
        assert [row[0] for row in rows] == ["scenario:other_alpha"]


def test_selected_unplaced_beta_stays_in_catalog_and_sdk_model_without_host_authority(catalog):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel
    store, projection, service = catalog
    channel = ApplicationRuntimeChannel(store.state_dir, "trial_app")
    snapshot = channel.read_snapshot()
    assert channel.detach_placement(snapshot.placements[0], expected_channel=snapshot.review_payload()) == "detached"
    for summary in (False, True):
        model = service.get_model("trial_app", summary=summary)
        assert model["installed"] and model["local_beta_active"]
        assert model["runtime_selections"] == []
        assert model["selected_edition"] == snapshot.selected_edition.to_dict()
        assert model["active_release"]["release_digest"] == snapshot.selected_edition.release_digest
        projected = sdk._installation_summary(model, webspace_id="desktop")
        assert projected["status"] == "beta_active" and projected["webspace_id"] is None
        assert projected["placed_here"] is False
        assert projected["edition_revision"] == snapshot.edition_revision
        assert "trial_app" in {row["application"]["application_id"]
                               for row in service.list_models(installed_only=True, summary=summary)}
    management = service.get_management_target("trial_app", webspace_id="desktop")
    assert management["selected_edition"] == snapshot.selected_edition.to_dict()
    assert not management["installed"] and management["management_runtime_selection"] is None
    assert management["active_release"] is None
    assert sdk._active_release_for_webspace(management, webspace_id="desktop") == {}


def test_system_reads_only_current_bounded_installed_aggregate_models(catalog, monkeypatch):
    store, projection, service = catalog
    ready(projection, False)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: False)
    previous = sdk.list_system_application_summaries(webspace_id="desktop", limit=20)
    assert [row["application"]["application_id"] for row in previous] == ["alpha", "trial_app"]

    ready(projection, True)
    monkeypatch.setattr(sdk, "_application_registry_profile_required", lambda: True)
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("System enumerated all native Applications"))
    monkeypatch.setattr(store, "runtime_channel_catalog_snapshot", lambda **_: pytest.fail("System enumerated all channels"))
    monkeypatch.setattr(store, "latest_operation_summaries", lambda **_: pytest.fail("System read operation history"))
    get_model = service.get_model
    hydrated = []

    def observe_model(application_id, **kwargs):
        hydrated.append(application_id)
        return get_model(application_id, **kwargs)

    monkeypatch.setattr(service, "get_model", observe_model)
    assert sdk.list_system_application_summaries(webspace_id="desktop", limit=20) == previous
    hydrated.clear()
    assert sdk.list_system_application_summaries(webspace_id="desktop", limit=1) == previous[:1]
    assert hydrated == ["alpha"]
    original = store.get_application("alpha")
    changed = replace(original, revision=original.revision + 1, display={"title": "A current title"})
    store.save_application(changed, expected_revision=original.revision)
    rows = sdk.list_system_application_summaries(webspace_id="desktop", limit=1)
    assert rows[0]["application"]["display"]["title"] == "A current title"
    active = store.get_installation("alpha")
    store.save_installation(replace(active, revision=active.revision + 1, status="removed"),
                            expected_revision=active.revision)
    assert sdk.list_system_application_summaries(webspace_id="desktop", limit=1) == previous[1:]

    ready(projection, False)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_unprepared"):
        sdk.list_system_application_summaries(webspace_id="desktop", limit=20)


def test_catalog_models_reuse_the_native_pending_cut(catalog, monkeypatch):
    from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition, TransitionStep

    store, _, service = catalog
    channel = ApplicationRuntimeChannel(store.state_dir, "trial_app")
    snapshot = channel.read_snapshot()
    target = snapshot.selected_edition
    # A failed reviewed transition retains its source and recovery fence.
    with pytest.raises(RuntimeChannelConflict):
        ApplicationRuntimeTransition(channel).run("catalog-pending",
            contract_digest=digest("catalog-contract"), expected=snapshot.placements,
            expected_channel=snapshot.review_payload(), target=target,
            steps=[TransitionStep("verify", lambda _: {"ok": False})])
    monkeypatch.setattr(ApplicationRuntimeChannel, "pending_transitions",
                        lambda *_: pytest.fail("model reopened the transition journal"))
    for summary in (False, True):
        single = service.get_model("trial_app", summary=summary)
        assert single["runtime_admission"]["reason"] == "RuntimeTransitionPending"
        models = service.list_models(summary=summary)
        selected = next(item for item in models if item["application"]["application_id"] == "trial_app")
        assert selected["runtime_admission"] == single["runtime_admission"]


@pytest.mark.parametrize("filters", [
    {},
    {"installed_only": True},
    {"available_only": True},
    {"catalog_only": True},
    {"include_projects": True},
    {"owner_application_id": "alpha"},
    {"query": "STRASSE"},
    {"query": "legacy"},
    {"offset": 2, "limit": 3},
    {"installed_only": True, "offset": 2, "limit": 3},
    {"offset": 100},
])
def test_current_page_matches_legacy_filters_and_order(catalog, monkeypatch, filters):
    store, projection, service = catalog
    args = {"view": "summary", "offset": 0, "limit": 2, **filters}
    ready(projection, 0)
    expected = identities(sdk.list_applications(**args))
    ready(projection, 1)
    with monkeypatch.context() as patch:
        hydrated = []
        get_model = service.get_model
        def addressed(application_id, **kwargs):
            hydrated.append(application_id)
            return get_model(application_id, **kwargs)
        def explode(*args, **kwargs):
            pytest.fail("current catalog page expanded the unrelated model collection")
        patch.setattr(service, "get_model", addressed)
        patch.setattr(service, "list_models", explode)
        patch.setattr(store, "list_applications", explode)
        patch.setattr(store, "list_runtime_selections", explode)
        patch.setattr(store, "list_installations", explode)
        assert identities(sdk.list_applications(**args)) == expected
        assert len(hydrated) <= args["limit"]


def test_page_reuses_only_its_prepared_release_summaries_on_the_membership_cut(catalog, monkeypatch):
    store, projection, service = catalog
    from adaos.services.applications.registry_navigation import ApplicationNavigationProjection

    original = ApplicationNavigationProjection._release_interface_in_cut
    prepared = []
    def tracked(self, con, application_id, release_digest, **kwargs):
        prepared.append((application_id, release_digest))
        return original(self, con, application_id, release_digest, **kwargs)
    monkeypatch.setattr(ApplicationNavigationProjection, "_release_interface_in_cut", tracked)
    monkeypatch.setattr(store, "get_release_summary",
                        lambda *_: pytest.fail("page reopened an already prepared exact summary"))
    stable = store.get_channels("alpha")["channels"]["stable"]
    rows = sdk.list_applications(view="summary", limit=1)
    assert rows[0]["installed_release"]["release_digest"] == stable
    assert rows[0]["marketplace_release"]["release_digest"] == stable
    assert prepared == [("alpha", stable)]


def test_dashboard_reuses_one_exact_registry_summary_and_keeps_project_fallback(catalog, monkeypatch):
    store, projection, _ = catalog
    monkeypatch.setattr(sdk, "get_runtime_revisions", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(sdk, "get_lifecycle", lambda *_args, **_kwargs: {})
    monkeypatch.setattr(sdk, "_publisher_channels", lambda *_args, **_kwargs: {
        name: {"state": "unavailable"} for name in ("stable", "prerelease")
    })
    ready(projection, 0)
    legacy_model = sdk.get_application("alpha", view="dashboard")
    ready(projection, 1)

    def forbidden(*_args, **_kwargs):
        pytest.fail("addressed dashboard reopened the legacy collection or the prepared release")

    monkeypatch.setattr(store, "get_release_summary", forbidden)
    monkeypatch.setattr(ApplicationRegistryProjection, "list_workspace_projects", forbidden)
    assert sdk.get_application("alpha", view="dashboard") == legacy_model
    project = sdk.get_application("legacy_a", view="dashboard")
    assert project["application"]["application_id"] == "legacy_a"
    assert project["application"]["aggregate_backed"] is False

    native = sdk._with_application_runtime_facts

    def change_during_hydration(model, token, webspace_id):
        current = store.get_application(token)
        store.save_application(replace(current, revision=current.revision + 1), expected_revision=current.revision)
        return native(model, token, webspace_id)

    monkeypatch.setattr(sdk, "_with_application_runtime_facts", change_during_hydration)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_changed_during_read"):
        sdk.get_application("alpha", view="dashboard")


def test_page_can_recover_one_missing_prepared_summary_by_exact_id(catalog, monkeypatch):
    store, projection, _ = catalog
    stable = store.get_channels("alpha")["channels"]["stable"]
    with sqlite3.connect(projection.db_path) as con:
        con.execute("DELETE FROM application_release_interface WHERE application_id=? AND release_digest=?",
                    ("alpha", stable))
    original = store.get_release_summary
    reads = []
    def tracked(application_id, release_digest):
        reads.append((application_id, release_digest))
        return original(application_id, release_digest)
    monkeypatch.setattr(store, "get_release_summary", tracked)
    monkeypatch.setattr(store, "list_releases", lambda *_: pytest.fail("page repair scanned release history"))
    rows = sdk.list_applications(view="summary", limit=1)
    assert rows[0]["installed_release"]["release_digest"] == stable
    assert reads == [("alpha", stable)]


def test_channel_and_installation_change_page_membership_without_rebuild(catalog):
    store, projection, _ = catalog
    assert identities(sdk.list_applications(view="summary", limit=10, catalog_only=True))[0][0] == "alpha"
    channels = store.get_channels("alpha")
    stable = channels["channels"]["stable"]
    store.set_channel("alpha", "stable", None, expected_release_digest=stable)
    assert sdk.list_applications(view="summary", limit=10, catalog_only=True) == []
    store.set_channel("alpha", "stable", stable, expected_release_digest=None)
    assert identities(sdk.list_applications(view="summary", limit=10, catalog_only=True))[0][0] == "alpha"
    assert projection.navigation.diagnostics()["pending_intents"] == 0


def test_exact_application_summary_survives_unrelated_writes_during_hydration(catalog, monkeypatch):
    store, _, service = catalog
    read_models = service.list_summary_models_for_ids
    calls = []

    def hydrate(ids, **options):
        calls.append(ids)
        models = read_models(ids, **options)
        other = store.get_application("beta")
        store.save_application(replace(other, revision=other.revision + 1), expected_revision=other.revision)
        return models

    monkeypatch.setattr(service, "list_summary_models_for_ids", hydrate)
    result = sdk.get_application("alpha", view="summary")
    assert result["application"]["application_id"] == "alpha"
    assert calls == [("alpha",)]


def test_exact_application_summary_retries_a_committed_channel_round_trip(catalog, monkeypatch):
    store, _, service = catalog
    read_models = service.list_summary_models_for_ids
    stable = store.get_channels("alpha")["channels"]["stable"]
    calls = []

    def hydrate(ids, **options):
        calls.append(ids)
        models = read_models(ids, **options)
        if len(calls) == 1:
            store.set_channel("alpha", "stable", None, expected_release_digest=stable)
            store.set_channel("alpha", "stable", stable, expected_release_digest=None)
        return models

    monkeypatch.setattr(service, "list_summary_models_for_ids", hydrate)
    assert sdk.get_application("alpha", view="summary")["channels"]["stable"] == stable
    assert calls == [("alpha",), ("alpha",)]


def test_exact_application_summary_rejects_its_pending_owner_effect_during_hydration(catalog, monkeypatch):
    store, projection, service = catalog
    read_models = service.list_summary_models_for_ids
    navigation = projection.navigation

    def hydrate(ids, **options):
        models = read_models(ids, **options)
        current = store.get_installation("alpha")
        navigation.begin_installation(replace(current, revision=current.revision + 1, status="removed"))
        return models

    monkeypatch.setattr(service, "list_summary_models_for_ids", hydrate)
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_pending"):
        sdk.get_application("alpha", view="summary")
    assert navigation.recover_pending(store, older_than_seconds=0)["recovered"] == 1


def test_dirty_catalog_cut_is_not_an_empty_page(catalog):
    store, projection, _ = catalog
    definition = store.get_application("alpha")
    navigation = projection.navigation
    # Simulate a crash after the recoverable obligation, before the source effect.
    navigation.begin_definition("alpha", replace(definition, revision=2))
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_pending"):
        sdk.list_applications(view="summary", limit=3)
    assert navigation.recover_pending(store, older_than_seconds=0)["recovered"] == 1
    assert sdk.list_applications(view="summary", limit=3)


def test_missing_current_header_leaves_owner_effect_pending_until_repair(catalog):
    store, projection, _ = catalog
    # Synthetic damaged derived row, never an authority edit.
    with sqlite3.connect(projection.db_path) as con:
        with projection._ignore_missing_fts(con):
            con.execute("""DELETE FROM application_index_fts WHERE rowid IN (
                SELECT rowid FROM application_index WHERE source_kind='application_store' AND application_id='alpha')""")
        con.execute("DELETE FROM application_index WHERE source_kind='application_store' AND application_id='alpha'")
    current = store.get_installation("alpha")
    changed = replace(current, revision=current.revision + 1, status="degraded")
    assert store.save_installation(changed, expected_revision=current.revision) == changed
    assert store.get_installation("alpha") == changed
    assert projection.navigation.diagnostics()["pending_intents"] == 1
    with pytest.raises(NavigationProjectionUnavailable, match="catalog_projection_pending"):
        sdk.list_applications(view="summary", limit=3)
    projection.navigation.rebuild(store)
    assert projection.navigation.diagnostics()["pending_intents"] == 0
    assert sdk.list_applications(view="summary", limit=3)


def test_existing_mcp_page_uses_index_and_reports_unavailable_not_absence(catalog, monkeypatch):
    from adaos.services.root_mcp import applications_plane
    from adaos.services.root_mcp_errors import RootMcpToolError

    store, projection, service = catalog
    monkeypatch.setattr(service, "list_models", lambda **_: pytest.fail("MCP expanded the entire catalog"))
    handler = applications_plane.handlers()["applications.list"]
    result = handler({"view": "summary", "limit": 2, "offset": 0}, dry_run=True)
    assert len(result["applications"]) == 2
    assert result["page"]["has_more"]
    current = store.get_application("alpha")
    projection.navigation.begin_definition("alpha", replace(current, revision=2))
    with pytest.raises(RootMcpToolError) as unavailable:
        handler({"view": "summary", "limit": 2}, dry_run=True)
    assert unavailable.value.code == "application_registry_unavailable"
    assert unavailable.value.details == {"reason_code": "catalog_projection_pending", "retryable": True}


def test_catalog_cut_includes_the_workspace_compatibility_projection(catalog):
    store, projection, service = catalog
    nav = projection.navigation
    previous = nav.current_generation()
    projects = store.state_dir.parent / "projects"
    _write_project(projects, _project("new_legacy", "scenario:new_legacy"))
    projection.rebuild_workspace_projects(
        projects, parser=compositions._parse_project, schema_bytes=compositions._schema_path().read_bytes(),
    )
    assert not nav.catalog_cut_current(previous)
    assert "new_legacy" in [row[0] for row in identities(sdk.list_applications(view="summary", limit=50))]


def test_managed_owner_relation_uses_index_without_weakening_write_invariants(catalog, monkeypatch):
    store, projection, _ = catalog
    with monkeypatch.context() as patch:
        patch.setattr(store, "list_applications", lambda: pytest.fail("owner query scanned unrelated definitions"))
        assert [value.application_id for value in store.list_managed_applications("alpha")] == ["managed"]
    # Retirement/deletion still use the file owner checks, not a projected
    # absence as permission to violate the aggregate invariant.
    current = store.get_application("alpha")
    with pytest.raises(Exception, match="managed Projects"):
        store.save_application(replace(current, lifecycle="retired", revision=2), expected_revision=1)
