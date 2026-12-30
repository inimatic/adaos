from __future__ import annotations

import json
import pytest
from pathlib import Path
from types import SimpleNamespace

from adaos.services.builder.automation import BuilderAutomationService
from adaos.services.builder.browser_feedback import (
    BuilderBrowserFeedbackService,
    _local_stack_navigation,
    _record_editor_workflows,
    browser_feedback_failures,
)
from adaos.services.skill_factory_worker import _browser_feedback_prompt_projection


def test_visual_qualification_only_exercises_local_navigation(tmp_path):
    file = tmp_path / 'webui.json'
    inputs = {'variant': 'stack', 'selectedStateKey': 'page', 'buttons': [{'id': key} for key in ('overview', 'mutating', 'ignored')]}
    actions = [
        {'on': 'click:overview', 'type': 'updateState', 'params': {'page': 'overview'}},
        {'on': 'click:mutating', 'type': 'updateState', 'params': {'page': 'mutating'}},
        {'on': 'click:mutating', 'type': 'callSkill', 'target': 'fixture.write'},
        {'on': 'click:ignored', 'type': 'updateState', 'params': {'dialog': True}},
    ]
    widget = {'id': 'sidebar', 'type': 'navigation.tabs', 'area': 'navigation', 'inputs': inputs, 'actions': actions}
    doc = {'ui': {'application': {'desktop': {'pageSchema': {'widgets': [widget]}}}}}
    file.write_text(json.dumps(doc), encoding='utf-8')
    assert _local_stack_navigation(file) == []
    doc['uiQualification'] = {'captureLocalNavigation': True}
    file.write_text(json.dumps(doc), encoding='utf-8')
    assert _local_stack_navigation(file) == [{'widget_id': 'sidebar', 'area': 'navigation', 'commands': ['overview']}]


def test_observer_can_use_a_separately_pinned_client_without_changing_the_working_desktop(tmp_path,monkeypatch):
    monkeypatch.setenv('ADAOS_BUILDER_CLIENT_URL','http://127.0.0.1:8101/')
    monkeypatch.setenv('ADAOS_BUILDER_CLIENT_SOURCE',str(tmp_path/'qualified-client'))
    monkeypatch.setenv('ADAOS_BUILDER_BROWSER_PERFORMANCE_PROFILE','shared_local')
    service=BuilderAutomationService(state_dir=tmp_path/'state',repo_root=tmp_path,
        dev_skills_root=tmp_path/'skills',dev_scenarios_root=tmp_path/'scenarios')
    assert service._browser_feedback().client_url=='http://127.0.0.1:8101/'
    assert service._browser_feedback().client_source_root==tmp_path/'qualified-client'
    assert service._browser_feedback().performance_profile=='shared_local'


@pytest.mark.parametrize('profile', ['strict', 'shared_local'])
def test_owner_profile_replaces_untrusted_inherited_browser_budget(tmp_path, monkeypatch, profile):
    source=tmp_path/'scenario';source.mkdir()
    (source/'webui.json').write_text('{"schema":"adaos.webui.v1","ui":{}}',encoding='utf8')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.current_env_type',lambda:'dev')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.resolve_control_token',lambda **kw:'fixture')
    monkeypatch.setenv('ADAOS_E2E_PERFORMANCE_PROFILE','unbounded')
    seen=[]
    def runner(*args,**kwargs):
        seen.append(kwargs['env']['ADAOS_E2E_PERFORMANCE_PROFILE'])
        (Path(kwargs['env']['ADAOS_E2E_OUTPUT'])/'report.json').write_text(json.dumps({'passed':False,'samples':[]}),encoding='utf8')
        return SimpleNamespace(returncode=1,stdout='',stderr='')
    service=BuilderBrowserFeedbackService(state_dir=tmp_path/'state',repo_root=Path(__file__).resolve().parents[1],
        command_runner=runner,performance_profile=profile)
    receipt=service.evaluate(scenario_id='fixture',webspace_id='preview',subnet_id='fixture',task_id='exact-task',source_path=source,
        runtime_url='http://127.0.0.1:8777')
    assert seen==[profile]
    assert receipt['runtime_contract']['performance_profile']==profile
    assert receipt['ok'] is False  # A named local budget never accepts missing evidence.


def test_unknown_operator_performance_profile_is_rejected(tmp_path):
    with pytest.raises(ValueError,match='Unknown operator'):
        BuilderBrowserFeedbackService(state_dir=tmp_path,repo_root=tmp_path,performance_profile='unbounded')


