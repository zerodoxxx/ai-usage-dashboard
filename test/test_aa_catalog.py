"""Deterministic unit tests for Artificial Analysis v2 Free catalog client and cache."""

from __future__ import annotations

import json
import logging
import stat
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.message import Message
from email.utils import format_datetime
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, Request, build_opener

import pytest

import src.aa_catalog as aa_catalog
from src.aa_catalog import (
    AA_API_URL,
    AA_BASE_BACKOFF_SECONDS,
    AA_CACHE_TTL_SECONDS,
    AA_FETCH_BUDGET_SECONDS,
    AA_MAX_PAGES,
    AA_MAX_RESPONSE_BYTES,
    Catalog,
    aa_cache_path,
    aa_key_path,
    get_cached_catalog,
    get_catalog,
)


class _FakeResponse:
    """Minimal HTTP response double compatible with urllib response usage."""

    def __init__(
        self,
        payload: dict[str, Any] | list[Any] | bytes | str,
        *,
        url: str = f"{AA_API_URL}?page=1",
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        self._body = (
            payload if isinstance(payload, bytes)
            else payload.encode("utf-8") if isinstance(payload, str)
            else json.dumps(payload, allow_nan=True).encode("utf-8")
        )
        self._url, self.status = url, status
        msg = Message()
        for k, v in ({"Content-Type": "application/json"} if headers is None else headers).items():
            msg[k] = v
        self.headers = msg

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *_args: Any) -> bool:
        return False

    def geturl(self) -> str:
        return self._url

    def getcode(self) -> int:
        return self.status

    def info(self) -> Message:
        return self.headers

    def read(self, amt: int = -1) -> bytes:
        return self._body if amt is None or amt < 0 else self._body[:amt]

    def close(self) -> None:
        pass


class _ClockController:
    """Mutable deterministic UTC and monotonic clock for aa_catalog tests."""

    def __init__(self, initial_epoch: float = 1_760_000_000.0) -> None:
        self.epoch = initial_epoch
        self.mono = 1000.0

    def advance(self, seconds: float) -> float:
        self.epoch += seconds
        self.mono += seconds
        return self.epoch

    def make_datetime_cls(self) -> type[datetime]:
        clock = self

        class MockDateTime(datetime):
            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                dt = datetime.fromtimestamp(clock.epoch, tz=timezone.utc)
                return dt.astimezone(tz) if tz is not None else dt.replace(tzinfo=None)

        return MockDateTime


def _write_key(key: str = "test-aa-key-not-real") -> Path:
    path = aa_key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(key, encoding="utf-8")
    return path


def _write_cache(payload: dict[str, Any] | str) -> Path:
    path = aa_cache_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload if isinstance(payload, str) else json.dumps(payload), encoding="utf-8")
    return path


def _cache_payload(
    *, version: Any = "5", fetched_at: float = 100.0, rows: list[dict[str, Any]] | None = None
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "version": version,
        "fetched_at": fetched_at,
        "rows": rows if rows is not None else [{"name": "Cached Model", "slug": "cached-model", "cost_per_task": 4.2}],
    }


def _make_row(name: str, slug: str, total_cost: Any) -> dict[str, Any]:
    return {
        "name": name,
        "slug": slug,
        "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": total_cost}},
    }


def _make_page(
    *,
    version: Any = 5,
    page: int = 1,
    total_pages: int | None = 1,
    has_more: bool = False,
    data: list[Any] | None = None,
) -> dict[str, Any]:
    pagination: dict[str, Any] = {"page": page, "has_more": has_more}
    if total_pages is not None:
        pagination["total_pages"] = total_pages
    return {
        "intelligence_index_version": version,
        "pagination": pagination,
        "data": data if data is not None else [_make_row("GLM-5.3 (Max)", "glm-5-3", 5.01)],
    }


def _http_error(url: str, code: int, headers: dict[str, str] | None = None, body: bytes = b"") -> HTTPError:
    return HTTPError(url, code, f"HTTP {code}", headers or {}, BytesIO(body))


def _wait_for_background_refresh() -> None:
    for state in list(aa_catalog._STATES.values()):
        worker = getattr(state, "refresh_thread", None)
        if worker is not None and worker.is_alive():
            worker.join(timeout=5)
            assert not worker.is_alive()


