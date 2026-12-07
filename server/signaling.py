"""Signaling server for the 2-peer whiteboard (docs/plan/01-architecture.md §2).

Pairs exactly two browsers, relays their WebRTC signaling and passes control
messages. It also serves the built web app (web/dist). The DataChannel
traffic itself never goes through here.

Messages (JSON over the WebSocket):

    server -> client
        {"type": "wait"}                    first peer, waiting for a partner
        {"type": "paired", "offer": bool}   partner present; offer=True means
                                            "create the DataChannel and offer"
        {"type": "peer_left"}               partner disconnected; wait again
        {"type": "full"}                    already 2 peers; connection closed
        {"type": "signal", "data": {...}}   forwarded from the partner
        {"type": "clear"}                   clear canvas and counters
        {"type": "profiles", "profiles": {name: netem args}, "current": s}
                                            on join, manual mode only: the
                                            netem profiles to choose from
        {"type": "profile_changed", "name": s}
                                            netem switched (to both peers)
        {"type": "set_variant", "name": s}  switch the DataChannel variant live

    client -> server
        {"type": "signal", "data": {...}}   offer/answer/ICE, sent to the partner
        {"type": "clear"}                   sent to both peers
        {"type": "set_profile", "name": s}  switch netem live (manual mode only)
        {"type": "set_variant", "name": s}  sent to both peers (the pages check it)

Manual mode (--profiles, started as root by `orchestrator.py --manual`): the
server applies netem itself on `set_profile`. Without --profiles (measurements,
development without root) `set_profile` is ignored and no profiles are sent.

HTTP:
    GET /status -> {"peers": n}             registered peers; the orchestrator
                                            waits for 0 before each run

Usage:
    uv run server/signaling.py [--host 0.0.0.0] [--port 8000]
    [--profiles '{"ideal": "", "loss10": "delay 30ms loss 10%"}' --profile ideal]
"""

import argparse
import asyncio
import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from aiohttp import WSCloseCode, WSMsgType, web

REPO = Path(__file__).resolve().parent.parent
WEB_DIST = REPO / "web" / "dist"
MAX_PEERS = 2

sys.path.insert(0, str(REPO / "harness"))
# Only used in manual mode (live profile switching), where the server runs as root.
import netem

# Connected peers in join order (at most MAX_PEERS).
PEERS = web.AppKey("peers", list[web.WebSocketResponse])
# Every open WebSocket, registered or not, so shutdown can close them all.
SOCKETS = web.AppKey("sockets", set[web.WebSocketResponse])


@dataclass
class Netem:
    """Manual mode: the profiles to choose from and the one applied.

    One object set at startup and changed in place: aiohttp deprecates
    reassigning app keys once the app is running.
    """
    profiles: dict[str, str]  # name -> netem args
    current: str


NETEM = web.AppKey[Netem | None]("netem")  # None = live switching off


async def send(ws: web.WebSocketResponse, msg: dict) -> None:
    """Send a message unless the socket is already closing.

    A peer that just disconnected can still be in PEERS for a moment (until
    its handler runs leave()); writing to it would raise.
    """
    if not ws.closed:
        await ws.send_json(msg)


async def join(app: web.Application, ws: web.WebSocketResponse) -> bool:
    """Register a new peer and tell it (and its partner) the state.

    The first peer gets `wait`. When the second arrives, both get `paired`;
    the newcomer offers, the one already waiting answers. Returns False if
    the server is full; the caller then closes the socket.
    """
    peers = app[PEERS]
    if len(peers) >= MAX_PEERS:
        await send(ws, {"type": "full"})
        return False
    peers.append(ws)
    state = app[NETEM]
    if state is not None:
        await send(ws, {"type": "profiles", "profiles": state.profiles, "current": state.current})
    if len(peers) == 1:
        await send(ws, {"type": "wait"})
    else:
        waiting, newcomer = peers
        await send(waiting, {"type": "paired", "offer": False})
        await send(newcomer, {"type": "paired", "offer": True})
    return True


async def leave(app: web.Application, ws: web.WebSocketResponse) -> None:
    """Unregister a peer and notify the remaining one with `peer_left`.

    The remaining peer then waits; the next peer to join pairs with it.
    A rejected (`full`) socket was never registered, so nothing happens.
    """
    peers = app[PEERS]
    if ws not in peers:
        return
    peers.remove(ws)
    for other in peers:
        await send(other, {"type": "peer_left"})


