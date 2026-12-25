from contextlib import closing
import json
import sqlite3

import pytest

from adaos.domain.application import RuntimeSelection
from adaos.domain.relational_storage import RelationalMigration
from adaos.services.applications.configuration import ApplicationConfigurationStore
from adaos.services.applications.blob_data_transition import BlobDataTransition
from adaos.services.applications.data_lifecycle import (
    LocalApplicationDataLifecycle,
    OwnedDataComponent,
    declared_coordination_files,
    declared_database_templates,
    declared_databases,
    declared_operational_evidence_files,
    declared_reconstructible_directories,
    inventory,
    resolve_declared_databases,
)
from adaos.services.applications.runtime_channel import ApplicationRuntimeChannel, RuntimeChannelConflict


DIGEST = "sha256:" + "a" * 64
CONFIG = {"schema": {"type": "object", "properties": {"page_size": {"type": "integer"}},
                     "required": ["page_size"], "additionalProperties": False}, "defaults": {"page_size": 10}}


def sql(path, statement, parameters=()):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as connection:
        result = connection.execute(statement, parameters).fetchall()
        connection.commit()
        return result


def manifest(number):
    return {"configuration": CONFIG, "data_lifecycle": {"schema": "adaos.skill.data_lifecycle.v1",
        "execution": "native_tools", "databases": [{"path": "records.sqlite", "migrations": [
            {"version": i, "name": f"field{i}", "statements": [f"ALTER TABLE records ADD COLUMN field{i} TEXT"]}
            for i in range(1, number + 1)]}]}}


def template_manifest(max_matches=8):
    return {
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [
                {
                    "path_template": "project-{hex32}.sqlite3",
                    "max_matches": max_matches,
                    "migrations": [],
                }
            ],
        }
    }


def blob_manifest(number):
    return {**manifest(number), "capabilities": ["storage.relational", "storage.blob"]}


def skill_memory_manifest():
    return {
        "events": {"subscribe": ["sample.changed"]},
        "lifecycle": {"drain": "drain_runtime", "rehydrate": "rehydrate"},
        "tools": [
            {"name": "drain_runtime", "entry": "handlers.main:drain_runtime"},
            {"name": "rehydrate", "entry": "handlers.main:rehydrate"},
        ],
        "memory_budget": {
            "caches": [
                {
                    "name": "sample.state",
                    "storage": "skill_memory",
                    "max_items": 8,
                    "cleanup_hook": "reset_state",
                }
            ]
        },
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
        },
    }


def state_file_manifest():
    return {
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
            "state_files": [
                {
                    "path": "state/state.json",
                    "format": "json",
                    "max_bytes": 1024 * 1024,
                }
            ],
        }
    }


def blob(path, payload):
    import hashlib
    digest = hashlib.sha256(payload).hexdigest()
    target = path / "files/photos/objects" / digest[:2] / f"{digest}.bin"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)
    return target


def seed(tmp_path):
    stable = tmp_path / "workspace/data"
    sql(stable / "records.sqlite", "CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT)")
    sql(stable / "records.sqlite", "INSERT INTO records VALUES(1,'original')")
    state = tmp_path / "state"
    channel = ApplicationRuntimeChannel(state, "sample")
    channel.select(RuntimeSelection(webspace_id="desktop", application_id="sample", source="stable_installation",
        release_digest=DIGEST, runtime_root_ref="workspace", revision=1), expected_revision=0)
    return state, stable, channel


def coordinator(tmp_path, number, stable_manifest=None, target_root=None):
    stable = tmp_path / "workspace/data"
    return LocalApplicationDataLifecycle(state_root=tmp_path / "state", private_root=tmp_path,
        application_id="sample", candidate_id=f"candidate{number}", release_digest="sha256:" + str(number) * 64,
        stable_digest=DIGEST if number == 1 else "sha256:" + str(number - 1) * 64,
        components=(OwnedDataComponent("skill:worker", stable, tmp_path / f"beta{number}/data", target_root or stable,
                                       stable_manifest or {}, manifest(number)),))


def test_stable_preflight_identifies_legacy_uploads_without_exposing_file_names(tmp_path):
    from adaos.services.applications.finalization_runtime import finalization_failure
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed

    _, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    selected = channel.read()
    legacy_upload = stable / "files/uploads/manual/private.xlsx"
    legacy_upload.parent.mkdir(parents=True)
    legacy_upload.write_bytes(b"retained upload")

    with pytest.raises(PublicationPreconditionFailed) as failure:
        lifecycle.verify_stable_adoption_preflight()

    assert finalization_failure(failure.value) == {
        "code": "StableAdoptionInputsRejected", "component_ref": "skill:worker",
        "runtime_side": "previous_stable", "reason_code": "LegacyUploadPath",
    }
    assert selected == channel.read()
    assert legacy_upload.read_bytes() == b"retained upload"


def test_missing_stable_database_baseline_does_not_fence_selected_beta(tmp_path):
    from adaos.services.applications.publication_readiness import PublicationPreconditionFailed

    _, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    component, = lifecycle.components
    baseline = lifecycle._root(component, "stable") / "records.sqlite"
    baseline.with_suffix(".sqlite.receipt.json").unlink()
    selected = channel.read_snapshot()

    with pytest.raises(PublicationPreconditionFailed) as rejected:
        lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: pytest.fail("Publication was entered"))

    assert rejected.value.code == "StableDatabaseSnapshotMissing"
    assert rejected.value.evidence == {"component_ref": "skill:worker", "database": "records.sqlite"}
    assert channel.pending_transitions() == ()
    assert channel.read_snapshot() == selected
    assert sql(stable / "records.sqlite", "SELECT value FROM records") == [("original",)]


def test_fenced_data_restores_from_relocated_recovery_with_the_same_coordinator(tmp_path):
    from adaos.services.node_maintenance import NodeMaintenanceService

    _, stable, channel = seed(tmp_path)
    installed = tmp_path / 'workspace/accepted'
    lifecycle = coordinator(tmp_path, 1, target_root=installed)
    lifecycle.prepare_beta(webspace_id='desktop', activate=lambda _: {'ok': True})
    sql(tmp_path / 'beta1/data/records.sqlite', "INSERT INTO records(id,value) VALUES(2,'synthetic beta')")
    def interrupted(_):
        raise RuntimeError('publication interrupted after adoption')
    with pytest.raises(RuntimeError, match='publication interrupted'):
        lifecycle.accept_beta(webspace_id='desktop', publish=interrupted)

    service = NodeMaintenanceService(workspace=tmp_path / 'workspace', base=tmp_path, node_id='test-node')
    target = tmp_path.parent / (tmp_path.name + '-external')
    placement = service.locations.plan(role='application_recovery', desired_path=str(target),
        expected_revision=0, min_free_bytes=8 * 1024**3)
    service.locations.apply(placement['plan_digest'])
    service.advance_inventory('application_recovery')
    plan = service.migrations.plan('application_recovery', 1)
    assert plan['admitted'], plan['reasons']
    job = service.migrations.start(plan['plan_digest'])
    for _ in range(100):
        job = service.migrations.advance(job['job_id'], max_seconds=.05)
        assert job['status'] != 'paused', job.get('error')
        if job['status'] == 'completed':
            break
    assert job['status'] == 'completed'
    assert job['recovery_verification']['registered_points'] == 1
    # Simulate the runtime activation rollback which lost adopted materialized
    # data. The original fenced journal and its restore proof must still work.
    (installed / 'records.sqlite').unlink()
    restored = lifecycle.verify_or_restore_missing_stable_data()
    assert restored['restored_missing_files'] == ['skill:worker:records.sqlite']
    assert sql(installed / 'records.sqlite', 'SELECT value FROM records ORDER BY id') == [('original',), ('synthetic beta',)]
    accepted = lifecycle.accept_beta(webspace_id='desktop', publish=lambda _: {'ok': True})
    assert accepted['completed']
    assert channel.read()[0].runtime_root_ref == 'workspace'


