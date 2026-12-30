from types import SimpleNamespace
import asyncio
import logging

import pytest

from adaos.services.applications import runtime_selection
from adaos.services.scenario import webspace_runtime
from adaos.services.scenario.webspace_runtime import canonical_materialization_identity


def test_dev_projection_space_does_not_open_workspace_catalog(monkeypatch) -> None:
    monkeypatch.setattr(
        webspace_runtime.workspace_index,
        "get_workspace",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("DEV source mode must not require SQLite")
        ),
    )

    assert webspace_runtime._resolve_projection_refresh_space("desktop-dev") == "dev"


def test_prefixed_content_fingerprints_cannot_share_revision_cache_identity():
    first = canonical_materialization_identity(webspace_id="desktop-dev", scenario_id="retouch", revision="same-task",
        source_fingerprint="automation:sha256:" + "a" * 64)
    second = canonical_materialization_identity(webspace_id="desktop-dev", scenario_id="retouch", revision="same-task",
        source_fingerprint="automation:sha256:" + "b" * 64)
    assert first["source_fingerprint"] != second["source_fingerprint"]
    assert first["key"] != second["key"] and first["key_hash"] != second["key_hash"]


def test_builder_owner_derives_fingerprint_from_exact_decorated_content(monkeypatch):
    from adaos.services.scenario.webspace_components.builder_publication import WebspaceBuilderPublicationService
    from adaos.services.resources.prototype import prototype_webui_digest
    content = {"ui": {"application": {"desktop": {"pageSchema": {"title": "active: reviewed", "_adaos": {"releaseStage": "ALPHA"}}}}}}
    service = WebspaceBuilderPublicationService()
    monkeypatch.setattr(service, "preview_content_override", lambda *a, **kw: (content, "dev", None))
    state = SimpleNamespace(is_dev=True, source_mode="dev", kind="dev", effective_home_scenario="fixture",
        home_scenario="fixture", current_scenario_overlay="fixture", current_scenario="fixture", ui_overlay={})
    captured = []
    async def resolve(*args, **kwargs):
        return state, "fixture", "explicit"
    async def rebuild(*args, **kwargs):
        captured.append(kwargs)
        return {"ok": True, "accepted": True}
    class Runtime:
        _last_skill_decls_fingerprint = "skills:prepared"

        def _collect_skill_decls(self, _mode):
            return [{"skill": "retouch_skill", "space": "dev"}]

    binding = {
        "profile_id": "mock",
        "mode": "mock",
        "fingerprint": "sha256:mock",
    }
    operations = SimpleNamespace(resolve_rebuild_scenario_target=resolve,
        preflight_validated_scenario=lambda *a, **kw: ("fixture", "explicit", {"ok": True}),
        workspace_index=SimpleNamespace(get_workspace=lambda *a: state, set_workspace_manifest=lambda *a, **kw: state),
        canonical_materialization_identity=canonical_materialization_identity,
        prepare_dev_prototype_dependencies=lambda *a, **kw: {
            "ok": True,
            "fingerprint": "sha256:dependencies",
            "data_binding": binding,
        },
        scenario_runtime_type=Runtime,
        payload_command_trace=lambda value: {},
        rebuild_webspace_from_sources=rebuild, elapsed_ms=lambda *a: 0, logger=logging.getLogger("test.materialization"))
    result = asyncio.run(service.apply_revision_materialization("fixture-dev", scenario_id="fixture",
        revision="paid-task", preview_stage="automation", operations=operations))
    assert result["materialization_identity"]["source_fingerprint"].endswith(prototype_webui_digest(content).removeprefix("sha256:"))
    assert result["materialization_identity"]["data_binding"] == binding
    assert result["dependency_preflight"]["ok"] is True
    assert captured[0]["skill_decls_fingerprint"] == "skills:prepared"
    assert captured[0]["materialization_identity"] == result["materialization_identity"]


def test_canonical_materialization_identity_is_access_scoped() -> None:
    first = canonical_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="todo_list_5b9319fa",
        revision="021",
        source_fingerprint="abcdef1234567890",
        roles=["Editor", "admin", "editor", ""],
    )
    second = canonical_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="todo_list_5b9319fa",
        revision="021",
        source_fingerprint="abcdef1234567890",
        user_id="guest",
        roles=["admin", "editor"],
    )
    different_access = canonical_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="todo_list_5b9319fa",
        revision="021",
        source_fingerprint="abcdef1234567890",
        user_id="alice",
        roles=["admin"],
    )

    assert first["user_id"] == "guest"
    assert first["guest"] is True
    assert first["roles"] == ["admin", "editor"]
    assert first["key"] == second["key"]
    assert first["key_hash"] == second["key_hash"]
    assert different_access["key"] != first["key"]
    assert "policy-" not in first["key"]


