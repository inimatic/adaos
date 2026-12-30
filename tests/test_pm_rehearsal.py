"""The rehearsal dialogue keeps exact, owner-scoped and replay-safe briefs."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest


@pytest.fixture
def rehearsal(tmp_path, monkeypatch):
    handler = (Path(__file__).resolve().parents[1] /
               "e2e/stand/fixtures/product_manager_rehearsal/handlers/main.py")
    spec = importlib.util.spec_from_file_location("pm_rehearsal_test", handler)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "skill_state_dir_path", lambda: tmp_path)
    monkeypatch.setattr(module, "skill_state_dir", lambda: tmp_path)
    user = {"kind": "user", "id": "first-author"}
    address = {"webspace_id": "rehearsal", "request_id": "first-turn", "locale": "ru"}
    monkeypatch.setattr(module.access, "current_user", lambda: user)
    monkeypatch.setattr(module.access, "invocation", lambda: address)
    return module, user, address


def test_rehearsal_brief_replays_without_duplicating_or_replacing_it(tmp_path, rehearsal):
    owner, _, _ = rehearsal
    assert owner.read_thread() == {"messages": []}
    assert not (tmp_path / "rehearsal.sqlite3").exists()

    brief = "Выводить перевод на английский и испанский."
    assert owner.submit_brief(brief) == owner.submit_brief(brief)
    recorded = owner.read_thread()["messages"]
    assert [message["from"] for message in recorded] == ["user", "assistant"]
    assert recorded[0]["text"] == brief
    assert recorded[1]["text"].startswith("Бриф сохранён.")
    with pytest.raises(ValueError, match="different brief"):
        owner.submit_brief("A conflicting launch brief")
    assert owner.read_thread()["messages"] == recorded


def test_rehearsal_thread_stays_with_its_verified_author_and_webspace(rehearsal):
    owner, user, address = rehearsal
    owner.submit_brief("A private brief")
    user["id"] = "other-author"
    assert owner.read_thread() == {"messages": []}

    user["id"] = "first-author"
    address["webspace_id"] = "other-desktop"
    assert owner.read_thread() == {"messages": []}

    user["kind"] = "service"
    with pytest.raises(PermissionError, match="verified Desktop user"):
        owner.submit_brief("Unverified request")


def test_rehearsal_approval_requires_current_brief_and_replays_its_exact_address(rehearsal, monkeypatch):
    owner, _, address = rehearsal
    requested = []

    async def publish(topic, payload, *, source):
        assert topic == owner.LAUNCH_EVENT and source == owner.SKILL
        requested.append(payload)
        if len(requested) == 1:
            raise RuntimeError("rehearsal notification interrupted")

    monkeypatch.setattr(owner, "emit", publish)
    owner.submit_brief("First brief")
    address["request_id"] = "second-turn"
    owner.submit_brief("Revised brief")

    with pytest.raises(ValueError, match="current brief"):
        asyncio.run(owner.launch_rehearsal("first-turn"))
    assert not requested

    with pytest.raises(RuntimeError, match="notification interrupted"):
        asyncio.run(owner.launch_rehearsal("second-turn"))
    retry, = owner.read_thread()["messages"][-1]["actions"]
    assert retry["action"]["params"] == {"brief_ref": "second-turn"}
    asyncio.run(owner.launch_rehearsal("second-turn"))
    asyncio.run(owner.launch_rehearsal("second-turn"))
    assert requested == [{"actor_ref": "user:first-author", "webspace_id": "rehearsal", "brief_ref": "second-turn"}] * 2
    thread = owner.read_thread()["messages"]
    assert sum(message["id"] == "second-turn:launched" for message in thread) == 1
    assert not any(message.get("actions") for message in thread)
