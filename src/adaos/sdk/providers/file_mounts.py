"""Read the mounted source of the current admitted file capability call."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Annotated, Iterator, Literal, TypedDict

from adaos.domain.invocation import InvocationAdmissionError
from adaos.domain.node_identity import node_identity_token
from adaos.sdk import access
from adaos.sdk.core._ctx import require_ctx
from adaos.sdk.core.contracts import public_contract
from adaos.services.policy.invocation import current_envelope
from adaos.services.storage.file_mounts import (
    FILES_CAPABILITY, MAX_DIRECTORY_PAGE, MAX_READ_BYTES, MAX_RELATIVE_PATH, FileMountError, LocalFileMount,
)


class FileEntry(TypedDict):
    name: str
    relative: str
    kind: Literal["directory", "file"]
    size: int | None
    modified_ns: int


class DirectoryPage(TypedDict):
    items: list[FileEntry]
    next_after: str | None


class FileRange(TypedDict):
    entry: FileEntry
    offset: int
    next_offset: int
    eof: bool
    data_base64: str


_AUTHORITY = {
    "authority": "admitted_logical_partition_read", "capability": FILES_CAPABILITY,
    "webui_action": "callCapability", "webui_target": FILES_CAPABILITY,
    "webui_partition_parameter": "params.partition_id",
    "webui_resource_parameter": "params.arguments.resource_ref",
}
_COMMON_ERRORS = ("file_mount_invocation_required", "file_mount_unavailable", "file_mount_root_changed",
                  "file_mount_path_invalid", "file_mount_link_disallowed", "file_mount_entry_unavailable")


@contextmanager
def _mount(operation_id: str) -> Iterator[LocalFileMount]:
    ctx = require_ctx("sdk.providers.file_mounts")
    envelope = current_envelope()
    if envelope is None or envelope.logical_target is None:
        raise InvocationAdmissionError("not_authorized", "file_mount_invocation_required")
    address = envelope.logical_target.address
    owner = getattr(ctx, "authority_context", None) or ctx
    config = owner.config
    node_id = node_identity_token(config.node_id)
    if (address.partition_id is None or address.capability_ref != FILES_CAPABILITY
            or address.operation_id != operation_id or not node_id
            or envelope.executor_node_ref != f"node:{node_id}"):
        raise InvocationAdmissionError("not_authorized", "file_mount_invocation_required")
    access.require("workspace.read")
    state_dir = Path(ctx.authority_state_dir or owner.paths.state_dir())
    try:
        yield LocalFileMount.load(state_dir, address.partition_id, node_id=node_id, subnet_id=config.subnet_id_value)
    except FileMountError as exc:
        reason = str(exc)
        code = "invalid_input" if reason in {
            "file_mount_path_invalid", "file_mount_page_limit", "file_mount_cursor_invalid", "file_mount_read_range_invalid",
        } else "binding_unavailable"
        raise InvocationAdmissionError(code, reason) from exc


@public_contract(
    capabilities=("workspace.read",), effects=(), errors=(*_COMMON_ERRORS, "file_mount_directory_scan_limit"),
    boundedness={"maximum_items": MAX_DIRECTORY_PAGE}, runtime_support={**_AUTHORITY, "operation_id": "directory.list"},
    stability="experimental",
)
def list_directory(
    relative: Annotated[str, {"maxLength": MAX_RELATIVE_PATH}] = "", *,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_DIRECTORY_PAGE}] = 50,
    after: Annotated[str, {"maxLength": 255}] | None = None,
) -> DirectoryPage:
    """List a page of entries on the admitted mount using its relative path."""
    with _mount("directory.list") as mount:
        return mount.list(relative, limit=limit, after=after)


@public_contract(capabilities=("workspace.read",), effects=(), errors=_COMMON_ERRORS,
                 runtime_support={**_AUTHORITY, "operation_id": "entry.stat"}, stability="experimental")
def stat_entry(relative: Annotated[str, {"maxLength": MAX_RELATIVE_PATH}]) -> FileEntry:
    """Read metadata for one entry on the admitted mount."""
    with _mount("entry.stat") as mount:
        return mount.stat(relative)


@public_contract(
    capabilities=("workspace.read",), effects=(), errors=(*_COMMON_ERRORS, "file_mount_file_changed"),
    boundedness={"maximum_bytes": MAX_READ_BYTES}, runtime_support={**_AUTHORITY, "operation_id": "file.read"},
    stability="experimental",
)
def read_range(
    relative: Annotated[str, {"maxLength": MAX_RELATIVE_PATH}], *,
    offset: Annotated[int, {"minimum": 0, "maximum": 2**63 - 1}] = 0,
    limit: Annotated[int, {"minimum": 1, "maximum": MAX_READ_BYTES}] = MAX_READ_BYTES,
) -> FileRange:
    """Read a bounded range for preview using base64 in the tool result."""
    with _mount("file.read") as mount:
        return mount.read(relative, offset=offset, limit=limit)


__all__ = ["DirectoryPage", "FileEntry", "FileRange", "list_directory", "read_range", "stat_entry"]
