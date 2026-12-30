import hashlib
import json
import time
import traceback
import uuid
from types import SimpleNamespace

import pytest
import y_py as Y

from adaos.services.scenario.projection_service import apply_yjs_projection_value_to_doc
from adaos.services.scenario.webspace_components import resolution
from adaos.services.scenario.webspace_runtime import (
    WebspaceResolverOutputs,
    WebspaceResolverInputs,
    WebspaceScenarioRuntime,
    _resolved_outputs_to_materialized_payload,
    canonical_materialization_identity,
)
from adaos.services.yjs.gateway_ws import _room_effective_top_level_ready
from adaos.services.yjs.scenario_projection import active_projection, effective_branch, effective_map_snapshot, migrate_effective_branches


def test_workspace_first_sync_only_exposes_current_catalog_profile_for_retained_nodes():
    from adaos.apps.api.node_api import _read_ydoc_json_path
    from adaos.services.yjs import scenario_projection as projection

    release = 'sha256:' + 'b' * 64
    private = {
        "manifest": {"source_path": "fixture-private-native-manifest", "secret": "fixture-private-provider-secret"},
        "access": {"grant": "fixture-private-application-grant", "actor_chain": ["fixture-private-actor-chain"]},
        "release": {"validation": "fixture-private-validation-record", "package": "fixture-private-package-internal"},
    }
    restricted = {'id': 'scenario:beta', 'application_id': 'beta', 'application_release_digest': release, **private}
    layout_alias = {**restricted, 'id': 'layout:home:scenario:beta'}
    retained_action = {'id': 'legacy-home-pin', 'application_id': 'beta', **private,
                       'action': {'callHost': 'desktop.scenario.set', 'arguments': {'scenario_id': 'beta'}},
                       'runtime_selection': {'release_digest': release}}
    ambient = {'id': 'scenario:workspace_home'}
    member = {'id': 'node:member:scenario:remote', 'application_id': 'remote',
              'application_release_digest': 'sha256:' + 'c' * 64}
    legacy = {'apps': [restricted, layout_alias, retained_action, ambient, member], 'widgets': [],
              'applicationLaunchers': 'principal', 'application_registry': private}
    catalog = {'apps': [ambient, member], 'widgets': [], 'applicationLaunchers': 'principal'}
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        ui = doc.get_map('ui')
        ui.set(txn, 'current_scenario', 'web_desktop')
        nodes, current = projection.open_projection(ui, txn, 'web_desktop', 'owner-cut')
        projection.write_projection_branch(current, txn, 'data.catalog', legacy)
        projection.commit_projection(doc, txn, 'web_desktop', nodes, current, 'exact-home-hash')
        nodes.set(txn, 'older', Y.YMap({'scope': 'owner-cut'}))
        projection.write_projection_branch(nodes.get('older'), txn, 'data.catalog', {
            **legacy, 'resources': {'opaque': 'x' * 4000},
        })
        doc.get_map('data').set(txn, 'catalog', legacy)
        doc.get_map('data').set(txn, 'personal_value', 'keep')

    before = Y.encode_state_as_update(doc)
    assert release.encode() in before and b"fixture-private-native-manifest" in before
    found, retained_http_catalog = _read_ydoc_json_path(doc, 'data/catalog/apps', shared_workspace_catalog=True)
    assert found and retained_http_catalog == catalog['apps']
    assert _read_ydoc_json_path(doc, 'data/catalog/application_registry', shared_workspace_catalog=True) == (False, None)
    with doc.begin_transaction() as txn:
        projection.protect_shared_workspace_launcher_catalogs(doc, txn)
    update = Y.encode_state_as_update(doc)
    assert release.encode() not in update
    assert b"fixture-private-" not in update
    replica = Y.YDoc()
    Y.apply_update(replica, update)
    assert json.loads(replica.get_map('data').get('catalog').to_json()) == catalog
    assert replica.get_map('data').get('personal_value') == 'keep'
    assert projection.effective_branch(replica, 'data', 'catalog') == catalog
    ui = replica.get_map('ui')
    retained = ui.get('application_projections').get('older')
    assert projection.decode_projection_branch(retained.get('data.catalog')) == {
        **catalog, 'resources': {'opaque': 'x' * 4000},
    }
    assert ui.get('current_scenario') == 'web_desktop'
    assert ui.get('active_projection')['payload_hash'] == 'exact-home-hash'
    with doc.begin_transaction() as txn:
        projection.protect_shared_workspace_launcher_catalogs(doc, txn)
    assert Y.encode_state_as_update(doc) == update


