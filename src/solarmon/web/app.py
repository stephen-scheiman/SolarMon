"""FastAPI app: the dashboard page, a JSON snapshot, and a live WebSocket.

Runs inside `solarmon run`, in the same event loop as the UDP receiver and database
writer, and reads their live state directly.
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn
import psycopg
from fastapi import FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from . import history as H
from .view import LiveState, build_view

STATIC = Path(__file__).parent / "static"
NO_CACHE = {"Cache-Control": "no-cache"}


def create_app(live: LiveState, tick_s: float = 1.0, db: dict | None = None) -> FastAPI:
    """`db` is the database connection info for the history screens (None: live view only)."""
    app = FastAPI(title="SolarMon", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    # The phone app polls /api/live over the VM's metered egress; JSON shrinks about 7x
    app.add_middleware(GZipMiddleware, minimum_size=1024)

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

    def need_db() -> dict:
        if db is None:
            raise HTTPException(503, "history needs the database (solarmon is running with --no-db)")
        return db

    def parse_time(s: str) -> datetime:
        try:
            v = datetime.fromisoformat(s)
        except ValueError:
            raise HTTPException(400, f"bad time: {s!r}") from None
        return v if v.tzinfo else v.astimezone()

    @app.get("/api/history")
    async def api_history(range: str = "24h", start: str | None = Query(None, alias="from"),
                          end: str | None = Query(None, alias="to")) -> dict:
        conninfo = need_db()
        if start:
            t0, t1 = parse_time(start), parse_time(end) if end else now()
        else:
            if range not in H.RANGES:
                raise HTTPException(400, f"range must be one of {', '.join(H.RANGES)}")
            t1 = now()
            t0 = t1 - timedelta(seconds=H.RANGES[range])
        if not t0 < t1 or (t1 - t0).days > 400:
            raise HTTPException(400, "range must be positive and at most 400 days")
        try:
            return await H.history(conninfo, live.settings, t0, t1)
        except psycopg.Error as e:
            raise HTTPException(503, f"database unavailable: {e}") from None

    @app.get("/api/weather")
    async def api_weather() -> dict:
        from .weather import live_weather

        try:
            wl = getattr(live.pipeline, "weatherlink", None)
            return await live_weather(need_db(), live.settings, now(), wl.stats.current if wl else None)
        except psycopg.Error as e:
            raise HTTPException(503, f"database unavailable: {e}") from None

    @app.get("/api/energy")
    async def api_energy(days: int = Query(30, ge=1, le=400)) -> dict:
        try:
            return await H.energy(need_db(), days)
        except psycopg.Error as e:
            raise HTTPException(503, f"database unavailable: {e}") from None

    @app.get("/api/events")
    async def api_events(limit: int = Query(100, ge=1, le=500), before_id: int | None = None,
                         group: str | None = None, severity: str | None = None, port: int | None = None,
                         q: str | None = None) -> dict:
        try:
            return await H.events(need_db(), limit, before_id, group, severity, port, q)
        except psycopg.Error as e:
            raise HTTPException(503, f"database unavailable: {e}") from None

    @app.post("/api/ingest")
    async def api_ingest(request: Request) -> dict:
        """Batches from a collector (`solarmon edge`). See ingest.py."""
        from ..ingest import IngestError

        ing = getattr(live.pipeline, "ingestor", None)
        if ing is None:
            raise HTTPException(404, "this server doesn't accept collectors ([ingest] tokens not set)")
        name = ing.authenticate(request.headers.get("authorization"))
        if name is None:
            raise HTTPException(401, "unknown collector token")
        try:
            body = await request.json()
        except ValueError:
            raise HTTPException(400, "bad batch: not JSON") from None
        if not isinstance(body, dict):
            raise HTTPException(400, "bad batch: expected an object")
        try:
            return ing.accept(name, body.get("items", []))
        except IngestError as e:
            raise HTTPException(400, f"bad batch: {e}") from None

    @app.get("/api/system")
    async def api_system() -> dict:
        from .system import system_info

        return await system_info(live, db)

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
