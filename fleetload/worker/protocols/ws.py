"""WebSocket: each VU holds one connection; a request is one message sent + one reply received.

The target is expected to answer every message (echo-style). Reconnects happen inside execute()
and count toward that request's latency.
"""
from __future__ import annotations

import asyncio
import base64

import aiohttp


class _Conn:
    __slots__ = ("ws",)

    def __init__(self):
        self.ws = None


class WsProtocol:
    def __init__(self, spec: dict):
        self.url = spec["url"]
        self.headers = spec.get("headers") or {}
        raw = base64.b64decode(spec.get("body_b64") or "") or b"ping"
        try:
            self.msg, self.is_text = raw.decode("utf-8"), True
        except UnicodeDecodeError:
            self.msg, self.is_text = raw, False
        self.timeout = float(spec.get("timeout", 10))
        self._session = None

    async def open(self):
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=None), cookie_jar=aiohttp.DummyCookieJar())

    async def connect(self):
        return _Conn()

    async def _ensure(self, c: _Conn):
        if c.ws is None or c.ws.closed:
            c.ws = await self._session.ws_connect(
                self.url, headers=self.headers, timeout=self.timeout, max_msg_size=0)

    async def execute(self, c) -> int:
        try:
            await self._ensure(c)
            if self.is_text:
                await c.ws.send_str(self.msg)
            else:
                await c.ws.send_bytes(self.msg)
            msg = await c.ws.receive(timeout=self.timeout)
            if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                return 200
            await c.ws.close()
            return 0
        except asyncio.CancelledError:
            raise
        except (asyncio.TimeoutError, Exception) as e:
            if c.ws is not None:
                try:
                    await c.ws.close()
                except Exception:
                    pass
            return -1 if isinstance(e, asyncio.TimeoutError) else 0

    async def disconnect(self, c):
        if c is not None and c.ws is not None and not c.ws.closed:
            await c.ws.close()

    async def close(self):
        if self._session:
            await self._session.close()
