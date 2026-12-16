import json
from pathlib import Path


def test_owned_media_upload_uses_webui_size_limit():
    ui = json.loads((Path(__file__).resolve().parents[1] / "webui.json").read_bytes())
    widgets = ui["ui"]["application"]["desktop"]["pageSchema"]["widgets"]
    field, = (
        field for widget in widgets
        for field in widget.get("inputs", {}).get("fields", [])
        if field.get("type") == "fileUpload" and field.get("id") == "attachment"
    )
    assert field["fileStorage"] == "skill"
    assert field["uploadTarget"] == "meeting_transcription_skill.upload_media"
    assert field["readTarget"] == "meeting_transcription_skill.read_media"
    assert field["maxBytes"] == 3_000_000_000