def test_two_complete_local_data_cutovers_preserve_records_and_settings(tmp_path):
    state, stable, channel = seed(tmp_path)
    calls = []
    for number in (1, 2):
        lifecycle = coordinator(tmp_path, number, manifest(number - 1) if number > 1 else {})
        beta = tmp_path / f"beta{number}/data/records.sqlite"

        def activate(key):
            with pytest.raises(RuntimeChannelConflict, match="fenced"):
                with channel.execution("workspace", DIGEST):
                    pass
            assert len(sql(beta, "SELECT * FROM records")) == number
            calls.append(("activate", key))
            return {"ok": True}

        admitted = lifecycle.prepare_beta(webspace_id="desktop", activate=activate)
        assert admitted["completed"]
        config = ApplicationConfigurationStore(state, "sample", "skill:worker")
        assert config.read()["beta"]["values"]["page_size"] == (10 if number == 1 else 20)
        config.update_beta(candidate_id=f"candidate{number}", schema=CONFIG["schema"], values={"page_size": 20},
                           credentials={}, expected_revision=config.read()["revision"])
        sql(beta, "INSERT INTO records(id,value) VALUES(?,?)", (number + 1, f"beta{number}"))

        def publish(key):
            assert len(sql(stable / "records.sqlite", "SELECT * FROM records")) == number + 1
            assert config.read()["stable"]["values"] == {"page_size": 20}
            calls.append(("publish", key))
            return {"ok": True}

        accepted = lifecycle.accept_beta(webspace_id="desktop", publish=publish)
        assert accepted["completed"]
        assert channel.read()[0].runtime_root_ref == "workspace"
        assert lifecycle.accept_beta(webspace_id="desktop", publish=publish)["completed"]
        assert lifecycle.prepare_beta(webspace_id="desktop", activate=activate)["completed"]
        assert channel.read()[0].runtime_root_ref == "workspace"
    assert len(calls) == 4
    assert sql(stable / "records.sqlite", "SELECT id,value FROM records ORDER BY id") == [(1, "original"), (2, "beta1"), (3, "beta2")]


def test_missing_beta_state_file_is_detected_before_any_database_adoption(tmp_path):
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition

    state, stable, channel = seed(tmp_path)
    contract = manifest(1)
    contract['data_lifecycle']['state_files'] = [
        {'path': 'state/settings.json', 'format': 'json', 'max_bytes': 1024}]
    path = stable / 'state/settings.json'
    path.parent.mkdir(parents=True)
    path.write_text('{"value":"stable"}', encoding='utf-8')
    lifecycle = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id='sample', candidate_id='candidate1', release_digest='sha256:' + '1' * 64,
        stable_digest=DIGEST, components=(OwnedDataComponent('skill:worker', stable,
            tmp_path / 'beta1/data', stable, contract, contract),))
    lifecycle.prepare_beta(webspace_id='desktop', activate=lambda _: {'ok': True})
    beta = tmp_path / 'beta1/data'
    sql(beta / 'records.sqlite', "INSERT INTO records(id,value) VALUES (2,'beta-only')")
    (beta / 'state/settings.json').unlink()
    with pytest.raises(RuntimeChannelConflict, match='removed a declared state file'):
        lifecycle.accept_beta(webspace_id='desktop', publish=lambda _: pytest.fail('Must not publish'))
    assert sql(stable / 'records.sqlite', 'SELECT id,value FROM records') == [(1, 'original')]
    assert not lifecycle._root(lifecycle.components[0], 'accepted').exists()
    record = ApplicationRuntimeTransition(channel).get('application-stable:sample:candidate1')
    assert record is None
    with channel.execution("trial:candidate1", lifecycle.release_digest):
        pass


def test_stable_recovery_reuses_staged_data_after_an_install_ack_is_lost(tmp_path, monkeypatch):
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition

    state, stable, channel = seed(tmp_path)
    declaration = manifest(1)
    declaration['data_lifecycle']['state_files'] = [
        {'path': 'state/settings.json', 'format': 'json', 'max_bytes': 1024}]
    settings = stable / 'state/settings.json'
    settings.parent.mkdir()
    settings.write_text('{"value":"stable"}', encoding='utf-8')
    beta = tmp_path / 'beta/data'
    component = OwnedDataComponent('skill:worker', stable, beta, stable, declaration, declaration)

    def lifecycle():
        return LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path, application_id='sample',
            candidate_id='candidate', release_digest='sha256:' + '1' * 64, stable_digest=DIGEST, components=(component,))

    first = lifecycle()
    first.prepare_beta(webspace_id='desktop', activate=lambda _: {'ok': True})
    sql(beta / 'records.sqlite', "INSERT INTO records(id,value) VALUES (2,'accepted')")
    (beta / 'state/settings.json').write_text('{"value":"accepted"}', encoding='utf-8')
    install = first._install_staged_stable_item

    def interrupt_after_write(component, kind, name, digest):
        install(component, kind, name, digest)
        if kind == 'state':
            raise SystemExit('state installed before its receipt')

    monkeypatch.setattr(first, '_install_staged_stable_item', interrupt_after_write)
    with pytest.raises(SystemExit):
        first.accept_beta(webspace_id='desktop', publish=lambda _: pytest.fail('Installation was interrupted'))
    runner = ApplicationRuntimeTransition(channel)
    record = runner.get(first.stable_operation_id)
    assert record['running_step'] == 'protect_and_adopt_data'
    assert list(record['receipts']) == ['prepare_stable_data']
    assert settings.read_text(encoding='utf-8') == '{"value":"accepted"}'
    with pytest.raises(RuntimeChannelConflict, match='no state effects'):
        first.abort_stable_adoption_before_effects(verify_source=lambda _: pytest.fail('Data already changed'))

    resumed = lifecycle()
    monkeypatch.setattr(resumed.data, 'snapshot', lambda *_args, **_kwargs: pytest.fail('Snapshot already staged'))
    monkeypatch.setattr(resumed.data, 'install', lambda *_args, **_kwargs: pytest.fail('Database already installed'))
    assert resumed.accept_beta(webspace_id='desktop', publish=lambda _: {'ok': True})['completed']
    assert not channel.pending_transitions()
    assert settings.read_text(encoding='utf-8') == '{"value":"accepted"}'
    assert sql(stable / 'records.sqlite', 'SELECT value FROM records ORDER BY id') == [('original',), ('accepted',)]


def test_stable_data_adoption_retains_zero_placement_selected_edition(tmp_path):
    from adaos.services.applications.runtime_transition import ApplicationRuntimeTransition
    state, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    beta_data = tmp_path / "beta1/data/records.sqlite"
    sql(beta_data, "INSERT INTO records(id,value) VALUES(2,'reviewed-beta')")
    before = channel.read_snapshot()
    assert channel.detach_placement(before.placements[0], expected_channel=before.review_payload()) == "detached"
    unplaced = channel.read_snapshot()
    calls = []
    def publish(key):
        calls.append(key)
        assert sql(stable / "records.sqlite", "SELECT id,value FROM records ORDER BY id") == [
            (1, "original"), (2, "reviewed-beta")]
        assert channel.read_snapshot() == unplaced
        with pytest.raises(RuntimeChannelConflict, match="fenced"):
            with channel.execution("trial:candidate1", lifecycle.release_digest,
                                   expected_edition=(unplaced.edition_revision, "local_trial")):
                pytest.fail("Unplaced Beta cannot execute during adoption")
        return {"ok": True}
    result = lifecycle.accept_beta(webspace_id=None, publish=publish)
    after = channel.read_snapshot()
    assert result["completed"] and result["runtime_selection"] is None
    assert result["selected_edition"] == after.selected_edition.to_dict()
    assert after.selected_edition.source == "stable_installation"
    assert after.selected_edition.release_digest == lifecycle.release_digest
    assert after.edition_revision == unplaced.edition_revision + 1
    assert not after.placements and after.placements_revision == unplaced.placements_revision
    record = ApplicationRuntimeTransition(channel).get(lifecycle.stable_operation_id)
    assert record["intent"]["expected_channel"] == unplaced.review_payload()
    assert record["intent"]["target"]["schema"] == "adaos.application.selected_runtime_edition.v1"
    assert "webspace_id" not in record["intent"]["target"]
    assert lifecycle.accept_beta(webspace_id=None, publish=publish)["completed"]
    assert len(calls) == 1


