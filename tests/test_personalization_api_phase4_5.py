from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from adaos.apps.api import personalization
from adaos.domain.personalization_access import SubjectRef
from adaos.services.agent_context import get_ctx
from adaos.services import access_links


TOKEN_HEADERS = {"X-AdaOS-Token": "dev-local-token"}


@pytest.fixture(autouse=True)
def _disable_root_invite_registration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ROOT_TOKEN", raising=False)
    monkeypatch.delenv("ADAOS_ROOT_TOKEN", raising=False)
    monkeypatch.delenv("HUB_ROOT_TOKEN", raising=False)
    object.__setattr__(get_ctx().settings, "root_token", "")
    personalization.personalization_runtime._reset_personalization_header_cache_for_tests()


def _client() -> TestClient:
    app = FastAPI()
    app.include_router(personalization.router, prefix="/api")
    return TestClient(app)


def test_header_settings_cache_coalesces_concurrent_reads_and_invalidates(monkeypatch: pytest.MonkeyPatch) -> None:
    runtime = personalization.personalization_runtime
    ctx = get_ctx()
    call_total = 0
    call_lock = threading.Lock()

    class _ProfileService:
        def header_settings(self) -> dict[str, object]:
            nonlocal call_total
            with call_lock:
                call_total += 1
                revision = call_total
            time.sleep(0.05)
            return {"theme": "dark", "revision": revision}

    monkeypatch.setattr(runtime, "current_user_profile_service", lambda _ctx: _ProfileService())
    monkeypatch.setattr(runtime, "_header_cache_ttl_s", lambda: 10.0)

    with ThreadPoolExecutor(max_workers=16) as executor:
        results = list(executor.map(lambda _: runtime.current_user_header_settings(ctx), range(40)))

    assert call_total == 1
    assert {result["revision"] for result in results} == {1}
    snapshot = runtime.personalization_header_cache_snapshot()
    assert snapshot["request_total"] == 40
    assert snapshot["hit_total"] + snapshot["coalesced_total"] == 39
    assert snapshot["coalesced_total"] > 0

    runtime.invalidate_current_user_header_settings(ctx)
    assert runtime.current_user_header_settings(ctx)["revision"] == 2
    assert call_total == 2


def test_header_cache_snapshot_does_not_wait_for_active_computation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime = personalization.personalization_runtime
    ctx = get_ctx()
    started = threading.Event()
    release = threading.Event()

    class _ProfileService:
        @staticmethod
        def header_settings() -> dict[str, object]:
            started.set()
            assert release.wait(timeout=1.0)
            return {"theme": "dark"}

    monkeypatch.setattr(runtime, "current_user_profile_service", lambda _ctx: _ProfileService())

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(runtime.current_user_header_settings, ctx)
        assert started.wait(timeout=1.0)
        before = time.perf_counter()
        snapshot = runtime.personalization_header_cache_snapshot()
        elapsed = time.perf_counter() - before
        release.set()
        assert future.result(timeout=1.0)["theme"] == "dark"

    assert elapsed < 0.02
    assert snapshot["inflight_total"] == 1


