"""Bounded, read-only Google Drive adapter using Core-owned delegated OAuth.

Credentials never cross the SDK boundary. File IDs are opaque identifiers;
applications cannot supply destinations, HTTP verbs, queries or OAuth scopes.
"""
from __future__ import annotations

import re
import hashlib
import json
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import quote, urlsplit

from adaos.services.artifact_pipeline.storage import atomic_write_json, mutation_lock
from adaos.services.providers.google_gmail import (
    GoogleGmailProvider, GoogleGmailProviderError, _credential_refresh_lock,
    _safe_json, _text, _utc_iso,
)

GOOGLE_DRIVE_PROVIDER_ID = "google.drive"
GOOGLE_DRIVE_SKILL_CAPABILITY = "providers.google.drive"
DRIVE_READONLY_SCOPE = "https://www.googleapis.com/auth/drive.readonly"
DRIVE_API_ORIGIN = "https://www.googleapis.com"
FOLDER_MIME = "application/vnd.google-apps.folder"
_ID = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
_FILE_ACCOUNT = re.compile(r"[a-f0-9]{32}")
_FILE_PURPOSE = "node_file_sources"
_FIELDS = "id,name,mimeType,size,modifiedTime,parents,thumbnailLink,imageMediaMetadata(width,height),capabilities(canDownload)"