def test_confirmed_publication_cut_cannot_adopt_after_placement_membership_changes(tmp_path):
    from adaos.services.applications.publication_attempts import reviewed_publication
    state, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    reviewed = channel.read_snapshot()
    channel.select(reviewed.selected_edition.place("mobile"), expected_revision=0, join_existing=True,
                   expected_edition_revision=reviewed.edition_revision)
    review = {"action": "promote_stable", "operation_id": "reviewed-cut", "application_id": "sample",
              "actor_ref": "user:owner", "plan": {"candidate_id": lifecycle.candidate_id,
                  "expected_selections": [item.to_dict() for item in reviewed.placements],
                  "expected_channel": reviewed.review_payload()}}
    with reviewed_publication(review), pytest.raises(RuntimeChannelConflict, match="changed before data cutover"):
        lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: pytest.fail("Stale review cannot publish"))
    assert sql(stable / "records.sqlite", "SELECT id,value FROM records") == [(1, "original")]
    assert len(channel.read_snapshot().placements) == 2
    assert channel.pending_transitions() == ()


def test_empty_chain_trial_keeps_two_independent_copies_not_a_third_migration_copy(tmp_path):
    state, stable, _channel = seed(tmp_path)
    beta = tmp_path / "beta/data"
    lifecycle = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id="sample", candidate_id="empty-chain", release_digest="sha256:" + "b" * 64,
        stable_digest=DIGEST, components=(OwnedDataComponent("skill:worker", stable, beta, stable,
            manifest(0), manifest(0)),))
    assert lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _key: {"ok": True})["completed"]
    retained = list(lifecycle.recovery.rglob("records.sqlite"))
    assert len(retained) == 1
    assert "stable" in retained[0].parts
    assert not list(lifecycle.recovery.rglob("migrated"))
    sql(beta / "records.sqlite", "INSERT INTO records VALUES(2,'beta only')")
    assert len(sql(stable / "records.sqlite", "SELECT * FROM records")) == 1
    assert len(sql(retained[0], "SELECT * FROM records")) == 1
    assert lifecycle.accept_beta(webspace_id="desktop", publish=lambda _key: {"ok": True})["completed"]
    assert len(sql(stable / "records.sqlite", "SELECT * FROM records")) == 2


def test_declared_json_state_file_is_adopted_atomically(tmp_path):
    stable = tmp_path / "workspace/data"
    state_file = stable / "state/state.json"
    state_file.parent.mkdir(parents=True)
    state_file.write_text('{"records":["stable"]}', encoding="utf-8")
    state = tmp_path / "state"
    channel = ApplicationRuntimeChannel(state, "state-file-app")
    channel.select(
        RuntimeSelection(
            webspace_id="desktop",
            application_id="state-file-app",
            source="stable_installation",
            release_digest=DIGEST,
            runtime_root_ref="workspace",
            revision=1,
        ),
        expected_revision=0,
    )
    beta = tmp_path / "beta/data"
    lifecycle = LocalApplicationDataLifecycle(
        state_root=state,
        private_root=tmp_path,
        application_id="state-file-app",
        candidate_id="candidate-state-file",
        release_digest="sha256:" + "b" * 64,
        stable_digest=DIGEST,
        components=(
            OwnedDataComponent(
                "skill:state-file",
                stable,
                beta,
                stable,
                state_file_manifest(),
                state_file_manifest(),
            ),
        ),
    )

    def activate(_key):
        assert (beta / "state/state.json").read_text(encoding="utf-8") == '{"records":["stable"]}'
        (beta / "state/state.json").write_text(
            '{"records":["stable","beta"]}',
            encoding="utf-8",
        )
        return {"ok": True}

    lifecycle.prepare_beta(webspace_id="desktop", activate=activate)
    lifecycle.accept_beta(
        webspace_id="desktop",
        publish=lambda _key: {"ok": True},
    )

    assert json.loads(state_file.read_text(encoding="utf-8")) == {
        "records": ["stable", "beta"]
    }


def test_explicit_beta_replacement_reseeds_from_stable_and_retains_old_beta(tmp_path):
    state, stable, channel = seed(tmp_path)
    first = LocalApplicationDataLifecycle(
        state_root=state,
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker",
            stable,
            tmp_path / "beta1/data",
            stable,
            {},
            manifest(1),
        ),),
    )
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    sql(tmp_path / "beta1/data/records.sqlite", "INSERT INTO records(id,value) VALUES(2,'beta-only')")

    second = LocalApplicationDataLifecycle(
        state_root=state,
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate2",
        release_digest="sha256:" + "2" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker",
            stable,
            tmp_path / "beta2/data",
            stable,
            {},
            manifest(1),
        ),),
    )
    with pytest.raises(RuntimeChannelConflict, match="data-loss acknowledgement"):
        second.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})

    result = second.prepare_beta(
        webspace_id="desktop",
        activate=lambda _: {"ok": True},
        allow_beta_data_reset=True,
    )

    assert result["completed"]
    assert channel.read()[0].runtime_root_ref == "trial:candidate2"
    assert channel.read()[0].revision == 3
    assert sql(tmp_path / "beta2/data/records.sqlite", "SELECT id,value FROM records ORDER BY id") == [
        (1, "original"),
    ]
    assert sql(tmp_path / "beta1/data/records.sqlite", "SELECT id,value FROM records ORDER BY id") == [
        (1, "original"),
        (2, "beta-only"),
    ]


def test_beta_upgrade_preserves_selected_records_and_stable_acceptance_base(tmp_path):
    state, stable, channel = seed(tmp_path)
    first = coordinator(tmp_path, 1)
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    old_beta = tmp_path / "beta1/data"
    sql(old_beta / "records.sqlite", "INSERT INTO records(id,value) VALUES(2,'held-budget-and-user-photo')")
    second = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id="sample", candidate_id="candidate2", release_digest="sha256:" + "2" * 64,
        stable_digest=DIGEST, beta_source_ref=("trial:candidate1", "sha256:" + "1" * 64),
        components=(OwnedDataComponent("skill:worker", stable, tmp_path / "beta2/data", stable,
            {}, manifest(2), old_beta),))
    calls = []
    def carry_jobs(key):
        with pytest.raises(RuntimeChannelConflict, match="fenced"):
            with channel.execution("trial:candidate1", "sha256:" + "1" * 64):
                pass
        calls.append(key)
        return {"ok": True}
    assert second.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True},
        prepare_runtime_state=carry_jobs)["completed"]
    assert sql(tmp_path / "beta2/data/records.sqlite", "SELECT id,value FROM records ORDER BY id") == [
        (1, "original"), (2, "held-budget-and-user-photo")]
    assert sql(stable / "records.sqlite", "SELECT id FROM records") == [(1,)]
    assert second.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True},
        prepare_runtime_state=carry_jobs)["completed"]
    assert len(calls) == 1
    assert second.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})["completed"]
    assert sql(stable / "records.sqlite", "SELECT id FROM records ORDER BY id") == [(1,), (2,)]
    assert sql(old_beta / "records.sqlite", "SELECT id FROM records ORDER BY id") == [(1,), (2,)]


