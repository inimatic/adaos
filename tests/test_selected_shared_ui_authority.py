from pathlib import Path
import json
from types import SimpleNamespace

import pytest

from adaos.services.applications import runtime_selection
from adaos.services.applications.runtime_channel import RuntimeChannelConflict
from adaos.services.applications.trial_runtime import TrialRuntimeUnavailable
from adaos.services.scenario.webspace_components.resolution import (
    WebspaceResolutionService, _selected_shared_skill_decls,
)


def scoped_provider(monkeypatch, resolve):
    # These fixtures supply execution/UI authority, not Application display records.
    monkeypatch.setattr(runtime_selection, "presentation_metadata", lambda *_, **__: None)
    monkeypatch.setattr(runtime_selection, "selected_application", lambda ctx, host, kind, name, **kwargs:
        SimpleNamespace(application_id=name, release_digest="selected-release", runtime_root_ref="trial:selected"))
    monkeypatch.setattr(runtime_selection, "selected_trial_exact", lambda ctx, host, app, digest, kind, name, **kwargs:
        resolve(ctx, host, kind, name))
    monkeypatch.setattr(runtime_selection, "selected_trial", lambda *_:
        pytest.fail("UI cannot use an unqualified/global Trial"))


@pytest.mark.parametrize("authority", [None, SimpleNamespace(runtime_root_ref="workspace")])
def test_workspace_shared_ui_cannot_inherit_a_beta_from_another_host(monkeypatch, authority):
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *args, **kwargs: authority)
    monkeypatch.setattr(runtime_selection, "selected_trial", lambda *_:
        pytest.fail("Foreign Beta cannot override selected Workspace"))
    monkeypatch.setattr(runtime_selection, "selected_trial_exact", lambda *_:
        pytest.fail("Workspace must not admit a Trial"))
    runtime = SimpleNamespace(ctx=object())
    operations = SimpleNamespace(local_node_id=lambda: "local")
    declarations = [{"skill": "provider", "ui_owner": "shared"}]
    assert _selected_shared_skill_decls(runtime, operations, "stable-host", "workspace", declarations) == declarations


def test_shared_ui_uses_selected_provider_without_preparing_executor(monkeypatch):
    calls = []
    package = object()
    source = Path("selected/skills/provider")
    provider = SimpleNamespace(component=lambda kind, skill: package,
        verified_source=lambda item: source,
        identity=lambda skill: {"release_digest": "beta", "package_digest": "exact"})
    scoped_provider(monkeypatch, lambda *args: provider)
    def load(skill, space, **kwargs):
        calls.append((skill, space, kwargs))
        return {"skill": skill, "node_id": "local", "ui_owner": "shared", "version": "2.0.0"}
    runtime = SimpleNamespace(ctx=object(), _load_webui=load)
    operations = SimpleNamespace(local_node_id=lambda: "local")
    own = {"skill": "own", "node_id": "local", "ui_owner": "node"}
    remote = {"skill": "provider", "node_id": "remote", "ui_owner": "shared"}
    shared = {"skill": "provider", "node_id": "local", "ui_owner": "shared", "version": "1.0.0"}
    result = _selected_shared_skill_decls(runtime, operations, "desktop", "workspace", [own, shared, remote])
    assert result[0] == own and result[2] == remote
    assert result[1]["version"] == "2.0.0"
    assert result[1]["application_runtime"]["release_digest"] == "beta"
    assert calls == [("provider", "trial", {"root_override": source.parent,
                      "source_authority_override": "selected_shared_application"})]


def test_dev_ui_never_uses_production_shared_selection(monkeypatch):
    monkeypatch.setattr(runtime_selection, "selected_trial", lambda *args: pytest.fail("DEV cannot use production authority"))
    declarations = [{"skill": "provider", "ui_owner": "shared"}]
    assert _selected_shared_skill_decls(object(), object(), "desktop-dev", "dev", declarations) is declarations


