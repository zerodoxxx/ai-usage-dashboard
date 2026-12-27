"""FastAPI application for AI Tools Usage & Cost Visualizer."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sqlite3
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager, suppress
from datetime import date, datetime, timezone
from pathlib import Path
from threading import RLock
from time import monotonic
from typing import Annotated, Any, Literal, NamedTuple

from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import TypeAdapter
from starlette.responses import Response

from src.parsers.aggregator import (
    UsageCacheKey,
    _hold_month_cache_write,
    get_tool_sessions,
    get_tool_usage,
    usage_cache_key,
)
from src.parsers.routing_query import query_routing_simulation
from src.parsers.routing_simulator import SimulationRole
from src.pricing import active_pricing_payload, load_local_pricing, pricing_metadata
from src.pricing import schedule_pricing_refresh as refresh_pricing  # Existing app-level test hook.
from src.t3_agy_usage import T3AntigravityCapture
from src.timezones import local_timezone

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


class _UsageBody(NamedTuple):
    body: bytes
    etag: str


class _UsageResponse(NamedTuple):
    key: UsageCacheKey
    pricing_metadata: dict[str, Any]
    body: bytes
    etag: str


_UsageQuery = tuple[str, str, str | None, str | None, bool, bool, bool, tuple[str, ...], bool]
_ALLOWED_DEFER_TOKENS = frozenset({"heatmap", "comparison", "session_groups"})
_USAGE_RESPONSE_CACHE: OrderedDict[tuple[Any, ...], _UsageResponse] = OrderedDict()
_USAGE_RESPONSE_CACHE_LOCK = RLock()
_USAGE_RESPONSE_CACHE_LIMIT = 16
_USAGE_RESPONSE_CACHE_BYTES = 64 * 1024 * 1024
_USAGE_RESPONSE_JOBS: dict[tuple[Any, ...], _UsageJob] = {}
_USAGE_BUILD_ATTEMPTS = 3
_USAGE_REFRESH_BACKOFF_SECONDS = 60.0
_USAGE_REFRESH_FAILURES: dict[tuple[Any, ...], float] = {}
_USAGE_REFRESH_POOL = ThreadPoolExecutor(max_workers=2, thread_name_prefix="usage-refresh")
_USAGE_RESPONSE_JSON = TypeAdapter(dict[str, Any])
_USAGE_ETAG_TAG_RE = re.compile(r'(?:W/)?("[^"]*")')
_DEFAULT_USAGE_TIME_RANGE = "30d"


def _usage_etag(body: bytes) -> str:
    """Strong validator for one serialized body; computed once when the body is built."""
    return f'"sha256-{hashlib.sha256(body).hexdigest()[:32]}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """Weak comparison of an If-None-Match header against one entity tag (RFC 9110 13.1.2)."""
    if if_none_match is None:
        return False
    if if_none_match.strip() == "*":
        return True
    # Tags are quoted and may contain commas, so match whole quoted strings instead of splitting.
    return etag in {match.group(1) for match in _USAGE_ETAG_TAG_RE.finditer(if_none_match)}


def _cache_usage_response(entry: _UsageResponse) -> None:
    view = entry.key.view
    with _USAGE_RESPONSE_CACHE_LOCK:
        # The prior entry must survive an oversize body so allow_stale polls still have a body to serve.
        if len(entry.body) > _USAGE_RESPONSE_CACHE_BYTES:
            return

        _USAGE_RESPONSE_CACHE.pop(view, None)
        _USAGE_RESPONSE_CACHE[view] = entry
        body_bytes = sum(len(item.body) for item in _USAGE_RESPONSE_CACHE.values())
        while len(_USAGE_RESPONSE_CACHE) > _USAGE_RESPONSE_CACHE_LIMIT or body_bytes > _USAGE_RESPONSE_CACHE_BYTES:
            # Prefer retaining views that are serving stale data during refresh.
            oldest = next(key for key in _USAGE_RESPONSE_CACHE if key != view)
            victim = next(
                (key for key in _USAGE_RESPONSE_CACHE if key != view and key not in _USAGE_RESPONSE_JOBS),
                oldest,
            )
            body_bytes -= len(_USAGE_RESPONSE_CACHE.pop(victim).body)


class _RevisionChanged(Exception):
    """The store or pricing changed while a response was being built; retry."""


def _pricing_provenance(metadata: dict[str, Any] | None = None) -> dict[str, Any]:
    """Pricing source details, without the per-model rates that discovery updates."""
    meta = pricing_metadata() if metadata is None else metadata
    return {name: value for name, value in meta.items() if name != "models"}


class _UsageJob(Future):
    """Single-flight rebuild of one view, tagged with the inputs it is building."""

    def __init__(self, key: UsageCacheKey, provenance: dict[str, Any]) -> None:
        super().__init__()
        self.key = key
        self.provenance = provenance


def _same_revision(
    left: UsageCacheKey, left_provenance: dict[str, Any], right: UsageCacheKey, right_provenance: dict[str, Any],
) -> bool:
    """Whether two snapshots describe the same store and pricing revision.

    The minute is excluded: time-dependent parts were computed during the build.
    The local calendar day is included: a request after local midnight (or a month
    boundary) must not reuse a body whose period was computed before it.
    A catalog version bump alone is the aggregation discovering models used
    locally, which it prices consistently. A change of pricing provenance (a
    refresh) or of the store signature (including the WAL) is a real revision change.
    """
    return (
        left.store == right.store
        and left_provenance == right_provenance
        and _local_date(left) == _local_date(right)
    )


def _local_date(key: UsageCacheKey) -> date:
    """Dashboard-local calendar day of a key; day and month rollovers change period bodies."""
    return datetime.fromtimestamp(key.minute * 60, tz=local_timezone()).date()


def _staging_enabled() -> bool:
    return os.environ.get("AI_USAGE_STAGED", "1") != "0"


def _normalize_defer_tokens(defer: Iterable[str]) -> tuple[str, ...]:
    if isinstance(defer, (str, bytes)):
        raise ValueError(
            f"Unsupported defer argument: {defer!r}. "
            "Expected an iterable of 'comparison', 'heatmap', or 'session_groups'."
        )
    tokens = {str(item) for item in defer}
    unknown = sorted(tokens - _ALLOWED_DEFER_TOKENS)
    if unknown:
        allowed = ", ".join(sorted(_ALLOWED_DEFER_TOKENS))
        raise ValueError(f"Unsupported defer value: {unknown[0]!r}. Expected one of: {allowed}.")
    return tuple(sorted(tokens))


def _parse_defer_query(raw: Any) -> tuple[str, ...]:
    if not isinstance(raw, str) or not raw:
        return ()
    tokens = {part.strip() for part in raw.split(",") if part.strip()}
    unknown = sorted(tokens - _ALLOWED_DEFER_TOKENS)
    if unknown:
        allowed = ", ".join(sorted(_ALLOWED_DEFER_TOKENS))
        raise ValueError(f"Unsupported defer value: {unknown[0]!r}. Expected one of: {allowed}.")
    return tuple(sorted(tokens))


def _usage_response_key(query: _UsageQuery, *, check_health: bool = True) -> UsageCacheKey | None:
    tool, time_range, start, end, include_sessions, include_window_bounds, include_cost_breakdown, defer, bill_only = query
    key = usage_cache_key(
        tool, time_range, start, end, include_sessions=include_sessions,
        include_window_bounds=include_window_bounds, check_health=check_health,
    )
    if key is None:
        return None
    extra: list[Any] = []
    if include_cost_breakdown:
        extra.append("cost_breakdown")
    if defer:
        extra.append(("defer", defer))
    if bill_only:
        extra.append("bill")
    if extra:
        return key._replace(view=(*key.view, *extra))
    return key


def _build_usage_response(
    query: _UsageQuery, key: UsageCacheKey | None, provenance: dict[str, Any] | None = None,
    *, final_attempt: bool = False,
) -> tuple[_UsageBody, _UsageResponse | None, bool]:
    """Build one response; the entry is None when it must not be cached.

    The final flag reports whether the build is eligible for disk persistence.
    When the store or pricing moved during the build this raises _RevisionChanged,
    except on the final attempt: under sustained writes a rebuild may never see a
    quiet store, so the self-consistent snapshot is returned and cached under its
    start key, which no longer matches the current key (polls may serve it; the
    next fresh request rebuilds).
    """
    tool, time_range, start, end, include_sessions, include_window_bounds, include_cost_breakdown, defer, bill_only = query
    breakdown_options = {"include_cost_breakdown": True} if include_cost_breakdown else {}
    defer_options = {"defer": defer} if defer else {}
    payload = get_tool_usage(
        tool, time_range=time_range, start=start, end=end, include_sessions=include_sessions,
        **breakdown_options, **defer_options, **({"_bill_only": True, "_include_landing": True} if bill_only else {}),
    )
    # Aggregation can discover models and update the active rates.
    pricing = active_pricing_payload(refresh=False)
    if not bill_only:
        payload["pricing"] = pricing
    if not include_window_bounds:
        payload["analytics"] = {
            name: value for name, value in payload["analytics"].items()
            if name not in {"window_start", "window_end"}
        }
    body = _USAGE_RESPONSE_JSON.dump_json(payload)
    usage = _UsageBody(body, _usage_etag(body))
    store = payload.get("store", {})
    if key is None or provenance is None or not (store.get("database_exists") and store.get("readable")):
        return usage, None, False
    final_key = _usage_response_key(query, check_health=False)
    if final_key is None or final_key.view != key.view:
        return usage, None, False
    stable = _same_revision(
        key, provenance, final_key, _pricing_provenance(pricing["__meta__"]),
    )
    if not final_attempt and not stable:
        raise _RevisionChanged
    # Use the discovered pricing version; keep the starting store and minute.
    entry = _UsageResponse(key._replace(pricing=final_key.pricing), pricing["__meta__"], body, usage.etag)
    return usage, entry, stable


def _build_stable_usage_response(
    query: _UsageQuery, key: UsageCacheKey, job: _UsageJob, *, background: bool,
) -> tuple[_UsageBody, _UsageResponse | None, bool]:
    for attempt in range(_USAGE_BUILD_ATTEMPTS):
        # A queued refresh may start after another write or minute rollover, and
        # a retry must start from the revision that invalidated the last build.
        if attempt or background:
            current_key = _usage_response_key(query)
            if current_key is None:
                return _build_usage_response(query, None)
            if current_key.view == key.view:
                key = current_key
        job.key = key
        job.provenance = provenance = _pricing_provenance()
        try:
            return _build_usage_response(
                query, key, provenance, final_attempt=attempt == _USAGE_BUILD_ATTEMPTS - 1,
            )
        except _RevisionChanged:
            continue
    raise AssertionError("unreachable: the final attempt always returns")


def _finish_usage_job(view: tuple[Any, ...], entry: _UsageResponse | None = None) -> bool:
    # Publish and release the slot together so waiters always observe completion.
    with _USAGE_RESPONSE_CACHE_LOCK:
        _USAGE_RESPONSE_JOBS.pop(view, None)
        if entry is not None:
            _USAGE_REFRESH_FAILURES.pop(view, None)
            try:
                _cache_usage_response(entry)
            except Exception:
                logger.exception("Could not cache the usage response; serving it uncached")
            return _USAGE_RESPONSE_CACHE.get(view) is entry
    return False


def _note_refresh_failure(view: tuple[Any, ...]) -> None:
    with _USAGE_RESPONSE_CACHE_LOCK:
        now = monotonic()
        for stale in [v for v, at in _USAGE_REFRESH_FAILURES.items() if now - at >= _USAGE_REFRESH_BACKOFF_SECONDS]:
            del _USAGE_REFRESH_FAILURES[stale]
        _USAGE_REFRESH_FAILURES[view] = now


def _in_refresh_backoff(view: tuple[Any, ...]) -> bool:
    failed_at = _USAGE_REFRESH_FAILURES.get(view)
    return failed_at is not None and monotonic() - failed_at < _USAGE_REFRESH_BACKOFF_SECONDS


def _run_usage_response_job(
    query: _UsageQuery, key: UsageCacheKey, job: _UsageJob, *, background: bool = False,
) -> None:
    view = key.view
    body = entry = failure = None
    month_write = None
    published = False
    try:
        with _hold_month_cache_write() as pending:
            body, entry, stable = _build_stable_usage_response(query, key, job, background=background)
            if stable and pending:
                month_write = pending.pop()
    except BaseException as exc:
        failure = exc
    try:
        published = _finish_usage_job(view, entry)
    except BaseException as exc:
        failure = failure or exc
    finally:
        # Waiters must always observe completion, whatever happens below.
        try:
            if failure is not None and background:
                logger.error(
                    "Usage cache refresh failed for tool=%s time_range=%s", *query[:2], exc_info=failure,
                )
                _note_refresh_failure(view)
        finally:
            if failure is None:
                job.set_result(body)
            else:
                job.set_exception(failure)
    if month_write is not None:
        if failure is None and published:
            month_write.enqueue()
        else:
            month_write.discard()
    if failure is not None and not isinstance(failure, Exception):
        raise failure


def _get_usage_response(
    tool: str, time_range: str, start: str | None = None, end: str | None = None,
    *, allow_stale: bool = False, include_sessions: bool = True, include_window_bounds: bool = True,
    include_cost_breakdown: bool = False, defer: Iterable[str] = (), bill_only: bool = False,
) -> bytes:
    """Return the serialized usage response; see ``_get_usage_body``."""
    return _get_usage_body(
        tool, time_range, start, end, allow_stale=allow_stale, include_sessions=include_sessions,
        include_window_bounds=include_window_bounds, include_cost_breakdown=include_cost_breakdown,
        defer=defer, bill_only=bill_only,
    ).body


def _get_usage_body(
    tool: str, time_range: str, start: str | None = None, end: str | None = None,
    *, allow_stale: bool = False, include_sessions: bool = True, include_window_bounds: bool = True,
    include_cost_breakdown: bool = False, defer: Iterable[str] = (), bill_only: bool = False,
) -> _UsageBody:
    """Return the serialized usage response together with its ETag.

    Only ``allow_stale`` callers (automatic polls) may receive a previously
    validated body while one background rebuild runs. Everyone else waits for
    data computed against the current store and pricing revision. A rebuild
    that fails in the background is not retried for polls for a minute.
    ``include_sessions=False`` serves the summary view, cached separately.
    The ETag always describes the returned body, including a stale one.
    """
    refresh_pricing()
    normalized_defer = _normalize_defer_tokens(defer) if _staging_enabled() else ()
    query = (
        tool, time_range, start, end, include_sessions, include_window_bounds,
        include_cost_breakdown, normalized_defer, bill_only,
    )
    for waits_left in (1, 0):
        key = _usage_response_key(query)
        if key is None:
            with _hold_month_cache_write():
                return _build_usage_response(query, None)[0]

        # Provenance can change even when the pricing catalog version does not.
        metadata = pricing_metadata()
        with _USAGE_RESPONSE_CACHE_LOCK:
            cached = _USAGE_RESPONSE_CACHE.get(key.view)
            if cached is not None:
                _USAGE_RESPONSE_CACHE.move_to_end(key.view)
                if cached.key == key and cached.pricing_metadata == metadata:
                    return _UsageBody(cached.body, cached.etag)
            job = _USAGE_RESPONSE_JOBS.get(key.view)
            if allow_stale and cached is not None and job is None and _in_refresh_backoff(key.view):
                return _UsageBody(cached.body, cached.etag)
            start_job = job is None
            if job is None:
                job = _USAGE_RESPONSE_JOBS[key.view] = _UsageJob(key, _pricing_provenance(metadata))

        if allow_stale and cached is not None:
            if start_job:
                try:
                    _USAGE_REFRESH_POOL.submit(_run_usage_response_job, query, key, job, background=True)
                except RuntimeError as exc:
                    _finish_usage_job(key.view)
                    _note_refresh_failure(key.view)
                    job.set_exception(exc)
                    logger.exception("Could not schedule usage cache refresh for tool=%s time_range=%s", tool, time_range)
            return _UsageBody(cached.body, cached.etag)

        if start_job:
            _run_usage_response_job(query, key, job)
            return job.result()
        body = job.result()
        # A job already running may have started before this request's revision.
        # Wait for one newer build at most; under sustained writes accept the snapshot.
        if not waits_left or _same_revision(job.key, job.provenance, key, _pricing_provenance(metadata)):
            return body
    raise AssertionError("unreachable: the last wait returns")


async def _sync_t3_agy(capture: T3AntigravityCapture, stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(capture.sync)
        except (OSError, sqlite3.Error) as exc:
            logger.warning("T3 Code Antigravity usage sync failed: %s", exc)
        except Exception:
            logger.exception("T3 Code Antigravity usage sync crashed; retrying")
        try:
            await asyncio.wait_for(stop.wait(), timeout=capture.next_sync_delay_seconds)
        except TimeoutError:
            continue


def _prewarm_usage_caches() -> None:
    # Match the dashboard's initial month bill view; the API default is 30 days.
    defer_options = {"defer": ("comparison", "heatmap", "session_groups")} if _staging_enabled() else {}
    _get_usage_response(
        "all", "month", include_sessions=False, include_window_bounds=False,
        include_cost_breakdown=True, bill_only=_staging_enabled(), **defer_options,
    )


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
            "Filter usage by time: '30d' (default), 'all', 'month', 'today', '7d', '24h', or 'custom'. "
            "'today' covers local midnight to now in the dashboard's timezone. "
            "'24h' covers the last 24 hours. "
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
    allow_stale: bool = Query(
        default=False,
        description=(
            "Automatic polls set this to accept the last validated response while one background rebuild runs. "
            "Initial loads, manual refreshes and filter changes omit it and wait for current data."
        ),
    ),
    view: Literal["full", "summary", "bill"] = Query(
        default="full",
        description=(
            "'full' includes the session rows; 'summary' omits them and returns per-tool costs "
            "in their place. 'bill' returns the default month bill figures. "
            "Page sessions with /api/usage/sessions."
        ),
    ),
    include_window_bounds: bool = Query(
        default=True,
        description="Include the exact analytics window_start and window_end timestamps.",
    ),
    include_cost_breakdown: bool = Query(default=False, include_in_schema=False),
    defer: str = Query(default="", include_in_schema=False),
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    """Return real-time usage metrics, summaries, model breakdowns, timelines, and sessions."""
    try:
        staged = _staging_enabled()
        if view == "bill" and (tool != "all" or time_range != "month" or start is not None or end is not None):
            raise ValueError("The bill view is available only for the all-tools month without custom dates.")
        if view == "bill":
            include_window_bounds = False
            include_cost_breakdown = True
            defer = "heatmap,comparison,session_groups" if staged else ""
        breakdown_options = {"include_cost_breakdown": True} if include_cost_breakdown else {}
        normalized_defer = _parse_defer_query(defer) if staged else ()
        defer_options = {"defer": normalized_defer} if normalized_defer else {}
        usage = _get_usage_body(
            tool, time_range, start, end, allow_stale=allow_stale, include_sessions=view == "full",
            include_window_bounds=include_window_bounds,
            **breakdown_options, **defer_options, **({"bill_only": True} if view == "bill" and staged else {}),
        )
        if _etag_matches(if_none_match, usage.etag):
            return Response(status_code=304, headers={"ETag": usage.etag})
        return Response(usage.body, media_type="application/json", headers={"ETag": usage.etag})
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error aggregating usage metrics: {e}")


@app.get("/api/usage/sessions", response_model=dict[str, Any])
def api_usage_sessions(
    tool: str = Query(
        default="all",
        description="Filter sessions by tool: 'all', 'codex', 'agy', 'antigravity', or 'claude-code'.",
    ),
    time_range: str = Query(
        default=_DEFAULT_USAGE_TIME_RANGE,
        description="Filter sessions by time, using the same values as /api/usage.",
    ),
    start: str | None = Query(
        default=None,
        description="Inclusive custom-range start date (YYYY-MM-DD, dashboard local time). Required when time_range=custom.",
    ),
    end: str | None = Query(
        default=None,
        description="Inclusive custom-range end date (YYYY-MM-DD, dashboard local time). Optional; defaults to the current instant when omitted.",
    ),
    q: str = Query(
        default="",
        description="Case-insensitive words matched in any order against the same session's title, model, tool, and id.",
    ),
    offset: int = Query(default=0, ge=0, description="Number of matching sessions to skip."),
    limit: int = Query(default=100, ge=1, le=100, description="Maximum sessions to return."),
    grouped: bool = Query(default=False, description="Roll up linked subagents under their driver before pagination."),
    include_children: bool = Query(default=False, description="Include individual child sessions in grouped results."),
) -> Response:
    """Return one page of sessions, searched and sorted across the whole store."""
    try:
        refresh_pricing()
        payload = get_tool_sessions(
            tool, time_range=time_range, start=start, end=end, q=q, offset=offset, limit=limit, grouped=grouped,
            include_children=include_children,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading sessions: {e}")
    return Response(_USAGE_RESPONSE_JSON.dump_json(payload), media_type="application/json")


@app.get("/api/routing-simulation", response_model=dict[str, Any])
def api_routing_simulation(
    request: Request,
    tool: str = Query(
        default="all",
        description="Filter usage by tool: 'all', 'codex', 'agy', 'antigravity', or 'claude-code'.",
    ),
    time_range: str = Query(
        default=_DEFAULT_USAGE_TIME_RANGE,
        description="Filter usage by time, using the same values as /api/usage.",
    ),
    start: str | None = Query(
        default=None,
        description="Inclusive custom-range start date (YYYY-MM-DD, dashboard local time). Required when time_range=custom.",
    ),
    end: str | None = Query(
        default=None,
        description="Inclusive custom-range end date (YYYY-MM-DD, dashboard local time). Optional; defaults to the current instant when omitted.",
    ),
    source_model: str | None = Query(
        default=None,
        description="Observed source model to route away from. Omit scenario parameters to list simulation options.",
    ),
    destination_model: str | None = Query(
        default=None,
        description="Priced destination model to route matched usage onto.",
    ),
    role: SimulationRole | None = Query(
        default=None,
        description="Session role filter for a simulation scenario: 'all', 'driver', or 'subagent'.",
    ),
    source_provider: str | None = Query(
        default=None,
        description="Optional provider constraint for disambiguating source_model.",
    ),
    destination_provider: str | None = Query(
        default=None,
        description="Optional provider constraint for disambiguating destination_model.",
    ),
    capability: bool = Query(default=False),
    source_effort: Literal["low", "medium", "high", "xhigh", "max", "non-reasoning"] | None = Query(default=None),
    destination_effort: Literal["low", "medium", "high", "xhigh", "max", "non-reasoning"] | None = Query(default=None),
    frontiercode_weight: int | None = Query(default=None, ge=0, le=100),
) -> Response:
    """List routing simulation options or run a counterfactual routing scenario."""
    try:
        if capability:
            allowed = {
                "tool", "time_range", "start", "end", "source_model", "destination_model", "role",
                "source_provider", "destination_provider", "capability", "source_effort",
                "destination_effort", "frontiercode_weight",
            }
            unknown = set(request.query_params) - allowed
            if unknown:
                raise ValueError(f"Unsupported query parameters: {', '.join(sorted(unknown))}.")
        elif any(name in request.query_params for name in ("source_effort", "destination_effort", "frontiercode_weight")):
            raise ValueError("Effort and weight parameters require capability=true.")
        if capability:
            load_local_pricing()
        else:
            refresh_pricing()
        payload = query_routing_simulation(
            tool,
            time_range=time_range,
            start=start,
            end=end,
            source_model=source_model,
            destination_model=destination_model,
            role=role,
            source_provider=source_provider,
            destination_provider=destination_provider,
            **({"capability": True, "source_effort": source_effort, "destination_effort": destination_effort,
                "frontiercode_weight": frontiercode_weight} if capability else {}),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error running routing simulation: {e}")
    return Response(_USAGE_RESPONSE_JSON.dump_json(payload), media_type="application/json")


@app.get("/api/pricing")
def api_pricing() -> dict[str, Any]:
    """Return active model rates ($/1M tokens) and provenance metadata."""
    try:
        refresh_pricing()
        return active_pricing_payload(refresh=False)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error loading pricing: {e}")


@app.get("/api/health")
def api_health() -> dict[str, str]:
    """Health check endpoint."""
    return {
        "status": "ok",
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