def test_beta_upgrade_rejects_changed_source_channel(tmp_path):
    state, stable, _ = seed(tmp_path)
    lifecycle = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id="sample", candidate_id="candidate2", release_digest="sha256:" + "2" * 64,
        stable_digest=DIGEST, beta_source_ref=("trial:another", "sha256:" + "1" * 64),
        components=(OwnedDataComponent("skill:worker", stable, tmp_path / "beta2/data", stable,
            {}, manifest(1), tmp_path / "beta1/data"),))
    with pytest.raises(RuntimeChannelConflict, match="retained upgrade source"):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    assert not (tmp_path / "beta2/data/records.sqlite").exists()


def test_beta_upgrade_carries_blobs_and_state_without_changing_stable_baseline(tmp_path):
    state, stable, channel = seed(tmp_path)
    contract = blob_manifest(1)
    contract["data_lifecycle"]["state_files"] = state_file_manifest()["data_lifecycle"]["state_files"]
    (stable / "state").mkdir()
    (stable / "state/state.json").write_text('{"setting":"stable"}')
    stable_blob = blob(stable, b"original-photo")
    first = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id="sample", candidate_id="candidate1", release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST, components=(OwnedDataComponent("skill:worker", stable,
            tmp_path / "beta1/data", stable, contract, contract),))
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    old_beta = tmp_path / "beta1/data"
    (old_beta / "state/state.json").write_text('{"setting":"beta"}')
    beta_blob = blob(old_beta, b"user-new-result")
    second = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id="sample", candidate_id="candidate2", release_digest="sha256:" + "2" * 64,
        stable_digest=DIGEST, beta_source_ref=("trial:candidate1", "sha256:" + "1" * 64),
        components=(OwnedDataComponent("skill:worker", stable, tmp_path / "beta2/data", stable,
            contract, contract, old_beta),))
    second.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    assert json.loads((tmp_path / "beta2/data/state/state.json").read_text()) == {"setting": "beta"}
    assert (tmp_path / "beta2/data" / beta_blob.relative_to(old_beta)).read_bytes() == b"user-new-result"
    assert stable_blob.read_bytes() == b"original-photo"
    second.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})
    assert json.loads((stable / "state/state.json").read_text()) == {"setting": "beta"}


@pytest.mark.parametrize("fail_activation", [False, True])
def test_beta_upgrade_compensation_restores_source_beta_and_configuration(tmp_path, fail_activation):
    state, stable, channel = seed(tmp_path)
    first = coordinator(tmp_path, 1)
    first.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    config = ApplicationConfigurationStore(state, "sample", "skill:worker")
    config.update_beta(candidate_id="candidate1", schema=CONFIG["schema"], values={"page_size": 25},
        credentials={}, expected_revision=config.read()["revision"])
    original_beta_config = config.read()["beta"]
    second = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path,
        application_id="sample", candidate_id="candidate2", release_digest="sha256:" + "2" * 64,
        stable_digest=DIGEST, beta_source_ref=("trial:candidate1", "sha256:" + "1" * 64),
        components=(OwnedDataComponent("skill:worker", stable, tmp_path / "beta2/data", stable,
            {}, manifest(1), tmp_path / "beta1/data"),))
    def activate(_):
        if fail_activation:
            raise SystemExit("interrupted upgrade")
        return {"ok": True}
    if fail_activation:
        with pytest.raises(SystemExit):
            second.prepare_beta(webspace_id="desktop", activate=activate)
        second.abort_beta_preparation(verify_source=lambda _: {"ok": True})
    else:
        second.prepare_beta(webspace_id="desktop", activate=activate)
        config.update_beta(candidate_id="candidate2", schema=CONFIG["schema"], values={"page_size": 40},
            credentials={}, expected_revision=config.read()["revision"])
        second.reject_beta(webspace_id="desktop", verify_source=lambda _: {"ok": True})
    assert channel.read()[0].runtime_root_ref == "trial:candidate1"
    assert config.read()["beta"] == original_beta_config
    assert sql(stable / "records.sqlite", "SELECT id,value FROM records") == [(1, "original")]


def test_publication_interruption_keeps_both_runtimes_fenced_and_retries_exact_effect(tmp_path):
    _state, _stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    sql(tmp_path / "beta1/data/records.sqlite", "INSERT INTO records(id,value) VALUES(2,'beta')")
    keys = []

    def fail(key):
        keys.append(key)
        raise SystemExit("publication response lost")

    with pytest.raises(SystemExit):
        lifecycle.accept_beta(webspace_id="desktop", publish=fail)
    with pytest.raises(RuntimeChannelConflict, match="fenced"):
        with channel.execution("trial:candidate1", "sha256:" + "1" * 64):
            pass
    result = coordinator(tmp_path, 1).accept_beta(webspace_id="desktop", publish=lambda key: keys.append(key) or {"ok": True})
    assert result["completed"] and len(keys) == 2 and keys[0] == keys[1]


def test_conflicting_stable_writes_are_not_silently_overwritten(tmp_path):
    _state, stable, _channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    sql(stable / "records.sqlite", "INSERT INTO records(id,value) VALUES(3,'external')")
    with pytest.raises(RuntimeChannelConflict, match="Stable data changed"):
        lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: pytest.fail("Must not publish conflicting data"))
    assert len(sql(stable / "records.sqlite", "SELECT * FROM records")) == 2


@pytest.mark.parametrize("extra", [{"events": {"subscribe": ["timer.tick"]}}, {"service": {"run": "worker"}},
                                  {"runtime": {"lifecycle": {"after_activate": "start"}}}])
def test_background_workers_are_rejected_without_false_drain_receipts(tmp_path, extra):
    seed(tmp_path)
    with pytest.raises(ValueError, match="verified owner drain"):
        coordinator(tmp_path, 1, extra)


def test_demand_control_subscriptions_do_not_require_a_drain_adapter(tmp_path):
    seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1, {
        "events": {
            "subscribe": [
                "webio.stream.snapshot.requested",
                "webio.stream.subscription.changed",
            ]
        },
        "runtime": {
            "activation": {
                "mode": "lazy",
                "startup_allowed": False,
                "background_refresh": False,
            }
        },
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
        },
    })

    result = lifecycle.prepare_beta(
        webspace_id="desktop",
        activate=lambda _key: {"ok": True},
    )

    assert result["completed"] is True


def test_stateless_event_subscriber_with_declared_drain_is_admitted(tmp_path):
    seed(tmp_path)
    target = {
        "events": {"subscribe": ["timer.tick"]},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
        },
    }
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker",
            None,
            tmp_path / "beta1/data",
            tmp_path / "workspace/data",
            {},
            target,
        ),),
    )

    result = lifecycle.prepare_beta(
        webspace_id="desktop",
        activate=lambda _key: {"ok": True},
    )

    assert result["completed"] is True
    assert result["runtime_selection"]["source"] == "local_trial"


def test_empty_legacy_subscriber_can_be_adopted_as_reconstructible(tmp_path):
    seed(tmp_path)
    stable = tmp_path / "workspace/legacy-empty"
    stable.mkdir(parents=True)
    target = {
        "events": {"subscribe": ["timer.tick"]},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
            "legacy_adoption": "reconstructible_empty",
        },
    }

    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate-legacy-adoption",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(
            OwnedDataComponent(
                "skill:worker",
                stable,
                tmp_path / "beta-legacy/data",
                tmp_path / "workspace/target-data",
                {"events": {"subscribe": ["timer.tick"]}},
                target,
            ),
        ),
    )

    assert lifecycle.prepare_beta(
        webspace_id="desktop", activate=lambda _key: {"ok": True}
    )["completed"] is True