def test_bound_materialization_waits_for_the_prepared_ui_owner_profile(monkeypatch, tmp_path):
    ctx = SimpleNamespace(
        paths=SimpleNamespace(state_dir=lambda: tmp_path),
        application_registry_profile_required=True,
    )
    monkeypatch.setattr(runtime_selection, "application_workspace_is_dev", lambda *_: False)
    monkeypatch.setattr(runtime_selection, "_observe_selection_fingerprint",
                        lambda *_: pytest.fail("bound UI read expanded the legacy Application inventory"))
    with pytest.raises(TrialRuntimeUnavailable, match="component projection is not prepared"):
        WebspaceResolutionService().prepare_external_inputs(
            SimpleNamespace(ctx=ctx), object(), "desktop", "chat",
            source_mode="workspace", skill_decls=(), skill_decls_fingerprint="bound",
            materialization_identity={"application_id": "chat", "application_release_digest": "sha256:" + "a" * 64},
        )


@pytest.mark.parametrize("source", ["local_trial", "stable_installation"])
def test_review_candidate_only_comes_from_the_local_immutable_modal(monkeypatch, source):
    from adaos.services.scenario.webspace_components.resolution import _apply_component_metadata

    identity = {"candidate_id": "subscribed", "package_digest": "package", "release_digest": "release",
                "runtime_root": "private-path"}
    authority = SimpleNamespace(source=source, application_id="provider-app", release_digest="release", runtime_root_ref="trial:c")
    provider = SimpleNamespace(component=lambda *_: object(), verified_source=lambda *_: Path("slot/skills/provider"),
                               identity=lambda *_: identity)
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *_, **kw: authority)
    monkeypatch.setattr(runtime_selection, "selected_trial_exact", lambda *_, **kw: provider)
    runtime = SimpleNamespace(ctx=object(), _load_webui=lambda *_, **kw: {"skill": "provider", "ui_owner": "shared"})
    ops = SimpleNamespace(local_node_id=lambda: "local")
    fake = {"skill": "provider", "ui_owner": "shared", "review_candidate": {"runtime_root": "fake-secret"}}
    remote = {**fake, "node_id": "elsewhere"}
    local, other = _selected_shared_skill_decls(runtime, ops, "desk", "workspace", [fake, remote])
    proof = dict(candidate_id="subscribed", package_digest="package", release_digest="release",
                 webspace_id="desk", node_id="local", source=source, application_id="provider-app")
    assert local["review_candidate"] == proof and "review_candidate" not in other
    assert "review_candidate" not in _selected_shared_skill_decls(runtime, ops, "desk-dev", "dev", [fake])[0]
    raw_modal = {"_adaos": {"reviewCandidate": {"runtime_root": "injected"}},
                 "schema": {"_adaos": {"reviewCandidate": {"candidate_id": "forged"}, "other": 1}}}
    args = {"component_id": "provider", "component_type": "skill"}
    assert _apply_component_metadata(raw_modal, **args, review_candidate=proof)["_adaos"]["reviewCandidate"] == proof
    unselected = _apply_component_metadata(raw_modal, **args)
    assert "reviewCandidate" not in unselected["_adaos"] and unselected["schema"]["_adaos"] == {"other": 1}


def test_materialization_classifies_workspace_once_for_shared_ui(monkeypatch, tmp_path):
    from adaos.services.workspaces import index

    workspace_reads = []

    def get_workspace_kind(webspace_id):
        workspace_reads.append(webspace_id)
        return "workspace"

    monkeypatch.setattr(index, "get_workspace_kind", get_workspace_kind)
    monkeypatch.setattr(runtime_selection, "ApplicationStore", lambda _: SimpleNamespace(
        list_runtime_selections=lambda: (), list_installations=lambda: (),
    ))
    monkeypatch.setattr(runtime_selection, "presentation_metadata", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(runtime_selection, "trial_launcher_entries", lambda *_args: [])
    monkeypatch.setattr(runtime_selection, "trial_launcher_icon_resources", lambda *_args: {})
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path))
    operations = SimpleNamespace(local_node_id=lambda: "local", fingerprint_json_like=json.dumps,
        scenario_materialization_contract=lambda *_args, **_kwargs: {})
    declarations = [{"skill": name, "ui_owner": "shared"} for name in ("first", "second", "third")]

    result, _, _ = WebspaceResolutionService().prepare_external_inputs(
        SimpleNamespace(ctx=ctx), operations, "desktop", "chat", source_mode="workspace",
        skill_decls=declarations, skill_decls_fingerprint="workspace",
    )

    assert result == declarations
    assert workspace_reads == ["desktop"]


