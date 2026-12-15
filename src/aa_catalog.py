"""Lazy Artificial Analysis v2 Free catalog client with private local cache."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Lock, RLock, Thread
from time import monotonic
from typing import Any, Mapping, NoReturn
from urllib.error import HTTPError
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

AA_API_URL = "https://artificialanalysis.ai/api/v2/language/models/free"
AA_ALLOWED_HOST = "artificialanalysis.ai"
AA_ALLOWED_PATH = "/api/v2/language/models/free"
AA_CACHE_TTL_SECONDS = 7 * 24 * 60 * 60
AA_REQUEST_TIMEOUT_SECONDS = 10
AA_FETCH_BUDGET_SECONDS = 8.0
AA_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
AA_MAX_PAGES = 50
AA_BASE_BACKOFF_SECONDS = 60
AA_MAX_BACKOFF_SECONDS = 3600
AA_MAX_RETRY_AFTER_SECONDS = 86400

_CACHE_ROW_KEYS = frozenset({"name", "slug", "cost_per_task"})
_VERSION_RE = re.compile(r"\d+(?:\.\d+)?")
_UNSET = object()

_LOGGER = logging.getLogger(__name__)
_STATE_LOCK = RLock()


@dataclass(frozen=True)
class Catalog:
    """Snapshot of Artificial Analysis free-tier task costs and fetch state."""

    status: str
    rows: tuple[dict[str, Any], ...] = ()
    version: str | None = None
    fetched_at: float | None = None


@dataclass(frozen=True)
class _CatalogData:
    rows: tuple[dict[str, Any], ...]
    version: str
    fetched_at: float


@dataclass
class _ClientState:
    refresh_lock: Lock = field(default_factory=Lock)
    refresh_thread: Thread | None = None
    refreshing: bool = False
    key_fingerprint: str | None = None
    catalog_data: _CatalogData | None = None
    failure_count: int = 0
    next_retry_at: float | None = None
    last_error_status: str | None = None


_STATES: dict[str, _ClientState] = {}


class _NoRedirectHandler(HTTPRedirectHandler):
    """Refuse HTTP redirects so x-api-key cannot leak to another destination."""

    def _refuse_redirect(self, req: Request, fp: Any, code: int, headers: Any) -> NoReturn:
        for hdrs in (req.headers, req.unredirected_hdrs):
            for key in [k for k in hdrs if k.casefold() == "x-api-key"]:
                hdrs.pop(key, None)
        raise HTTPError(req.full_url, code, f"Redirect refused ({code})", headers, fp)

    def redirect_request(
        self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str
    ) -> None:
        self._refuse_redirect(req, fp, code, headers)

    def http_error_302(self, req: Request, fp: Any, code: int, msg: str, headers: Any) -> Any:
        self._refuse_redirect(req, fp, code, headers)

    http_error_300 = http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


_NO_REDIRECT_OPENER = build_opener(_NoRedirectHandler())


def urlopen(request: Request, timeout: float = AA_REQUEST_TIMEOUT_SECONDS) -> Any:
    """Open an HTTP request with redirects disabled."""
    return _NO_REDIRECT_OPENER.open(request, timeout=timeout)


def _now_epoch() -> float:
    return datetime.now(timezone.utc).timestamp()


def aa_key_path() -> Path:
    """Return the local path where the optional AA API key is stored."""
    return Path.home() / ".config" / "ai-usage-dashboard" / "artificial-analysis.key"


def aa_cache_path() -> Path:
    """Return the private local cache path for AA task costs."""
    cache_root = os.environ.get("XDG_CACHE_HOME")
    base = Path(cache_root).expanduser() if cache_root else Path.home() / ".cache"
    return base / "ai-usage-dashboard" / "aa-task-costs.json"


def _read_api_key() -> str | None:
    try:
        path = aa_key_path()
        if not path.is_file():
            return None
        key = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return key if key and not any(ch in key for ch in ("\r", "\n", "\x00")) else None


def _to_catalog(status: str, data: _CatalogData | None = None) -> Catalog:
    if data is None:
        return Catalog(status=status)
    return Catalog(
        status=status,
        rows=tuple(dict(row) for row in data.rows),
        version=data.version,
        fetched_at=data.fetched_at,
    )


def _response_header(headers: Any, name: str) -> str | None:
    if headers is None:
        return None
    try:
        target = name.casefold()
        return next((str(v) for k, v in headers.items() if str(k).casefold() == target), None)
    except (AttributeError, TypeError):
        return None


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _parse_finite_float(value: Any, *, positive_only: bool = True) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        parsed = float(value)
    except OverflowError:
        return None
    if not math.isfinite(parsed):
        return None
    if parsed <= 0.0 if positive_only else parsed < 0.0:
        return None
    return parsed


def _parse_version(raw: Any) -> str:
    if _parse_finite_float(raw, positive_only=True) is not None:
        return str(raw)
    if isinstance(raw, str):
        stripped = raw.strip()
        if _VERSION_RE.fullmatch(stripped):
            try:
                num = float(stripped)
            except OverflowError:
                num = math.nan
            if math.isfinite(num) and num > 0.0:
                return stripped
    raise ValueError("Invalid intelligence_index_version")


def _validated_row(name: Any, slug: Any, total_cost: Any) -> dict[str, Any] | None:
    if not isinstance(name, str) or not name.strip() or not isinstance(slug, str) or not slug.strip():
        return None
    cost = _parse_finite_float(total_cost, positive_only=True)
    if cost is None:
        return None
    return {"name": name.strip(), "slug": slug.strip(), "cost_per_task": cost}


def _parse_row(item: Any) -> dict[str, Any] | None:
    if not isinstance(item, Mapping):
        return None
    cost_info = item.get("artificial_analysis_intelligence_index_cost")
    cost_per_task = cost_info.get("cost_per_task") if isinstance(cost_info, Mapping) else None
    if not isinstance(cost_per_task, Mapping):
        return None
    return _validated_row(item.get("name"), item.get("slug"), cost_per_task.get("total_cost"))


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_cache(path: Path) -> _CatalogData | None:
    try:
        st = path.stat()
        if not stat.S_ISREG(st.st_mode) or st.st_size <= 0 or st.st_size > AA_MAX_RESPONSE_BYTES:
            return None
        payload = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_reject_duplicate_json_keys)
        if not isinstance(payload, dict):
            return None
        schema_version = payload.get("schema_version")
        if not _is_strict_int(schema_version) or schema_version != 1:
            return None
        version = _parse_version(payload.get("version"))
        fetched_at = _parse_finite_float(payload.get("fetched_at"), positive_only=False)
        raw_rows = payload.get("rows")
        if fetched_at is None or not isinstance(raw_rows, list) or not raw_rows:
            return None

        rows: list[dict[str, Any]] = []
        for entry in raw_rows:
            if not isinstance(entry, dict) or set(entry.keys()) != _CACHE_ROW_KEYS:
                return None
            row = _validated_row(entry.get("name"), entry.get("slug"), entry.get("cost_per_task"))
            if row is None:
                return None
            rows.append(row)
        return _CatalogData(rows=tuple(rows), version=version, fetched_at=fetched_at)
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError, OverflowError, RecursionError, TypeError):
        return None


def _write_cache(path: Path, data: _CatalogData) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    payload = {
        "schema_version": 1,
        "version": data.version,
        "fetched_at": data.fetched_at,
        "rows": [dict(row) for row in data.rows],
    }
    temp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temp_name = handle.name
            json.dump(payload, handle, sort_keys=True)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, path)
    finally:
        if temp_name:
            try:
                Path(temp_name).unlink(missing_ok=True)
            except OSError:
                pass


def _validate_target_url(url: str) -> None:
    parsed = urlparse(url)
    if (
        parsed.scheme != "https"
        or parsed.hostname != AA_ALLOWED_HOST
        or parsed.port is not None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path != AA_ALLOWED_PATH
    ):
        raise ValueError("Artificial Analysis URL must stay on fixed HTTPS endpoint")


def _fetch_page(api_key: str, page: int, *, timeout: float) -> dict[str, Any]:
    url = f"{AA_API_URL}?page={page}"
    _validate_target_url(url)
    request = Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "ai-usage-dashboard/1.0"},
        method="GET",
    )
    # Keep API key unredirectable so urllib never forwards it across redirects.
    request.add_unredirected_header("x-api-key", api_key)

    with urlopen(request, timeout=timeout) as response:
        geturl = getattr(response, "geturl", None)
        if callable(geturl):
            _validate_target_url(str(geturl()))

        status_code = getattr(response, "status", None)
        if status_code is None and callable(getattr(response, "getcode", None)):
            try:
                status_code = response.getcode()
            except (AttributeError, OSError):
                status_code = None
        if isinstance(status_code, int) and 300 <= status_code < 400:
            raise ValueError(f"Unexpected redirect status: {status_code}")

        content_type = _response_header(getattr(response, "headers", None), "Content-Type")
        if content_type and "json" not in content_type.casefold():
            raise ValueError("Artificial Analysis response was not JSON")

        body = response.read(AA_MAX_RESPONSE_BYTES + 1)
        if len(body) > AA_MAX_RESPONSE_BYTES:
            raise ValueError("Artificial Analysis response exceeded size limit")

    payload = json.loads(body.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("Artificial Analysis response root must be a JSON object")
    return payload


def _fetch_all_pages(api_key: str) -> tuple[tuple[dict[str, Any], ...], str]:
    deadline = monotonic() + float(AA_FETCH_BUDGET_SECONDS)
    expected_version: str | None = None
    expected_total_pages: Any = _UNSET
    collected: list[dict[str, Any]] = []
    page = 1

    while page <= AA_MAX_PAGES:
        remaining = deadline - monotonic()
        if remaining <= 0.0:
            raise TimeoutError("Artificial Analysis fetch exceeded overall time budget")
        payload = _fetch_page(api_key, page, timeout=min(float(AA_REQUEST_TIMEOUT_SECONDS), remaining))
        if monotonic() > deadline:
            raise TimeoutError("Artificial Analysis fetch exceeded overall time budget")

        page_version = _parse_version(payload.get("intelligence_index_version"))
        if expected_version is None:
            expected_version = page_version
        elif page_version != expected_version:
            raise ValueError("Mismatched intelligence_index_version across pages")

        raw_data = payload.get("data")
        if not isinstance(raw_data, list):
            raise ValueError("Missing or invalid 'data' list")
        collected.extend(row for item in raw_data if (row := _parse_row(item)) is not None)

        pagination = payload.get("pagination")
        if not isinstance(pagination, Mapping):
            raise ValueError("Missing or invalid 'pagination' metadata")
        if "page" in pagination and (not _is_strict_int(pagination["page"]) or pagination["page"] != page):
            raise ValueError("Unexpected page number in pagination")

        total_pages = pagination.get("total_pages")
        if total_pages is not None:
            if not _is_strict_int(total_pages) or not (1 <= total_pages <= AA_MAX_PAGES) or page > total_pages:
                raise ValueError("Invalid total_pages in pagination")
        if expected_total_pages is _UNSET:
            expected_total_pages = total_pages
        elif total_pages != expected_total_pages:
            raise ValueError("Inconsistent total_pages across pages")

        has_more = pagination.get("has_more")
        if not isinstance(has_more, bool):
            raise ValueError("Missing or invalid has_more in pagination")
        if total_pages is not None and ((has_more and page >= total_pages) or (not has_more and page < total_pages)):
            raise ValueError("Inconsistent pagination metadata")
        if not has_more:
            break
        page += 1
        if page > AA_MAX_PAGES:
            raise ValueError("Pagination exceeded max page limit")

    if expected_version is None or not collected:
        raise ValueError("No usable catalog rows parsed")
    return tuple(collected), expected_version


def _parse_retry_after(headers: Any, now: float) -> float | None:
    raw = _response_header(headers, "Retry-After")
    if raw is None or not raw.strip():
        return None
    text = raw.strip()
    try:
        delay = float(text)
    except ValueError:
        try:
            retry_dt = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if retry_dt.tzinfo is None:
            retry_dt = retry_dt.replace(tzinfo=timezone.utc)
        delay = retry_dt.timestamp() - now
    return min(delay, float(AA_MAX_RETRY_AFTER_SECONDS)) if math.isfinite(delay) and delay > 0.0 else None


def _classify_error(exc: Exception, now: float) -> tuple[str, float | None]:
    if isinstance(exc, HTTPError):
        code = exc.code
        retry_after = _parse_retry_after(exc.headers, now) if code == 429 else None
        try:
            exc.close()
        except (AttributeError, OSError):
            pass
        if code in (401, 403):
            return "invalid_key", None
        if code == 429:
            return "rate_limited", retry_after
    return "unavailable", None


def _is_fresh(fetched_at: float, now: float) -> bool:
    return 0.0 <= (now - fetched_at) < float(AA_CACHE_TTL_SECONDS)


def _in_backoff(state: _ClientState, now: float) -> bool:
    return state.next_retry_at is not None and now < state.next_retry_at


def _fetch_and_publish(state: _ClientState, cache_path: Path, api_key: str) -> Catalog:
    try:
        rows, version = _fetch_all_pages(api_key)
        catalog_data = _CatalogData(rows=rows, version=version, fetched_at=_now_epoch())
        try:
            _write_cache(cache_path, catalog_data)
        except OSError:
            _LOGGER.warning("Failed to persist Artificial Analysis cache to disk")

        with _STATE_LOCK:
            state.catalog_data = catalog_data
            state.failure_count = 0
            state.next_retry_at = None
            state.last_error_status = None
            state.refreshing = False
        return _to_catalog("fresh", catalog_data)
    except Exception as exc:
        now = _now_epoch()
        error_status, retry_after = _classify_error(exc, now)
        _LOGGER.debug("Artificial Analysis fetch failed with status=%s", error_status)
        with _STATE_LOCK:
            if state.key_fingerprint == hashlib.sha256(api_key.encode("utf-8")).hexdigest():
                state.failure_count += 1
                state.last_error_status = error_status
                delay = (
                    retry_after
                    if retry_after is not None
                    else min(
                        float(AA_MAX_BACKOFF_SECONDS),
                        float(AA_BASE_BACKOFF_SECONDS) * (2 ** min(state.failure_count - 1, 6)),
                    )
                )
                state.next_retry_at = now + delay
            state.refreshing = False
            existing = state.catalog_data
        return _to_catalog("stale", existing) if existing is not None else Catalog(status=error_status)


def _background_refresh(state: _ClientState, cache_path: Path, api_key: str) -> None:
    try:
        with state.refresh_lock:
            with _STATE_LOCK:
                now = _now_epoch()
                existing = state.catalog_data
                if (existing is not None and _is_fresh(existing.fetched_at, now)) or _in_backoff(state, now):
                    state.refreshing = False
                    return
            _fetch_and_publish(state, cache_path, api_key)
    finally:
        with _STATE_LOCK:
            state.refreshing = False


def _maybe_start_background_refresh(
    state: _ClientState, cache_path: Path, api_key: str, now: float
) -> None:
    if _in_backoff(state, now) or state.refreshing or (
        state.refresh_thread is not None and state.refresh_thread.is_alive()
    ):
        return
    state.refreshing = True
    worker = Thread(
        target=_background_refresh,
        args=(state, cache_path, api_key),
        name="aa-catalog-refresh",
        daemon=True,
    )
    state.refresh_thread = worker
    try:
        worker.start()
    except RuntimeError:
        state.refreshing = False
        state.refresh_thread = None


def _cached_or_backoff_locked(
    state: _ClientState, cache_path: Path, api_key: str, *, spawn_refresh: bool
) -> Catalog | None:
    if state.catalog_data is None:
        state.catalog_data = _read_cache(cache_path)
    now = _now_epoch()
    if state.catalog_data is not None:
        if _is_fresh(state.catalog_data.fetched_at, now):
            return _to_catalog("fresh", state.catalog_data)
        if spawn_refresh:
            _maybe_start_background_refresh(state, cache_path, api_key, now)
        return _to_catalog("stale", state.catalog_data)
    if _in_backoff(state, now):
        return Catalog(status=state.last_error_status or "unavailable")
    return None


def get_catalog() -> Catalog:
    """Return Artificial Analysis free-tier task costs with 7-day caching."""
    api_key = _read_api_key()
    if api_key is None:
        return Catalog(status="unconfigured")

    key_fingerprint = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    cache_path = aa_cache_path()
    state_key = str(cache_path.resolve())

    with _STATE_LOCK:
        state = _STATES.setdefault(state_key, _ClientState())
        if state.key_fingerprint is not None and state.key_fingerprint != key_fingerprint:
            state.failure_count = 0
            state.next_retry_at = None
            state.last_error_status = None
        state.key_fingerprint = key_fingerprint
        if (ready := _cached_or_backoff_locked(state, cache_path, api_key, spawn_refresh=True)) is not None:
            return ready
        _maybe_start_background_refresh(state, cache_path, api_key, _now_epoch())
        worker = state.refresh_thread

    if worker is not None:
        worker.join(timeout=AA_FETCH_BUDGET_SECONDS)
    with _STATE_LOCK:
        ready = _cached_or_backoff_locked(state, cache_path, api_key, spawn_refresh=False)
        return ready if ready is not None else Catalog(status="unavailable")


def get_cached_catalog() -> Catalog:
    """Return the memory or disk cached catalog the same way get_catalog does, without any network access."""
    if _read_api_key() is None:
        return Catalog(status="unconfigured")
    cache_path = aa_cache_path()
    with _STATE_LOCK:
        state = _STATES.setdefault(str(cache_path.resolve()), _ClientState())
        if (ready := _cached_or_backoff_locked(state, cache_path, "", spawn_refresh=False)) is not None:
            return ready
    return Catalog(status="unavailable")


__all__ = [
    "AA_ALLOWED_HOST",
    "AA_API_URL",
    "AA_BASE_BACKOFF_SECONDS",
    "AA_CACHE_TTL_SECONDS",
    "AA_FETCH_BUDGET_SECONDS",
    "AA_MAX_BACKOFF_SECONDS",
    "AA_MAX_PAGES",
    "AA_MAX_RESPONSE_BYTES",
    "AA_MAX_RETRY_AFTER_SECONDS",
    "AA_REQUEST_TIMEOUT_SECONDS",
    "Catalog",
    "aa_cache_path",
    "aa_key_path",
    "get_cached_catalog",
    "get_catalog",
]
