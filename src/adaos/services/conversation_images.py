"""Transport-neutral, conversation-scoped input images."""
from __future__ import annotations

import base64
import hashlib
import time
from io import BytesIO
from typing import Any

from adaos.sdk.llm.media import image_input
from adaos.services import conversation_store

MAX_IMAGES = 3
MAX_SOURCE_BYTES = 5 * 1024 * 1024
MAX_MODEL_BYTES = (256 * 1024 - 32) * 3 // 4
RETENTION_SECONDS = 7 * 86400
STORAGE_CAPACITY = 256 * 1024 * 1024
_FORMATS = {"image/png": "PNG", "image/jpeg": "JPEG", "image/webp": "WEBP"}


def _model_png(data: bytes, media_type: str) -> bytes:
    from PIL import Image, ImageOps

    image_format = _FORMATS.get(media_type)
    if not image_format or not data or len(data) > MAX_SOURCE_BYTES:
        raise ValueError("Unsupported conversation image")
    with Image.open(BytesIO(data), formats=[image_format]) as image:
        if image.width * image.height > 24_000_000:
            raise ValueError("Conversation image has too many pixels")
        # Flatten to fresh pixels so EXIF, comments, and provider metadata never
        # become part of the retained image or the downstream model request.
        pixels = ImageOps.exif_transpose(image).convert("RGB")
    pixels.thumbnail((2048, 2048), Image.Resampling.LANCZOS)
    output = BytesIO()
    pixels.save(output, "PNG")
    if output.tell() <= MAX_MODEL_BYTES:
        return output.getvalue()
    for edge in (2048, 1600, 1200, 900, 600, 400):
        pixels.thumbnail((edge, edge), Image.Resampling.LANCZOS)
        output = BytesIO()
        pixels.quantize(colors=256).save(output, "PNG", optimize=True)
        if output.tell() <= MAX_MODEL_BYTES:
            return output.getvalue()
    raise ValueError("Conversation image exceeds the model input allowance")


def image_ref(ingress_key: str, index: int) -> str:
    return "conversation-image:" + hashlib.sha256(f"{ingress_key}\0{index}".encode()).hexdigest()


def retain_image(ingress_key: str, index: int, data: bytes | None, media_type: str) -> dict[str, Any]:
    """Make an internal receipt. A failure is an explicit part of the turn."""
    from PIL import Image

    ref = image_ref(ingress_key, index)
    attachment = {"kind": "conversation_image", "index": index, "ref": ref, "status": "unavailable",
                  "name": f"Image {index + 1}.png", "media_type": "image/png"}
    if data is not None:
        try:
            png = _model_png(data, media_type)
        except (OSError, ValueError, Image.DecompressionBombError):
            return attachment
        if conversation_store.store_input_image(ref, png, now=time.time(), retention=RETENTION_SECONDS,
                                                capacity=STORAGE_CAPACITY):
            attachment.update(status="ready", size_bytes=len(png))
    return attachment


def ingress_attachments(values: Any, ingress_key: str) -> list[dict[str, Any]]:
    """Validate receipts at the trusted chat adapter boundary."""
    if not isinstance(values, list) or not ingress_key:
        return []
    result = []
    for value in values[:MAX_IMAGES]:
        if not isinstance(value, dict):
            continue
        index, status = value.get("index"), value.get("status")
        if (value.get("kind") != "conversation_image" or type(index) is not int or not 0 <= index < 32
                or status not in ("ready", "unavailable")
                or value.get("ref") != image_ref(ingress_key, index)):
            continue
        record = {"kind": "conversation_image", "index": index, "ref": value["ref"], "status": status,
                  "name": f"Image {index + 1}.png", "media_type": "image/png"}
        size = value.get("size_bytes")
        if type(size) is int and 0 < size <= MAX_MODEL_BYTES:
            record["size_bytes"] = size
        result.append(record)
    return result


def with_turn_images(messages, *, source_id: str | None = None):
    """Project the admitted turn into Responses input without exposing bytes in chat context packets."""
    from adaos.sdk.io.context import get_current_meta
    from adaos.services.dialog_runtime import transport_focus_scope
    from adaos.services.policy.invocation import current_invocation, dialog_source_message_id

    invocation = current_invocation() or {}
    workspace, actor = invocation.get("webspace_id"), invocation.get("conversation_actor_id", "")
    meta = get_current_meta()
    current_source = dialog_source_message_id(workspace)
    if (not current_source or not meta.get("conversation_id") or not meta.get("_router_tool_scheduled_at")
            or meta.get("source_message_id") != current_source or source_id not in (None, current_source)):
        return messages

    rows = list(messages)
    user_index = next((index for index in range(len(rows) - 1, -1, -1) if rows[index].get("role") == "user"), None)
    if user_index is None or not isinstance(rows[user_index].get("content"), str):
        return rows
    text = rows[user_index]["content"]
    if hashlib.sha256(text.encode()).hexdigest() != meta.get("_dialog_input_digest"):
        return rows

    focus = invocation.get("conversation_focus_ref")
    principals: dict[tuple, str | None] = {}

    def author_matches(source_meta):
        transport = source_meta.get("io_type")
        if actor.startswith("transport:"):
            if not focus or actor != f"transport:{transport}:{source_meta.get('user_id')}":
                return False
            try:
                # Keep the user's private image on the exact messenger binding.
                return (transport_focus_scope(workspace, source_meta) == focus
                        and source_meta.get("binding_id") == meta.get("binding_id"))
            except ValueError:
                return False
        if actor.startswith("user:"):
            if transport not in {"max", "telegram"}:
                return source_meta.get("verified_user_ref") == actor
            from adaos.services.notifications.endpoints import EndpointService

            key = tuple(source_meta.get(name) for name in ("io_type", "hub_id", "bot_id", "chat_id", "user_id", "binding_id"))
            if key not in principals:
                try:
                    principals[key] = EndpointService().personal_dialog_principal(transport, source_meta)
                except (ValueError, PermissionError, RuntimeError, OSError):
                    principals[key] = None
            return principals[key] == actor
        return False

    images = conversation_store.input_image_context(
        current_source, webspace_id=workspace, conversation_id=meta["conversation_id"],
        now=time.time(), message_limit=8, image_limit=MAX_IMAGES, author_matches=author_matches,
    )
    if not images:
        return rows
    parts = [{"type": "input_text", "text": text}]
    for image_source, data in reversed(images):
        if data:
            timing = "this message" if image_source == current_source else "an earlier message in this conversation"
            parts.append({"type": "input_text", "text": f"Image supplied by the user in {timing}."})
            prepared = image_input(bytes(data), media_type="image/png", detail="high")
            parts.append({"type": "input_image", "image_url": prepared["data_url"], "detail": prepared["detail"]})
        elif image_source == current_source:
            parts.append({"type": "input_text", "text": "An image supplied in this message is unavailable. Tell the user and ask them to resend it."})
    if len(parts) > 1:
        rows[user_index] = {**rows[user_index], "content": parts}
    return rows


def decode_transport_image(result: dict[str, Any]) -> tuple[bytes | None, str]:
    encoded, media_type = result.get("data_base64"), result.get("media_type")
    if (result.get("status") != "ready" or media_type not in _FORMATS or not isinstance(encoded, str)
            or len(encoded) > ((MAX_SOURCE_BYTES + 2) // 3) * 4):
        return None, ""
    try:
        return base64.b64decode(encoded, validate=True), media_type
    except ValueError:
        return None, ""
