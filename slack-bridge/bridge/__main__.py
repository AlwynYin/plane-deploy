"""Entry point: python -m bridge"""
from __future__ import annotations

import asyncio
import logging
import socket
import sys

import uvicorn

from .config import ConfigError, load_settings
from .main import create_app


def listening_socket(port: int) -> socket.socket:
    """One socket on [::] that also accepts IPv4 (dual-stack).

    uvicorn/asyncio given host="::" set IPV6_V6ONLY and so listen on IPv6
    only; the service must be reachable both over an IPv6-only private
    network and over IPv4, so the socket is made here with V6ONLY off.
    Falls back to 0.0.0.0 on hosts without IPv6.
    """
    try:
        sock = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        sock.bind(("::", port))
    except OSError:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", port))
    return sock


def main() -> None:
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"plane-slack-bridge: {exc}", file=sys.stderr)
        raise SystemExit(2)
    logging.basicConfig(level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if settings.log_level != "DEBUG":
        logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per Plane request is noise
    app = create_app(settings)
    config = uvicorn.Config(app, log_level=settings.log_level.lower())
    sock = listening_socket(settings.port)
    logging.getLogger("bridge").info("listening on %s port %s", sock.getsockname()[0], settings.port)
    Server(config, app).run(sockets=[sock])


class Server(uvicorn.Server):
    """uvicorn waits for open requests before it runs the lifespan shutdown, so
    held feed long-polls are released as soon as the exit signal arrives."""

    def __init__(self, config: uvicorn.Config, app):
        super().__init__(config)
        self._app = app

    def handle_exit(self, sig, frame) -> None:
        feed = getattr(self._app.state, "feed", None)
        if feed is not None:
            try:  # a signal handler: hand the wake-up to the event loop
                asyncio.get_running_loop().call_soon_threadsafe(feed.hub.close)
            except RuntimeError:
                feed.hub.close()
        super().handle_exit(sig, frame)


if __name__ == "__main__":
    main()