def test_scenario_navigation_preserves_admission_failure_without_workspace_fallback(monkeypatch):
    from adaos.services.scenario import webspace_runtime

    def expired(*args):
        raise TrialRuntimeUnavailable("Trial has expired")
    monkeypatch.setattr(webspace_runtime, "get_ctx", lambda: object())
    monkeypatch.setattr(runtime_selection, "selected_application", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime_selection, "selected_trial", expired)
    monkeypatch.setattr(webspace_runtime, "_scenario_exists_for_switch", lambda *args, **kwargs:
        pytest.fail("Expired selected Trial cannot use Workspace"))
    assert webspace_runtime._scenario_exists_in_webspace("chat", space="workspace", webspace_id="desktop") is False
    with pytest.raises(TrialRuntimeUnavailable, match="Trial has expired"):
        webspace_runtime._scenario_switch_operations("desktop").scenario_exists_for_switch("chat", space="workspace")


def test_invalid_selected_shared_ui_does_not_fall_back_to_workspace(monkeypatch):
    def unavailable(*args):
        raise TrialRuntimeUnavailable("selected provider expired")
    scoped_provider(monkeypatch, unavailable)
    with pytest.raises(TrialRuntimeUnavailable, match="expired"):
        _selected_shared_skill_decls(SimpleNamespace(ctx=object()), SimpleNamespace(local_node_id=lambda: "local"),
            "desktop", "workspace", [{"skill": "provider", "ui_owner": "shared"}])


@pytest.mark.parametrize("error_type", [TrialRuntimeUnavailable, RuntimeChannelConflict])
def test_unavailable_ambient_shared_ui_does_not_break_an_unrelated_trial(monkeypatch, error_type):
    def unavailable(*args):
        raise error_type("selected provider unavailable")

    scoped_provider(monkeypatch, unavailable)
    runtime = SimpleNamespace(ctx=object(), _load_webui=lambda *_args, **_kwargs:
        pytest.fail("Unavailable selected UI must not fall back to Workspace"))
    declarations = [{"skill": "own", "ui_owner": "node"},
                    {"skill": "expired_other_app", "ui_owner": "shared"}]
    assert _selected_shared_skill_decls(runtime, SimpleNamespace(local_node_id=lambda: "local"),
        "desktop", "workspace", declarations, required_skills={"own"}) == [declarations[0]]


@pytest.mark.parametrize("error_type", [TrialRuntimeUnavailable, RuntimeChannelConflict])
def test_unavailable_required_shared_ui_still_blocks_its_application(monkeypatch, error_type):
    def unavailable(*args):
        raise error_type("required provider unavailable")

    scoped_provider(monkeypatch, unavailable)
    with pytest.raises(error_type, match="required provider unavailable"):
        _selected_shared_skill_decls(SimpleNamespace(ctx=object()), SimpleNamespace(local_node_id=lambda: "local"),
            "desktop", "workspace", [{"skill": "provider", "ui_owner": "shared"}], required_skills={"provider"})


