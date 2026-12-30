"""Local assembly of short, silent MP4 files from application-owned assets."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from io import BytesIO
from itertools import repeat
import os
from pathlib import Path

import av
from PIL import Image, ImageDraw, ImageFont, ImageOps


_FORMATS = {"9:16": (540, 960), "16:9": (960, 540)}
_FPS = 24
_MAX_ASSET_BYTES = 64 * 1024 * 1024
_MAX_ASSET_PIXELS = 4096 * 2304
_BACKGROUND = "#101827"


@dataclass(frozen=True, slots=True)
class MontageScene:
    """One timed title, still image, or video clip and an optional caption."""

    duration_ms: int
    text: str = ""
    image: bytes | None = None
    video: bytes | None = None


def _frame_count(scene: MontageScene) -> int:
    if type(scene.duration_ms) is not int or not 500 <= scene.duration_ms <= 30_000:
        raise ValueError("A scene must last between 500 and 30000 milliseconds")
    if not isinstance(scene.text, str) or len(scene.text) > 280:
        raise ValueError("A scene caption may contain up to 280 characters")
    if scene.image is not None and scene.video is not None:
        raise ValueError("A scene may select one image or video")
    asset = scene.image if scene.image is not None else scene.video
    if asset is not None and (not isinstance(asset, bytes) or not 0 < len(asset) <= _MAX_ASSET_BYTES):
        raise ValueError("A scene asset must contain up to 64 MiB of local bytes")
    if asset is None and not scene.text.strip():
        raise ValueError("A title scene requires text")
    return (scene.duration_ms * _FPS + 500) // 1000


def _font(font_path: str | Path | None, size: int):
    if font_path is not None:
        return ImageFont.truetype(font_path, size)
    for candidate in (
        "DejaVuSans.ttf",
        str(Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts/segoeui.ttf"),
        "/System/Library/Fonts/Supplemental/Arial.ttf",
    ):
        try:
            return ImageFont.truetype(candidate, size)
        except OSError:
            continue
    return ImageFont.load_default(size=size)


def _wrapped(text: str, draw: ImageDraw.ImageDraw, font, max_width: int) -> str:
    lines = []
    for paragraph in text.splitlines():
        line = ""
        for word in paragraph.split():
            trial = f"{line} {word}" if line else word
            if draw.textlength(trial, font=font) <= max_width:
                line = trial
                continue
            if line:
                lines.append(line)
            line = ""
            for character in word:
                if draw.textlength(line + character, font=font) > max_width:
                    lines.append(line)
                    line = ""
                line += character
        lines.append(line)
    return "\n".join(lines)


def _artwork(size: tuple[int, int], text: str, title: bool, font_path: str | Path | None) -> Image.Image:
    width, height = size
    artwork = Image.new("RGBA", size, _BACKGROUND if title else (0, 0, 0, 0))
    if not text.strip():
        return artwork
    draw = ImageDraw.Draw(artwork)
    inset = max(24, min(size) // 13)
    max_width = width - 2 * inset - 32
    max_height = int(height * (0.62 if title else 0.33))
    for font_size in range(54 if title else 32, 13, -2):
        font = _font(font_path, font_size)
        caption = _wrapped(text.strip(), draw, font, max_width)
        _, top, _, bottom = draw.multiline_textbbox((0, 0), caption, font=font, spacing=8, align="center")
        if bottom - top <= max_height:
            break
    else:
        raise ValueError("The scene caption is too long for the selected format")
    caption_height = bottom - top
    y = (height - caption_height) // 2 if title else height - inset - caption_height - 18
    if not title:
        draw.rounded_rectangle((inset, y - 14, width - inset, y + caption_height + 14),
                               radius=14, fill=(8, 15, 25, 224))
    draw.multiline_text((width / 2, y - top), caption, anchor="ma", font=font, spacing=8,
                        align="center", fill="#ffffff")
    return artwork


def _fit(image: Image.Image, size: tuple[int, int], artwork: Image.Image) -> Image.Image:
    fitted = ImageOps.contain(image.convert("RGBA"), size, Image.Resampling.LANCZOS)
    background = Image.new("RGBA", size, _BACKGROUND)
    background.alpha_composite(fitted, ((size[0] - fitted.width) // 2, (size[1] - fitted.height) // 2))
    background.alpha_composite(artwork)
    return background.convert("RGB")


def _clip_frames(content: bytes, count: int, size: tuple[int, int], artwork: Image.Image) -> Iterator[Image.Image]:
    if content[4:8] == b"ftyp":
        container_format = "mov"
    elif content.startswith(b"\x1a\x45\xdf\xa3"):
        container_format = "matroska"
    else:
        raise ValueError("The clip must be an MP4 or WebM file")

    def deny_external_input(_url, _flags, _options):
        raise OSError("A clip must contain its own media")

    with av.open(BytesIO(content), format=container_format, io_open=deny_external_input) as container:
        if not container.streams.video:
            raise ValueError("The clip has no video stream")
        stream = container.streams.video[0]
        if not 0 < stream.width * stream.height <= _MAX_ASSET_PIXELS:
            raise ValueError("The clip dimensions exceed local rendering limits")
        stream.codec_context.thread_count = 2
        frames = iter(container.decode(stream))
        current = next(frames, None)
        if current is None or current.time is None:
            raise ValueError("The clip requires at least one timed video frame")
        if current.width * current.height > _MAX_ASSET_PIXELS:
            raise ValueError("The clip dimensions exceed local rendering limits")
        first_time = current.time
        following = next(frames, None)
        rendered = _fit(current.to_image(), size, artwork)
        decoded = 1
        for index in range(count):
            elapsed = index / _FPS
            advanced = False
            while following is not None:
                if following.time is None or following.time < current.time or decoded >= 3601:
                    raise ValueError("The clip has unsupported frame timing")
                if following.time - first_time > elapsed:
                    break
                current, following = following, next(frames, None)
                decoded += 1
                advanced = True
            if advanced:
                if current.width * current.height > _MAX_ASSET_PIXELS:
                    raise ValueError("The clip dimensions exceed local rendering limits")
                rendered = _fit(current.to_image(), size, artwork)
            yield rendered


def render_montage(
    scenes: Sequence[MontageScene],
    *,
    aspect_ratio: str,
    font_path: str | Path | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> bytes:
    """Fit sources into a 540×960 or 960×540 H.264 MP4 at 24 fps.

    Supply authorized local asset bytes. Titles and captions are rendered into
    the picture. Short videos hold the last frame for the rest of the scene.
    Progress reports completed and total scenes. Store the returned bytes using
    the application's ordinary revision and attachment owners.
    """
    size = _FORMATS.get(aspect_ratio)
    if size is None or not 1 <= len(scenes) <= 16:
        raise ValueError("Provide 1 to 16 scenes and a 9:16 or 16:9 aspect ratio")
    counts = [_frame_count(scene) for scene in scenes]
    if sum(counts) > 60 * _FPS:
        raise ValueError("A montage may last up to 60 seconds")
    output = BytesIO()
    if progress is not None:
        progress(0, len(scenes))
    # Reserve room for the index before the media without reopening the output.
    with av.open(output, mode="w", format="mp4", options={"moov_size": "65536"}) as encoder:
        stream = encoder.add_stream("libx264", rate=_FPS, options={"preset": "veryfast", "crf": "22"})
        stream.width, stream.height = size
        stream.pix_fmt = "yuv420p"
        stream.codec_context.thread_count = 2
        for index, (scene, count) in enumerate(zip(scenes, counts, strict=True), 1):
            artwork = _artwork(size, scene.text, scene.image is None and scene.video is None, font_path)
            if scene.video is not None:
                frames = _clip_frames(scene.video, count, size, artwork)
            elif scene.image is not None:
                with Image.open(BytesIO(scene.image), formats=["PNG", "JPEG", "WEBP"]) as image:
                    if image.width * image.height > _MAX_ASSET_PIXELS:
                        raise ValueError("The image dimensions exceed local rendering limits")
                    framed = _fit(ImageOps.exif_transpose(image), size, artwork)
                frames = repeat(framed, count)
            else:
                framed = artwork.convert("RGB")
                frames = repeat(framed, count)
            for frame in frames:
                for packet in stream.encode(av.VideoFrame.from_image(frame)):
                    encoder.mux(packet)
            if progress is not None and index < len(scenes):
                progress(index, len(scenes))
        for packet in stream.encode():
            encoder.mux(packet)
    if progress is not None:
        progress(len(scenes), len(scenes))
    return output.getvalue()


__all__ = ["MontageScene", "render_montage"]