def test_canonical_materialization_identity_uses_current_without_revision_or_source() -> None:
    identity = canonical_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="todo_list_5b9319fa",
        user_id="",
        roles=None,
    )

    assert identity["user_id"] == "guest"
    assert identity["revision"] is None
    assert identity["source_fingerprint"] is None
    assert ":current:guest:" in identity["key"]


def test_canonical_materialization_identity_pins_application_release() -> None:
    first = canonical_materialization_identity(
        webspace_id="desktop",
        scenario_id="mail_focus_reader",
        application_id="mail_focus_reader",
        application_release_digest="sha256:first",
    )
    second = canonical_materialization_identity(
        webspace_id="desktop",
        scenario_id="mail_focus_reader",
        application_id="mail_focus_reader",
        application_release_digest="sha256:second",
    )

    assert first["application_id"] == "mail_focus_reader"
    assert first["application_release_digest"] == "sha256:first"
    assert first["key"] != second["key"]
    assert first["key_hash"] != second["key_hash"]


def test_canonical_materialization_identity_pins_external_dependencies() -> None:
    first = canonical_materialization_identity(
        webspace_id="desktop",
        scenario_id="web_desktop",
        dependencies_fingerprint="catalog:first",
    )
    second = canonical_materialization_identity(
        webspace_id="desktop",
        scenario_id="web_desktop",
        dependencies_fingerprint="catalog:second",
    )

    assert first["dependencies_fingerprint"] == "catalog_first"
    assert first["key"] != second["key"]
    assert first["key_hash"] != second["key_hash"]


def test_canonical_materialization_identity_separates_mock_and_live_data() -> None:
    mock = canonical_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="retouch",
        data_binding={
            "profile_id": "mock",
            "mode": "mock",
            "fingerprint": "sha256:mock",
        },
    )
    live = canonical_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="retouch",
        data_binding={
            "profile_id": "drive",
            "mode": "live_readonly",
            "fingerprint": "sha256:drive",
        },
    )

    assert mock["data_binding"]["mode"] == "mock"
    assert live["data_binding"]["mode"] == "live_readonly"
    assert mock["key_hash"] != live["key_hash"]


@pytest.fixture
def materialization_cut(monkeypatch):
    from adaos.services import application_registry_projection
    from adaos.services.applications.registry_navigation import MaterializationReadCut

    cut = [MaterializationReadCut(1, "epoch", "desktop-cut")]
    navigation = SimpleNamespace(materialization_cut=lambda **_: cut[0])
    monkeypatch.setattr(application_registry_projection, "ApplicationRegistryProjection",
                        lambda _state: SimpleNamespace(navigation=navigation))
    return cut


def test_workspace_materialization_identity_tracks_launcher_authority(monkeypatch, tmp_path, materialization_cut):
    authority = ["first"]
    slow_logs = []
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(
        webspace_runtime._log,
        "warning",
        lambda message, *args: slow_logs.append(message % args),
    )
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(
        webspace_runtime,
        "_scenario_source_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "workspace:home",
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_skill_sources_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "skills",
    )
    monkeypatch.setattr(webspace_runtime, "_elapsed_ms", lambda _started: 300.0)
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime_selection, "indexed_trial_resolution", lambda *_args, **_kwargs: (None, None))
    monkeypatch.setattr(
        runtime_selection,
        "addressed_runtime_authority_fingerprint",
        lambda *_args, **_kwargs: authority[0],
    )
    monkeypatch.setattr(
        webspace_runtime.WebspaceScenarioRuntime,
        "_list_desktop_scenarios",
        lambda *_args, **_kwargs: [("site_studio", "Site Studio", "color-wand")],
    )

    phases = {}
    first = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop",
        scenario_id="web_desktop",
        source_mode="workspace",
        timing_sink=phases,
    )
    authority[0] = "second"
    second = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop",
        scenario_id="web_desktop",
        source_mode="workspace",
    )

    assert first is not None and second is not None
    assert {"desktop_catalog", "runtime_authority", "desktop_overlay", "selected_application"} <= phases.keys()
    assert all(duration >= 0 for duration in phases.values())
    assert "timing_sink" not in first
    assert first["dependencies_fingerprint"] != second["dependencies_fingerprint"]
    assert first["key_hash"] != second["key_hash"]
    assert any("runtime_authority_source=addressed_profile_no_selection" in item for item in slow_logs)
    materialization_cut[0] = None
    monkeypatch.setattr(runtime_selection, "selected_application",
                        lambda *_args, **_kwargs: pytest.fail("identity used unprepared Application authority"))
    monkeypatch.setattr(runtime_selection, "indexed_trial_resolution",
                        lambda *_args, **_kwargs: pytest.fail("identity looked up a Trial before preparation"))
    assert webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop", scenario_id="web_desktop", source_mode="workspace",
    ) is None


