from io import BytesIO

import av
from PIL import Image, ImageChops
import pytest

from adaos.sdk.io.video import MontageScene, render_montage


def _inspect(data):
    with av.open(BytesIO(data)) as container:
        stream = container.streams.video[0]
        assert stream.codec_context.name == "h264"
        assert not container.streams.audio
        decoded = [frame.to_image() for frame in container.decode(stream)]
        return (stream.width, stream.height), stream.average_rate, decoded


def test_clip_image_and_title_use_same_offline_pipeline():
    clip = render_montage([MontageScene(500, "Demo")], aspect_ratio="9:16")
    poster = BytesIO()
    Image.new("RGB", (192, 108), "#2483a0").save(poster, format="PNG")

    calls = []
    vertical = render_montage([
        MontageScene(750, "Один доклад. Три языка.", video=clip),
        MontageScene(500, "Запросите пилот"),
    ], aspect_ratio="9:16", progress=lambda complete, total: calls.append((complete, total)))
    size, frame_rate, frames = _inspect(vertical)
    assert size == (540, 960) and frame_rate == 24 and len(frames) == 30
    assert calls == [(0, 2), (1, 2), (2, 2)]

    horizontal = render_montage([
        MontageScene(500, "Register", image=poster.getvalue()),
    ], aspect_ratio="16:9")
    size, frame_rate, frames = _inspect(horizontal)
    assert size == (960, 540) and frame_rate == 24 and len(frames) == 12
    assert frames[0].getpixel((480, 270))[2] > 100


def test_changing_only_the_final_caption_keeps_the_first_scene():
    opening = MontageScene(500, "One talk. Three languages.")
    one = render_montage([opening, MontageScene(500, "Request a pilot")], aspect_ratio="9:16")
    two = render_montage([opening, MontageScene(500, "Book your conference demo")], aspect_ratio="9:16")

    _, _, first = _inspect(one)
    _, _, second = _inspect(two)
    assert one != two
    assert ImageChops.difference(first[0], second[0]).getbbox() is None
    assert ImageChops.difference(first[-1], second[-1]).getbbox() is not None


@pytest.mark.parametrize(("scenes", "ratio", "message"), [
    ([MontageScene(499, "Title")], "9:16", "milliseconds"),
    ([MontageScene(500, image=b"image", video=b"clip")], "9:16", "one image or video"),
    ([MontageScene(500, video=b"playlist")], "16:9", "MP4 or WebM"),
    ([MontageScene(30_000, "Title")] * 3, "16:9", "60 seconds"),
    ([MontageScene(500, "Title")], "4:3", "aspect ratio"),
])
def test_rejects_unsupported_source_or_storyboard(scenes, ratio, message):
    with pytest.raises(ValueError, match=message):
        render_montage(scenes, aspect_ratio=ratio)