@pytest.mark.parametrize("defect", ["source_mutation", "companion_mutation", "stale_materialization", "none"])
def test_browser_receipt_cannot_accept_changed_source_or_wrong_loaded_revision(tmp_path, monkeypatch, defect):
    source = tmp_path / "scenario"
    source.mkdir()
    (source / "webui.json").write_text('{"schema":"adaos.webui.v1","ui":{}}', encoding="utf-8")
    companion = tmp_path / 'skill'
    companion.mkdir()
    (companion / 'handler.py').write_text('VERSION = 1', encoding='utf-8')
    monkeypatch.setattr("adaos.services.builder.browser_feedback.current_env_type", lambda: "dev")
    monkeypatch.setattr("adaos.services.builder.browser_feedback.resolve_control_token", lambda **kw: "fixture")
    def runner(*args, **kwargs):
        env = kwargs["env"]
        expected = json.loads(env["ADAOS_E2E_EXPECTED_MATERIALIZATION"])
        assert expected["revision"] == "exact-task"
        if defect == "source_mutation":
            (source / "webui.json").write_text('{"changed":true}', encoding="utf-8")
        if defect == 'companion_mutation':
            (companion / 'handler.py').write_text('VERSION = 2', encoding='utf-8')
        observed = {**expected, "revision": "old-task"} if defect == "stale_materialization" else expected
        output = Path(env["ADAOS_E2E_OUTPUT"])
        (output / "report.json").write_text(json.dumps({"passed": True, "samples": [
            {"layout": layout, "authoritative_data_settled": True, "observed_materialization": observed,
             "hard_failures": []} for layout in ("wide", "compact")]}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")
    service = BuilderBrowserFeedbackService(state_dir=tmp_path / "state", repo_root=Path(__file__).resolve().parents[1], command_runner=runner)
    receipt = service.evaluate(scenario_id="fixture", webspace_id="fixture-preview", subnet_id="fixture",
        task_id="exact-task", source_path=source, runtime_url="http://127.0.0.1:8777", require_materialization_identity=True,
        expected_materialization_identity={"revision": "exact-task", "source_fingerprint": "automation:trusted-content-hash"},
        implementation_paths=[companion])
    assert receipt["ok"] is (defect == "none")
    if defect != "none":
        assert receipt["report"]["failure"] in {"candidate_changed_during_browser_observation", "browser_materialization_identity_mismatch"}


@pytest.mark.parametrize("missing_layout", ["", "wide", "compact"])
def test_green_generic_browser_checks_cannot_replace_required_form_evidence(tmp_path, monkeypatch, missing_layout):
    source = tmp_path / "scenario"
    source.mkdir()
    (source / "webui.json").write_text('{"schema":"adaos.webui.v1","ui":{}}', encoding="utf-8")
    monkeypatch.setattr("adaos.services.builder.browser_feedback.current_env_type", lambda: "dev")
    monkeypatch.setattr("adaos.services.builder.browser_feedback.resolve_control_token", lambda **kw: "fixture")
    contract = {"contract_id": "form-contract:fixture", "digest": "sha256:fixture", "forms": [
        {"ref": "modal:folder/widget:name", "browser": {"command_id": "create"}},
        {"ref": "modal:rename/widget:name", "browser": None},
    ]}
    checks = [{"ref": "modal:folder/widget:name"}]
    materialization = {"revision": "exact-task", "source_fingerprint": "trusted"}

    def runner(*args, **kwargs):
        env = kwargs["env"]
        assert json.loads(env["ADAOS_E2E_FORM_CONTRACT"]) == {"contract_id": contract["contract_id"], "checks": checks}
        samples = []
        for layout in ("wide", "compact"):
            sample = {"layout": layout, "authoritative_data_settled": True, "observed_materialization": materialization}
            if layout != missing_layout:
                sample.update(form_contract_id=contract["contract_id"], form_contract_checks=[{
                    **checks[0], "status": "passed", "boundary": "controlled_skill_response",
                }])
            samples.append(sample)
        (Path(env["ADAOS_E2E_OUTPUT"]) / "report.json").write_text(
            json.dumps({"passed": True, "samples": samples}), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    service = BuilderBrowserFeedbackService(state_dir=tmp_path / "state", repo_root=Path(__file__).resolve().parents[1],
                                            command_runner=runner)
    receipt = service.evaluate(scenario_id="fixture", webspace_id="preview", subnet_id="demo", task_id="exact-task",
                               source_path=source, require_materialization_identity=True,
                               expected_materialization_identity=materialization, form_contract=contract, form_checks=checks)
    assert receipt["ok"] is (not missing_layout)
    assert receipt["form_contract"]["static_only_refs"] == ["modal:rename/widget:name"]
    if missing_layout:
        assert receipt["report"]["failure"] == "required_form_journey_unverified"


@pytest.mark.parametrize('timed_out', [False, True])
def test_missing_browser_report_does_not_claim_observed_materialization_mismatch(tmp_path, monkeypatch, timed_out):
    import subprocess
    source=tmp_path/'scenario';source.mkdir()
    (source/'webui.json').write_text('{"schema":"adaos.webui.v1","ui":{}}',encoding='utf-8')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.current_env_type',lambda:'dev')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.resolve_control_token',lambda **kw:'fixture')
    def runner(*args,**kwargs):
        if timed_out: raise subprocess.TimeoutExpired('fixture-browser',1,output='partial observation')
        return SimpleNamespace(returncode=1,stdout='',stderr='runner failed')
    service=BuilderBrowserFeedbackService(state_dir=tmp_path/'state',repo_root=Path(__file__).resolve().parents[1],command_runner=runner)
    receipt=service.evaluate(scenario_id='fixture',webspace_id='preview',subnet_id='fixture',task_id='exact-task',source_path=source,
        runtime_url='http://127.0.0.1:8777',require_materialization_identity=True,
        expected_materialization_identity={'revision':'exact-task','source_fingerprint':'trusted'})
    assert not receipt['ok']
    assert receipt['report']['failure']==('browser_feedback_timeout' if timed_out else 'browser_feedback_report_missing')
    assert receipt['behavioral_traceability']['qualification']=='incomplete'


def test_partial_browser_infrastructure_failure_does_not_claim_foreign_materialization(tmp_path, monkeypatch):
    source = tmp_path / 'scenario'; source.mkdir()
    (source / 'webui.json').write_text('{"schema":"adaos.webui.v1","ui":{}}', encoding='utf-8')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.current_env_type', lambda: 'dev')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.resolve_control_token', lambda **kw: 'fixture')
    expected = {'revision': 'exact-task', 'source_fingerprint': 'trusted'}
    def runner(*args, **kwargs):
        output = Path(kwargs['env']['ADAOS_E2E_OUTPUT'])
        (output / 'report.json').write_text(json.dumps({'passed': False, 'samples': [
            {'layout': 'wide', 'authoritative_data_settled': True,
             'observed_materialization': expected, 'hard_failures': []},
            {'layout': 'compact', 'authoritative_data_settled': False,
             'hard_failures': ['WebSocket handshake failed']},
        ]}), encoding='utf-8')
        return SimpleNamespace(returncode=1, stdout='', stderr='')
    receipt = BuilderBrowserFeedbackService(
        state_dir=tmp_path / 'state', repo_root=Path(__file__).resolve().parents[1],
        command_runner=runner,
    ).evaluate(
        scenario_id='fixture', webspace_id='preview', subnet_id='fixture', task_id='exact-task',
        source_path=source, runtime_url='http://127.0.0.1:8777',
        require_materialization_identity=True, expected_materialization_identity=expected,
    )
    assert receipt['ok'] is False
    assert receipt['report'].get('failure') != 'browser_materialization_identity_mismatch'


def test_browser_runner_dismisses_system_overlays_before_candidate_checks() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (
        root / "e2e/stand/browser/builder-candidate-feedback.mjs"
    ).read_text(encoding="utf-8")

    helper = script.index("async function dismissSystemOverlays")
    invocation = script.index("await dismissSystemOverlays(page, sample)")
    early_invocation = script.index("await dismissSystemOverlays(page, sample, { waitMs:")
    materialization_gate = script.index("sync?.materializationReady")
    initial_gate = script.index("authoritative:initial")
    selection_start = script.index(":selection:${candidate.index + 1}:start")
    selection_dismissal = script.index(
        "await dismissSystemOverlays(page, sample)", selection_start
    )
    selection_click = script.index(
        "await item.click({ timeout: interactionTimeoutMs })", selection_start
    )
    detail_close = script.index("if (await close.count()) {", selection_start)
    detail_close_dismissal = script.index(
        "await dismissSystemOverlays(page, sample)", detail_close
    )
    detail_close_click = script.index(
        "await close.click({ timeout: interactionTimeoutMs })", detail_close
    )

    assert helper < invocation < initial_gate
    assert helper < early_invocation < materialization_gate
    assert selection_start < selection_dismissal < selection_click
    assert detail_close < detail_close_dismissal < detail_close_click
    assert "kind: 'primary-selection-retry'" in script
    assert "kind: 'detail-modal-close-retry'" in script
    assert ".component-updates-panel__tools button" in script
    assert "system-overlay-dismissed" in script


@pytest.mark.parametrize('mutate_verifier',[False,True,'performance_contract'])
def test_verifier_change_cannot_accept_or_request_application_rewrite(tmp_path,monkeypatch,mutate_verifier):
    source=tmp_path/'candidate';source.mkdir()
    (source/'webui.json').write_text('{"schema":"adaos.webui.v1","ui":{}}',encoding='utf-8')
    script=tmp_path/'observer'/'builder-candidate-feedback.mjs';script.parent.mkdir()
    script.write_text('// original observer',encoding='utf-8')
    for name in ('controlled-faults.mjs','diagnostic-redaction.mjs','browser-performance.mjs','browser-data-readiness.mjs','form-contract-probe.mjs'):
        (script.parent/name).write_text('// original contract',encoding='utf-8')
    monkeypatch.setattr(BuilderBrowserFeedbackService,'script_path',property(lambda self:script))
    monkeypatch.setattr('adaos.services.builder.browser_feedback.current_env_type',lambda:'dev')
    monkeypatch.setattr('adaos.services.builder.browser_feedback.resolve_control_token',lambda **kw:'fixture')
    def runner(*args,**kwargs):
        output=Path(kwargs['env']['ADAOS_E2E_OUTPUT'])
        (output/'report.json').write_text(json.dumps({'passed':True,'samples':[
            {'layout':layout,'authoritative_data_settled':True,'hard_failures':[]}
            for layout in ('wide','compact')]}),encoding='utf-8')
        if mutate_verifier is True:script.write_text('// different observer',encoding='utf-8')
        elif mutate_verifier == 'performance_contract':
            (script.parent/'browser-performance.mjs').write_text('// different budget',encoding='utf-8')
        return SimpleNamespace(returncode=0,stdout='',stderr='')
    service=BuilderBrowserFeedbackService(state_dir=tmp_path/'state',repo_root=Path(__file__).resolve().parents[1],command_runner=runner)
    receipt=service.evaluate(scenario_id='fixture',webspace_id='fixture',subnet_id='fixture',
        task_id='exact-task',source_path=source,runtime_url='http://127.0.0.1:8777')
    assert receipt['ok'] is (not mutate_verifier)
    assert receipt['source']['unchanged_during_observation'] is True
    assert receipt['verifier']['unchanged_during_observation'] is (not mutate_verifier)
    if mutate_verifier:
        assert receipt['failure_class']=='verifier_failure'
        assert receipt['report']['failure']=='browser_verifier_changed_during_observation'


def test_browser_runner_pins_the_authoritative_runtime_origin() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (
        root / "e2e/stand/browser/builder-candidate-feedback.mjs"
    ).read_text(encoding="utf-8")

    assert "const authoritativeRuntimeOrigin = new URL(hub).origin" in script
    assert "adaos_hub_base: hub" in script
    assert "window.__ADAOS_FIXED_RUNTIME_BASE__ = hub" in script
    assert "try_local_hub: '1'" in script
    assert "adaos_try_local_hub: '1'" in script
    assert "foreign_api_origins: []" in script
    assert "target.origin !== authoritativeRuntimeOrigin" in script
    assert "Unexpected API authority" in script


def test_browser_runner_only_admits_platform_lifecycle_routes() -> None:
    root = Path(__file__).resolve().parents[1]
    script = (
        root / "e2e/stand/browser/builder-candidate-feedback.mjs"
    ).read_text(encoding="utf-8")

    assert "ADAOS_E2E_PLATFORM_API_ORIGINS" in script
    assert "isAdmittedPlatformControlRequest(target)" in script
    assert "/v1\\/browser\\/hubs\\/[^/]+\\/lifecycle(?:\\/watch)?" in script
    assert "platform_control_requests" in script


def test_browser_runner_waits_for_the_first_authoritative_stream_value() -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "e2e"
        / "stand"
        / "browser"
        / "builder-candidate-feedback.mjs"
    ).read_text(encoding="utf-8")

    assert "'resourceQuery', 'stream'" in script
    assert "item.has_value !== 'true'" in script
    assert "missingRequiredData(requiredInitialDataWidgets, states, [...runtimeDataKinds])" in script