def test_shared_layout_projects_only_currently_shared_launcher_references():
    from adaos.apps.api.node_api import _read_ydoc_json_path
    from adaos.services.named_entity_projection import protect_shared_workspace_named_entities
    from adaos.services.yjs import scenario_projection as projection

    hidden = 'layout:sample:scenario:private_fixture'
    public = 'scenario:workspace_home'
    private = {'id': hidden, 'application_id': 'private_fixture', 'application_release_digest': 'sha256:' + 'b' * 64}
    catalog = {'apps': [private, {'id': public}], 'applicationLaunchers': 'principal'}
    installed = {'apps': [hidden, public], 'widgets': ['existing-widget']}
    icon = {'path': '/media/files/content/example.png', 'mime': 'image/png', 'sha256': 'c' * 64}
    layout = {'installed': installed, 'pinnedApplications': [hidden, public], 'iconOrder': [hidden, public],
              'iconMediaOverrides': {hidden: icon, public: icon}, 'pinnedWidgets': [{'id': 'existing-widget'}]}
    expected_installed = {'apps': [public], 'widgets': ['existing-widget']}
    expected_layout = {**layout, 'installed': expected_installed, 'pinnedApplications': [public], 'iconOrder': [public],
                       'iconOrderPositions': {public: 1}, 'iconMediaOverrides': {public: icon}}
    doc = Y.YDoc()
    with doc.begin_transaction() as txn:
        ui, data = doc.get_map('ui'), doc.get_map('data')
        registry = doc.get_map('registry')
        scenario_label = {'canonical_ref': 'scenario:private_fixture', 'kind': 'scenario', 'display_label': 'Private fixture'}
        assistant = {'canonical_ref': 'assistant:workspace', 'kind': 'assistant', 'display_label': 'Assistant'}
        local_desktop = {'canonical_ref': 'webspace:desktop', 'kind': 'webspace', 'display_label': 'Home'}
        other_desktop = {'canonical_ref': 'webspace:private_workspace', 'kind': 'webspace', 'display_label': 'Private Workspace'}
        skill = {'canonical_ref': 'skill:private_skill', 'kind': 'skill', 'display_label': 'Private Skill'}
        modal = {'canonical_ref': 'modal:private_modal', 'kind': 'modal', 'display_label': 'Private Modal'}
        identity_rows = (scenario_label, assistant, local_desktop, other_desktop, skill, modal)
        conflict = {'label': 'Private fixture', 'candidates': [scenario_label, assistant]}
        registry.set(txn, 'namedEntitiesV2', Y.YMap({
            'entities': Y.YMap({row['canonical_ref']: Y.YMap(row) for row in identity_rows}),
            'meta': {'count': len(identity_rows)}, 'conflicts': {'fixture': conflict},
        }))
        registry.set(txn, 'named_entities', {'items': list(identity_rows), 'conflicts': [conflict]})
        ui.set(txn, 'current_scenario', 'web_desktop')
        for key, value in (('catalog', catalog), ('desktop', layout), ('installed', installed)):
            data.set(txn, key, Y.YMap({**value, 'iconMediaOverrides': Y.YMap(value['iconMediaOverrides'])}) if key == 'desktop' else value)
        ui.set(txn, 'application', {'desktop': layout})
        nodes, current = projection.open_projection(ui, txn, 'web_desktop', 'owner-cut')
        # Older catalogs can already be protected while the corresponding
        # Layout still carries the alias. The same rule handles both formats.
        public_catalog = {**catalog, 'apps': [{'id': public}]}
        projection.write_projection_branch(current, txn, 'data.catalog', public_catalog)
        projection.write_projection_branch(current, txn, 'data.desktop', layout)
        projection.write_projection_branch(current, txn, 'data.installed', installed)
        projection.commit_projection(doc, txn, 'web_desktop', nodes, current, 'fixture-active-hash')
        nodes.set(txn, 'retained', Y.YMap({'scope': 'owner-cut'}))
        retained = nodes.get('retained')
        projection.write_projection_branch(retained, txn, 'data.catalog', catalog)
        projection.write_projection_branch(retained, txn, 'ui.application', {'desktop': layout, 'page': 'x' * 4096})

    assert _read_ydoc_json_path(doc, 'data/desktop/pinnedApplications', shared_workspace_catalog=True) == (True, [public])
    assert _read_ydoc_json_path(
        doc, 'registry/namedEntitiesV2/entities', shared_workspace_catalog=True, webspace_id='desktop',
    ) == (True, {'assistant:workspace': assistant, 'webspace:desktop': local_desktop})
    assert hidden.encode() in Y.encode_state_as_update(doc)
    with doc.begin_transaction() as txn:
        projection.protect_shared_workspace_launcher_catalogs(doc, txn)
        protect_shared_workspace_named_entities(doc, txn, webspace_id='desktop')
    update = Y.encode_state_as_update(doc)
    assert hidden.encode() not in update
    assert b'scenario:private_fixture' not in update and b'Private fixture' not in update
    assert all(value not in update for value in (b'private_skill', b'private_modal', b'private_workspace'))
    replica = Y.YDoc()
    Y.apply_update(replica, update)
    assert projection.effective_branch(replica, 'data', 'desktop') == expected_layout
    assert projection.effective_branch(replica, 'data', 'installed') == expected_installed
    retained = replica.get_map('ui').get('application_projections').get('retained')
    assert projection.decode_projection_branch(retained.get('ui.application')) == {'desktop': expected_layout, 'page': 'x' * 4096}
    with doc.begin_transaction() as txn:
        assert not projection.set_effective_branch(doc, txn, 'data', 'desktop', layout)
        projection.protect_shared_workspace_launcher_catalogs(doc, txn)
        protect_shared_workspace_named_entities(doc, txn, webspace_id='desktop')
    assert Y.encode_state_as_update(doc) == update