@pytest.mark.parametrize("ambient_available", [True, False])
def test_prepared_trial_snapshot_keeps_available_ambient_shared_providers(monkeypatch, tmp_path, ambient_available):
    scene_source = tmp_path / "scene"
    scene_source.mkdir()
    (scene_source / "webui.json").write_text("{}", encoding="utf-8")
    scene = SimpleNamespace(root=tmp_path, candidate_id="scene-candidate", project_id="chat",
        release_digest="chat-beta", component=lambda *_: object(), verified_source=lambda _: scene_source,
        packages=(SimpleNamespace(kind="skill", artifact_id="chat"),))
    provider = SimpleNamespace(component=lambda *_: object(),
        verified_source=lambda _: tmp_path / "selected/skills/provider",
        identity=lambda _: {"release_digest": "provider-beta"})
    def resolve(ctx, host, kind, name):
        if kind == "scenario":
            return scene
        if not ambient_available:
            raise TrialRuntimeUnavailable("ambient provider expired")
        return provider
    scoped_provider(monkeypatch, resolve)
    monkeypatch.setattr(runtime_selection, "trial_launcher_entries", lambda *_: [])
    monkeypatch.setattr(runtime_selection, "trial_launcher_icon_resources", lambda *_: {})
    owned = [{"skill": "chat", "node_id": "local", "ui_owner": "node"}]
    ambient = [{"skill": "provider", "node_id": "local", "ui_owner": "shared"}]
    runtime = SimpleNamespace(ctx=object(), _collect_skill_decls_from_root=lambda _: owned,
        _collect_skill_decls=lambda **_: ambient,
        _load_webui=lambda *args, **kwargs: {**ambient[0], "version": "2.0.0"})
    operations = SimpleNamespace(local_node_id=lambda: "local", fingerprint_json_like=json.dumps,
                                  scenario_materialization_contract=lambda *args, **kwargs: {})
    declarations, _, _ = WebspaceResolutionService().prepare_external_inputs(
        runtime, operations, "desktop", "chat", source_mode="workspace",
        skill_decls=owned, skill_decls_fingerprint="trial-only")
    assert [item["skill"] for item in declarations] == (["chat", "provider"] if ambient_available else ["chat"])
    if ambient_available:
        assert declarations[1]["version"] == "2.0.0"


@pytest.mark.parametrize("provider_required", [False, True])
@pytest.mark.parametrize("runtime_selected", [True, False], ids=["selected", "installed"])
def test_workspace_application_uses_exact_release_to_scope_shared_ui(
    monkeypatch, tmp_path, provider_required, runtime_selected,
):
    def expired(*args):
        raise TrialRuntimeUnavailable("shared provider expired")

    scoped_provider(monkeypatch, expired)
    selected = runtime_selection.selected_application

    def application_authority(ctx, host, kind, name, **kwargs):
        if kind != "scenario":
            return selected(ctx, host, kind, name, **kwargs)
        if not runtime_selected and not kwargs["installed_compatibility"]:
            return None
        return SimpleNamespace(application_id="chat", release_digest="chat-release", runtime_root_ref="workspace")

    monkeypatch.setattr(runtime_selection, "selected_application", application_authority)
    component_reads = []
    def component_keys(app, release):
        component_reads.append((app, release))
        return (("scenario", "chat"), ("skill", "provider" if provider_required else "chat_service"))
    monkeypatch.setattr("adaos.services.applications.store.ApplicationStore", lambda state:
        SimpleNamespace(release_component_keys=component_keys))
    monkeypatch.setattr(runtime_selection, "trial_launcher_entries", lambda *_: [])
    monkeypatch.setattr(runtime_selection, "trial_launcher_icon_resources", lambda *_: {})
    runtime = SimpleNamespace(ctx=SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: tmp_path)),
        _load_webui=lambda *_args, **_kwargs: pytest.fail("Expired selected provider must not use Workspace"))
    operations = SimpleNamespace(local_node_id=lambda: "local", fingerprint_json_like=json.dumps,
        scenario_materialization_contract=lambda *args, **kwargs: {})
    owned = {"skill": "chat_service", "ui_owner": "node"}
    def prepare():
        return WebspaceResolutionService().prepare_external_inputs(runtime, operations, "desktop", "chat",
            source_mode="workspace", skill_decls=[owned, {"skill": "provider", "ui_owner": "shared"}],
            skill_decls_fingerprint="workspace")
    if provider_required:
        with pytest.raises(TrialRuntimeUnavailable, match="shared provider expired"):
            prepare()
    else:
        declarations, _, external = prepare()
        assert declarations == [owned]
        assert external["trial_active"] is False
    assert component_reads == [("chat", "chat-release")]