def test_reconstructible_legacy_adoption_rejects_any_owned_file(tmp_path):
    seed(tmp_path)
    stable = tmp_path / "workspace/legacy-data"
    stable.mkdir(parents=True)
    (stable / "unknown.json").write_text("{}", encoding="utf-8")
    target = {
        "events": {"subscribe": ["timer.tick"]},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
            "legacy_adoption": "reconstructible_empty",
        },
    }

    with pytest.raises(ValueError, match="verified owner drain"):
        LocalApplicationDataLifecycle(
            state_root=tmp_path / "state",
            private_root=tmp_path,
            application_id="sample",
            candidate_id="candidate-legacy-data",
            release_digest="sha256:" + "1" * 64,
            stable_digest=DIGEST,
            components=(
                OwnedDataComponent(
                    "skill:worker",
                    stable,
                    tmp_path / "beta-legacy-data/data",
                    tmp_path / "workspace/target-data",
                    {"events": {"subscribe": ["timer.tick"]}},
                    target,
                ),
            ),
        )


def test_legacy_core_skill_memory_can_be_adopted_without_claiming_other_state(
    tmp_path,
):
    seed(tmp_path)
    stable = tmp_path / "workspace/legacy-core-memory"
    (stable / "db").mkdir(parents=True)
    (stable / "db/skill_env.json").write_text(
        '{"schema":"adaos.skill.env.v1","values":{}}', encoding="utf-8"
    )
    target = {
        "events": {"subscribe": ["timer.tick"]},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "memory_budget": {
            "caches": [{"name": "session", "storage": "skill_memory"}]
        },
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
            "legacy_adoption": "core_managed_only",
        },
    }

    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate-core-memory",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker",
            stable,
            tmp_path / "beta-core-memory/data",
            tmp_path / "workspace/target-data",
            {"events": {"subscribe": ["timer.tick"]}},
            target,
        ),),
    )

    assert lifecycle.prepare_beta(
        webspace_id="desktop", activate=lambda _key: {"ok": True}
    )["completed"] is True
    assert (tmp_path / "beta-core-memory/data/db/skill_env.json").is_file()


def test_legacy_core_skill_memory_bridge_rejects_foreign_state(tmp_path):
    seed(tmp_path)
    stable = tmp_path / "workspace/legacy-core-memory-with-foreign-state"
    (stable / "db").mkdir(parents=True)
    (stable / "db/skill_env.json").write_text("{}", encoding="utf-8")
    (stable / "db/foreign.sqlite").write_bytes(b"not-owned")
    target = {
        "events": {"subscribe": ["timer.tick"]},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "memory_budget": {
            "caches": [{"name": "session", "storage": "skill_memory"}]
        },
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
            "legacy_adoption": "core_managed_only",
        },
    }

    with pytest.raises(ValueError, match="verified owner drain"):
        LocalApplicationDataLifecycle(
            state_root=tmp_path / "state",
            private_root=tmp_path,
            application_id="sample",
            candidate_id="candidate-foreign-state",
            release_digest="sha256:" + "1" * 64,
            stable_digest=DIGEST,
            components=(OwnedDataComponent(
                "skill:worker",
                stable,
                tmp_path / "beta-foreign-state/data",
                tmp_path / "workspace/target-data",
                {"events": {"subscribe": ["timer.tick"]}},
                target,
            ),),
        )


def test_legacy_declared_json_and_core_memory_are_retained_in_beta(tmp_path):
    seed(tmp_path)
    stable = tmp_path / "workspace/legacy-json"
    (stable / "db").mkdir(parents=True)
    values = {
        "db/records.json": b'[{"id":1,"value":"retained"}]',
        "db/skill_env.json": b'{"legacy.sessions":{"session.1":{"state":"saved"}}}',
    }
    for name, raw in values.items():
        (stable / name).write_bytes(raw)
    target = skill_memory_manifest()
    target["data_lifecycle"].update(legacy_adoption="declared_json_files", state_files=[
        {"path": "db/records.json", "format": "json", "max_bytes": 1024},
    ])
    beta = tmp_path / "beta-json/data"
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state", private_root=tmp_path, application_id="sample",
        candidate_id="candidate-json", release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST, components=(OwnedDataComponent(
            "skill:worker", stable, beta, tmp_path / "workspace/target-json",
            {"events": {"subscribe": ["timer.tick"]}}, target,
        ),),
    )
    assert lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})["completed"]
    for name, raw in values.items():
        assert (stable / name).read_bytes() == raw
        assert (beta / name).read_bytes() == raw
    assert lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})["completed"]
    for name, raw in values.items():
        assert (stable / name).read_bytes() == raw
        assert (tmp_path / "workspace/target-json" / name).read_bytes() == raw


@pytest.mark.parametrize("fault", ["undeclared", "invalid_json", "too_large", "opaque", "no_memory_adapter"])
def test_legacy_declared_json_adoption_rejects_unverified_state(tmp_path, fault):
    stable = tmp_path / "workspace/legacy-json"
    (stable / "db").mkdir(parents=True)
    (stable / "db/records.json").write_text('[{"id":1}]', encoding="utf-8")
    (stable / "db/skill_env.json").write_text('{}', encoding="utf-8")
    target = skill_memory_manifest()
    contract = {"path": "db/records.json", "format": "json", "max_bytes": 1024}
    target["data_lifecycle"].update(legacy_adoption="declared_json_files", state_files=[contract])
    if fault == "undeclared":
        (stable / "db/unknown.json").write_text('{}', encoding="utf-8")
    elif fault == "invalid_json":
        (stable / "db/records.json").write_text('broken', encoding="utf-8")
    elif fault == "too_large":
        contract["max_bytes"] = 1
    elif fault == "opaque":
        contract["format"] = "opaque"
    else:
        target.pop("memory_budget")
    with pytest.raises(ValueError):
        LocalApplicationDataLifecycle(
            state_root=tmp_path / "state", private_root=tmp_path, application_id="sample",
            candidate_id="candidate-invalid-json", release_digest="sha256:" + "1" * 64,
            stable_digest=DIGEST, components=(OwnedDataComponent(
                "skill:worker", stable, tmp_path / "beta-json/data", tmp_path / "workspace/target-json",
                {"events": {"subscribe": ["timer.tick"]}}, target,
            ),),
        )


def test_declared_core_skill_memory_is_preserved_across_beta_acceptance(tmp_path):
    state = tmp_path / "state"
    stable = tmp_path / "workspace/data"
    beta = tmp_path / "beta/data"
    memory = stable / "db/skill_env.json"
    memory.parent.mkdir(parents=True)
    memory.write_text(json.dumps({"sample.state": {"revision": 1}}), encoding="utf-8")
    channel = ApplicationRuntimeChannel(state, "sample")
    channel.select(
        RuntimeSelection(
            webspace_id="desktop",
            application_id="sample",
            source="stable_installation",
            release_digest=DIGEST,
            runtime_root_ref="workspace",
            revision=1,
        ),
        expected_revision=0,
    )
    declaration = skill_memory_manifest()
    lifecycle = LocalApplicationDataLifecycle(
        state_root=state,
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate-memory",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(
            OwnedDataComponent(
                "skill:worker",
                stable,
                beta,
                stable,
                declaration,
                declaration,
            ),
        ),
    )

    prepared = lifecycle.prepare_beta(
        webspace_id="desktop",
        activate=lambda _key: {"ok": True},
    )
    assert prepared["completed"] is True
    assert json.loads((beta / "db/skill_env.json").read_text(encoding="utf-8")) == {
        "sample.state": {"revision": 1}
    }
    (beta / "db/skill_env.json").write_text(
        json.dumps({"sample.state": {"revision": 2, "selected": "beta"}}),
        encoding="utf-8",
    )

    accepted = lifecycle.accept_beta(
        webspace_id="desktop",
        publish=lambda _key: {"ok": True},
    )

    assert accepted["completed"] is True
    assert json.loads(memory.read_text(encoding="utf-8")) == {
        "sample.state": {"revision": 2, "selected": "beta"}
    }


