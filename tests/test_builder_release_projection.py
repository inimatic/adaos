from copy import deepcopy
from types import SimpleNamespace

from adaos.sdk.builder._legacy_edition_tree import project_release_lineage


def test_maintenance_source_position_requires_the_approved_stable_source_and_unambiguous_change(tmp_path, monkeypatch):
    from adaos.services.applications import edition_source as edition_evidence

    parent = SimpleNamespace(to_dict=lambda: {"revision": "stable-commit"})
    source = SimpleNamespace(revision="patch-commit")
    candidate = SimpleNamespace(project_id="recipes", release_digest="patch", source_ref=source,
                                change_ids=["fix"], base_release_digest="stable", base_source_ref=parent)
    monkeypatch.setattr(edition_evidence.CandidateStore, "load", lambda self, identity: candidate)
    app = SimpleNamespace(application_id="app-recipes", legacy_project_id="recipes", publisher_ref="subnet:owner")
    release = SimpleNamespace(publisher_ref=app.publisher_ref, project_release=SimpleNamespace(
        release_digest="patch", project_id="recipes", source_ref=source))
    store = SimpleNamespace(state_dir=tmp_path, get_release=lambda app, digest: release)
    basis = {"release_digest": "stable", "source": parent.to_dict()}
    def observe(links):
        return edition_evidence.release_source_position(store, app, "patch", "candidate", links)
    assert observe({"fix": [("maintenance", basis)]})["track"] == "maintenance"
    assert "track" not in observe({"fix": [("maintenance", {**basis, "source": {"revision": "other"}})]})
    assert "track" not in observe({"fix": [("maintenance", basis), ("development", {})]})
    assert "track" not in observe({"different-change": [("maintenance", basis)]})


def test_editions_show_working_alpha_and_public_stable_without_granting_actions_or_inventing_ancestry():
    nodes = [{"kind": "stage", "children": [{"title": "UI 012"}]}]
    positions = {"alpha": "0.3.49", "stable": "0.3.51", "digest": "child"}
    dev, support, channels, stage = project_release_lineage(nodes, lifecycle={}, workflow={}, positions=positions)
    assert dev["children"][0]["title"] == "Alpha 0.3.49" and support["children"][0]["release_digest"] == "child"
    assert "parent_release_digest" not in channels["children"][0]
    positions["parent"] = {"release_digest": "parent", "version": "0.3.49"}
    dev, support, channels, stage = project_release_lineage(nodes, lifecycle={}, workflow={}, positions=positions)
    alpha, = dev["children"]
    stable, = channels["children"]
    assert stable["parent_release_digest"] == "parent" and stable["release_digest"] == "child"
    assert "на основе релиза 0.3.49" in stable["subtitle_i18n"]["values"]["ru"]
    assert "release_digest" not in alpha
    assert not any(key.startswith("can") for row in [alpha, stable] for key in row)
    assert stage["children"] == nodes[0]["children"]


def test_two_private_candidates_keep_independent_tracks_and_one_public_beta():
    positions = {"alpha": "1.5", "stable": "1.4", "digest": "supported", "public_beta": {"version": "1.5", "release_digest": "dev"},
                 "private_betas": [{"version": v, "candidate_id": d, "release_digest": d, "track": t,
                                    "base_release_digest": "stale" if d == "old-base" else "supported"}
                                   for t, d, v in [("development", "dev", "1.5"), ("maintenance", "fix", "1.4.1"),
                                                   (None, "old", "1.5"), ("development", "earlier", "1.5"),
                                                   ("maintenance", "old-base", "1.3.2")]]}
    dev, support, public, unassigned = project_release_lineage([], lifecycle={}, workflow={}, positions=positions)
    assert [r["candidate_id"] for r in dev["children"] if r.get("candidate_id")] == ["dev"]
    assert [r["candidate_id"] for r in support["children"] if r.get("candidate_id")] == ["fix"]
    assert [r["release_digest"] for r in public["children"]] == ["supported", "dev"]
    assert [r["candidate_id"] for r in unassigned["children"]] == ["old", "earlier", "old-base"]


