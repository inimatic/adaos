import asyncio
import socket
import sys

import pytest


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows IOCP listener")


def test_peer_loss_keeps_the_listener_and_core_subprocess_support(monkeypatch):
    import _overlapped
    from adaos.apps.api.windows_loop import _ApiProactor, create_api_loop

    loop = create_api_loop()
    original = _ApiProactor._accept_operation
    discarded = []

    def one_lost_peer(self, listener, peer):
        if not discarded:
            discarded.append(peer)
            raise OSError(None, "peer left", None, _overlapped.ERROR_NETNAME_DELETED)
        return original(self, listener, peer)

    monkeypatch.setattr(_ApiProactor, "_accept_operation", one_lost_peer)

    async def check():
        served = asyncio.Event()

        async def handler(reader, writer):
            writer.write(b"ready")
            await writer.drain()
            writer.close()
            await writer.wait_closed()
            served.set()

        async with await asyncio.start_server(handler, "127.0.0.1", 0) as server:
            reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
            assert await reader.read() == b"ready"
            writer.close()
            await writer.wait_closed()
            await served.wait()
            child = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
            assert await child.wait() == 0
        assert discarded[0].fileno() == -1

    try:
        loop.run_until_complete(asyncio.wait_for(check(), timeout=12))
        loop.run_until_complete(asyncio.sleep(0))
    finally:
        loop.close()


def test_accept_preserves_terminal_errors_and_disposes_the_unaccepted_socket(monkeypatch):
    from adaos.apps.api.windows_loop import _ApiProactor, create_api_loop

    loop = create_api_loop()
    discarded = []

    def cannot_accept(self, listener, peer):
        discarded.append(peer)
        raise OSError(10038, "invalid socket")

    monkeypatch.setattr(_ApiProactor, "_accept_operation", cannot_accept)
    try:
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            with pytest.raises(OSError, match="invalid socket"):
                loop.run_until_complete(loop._proactor.accept(listener))
        assert discarded[0].fileno() == -1
    finally:
        loop.close()