def test_cached_workspace_materialization_projects_overlay_against_the_current_shared_catalog():
    from adaos.services.scenario.webspace_runtime import (
        WebspaceResolverInputs,
        WebspaceResolverOutputs,
        _apply_webspace_overlay_to_resolved,
    )

    hidden = "scenario:restricted_application"
    shared = "scenario:public_workspace"
    visible_icon = {"path": "/media/files/content/public.png", "mime": "image/png", "sha256": "c" * 64}
    hidden_icon = {"path": "/media/files/content/restricted.png", "mime": "image/png", "sha256": "d" * 64}
    native_overlay = {
        "installed": {"apps": [shared, hidden]},
        "pinnedApplications": [hidden, shared],
        "iconOrder": [hidden, shared],
        "iconMediaOverrides": {hidden: hidden_icon, shared: visible_icon},
    }
    core = WebspaceResolverOutputs(
        webspace_id="desktop", scenario_id="web_desktop", source_mode="workspace",
        application={"desktop": {"iconOrderPositions": {shared: 9}}},
        desktop={"iconOrderPositions": {shared: 9}},
        catalog={"apps": [{"id": shared}, {
            "id": hidden, "application_id": "restricted_application",
            "application_release_digest": "sha256:" + "e" * 64,
        }]},
    )
    result = _apply_webspace_overlay_to_resolved(
        core, WebspaceResolverInputs(
            webspace_id="desktop", scenario_id="web_desktop",
            source_mode="workspace", overlay_snapshot=native_overlay,
        ),
    )
    assert result.catalog["apps"] == [{"id": shared}]
    assert result.installed["apps"] == [shared]
    assert result.desktop["installed"]["apps"] == [shared]
    for layout in (result.application["desktop"], result.desktop):
        assert layout["pinnedApplications"] == [shared]
        assert layout["iconOrder"] == [shared]
        assert layout["iconOrderPositions"] == {shared: 1}
        assert layout["iconMediaOverrides"] == {shared: visible_icon}
    assert native_overlay["pinnedApplications"] == [hidden, shared]
    assert core.application["desktop"]["iconOrderPositions"] == {shared: 9}


def test_workspace_first_sync_omits_unreadable_catalogs_without_losing_valid_branches():
    from adaos.apps.api.node_api import _read_ydoc_json_path
    from adaos.services.yjs import scenario_projection as projection

    doc = Y.YDoc()
    direct_value = "invalid-legacy-catalog"
    unreadable_value = "gzip:unreadable-retained-catalog"
    valid_catalog = {"apps": [{"id": "scenario:workspace_home"}], "widgets": [], "applicationLaunchers": "principal"}
    retained_desktop = {"title": "Keep the retained layout"}
    with doc.begin_transaction() as txn:
        ui = doc.get_map("ui")
        ui.set(txn, "current_scenario", "web_desktop")
        nodes, current = projection.open_projection(ui, txn, "web_desktop", "owner-cut")
        current.set(txn, "data.catalog", unreadable_value)
        current.set(txn, "data.desktop", retained_desktop)
        projection.commit_projection(doc, txn, "web_desktop", nodes, current, "exact-home-hash")
        nodes.set(txn, "older", Y.YMap({"data.catalog": Y.YMap(valid_catalog)}))
        doc.get_map("data").set(txn, "catalog", direct_value)

    before = Y.encode_state_as_update(doc)
    assert all(value.encode() in before for value in (direct_value, unreadable_value))
    with doc.begin_transaction() as txn:
        projection.protect_shared_workspace_launcher_catalogs(doc, txn)

    update = Y.encode_state_as_update(doc)
    assert all(value.encode() not in update for value in (direct_value, unreadable_value))
    replica = Y.YDoc()
    Y.apply_update(replica, update)
    assert "catalog" not in replica.get_map("data").keys()
    assert projection.effective_branch(replica, "data", "catalog") is None
    assert projection.effective_branch(replica, "data", "desktop") == retained_desktop
    ui = replica.get_map("ui")
    assert ui.get("active_projection")["payload_hash"] == "exact-home-hash"
    assert ui.get("active_projection")["edit"]
    retained = ui.get("application_projections").get("older").get("data.catalog")
    assert json.loads(retained.to_json()) == valid_catalog

    flat = Y.YDoc()
    with flat.begin_transaction() as txn:
        flat.get_map("data").set(txn, "catalog", direct_value)
    assert _read_ydoc_json_path(flat, "data/catalog", shared_workspace_catalog=True) == (False, None)


