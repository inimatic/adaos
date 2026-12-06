"""Windows API loop for the Core's supported CPython 3.11 runtime."""

import asyncio
import socket
import struct
from asyncio.windows_events import IocpProactor
import _overlapped


class _ApiProactor(IocpProactor):
    def accept(self, listener):
        return self._loop.create_task(self._accept_peer(listener))

    def _accept_operation(self, listener, peer):
        operation = _overlapped.Overlapped(0)
        operation.AcceptEx(listener.fileno(), peer.fileno())
        return self._register(operation, listener, lambda _size, _key, op: op.getresult())

    async def _accept_peer(self, listener):
        # CPython 3.11 closes the listener when AcceptEx reports that a pending
        # peer left (gh-93821). Only the unaccepted peer socket belongs to us.
        self._register_with_iocp(listener)
        while True:
            peer = self._get_accept_socket(listener.family)
            accepted = False
            try:
                await self._accept_operation(listener, peer)
                peer.setsockopt(socket.SOL_SOCKET, _overlapped.SO_UPDATE_ACCEPT_CONTEXT,
                                struct.pack("@P", listener.fileno()))
                peer.settimeout(listener.gettimeout())
                address = peer.getpeername()
                accepted = True
                return peer, address
            except OSError as exc:
                if getattr(exc, "winerror", None) != _overlapped.ERROR_NETNAME_DELETED or listener.fileno() < 0:
                    raise
            finally:
                if not accepted:
                    peer.close()
            await asyncio.sleep(0)


def create_api_loop():
    return asyncio.ProactorEventLoop(_ApiProactor())
