from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from adaos.apps.api import attachment_playback


def test_range_requires_bound_cookie_and_current_access(tmp_path):
    audio = tmp_path / "sample.mp3"
    audio.write_bytes(bytes(range(128)))
    revoked = False

    def verify_access():
        if revoked:
            raise PermissionError("grant changed")

    app = FastAPI()
    app.include_router(attachment_playback.router, prefix="/api")

    @app.get("/grant")
    def grant(request: Request):
        return attachment_playback.issue_playback(request, audio, verify_access)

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
        assert response.headers["content-type"] == "audio/mpeg"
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