def test_exact_resident_compressed_branch_is_not_recompressed_or_rewritten(monkeypatch):
    from adaos.services.yjs import scenario_projection as projection

    doc = Y.YDoc()
    node = doc.get_map("projection")
    path = "ui.application"
    value = {"title": "same branch", "body": "abc" * 4000}
    with doc.begin_transaction() as txn:
        assert projection.write_projection_branch(node, txn, path, value)
    before = Y.encode_state_vector(doc)
    encoded = node.get(path)
    assert isinstance(encoded, str) and encoded.startswith("gzip:")
    with monkeypatch.context() as mp:
        mp.setattr(projection.gzip, "compress", lambda *a, **k: pytest.fail("unchanged branch recompressed"))
        with doc.begin_transaction() as txn:
            assert not projection.write_projection_branch(node, txn, path, dict(reversed(list(value.items()))))
    assert Y.encode_state_vector(doc) == before
    assert node.get(path) == encoded
    assert projection.decode_projection_branch(encoded) == value

    changed = {"title": "changed branch", "body": "abc" * 4000}
    with doc.begin_transaction() as txn:
        assert projection.write_projection_branch(node, txn, path, changed)
    assert projection.decode_projection_branch(node.get(path)) == changed
    # A forged/truncated compression marker is not an equality witness.
    with doc.begin_transaction() as txn:
        node.set(txn, path, "gzip:invalid")
    with doc.begin_transaction() as txn:
        assert projection.write_projection_branch(node, txn, path, changed)
    assert projection.decode_projection_branch(node.get(path)) == changed


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper_after_capture", [False, True])
async def test_live_prepared_projection_encodes_off_owner_and_rechecks_actual_bytes(monkeypatch, tamper_after_capture):
    import threading
    from adaos.services.scenario.webspace_runtime import prepare_live_materialized_projection
    from adaos.services.yjs import scenario_projection as projection

    doc = Y.YDoc()
    room = f"prepared-branch-{tamper_after_capture}"
    runtime = WebspaceScenarioRuntime(SimpleNamespace())
    owner = threading.get_ident()
    worker_threads = []
    encode = projection._projection_branch_wire_value

    def observed_encoding(*args):
        worker_threads.append(threading.get_ident())
        return encode(*args)

    def materialization(scenario):
        desktop = {"pageSchema": {"id": scenario, "widgets": []}}
        identity = canonical_materialization_identity(
            webspace_id=room, scenario_id=scenario, source_fingerprint="fixture",
            dependencies_fingerprint="same-scope",
        )
        payload = _resolved_outputs_to_materialized_payload(WebspaceResolverOutputs(
            webspace_id=room, scenario_id=scenario, source_mode="workspace",
            application={"desktop": desktop, "modals": {"apps_catalog": {}, "widgets_catalog": {},
                "contents": {"text": scenario + "abc " * 20000}}},
            catalog={"apps": [], "widgets": []}, registry={"modals": ["contents"], "widgets": []},
            installed={"apps": [scenario], "widgets": []}, desktop=desktop,
        ))
        return payload, identity

    first, first_identity = materialization("first")
    second, second_identity = materialization("second")
    runtime.apply_materialized_payload_to_doc(doc, room, first, materialization_identity=first_identity)
    runtime.apply_materialized_payload_to_doc(doc, room, second, materialization_identity=second_identity)
    node = doc.get_map("ui").get("application_projections").get("first")
    packed = node.get("ui.application")
    assert isinstance(packed, str) and packed.startswith("gzip:")
    monkeypatch.setattr(projection, "_projection_branch_wire_value", observed_encoding)
    monkeypatch.delenv("ADAOS_DEV_TOOL_EXECUTION_MODE", raising=False)
    timings = {}
    prepared = await prepare_live_materialized_projection(doc, first, timings)
    assert len(worker_threads) == len(projection.PROJECTED_BRANCHES)
    assert set(worker_threads) != {owner} and owner not in worker_threads
    assert prepared.wire_branches["ui.application"] == packed
    assert timings["projection_encoding.function_wall"] >= 0
    assert "projection_encoding.loop_resume_delay" in timings
    if tamper_after_capture:
        with doc.begin_transaction() as txn:
            node.set(txn, "ui.application", "gzip:invalid-after-preparation")

    # Preparation can neither bless later changed resident bytes nor be
    # relabelled as some other materialization. No canonical serialization
    # or compressed branch decoding is needed on the actual owner.
    monkeypatch.setattr(projection, "_encode_branch", lambda *_: pytest.fail("owner encoded branch"))
    monkeypatch.setattr(projection, "_projection_branch_bytes", lambda *_: pytest.fail("owner decoded branch"))
    with pytest.raises(RuntimeError, match="materialized_payload_preparation_mismatch"):
        runtime.apply_materialized_payload_to_doc(doc, room, dict(first),
            materialization_identity=first_identity, prepared_projection=prepared)
    runtime.apply_materialized_payload_to_doc(doc, room, first,
        materialization_identity=first_identity, prepared_projection=prepared)
    assert effective_branch(doc, "ui", "application") == first["application"]
    assert node.get("ui.application") == packed
    assert runtime._last_apply_summary["branch_apply_modes"]["ui.application"] == (
        "changed:projection_node" if tamper_after_capture else "retained:verified_projection")