@pytest.mark.parametrize(
    "change",
    [
        {"lifecycle": {"drain": "missing_tool"}},
        {"lifecycle": {"drain": "runtime_drain"}},
    ],
)
def test_background_drain_does_not_admit_unverified_workers(tmp_path, change):
    seed(tmp_path)
    target = {
        "events": {"subscribe": ["timer.tick"]},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [],
        },
        **change,
    }
    with pytest.raises(ValueError, match="verified owner drain"):
        LocalApplicationDataLifecycle(
            state_root=tmp_path / "state",
            private_root=tmp_path,
            application_id="sample",
            candidate_id="candidate1",
            release_digest="sha256:" + "1" * 64,
            stable_digest=DIGEST,
            components=(OwnedDataComponent(
                "skill:worker",
                tmp_path / "workspace/data",
                tmp_path / "beta1/data",
                tmp_path / "workspace/data",
                {},
                target,
            ),),
        )


def test_stateful_native_worker_with_declared_store_and_hooks_is_admitted(tmp_path):
    target = {
        "service": {"run": "worker"},
        "lifecycle": {"drain": "runtime_drain", "rehydrate": "runtime_rehydrate"},
        "tools": [
            {"name": "runtime_drain", "entry": "handlers.main:runtime_drain"},
            {"name": "runtime_rehydrate", "entry": "handlers.main:runtime_rehydrate"},
        ],
        "data_lifecycle": {
            "schema": "adaos.skill.data_lifecycle.v1",
            "execution": "native_tools",
            "databases": [{"path": "records.sqlite", "migrations": []}],
        },
    }
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate-stateful",
        release_digest="sha256:" + "1" * 64,
        stable_digest=None,
        components=(OwnedDataComponent(
            "skill:worker",
            None,
            tmp_path / "beta-stateful/data",
            tmp_path / "workspace/stateful-data",
            {},
            target,
        ),),
    )

    result = lifecycle.prepare_beta(
        webspace_id="desktop",
        activate=lambda _key: {"ok": True},
    )

    assert result["completed"] is True
    assert result["runtime_selection"]["source"] == "local_trial"


def test_undeclared_data_remains_untouched(tmp_path):
    _state, stable, _channel = seed(tmp_path)
    (stable / "attachment.txt").write_text("private attachment", encoding="utf-8")
    with pytest.raises(ValueError, match="Undeclared runtime data"):
        coordinator(tmp_path, 1).prepare_beta(webspace_id="desktop", activate=lambda _: pytest.fail("Must not activate"))
    assert (stable / "attachment.txt").read_text() == "private attachment"


def test_declared_sqlite_schema_mutex_is_coordination_metadata(tmp_path):
    root = tmp_path / "data"
    (root / "db").mkdir(parents=True)
    (root / "db/records.schema.lock").write_bytes(b"0")

    inventory(
        root,
        {"db/records.sqlite": ()},
        coordination_files=declared_coordination_files(
            {
                "data_lifecycle": {
                    "schema": "adaos.skill.data_lifecycle.v1",
                    "execution": "native_tools",
                    "databases": [
                        {"path": "db/records.sqlite", "migrations": []}
                    ],
                }
            }
        ),
    )


def test_unrelated_mutex_file_is_not_admitted(tmp_path):
    root = tmp_path / "data"
    (root / "db").mkdir(parents=True)
    (root / "db/unrelated.schema.lock").write_bytes(b"0")

    with pytest.raises(ValueError, match="Undeclared runtime data"):
        inventory(root, {"db/records.sqlite": ()})


def test_core_quarantine_log_is_operational_evidence_not_application_state(tmp_path):
    root = tmp_path / "data"
    (root / "logs").mkdir(parents=True)
    (root / "logs/quarantine.jsonl").write_text(
        '{"reason":"runtime_policy"}\n', encoding="utf-8"
    )

    inventory(root, {})

    (root / "logs/skill-owned.log").write_text("not declared", encoding="utf-8")
    with pytest.raises(ValueError, match="Undeclared runtime data"):
        inventory(root, {})


def test_legacy_state_adoption_receipt_is_core_metadata_not_application_state(tmp_path):
    root = tmp_path / "data"
    receipt = root / "internal/legacy-state-adoption.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(
        '{"schema":"adaos.skill_state.legacy_adoption.v1"}',
        encoding="utf-8",
    )

    inventory(root, {})

    (root / "internal/skill-owned.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="Undeclared runtime data"):
        inventory(root, {})


def test_declared_skill_log_is_operational_evidence_not_application_state(tmp_path):
    root = tmp_path / "data"
    path = root / "internal/worker/logs/failures.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text('{"reason":"provider_failure"}\n', encoding="utf-8")
    manifest_value = manifest(1)
    manifest_value["data_lifecycle"]["operational_evidence_files"] = [
        "internal/worker/logs/failures.jsonl"
    ]

    inventory(
        root,
        declared_databases(manifest_value),
        operational_evidence_files=declared_operational_evidence_files(manifest_value),
    )


def test_declared_reconstructible_directory_is_admitted_but_not_implicit_state(tmp_path):
    root = tmp_path / "data"
    path = root / "attempts/run-1/result.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"derived":true}\n', encoding="utf-8")
    value = manifest(1)
    value["data_lifecycle"]["reconstructible_directories"] = ["attempts"]

    inventory(
        root,
        declared_databases(value),
        reconstructible_directories=declared_reconstructible_directories(value),
    )

    with pytest.raises(ValueError, match="Undeclared runtime data"):
        inventory(root, declared_databases(value))


@pytest.mark.parametrize(
    "path", ["../attempts", "C:/attempts", "attempts/../objects", "attempts//objects"]
)
def test_reconstructible_directory_paths_are_bounded(path):
    value = manifest(1)
    value["data_lifecycle"]["reconstructible_directories"] = [path]
    with pytest.raises(ValueError, match="relative owner path"):
        declared_reconstructible_directories(value)


@pytest.mark.parametrize(
    "path",
    ["../failures.jsonl", "C:/logs/failures.jsonl", "failures.jsonl", "logs/state.db"],
)
def test_operational_evidence_paths_are_exact_logs(path):
    value = manifest(1)
    value["data_lifecycle"]["operational_evidence_files"] = [path]
    with pytest.raises(ValueError, match="relative .* below logs"):
        declared_operational_evidence_files(value)


@pytest.mark.parametrize(
    "path", ["../mutex.lock", "C:/mutex.lock", "db/mutex.txt", "db/../mutex.lock"]
)
def test_coordination_file_paths_are_exact_owner_mutexes(path):
    value = manifest(1)
    value["data_lifecycle"]["coordination_files"] = [path]
    with pytest.raises(ValueError, match="relative owner"):
        declared_coordination_files(value)


def test_declared_local_blob_objects_follow_the_fenced_data_cutover(tmp_path):
    _state, stable, _channel = seed(tmp_path)
    original = blob(stable, b"stable-photo")
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker",
            stable,
            tmp_path / "beta1/data",
            stable,
            blob_manifest(0),
            blob_manifest(1),
        ),),
    )

    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    beta = tmp_path / "beta1/data"
    assert (beta / original.relative_to(stable)).read_bytes() == b"stable-photo"
    added = blob(beta, b"beta-photo")

    lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})

    assert original.read_bytes() == b"stable-photo"
    assert (stable / added.relative_to(beta)).read_bytes() == b"beta-photo"


def test_first_blob_capability_can_recover_a_pre_adapter_candidate(tmp_path):
    _state, stable, _channel = seed(tmp_path)
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker", stable, tmp_path / "beta1/data", stable, manifest(0), blob_manifest(1)
        ),),
    )
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    beta = tmp_path / "beta1/data"
    added = blob(beta, b"first-beta-photo")
    receipts = list((tmp_path / "recovery/applications").rglob("stable_blobs/files.receipt.json"))
    assert len(receipts) == 1
    receipts[0].unlink()

    lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})

    assert (stable / added.relative_to(beta)).read_bytes() == b"first-beta-photo"