def test_prepared_materialization_without_selection_reports_addressed_profile(
    monkeypatch,
    tmp_path,
    materialization_cut,
) -> None:
    slow_logs = []
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: ctx)
    monkeypatch.setattr(webspace_runtime, "_elapsed_ms", lambda _started: 300.0)
    monkeypatch.setattr(
        webspace_runtime._log,
        "warning",
        lambda message, *args: slow_logs.append(message % args),
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_skill_sources_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "skills",
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_scenario_source_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "workspace:scenario",
    )
    monkeypatch.setattr(webspace_runtime, "describe_webspace_overlay_state", lambda *_: {})
    monkeypatch.setattr(
        webspace_runtime.WebspaceScenarioRuntime,
        "_list_desktop_scenarios",
        lambda *_args, **_kwargs: [],
    )
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime_selection, "indexed_trial_resolution", lambda *_args, **_kwargs: (None, None))

    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop",
        scenario_id="scenario",
        source_mode="workspace",
    )

    assert identity is not None
    assert any("runtime_authority_source=addressed_profile_no_selection" in item for item in slow_logs)


@pytest.mark.parametrize(
    ("application_id", "application_release_digest"),
    [("mail_focus_reader", None), (None, "sha256:first")],
)
def test_canonical_materialization_identity_rejects_partial_application_authority(
    application_id: str | None,
    application_release_digest: str | None,
) -> None:
    with pytest.raises(ValueError, match="requires both"):
        canonical_materialization_identity(
            webspace_id="desktop",
            scenario_id="mail_focus_reader",
            application_id=application_id,
            application_release_digest=application_release_digest,
        )


def test_trial_materialization_uses_selected_package_as_exact_application_authority(
    monkeypatch,
    materialization_cut,
) -> None:
    trial = SimpleNamespace(
        project_id="legacy_project_name",
        candidate_id="candidate-42",
        release_digest="sha256:release-42",
    )
    def unexpected_workspace_source(*_args, **_kwargs):
        raise AssertionError("An exact immutable Trial must not scan the Workspace scenario")

    monkeypatch.setattr(
        webspace_runtime,
        "_scenario_source_fingerprint_for_materialization",
        unexpected_workspace_source,
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_skill_sources_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "skills",
    )
    authority = SimpleNamespace(application_id="web_desktop")
    monkeypatch.setattr(runtime_selection, "indexed_trial_resolution", lambda *_args, **_kwargs: (trial, authority))
    monkeypatch.setattr(runtime_selection, "addressed_runtime_authority_fingerprint", lambda *_args, **_kwargs: "trial-authority")
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(webspace_runtime.WebspaceScenarioRuntime, "_list_desktop_scenarios", lambda *_args, **_kwargs: [])

    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop",
        scenario_id="web_desktop",
        source_mode="workspace",
    )

    assert identity is not None
    assert identity["application_id"] == "web_desktop"
    assert identity["application_release_digest"] == "sha256:release-42"
    assert identity["source_fingerprint"] == "trial_sha256_release-42"


def test_dev_materialization_does_not_read_production_runtime_selections(
    monkeypatch,
) -> None:
    def unexpected(*_args, **_kwargs):
        raise AssertionError("DEV materialization must not inspect production selections")

    monkeypatch.setattr(
        webspace_runtime,
        "_scenario_source_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "dev:source",
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_skill_sources_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "dev-skills",
    )
    monkeypatch.setattr(runtime_selection.ApplicationStore, "list_webspace_runtime_selections", unexpected)
    monkeypatch.setattr(runtime_selection, "selected_trial", unexpected)
    monkeypatch.setattr(runtime_selection, "selected_application", unexpected)

    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop-dev",
        scenario_id="applications",
        source_mode="dev",
    )

    assert identity is not None
    assert identity["source_fingerprint"] == "dev_source"
    assert identity.get("application_id") is None
    assert identity.get("application_release_digest") is None


