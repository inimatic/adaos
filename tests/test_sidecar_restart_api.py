from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from adaos.apps.api import node_api


@pytest.mark.asyncio
async def test_core_cannot_restart_sidecar_without_supervisor(monkeypatch):
    monkeypatch.setattr(node_api, "_supervisor_enabled", lambda: False)
    proxy = AsyncMock()
    monkeypatch.setattr(node_api, "_proxy_supervisor_json", proxy)
    with pytest.raises(HTTPException) as error:
        await node_api.sidecar_restart(None, node_api.SidecarRestartRequest())
    assert error.value.status_code == 503
    assert error.value.detail == "sidecar_supervisor_required"
    proxy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("ok,accepted", [(False, False), (True, False), (True, True)])
async def test_core_delegates_actual_sidecar_restart_result(monkeypatch, ok, accepted):
    monkeypatch.setattr(node_api, "_supervisor_enabled", lambda: True)
    receipt = {"ok": ok, "accepted": accepted}
    proxy = AsyncMock(return_value=receipt)
    monkeypatch.setattr(node_api, "_proxy_supervisor_json", proxy)
    result = await node_api.sidecar_restart(None, node_api.SidecarRestartRequest(
        reconnect_hub_root=True, allow_active_channel_disruption=True,
    ))
    assert result == receipt
    proxy.assert_awaited_once_with(
        method="POST", path="/api/supervisor/sidecar/restart",
        payload={"reconnect_hub_root": True, "allow_active_channel_disruption": True}, timeout=10.0,
    )