def _publish(doc, scenario, *, version="original", dependencies="desktop-catalog", user_id=None,
             shared_context=None, state=None, stage="stable", room="desktop", stale_context=False,
             defer_publish=False):
    ctx = SimpleNamespace(paths=SimpleNamespace(state_dir=lambda: state)) if state is not None else SimpleNamespace()
    runtime = WebspaceScenarioRuntime(ctx)
    desktop = {"pageSchema": {"id": scenario, "widgets": []}}
    text = scenario + version + "".join(hashlib.sha256(str(i).encode()).hexdigest() for i in range(1_000))
    identity = canonical_materialization_identity(
        webspace_id=room, scenario_id=scenario, source_fingerprint=version,
        dependencies_fingerprint=dependencies, user_id=user_id,
        **({
            "application_id": scenario, "application_release_digest": "sha256:"+hashlib.sha256((scenario+version).encode()).hexdigest(),
            "policy_fingerprint": "resolver:3:skills:shared",
        } if shared_context is not None else {}),
    )
    inputs = WebspaceResolverInputs(webspace_id=room, scenario_id=scenario, source_mode="workspace",
        metadata={"application": {"id": scenario, "stage": stage, "release_digest": identity["application_release_digest"]},
                  "materialization": {"identity": identity}}
    ) if shared_context is not None else None
    payload = _resolved_outputs_to_materialized_payload(WebspaceResolverOutputs(
        webspace_id=room, scenario_id=scenario, source_mode="workspace",
        application={"desktop": desktop, "modals": {"apps_catalog": {}, "widgets_catalog": {},
            "details": {"text": text}}},
        catalog={"apps": [{"id": scenario}], "widgets": []},
        installed={"apps": [scenario], "widgets": []}, desktop=desktop,
        registry={"modals": ["details"], "widgets": []},
    ), inputs=inputs)
    request_id = None
    if shared_context is not None:
        from adaos.domain.application import ApplicationReleaseExpectation
        from adaos.services.yjs.projection_convergence import NavigationTarget, claim_navigation

        request_id = "nav:shared-fixture:" + uuid.uuid4().hex
        assert claim_navigation(room, request_id, target=NavigationTarget(
            scenario, release_expectation=ApplicationReleaseExpectation(scenario, identity["application_release_digest"]),
        ))
        payload["_shared_projection_context"] = {
            **shared_context, "navigation_id": "nav:retired" if stale_context else request_id,
            "identity_key_hash": identity["key_hash"], "webspace_id": room,
            "scenario_id": scenario, "application_id": scenario, "release_digest": identity["application_release_digest"],
        }
    before = Y.encode_state_vector(doc)
    runtime.apply_materialized_payload_to_doc(
        doc, room, payload,
        materialization_identity=identity,
        expected_request_id=request_id,
        defer_publication=bool(request_id) or defer_publish,
    )
    assert "_shared_projection_context" not in runtime._last_materialized_payload
    assert "shared_projection_context" not in runtime._last_materialized_payload["metadata"]["materialization"]["identity"]
    return Y.encode_state_as_update(doc, before), runtime._last_apply_summary


@pytest.mark.parametrize("invalidate", ["none", "owner_cut", "lease_expired", "beta", "repair", "tampered",
                                        "stale_navigation", "private"])
def test_addressed_application_reentry_requires_current_shared_context_and_exact_payload(
    invalidate, tmp_path, monkeypatch,
):
    from adaos.services import application_registry_projection

    cut = ["current-owner-cut"]
    until = time.time() + 60
    context = {"schema": "adaos.shared_projection_context.v1", "cut": cut[0],
               "fingerprint": "common-launcher-overlay-admission", "valid_until": until}
    monkeypatch.setattr(application_registry_projection, "ApplicationRegistryProjection", lambda _:
        SimpleNamespace(navigation=SimpleNamespace(shared_render_cut=lambda: cut[0])))
    doc = Y.YDoc()
    room = "shared-fixture-" + invalidate
    _publish(doc, "first", dependencies="first-authority", shared_context=context, state=tmp_path, room=room)
    seed, _ = _publish(doc, "second", dependencies="second-authority", shared_context=context, state=tmp_path, room=room)
    projections = doc.get_map("ui").get("application_projections")
    assert set(projections.keys()) == {"first", "second"}

    if invalidate == "owner_cut":
        cut[0] = "new-policy-cut"
    elif invalidate == "lease_expired":
        monkeypatch.setattr("adaos.services.yjs.scenario_projection.time.time", lambda: until + 1)
    elif invalidate == "tampered":
        with doc.begin_transaction() as txn:
            projections.get("first").set(txn, "data.installed", {"apps": ["wrong"], "widgets": []})
    elif invalidate == "none":
        monkeypatch.setattr(resolution, "write_projection_branch",
            lambda *_: pytest.fail("exact shared reentry must not encode its branches"))

    if invalidate == "repair":
        # This is an in-memory native branch fixture, not an owner append.
        # Do not turn either the bound staged state or its repair into a
        # fabricated durable navigation receipt.
        update, summary = _publish(doc, "first", dependencies=None, room=room, defer_publish=True)
    else:
        update, summary = _publish(doc, "first", dependencies="first-authority",
            shared_context=context, state=tmp_path, stage="beta" if invalidate == "beta" else "stable",
            room=room, stale_context=invalidate == "stale_navigation", user_id="private" if invalidate == "private" else None)
    assert effective_branch(doc, "data", "installed")["apps"] == ["first"]
    if invalidate == "none":
        assert set(projections.keys()) == {"first", "second"}
        assert summary["branch_apply_modes"]["ui.application"] == "retained:verified_projection"
        assert len(update) < len(seed) / 10
    elif invalidate == "tampered":
        assert summary["branch_apply_modes"]["data.installed"] == "changed:projection_node"
    else:
        assert set(projections.keys()) == {"first"}
        assert summary["branch_apply_modes"]["ui.application"] != "retained:verified_projection"


