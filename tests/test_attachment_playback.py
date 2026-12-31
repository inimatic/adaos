from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from types import SimpleNamespace

import pytest

from adaos.apps.api import attachment_playback


@pytest.mark.parametrize(("extension", "media_type"), [
    (".png", "image/png"),
    (".mp3", "audio/mpeg"),
    (".mp4", "video/mp4"),
    (".webm", "video/webm"),
])
def test_range_requires_bound_cookie_and_current_access(tmp_path, extension, media_type):
    media = tmp_path / ("sample" + extension)
    media.write_bytes(bytes(range(128)))
    revoked = False

    def verify_access():
        if revoked:
            raise PermissionError("grant changed")

    app = FastAPI()
    app.include_router(attachment_playback.router, prefix="/api")

    @app.get("/grant")
    def grant(request: Request):
        return attachment_playback.issue_playback(request, media, verify_access)

    with TestClient(app, base_url="http://localhost:8777") as browser:
        assert browser.get("/grant", headers={"Origin": "http://other.example"}).status_code == 403
        receipt = browser.get("/grant", headers={"Origin": "http://localhost:8100"})
        url = receipt.json()["url"]
        cookie = receipt.headers["set-cookie"]
        assert "HttpOnly" in cookie and "SameSite=strict" in cookie and f"Path={url}" in cookie
        assert receipt.headers["cache-control"] == "private, no-store"
        assert TestClient(app).get(url).status_code == 404
        response = browser.get(url, headers={"Range": "bytes=50-59"})
        assert response.status_code == 206 and response.headers["content-range"] == "bytes 50-59/128"
        assert response.headers["content-type"] == media_type
        assert response.content == bytes(range(50, 60))
        assert browser.get(url, headers={"Range": "bytes=128-129"}).status_code == 416
        assert browser.get(url, headers={"Origin": "http://other.example"}).status_code == 404
        revoked = True
        assert browser.get(url).status_code == 404


def test_open_media_handle_is_invalidated_on_file_replacement(tmp_path):
    audio = tmp_path / "sample.wav"
    audio.write_bytes(b"first disk file")
    replacement = tmp_path / "new.wav"
    replacement.write_bytes(b"second disk file")
    app = FastAPI()
    app.include_router(attachment_playback.router, prefix="/api")

    @app.get("/grant")
    def grant(request: Request):
        return attachment_playback.issue_playback(request, audio, lambda: None)

    with TestClient(app, base_url="https://desk.example") as browser:
        receipt = browser.get("/grant")
        path = receipt.json()["url"]
        assert "Secure" in receipt.headers["set-cookie"]
        assert browser.head(path).headers["content-length"] == str(len(b"first disk file"))
        replacement.replace(audio)
        assert browser.get(path).status_code == 404


def test_download_handle_preserves_name_and_uses_attachment_disposition(tmp_path):
    artifact = tmp_path / "blob.bin"
    artifact.write_bytes(b"private document")
    app = FastAPI()
    app.include_router(attachment_playback.router, prefix="/api")

    @app.get("/grant")
    def grant(request: Request):
        return attachment_playback.issue_playback(
            request, artifact, lambda: None, filename="report.md", download=True,
        )

    with TestClient(app, base_url="http://localhost:8777") as browser:
        receipt = browser.get("/grant")
        path = receipt.json()["url"]
        assert TestClient(app).get(path).status_code == 404
        response = browser.get(path)
        assert response.content == b"private document"
        assert response.headers["content-type"] == "application/octet-stream"
        assert response.headers["content-disposition"] == 'attachment; filename="report.md"'


def test_preview_grant_is_scoped_to_its_owner_and_project_skill(tmp_path, monkeypatch):
    from adaos.services import core_update_policy, desktop_access
    from adaos.services.workspaces import relations

    path = tmp_path / "recorder"
    path.mkdir()
    (path / "scenario.yaml").write_text("depends: [media_skill]\n", encoding="utf-8")
    ctx = SimpleNamespace(paths=SimpleNamespace(dev_scenarios_dir=lambda: tmp_path))
    checked = []
    relation = SimpleNamespace(purpose=relations.BUILDER_PROJECT_PREVIEW, source_webspace_id="owner-desk",
                               relation_id="preview-one", generation=2, metadata={"scenario_id": "recorder"})
    workspace = SimpleNamespace(is_dev=True, selection_revision="rev", effective_home_scenario="recorder")
    policy = SimpleNamespace(access=SimpleNamespace(owner="owner"),
                             require=lambda principal, space, **_: checked.append(space),
                             require_attachment=lambda principal, space: checked.append(space),
                             require_attachment_manifest=lambda *args: workspace)
    monkeypatch.setattr(core_update_policy, "current_env_type", lambda: "dev")
    monkeypatch.setattr(desktop_access, "DesktopAccessService", lambda: policy)
    monkeypatch.setattr(relations, "WebspaceRelationshipRegistry", lambda: SimpleNamespace(get_incoming=lambda _: relation))
    principal = SimpleNamespace(actor="owner", session_id=None)
    assert attachment_playback.owned_dev_preview(ctx, principal, "preview-dev", "media_skill") == (
        "preview-one", 2, "recorder", "rev",
    )
    assert checked == ["owner-desk", "owner-desk"]
    with pytest.raises(PermissionError, match="outside the preview"):
        attachment_playback.owned_dev_preview(ctx, principal, "preview-dev", "other_skill")
    with pytest.raises(PermissionError, match="preview owner"):
        attachment_playback.owned_dev_preview(ctx, SimpleNamespace(actor="guest", session_id=None), "preview-dev", "media_skill")
    workspace.effective_home_scenario = "another-project"
    with pytest.raises(PermissionError, match="registered preview scenario"):
        attachment_playback.owned_dev_preview(ctx, principal, "preview-dev", "media_skill")