def test_verified_shared_ui_is_cached_but_selection_is_rechecked(monkeypatch, tmp_path):
    checks, reads = [], []
    package = SimpleNamespace(digest="package")
    provider = SimpleNamespace(root=tmp_path, release_digest="release",
        component=lambda *_: package, verified_source=lambda _: tmp_path / "skills/provider",
        identity=lambda _: {"release_digest": "release"})
    def selected(*args):
        checks.append(True)
        return provider
    def load(*args, **kwargs):
        reads.append(True)
        return {"skill": "provider", "registry": {"widgets": {"trusted": {}}}}
    scoped_provider(monkeypatch, selected)
    annotation = {'stage': 'beta'}
    def notices(refs, *, placement_webspace_id):
        assert placement_webspace_id == "desktop"
        return {ref: dict(annotation) for ref in refs}
    monkeypatch.setattr("adaos.services.component_updates.ComponentUpdateService",
                        lambda: SimpleNamespace(current_component_metadata_batch=notices))
    runtime = SimpleNamespace(ctx=object(), _load_webui=load)
    operations = SimpleNamespace(local_node_id=lambda: "local")
    declarations = [{"skill": "provider", "ui_owner": "shared"}]
    first = _selected_shared_skill_decls(runtime, operations, "desktop", "workspace", declarations)
    assert first[0]['component_update']['stage'] == 'beta'
    first[0]["registry"]["widgets"]["untrusted"] = {}
    annotation['stage'] = 'stable'
    second = _selected_shared_skill_decls(runtime, operations, "desktop", "workspace", declarations)
    assert second[0]['component_update']['stage'] == 'stable'
    assert "untrusted" not in second[0]["registry"]["widgets"]
    assert len(checks) == 2 and len(reads) == 1
    def expired(*args):
        raise TrialRuntimeUnavailable("expired after cached observation")
    scoped_provider(monkeypatch, expired)
    with pytest.raises(TrialRuntimeUnavailable, match="expired after"):
        _selected_shared_skill_decls(runtime, operations, "desktop", "workspace", declarations)


def test_selected_shared_provider_metadata_is_one_scoped_batch_without_mutating_source(monkeypatch, tmp_path):
    def provider(_ctx, _room, _kind, skill):
        return SimpleNamespace(component=lambda *_: object(),
            verified_source=lambda _: tmp_path / "skills" / skill,
            identity=lambda _: {"release_digest": "release"})

    scoped_provider(monkeypatch, provider)
    sources = {skill: {"skill": skill, "component_update": {"notice_id": "foreign"}}
               for skill in ("first", "second")}
    reads = []

    def notices(refs, *, placement_webspace_id):
        reads.append((tuple(refs), placement_webspace_id))
        return {("skill", "second"): {"notice_id": "local"}}

    monkeypatch.setattr("adaos.services.component_updates.ComponentUpdateService",
                        lambda: SimpleNamespace(current_component_metadata_batch=notices))
    runtime = SimpleNamespace(ctx=object(), _load_webui=lambda skill, *_args, **_kwargs: sources[skill])
    operations = SimpleNamespace(local_node_id=lambda: "local")
    remote = {"skill": "third", "ui_owner": "shared", "node_id": "remote"}
    declarations = [{"skill": name, "ui_owner": "shared"} for name in sources] + [remote]

    resolved = _selected_shared_skill_decls(runtime, operations, "room", "workspace", declarations)
    assert reads == [((("skill", "first"), ("skill", "second")), "room")]
    assert "component_update" not in resolved[0]
    assert resolved[1]["component_update"] == {"notice_id": "local"}
    assert resolved[2] == remote
    assert all(source["component_update"] == {"notice_id": "foreign"} for source in sources.values())