def test_browser_feedback_scopes_primary_selection_and_layout_diagnostics() -> None:
    script = (
        Path(__file__).resolve().parents[1]
        / "e2e"
        / "stand"
        / "browser"
        / "builder-candidate-feedback.mjs"
    ).read_text(encoding="utf-8")

    assert 'ada-layout-region[data-region-role="collection"]' in script
    assert "region.closest('.desktop-grid') === grid" in script
    assert "const diagnosticRoot = activeModal || document" in script
    assert "boundedToolFailureDiagnostic" in script
    assert "target.pathname === '/api/tools/call'" in script
    assert "request.postData()" in script
    assert "payload?.target ?? payload?.tool" in script
    assert "sensitiveDiagnosticKey" in script
    assert "detail.toolResult?.detail" in script
    assert "response.text()" in script
    assert "Promise.allSettled(responseDiagnosticTasks)" in script
    assert "selectableCandidates.sort" in script
    assert "Primary selection activated without an observable selected state" in script
    assert "Primary selection did not change selection or relationship emphasis state" in script
    assert "opened_detail_modal" in script
    assert "visibleModalCountAfter > visibleModalCountBefore" in script
    assert "Detail modal opened by primary activation did not close after inspection" in script
    assert "related_rows_before" in script
    assert "selectableCandidates.slice(0, 3)" in script
    assert "after.relatedRows > 0" in script
    assert 'is-open[data-region-role="detail"]' in script
    assert "recordEditorCommands.has(step.command)" in script
    assert "ensureRecordEditorRow" in script
    assert "cleanupDisposableRecord" in script
    assert "disposable-record-create" in script
    assert "disposable-record-cleanup" in script
    assert "did not hydrate an editable record" in script
    assert "populated_control_count" in script
    assert "did not close after inspection" in script
    table_renderer = (
        Path(__file__).resolve().parents[1]
        / "src"
        / "adaos"
        / "integrations"
        / "adaos-client"
        / "src"
        / "app"
        / "renderer"
        / "widgets"
        / "table.widget.component.ts"
    ).read_text(encoding="utf-8")
    assert table_renderer.count('[attr.data-command-id]="b.id"') == 2
    assert '[attr.data-command-id]="action.id"' in table_renderer


