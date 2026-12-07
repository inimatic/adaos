"""Bounded subprocess file streaming, independent of Core and realtime loops."""

from __future__ import annotations

import asyncio
import os
import struct
import subprocess
import sys
from pathlib import Path


class _IsolatedMediaFileReader:
    """Async subprocess reader whose stuck OS I/O cannot occupy a runtime thread."""

    def __init__(
        self, process: asyncio.subprocess.Process, *, size: int, read_timeout_s: float
    ) -> None:
        self._process = process
        self._offset = 0
        self._read_timeout_s = max(0.5, float(read_timeout_s or 0.5))
        self.size = max(0, int(size))

    @classmethod
    async def open(
        cls,
        path: Path,
        open_timeout_s: float,
        read_timeout_s: float,
        *,
        worker_path: Path | None = None,
    ) -> "_IsolatedMediaFileReader":
        creationflags = (
            int(getattr(subprocess, "CREATE_NO_WINDOW", 0)) if os.name == "nt" else 0
        )
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(
                worker_path
                or Path(__file__).parent
                / "bootstrap_runtime"
                / "media_reader_worker.py"
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            creationflags=creationflags,
        )
        try:
            raw_path = os.fsencode(str(path))
            if not raw_path or len(raw_path) > 64 * 1024:
                raise ValueError("invalid media reader path")
            if process.stdin is None or process.stdout is None:
                raise RuntimeError("isolated media reader pipes are unavailable")
            process.stdin.write(struct.pack("!I", len(raw_path)) + raw_path)
            await process.stdin.drain()
            response = await asyncio.wait_for(
                process.stdout.readexactly(9),
                timeout=max(0.5, float(open_timeout_s or 0.5)),
            )
            status, size = struct.unpack("!BQ", response)
            if status != 0:
                raise OSError("isolated media reader could not open source")
            return cls(process, size=int(size), read_timeout_s=read_timeout_s)
        except asyncio.TimeoutError as exc:
            await cls._terminate(process)
            raise TimeoutError("isolated media reader open timed out") from exc
        except BaseException:
            await cls._terminate(process)
            raise

    def seek(self, offset: int, whence: int = 0) -> int:
        if whence == 0:
            next_offset = int(offset)
        elif whence == 1:
            next_offset = self._offset + int(offset)
        elif whence == 2:
            next_offset = int(self.size) + int(offset)
        else:
            raise ValueError("invalid whence")
        if next_offset < 0:
            raise ValueError("negative seek position")
        self._offset = next_offset
        return self._offset

    async def read(self, size: int = -1) -> bytes:
        requested = int(size)
        if requested < 0:
            requested = max(0, int(self.size) - self._offset)
        requested = min(requested, 4 * 1024 * 1024)
        if requested <= 0:
            return b""
        process = self._process
        if (
            process.stdin is None
            or process.stdout is None
            or process.returncode is not None
        ):
            raise BrokenPipeError("isolated media reader is not running")
        try:
            process.stdin.write(struct.pack("!QI", self._offset, requested))
            await process.stdin.drain()
            async with asyncio.timeout(self._read_timeout_s):
                status, payload_size = struct.unpack(
                    "!BI", await process.stdout.readexactly(5)
                )
                payload = (
                    await process.stdout.readexactly(int(payload_size))
                    if payload_size
                    else b""
                )
            if status != 0:
                detail = payload.decode("utf-8", errors="replace")[:160]
                raise OSError(detail or "isolated media reader failed")
        except TimeoutError:
            await self.abort()
            raise
        self._offset += len(payload)
        return payload

    async def close(self) -> None:
        process = self._process
        try:
            if process.stdin:
                process.stdin.close()
        except Exception:
            pass
        try:
            await asyncio.wait_for(process.wait(), timeout=0.5)
        except (asyncio.TimeoutError, TimeoutError):
            await self._terminate(process)

    async def abort(self) -> None:
        await self._terminate(self._process)

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            process.kill()
        except ProcessLookupError:
            return
        except Exception:
            try:
                process.terminate()
            except Exception:
                return
        try:
            await asyncio.wait_for(process.wait(), timeout=0.5)
        except Exception:
            return
