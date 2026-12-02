"""FastAPI application for AI Tools Usage & Cost Visualizer."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.responses import Response
from starlette.concurrency import run_in_threadpool

from src.parsers.aggregator import get_tool_usage, usage_cache_key
from src.pricing import active_pricing_payload, pricing_metadata, refresh_pricing
from src.t3_agy_usage import T3AntigravityCapture

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
_STATIC_ASSET_RE = re.compile(
    r'(?P<attr>src|href)="(?P<path>/static/[^"?#]+)(?:\?[^"]*)?"'
)
NO_STORE_HEADERS = {
    "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
    "Pragma": "no-cache",
    "Expires": "0",
}

_USAGE_RESPONSE_CACHE: OrderedDict[tuple[Any, ...], bytes] = OrderedDict()
_USAGE_RESPONSE_CACHE_LOCK = RLock()
_USAGE_RESPONSE_CACHE_LIMIT = 16
_T3_AGY_SYNC_INTERVAL_SECONDS = 30


def _usage_response_key(request: Request) -> tuple[Any, ...] | None:
    query = request.query_params
    key = usage_cache_key(query.get("tool", "all"), query.get("time_range", "all"), query.get("start"), query.get("end"))
    if key is None:
        return None
    # Provenance can change after a failed refresh even when rates do not.
    return (*key, json.dumps(pricing_metadata(), sort_keys=True))


async def _sync_t3_agy(capture: T3AntigravityCapture, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(capture.sync)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("T3 Code Antigravity usage sync failed: %s", exc)
        except Exception:
            logger.exception("T3 Code Antigravity usage sync crashed; retrying")
        try:
            await asyncio.wait_for(stop.wait(), timeout=_T3_AGY_SYNC_INTERVAL_SECONDS)
        except TimeoutError:
            continue


def _prewarm_usage_caches() -> None:
    # Same order as api_usage so the pricing revision matches the first request.
    refresh_pricing()
    get_tool_usage("all", time_range="all")


async def _prewarm_usage() -> None:
    try:
        await asyncio.to_thread(_prewarm_usage_caches)
    except Exception as exc:
        logger.warning("Usage cache prewarm failed: %s", exc)


@asynccontextmanager
async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
    stop = asyncio.Event()
    sync = asyncio.create_task(_sync_t3_agy(T3AntigravityCapture(), stop))
    prewarm: asyncio.Task[None] | None = None
    # Never awaited before yield: the cold store read must not delay serving.
    if os.environ.get("AI_USAGE_PREWARM", "1") != "0":
        prewarm = asyncio.create_task(_prewarm_usage())
    try:
        yield
    finally:
        stop.set()
        try:
            await sync
        except Exception:
            logger.exception("T3 Code Antigravity usage sync stopped with an error")
        if prewarm is not None and not prewarm.done():
            # The worker thread cannot be interrupted; cancelling only stops us waiting on it.
            prewarm.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await prewarm


app = FastAPI(
    title="AI Tools Usage & Cost Visualizer",
    version="1.0.0",
    description="Real-time usage telemetry, token auditing, and cost analysis dashboard for Codex, AGY, and Claude Code.",
    lifespan=_lifespan,
)

# Ensure static directory exists before mounting
STATIC_DIR.mkdir(parents=True, exist_ok=True)
TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _static_asset_version(url_path: str) -> str:
    """Return a filesystem mtime token for a /static/... URL."""
    relative = url_path.lstrip("/")
    candidate = (BASE_DIR / relative).resolve()
    try:
        candidate.relative_to(BASE_DIR.resolve())
    except ValueError:
        return "0"
    try:
        return str(candidate.stat().st_mtime_ns)
    except OSError:
        return "0"


def version_static_assets(html: str) -> str:
    """Pin local CSS/JS URLs to file mtime so browsers cannot keep a stale charts.js."""

    def replace(match: re.Match[str]) -> str:
        path = match.group("path")
        return f'{match.group("attr")}="{path}?v={_static_asset_version(path)}"'

    return _STATIC_ASSET_RE.sub(replace, html)


@app.middleware("http")
async def disable_browser_cache(request: Request, call_next) -> Response:
    """Never let the browser reuse HTML, JS, or API payloads across loads."""
    cache_key = None
    if request.method == "GET" and request.url.path == "/api/usage":
        # Refresh before looking up the key, just as the endpoint does. Network
        # I/O belongs on a worker thread; hits only check the in-memory TTL.
        await run_in_threadpool(refresh_pricing)
        try:
            cache_key = _usage_response_key(request)
        except ValueError:
            pass  # Let the endpoint return its existing validation response.
        if cache_key is not None:
            with _USAGE_RESPONSE_CACHE_LOCK:
                body = _USAGE_RESPONSE_CACHE.get(cache_key)
                if body is not None:
                    _USAGE_RESPONSE_CACHE.move_to_end(cache_key)
                    return Response(body, media_type="application/json", headers=dict(NO_STORE_HEADERS))

    response = await call_next(request)
    if cache_key is not None and response.status_code == 200:
        body = b"".join([chunk async for chunk in response.body_iterator])
        final_key = _usage_response_key(request)
        # Model discovery can change catalog revision/metadata. Store the bytes
        # under that final pricing key only if the DB stayed unchanged.
        store = json.loads(body).get("store", {})
        if (final_key is not None and cache_key[0] == final_key[0]
                and store.get("database_exists") and store.get("readable")):
            with _USAGE_RESPONSE_CACHE_LOCK:
                _USAGE_RESPONSE_CACHE[final_key] = body
                _USAGE_RESPONSE_CACHE.move_to_end(final_key)
                while len(_USAGE_RESPONSE_CACHE) > _USAGE_RESPONSE_CACHE_LIMIT:
                    _USAGE_RESPONSE_CACHE.popitem(last=False)
        response = Response(body, status_code=response.status_code, headers=dict(response.headers))
    for name, value in NO_STORE_HEADERS.items():
        response.headers[name] = value
    return response


@app.get("/", response_class=HTMLResponse)
def read_index() -> HTMLResponse:
    """Serve the primary single-page dashboard."""
    index_file = TEMPLATES_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Dashboard index.html not found.")
    html = version_static_assets(index_file.read_text(encoding="utf-8"))
    return HTMLResponse(html, headers=dict(NO_STORE_HEADERS))


@app.get("/api/usage")
def api_usage(
    tool: str = Query(
        default="all",
        description="Filter metrics by tool: 'all', 'codex', 'agy', 'antigravity', or 'claude-code'.",
    ),
    time_range: str = Query(
        default="all",
        description="Filter usage by time: 'all', 'month', '30d', '7d', '24h', or 'custom' (requires start; end is optional, YYYY-MM-DD).",
    ),
    start: str | None = Query(
        default=None,
        description="Inclusive custom-range start date (YYYY-MM-DD, dashboard local time). Required when time_range=custom.",
    ),
    end: str | None = Query(
        default=None,
        description="Inclusive custom-range end date (YYYY-MM-DD, dashboard local time). Optional; defaults to the current instant when omitted.",
    ),
) -> dict[str, Any]:
    """Return real-time usage metrics, summaries, model breakdowns, timelines, and sessions."""
    try:
        # Refresh before parsing so provider adapters and their snapshots use
        # the same active rates as the pricing endpoint.
        refresh_pricing()
        usage = get_tool_usage(tool, time_range=time_range, start=start, end=end)
        # The aggregator applies rates to models it discovers while parsing.
        # Include that exact active catalog with the usage response so clients
        # need one request and cost details stay aligned with the calculation.
        usage["pricing"] = active_pricing_payload(refresh=False)
        return usage
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aggregating usage metrics: {e}")


@app.get("/api/pricing")
def api_pricing() -> dict[str, Any]:
    """Return active model rates ($/1M tokens) and provenance metadata."""
    return active_pricing_payload()


@app.get("/api/health")
def api_health() -> dict[str, str]:
    """Health check endpoint."""
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