def test_reentry_switches_pointer_and_leaves_application_nodes_in_place(monkeypatch):
    doc = Y.YDoc()
    data = doc.get_map("data")
    with doc.begin_transaction() as txn:
        data.set(txn, "project_state", {"selection": "kept"})
    _publish(doc, "home")
    seed, _ = _publish(doc, "editor")
    replica = Y.YDoc()
    Y.apply_update(replica, Y.encode_state_as_update(doc))

    def unexpected_branch_write(*args):
        pytest.fail("A verified resident projection should switch without encoding its branches")

    monkeypatch.setattr(resolution, "write_projection_branch", unexpected_branch_write)
    update, summary = _publish(doc, "home")
    assert set(summary["changed_paths"]) <= {"runtime.materialization", "runtime.environment"}
    assert summary["branch_apply_modes"]["ui.application"] == "retained:verified_projection"
    assert len(update) < len(seed) / 10
    Y.apply_update(replica, update)
    assert replica.get_map("ui").get("current_scenario") == "home"
    assert replica.get_map("ui").get("application") is None
    assert set(replica.get_map("ui").get("application_projections").keys()) == {"home", "editor"}
    assert _room_effective_top_level_ready(replica)
    assert effective_branch(replica, "ui", "application")["desktop"]["pageSchema"]["id"] == "home"
    assert effective_map_snapshot(replica, "data")["installed"]["apps"] == ["home"]
    assert effective_map_snapshot(replica, "data")["project_state"] == {"selection": "kept"}


def test_scenario_workspace_defaults_share_native_pointer_transaction_and_preserve_live_values(monkeypatch):
    import json

    doc = Y.YDoc()
    room = "scenario-workspace-default-native"
    runtime = WebspaceScenarioRuntime(SimpleNamespace())
    data = doc.get_map("data")
    with doc.begin_transaction() as txn:
        data.set(txn, "attached", Y.YMap({"edited": "keep", "null": None, "scalar": 3}))
        data.set(txn, "atomic", {"edited": "keep", "null": None, "scalar": 4, "list": [1, 2]})
        data.set(txn, "existing_null", None)
        data.set(txn, "existing_scalar", 5)
        data.set(txn, "existing_array", [2, 3])

    def prepared(scenario, defaults):
        desktop = {"pageSchema": {"id": scenario, "widgets": []}}
        identity = canonical_materialization_identity(webspace_id=room, scenario_id=scenario,
            source_fingerprint=scenario, dependencies_fingerprint="same-room-cut")
        payload = _resolved_outputs_to_materialized_payload(WebspaceResolverOutputs(
            webspace_id=room, scenario_id=scenario, source_mode="workspace",
            application={"desktop": desktop}, desktop=desktop,
            scenario_ydoc_defaults=defaults,
        ))
        return payload, identity

    first, first_identity = prepared("first", {
        "data/first_metric": {"value": 7},
        "data/attached/edited": "not applied",
        "data/attached/null/child": "not applied",
        "data/attached/scalar/child": "not applied",
        "data/attached/new": 1,
        "data/atomic/edited": "not applied",
        "data/atomic/null/child": "not applied",
        "data/atomic/scalar/child": "not applied",
        "data/atomic/list/extra": "not applied",
        "data/atomic/new": 2,
        "data/existing_null": 9,
        "data/existing_scalar/child": 9,
        "data/existing_array/child": 9,
        "data/declared_null": None,
        "data/nodes/foreign/seed": "blocked",
        "data/catalog/seed": "blocked",
        "ui/application/seed": "blocked",
    })
    second, second_identity = prepared("second", {"data/second_metric": {"value": 13}})

    # The first view and its missing values appear in the same YDoc update.
    before = Y.encode_state_vector(doc)
    replica = Y.YDoc()
    Y.apply_update(replica, Y.encode_state_as_update(doc))
    runtime.apply_materialized_payload_to_doc(doc, room, first, materialization_identity=first_identity)
    Y.apply_update(replica, Y.encode_state_as_update(doc, before))
    assert replica.get_map("ui").get("current_scenario") == "first"
    assert json.loads(replica.get_map("data").to_json())["first_metric"] == {"value": 7}
    assert runtime._last_apply_summary["transaction_total"] == 1
    assert isinstance(data.get("attached"), Y.YMap)
    state = json.loads(data.to_json())
    assert state["attached"] == {"edited": "keep", "null": None, "scalar": 3, "new": 1}
    assert state["atomic"] == {"edited": "keep", "null": None, "scalar": 4, "list": [1, 2], "new": 2}
    assert isinstance(data.get("atomic"), dict)
    assert state["existing_null"] is None and state["declared_null"] is None
    assert state["existing_scalar"] == 5 and state["existing_array"] == [2, 3]
    assert "nodes" not in state and "catalog" not in state

    runtime.apply_materialized_payload_to_doc(doc, room, second, materialization_identity=second_identity)
    with doc.begin_transaction() as txn:
        data.get("first_metric").set(txn, "value", 17)
    data_before = json.loads(data.to_json())
    # UI reuse must neither re-encode the prepared branches nor reset data.
    monkeypatch.setattr(resolution, "write_projection_branch", lambda *_: pytest.fail("retained branch encoded"))
    runtime.apply_materialized_payload_to_doc(doc, room, first, materialization_identity=first_identity)
    assert runtime._last_apply_summary["branch_apply_modes"]["ui.application"] == "retained:verified_projection"
    assert json.loads(data.to_json()) == data_before
    assert data_before["first_metric"]["value"] == 17
    assert data_before["second_metric"]["value"] == 13


