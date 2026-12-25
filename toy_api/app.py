"""Toy target API for trying FleetLoad. Run: python -m toy_api --port 8000

/health   instant
/fast     ~1 ms
/slow     20-100 ms
/flaky    ~10% HTTP 500
/ws       WebSocket echo
/limited  50 ms of work, 20 concurrent slots, queue of 30 more, then HTTP 503.
          Gives stress/volume tests a real breaking point (~50 concurrent VUs).
POST /echo returns the body back.
--grpc-port N also serves a raw-bytes gRPC echo at /toy.Echo/Say (needs grpcio).
"""
from __future__ import annotations

import argparse
import asyncio
import random

from aiohttp import web

SLOTS = 20
QUEUE_MAX = 30


async def health(_):
    return web.json_response({"ok": True})


async def fast(_):
    return web.json_response({"ok": True})


async def slow(_):
    await asyncio.sleep(random.uniform(0.02, 0.1))
    return web.json_response({"ok": True})


async def flaky(_):
    if random.random() < 0.1:
        return web.json_response({"error": "boom"}, status=500)
    return web.json_response({"ok": True})


async def limited(request):
    sem: asyncio.Semaphore = request.app["sem"]
    if request.app["waiting"] >= QUEUE_MAX:
        return web.json_response({"error": "overloaded"}, status=503)
    request.app["waiting"] += 1
    queued = True
    try:
        async with sem:
            request.app["waiting"] -= 1
            queued = False
            await asyncio.sleep(0.05)
    finally:
        if queued:
            request.app["waiting"] -= 1
    return web.json_response({"ok": True})


async def echo(request):
    return web.Response(body=await request.read(), content_type="application/json")


async def ws_echo(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    async for msg in ws:
        if msg.type == web.WSMsgType.TEXT:
            await ws.send_str(msg.data)
        elif msg.type == web.WSMsgType.BINARY:
            await ws.send_bytes(msg.data)
    return ws


def grpc_ctx(port: int):
    async def ctx(app):
        import grpc
        import grpc.aio

        async def say(request, context):
            return request

        server = grpc.aio.server()
        server.add_generic_rpc_handlers((grpc.method_handlers_generic_handler(
            "toy.Echo", {"Say": grpc.unary_unary_rpc_method_handler(say)}),))
        server.add_insecure_port(f"127.0.0.1:{port}")
        await server.start()
        yield
        await server.stop(0)
    return ctx


def make_app(grpc_port: int | None = None) -> web.Application:
    app = web.Application()
    app["sem"] = asyncio.Semaphore(SLOTS)
    app["waiting"] = 0
    app.add_routes([
        web.get("/health", health), web.get("/fast", fast), web.get("/slow", slow),
        web.get("/flaky", flaky), web.get("/ws", ws_echo), web.get("/limited", limited), web.post("/echo", echo),
    ])
    if grpc_port:
        app.cleanup_ctx.append(grpc_ctx(grpc_port))
    return app


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8000)
    p.add_argument("--grpc-port", type=int)
    a = p.parse_args()
    web.run_app(make_app(a.grpc_port), host=a.host, port=a.port, print=None, access_log=None)


if __name__ == "__main__":
    main()
