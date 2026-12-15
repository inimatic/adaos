from __future__ import annotations

import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from adaos.services.agent_context import get_ctx
from adaos.services.join_codes import (
    JoinCodeConsumed,
    JoinCodeExpired,
    JoinCodeNotFound,
    JoinCodeTransportRequired,
    create,
    consume,
    consume_any,
)


def _store_path() -> Path:
    return get_ctx().paths.base_dir() / "join_codes.json"


def test_join_code_one_time() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, ctx=get_ctx())
    rec = consume(code=info.code, subnet_id="subnet-1", ctx=get_ctx())
    assert rec["consumed_at"] is not None
    with pytest.raises(JoinCodeConsumed):
        consume(code=info.code, subnet_id="subnet-1", ctx=get_ctx())


def test_join_code_wrong_subnet() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, ctx=get_ctx())
    with pytest.raises(JoinCodeNotFound):
        consume(code=info.code, subnet_id="subnet-2", ctx=get_ctx())


def test_join_code_expired() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, ctx=get_ctx())
    path = _store_path()
    data = json.loads(path.read_text(encoding="utf-8"))
    codes = data["codes"]
    # Force expiry for this code by expiring everything older than now.
    now = time.time()
    for rec in codes.values():
        if isinstance(rec, dict) and rec.get("subnet_id") == "subnet-1":
            rec["expires_at"] = now - 1
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with pytest.raises(JoinCodeExpired):
        consume(code=info.code, subnet_id="subnet-1", ctx=get_ctx())


def test_join_code_consume_any_one_time() -> None:
    info = create(subnet_id="subnet-1", ttl_seconds=60, length=8, meta={"k": "v"}, ctx=get_ctx())
    rec = consume_any(code=info.code, ctx=get_ctx())
    assert rec["subnet_id"] == "subnet-1"
    assert rec["meta"]["k"] == "v"
    with pytest.raises(JoinCodeConsumed):
        consume_any(code=info.code, ctx=get_ctx())


def test_targeted_join_code_requires_its_member_and_https_and_is_single_use() -> None:
    ctx = get_ctx()
    info = create(subnet_id="subnet-1", member_node_id="member-1", ctx=ctx)
    assert len(info.code.replace("-", "")) == 12
    with pytest.raises(JoinCodeNotFound):
        consume_any(code=info.code, ctx=ctx)
    with pytest.raises(JoinCodeNotFound):
        consume(code=info.code, subnet_id="subnet-1", member_node_id="member-2", protected_transport=True, ctx=ctx)
    with pytest.raises(JoinCodeTransportRequired):
        consume(code=info.code, subnet_id="subnet-1", member_node_id="member-1", ctx=ctx)

    def consume_once():
        try:
            return consume(code=info.code, subnet_id="subnet-1", member_node_id="member-1", protected_transport=True, ctx=ctx)
        except JoinCodeConsumed:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = [pool.submit(consume_once) for _ in range(2)]
        outcomes = [result for attempt in attempts if (result := attempt.result()) is not None]
    assert len(outcomes) == 1
    assert outcomes[0]["member_node_id"] == "member-1"
