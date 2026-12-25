from __future__ import annotations

import asyncio
import base64

import aiohttp


class HttpProtocol:
    def __init__(self, spec: dict):
        self.method = spec.get("method", "GET")
        self.url = spec["url"]
        self.headers = spec.get("headers") or {}
        self.body = base64.b64decode(spec.get("body_b64") or "") or None
        self.timeout = float(spec.get("timeout", 10))
        self._session = None

    async def open(self):
        # limit=0: one pooled keep-alive connection per in-flight request, DNS cached, no cookie
        # jar. Redirects are never followed: a target must not be able to bounce load elsewhere.
        self._session = aiohttp.ClientSession(
            connector=aiohttp.TCPConnector(limit=0, ttl_dns_cache=300),
            timeout=aiohttp.ClientTimeout(total=self.timeout),
            cookie_jar=aiohttp.DummyCookieJar(),
        )
        self._request = self._session.request

    async def connect(self):
        return None

    async def execute(self, ctx=None) -> int:
        try:
            async with self._request(
                self.method, self.url, headers=self.headers, data=self.body,
                allow_redirects=False,
            ) as r:
                await r.read()
                return r.status
        except asyncio.CancelledError:
            raise
        except asyncio.TimeoutError:
            return -1  # timeout: keeps its latency so p99 is not flattered
        except Exception:
            return 0

    async def disconnect(self, ctx):
        pass

    async def close(self):
        if self._session:
            await self._session.close()