@pytest.fixture(autouse=True)
def isolate_aa_catalog(monkeypatch: pytest.MonkeyPatch):
    """Forbid accidental real network calls and clean up any background threads."""
    clock = _ClockController()
    monkeypatch.setattr(
        aa_catalog,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("Real network access is forbidden")),
    )
    monkeypatch.setattr(aa_catalog, "datetime", clock.make_datetime_cls())
    monkeypatch.setattr(aa_catalog, "monotonic", lambda: clock.mono)
    yield clock
    _wait_for_background_refresh()
    aa_catalog._STATES.clear()


def test_catalog_dataclass_is_frozen_with_defaults() -> None:
    empty = Catalog(status="unconfigured")
    assert empty == Catalog(status="unconfigured", rows=(), version=None, fetched_at=None)
    with pytest.raises(AttributeError):
        empty.status = "fresh"  # type: ignore[misc]


def test_missing_or_blank_key_returns_unconfigured_without_network_or_cache(
    isolate_aa_catalog: _ClockController,
) -> None:
    _write_cache(_cache_payload(fetched_at=isolate_aa_catalog.epoch))
    assert get_catalog() == Catalog(status="unconfigured")

    aa_cache_path().unlink()
    _write_key("   \n\t  ")
    assert get_catalog() == Catalog(status="unconfigured")
    assert not aa_cache_path().exists()