def test_stable_materialization_resolves_application_once_without_trial_scan(
    monkeypatch,
    materialization_cut,
) -> None:
    stable = runtime_selection.InstalledApplicationAuthority(
        application_id="media_center",
        release_digest="sha256:media",
        webspace_id="desktop",
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_scenario_source_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "workspace:media",
    )
    monkeypatch.setattr(
        webspace_runtime,
        "_skill_sources_fingerprint_for_materialization",
        lambda *_args, **_kwargs: "skills",
    )
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *_args, **_kwargs: stable)

    def unexpected_trial(*_args, **_kwargs):
        raise AssertionError("stable authority must not scan Trial runtime")

    monkeypatch.setattr(runtime_selection, "indexed_trial_resolution", unexpected_trial)
    monkeypatch.setattr(runtime_selection, "addressed_runtime_authority_fingerprint", lambda *_args, **_kwargs: "stable-authority")
    monkeypatch.setattr(webspace_runtime.WebspaceScenarioRuntime, "_list_desktop_scenarios", lambda *_args, **_kwargs: [])

    identity = webspace_runtime._scenario_switch_materialization_identity(
        webspace_id="desktop",
        scenario_id="media_center",
        source_mode="workspace",
    )

    assert identity is not None
    assert identity["application_id"] == "media_center"
    assert identity["application_release_digest"] == "sha256:media"


def test_stable_scenario_existence_uses_application_index_without_trial_scan(
    monkeypatch,
) -> None:
    stable = runtime_selection.InstalledApplicationAuthority(
        application_id="media_center",
        release_digest="sha256:media",
        webspace_id="desktop",
    )
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *_args: stable)

    def unexpected_trial(*_args, **_kwargs):
        raise AssertionError("stable scenario validation must not scan Trial runtime")

    monkeypatch.setattr(runtime_selection, "selected_trial", unexpected_trial)

    assert webspace_runtime._scenario_exists_in_webspace(
        "media_center", space="workspace", webspace_id="desktop"
    )


@pytest.mark.asyncio
async def test_switch_state_does_not_run_diagnostic_scenario_validation(
    monkeypatch,
) -> None:
    row = SimpleNamespace(
        workspace_id="desktop",
        title="Desktop",
        effective_kind="personal",
        effective_source_mode="workspace",
        is_dev=False,
        home_scenario="web_desktop",
        effective_home_scenario="web_desktop",
        home_scenario_ref_overlay=None,
        has_current_scenario_overlay=True,
        current_scenario_overlay="media_center",
    )
    reads = []
    def read_manifest(webspace_id):
        reads.append(webspace_id)
        return row
    monkeypatch.setattr(webspace_runtime.workspace_index, "get_workspace", read_manifest)

    def unexpected_validation(*_args, **_kwargs):
        raise AssertionError("switch admission must not run dashboard validation")

    monkeypatch.setattr(webspace_runtime, "_build_webspace_validation", unexpected_validation)

    state, manifest = await webspace_runtime._read_webspace_switch_snapshot("desktop")

    assert manifest is row
    assert reads == ["desktop"]
    assert state.current_scenario == "media_center"
    assert state.effective_home_scenario == "web_desktop"


def test_resolver_cache_is_scoped_to_exact_application_release(monkeypatch) -> None:
    monkeypatch.setattr(
        webspace_runtime,
        "_resolver_cache_keys",
        lambda _inputs: {
            "scenario": "same",
            "skills": "same",
            "desktop_scenarios": "same",
        },
    )

    def inputs(release_digest: str) -> SimpleNamespace:
        return SimpleNamespace(
            scenario_id="web_desktop",
            source_mode="workspace",
            scenario_source="application_trial",
            legacy_scenario_fallback=False,
            metadata={
                "materialization": {
                    "identity": {
                        "revision": "candidate-42",
                        "application_id": "web_desktop",
                        "application_release_digest": release_digest,
                    }
                }
            },
        )

    assert webspace_runtime._resolver_core_fingerprint(
        inputs("sha256:first")
    ) != webspace_runtime._resolver_core_fingerprint(inputs("sha256:second"))