class GoogleDriveProvider(GoogleGmailProvider):
    """Reuse Core OAuth admission; expose only the Drive read operations below."""

    provider_id = GOOGLE_DRIVE_PROVIDER_ID
    oauth_scope = DRIVE_READONLY_SCOPE
    api_host = "www.googleapis.com"
    credential_schema = "adaos.provider.google.drive.credential.v1"
    binding_instance_ref = "binding-instance:google-drive-provider"

    def _drive_user(self, access_token: str) -> Mapping[str, Any]:
        response = self._transport_request("GET", DRIVE_API_ORIGIN + "/drive/v3/about",
            params={"fields": "user(emailAddress,permissionId)"}, headers={"Authorization": "Bearer " + access_token},
            timeout=(5.0, 15.0), allow_redirects=False)
        self._check(response)
        value = _safe_json(response, error_code="drive_profile_invalid").get("user")
        if not isinstance(value, Mapping):
            raise GoogleGmailProviderError("drive_profile_invalid")
        return value

    def _fetch_profile_email(self, access_token: str) -> str:
        return _text(self._drive_user(access_token).get("emailAddress"))

    @property
    def _file_account_dir(self) -> Path:
        return Path(self.applications.store.state_dir) / "storage" / "cloud_connections" / "drive"

    @staticmethod
    def _file_login_key(login_id: str) -> str:
        if not _FILE_ACCOUNT.fullmatch(login_id):
            raise GoogleGmailProviderError("drive_file_login_invalid")
        return f"provider:google.drive:file-source-login:{login_id}"

    def begin_file_source_login(self, login_id: str, *, owner_ref: str) -> dict[str, Any]:
        key = self._file_login_key(login_id)
        pending = {"provider_id": self.provider_id, "purpose": _FILE_PURPOSE,
                   "application_id": "adaos_file_sources", "subject_ref": owner_ref,
                   "account_id": login_id, "scopes": [self.oauth_scope], "expires_at": float(self.clock()) + 600}
        self._vault_put_json(key, {"status": "waiting", "owner_ref": owner_ref, "expires_at": pending["expires_at"]})
        try:
            return self._begin_google_authorization(pending, login_id, reuse_granted_scopes=False)
        except Exception:
            self._vault_delete(key)
            raise

    def file_source_login_status(self, login_id: str, *, owner_ref: str) -> dict[str, Any]:
        existing = self._vault_get_json(self._file_login_key(login_id))
        if existing is None or existing.get("owner_ref") != owner_ref:
            raise GoogleGmailProviderError("drive_file_login_unknown")
        if existing["status"] == "waiting" and float(self.clock()) >= existing["expires_at"]:
            return {"status": "failed", "reason": "oauth_attempt_expired"}
        return {key: existing[key] for key in ("status", "connection_id", "label", "reason") if key in existing}

    def cancel_file_source_login(self, login_id: str, *, owner_ref: str) -> None:
        key = self._file_login_key(login_id)
        with _credential_refresh_lock(key):
            if self.file_source_login_status(login_id, owner_ref=owner_ref)["status"] == "waiting":
                self._vault_put_json(key, {"status": "cancelled", "owner_ref": owner_ref})

    def _finish_authorization(self, authorization: Mapping[str, Any], *, code: str, error: str) -> dict[str, Any]:
        pending = authorization.get("correlation") or {}
        if pending.get("purpose") != _FILE_PURPOSE:
            return super()._finish_authorization(authorization, code=code, error=error)
        if pending.get("provider_id") != self.provider_id or pending.get("scopes") != [self.oauth_scope]:
            raise GoogleGmailProviderError("oauth_provider_mismatch")
        login_id, owner_ref = str(pending["account_id"]), str(pending["subject_ref"])
        key = self._file_login_key(login_id)
        with _credential_refresh_lock(key):
            if self.file_source_login_status(login_id, owner_ref=owner_ref)["status"] != "waiting":
                raise GoogleGmailProviderError("drive_file_login_closed")
            try:
                if error:
                    self.ingress.record_outcome(authorization["attempt"], "denied")
                    raise GoogleGmailProviderError("oauth_authorization_denied")
                token = self._exchange_google_code(authorization, code)
                result = self._install_file_account(token, owner_ref=owner_ref)
            except GoogleGmailProviderError as exc:
                self._vault_put_json(key, {"status": "failed", "reason": exc.code, "owner_ref": owner_ref})
                raise
            self._vault_put_json(key, {"status": "connected", "owner_ref": owner_ref, **result})
            self.ingress.record_outcome(authorization["attempt"], "accepted")
            return {"ok": True, "provider_id": self.provider_id, "status": "connected",
                    "email_address": result["label"], **result}

    def _install_file_account(self, token: dict, *, owner_ref: str) -> dict[str, str]:
        scopes = _text(token.get("scope")).split() or [self.oauth_scope]
        if self.oauth_scope not in scopes:
            raise GoogleGmailProviderError("oauth_required_scope_missing")
        user = self._drive_user(str(token["access_token"]))
        label = _text(user.get("emailAddress"))
        identity = _text(user.get("permissionId")) or label.casefold()
        if not label or not identity:
            raise GoogleGmailProviderError("drive_profile_invalid")
        connection_id = hashlib.sha256(f"{owner_ref}\0{identity}".encode()).hexdigest()[:32]
        key = self._account_key(owner_ref, connection_id)
        expires_at = float(self.clock()) + max(1, int(token.get("expires_in") or 3600))
        with _credential_refresh_lock(key):
            previous = self._vault_get_json(key) or {}
            refresh = _text(token.get("refresh_token")) or _text(previous.get("refresh_token"))
            if not refresh:
                raise GoogleGmailProviderError("oauth_refresh_token_missing")
            self._vault_put_json(key, {"schema": self.credential_schema, "provider_id": self.provider_id,
                "subject_ref": owner_ref, "account_id": connection_id, "email_address": label,
                "access_token": token["access_token"], "token_type": "Bearer", "refresh_token": refresh,
                "scopes": scopes, "expires_at": expires_at, "updated_at": float(self.clock())})
            path = self._file_account_dir / f"{connection_id}.account.json"
            with mutation_lock(path.with_suffix(".lock"), timeout_s=10):
                atomic_write_json(path, {"id": connection_id, "label": label, "owner_ref": owner_ref})
        return {"connection_id": connection_id, "label": label}

    def file_source_token(self, connection_id: str, *, owner_ref: str) -> str:
        """The node's read adapter receives only a short-lived access token."""
        if not _FILE_ACCOUNT.fullmatch(connection_id):
            raise GoogleGmailProviderError("drive_file_account_invalid")
        key = self._account_key(owner_ref, connection_id)
        with _credential_refresh_lock(key):
            credential = self._vault_get_json(key)
            if (not credential or credential.get("subject_ref") != owner_ref or credential.get("account_id") != connection_id
                    or credential.get("provider_id") != self.provider_id or self.oauth_scope not in credential.get("scopes", ())):
                raise GoogleGmailProviderError("drive_reconnect_required")
            if float(credential.get("expires_at") or 0) <= float(self.clock()) + 60:
                credential = self._refresh(credential)
                self._vault_put_json(key, credential)
            return json.dumps({"access_token": credential["access_token"], "token_type": "Bearer",
                               "expiry": _utc_iso(float(credential["expires_at"])).replace("+00:00", "Z")})

    @staticmethod
    def _id(value: Any) -> str:
        if not isinstance(value, str) or not _ID.fullmatch(value):
            raise GoogleGmailProviderError("drive_file_id_invalid")
        return value

    @staticmethod
    def _check(response: Any) -> None:
        status = int(getattr(response, "status_code", 0) or 0)
        if not 200 <= status < 300:
            code = {401: "drive_reconnect_required", 403: "drive_permission_denied",
                    404: "drive_file_not_found", 429: "drive_rate_limited"}.get(status, "drive_request_failed")
            raise GoogleGmailProviderError(code, status_code=status, retryable=status == 429 or status >= 500)

    def _json(self, path: str, token: str, params: Mapping[str, Any]) -> dict[str, Any]:
        response = self._transport_request("GET", DRIVE_API_ORIGIN + "/drive/v3/" + path,
            params=dict(params), headers={"Authorization": "Bearer " + token},
            timeout=(5.0, 20.0), allow_redirects=False)
        self._check(response)
        return _safe_json(response, error_code="drive_response_invalid")

    @staticmethod
    def _file(raw: Mapping[str, Any]) -> dict[str, Any]:
        # Do not return temporary signed URLs; thumbnails pass through Core.
        item = {k: raw[k] for k in ("id", "name", "mimeType", "size", "modifiedTime", "parents", "imageMediaMetadata", "capabilities") if k in raw}
        item["is_folder"] = raw.get("mimeType") == FOLDER_MIME
        item["has_thumbnail"] = bool(raw.get("thumbnailLink"))
        return item

    def _bytes(self, url: str, token: str, *, maximum: int, params=None) -> tuple[bytes, str]:
        response = self._transport_request("GET", url, params=params,
            headers={"Authorization": "Bearer " + token}, timeout=(5.0, 60.0),
            stream=True, allow_redirects=False)
        try:
            self._check(response)
            headers = getattr(response, "headers", {})
            if int(headers.get("Content-Length", "0") or "0") > maximum:
                raise GoogleGmailProviderError("drive_file_too_large")
            chunks, size = [], 0
            for chunk in response.iter_content(256 * 1024):
                size += len(chunk)
                if size > maximum: raise GoogleGmailProviderError("drive_file_too_large")
                chunks.append(chunk)
            return b"".join(chunks), str(headers.get("Content-Type", "application/octet-stream")).split(";", 1)[0]
        finally:
            response.close()

    def execute(self, operation: str, *, application_id: str, release_digest: str,
                subject_ref: str, account_id: str = GOOGLE_DRIVE_PROVIDER_ID,
                arguments: Mapping[str, Any] | None = None,
                candidate_permission_profile: Mapping[str, Any] | None = None) -> dict[str, Any]:
        if operation not in {"connection_status", "list_files", "get_file", "read_file", "read_thumbnail"}:
            raise GoogleGmailProviderError("drive_operation_not_supported")
        args = dict(arguments or {})
        allowed = {"connection_status": set(), "list_files": {"parent_id", "page_token", "page_size"},
                   "get_file": {"file_id"}, "read_file": {"file_id"}, "read_thumbnail": {"file_id"}}
        if set(args) - allowed[operation]: raise GoogleGmailProviderError("drive_arguments_invalid")
        credential, _ = self._authorized_credential(application_id=application_id, release_digest=release_digest,
            subject_ref=subject_ref, account_id=account_id, candidate_permission_profile=candidate_permission_profile)
        result = {"ok": True, "provider_id": self.provider_id, "account_id": account_id}
        token = str(credential["access_token"])
        if operation == "connection_status":
            return {**result, "status": "connected", "email_address": credential.get("email_address", ""), "scopes": [self.oauth_scope]}
        if operation == "list_files":
            parent = self._id(args.get("parent_id", "root"))
            page_size = args.get("page_size", 50)
            page_token = args.get("page_token", "")
            if type(page_size) is not int or not 1 <= page_size <= 100 or not isinstance(page_token, str) or len(page_token) > 4096:
                raise GoogleGmailProviderError("drive_page_invalid")
            params = {"q": f"'{parent}' in parents and trashed = false and (mimeType = '{FOLDER_MIME}' or mimeType contains 'image/')",
                "pageSize": page_size, "orderBy": "folder,name", "spaces": "drive",
                "fields": "nextPageToken,incompleteSearch,files(" + _FIELDS + ")"}
            if page_token: params["pageToken"] = page_token
            payload = self._json("files", token, params)
            return {**result, "items": [self._file(f) for f in payload.get("files", [])],
                    "next_page_token": payload.get("nextPageToken", ""), "incomplete_search": bool(payload.get("incompleteSearch"))}
        identity = self._id(args.get("file_id"))
        metadata = self._json("files/" + quote(identity, safe=""), token, {"fields": _FIELDS, "supportsAllDrives": "true"})
        if operation == "get_file": return {**result, "file": self._file(metadata)}
        if not str(metadata.get("mimeType", "")).startswith("image/"):
            raise GoogleGmailProviderError("drive_image_required")
        if operation == "read_thumbnail":
            thumbnail = str(metadata.get("thumbnailLink", ""))
            parsed = urlsplit(thumbnail)
            host = str(parsed.hostname or "").lower()
            if parsed.scheme != "https" or parsed.username or parsed.password or parsed.port not in (None, 443) or not host.endswith(".googleusercontent.com"):
                raise GoogleGmailProviderError("drive_thumbnail_unavailable")
            raw, mime = self._bytes(thumbnail, token, maximum=2 * 1024 * 1024)
        else:
            if metadata.get("capabilities", {}).get("canDownload") is False:
                raise GoogleGmailProviderError("drive_download_denied")
            if int(metadata.get("size", 0)) > 64 * 1024 * 1024: raise GoogleGmailProviderError("drive_file_too_large")
            raw, mime = self._bytes(DRIVE_API_ORIGIN + "/drive/v3/files/" + quote(identity, safe=""), token,
                maximum=64 * 1024 * 1024, params={"alt": "media", "supportsAllDrives": "true"})
        if not mime.startswith("image/"): raise GoogleGmailProviderError("drive_image_response_required")
        return {**result, "file": self._file(metadata), "data": raw, "media_type": mime}


__all__ = ["GoogleDriveProvider", "GOOGLE_DRIVE_PROVIDER_ID", "GOOGLE_DRIVE_SKILL_CAPABILITY", "DRIVE_READONLY_SCOPE"]
