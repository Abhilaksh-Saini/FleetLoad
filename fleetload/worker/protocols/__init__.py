"""Protocol interface (one instance per job, shared by all VUs):

    open()              once, create pools/channels
    connect() -> ctx    once per VU (a WebSocket connection; None for stateless protocols)
    execute(ctx) -> int one request/message; HTTP-style status, 0 = transport failure
    disconnect(ctx)     once per VU
    close()             once

New protocols are a class here plus an entry in PROTOCOLS; nothing else changes.
"""
from __future__ import annotations

from .grpc import GrpcProtocol
from .http import HttpProtocol
from .ws import WsProtocol

PROTOCOLS = {"http": HttpProtocol, "ws": WsProtocol, "grpc": GrpcProtocol}


def make_protocol(spec: dict):
    return PROTOCOLS[spec.get("protocol", "http")](spec)
