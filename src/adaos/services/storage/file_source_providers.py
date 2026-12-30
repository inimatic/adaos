"""The node's supported file-source connectors and their setup contracts."""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class FileSourceProvider:
    id: str
    title: str
    setup: str


CLOUD_PROVIDERS = {
    provider.id: provider
    for provider in (
        FileSourceProvider("drive", "Google Drive", "web_oauth"),
        FileSourceProvider("yandex", "Yandex Disk", "local_oauth"),
        FileSourceProvider("webdav", "WebDAV", "credentials"),
    )
}


def file_source_owner_ref(node_id: str) -> str:
    return f"service:file-sources:{node_id}"


def source_display_name(value: object, *identities: str | None) -> str:
    if not isinstance(value, str):
        return ""
    name = value.strip()[:128]
    if not name or any(isinstance(identity, str) and name.casefold() == identity.casefold() for identity in identities):
        return ""
    try:
        UUID(name)
    except ValueError:
        return name
    return ""