def test_installed_stable_is_not_an_editable_automation_head_or_checkpoint_action():
    nodes = [{'kind': 'stage', 'children': [{'kind': 'automation_result', 'status': 'historical',
        'version': '0.5.2', 'lineageInferred': True, 'canPreview': True, 'children': [
            {'kind': 'publication_release', 'release': 'exact', 'status': 'trial', 'lineageInferred': True,
             'canOpenPublication': True, 'version': '0.5.2'}]}]}]
    original = deepcopy(nodes)
    life = {'runtime': {'release_digest': 'exact', 'admission_kind': 'stable', 'version': '0.5.2'},
            'candidate': {'candidate_id': 'new'}}
    workflow = {'delivery': {'candidate_id': 'old'}, 'workflow_description': {
        'allowed_commands': [{'command': 'reconcile_publication'}]}}
    rows = project_release_lineage(nodes, lifecycle=life, workflow=workflow)
    source = rows[0]['children'][0]
    assert source['status'] == 'Source not linked' and not source['canPreview']
    assert source['children'][0]['title'] == 'Stable 0.5.2'
    assert not source['children'][0]['canOpenPublication']
    assert rows[0]['subtitle'] == 'Installed: Stable 0.5.2'
    assert nodes == original


def test_version_equality_never_grants_exact_selected_release_identity():
    rows = project_release_lineage([{'kind': 'publication_release', 'version': '1.0.0', 'release': 'other'}],
        lifecycle={'runtime': {'release_digest': 'exact', 'version': '1.0.0', 'admission_kind': 'stable'}}, workflow={})
    assert not rows[0].get('selected') and 'title' not in rows[0]
    assert not rows[0]['canOpenPublication']


def test_only_the_release_bound_to_the_current_candidate_offers_publication():
    rows = [{'kind': 'publication_release', 'release': digest, 'candidate_id': candidate, 'version': '1.4.3',
             'canOpenPublication': True} for digest, candidate in (
                 ('old-digest', 'old'), ('fixed-digest', 'current'), ('fixed-digest', 'old'))]
    workflow = {'delivery': {'candidate_id': 'current'},
                'workflow_description': {'allowed_commands': [{'command': 'begin_publication'}]}}
    life = {'runtime': {'release_digest': 'old-digest', 'admission_kind': 'stable', 'version': '1.4.3'},
            'candidate': {'candidate_id': 'current', 'release_digest': 'fixed-digest'}}
    projected = project_release_lineage(rows, lifecycle=life, workflow=workflow)
    assert [row['canOpenPublication'] for row in projected] == [False, True, False]
    assert projected[0]['selected']
    for unavailable in ({'available': False}, {'candidate': {}}, {'candidate': {'candidate_id': 'current'}}):
        assert not any(row['canOpenPublication'] for row in project_release_lineage(rows, lifecycle=unavailable, workflow=workflow))


def test_unretained_old_automation_never_previews_newer_mutable_dev_under_an_old_label():
    nodes = [{'kind': 'stage', 'version': '0.5.2', 'children': [
        {'kind': 'automation_result', 'version': '0.5.0', 'canPreview': True, 'canOpenAutomation': True}]}]
    projected = project_release_lineage(nodes, lifecycle={'runtime': {}}, workflow={'automation': {'result_version': '0.5.0'}})
    row = projected[0]['children'][0]
    assert not row['canPreview'] and not row['canOpenAutomation']
    assert row['status'] == 'Source snapshot unavailable'
    retained = project_release_lineage(nodes, lifecycle={'runtime': {}},
        workflow={'automation': {'result_version': '0.5.0', 'snapshot_path': 'immutable-snapshot'}})
    assert retained[0]['children'][0]['canPreview']