def test_browser_feedback_binds_runtime_source_and_evidence(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    (scenario / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "title": "Проверка"}, ensure_ascii=False),
        encoding="utf-8",
    )
    (scenario / "semantic.webui.json").write_text(
        json.dumps(
            {
                "commands": [
                    {
                        "id": "create-item",
                        "kind": "create",
                        "view_ref": "item-editor",
                        "exposure": {"placement": "collection_header"},
                    },
                    {
                        "id": "open-item-editor",
                        "kind": "update",
                        "view_ref": "item-editor",
                        "exposure": {"placement": "row_action"},
                    },
                    {
                        "id": "save-item",
                        "kind": "update",
                        "view_ref": "item-editor",
                        "exposure": {"placement": "editor_primary"},
                    },
                    {
                        "id": "delete-item",
                        "kind": "delete",
                        "view_ref": "item-editor",
                        "exposure": {"placement": "editor_danger"},
                    },
                ],
                "views": [
                    {
                        "id": "items",
                        "role": "collection",
                        "resource_ref": "items",
                    },
                    {
                        "id": "item-editor",
                        "role": "editor",
                        "resource_ref": "items",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    def runner(*args, **kwargs):
        assert kwargs["env"]["ADAOS_E2E_SPACE_KIND"] == "workspace"
        assert kwargs["env"]["ADAOS_E2E_COMMAND_SEQUENCE"] == "open-item-editor"
        assert kwargs["env"]["ADAOS_E2E_RECORD_EDITOR_COMMANDS"] == "open-item-editor"
        assert json.loads(kwargs["env"]["ADAOS_E2E_RECORD_EDITOR_WORKFLOWS"]) == [
            {
                "open_command": "open-item-editor",
                "create_command": "create-item",
                "delete_command": "delete-item",
                "collection_view_ref": "items",
            }
        ]
        output = Path(kwargs["env"]["ADAOS_E2E_OUTPUT"])
        (output / "wide.png").write_bytes(b"wide")
        (output / "compact.png").write_bytes(b"compact")
        report = {
            "schema": "adaos.builder.browser_feedback.v1",
            "passed": True,
            "samples": [
                {
                    "layout": "wide",
                    "authoritative_data_settled": True,
                    "hard_failures": [],
                    "warnings": [],
                    "diagnostics": {"visible_widget_ids": ["main"]},
                },
                {
                    "layout": "compact",
                    "authoritative_data_settled": True,
                    "hard_failures": [],
                    "warnings": [],
                    "diagnostics": {"visible_widget_ids": ["main"]},
                },
            ],
        }
        (output / "report.json").write_text(
            json.dumps(report, ensure_ascii=False),
            encoding="utf-8",
        )
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    service = BuilderBrowserFeedbackService(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        command_runner=runner,
    )
    monkeypatch.setattr(
        "adaos.services.builder.browser_feedback.resolve_control_base_url",
        lambda **kwargs: "http://127.0.0.1:8777",
    )
    monkeypatch.setattr(
        "adaos.services.builder.browser_feedback.resolve_control_token",
        lambda **kwargs: "local-token",
    )

    receipt = service.evaluate(
        scenario_id="reading_list",
        webspace_id="desktop-dev",
        subnet_id="sn_test",
        task_id="task.1",
        source_path=scenario,
        context_packet_digest="sha256:" + "1" * 64,
        space_kind="workspace",
    )

    assert receipt["ok"] is True
    assert receipt["status"] == "passed"
    assert receipt["space_kind"] == "workspace"
    assert receipt["source"]["digest"].startswith("sha256:")
    assert receipt["report_digest"].startswith("sha256:")
    assert receipt["runtime_contract"]["webui_abi_digest"].startswith("sha256:")
    assert {item["name"] for item in receipt["evidence"]} >= {
        "wide.png",
        "compact.png",
        "report.json",
    }
    assert json.loads(Path(receipt["receipt_path"]).read_text(encoding="utf-8"))[
        "source"
    ]["digest"] == receipt["source"]["digest"]


def test_record_editor_workflow_requires_matching_safe_crud_commands(
    tmp_path: Path,
) -> None:
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    (scenario / "semantic.webui.json").write_text(
        json.dumps(
            {
                "views": [
                    {"id": "records", "role": "collection", "resource_ref": "record"},
                    {"id": "record-editor", "role": "editor", "resource_ref": "record"},
                ],
                "commands": [
                    {
                        "id": "create-record",
                        "kind": "create",
                        "view_ref": "record-editor",
                        "exposure": {"placement": "collection_header"},
                    },
                    {
                        "id": "open-record",
                        "kind": "update",
                        "view_ref": "record-editor",
                        "exposure": {"placement": "row_action"},
                    },
                    {
                        "id": "save-record",
                        "kind": "update",
                        "view_ref": "record-editor",
                        "exposure": {"placement": "editor_primary"},
                    },
                    {
                        "id": "delete-record",
                        "kind": "delete",
                        "view_ref": "record-editor",
                        "exposure": {"placement": "editor_danger"},
                    },
                    {
                        "id": "open-read-only",
                        "kind": "update",
                        "view_ref": "read-only",
                        "exposure": {"placement": "row_action"},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    assert _record_editor_workflows(scenario) == [
        {
            "open_command": "open-record",
            "create_command": "create-record",
            "delete_command": "delete-record",
            "collection_view_ref": "records",
        }
    ]


def test_browser_feedback_rejects_success_without_authoritative_data(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    (scenario / "webui.json").write_text(
        json.dumps({"schema": "adaos.webui.v1", "title": "Preview"}),
        encoding="utf-8",
    )

    def runner(*args, **kwargs):
        output = Path(kwargs["env"]["ADAOS_E2E_OUTPUT"])
        report = {
            "schema": "adaos.builder.browser_feedback.v1",
            "passed": True,
            "samples": [
                {"layout": "wide", "hard_failures": [], "warnings": []},
                {"layout": "compact", "hard_failures": [], "warnings": []},
            ],
        }
        (output / "report.json").write_text(json.dumps(report), encoding="utf-8")
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    service = BuilderBrowserFeedbackService(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        command_runner=runner,
    )
    monkeypatch.setattr(
        "adaos.services.builder.browser_feedback.resolve_control_base_url",
        lambda **kwargs: "http://127.0.0.1:8777",
    )
    monkeypatch.setattr(
        "adaos.services.builder.browser_feedback.resolve_control_token",
        lambda **kwargs: "local-token",
    )

    receipt = service.evaluate(
        scenario_id="reading_list",
        webspace_id="desktop-dev",
        subnet_id="sn_test",
        task_id="task.1",
        source_path=scenario,
        context_packet_digest="sha256:" + "1" * 64,
    )

    assert receipt["ok"] is False
    assert receipt["status"] == "failed"
    assert receipt["report"]["failure"] == "authoritative_data_not_settled"


def test_browser_feedback_rejects_unknown_space_kind(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    scenario = tmp_path / "scenario"
    scenario.mkdir()
    (scenario / "webui.json").write_text("{}", encoding="utf-8")
    service = BuilderBrowserFeedbackService(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
    )

    try:
        service.evaluate(
            scenario_id="reading_list",
            webspace_id="desktop",
            subnet_id="sn_test",
            task_id="task.1",
            source_path=scenario,
            space_kind="trial",
        )
    except ValueError as exc:
        assert str(exc) == "browser feedback space_kind must be development or workspace"
    else:
        raise AssertionError("invalid space_kind must be rejected")


def test_browser_feedback_projection_is_bounded_and_human_readable() -> None:
    receipt = {
        "schema": "adaos.builder.browser_feedback_receipt.v1",
        "status": "failed",
        "attempt": 1,
        "scenario_id": "inspection",
        "report": {
            "samples": [
                {
                    "layout": "compact",
                    "hard_failures": ["Русский текст не помещается"],
                    "warnings": ["missing label"],
                    "request_failures": [
                        {
                            "method": "POST",
                            "status": 500,
                            "url": "http://127.0.0.1:8777/api/tools/call",
                            "diagnostic": {
                                "tool": "mail.messages.list",
                                "error": "provider_failed",
                                "message": "upstream rejected request",
                                "arguments": {
                                    "mailbox": "inbox",
                                    "client_secret": "must-not-reach-model",
                                },
                                "context": {"widgetId": "messages"},
                            },
                        }
                    ],
                    "diagnostics": {
                        "document_width": 480,
                        "viewport_width": 390,
                        "visible_widget_ids": [f"widget-{index}" for index in range(300)],
                    },
                }
            ]
        },
        "evidence": [
            {"name": "compact.png", "path": "C:/evidence/compact.png", "sha256": "sha256:x"}
        ],
    }

    projection = _browser_feedback_prompt_projection(receipt)

    assert projection is not None
    assert projection["samples"][0]["hard_failures"] == [
        "Русский текст не помещается"
    ]
    assert len(projection["samples"][0]["diagnostics"]["visible_widget_ids"]) == 160
    failure = projection["samples"][0]["request_failures"][0]
    assert failure["diagnostic"]["tool"] == "mail.messages.list"
    assert failure["diagnostic"]["arguments"] == {
        "mailbox": "inbox",
        "client_secret": "[redacted]",
    }
    assert "must-not-reach-model" not in str(projection)
    assert browser_feedback_failures(receipt) == [
        "compact: Русский текст не помещается"
    ]


def test_browser_feedback_is_skipped_outside_dev(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "prod")
    service = BuilderBrowserFeedbackService(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
    )

    receipt = service.evaluate(
        scenario_id="app",
        webspace_id="desktop-dev",
        subnet_id="sn_test",
        task_id="task.1",
        source_path=tmp_path / "missing",
    )

    assert receipt == {
        "schema": "adaos.builder.browser_feedback_receipt.v1",
        "ok": True,
        "status": "skipped",
        "reason": "browser_feedback_is_dev_only",
        "env_type": "prod",
    }


def test_required_form_journeys_cannot_be_skipped(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("ENV_TYPE", "dev")
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_FEEDBACK", "0")
    service = BuilderBrowserFeedbackService(state_dir=tmp_path / "state", repo_root=Path(__file__).resolve().parents[1])
    receipt = service.evaluate(scenario_id="app", webspace_id="desktop-dev", subnet_id="sn_test",
        task_id="task.1", source_path=tmp_path / "missing", require_materialization_identity=True,
        form_contract={"forms": [{"ref": "modal:edit/widget:name", "browser": {"command_id": "edit"}}]},
        form_checks=[{"ref": "modal:edit/widget:name"}])
    assert receipt["ok"] is False
    assert receipt["reason"] == "browser_feedback_disabled"


def test_failed_browser_feedback_queues_one_bounded_repair(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setenv("ADAOS_BUILDER_BROWSER_REPAIR_ATTEMPTS", "1")
    service = BuilderAutomationService(
        state_dir=tmp_path / "state",
        repo_root=Path(__file__).resolve().parents[1],
        dev_skills_root=tmp_path / "dev" / "skills",
        dev_scenarios_root=tmp_path / "dev" / "scenarios",
        background=False,
    )
    saved: list[dict] = []
    submitted: list[dict] = []

    class Workflow:
        def transition(self, *args, **kwargs):
            return {"ok": True}

    monkeypatch.setattr(BuilderAutomationService, "_workflow", lambda self: Workflow())
    monkeypatch.setattr(
        BuilderAutomationService,
        "_save_session",
        lambda self, value: saved.append(dict(value)),
    )
    monkeypatch.setattr(
        BuilderAutomationService,
        "submit_turn",
        lambda self, **kwargs: submitted.append(dict(kwargs)) or {"ok": True},
    )
    current = {
        "schema": "adaos.builder.automation_session.v1",
        "session_id": "automation.scenario.reading_list",
        "object_type": "scenario",
        "object_id": "reading_list",
        "iteration": 2,
        "current_task_id": "task.2",
        "change_id": "change.2",
    }
    receipt = {
        "status": "failed",
        "receipt_path": "C:/evidence/receipt.json",
        "receipt_digest": "sha256:" + "2" * 64,
        "report": {
            "samples": [
                {
                    "layout": "compact",
                    "hard_failures": ["Page overflows horizontally"],
                }
            ]
        },
        "evidence": [{"path": "C:/evidence/compact.png"}],
    }

    assert service._queue_browser_feedback_repair(current, {}, receipt) is True
    assert saved[-1]["status"] == "failed"
    assert saved[-1]["browser_feedback_repair_count"] == 1
    assert submitted[-1]["expected_iteration"] == 2
    assert "compact: Page overflows horizontally" in submitted[-1]["text"]
    assert service._queue_browser_feedback_repair(current, {}, receipt) is False


def test_child_journey_diagnosis_and_receipt_survive_generic_evidence_budget():
    from adaos.services.builder.automation import BuilderAutomationService
    path = 'D:/git/inimatic/adaos/e2e/artifacts/journey/receipt.json'
    receipt = {'application_journey': {
        'profile': 'natural-retouch.v2', 'ok': False, 'repairable': True,
        'receipt_path': path, 'receipt_digest': 'sha256:child',
        'failures': [{'layout': 'edited/compact', 'active': 'compare-zoom-pan-difference-download',
                      'failure': 'expect(viewer).toBeVisible', 'dependencies_complete': True,
                      'secret': 'never-project'}],
        'reports': {'edited/compact': {'passed': False, 'active': 'compare-zoom-pan-difference-download',
            'failure_kind': 'candidate_postcondition', 'checks': [{'id': 'approval-progress-reopen-idempotence', 'passed': True}],
            'final_audit': {'private_application_values': 'never-project'}}}},
        'evidence': [{'name': str(i), 'path': 'generic-' + str(i)} for i in range(20)] +
                    [{'name': 'application-journey-receipt.json', 'path': path, 'sha256': 'sha256:child'}]}
    projection = _browser_feedback_prompt_projection(receipt)
    child = projection['application_journey']
    assert child['failures'][0]['active'] == 'compare-zoom-pan-difference-download'
    assert child['failures'][0]['secret'] == '[redacted]'
    assert child['cases'][0]['completed_checks'] == ['approval-progress-reopen-idempotence']
    assert child['receipt_digest'] == 'sha256:child'
    assert 'never-project' not in str(projection)
    assert len(projection['evidence']) == 12
    assert projection['evidence'][0]['path'] == path
    instruction = BuilderAutomationService._browser_feedback_repair_instruction(receipt)
    assert 'compare-zoom-pan-difference-download' in instruction
    assert 'e2e/artifacts/journey/receipt.json' in instruction
    assert 'D:/git' not in instruction