async def handle_message(app: web.Application, ws: web.WebSocketResponse, msg: dict) -> None:
    """Route one client message.

    `signal` goes unchanged to the partner (dropped if there is none yet:
    the browsers only signal after `paired`). `clear` goes to both peers,
    including the sender, so every canvas clears the same way.
    Unknown types are logged and ignored instead of dropping the connection.
    """
    peers = app[PEERS]
    kind = msg.get("type")
    if kind == "signal":
        for other in peers:
            if other is not ws:
                await send(other, msg)
    elif kind == "clear":
        for peer in peers:
            await send(peer, {"type": "clear"})
    elif kind == "set_variant":
        # Through the server, not the DataChannel: it can't be lost, and
        # both peers see concurrent requests in the same order.
        for peer in peers:
            await send(peer, {"type": "set_variant", "name": msg.get("name")})
    elif kind == "set_profile":
        await set_profile(app, msg.get("name"))
    else:
        print(f"unknown message type {kind!r} ignored", flush=True)


async def set_profile(app: web.Application, name: object) -> None:
    """Apply a netem profile in both namespaces and tell both peers.

    `qdisc replace` changes netem in place, so the connections stay up.
    tc runs in a thread so the event loop keeps relaying meanwhile.
    """
    state = app[NETEM]
    if state is None:
        print(f"set_profile {name!r} ignored (not in manual mode)", flush=True)
        return
    if not isinstance(name, str) or name not in state.profiles:
        print(f"set_profile: unknown profile {name!r} ignored", flush=True)
    else:
        args = state.profiles[name]
        try:
            await asyncio.to_thread(netem.apply, args)
            state.current = name
            print(f"profile {name} ({args or 'netem without args'})", flush=True)
        # tc failed or is missing (no root): keep serving with the old profile
        except (subprocess.CalledProcessError, OSError) as error:
            print(f"set_profile {name!r} failed: {error}", flush=True)
    # Always answer: the dropdown stays disabled until it hears the outcome.
    for peer in app[PEERS]:
        await send(peer, {"type": "profile_changed", "name": state.current})


async def ws_handler(request: web.Request) -> web.WebSocketResponse:
    """One client connection: join, handle messages until it closes, leave."""
    app = request.app
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    app[SOCKETS].add(ws)
    try:
        if not await join(app, ws):
            print(f"{request.remote} rejected (full)", flush=True)
            await ws.close()
            return ws
        print(f"{request.remote} joined ({len(app[PEERS])}/{MAX_PEERS})", flush=True)

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    await handle_message(app, ws, msg.json())
        finally:
            # Runs on a normal close and on errors, so a peer never stays registered.
            await leave(app, ws)
            print(f"{request.remote} left ({len(app[PEERS])}/{MAX_PEERS})", flush=True)
        return ws
    finally:
        app[SOCKETS].discard(ws)


async def close_sockets(app: web.Application) -> None:
    """On shutdown (Ctrl+C, SIGTERM): close every WebSocket first.

    Otherwise aiohttp cancels handlers that are still waiting for messages,
    which ends in an "Unhandled exception" traceback. Closed sockets let
    each handler finish normally (leave() runs, the pages start retrying).
    """
    for ws in list(app[SOCKETS]):
        await ws.close(code=WSCloseCode.GOING_AWAY, message=b"server shutdown")


# Cross-origin isolation: only isolated pages get the fine timer
# (performance.now() at 5 µs instead of 100 µs). The page loads nothing from
# other origins, so these headers restrict nothing we use.
ISOLATION_HEADERS = {
    "Cross-Origin-Opener-Policy": "same-origin",
    "Cross-Origin-Embedder-Policy": "require-corp",
}


async def add_isolation_headers(request: web.Request, response: web.StreamResponse) -> None:
    """Runs for every response (pages, static files, WebSocket upgrade)."""
    response.headers.update(ISOLATION_HEADERS)


async def status(request: web.Request) -> web.Response:
    """Number of registered peers (rejected `full` sockets don't count)."""
    return web.json_response({"peers": len(request.app[PEERS])})


async def index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(WEB_DIST / "index.html")


def make_app(profiles: dict[str, str] | None = None, current: str = "") -> web.Application:
    app = web.Application()
    app[PEERS] = []
    app[SOCKETS] = set()
    app[NETEM] = Netem(profiles, current) if profiles is not None else None
    app.on_shutdown.append(close_sockets)
    app.on_response_prepare.append(add_isolation_headers)
    app.router.add_get("/ws", ws_handler)
    app.router.add_get("/status", status)
    # The built app; missing until `npm run build` has run in web/.
    if WEB_DIST.is_dir():
        app.router.add_get("/", index)
        app.router.add_static("/", WEB_DIST)
    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="Signaling server for the 2-peer whiteboard.")
    parser.add_argument("--host", default="0.0.0.0", help="0.0.0.0 = all interfaces, incl. br0")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--profiles", type=json.loads,
                        help="manual mode: JSON object profile name -> netem args")
    parser.add_argument("--profile", default="",
                        help="manual mode: the profile already applied at start")
    args = parser.parse_args()
    if args.profiles is not None and args.profile not in args.profiles:
        sys.exit(f"--profile {args.profile!r} is not in --profiles")
    web.run_app(make_app(args.profiles, args.profile), host=args.host, port=args.port)


if __name__ == "__main__":
    main()
