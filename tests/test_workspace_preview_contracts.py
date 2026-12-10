from __future__ import annotations

import copy
import json
from importlib.resources import files

import pytest
from jsonschema import Draft202012Validator

from adaos.services.ui_capabilities import get_ui_capability, validate_webui_capabilities
from adaos.services.ui_widget_inputs import static_widget_data_findings


def ready():
    return {"schema":"adaos.ui.workspace_preview.v1","status":"ready","source_webspace_id":"desktop","operation_id":"preview-0123456789abcdef",
            "destination":{"schema":"adaos.navigation.destination.v1","intent":"webspace.open","zone":"lo","subnet_id":"sn_review",
                           "webspace_id":"desktop-dev","space_kind":"development","expected_scenario_id":"project",
                           "expected_revision":"002","expected_ui_digest":"sha256:"+"a"*64,"preview_stage":"prototype"}}


def document(source, inputs=None):
    return {"schema":"adaos.webui.v1","ui":{"application":{"desktop":{"pageSchema":{"id":"preview-page","widgets":[
        {"id":"preview","type":"visual.workspacePreview","area":"main","dataSource":source,"inputs":inputs if inputs is not None else {"minHeight":380}}]}}}}}


@pytest.mark.parametrize("fault", ["url", "token", "other_stage", "digest", "other_intent", "missing_revision", "extra_query"])
def test_closed_ready_projection_refuses_other_or_incomplete_destinations(fault):
    row = ready()
    validator = Draft202012Validator(json.loads(files("adaos.abi").joinpath("ui.workspace_preview.v1.schema.json").read_text(encoding="utf-8")))
    assert validator.is_valid(row)
    destination = row["destination"]
    if fault == "url": row["url"] = "https://example.invalid"
    elif fault == "token": destination["public_token"] = "not-an-address"
    elif fault == "other_stage": destination["preview_stage"] = "publication"
    elif fault == "digest": destination["expected_ui_digest"] = "unknown"
    elif fault == "other_intent": destination["intent"] = "node.connect"
    elif fault == "missing_revision": destination.pop("expected_revision")
    elif fault == "extra_query": destination["join_code"] = "unexpected"
    assert not validator.is_valid(row)


def test_preview_widget_has_no_url_input_and_static_data_cannot_claim_ready():
    catalog = get_ui_capability("visual.workspacePreview")
    assert catalog["manifest"]["observation_schema"]["$id"] == "adaos.ui.workspace_preview.v1"
    unavailable = {"schema":"adaos.ui.workspace_preview.v1","status":"not_selected","source_webspace_id":"fixture"}
    assert not static_widget_data_findings(document({"kind":"static","literal":True,"value":unavailable}))
    assert static_widget_data_findings(document({"kind":"static","literal":True,"value":ready()}))[0]["code"] == "ui.component.data_invalid"
    assert not validate_webui_capabilities(document({"kind":"skill","name":"owner.read"}, {"url":"https://example.invalid"}))["ok"]


def test_preview_owner_read_allows_only_the_exact_scoped_desktop_owner(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from types import SimpleNamespace
    from adaos.apps.api import builder
    from adaos.domain.personalization_access import SessionKey, SubjectRef
    from adaos.services.desktop_access import DesktopAccessService, DesktopPrincipal
    from adaos.services.personalization_access import PersonalizationAccessService, PersonalizationAccessStore
    from adaos.services.workspaces import index

    access = PersonalizationAccessService(PersonalizationAccessStore(tmp_path / "preview-access.json"), owner=SubjectRef("user", "owner"))
    policy = DesktopAccessService(access, subnet_id="subnet-test")
    monkeypatch.setattr("adaos.services.desktop_access.DesktopAccessService", lambda: policy)
    monkeypatch.setattr(index, "workspace_exists", lambda space: space in {"desktop", "desktop-dev"})
    def credential(name):
        sid = "session-" + name
        access.put_session(SessionKey(session_id=sid,key_id="fixture-key-"+name,subject=SubjectRef("user",name)))
        token = policy.issue_credential(DesktopPrincipal(SubjectRef("session",sid),sid))["access_token"]
        return {"X-AdaOS-Desktop-Credential":token}
    owner = credential("owner")
    visitor = credential("visitor")
    policy.share(DesktopPrincipal(access.owner), "desktop", SubjectRef("user", "visitor"))
    called = []
    projection = ready()
    def read(source, operation):
        called.append((source,operation))
        return {"schema":"adaos.builder.preview_navigation.v1", "source_webspace_id":source,
                "preview_webspace_id":"desktop-dev", "destination":projection["destination"]}
    app = FastAPI()
    app.include_router(builder.router,prefix="/api/builder")
    app.dependency_overrides[builder._get_workbench_service] = lambda: SimpleNamespace(review_preview_destination=read)
    with TestClient(app) as client:
        path = "/api/builder/workbench/review-preview?source_webspace_id=desktop&operation_id="+projection["operation_id"]
        assert client.get(path,headers=visitor).status_code == 403
        assert called == []
        response=client.get(path,headers=owner)
        assert response.status_code == 200 and response.json()["destination"] == projection["destination"]
        assert called == [("desktop",projection["operation_id"])]
        assert client.get("/api/builder/workbench/binding",headers=owner).status_code == 403
