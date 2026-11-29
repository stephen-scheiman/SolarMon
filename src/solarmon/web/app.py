"""FastAPI app: the dashboard page, a JSON snapshot, and a live WebSocket.

Runs inside `solarmon run`, in the same event loop as the UDP receiver and database
writer, and reads their live state directly.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from .view import LiveState, build_view

STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-cache"}


def create_app(live: LiveState, tick_s: float = 1.0) -> FastAPI:
    app = FastAPI(title="SolarMon", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def revalidate_static(request, call_next):
        # Browsers otherwise keep serving an old app.css/app.js after an update
        response = await call_next(request)
        if request.url.path.startswith("/static/"):
            response.headers.update(NO_CACHE)
        return response

    def now() -> datetime:
        return datetime.now(timezone.utc)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html", headers=NO_CACHE)

    @app.get("/api/live")
    async def live_snapshot() -> dict:
        return build_view(live, now(), include_trends=True)

    @app.websocket("/ws/live")
    async def live_socket(ws: WebSocket) -> None:
        await ws.accept()
        try:
            await ws.send_json(build_view(live, now(), include_trends=True))
            while True:
                await asyncio.sleep(tick_s)
                await ws.send_json(build_view(live, now()))
        except (WebSocketDisconnect, RuntimeError, ConnectionError):
            return

    return app


class EmbeddedServer(uvicorn.Server):
    """Uvicorn without its own signal handling: `solarmon run` owns Ctrl-C/SIGTERM and
    stops the server itself, so the database writer can flush first."""

    @contextlib.contextmanager
    def capture_signals(self):
        yield


def make_server(app: FastAPI, host: str, port: int) -> EmbeddedServer:
    config = uvicorn.Config(
        app, host=host, port=port, log_level="warning", access_log=False, lifespan="off",
        timeout_graceful_shutdown=2,  # don't let an open dashboard tab hold up shutdown
    )
    return EmbeddedServer(config)