def test_blob_capability_does_not_admit_arbitrary_or_corrupted_files(tmp_path):
    _state, stable, _channel = seed(tmp_path)
    (stable / "files/photos/objects/aa").mkdir(parents=True)
    (stable / "files/photos/objects/aa/not-a-digest.bin").write_bytes(b"payload")
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(OwnedDataComponent(
            "skill:worker", stable, tmp_path / "beta1/data", stable, blob_manifest(0), blob_manifest(1)
        ),),
    )
    with pytest.raises(ValueError, match="content-addressed object name"):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: pytest.fail("Must not activate"))


def test_blob_transition_rejects_content_mismatch(tmp_path):
    root = tmp_path / "owner"
    target = blob(root, b"original")
    target.write_bytes(b"tampered")
    with pytest.raises(ValueError, match="bytes do not match"):
        BlobDataTransition(tmp_path).inventory(root / "files")


@pytest.mark.parametrize("path", ["../other.sqlite", "C:/other.sqlite", "a/../other.sqlite", "files/secrets.json"])
def test_manifest_store_paths_are_owner_relative(path):
    value = manifest(1)
    value["data_lifecycle"]["databases"][0]["path"] = path
    with pytest.raises(ValueError, match="owner data path"):
        declared_databases(value)


@pytest.mark.parametrize("phase", ["beta", "stable"])
def test_existing_destination_data_is_not_discarded(tmp_path, phase):
    seed(tmp_path)
    target = tmp_path / "workspace/new-bucket/data"
    lifecycle = coordinator(tmp_path, 1, target_root=target)
    destination = tmp_path / "beta1/data" if phase == "beta" else target
    sql(destination / "records.sqlite", "CREATE TABLE records(id INTEGER)")
    sql(destination / "records.sqlite", "INSERT INTO records VALUES(99)")
    with pytest.raises(RuntimeChannelConflict, match="Target data already exists"):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
        lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: pytest.fail("Must not overwrite unrelated data"))
    assert sql(destination / "records.sqlite", "SELECT * FROM records") == [(99,)]


def test_successful_minor_version_data_adoption_preserves_old_bucket(tmp_path):
    seed(tmp_path)
    target = tmp_path / "workspace/new-bucket/data"
    lifecycle = coordinator(tmp_path, 1, target_root=target)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    sql(tmp_path / "beta1/data/records.sqlite", "INSERT INTO records(id,value) VALUES(2,'beta')")
    lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})
    assert len(sql(target / "records.sqlite", "SELECT * FROM records")) == 2
    assert len(sql(tmp_path / "workspace/data/records.sqlite", "SELECT * FROM records")) == 1


def test_bounded_database_template_resolves_only_matching_owner_files(tmp_path):
    root = tmp_path / "owner"
    first = "project-" + "a" * 32 + ".sqlite3"
    second = "project-" + "b" * 32 + ".sqlite3"
    sql(root / first, "CREATE TABLE records(id INTEGER PRIMARY KEY)")
    sql(root / second, "CREATE TABLE records(id INTEGER PRIMARY KEY)")

    declaration = template_manifest(max_matches=2)
    templates = declared_database_templates(declaration)
    resolved = resolve_declared_databases(declaration, (root,))

    assert len(templates) == 1
    assert templates[0].path_template == "project-{hex32}.sqlite3"
    assert set(resolved) == {first, second}
    inventory(root, resolved, coordination_files=declared_coordination_files(
        declaration, databases=resolved
    ))


def test_database_template_limit_and_unknown_tokens_fail_closed(tmp_path):
    root = tmp_path / "owner"
    for character in ("a", "b"):
        sql(
            root / ("project-" + character * 32 + ".sqlite3"),
            "CREATE TABLE records(id INTEGER PRIMARY KEY)",
        )
    with pytest.raises(ValueError, match="exceeded max_matches"):
        resolve_declared_databases(template_manifest(max_matches=1), (root,))

    declaration = template_manifest()
    declaration["data_lifecycle"]["databases"][0]["path_template"] = "project-{slug}.sqlite3"
    with pytest.raises(ValueError, match="supported bounded tokens"):
        declared_database_templates(declaration)


def test_beta_can_add_a_database_from_a_declared_template(tmp_path):
    stable = tmp_path / "workspace/data"
    first = "project-" + "a" * 32 + ".sqlite3"
    second = "project-" + "b" * 32 + ".sqlite3"
    sql(stable / first, "CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT)")
    sql(stable / first, "INSERT INTO records VALUES(1,'stable')")
    state = tmp_path / "state"
    channel = ApplicationRuntimeChannel(state, "sample")
    channel.select(
        RuntimeSelection(
            webspace_id="desktop",
            application_id="sample",
            source="stable_installation",
            release_digest=DIGEST,
            runtime_root_ref="workspace",
            revision=1,
        ),
        expected_revision=0,
    )
    declaration = template_manifest()
    lifecycle = LocalApplicationDataLifecycle(
        state_root=state,
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=DIGEST,
        components=(
            OwnedDataComponent(
                "skill:worker",
                stable,
                tmp_path / "beta/data",
                stable,
                declaration,
                declaration,
            ),
        ),
    )
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    sql(tmp_path / "beta/data" / second, "CREATE TABLE records(id INTEGER PRIMARY KEY, value TEXT)")
    sql(tmp_path / "beta/data" / second, "INSERT INTO records VALUES(2,'beta')")
    lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": True})

    assert sql(stable / first, "SELECT * FROM records") == [(1, "stable")]
    assert sql(stable / second, "SELECT * FROM records") == [(2, "beta")]


def test_data_declaration_is_consistent_with_both_skill_schemas():
    import json
    from pathlib import Path
    import jsonschema
    declaration = manifest(1)["data_lifecycle"]
    root = Path(__file__).resolve().parents[1] / "src/adaos"
    schemas = [json.loads((root / path).read_text(encoding="utf-8"))["properties"]["data_lifecycle"]
               for path in ("abi/skill.schema.json", "services/skill/skill_schema.json")]
    assert schemas[0] == schemas[1]
    for schema in schemas:
        jsonschema.Draft202012Validator.check_schema(schema)
        jsonschema.validate(declaration, schema)
        jsonschema.validate(template_manifest()["data_lifecycle"], schema)
        for path in ("../records.sqlite", "a/../b", "a//b", "/outside", "C:/outside"):
            with pytest.raises(jsonschema.ValidationError):
                jsonschema.validate({**declaration, "databases": [{"path": path, "migrations": []}]}, schema)


def test_data_declaration_preserves_runtime_migration_checksum_fields():
    declaration = manifest(1)
    migration = declaration["data_lifecycle"]["databases"][0]["migrations"][0]
    migration["idempotent"] = True
    migration["dialects"] = ["sqlite", "postgresql"]

    parsed = declared_databases(declaration)["records.sqlite"][0]

    assert parsed.idempotent is True
    assert parsed.dialects == ("sqlite", "postgresql")
    assert parsed.checksum == RelationalMigration(
        version=1,
        name="field1",
        statements=("ALTER TABLE records ADD COLUMN field1 TEXT",),
        idempotent=True,
        dialects=("sqlite", "postgresql"),
    ).checksum