def test_header_projects_dev_avatar_attachment_to_authenticated_user_route(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    digest = "ab" * 32
    stored = (
        "/api/tools/web_desktop_runtime_skill/read_profile_avatar/attachments/"
        f"profile-avatars/{digest}/portrait.jpg?webspace_id=desktop-dev&dev=true"
    )
    monkeypatch.setattr(
        personalization.personalization_runtime,
        "current_user_header_settings",
        lambda _ctx: {"display_name": "Dmitry", "avatar_ref": stored},
    )

    response = _client().get(
        "/api/personalization/current-user/header-settings",
        headers=TOKEN_HEADERS,
    )

    assert response.status_code == 200
    assert response.json()["settings"]["avatar_ref"] == (
        f"/api/personalization/current-user/avatar?v={digest}&size=48"
    )
    parsed = personalization._managed_profile_avatar_ref(stored)
    assert parsed == {
        "skill": "web_desktop_runtime_skill",
        "read_tool": "read_profile_avatar",
        "logical_name": "profile-avatars",
        "digest": digest,
        "filename": "portrait.jpg",
        "webspace_id": "desktop-dev",
        "dev": True,
    }


def test_header_does_not_proxy_arbitrary_attachment_as_profile_avatar() -> None:
    value = (
        "/api/tools/secret_skill/read_secret/attachments/private/"
        f"{'cd' * 32}/secret.bin"
    )
    assert personalization._managed_profile_avatar_ref(value) is None
    assert personalization._profile_avatar_chrome_ref(value) == value


def test_profile_avatar_webp_media_type_is_not_os_mimetype_dependent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(personalization.mimetypes, "guess_type", lambda _name: (None, None))

    assert personalization._profile_avatar_media_type("avatar-digest-48.webp") == "image/webp"
    assert personalization._profile_avatar_media_type("portrait.jpg") == "image/jpeg"
    assert personalization._profile_avatar_media_type("avatar.bin") == "application/octet-stream"


def test_phase4_current_user_profile_preferences_and_denied_role_edit() -> None:
    client = _client()

    profile = client.patch(
        "/api/personalization/current-user/profile",
        json={"display_name": "Masha", "language": "ru", "role": "owner"},
        headers=TOKEN_HEADERS,
    )
    assert profile.status_code == 403
    assert profile.json()["detail"]["code"] == "profile_policy_key_denied"

    profile = client.patch(
        "/api/personalization/current-user/profile",
        json={"display_name": "Masha", "language": "ru"},
        headers=TOKEN_HEADERS,
    )
    assert profile.status_code == 200
    assert profile.json()["profile"]["display_name"] == "Masha"

    preferences = client.patch(
        "/api/personalization/current-user/preferences",
        json={"theme": "dark", "ui_density": "compact", "memory_privacy": "local"},
        headers=TOKEN_HEADERS,
    )
    assert preferences.status_code == 200
    assert preferences.json()["preferences"]["theme"] == "dark"
    assert preferences.json()["preferences"]["density"] == "compact"

    settings = client.patch(
        "/api/personalization/current-user/settings",
        json={
            "profile": {"display_name": "Maria", "language": "en"},
            "preferences": {
                "theme": "light",
                "density": "comfortable",
                "text_size": "large",
                "media_audio_input_device_id": "mic-1",
                "media_audio_input_label": "Desk mic",
                "media_audio_output_device_id": "speaker-1",
                "media_audio_output_label": "Speakers",
                "media_audio_output_volume": 0,
                "media_audio_output_muted": False,
            },
        },
        headers=TOKEN_HEADERS,
    )
    assert settings.status_code == 200
    assert settings.json()["settings"]["display_name"] == "Maria"
    assert settings.json()["settings"]["theme"] == "light"
    assert float(settings.json()["settings"]["preferences_revision"]) > 0

    header = client.get("/api/personalization/current-user/header-settings", headers=TOKEN_HEADERS)
    assert header.status_code == 200
    payload = header.json()["settings"]
    assert payload["display_name"] == "Maria"
    assert payload["theme"] == "light"
    assert payload["density"] == "comfortable"
    assert payload["text_size"] == "large"
    assert payload["media_audio_input_device_id"] == "mic-1"
    assert payload["media_audio_output_device_id"] == "speaker-1"
    assert payload["media_audio_output_volume"] == 0
    assert payload["media_audio_output_muted"] is False
    assert payload["role_status"] == {"value": "owner", "editable": False}
    assert payload["identity_source"] == "owner_settings_fallback"

    decision = client.get(
        "/api/personalization/policy/explain?action=profile.write.self",
        headers=TOKEN_HEADERS,
    )
    assert decision.status_code == 200
    assert decision.json()["decision"]["decision"] == "allow"


def test_phase4_personalization_options_and_current_device_status() -> None:
    client = _client()
    access_links.upsert_link("browser", "device-phase45", {"display_name": "Masha phone"})

    options = client.get("/api/personalization/options", headers=TOKEN_HEADERS)
    assert options.status_code == 200
    payload = options.json()["options"]
    assert [item["value"] for item in payload["languages"]] == ["en", "ru"]
    assert [item["value"] for item in payload["locales"]] == ["en-US", "ru-RU"]
    assert any(item["value"] == "UTC" for item in payload["timezones"])
    assert any(item["kind"] == "workspace" for item in payload["scopes"])

    header = client.get(
        "/api/personalization/current-user/header-settings",
        headers={**TOKEN_HEADERS, "X-AdaOS-Device-Id": "device-phase45"},
    )
    assert header.status_code == 200
    settings = header.json()["settings"]
    assert settings["device_status"]["id"] == "device-phase45"
    assert settings["device_status"]["label"] == "Masha phone | device-phase45"
    assert settings["device_trust_status"] == "Masha phone | device-phase45"


def test_phase5_guest_invite_preview_claim_and_revoke_cuts_browser_admission(monkeypatch: pytest.MonkeyPatch) -> None:
    object.__setattr__(get_ctx().settings, "app_base", "https://dev2027.inimatic.com")
    object.__setattr__(get_ctx().settings, "root_token", "root-token")

    class _FakeRootResponse:
        def __enter__(self) -> "_FakeRootResponse":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def read(self) -> bytes:
            return (
                b'{"ok":true,"claim_url":"https://inimatic.com/?intent=connect.register&zone=ru&subnet_id=sn_test&user_code=DF0B-2729",'
                b'"invite":{"claim_url":"https://inimatic.com/?intent=connect.register&zone=ru&subnet_id=sn_test&user_code=DF0B-2729"}}'
            )

    monkeypatch.setattr(personalization, "urlopen", lambda *args, **kwargs: _FakeRootResponse())
    client = _client()

    created = client.post(
        "/api/personalization/invites/guest",
        json={"scope": {"kind": "workspace", "id": "family"}, "expires_in_minutes": 10, "max_sessions": 2},
        headers=TOKEN_HEADERS,
    )
    assert created.status_code == 200
    invite = created.json()["invite"]
    invite_id = invite["invite_id"]
    assert invite["kind"] == "guest_join_link"
    assert invite["claim_url"] == (
        "https://dev2027.inimatic.com/?intent=connect.register&zone=ru&subnet_id=sn_test&user_code=DF0B-2729"
    )
    assert "adaos_invite=" not in invite["claim_url"]
    assert "target_subnet=" not in invite["claim_url"]
    assert "adaos_hub_base=" not in invite["claim_url"]
    assert "127.0.0.1" not in invite["claim_url"]

    preview = client.get(f"/api/personalization/invites/{invite_id}/preview")
    assert preview.status_code == 200
    assert preview.json()["preview"]["can_accept"] is True

    claim = client.post(
        f"/api/personalization/invites/{invite_id}/claim",
        json={"session_id": "browser-a", "device_id": "dev-browser-a", "device_name": "Guest browser"},
    )
    assert claim.status_code == 200
    assert claim.json()["session_id"] == "browser-a"
    assert claim.json()["device_id"] == "dev-browser-a"
    assert access_links.authorize_link("browser", "dev-browser-a") == (True, None)
    assert access_links.get_link("browser", "dev-browser-a")["admission_session_id"] == "browser-a"

    listed = client.get("/api/personalization/invites", headers=TOKEN_HEADERS)
    assert listed.status_code == 200
    assert any(item["invite_id"] == invite_id for item in listed.json()["invites"])

    revoked = client.post(
        f"/api/personalization/invites/{invite_id}/guest-sessions/revoke",
        json={"reason": "class ended"},
        headers=TOKEN_HEADERS,
    )
    assert revoked.status_code == 200
    assert revoked.json()["invite"]["status"] == "revoked"
    assert access_links.authorize_link("browser", "browser-a") == (False, "denied")
    assert access_links.authorize_link("browser", "dev-browser-a") == (False, "denied")


def test_phase5_guest_invite_keeps_fallback_claim_url_when_root_registration_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    object.__setattr__(get_ctx().settings, "root_token", "root-token")
    monkeypatch.setattr(personalization, "urlopen", lambda *args, **kwargs: (_ for _ in ()).throw(OSError("root down")))
    client = _client()

    created = client.post(
        "/api/personalization/invites/guest",
        json={"scope": {"kind": "workspace", "id": "family"}, "expires_in_minutes": 10},
        headers=TOKEN_HEADERS,
    )

    assert created.status_code == 200
    invite = created.json()["invite"]
    assert invite["claim_url"]
    assert f"adaos_invite={invite['invite_id']}" in invite["claim_url"]
    assert invite["claim_url_error"] == "root_invite_session_unavailable"


def test_phase5_revoked_guest_invite_is_not_reregistered_for_qr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    object.__setattr__(get_ctx().settings, "root_token", "root-token")
    register_calls: list[object] = []

    class _FakeRootResponse:
        def __enter__(self) -> "_FakeRootResponse":
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def read(self) -> bytes:
            return b'{"ok":true,"claim_url":"https://inimatic.com/?intent=connect.register&zone=ru&subnet_id=sn_test&user_code=DF0B-2729"}'

    def _fake_urlopen(*args: object, **kwargs: object) -> _FakeRootResponse:
        register_calls.append(args[0] if args else None)
        return _FakeRootResponse()

    monkeypatch.setattr(personalization, "urlopen", _fake_urlopen)
    client = _client()

    created = client.post(
        "/api/personalization/invites/guest",
        json={"scope": {"kind": "workspace", "id": "family"}, "expires_in_minutes": 10},
        headers=TOKEN_HEADERS,
    )
    assert created.status_code == 200
    invite_id = created.json()["invite"]["invite_id"]
    assert len(register_calls) == 1

    revoked = client.post(
        f"/api/personalization/invites/{invite_id}/revoke",
        json={"reason": "mistake"},
        headers=TOKEN_HEADERS,
    )
    assert revoked.status_code == 200

    listed = client.get("/api/personalization/invites", headers=TOKEN_HEADERS)
    assert listed.status_code == 200
    listed_invite = next(item for item in listed.json()["invites"] if item["invite_id"] == invite_id)
    assert listed_invite["status"] == "revoked"
    assert listed_invite["claim_url"] == ""
    assert len(register_calls) == 2


def test_phase5_targeted_invite_is_public_preview_and_single_use_claim() -> None:
    client = _client()

    created = client.post(
        "/api/personalization/invites/targeted",
        json={
            "profile_hint": "Masha",
            "subject_id": "masha",
            "role": "member",
            "scope": {"kind": "workspace", "id": "family"},
            "expires_in_minutes": 60,
        },
        headers=TOKEN_HEADERS,
    )
    assert created.status_code == 200
    invite_id = created.json()["invite"]["invite_id"]

    preview = client.get(f"/api/personalization/invites/{invite_id}/preview")
    assert preview.status_code == 200
    assert preview.json()["preview"]["profile_hint"] == "Masha"
    assert preview.json()["preview"]["subject_id"] == "masha"

    accepted = client.post(
        f"/api/personalization/invites/{invite_id}/claim",
        json={
            "subject_kind": "user",
            "subject_id": "masha",
            "display_name": "Masha",
            "session_id": "masha-pc",
            "device_id": "masha-browser",
            "device_name": "Masha tablet",
        },
    )
    assert accepted.status_code == 200
    assert accepted.json()["invite"]["status"] == "accepted"
    assert accepted.json()["device_id"] == "masha-browser"
    assert access_links.get_link("browser", "masha-browser")["device_display_name"] == "Masha tablet"

    profile = personalization.personalization_runtime.current_user_profile_service(get_ctx()).get_profile(
        "masha", actor=SubjectRef("user", "masha")
    )
    assert profile.display_name == "Masha"

    reused = client.post(
        f"/api/personalization/invites/{invite_id}/claim",
        json={"subject_kind": "user", "subject_id": "masha", "session_id": "masha-other"},
    )
    assert reused.status_code == 409