def test_paginated_fetch_parses_valid_rows_skips_invalid_and_writes_private_cache(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_key = "aa-fake-key-123456"
    _write_key(f"  {fake_key}\n")
    seen_requests: list[tuple[str, str, dict[str, str]]] = []
    pages = {
        f"{AA_API_URL}?page=1": _make_page(
            version=5,
            page=1,
            total_pages=2,
            has_more=True,
            data=[
                _make_row("GLM-5.3 (Max)", "glm-5-3", 5.01),
                {"name": "Unpriced", "slug": "unpriced", "artificial_analysis_intelligence_index_cost": None},
                {"name": "No Total", "slug": "no-total", "artificial_analysis_intelligence_index_cost": {"cost_per_task": {}}},
                _make_row("Zero", "zero", 0),
                _make_row("Neg", "neg", -2.5),
                _make_row("Bool", "bool", True),
                _make_row("Str", "str", "3.2"),
                _make_row("NaN", "nan", float("nan")),
                _make_row("Inf", "inf", float("inf")),
                _make_row("", "empty-name", 1.0),
                _make_row("Empty Slug", "", 1.0),
                "not-a-dict",
            ],
        ),
        f"{AA_API_URL}?page=2": _make_page(
            version=5, page=2, total_pages=2, has_more=False, data=[_make_row("DeepSeek Free", "deepseek-free", 2)]
        ),
    }

    def mock_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        assert timeout > 0
        seen_requests.append((request.get_method(), request.full_url, dict(request.header_items())))
        return _FakeResponse(pages[request.full_url], url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", mock_urlopen)

    catalog = get_catalog()
    assert catalog.status == "fresh"
    assert catalog.version == "5"
    assert catalog.fetched_at == isolate_aa_catalog.epoch
    assert catalog.rows == (
        {"name": "GLM-5.3 (Max)", "slug": "glm-5-3", "cost_per_task": 5.01},
        {"name": "DeepSeek Free", "slug": "deepseek-free", "cost_per_task": 2.0},
    )
    assert isinstance(catalog.rows[1]["cost_per_task"], float)
    assert [(m, u) for m, u, _ in seen_requests] == [("GET", f"{AA_API_URL}?page=1"), ("GET", f"{AA_API_URL}?page=2")]
    assert {k.casefold(): v for k, v in seen_requests[0][2].items()}["x-api-key"] == fake_key

    cache_path = aa_cache_path()
    assert cache_path.is_file()
    assert fake_key not in cache_path.read_text(encoding="utf-8")
    assert stat.S_IMODE(cache_path.stat().st_mode) == 0o600


def test_numeric_major_minor_version_5_1_and_rejects_non_finite_versions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    monkeypatch.setattr(
        aa_catalog,
        "urlopen",
        lambda req, timeout=0: _FakeResponse(_make_page(version=5.1, data=[_make_row("M5.1", "m5-1", 1.2)]), url=req.full_url),
    )

    fresh = get_catalog()
    assert fresh.status == "fresh"
    assert fresh.version == "5.1"
    assert fresh.rows == ({"name": "M5.1", "slug": "m5-1", "cost_per_task": 1.2},)

    aa_catalog._STATES.clear()
    monkeypatch.setattr(
        aa_catalog,
        "urlopen",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("unexpected network")),
    )
    cached = get_catalog()
    assert cached.status == "fresh"
    assert cached.version == "5.1"

    for bad_version in (float("nan"), float("inf"), -1, 0, "nan", "inf", ""):
        aa_catalog._STATES.clear()
        aa_cache_path().unlink(missing_ok=True)
        monkeypatch.setattr(
            aa_catalog,
            "urlopen",
            lambda req, timeout=0, v=bad_version: _FakeResponse(_make_page(version=v), url=req.full_url),
        )
        assert get_catalog().status == "unavailable"


def test_fresh_cache_hit_uses_local_cache_without_http_and_falls_back_to_home_cache(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)
    _write_key("test-aa-key")
    cached_at = isolate_aa_catalog.epoch - (AA_CACHE_TTL_SECONDS - 60)
    expected_cache = _write_cache(
        _cache_payload(version="5", fetched_at=cached_at, rows=[{"name": "Cached", "slug": "cached", "cost_per_task": 3.5}])
    )
    assert expected_cache == Path.home() / ".cache" / "ai-usage-dashboard" / "aa-task-costs.json"

    catalog = get_catalog()
    assert (catalog.status, catalog.version, catalog.fetched_at) == ("fresh", "5", cached_at)
    assert catalog.rows == ({"name": "Cached", "slug": "cached", "cost_per_task": 3.5},)

    catalog.rows[0]["cost_per_task"] = 999.0
    assert get_catalog().rows[0]["cost_per_task"] == 3.5


@pytest.mark.parametrize(
    "bad_contents",
    [
        "",
        "{not json",
        '{"schema_version": 1, "schema_version": 1, "version": "5", "fetched_at": 100, "rows": [{"name": "A", "slug": "a", "cost_per_task": 1.0}]}',
        json.dumps({"schema_version": True, "version": "5", "fetched_at": 100, "rows": [{"name": "A", "slug": "a", "cost_per_task": 1.0}]}),
        json.dumps({"schema_version": 99, "version": "5", "fetched_at": 100, "rows": [{"name": "A", "slug": "a", "cost_per_task": 1.0}]}),
        json.dumps(_cache_payload(version="")),
        json.dumps(_cache_payload(rows=[])),
        json.dumps(_cache_payload(fetched_at="bad")),  # type: ignore[arg-type]
        f'{{"schema_version": 1, "version": "5", "fetched_at": {10**400}, "rows": [{{"name": "A", "slug": "a", "cost_per_task": 1.0}}]}}',
        f'{{"schema_version": 1, "version": "5", "fetched_at": 100, "rows": [{{"name": "A", "slug": "a", "cost_per_task": {10**400}}}]}}',
        "[" * 1500 + "]" * 1500,
        json.dumps(_cache_payload(rows=[{"name": "Bad", "slug": "bad", "cost_per_task": -1.0}])),
        json.dumps(_cache_payload(rows=[{"name": "Bad", "slug": "bad", "cost_per_task": True}])),
        "x" * (AA_MAX_RESPONSE_BYTES + 1),
    ],
)
def test_corrupt_empty_or_overflow_disk_cache_is_rejected_and_refetched(
    bad_contents: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    _write_cache(bad_contents)
    monkeypatch.setattr(
        aa_catalog,
        "urlopen",
        lambda req, timeout=0: _FakeResponse(_make_page(version=6, data=[_make_row("Fresh", "fresh", 1.75)]), url=req.full_url),
    )

    catalog = get_catalog()
    assert catalog.status == "fresh"
    assert catalog.version == "6"
    assert catalog.rows == ({"name": "Fresh", "slug": "fresh", "cost_per_task": 1.75},)


def test_stale_cache_serves_old_data_immediately_and_refreshes_single_flight(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    stale_at = isolate_aa_catalog.epoch - AA_CACHE_TTL_SECONDS - 10
    _write_cache(_cache_payload(version="4", fetched_at=stale_at))
    fetch_started, release_fetch, fetch_count = Event(), Event(), 0

    def slow_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal fetch_count
        fetch_count += 1
        fetch_started.set()
        assert release_fetch.wait(timeout=5)
        return _FakeResponse(_make_page(version=5, data=[_make_row("New", "new", 2.1)]), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", slow_urlopen)

    first = get_catalog()
    assert (first.status, first.version, first.fetched_at) == ("stale", "4", stale_at)
    assert fetch_started.wait(timeout=5)

    second = get_catalog()
    assert second.status == "stale" and second.rows == first.rows and fetch_count == 1

    release_fetch.set()
    _wait_for_background_refresh()

    third = get_catalog()
    assert (third.status, third.version, third.fetched_at) == ("fresh", "5", isolate_aa_catalog.epoch)
    assert third.rows == ({"name": "New", "slug": "new", "cost_per_task": 2.1},)
    assert fetch_count == 1


def test_stale_cache_keeps_usable_data_and_backs_off_when_background_refresh_fails(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    _write_cache(_cache_payload(version="4", fetched_at=isolate_aa_catalog.epoch - AA_CACHE_TTL_SECONDS - 10))
    calls = 0

    def failing_then_succeeding(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise URLError("temporary outage")
        return _FakeResponse(_make_page(version=5, data=[_make_row("Recovered", "recovered", 1.5)]), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", failing_then_succeeding)

    assert get_catalog().status == "stale"
    _wait_for_background_refresh()
    assert calls == 1

    isolate_aa_catalog.advance(5)
    assert get_catalog().status == "stale"
    _wait_for_background_refresh()
    assert calls == 1

    isolate_aa_catalog.advance(3600)
    assert get_catalog().status == "stale"
    _wait_for_background_refresh()
    assert calls == 2

    recovered = get_catalog()
    assert recovered.status == "fresh" and recovered.rows == ({"name": "Recovered", "slug": "recovered", "cost_per_task": 1.5},)


@pytest.mark.parametrize(
    ("bad_pages", "advance_per_page"),
    [
        ([_make_page(version=5, page=1, total_pages=1, has_more=False, data=[])], 0.0),
        ([_make_page(version=5, page=1, total_pages=1, has_more=False, data=[_make_row("Zero", "zero", 0)])], 0.0),
        ([_make_page(version=5, page=1, total_pages=3, has_more=True), _make_page(version=5, page=2, total_pages=2, has_more=False)], 0.0),
        ([_make_page(version=5, page=1, total_pages=2, has_more=True), _make_page(version=5, page=2, total_pages=None, has_more=False)], 0.0),
        ([_make_page(version=5.1, page=1, total_pages=2, has_more=True), _make_page(version=5.2, page=2, total_pages=2, has_more=False)], 0.0),
        ([_make_page(version=5.1, page=1, total_pages=2, has_more=True), _make_page(version=5.1, page=2, total_pages=2, has_more=False)], 5.0),
    ],
)
def test_good_stale_cache_survives_unusable_background_refresh(
    bad_pages: list[dict[str, Any]],
    advance_per_page: float,
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    good_cache = _cache_payload(version="5", fetched_at=isolate_aa_catalog.epoch - AA_CACHE_TTL_SECONDS - 10)
    cache_path = _write_cache(good_cache)

    def unusable_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        if advance_per_page:
            isolate_aa_catalog.advance(advance_per_page)
        return _FakeResponse(bad_pages[int(request.full_url.split("page=")[-1]) - 1], url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", unusable_urlopen)
    assert get_catalog().status == "stale"
    _wait_for_background_refresh()

    after = get_catalog()
    assert after.status == "stale" and after.version == "5"
    assert after.rows == ({"name": "Cached Model", "slug": "cached-model", "cost_per_task": 4.2},)
    assert json.loads(cache_path.read_text(encoding="utf-8")) == good_cache


def test_first_fetch_bounds_aggregate_monotonic_budget_across_pages(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    seen: list[tuple[str, float]] = []

    def slow_paginated_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        seen.append((request.full_url, timeout))
        page = int(request.full_url.split("page=")[-1])
        isolate_aa_catalog.advance(5.0)
        return _FakeResponse(_make_page(version=5, page=page, total_pages=3, has_more=page < 3), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", slow_paginated_urlopen)
    assert get_catalog() == Catalog(status="unavailable")
    assert not aa_cache_path().exists()
    assert len(seen) == 2
    assert seen[0][1] <= AA_FETCH_BUDGET_SECONDS
    assert 0.0 < seen[1][1] <= AA_FETCH_BUDGET_SECONDS - 5.0


def test_failed_paginated_or_mismatched_version_never_publishes_partial(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")

    def mismatched_version_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        is_p1 = request.full_url.endswith("page=1")
        return _FakeResponse(
            _make_page(version=5 if is_p1 else 6, page=1 if is_p1 else 2, total_pages=2, has_more=is_p1),
            url=request.full_url,
        )

    monkeypatch.setattr(aa_catalog, "urlopen", mismatched_version_urlopen)
    assert get_catalog() == Catalog(status="unavailable")
    assert not aa_cache_path().exists()

    isolate_aa_catalog.advance(3600)

    def page2_500_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        if request.full_url.endswith("page=1"):
            return _FakeResponse(_make_page(version=5, page=1, total_pages=2, has_more=True), url=request.full_url)
        raise _http_error(request.full_url, 500, body=b"err")

    monkeypatch.setattr(aa_catalog, "urlopen", page2_500_urlopen)
    assert get_catalog() == Catalog(status="unavailable")
    assert not aa_cache_path().exists()


@pytest.mark.parametrize(
    "response_factory",
    [
        lambda req: _FakeResponse(b"x" * (AA_MAX_RESPONSE_BYTES + 1), url=req.full_url),
        lambda req: _FakeResponse(_make_page(), url="https://evil.example.com/steal-key"),
        lambda req: _FakeResponse(
            _make_page(version=5, page=int(req.full_url.split("page=")[-1]), total_pages=AA_MAX_PAGES + 5, has_more=True),
            url=req.full_url,
        ),
        lambda req: _FakeResponse([], url=req.full_url),
        lambda req: _FakeResponse({"intelligence_index_version": 5, "pagination": {"page": 1, "total_pages": 1, "has_more": False}}, url=req.full_url),
        lambda req: _FakeResponse(_make_page(version=5, page=1, total_pages=2, has_more=False), url=req.full_url),
    ],
)
def test_oversized_redirected_and_invalid_responses_are_rejected(
    response_factory: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    monkeypatch.setattr(aa_catalog, "urlopen", lambda req, timeout=0: response_factory(req))
    assert get_catalog().status == "unavailable"
    assert not aa_cache_path().exists()


def test_redirect_refusal_strips_credentials_and_never_follows_redirect(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = aa_catalog._NoRedirectHandler()
    req = Request(f"{AA_API_URL}?page=1", headers={"x-api-key": "secret-key"})
    req.add_unredirected_header("X-API-Key", "secret-key")
    with pytest.raises(HTTPError) as exc_info:
        handler.http_error_302(req, BytesIO(b""), 302, "Found", {"Location": "https://evil.example.com"})
    assert exc_info.value.code == 302
    assert all(k.casefold() != "x-api-key" for k in (*req.headers, *req.unredirected_hdrs))

    seen_urls: list[str] = []

    class _Redirect302Handler(HTTPSHandler):
        def https_open(self, r: Request) -> Any:
            seen_urls.append(r.full_url)
            resp: Any = _FakeResponse(b"", url=r.full_url, status=302, headers={"Location": "https://evil.example.com/steal"})
            resp.code, resp.msg = 302, "Found"
            return resp

    opener = build_opener(_Redirect302Handler(), aa_catalog._NoRedirectHandler())
    monkeypatch.setattr(aa_catalog, "_NO_REDIRECT_OPENER", opener)
    monkeypatch.setattr(aa_catalog, "urlopen", lambda r, timeout=10: opener.open(r, timeout=timeout))

    _write_key("super-secret-redirect-key")
    assert get_catalog().status == "unavailable"
    assert seen_urls == [f"{AA_API_URL}?page=1"]


@pytest.mark.parametrize("status_code", [401, 403])
def test_invalid_key_status_backoff_key_change_and_no_secret_logging(
    status_code: int,
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret_key = "super-secret-invalid-key-value"
    _write_key(secret_key)
    calls = 0

    def unauthorized_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _http_error(request.full_url, status_code, body=b"bad key")
        return _FakeResponse(_make_page(version=5), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", unauthorized_urlopen)

    with caplog.at_level(logging.DEBUG):
        assert get_catalog() == Catalog(status="invalid_key")
    assert calls == 1 and secret_key not in caplog.text

    isolate_aa_catalog.advance(10)
    assert get_catalog().status == "invalid_key" and calls == 1

    _write_key("rotated-valid-key-value")
    assert get_catalog().status == "fresh" and calls == 2


def test_rotated_key_ignores_in_flight_old_key_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    _write_key("old-test-key")
    monkeypatch.setattr(aa_catalog, "AA_FETCH_BUDGET_SECONDS", 0.05)
    started, release = Event(), Event()
    calls: list[str | None] = []

    def rate_limited_old_key(request: Request, timeout: float = 0) -> _FakeResponse:
        key = request.get_header("X-api-key")
        calls.append(key)
        if key == "old-test-key":
            started.set()
            assert release.wait(timeout=5)
            raise _http_error(request.full_url, 429, {"Retry-After": "86400"})
        return _FakeResponse(_make_page(version=5), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", rate_limited_old_key)
    try:
        assert get_catalog().status == "unavailable"
        assert started.wait(timeout=5)
        _write_key("new-test-key")
        assert get_catalog().status == "unavailable"
    finally:
        release.set()
        _wait_for_background_refresh()

    monkeypatch.setattr(aa_catalog, "AA_FETCH_BUDGET_SECONDS", AA_FETCH_BUDGET_SECONDS)
    assert get_catalog().status == "fresh"
    assert calls == ["old-test-key", "new-test-key"]


def test_rate_limited_429_honors_retry_after_seconds_and_http_date(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    calls = 0

    def rate_limit_seconds(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise _http_error(request.full_url, 429, {"Retry-After": "120"})
        if calls == 2:
            retry_dt = datetime.fromtimestamp(isolate_aa_catalog.epoch + 90, tz=timezone.utc)
            raise _http_error(request.full_url, 429, {"Retry-After": format_datetime(retry_dt, usegmt=True)})
        return _FakeResponse(_make_page(version=5), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", rate_limit_seconds)

    assert get_catalog() == Catalog(status="rate_limited")
    isolate_aa_catalog.advance(119)
    assert get_catalog().status == "rate_limited" and calls == 1

    isolate_aa_catalog.advance(1)
    assert get_catalog().status == "rate_limited" and calls == 2

    isolate_aa_catalog.advance(89)
    assert get_catalog().status == "rate_limited" and calls == 2

    isolate_aa_catalog.advance(1)
    assert get_catalog().status == "fresh" and calls == 3


def test_rate_limited_429_without_retry_after_uses_exponential_backoff(
    isolate_aa_catalog: _ClockController,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _write_key("test-aa-key")
    calls = 0

    def rate_limit_no_header(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        if calls <= 2:
            raise _http_error(request.full_url, 429)
        return _FakeResponse(_make_page(version=5), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", rate_limit_no_header)

    assert get_catalog().status == "rate_limited"
    isolate_aa_catalog.advance(AA_BASE_BACKOFF_SECONDS - 1)
    assert get_catalog().status == "rate_limited" and calls == 1

    isolate_aa_catalog.advance(1)
    assert get_catalog().status == "rate_limited" and calls == 2

    isolate_aa_catalog.advance(AA_BASE_BACKOFF_SECONDS)
    assert get_catalog().status == "rate_limited" and calls == 2

    isolate_aa_catalog.advance(AA_BASE_BACKOFF_SECONDS)
    assert get_catalog().status == "fresh" and calls == 3


def test_missing_cache_wait_is_bounded_and_single_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    _write_key("test-aa-key")
    monkeypatch.setattr(aa_catalog, "AA_FETCH_BUDGET_SECONDS", 0.05)
    started, release = Event(), Event()
    calls = 0

    def stalled_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        started.set()
        assert release.wait(timeout=5)
        return _FakeResponse(_make_page(), url=request.full_url)

    monkeypatch.setattr(aa_catalog, "urlopen", stalled_urlopen)
    with ThreadPoolExecutor(max_workers=2) as executor:
        try:
            first = executor.submit(get_catalog)
            assert started.wait(timeout=1)
            assert first.result(timeout=1).status == "unavailable"
            assert executor.submit(get_catalog).result(timeout=1).status == "unavailable"
            assert calls == 1
        finally:
            release.set()
    _wait_for_background_refresh()
    assert get_catalog().status == "fresh"
    assert calls == 1


def test_concurrent_missing_cache_calls_use_single_flight_fetch(monkeypatch: pytest.MonkeyPatch) -> None:
    _write_key("test-aa-key")
    calls = 0
    barrier = Barrier(2)

    def single_flight_urlopen(request: Request, timeout: float = 0) -> _FakeResponse:
        nonlocal calls
        calls += 1
        return _FakeResponse(
            _make_page(version=5, data=[_make_row("Concurrent", "concurrent", 1.25)]),
            url=request.full_url,
        )

    monkeypatch.setattr(aa_catalog, "urlopen", single_flight_urlopen)

    def call_from_worker() -> Catalog:
        barrier.wait(timeout=5)
        return get_catalog()

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: call_from_worker(), range(2)))

    assert calls == 1
    assert all(r.status == "fresh" and r.version == "5" for r in results)
    assert all(r.rows == ({"name": "Concurrent", "slug": "concurrent", "cost_per_task": 1.25},) for r in results)


@pytest.fixture
def offline_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """Record any fetch or background-refresh attempt (a worker thread would swallow a raised error)."""
    calls: dict[str, list[Any]] = {"urlopen": [], "refresh": []}
    monkeypatch.setattr(aa_catalog, "urlopen", lambda *a, **kw: calls["urlopen"].append(a))
    monkeypatch.setattr(aa_catalog, "_maybe_start_background_refresh", lambda *a, **kw: calls["refresh"].append(a))
    return calls


def _assert_offline(calls: dict[str, list[Any]]) -> None:
    assert calls == {"urlopen": [], "refresh": []}
    assert all(state.refresh_thread is None for state in aa_catalog._STATES.values())


def test_cached_catalog_without_key_is_unconfigured_even_with_cache(
    isolate_aa_catalog: _ClockController, offline_spies: dict[str, list[Any]]
) -> None:
    _write_cache(_cache_payload(fetched_at=isolate_aa_catalog.epoch))
    assert get_cached_catalog() == Catalog(status="unconfigured")
    _assert_offline(offline_spies)


@pytest.mark.parametrize("bad_contents", [None, "{not json"])
def test_cached_catalog_without_usable_cache_is_unavailable_and_never_fetches(
    bad_contents: str | None, offline_spies: dict[str, list[Any]]
) -> None:
    _write_key()
    if bad_contents is not None:
        _write_cache(bad_contents)
    assert get_cached_catalog() == Catalog(status="unavailable")
    _assert_offline(offline_spies)


@pytest.mark.parametrize(("age", "status"), [(60, "fresh"), (AA_CACHE_TTL_SECONDS + 10, "stale")])
def test_cached_catalog_serves_disk_rows_without_fetching_or_refreshing(
    age: float, status: str, isolate_aa_catalog: _ClockController, offline_spies: dict[str, list[Any]]
) -> None:
    _write_key()
    fetched_at = isolate_aa_catalog.epoch - age
    _write_cache(_cache_payload(version="4", fetched_at=fetched_at))

    catalog = get_cached_catalog()

    assert (catalog.status, catalog.version, catalog.fetched_at) == (status, "4", fetched_at)
    assert catalog.rows == ({"name": "Cached Model", "slug": "cached-model", "cost_per_task": 4.2},)
    _assert_offline(offline_spies)
