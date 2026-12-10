from contextlib import asynccontextmanager

import pytest
from y_py import YDoc

from adaos.services.io_web import desktop
from adaos.services.workspaces import index
from adaos.services.yjs.scenario_projection import effective_branch, migrate_effective_branches, set_effective_branch


MEDIA = {"path": "/media/files/content/approved.png", "mime": "image/png", "sha256": "a" * 64}


@pytest.mark.asyncio
async def test_icon_override_survives_reopen_and_other_preferences_without_changing_page(monkeypatch):
    index.ensure_workspace("icon-test")
    index.ensure_workspace("other-test")
    doc = YDoc()
    with doc.begin_transaction() as txn:
        doc.get_map("ui").set(txn, "current_scenario", "active-app")
        set_effective_branch(doc, txn, "ui", "application", {"desktop": {"pageSchema": {"id": "active-app"}}})
        set_effective_branch(doc, txn, "data", "desktop", {"pageSchema": {"id": "active-app"}})
    assert migrate_effective_branches(doc)

    @asynccontextmanager
    async def get_doc(_):
        yield doc

    monkeypatch.setattr(desktop, "async_get_ydoc", get_doc)
    monkeypatch.setattr(desktop, "mutate_live_room", lambda *a, **kw: False)
    service = desktop.WebDesktopService()
    await service.set_icon_media("scenario:example", MEDIA, "icon-test")
    assert desktop.WebDesktopService().get_icon_media("icon-test") == {"scenario:example": MEDIA}
    index.set_workspace_icon_order_overlay("icon-test", ["scenario:example"])
    row = index.get_workspace("icon-test")
    assert row.desktop_overlay["iconMediaOverrides"] == {"scenario:example": MEDIA}
    assert service.get_icon_media("other-test") == {}
    state = effective_branch(doc, "data", "desktop")
    assert state["pageSchema"] == {"id": "active-app"}
    assert state["iconMediaOverrides"] == {"scenario:example": MEDIA}
    await service.set_icon_media("scenario:other", MEDIA, "icon-test")
    await service.set_icon_media("scenario:example", None, "icon-test")
    assert service.get_icon_media("icon-test") == {"scenario:other": MEDIA}


@pytest.mark.asyncio
@pytest.mark.parametrize("patch", [
    {"path": "https://example.org/image.png"}, {"path": "/media/files/content/../secret.png"},
    {"path": "/media/files/content/example.svg"}, {"mime": "text/html"}, {"sha256": "missing"},
    {"prompt": "private prompt"},
])
async def test_icon_override_rejects_nonlocal_or_unbounded_descriptor(patch):
    index.ensure_workspace("icon-test")
    service = desktop.WebDesktopService()
    with pytest.raises(ValueError, match="descriptor"):
        await service.set_icon_media("scenario:example", {**MEDIA, **patch}, "icon-test")
    assert service.get_icon_media("icon-test") == {}


@pytest.mark.asyncio
async def test_icon_customization_cannot_create_a_webspace():
    with pytest.raises(ValueError, match="does not exist"):
        await desktop.WebDesktopService().set_icon_media("scenario:example", MEDIA, "missing-dev")
    assert index.get_workspace("missing-dev") is None


def test_raster_override_survives_shared_core_cache_without_leaking_to_other_desktops():
    from adaos.services.agent_context import get_ctx
    from adaos.services.scenario import webspace_runtime as runtime_module

    runtime_module._RUNTIME.cache.clear_resolved_webspaces()
    runtime = runtime_module.WebspaceScenarioRuntime(get_ctx())
    common = dict(scenario_id="home", source_mode="workspace",
                  scenario_application={"desktop": {"pageSchema": {"id": "home"}}},
                  scenario_catalog={"apps": [], "widgets": []}, scenario_registry={"modals": [], "widgets": []},
                  live_state={}, skill_decls=[], skill_decls_fingerprint="none", desktop_scenarios=[],
                  scenario_source="test:home")
    outputs = []
    for name, overrides in [("one", {"scenario:example": MEDIA}), ("two", {})]:
        outputs.append(runtime.resolve_webspace(runtime_module.WebspaceResolverInputs(
            webspace_id=name, overlay_snapshot={"iconMediaOverrides": overrides}, **common)))
    assert runtime._last_resolver_debug["core_cache_hit"] is True
    assert outputs[0].desktop["iconMediaOverrides"] == {"scenario:example": MEDIA}
    assert outputs[1].desktop["iconMediaOverrides"] == {}
    assert outputs[0].application["desktop"]["pageSchema"]["id"] == "home"
    direct = runtime._resolve_webspace_uncached(runtime_module.WebspaceResolverInputs(
        webspace_id="one", overlay_snapshot={"iconMediaOverrides": {"scenario:example": MEDIA}}, **common))
    assert direct.desktop["iconMediaOverrides"] == outputs[0].desktop["iconMediaOverrides"]


def test_shared_resolver_cache_uses_room_notice_cut_and_refreshes_only_changed_input(monkeypatch):
    from adaos.services.agent_context import get_ctx
    from adaos.services.component_updates import ComponentUpdateService
    from adaos.services.scenario import webspace_runtime as runtime_module

    runtime_module._RUNTIME.cache.clear_resolved_webspaces()
    runtime = runtime_module.WebspaceScenarioRuntime(get_ctx())
    cuts = {"one": {"notice_id": "one-beta", "stage": "beta"},
            "two": {"notice_id": "two-stable", "stage": "stable"}}
    reads = []

    def batch(_self, refs, *, placement_webspace_id):
        reads.append((tuple(refs), placement_webspace_id))
        assert placement_webspace_id in cuts, "Never read the synthetic shared-core room"
        return {("scenario", "other"): dict(cuts[placement_webspace_id])}

    monkeypatch.setattr(ComponentUpdateService, "current_component_metadata_batch", batch)
    def resolve(room):
        return runtime.resolve_webspace(runtime_module.WebspaceResolverInputs(
            webspace_id=room, scenario_id="home", source_mode="workspace",
            scenario_application={"desktop": {"pageSchema": {"id": "home"}}},
            scenario_source="test:home", desktop_scenarios=[("other", "Other")],
            skill_decls_fingerprint="none",
        ))
    def notice(output):
        entry = next(item for item in output.catalog["apps"] if item["id"] == "scenario:other")
        return entry["_adaos"]["componentUpdate"]

    assert notice(resolve("one")) == cuts["one"]
    assert notice(resolve("two")) == cuts["two"]
    assert runtime._last_resolver_debug["core_cache_hit"] is False
    assert notice(resolve("one")) == cuts["one"]
    assert runtime._last_resolver_debug["cache_hit"] is True
    cuts["one"] = {"notice_id": "one-stable", "stage": "stable"}
    assert notice(resolve("one")) == cuts["one"]
    assert runtime._last_resolver_debug["cache_hit"] is False
    assert reads == [((("scenario", "home"), ("scenario", "other")), room)
                     for room in ("one", "two", "one", "one")]