def test_superseded_or_release_mismatched_scenario_default_payload_has_no_owner_effect():
    from adaos.domain.application import ApplicationReleaseChanged, ApplicationReleaseExpectation
    from adaos.services.yjs.projection_convergence import NavigationTarget, claim_navigation

    doc = Y.YDoc()
    room = "scenario-default-fenced-" + uuid.uuid4().hex
    scenario, app = "fixture", "fixture_app"
    runtime = WebspaceScenarioRuntime(SimpleNamespace())
    release = "sha256:" + "a" * 64
    other_release = "sha256:" + "b" * 64
    identity = canonical_materialization_identity(webspace_id=room, scenario_id=scenario,
        source_fingerprint="source", application_id=app, application_release_digest=release)
    payload = _resolved_outputs_to_materialized_payload(WebspaceResolverOutputs(
        webspace_id=room, scenario_id=scenario, source_mode="workspace",
        application={"desktop": {"pageSchema": {"id": scenario}}},
        scenario_ydoc_defaults={"data/fixture_state": {"value": 7}},
    ), inputs=WebspaceResolverInputs(webspace_id=room, scenario_id=scenario, source_mode="workspace",
        metadata={"materialization": {"identity": identity}, "application": {"id": app, "release_digest": release}}))
    old, new = "nav:scenario-default-old", "nav:scenario-default-new"
    assert claim_navigation(room, old, target=NavigationTarget(scenario,
        release_expectation=ApplicationReleaseExpectation(app, release)))
    assert claim_navigation(room, new, target=NavigationTarget(scenario,
        release_expectation=ApplicationReleaseExpectation(app, other_release)))
    before = Y.encode_state_vector(doc)
    with pytest.raises(RuntimeError):
        runtime.apply_materialized_payload_to_doc(doc, room, payload,
            materialization_identity=identity, expected_request_id=old)
    with pytest.raises(ApplicationReleaseChanged):
        runtime.apply_materialized_payload_to_doc(doc, room, payload,
            materialization_identity=identity, expected_request_id=new)
    assert Y.encode_state_vector(doc) == before
    assert doc.get_map("data").get("fixture_state") is None
    assert doc.get_map("ui").get("current_scenario") is None


def test_exact_revision_prunes_old_scope_and_supports_effective_path_writes():
    doc = Y.YDoc()
    _publish(doc, "home")
    _publish(doc, "editor")
    _publish(doc, "editor", version="new", dependencies="new-catalog")
    ui = doc.get_map("ui")
    assert set(ui.get("application_projections").keys()) == {"editor"}
    assert effective_branch(doc, "ui", "application")["modals"]["details"]["text"].startswith("editornew")

    with doc.begin_transaction() as txn:
        assert apply_yjs_projection_value_to_doc(doc, txn, "data/desktop/pageSchema/id", "edited")
    assert effective_branch(doc, "data", "desktop")["pageSchema"]["id"] == "edited"

    reopened = Y.YDoc()
    Y.apply_update(reopened, Y.encode_state_as_update(doc))
    assert reopened.get_map("ui").get("current_scenario") == "editor"
    assert effective_branch(reopened, "data", "desktop")["pageSchema"]["id"] == "edited"
    assert _room_effective_top_level_ready(reopened)