def test_failed_beta_activation_can_restore_stable_settings_without_touching_data(tmp_path):
    state, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    with pytest.raises(RuntimeChannelConflict, match="not verified"):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": False})
    config = ApplicationConfigurationStore(state, "sample", "skill:worker")
    assert config.read()["beta"]["active"]
    failed_beta = (tmp_path / "beta1/data/records.sqlite").read_bytes()
    result = lifecycle.abort_beta_preparation(verify_source=lambda _: {"ok": True})
    assert result["aborted"] and not result["completed"]
    assert config.read()["beta"]["active"] is False
    assert sql(stable / "records.sqlite", "SELECT * FROM records") == [(1, "original")]
    assert (tmp_path / "beta1/data/records.sqlite").read_bytes() == failed_beta
    with channel.execution("workspace", DIGEST):
        pass
    assert lifecycle.abort_beta_preparation(verify_source=lambda _: pytest.fail("No duplicate recovery")) == result
    with pytest.raises(RuntimeChannelConflict, match="cancelled"):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: pytest.fail("Do not reuse cancelled Candidate"))


def test_rejected_completed_beta_restores_stable_channel_and_retains_beta_data(tmp_path):
    state, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    beta = tmp_path / "beta1/data/records.sqlite"
    sql(beta, "INSERT INTO records(id,value) VALUES(2,'beta-only')")
    config = ApplicationConfigurationStore(state, "sample", "skill:worker")
    assert config.read()["beta"]["active"] is True

    result = lifecycle.reject_beta(webspace_id="desktop", verify_source=lambda _: {"ok": True})

    selected = channel.read()
    assert result["completed"] and selected is not None
    assert len(selected) == 1
    assert selected[0].runtime_root_ref == "workspace"
    assert selected[0].release_digest == DIGEST
    assert selected[0].revision == 3
    assert config.read()["beta"]["active"] is False
    assert sql(stable / "records.sqlite", "SELECT id,value FROM records") == [(1, "original")]
    assert sql(beta, "SELECT id,value FROM records ORDER BY id") == [(1, "original"), (2, "beta-only")]
    with channel.execution("workspace", DIGEST):
        pass
    assert lifecycle.reject_beta(
        webspace_id="desktop", verify_source=lambda _: pytest.fail("No duplicate compensation")
    ) == result


def test_rejected_first_beta_clears_unpublished_runtime_channel(tmp_path):
    lifecycle = LocalApplicationDataLifecycle(
        state_root=tmp_path / "state",
        private_root=tmp_path,
        application_id="sample",
        candidate_id="candidate1",
        release_digest="sha256:" + "1" * 64,
        stable_digest=None,
        components=(),
    )
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    assert lifecycle.channel.read()[0].runtime_root_ref == "trial:candidate1"

    lifecycle.reject_beta(webspace_id="desktop", verify_source=lambda _: {"ok": True})

    assert lifecycle.channel.read() == ()


def test_recovery_cannot_cancel_after_stable_adoption_started(tmp_path):
    seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    with pytest.raises(RuntimeChannelConflict):
        lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: {"ok": False})
    with pytest.raises(RuntimeChannelConflict, match="adoption has started"):
        lifecycle.abort_beta_preparation(verify_source=lambda _: pytest.fail("Recover publication instead"))
    with pytest.raises(RuntimeChannelConflict, match="no state effects"):
        lifecycle.abort_stable_adoption_before_effects(verify_source=lambda _: pytest.fail("State was adopted"))


@pytest.mark.parametrize('source_verified', [True, False])
def test_failed_stateless_finalize_can_cancel_only_after_source_verification(tmp_path, source_verified):
    _state, _stable, channel = seed(tmp_path)
    lifecycle = LocalApplicationDataLifecycle(state_root=tmp_path / 'state', private_root=tmp_path,
        application_id='sample', candidate_id='candidate', release_digest='sha256:' + '1' * 64,
        stable_digest=DIGEST, components=())
    lifecycle.prepare_beta(webspace_id='desktop', activate=lambda _: {'ok': True})
    selected = channel.read()
    with pytest.raises(RuntimeChannelConflict):
        lifecycle.accept_beta(webspace_id='desktop', publish=lambda _: {'ok': False})
    if not source_verified:
        with pytest.raises(RuntimeChannelConflict, match='not verified'):
            lifecycle.abort_stable_adoption_before_effects(verify_source=lambda _: {'ok': False})
        assert channel.pending_transitions()
    else:
        result = lifecycle.abort_stable_adoption_before_effects(verify_source=lambda _: {'ok': True})
        assert result['aborted'] is True
        assert not channel.pending_transitions()
        with channel.execution('trial:candidate', lifecycle.release_digest):
            pass
    assert channel.read() == selected


def test_stateless_finalize_with_publication_result_is_not_cancelled(tmp_path):
    seed(tmp_path)
    lifecycle = LocalApplicationDataLifecycle(state_root=tmp_path / 'state', private_root=tmp_path,
        application_id='sample', candidate_id='candidate', release_digest='sha256:' + '1' * 64,
        stable_digest=DIGEST, components=())
    lifecycle.prepare_beta(webspace_id='desktop', activate=lambda _: {'ok': True})
    with pytest.raises(RuntimeChannelConflict):
        lifecycle.accept_beta(webspace_id='desktop', publish=lambda _: {'ok': False})
    (lifecycle.stable_recovery / 'publication-result.json').write_text('{}')
    with pytest.raises(RuntimeChannelConflict, match='publication result exists'):
        lifecycle.abort_stable_adoption_before_effects(verify_source=lambda _: pytest.fail('Observe publication'))
    assert lifecycle.channel.pending_transitions()


def test_read_only_stable_preflight_failure_can_be_retired_before_new_candidate(tmp_path, monkeypatch):
    _state, stable, channel = seed(tmp_path)
    lifecycle = coordinator(tmp_path, 1)
    lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: {"ok": True})
    beta = tmp_path / "beta1/data"
    verify = lifecycle.verify_stable_adoption_preflight

    def late_data():
        if channel.pending_transitions():
            (beta / "undeclared.json").write_text("{}", encoding="utf-8")
        verify()

    monkeypatch.setattr(lifecycle, 'verify_stable_adoption_preflight', late_data)
    with pytest.raises(ValueError, match="Undeclared runtime data"):
        lifecycle.accept_beta(webspace_id="desktop", publish=lambda _: pytest.fail("No publish"))

    retired = lifecycle.abort_stable_adoption_before_effects(
        verify_source=lambda _: {"ok": True}
    )
    rejected = lifecycle.reject_beta(
        webspace_id="desktop",
        verify_source=lambda _: {"ok": True},
    )

    assert retired["aborted"] is True
    assert rejected["completed"] is True
    assert channel.read()[0].runtime_root_ref == "workspace"
    assert sql(stable / "records.sqlite", "SELECT * FROM records") == [(1, "original")]


def test_beta_does_not_silently_inherit_credentials_for_a_changed_purpose(tmp_path):
    from adaos.services.applications.configuration import ConfigurationConflict
    state, stable, _channel = seed(tmp_path)
    previous = manifest(0)
    previous["configuration"] = {**CONFIG, "credentials": {"token": {"purpose": "Original explicit purpose"}}}
    target = manifest(1)
    target["configuration"] = {**CONFIG, "credentials": {"token": {"purpose": "Different purpose"}}}
    store = ApplicationConfigurationStore(state, "sample", "skill:worker")
    store.set_stable(release_digest=DIGEST, schema=CONFIG["schema"], values=CONFIG["defaults"],
                     credentials={"token": "credential:" + "a" * 32}, expected_revision=0)
    lifecycle = LocalApplicationDataLifecycle(state_root=state, private_root=tmp_path, application_id="sample",
        candidate_id="candidate", release_digest="sha256:" + "b" * 64, stable_digest=DIGEST,
        components=(OwnedDataComponent("skill:worker", stable, tmp_path / "beta/data", stable, previous, target),))
    with pytest.raises(ConfigurationConflict, match="purpose changed"):
        lifecycle.prepare_beta(webspace_id="desktop", activate=lambda _: pytest.fail("Owner review required"))
    assert store.read()["beta"] is None
