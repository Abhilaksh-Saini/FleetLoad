"""gRPC unary calls without generated stubs: the body is the already-serialized request message.

Target form: grpc://host:port/package.Service/Method (grpcs:// for TLS). Success is reported as
200; a failed RPC is 1000 + its gRPC status code (e.g. 1014 = UNAVAILABLE), always an error.
Requires the optional extra: pip install fleetload[grpc]
"""
from __future__ import annotations

import asyncio
import base64
from urllib.parse import urlparse


class GrpcProtocol:
    def __init__(self, spec: dict):
        u = urlparse(spec["url"])
        self.secure = u.scheme == "grpcs"
        self.address = u.netloc.rsplit("@", 1)[-1]
        self.path = u.path
        if self.path.count("/") != 2:
            raise ValueError("grpc target must look like grpc://host:port/package.Service/Method")
        self.body = base64.b64decode(spec.get("body_b64") or "")
        self.metadata = tuple((k.lower(), v) for k, v in (spec.get("headers") or {}).items())
        self.timeout = float(spec.get("timeout", 10))
        self._channel = None

    async def open(self):
        try:
            import grpc
            import grpc.aio
        except ImportError:
            raise RuntimeError("gRPC needs the optional extra: pip install fleetload[grpc]") from None
        self._grpc = grpc
        opts = [("grpc.max_receive_message_length", -1)]
        if self.secure:
            self._channel = grpc.aio.secure_channel(
                self.address, grpc.ssl_channel_credentials(), options=opts)
        else:
            self._channel = grpc.aio.insecure_channel(self.address, options=opts)
        self._call = self._channel.unary_unary(self.path)

    async def connect(self):
        return None

    async def execute(self, ctx=None) -> int:
        try:
            await self._call(self.body, timeout=self.timeout, metadata=self.metadata or None)
            return 200
        except asyncio.CancelledError:
            raise
        except self._grpc.aio.AioRpcError as e:
            return 1000 + e.code().value[0]
        except Exception:
            return 0

    async def disconnect(self, ctx):
        pass

    async def close(self):
        if self._channel is not None:
            await self._channel.close()
