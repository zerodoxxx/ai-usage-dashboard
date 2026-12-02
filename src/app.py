"""FastAPI application for AI Tools Usage & Cost Visualizer."""

from __future__ import annotations

import asyncio
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any, NamedTuple

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter
from starlette.responses import Response

from src.parsers.aggregator import UsageCacheKey, get_tool_usage, usage_cache_key
from src.pricing import active_pricing_payload, pricing_metadata
from src.pricing import schedule_pricing_refresh as refresh_pricing  # Existing app-level test hook.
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


class _UsageResponse(NamedTuple):
    key: UsageCacheKey
    pricing_metadata: dict[str, Any]
    body: bytes


_UsageQuery = tuple[str, str, str | None, str | None]
_USAGE_RESPONSE_CACHE: OrderedDict[tuple[Any, ...], _UsageResponse] = OrderedDict()
_USAGE_RESPONSE_CACHE_LOCK = RLock()
_USAGE_RESPONSE_CACHE_LIMIT = 16
_USAGE_RESPONSE_CACHE_BYTES = 64 * 1024 * 1024
_USAGE_RESPONSE_JOBS: dict[tuple[Any, ...], Future[bytes]] = {}
_USAGE_REFRESH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage-refresh")
_USAGE_RESPONSE_JSON = TypeAdapter(dict[str, Any])
_DEFAULT_USAGE_TIME_RANGE = "30d"
_T3_AGY_SYNC_INTERVAL_SECONDS = 30


def _cache_usage_response(entry: _UsageResponse) -> None:
    view = entry.key.view
    with _USAGE_RESPONSE_CACHE_LOCK:
        _USAGE_RESPONSE_CACHE.pop(view, None)
        if len(entry.body) > _USAGE_RESPONSE_CACHE_BYTES:
            return

        _USAGE_RESPONSE_CACHE[view] = entry
        body_bytes = sum(len(item.body) for item in _USAGE_RESPONSE_CACHE.values())
        while len(_USAGE_RESPONSE_CACHE) > _USAGE_RESPONSE_CACHE_LIMIT or body_bytes > _USAGE_RESPONSE_CACHE_BYTES:
            # Prefer retaining views that are serving stale data during refresh.
            oldest = next(iter(_USAGE_RESPONSE_CACHE))
            victim = next(
                (key for key in _USAGE_RESPONSE_CACHE if key not in _USAGE_RESPONSE_JOBS),
                oldest,
            )
            body_bytes -= len(_USAGE_RESPONSE_CACHE.pop(victim).body)


def _build_usage_response(query: _UsageQuery, key: UsageCacheKey | None) -> bytes:
    tool, time_range, start, end = query
    payload = get_tool_usage(tool, time_range=time_range, start=start, end=end)
    # Aggregation can discover models and update the active rates.
    payload["pricing"] = active_pricing_payload(refresh=False)
    body = _USAGE_RESPONSE_JSON.dump_json(payload)
    store = payload.get("store", {})
    if key is not None and store.get("database_exists") and store.get("readable"):
        final_key = usage_cache_key(*query)
        if final_key is not None and final_key.view == key.view:
            # Use the discovered pricing revision. Keep the starting store
            # signature and minute so changes during aggregation are retried.
            entry = _UsageResponse(key._replace(pricing=final_key.pricing), payload["pricing"]["__meta__"], body)
            _cache_usage_response(entry)
    return body


def _run_usage_response_job(
    query: _UsageQuery, key: UsageCacheKey, job: Future[bytes], *, background: bool = False,
) -> None:
    try:
        try:
            # A queued refresh may start after another write or minute rollover.
            current_key = usage_cache_key(*query) if background else key
            if current_key is not None and current_key.view == key.view:
                key = current_key
            body = _build_usage_response(query, key)
        finally:
            with _USAGE_RESPONSE_CACHE_LOCK:
                del _USAGE_RESPONSE_JOBS[key.view]
    except BaseException as exc:
        if background:
            logger.exception("Usage cache refresh failed for tool=%s time_range=%s", *query[:2])
        job.set_exception(exc)
        if not isinstance(exc, Exception):
            raise
    else:
        job.set_result(body)


def _get_usage_response(tool: str, time_range: str, start: str | None = None, end: str | None = None) -> bytes:
    refresh_pricing()
    query = (tool, time_range, start, end)
    key = usage_cache_key(*query)
    if key is None:
        return _build_usage_response(query, key)

    # Provenance can change even when the pricing catalog version does not.
    metadata = pricing_metadata()
    with _USAGE_RESPONSE_CACHE_LOCK:
        cached = _USAGE_RESPONSE_CACHE.get(key.view)
        if cached is not None:
            _USAGE_RESPONSE_CACHE.move_to_end(key.view)
            if cached.key == key and cached.pricing_metadata == metadata:
                return cached.body
        job = _USAGE_RESPONSE_JOBS.get(key.view)
        start_job = job is None
        if job is None:
            job = Future()
            _USAGE_RESPONSE_JOBS[key.view] = job

    if cached is not None:
        if start_job:
            try:
                _USAGE_REFRESH_POOL.submit(_run_usage_response_job, query, key, job, background=True)
            except RuntimeError as exc:
                with _USAGE_RESPONSE_CACHE_LOCK:
                    del _USAGE_RESPONSE_JOBS[key.view]
                job.set_exception(exc)
                logger.exception("Could not schedule usage cache refresh for tool=%s time_range=%s", tool, time_range)
        return cached.body

    if start_job:
        _run_usage_response_job(query, key, job)
    return job.result()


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
    _get_usage_response("all", _DEFAULT_USAGE_TIME_RANGE)
    _get_usage_response("all", "all")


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
    response = await call_next(request)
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


@app.get("/api/usage", response_model=dict[str, Any])
def api_usage(
    tool: str = Query(
        default="all",
        description="Filter metrics by tool: 'all', 'codex', 'agy', 'antigravity', or 'claude-code'.",
    ),
    time_range: str = Query(
        default=_DEFAULT_USAGE_TIME_RANGE,
        description=(
            "Filter usage by time: '30d' (default), 'all', 'month', '7d', '24h', or 'custom'. "
            "Custom ranges require a start date and accept an optional end date (YYYY-MM-DD)."
        ),
    ),
    start: str | None = Query(
        default=None,
        description="Inclusive custom-range start date (YYYY-MM-DD, dashboard local time). Required when time_range=custom.",
    ),
    end: str | None = Query(
        default=None,
        description="Inclusive custom-range end date (YYYY-MM-DD, dashboard local time). Optional; defaults to the current instant when omitted.",
    ),
) -> Response:
    """Return real-time usage metrics, summaries, model breakdowns, timelines, and sessions."""
    try:
        return Response(_get_usage_response(tool, time_range, start, end), media_type="application/json")
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aggregating usage metrics: {e}")


@app.get("/api/pricing")
def api_pricing() -> dict[str, Any]:
    """Return active model rates ($/1M tokens) and provenance metadata."""
    refresh_pricing()
    return active_pricing_payload(refresh=False)


@app.get("/api/health")
def api_health() -> dict[str, str]:
    """Health check endpoint."""
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