def test_migration_preserves_existing_projection_and_runtime_data():
    doc = Y.YDoc()
    ui = doc.get_map("ui")
    data = doc.get_map("data")
    with doc.begin_transaction() as txn:
        ui.set(txn, "current_scenario", "editor")
        ui.set(txn, "application", Y.YMap({"desktop": {"pageSchema": {"id": "old"}}}))
        data.set(txn, "installed", {"apps": ["editor"], "widgets": []})
        data.set(txn, "user_state", {"selection": "retained"})
        doc.get_map("runtime").set(txn, "materialization", {"payload_hash": "old-hash"})
    assert migrate_effective_branches(doc)
    assert not migrate_effective_branches(doc)
    assert ui.get("application") is None
    assert data.get("installed") is None
    assert ui.get("active_projection") == {"scenario_id": "editor", "payload_hash": "old-hash"}
    assert effective_branch(doc, "ui", "application")["desktop"]["pageSchema"]["id"] == "old"
    assert effective_branch(doc, "data", "installed")["apps"] == ["editor"]
    assert data.get("user_state") == {"selection": "retained"}


def test_private_projection_is_removed_on_switch():
    doc = Y.YDoc()
    ui = doc.get_map("ui")
    _publish(doc, "home")
    _publish(doc, "editor", user_id="person")
    assert set(ui.get("application_projections").keys()) == {"editor"}
    assert ui.get("application") is None
    assert _room_effective_top_level_ready(doc)
    _publish(doc, "home")
    assert set(ui.get("application_projections").keys()) == {"home"}


def test_exact_payload_repairs_missing_and_stale_node_branches():
    doc = Y.YDoc()
    _publish(doc, "editor")
    _, node = active_projection(doc.get_map("ui"))
    with doc.begin_transaction() as txn:
        node.pop(txn, "data.desktop")
        node.set(txn, "data.installed", {"apps": ["other"], "widgets": []})
    _, summary = _publish(doc, "editor")
    assert summary["changed_paths"] == ["data.installed", "data.desktop"]
    assert effective_branch(doc, "data", "installed")["apps"] == ["editor"]
    assert effective_branch(doc, "data", "desktop")["pageSchema"]["id"] == "editor"


@pytest.mark.parametrize("stale", [False, True])
def test_reentry_checks_resident_projection_against_current_payload(stale):
    doc = Y.YDoc()
    _publish(doc, "editor")
    _, node = active_projection(doc.get_map("ui"))
    _publish(doc, "home")
    if stale:
        with doc.begin_transaction() as txn:
            node.set(txn, "data.installed", {"apps": ["other"], "widgets": []})
        _, summary = _publish(doc, "editor")
        assert summary["branch_apply_modes"]["data.installed"] == "changed:projection_node"
        assert effective_branch(doc, "data", "installed")["apps"] == ["editor"]
    else:
        _, summary = _publish(doc, "editor", version="new")
        assert summary["branch_apply_modes"]["ui.application"] == "changed:projection_node"
        assert effective_branch(doc, "ui", "application")["modals"]["details"]["text"].startswith("editornew")


def test_failed_branch_does_not_publish_a_complete_target(monkeypatch):
    doc = Y.YDoc()
    _publish(doc, "home")
    write = resolution.write_projection_branch

    def fail_catalog(node, txn, path, value):
        if path == "data.catalog":
            raise RuntimeError("injected write failure")
        return write(node, txn, path, value)

    with monkeypatch.context() as patch:
        patch.setattr(resolution, "write_projection_branch", fail_catalog)
        with pytest.raises(RuntimeError, match="injected write failure") as failure:
            _publish(doc, "editor")
        # Release references to the native YDoc on its owner thread.
        traceback.clear_frames(failure.value.__traceback__)
        failure.value.__traceback__ = None
        del failure
    assert doc.get_map("ui").get("current_scenario") == "home"
    assert doc.get_map("runtime").get("materialization")["complete"] is False
    _publish(doc, "editor")
    assert _room_effective_top_level_ready(doc)


def test_same_policy_prefix_with_different_skill_sources_changes_cache_key():
    first, second = (
        canonical_materialization_identity(
            webspace_id="desktop", scenario_id="editor", policy_fingerprint=f"resolver:2:skills:{source}",
        )
        for source in ("before", "after")
    )
    assert first["key_hash"] != second["key_hash"]


def test_repair_without_dependency_identity_keeps_previous_scoped_nodes():
    doc = Y.YDoc()
    _publish(doc, "home")
    _publish(doc, "editor")
    _publish(doc, "editor", dependencies=None)

    nodes = doc.get_map("ui").get("application_projections")
    assert set(nodes.keys()) == {"home", "editor"}
    _, summary = _publish(doc, "home")
    assert set(summary["changed_paths"]) <= {"runtime.materialization", "runtime.environment"}
