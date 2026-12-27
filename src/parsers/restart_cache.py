"""Private, disposable cache of the monthly view's priced sessions and totals."""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import sqlite3
import stat
from collections.abc import Callable, Collection
from contextlib import closing
from datetime import date, datetime, timedelta, tzinfo
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Any

from ..timezones import timezone_name
from .compact_events import CompactUsageEvents

if TYPE_CHECKING:
    from ..pricing import PricingCatalog
    from .aggregator import _SessionEntry

# Bump when the field layout or the pricing and serialization semantics change.
_FORMAT_VERSION = 11
_CACHE_FILENAME = "priced-month.cache"
_MAX_CACHE_BYTES = 48 * 1024 * 1024
_HEADER_BYTES = 256
_WRITE_BUSY_TIMEOUT = 0.1

# Preserve the scalar fields emitted by UsageSession and session pricing. The
# source store supplies IDs, display titles, and arbitrary metadata on reads.
_DATES = {"created_at", "start_time", "end_time", "activity_at"}
_STRINGS = {
    "tool", "provider", "model", "canonical_model", "reasoning_effort",
    "currency", "cost_source", "pricing_status", "token_source",
}
_COUNTS = {
    "call_count", "uncached_input", "cached_input", "total_input", "cache_write",
    "cache_write_5m", "cache_write_1h", "output", "reasoning_output", "total_tokens",
    "reported_total_tokens",
}
_NUMBERS = {
    "cache_hit_rate", "cost_cached_usd", "cost_uncached_usd", "savings_usd",
    "total_cost_usd", "reported_cost_usd",
}
_FLAGS = {"estimated", "cost_available"}
_SCALARS = _DATES | _STRINGS | _COUNTS | _NUMBERS | _FLAGS
_NULLABLE = _DATES | {"model", "canonical_model", "reasoning_effort", "reported_cost_usd"}
_OPTIONAL = {
    "provider", "canonical_model", "currency", "reported_cost_usd", "reported_total_tokens",
    "_cost_split_usd", "_usage_bounds",
}
_SESSION_DATA_FIELDS = _SCALARS | {"_cost_split_usd", "_usage_bounds", "usage_events"}
_REQUIRED = _SESSION_DATA_FIELDS - _OPTIONAL
_HISTORY_FIELDS = {"membership", "plausibility", "data", "days", "model_days", "tool_days"}
_HISTORY_SERIES = {"timeline_by_model", "timeline_by_tool"}
_HISTORY_DATA_FIELDS = _HISTORY_SERIES | {
    "tool", "timezone", "summary", "_cost_split_usd", "models", "timeline",
    "hourly_timeline", "weekday_hour", "unpriced_models",
}
_PRIVATE_FIELDS = {"id", "title", "metadata", "sessions", "session_id", "session_ids", "usage_events"}
_DATA_ERRORS = (KeyError, TypeError, ValueError, OverflowError, RecursionError)
_IO_ERRORS = (OSError, sqlite3.Error, ValueError, NotImplementedError)

_Key = tuple[str, str]
_Restored = tuple[dict[str, Any], frozenset[tuple[str | None, str]], str]


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, allow_nan=False, separators=(",", ":")).encode("ascii")


def _json_float(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Cached numbers must be finite")
    return number


def _number(value: Any) -> bool:
    return type(value) in {int, float} and math.isfinite(value)


def _aware_datetime(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError("Cached timestamps require a timezone")
    return parsed


def _validate_session_fields(session: Any) -> None:
    if not isinstance(session, dict) or not _REQUIRED <= session.keys() <= _SESSION_DATA_FIELDS:
        raise ValueError("Unexpected cached session fields")
    for field in session.keys() & _SCALARS:
        value = session[field]
        if value is None and field in _NULLABLE:
            continue
        if field in _DATES:
            _aware_datetime(value)
            continue
        if field in _NUMBERS:
            valid = _number(value)
        elif field in _COUNTS:
            valid = type(value) is int and value >= 0 and math.isfinite(value)
        elif field in _FLAGS:
            valid = type(value) is bool
        else:
            valid = type(value) is str
        if not valid:
            raise ValueError("Invalid cached scalar field")


def _public_history_values(value: Any, dynamic_keys: int = 0) -> bool:
    if isinstance(value, dict):
        if not dynamic_keys and value.keys() & _PRIVATE_FIELDS:
            return False
        return all(
            type(key) is str and _public_history_values(item, max(0, dynamic_keys - 1))
            for key, item in value.items()
        )
    if dynamic_keys:
        return False
    if isinstance(value, (list, tuple)):
        return all(map(_public_history_values, value))
    return value is None or type(value) in {str, bool} or _number(value)


def _valid_history(history: Any) -> bool:
    if not isinstance(history, dict) or history.keys() != _HISTORY_FIELDS:
        return False
    if not all(isinstance(value, dict) for value in history.values()):
        return False
    data = history["data"]
    # Model names, tool names, and dates are keys in the series, not private fields.
    return (
        data.keys() <= _HISTORY_DATA_FIELDS
        and all(_public_history_values(value, int(key in _HISTORY_SERIES)) for key, value in data.items())
        and _public_history_values(history["membership"])
        and _public_history_values(history["plausibility"])
        and _public_history_values(history["days"], 1)
        and _public_history_values(history["model_days"], 2)
        and _public_history_values(history["tool_days"], 2)
    )


def _digest(blob: bytes | bytearray) -> bytes:
    return hashlib.sha256(blob).hexdigest().encode("ascii")


def _cache_path() -> Path:
    configured = os.environ.get("XDG_CACHE_HOME")
    root = Path(configured).expanduser() if configured else Path.home() / ".cache"
    return root.absolute() / "ai-usage-dashboard" / _CACHE_FILENAME


def _db_identity(path: Path, *, timeout: float = 0) -> tuple:
    identity = path.stat()
    if not stat.S_ISREG(identity.st_mode):
        raise ValueError("The database must be a regular file")
    # DDL can change the meaning of a marker without changing its fields.
    # A read-only connection sees schema changes committed to the WAL as well.
    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=timeout)) as connection:
        schema = connection.execute("PRAGMA schema_version").fetchone()[0]
        version = connection.execute("PRAGMA user_version").fetchone()[0]
    birth = getattr(identity, "st_birthtime_ns", getattr(identity, "st_birthtime", None))
    return str(path), identity.st_dev, identity.st_ino, birth, schema, version


def _pricing_digest(catalog: PricingCatalog) -> str:
    entries = sorted(catalog.entries(), key=lambda entry: (entry.provider, entry.model))
    pricing = [
        (entry.provider, entry.model, entry.aliases, entry.exact_only,
         entry.rates.as_dict() if entry.rates is not None else None,
         entry.off_peak_rates.as_dict() if entry.off_peak_rates is not None else None)
        for entry in entries
    ]
    # The same catalog previously produced costs rounded on every call.
    return _digest(_json_bytes(("unrounded-call-costs", pricing))).decode("ascii")


def _private_directory(path: Path) -> bool:
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o022


def _supports_private_cache() -> bool:
    return bool(
        callable(getattr(os, "geteuid", None))
        and getattr(os, "O_NOFOLLOW", 0)
        and getattr(os, "O_NONBLOCK", 0)
    )


def _sort_key(session: dict[str, Any], original_id: str) -> str:
    timestamp = session.get("activity_at") or session.get("created_at")
    return str(datetime.fromisoformat(timestamp)) if timestamp is not None else original_id


class MonthCache:
    """Persist priced sessions and recheck their inputs after a store change."""

    def __init__(
        self, db_path: Path, catalog: PricingCatalog, version: int, tz: tzinfo, *,
        store_revision: str | None = None,
    ) -> None:
        self.matches_loaded_candidates = False
        self.matches_store_revision = False
        self.history: dict[str, Any] | None = None
        self.loaded_fingerprints: dict[_Key, str] = {}
        self._store_revision = store_revision
        self._catalog = catalog
        self._version = version
        self._tz = tz
        self._prefix = b""
        if not _supports_private_cache():
            return
        try:
            self._db_path = db_path.resolve(strict=True)
            self._path = _cache_path()
            self._identity = _db_identity(self._db_path)
            tz_name = timezone_name(tz)
            self._context = (id(catalog), version, tz_name)
            pricing = _pricing_digest(catalog)
            if catalog.version == version:
                fingerprint = _digest(_json_bytes((self._identity, tz_name, pricing)))
                self._prefix = str(_FORMAT_VERSION).encode("ascii") + b" " + fingerprint + b" "
        except (OSError, sqlite3.Error, RuntimeError, ValueError):
            return

    def _current(self, *, timeout: float = 0) -> bool:
        return bool(
            self._prefix
            and self._catalog.version == self._version
            and _db_identity(self._db_path, timeout=timeout) == self._identity
            and self._catalog.version == self._version
        )

    def _read_body(self, *, max_bytes: int | None = None) -> bytes | None:
        if max_bytes is None:
            max_bytes = _MAX_CACHE_BYTES
        if not _private_directory(self._path.parent):
            return None
        fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_size > max_bytes
            ):
                return None
            header = stream.readline(_HEADER_BYTES)
            if not header.startswith(self._prefix):
                return None
            body = stream.read(max_bytes - len(header) + 1)
            if len(body) + len(header) > max_bytes:
                return None
            return body if header == self._prefix + _digest(body) + b"\n" else None

    def load(
        self, candidates: dict[_Key, tuple], *,
        read_fingerprints: Callable[[Collection[_Key]], dict[_Key, str]] | None = None,
    ) -> dict[_Key, _Restored]:
        self.matches_loaded_candidates = False
        self.matches_store_revision = False
        self.history = None
        self.loaded_fingerprints = {}
        if not self._prefix or not _supports_private_cache():
            return {}
        try:
            body = self._read_body()
            if body is None or not self._current():
                return {}
            lines = io.BytesIO(body)
            if self._store_revision is not None:
                revision_line = lines.readline().removesuffix(b"\n")
                prefix, _, saved_revision = revision_line.partition(b" ")
                if prefix != b"revision" or len(saved_revision) != 64:
                    return {}
                self.matches_store_revision = saved_revision == self._store_revision.encode("ascii")
            by_hash = {_digest(_json_bytes(key)): key for key in candidates}
            loaded = {}
            fingerprints: dict[_Key, str] = {}
            session_count = 0
            history_count = 0
            history_data = b""
            for line in lines:
                line = line.rstrip(b"\r\n")
                key_hash, _, data = line.partition(b" ")
                if key_hash == b"history":
                    history_count += 1
                    history_data = data
                    continue
                session_count += 1
                if (key := by_hash.get(key_hash)) is None:
                    continue
                try:
                    marker, session, used_models = json.loads(data, parse_float=_json_float, parse_constant=_json_float)
                    fingerprint = None
                    if self._store_revision is not None:
                        if (
                            not isinstance(marker, list)
                            or len(marker) != len(candidates[key]) + 1
                            or not isinstance(marker[-1], str)
                            or len(marker[-1]) != 64
                        ):
                            continue
                        *marker, fingerprint = marker
                    if marker == list(candidates[key]):
                        loaded[key] = self._decode_entry(key[1], session, used_models)
                        if fingerprint is not None:
                            fingerprints[key] = fingerprint
                except _DATA_ERRORS:
                    continue
            if not self.matches_store_revision and fingerprints:
                current = read_fingerprints(fingerprints.keys()) if read_fingerprints is not None else {}
                for key, fingerprint in list(fingerprints.items()):
                    if current.get(key) != fingerprint:
                        del loaded[key]
                        del fingerprints[key]
            if self._catalog.version != self._version:
                return {}
            self.loaded_fingerprints = fingerprints
            self.matches_loaded_candidates = len(loaded) == len(candidates) == session_count
            if self.matches_loaded_candidates and history_count == 1:
                try:
                    history = json.loads(history_data, parse_float=_json_float, parse_constant=_json_float)
                    if _valid_history(history):
                        self.history = history
                except _DATA_ERRORS:
                    pass
            return loaded
        except _IO_ERRORS:
            return {}

    def _decode_entry(self, original_id: str, session: Any, raw_models: Any) -> _Restored:
        _validate_session_fields(session)
        session["id"] = original_id
        if "_cost_split_usd" in session:
            split = session["_cost_split_usd"]
            if not isinstance(split, list) or len(split) != 4 or not all(map(_number, split)):
                raise ValueError("Invalid cached cost split")
            session["_cost_split_usd"] = tuple(split)
        if "_usage_bounds" in session:
            bounds = session["_usage_bounds"]
            if not isinstance(bounds, list) or len(bounds) != 2:
                raise ValueError("Invalid cached time bounds")
            session["_usage_bounds"] = tuple(_aware_datetime(value).astimezone(self._tz) for value in bounds)
        if session["usage_events"] != []:
            session["usage_events"] = CompactUsageEvents._from_cache_state(
                session["usage_events"], self._catalog, self._version,
            )
        used_models = set()
        if not isinstance(raw_models, list):
            raise ValueError("Invalid cached models")
        for pair in raw_models:
            if not isinstance(pair, list) or len(pair) != 2:
                raise ValueError("Invalid cached model pair")
            provider, model = pair
            if (provider is not None and type(provider) is not str) or type(model) is not str:
                raise ValueError("Invalid cached model")
            used_models.add((provider, model))
        return session, frozenset(used_models), _sort_key(session, original_id)

    def _encode_entry(self, key: _Key, entry: _SessionEntry) -> bytes:
        # Skip unsupported rows instead of partially reconstructing a session.
        if entry.ctx != self._context or _sort_key(entry.serialized, key[1]) != entry.sort_key:
            return b""
        marker = entry.marker
        if self._store_revision is not None:
            if entry.store_revision != self._store_revision or entry.usage_fingerprint is None:
                return b""
            marker = (*marker, entry.usage_fingerprint)
        session = {
            field: value for field, value in entry.serialized.items()
            if field not in {"id", "title", "metadata"}
        }
        _validate_session_fields(session)
        events = session["usage_events"]
        if isinstance(events, CompactUsageEvents):
            # The packed columns alone need over 200 encoded bytes per event.
            if len(events) > _MAX_CACHE_BYTES // 200:
                return b""
            session["usage_events"] = events._cache_state(self._catalog, self._version)
        elif events != []:
            return b""
        if (bounds := session.get("_usage_bounds")) is not None:
            session["_usage_bounds"] = [value.isoformat() for value in bounds]
        key_hash = _digest(_json_bytes(key))
        return key_hash + b" " + _json_bytes((marker, session, list(entry.used_models))) + b"\n"

    def save(
        self, entries: dict[_Key, _SessionEntry], *, is_current: Callable[[], bool] | None = None,
    ) -> bool:
        """Return whether a new snapshot was published."""
        if not self._prefix or not _supports_private_cache():
            return False
        try:
            body = bytearray()
            if self._store_revision is not None:
                body.extend(b"revision " + self._store_revision.encode("ascii") + b"\n")
            saved = 0
            # If a large month exhausts the limit, favor the most recent sessions.
            for key, entry in sorted(entries.items(), key=lambda item: item[1].sort_key, reverse=True):
                try:
                    line = self._encode_entry(key, entry)
                except _DATA_ERRORS:
                    continue
                if line and len(body) + len(line) + _HEADER_BYTES <= _MAX_CACHE_BYTES:
                    body.extend(line)
                    saved += 1
            if saved == len(entries) and self.history is not None:
                try:
                    if _valid_history(self.history):
                        record = b"history " + _json_bytes(self.history) + b"\n"
                        if len(body) + len(record) + _HEADER_BYTES <= _MAX_CACHE_BYTES:
                            body.extend(record)
                except _DATA_ERRORS:
                    pass
            # The writer can wait briefly for SQLite WAL recovery without
            # holding up the bill. Constructor and load checks stay nonblocking.
            if (entries and not saved) or not self._current(timeout=_WRITE_BUSY_TIMEOUT):
                return False
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if _private_directory(self._path.parent):
                return self._publish(body, is_current)
        except _IO_ERRORS:
            return False
        return False

    def _publish(self, body: bytearray, is_current: Callable[[], bool] | None) -> bool:
        temporary = None
        try:
            with NamedTemporaryFile(dir=self._path.parent, prefix=".priced-month-", delete=False) as output:
                temporary = Path(output.name)
                output.write(self._prefix + _digest(body) + b"\n")
                output.write(body)
            if not self._current(timeout=_WRITE_BUSY_TIMEOUT) or (is_current is not None and not is_current()):
                return False
            os.replace(temporary, self._path)
            return True
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)


_LANDING_MAX_BYTES = 512 * 1024
_LANDING_SUMMARY = {
    "total_tokens", "uncached_input", "cached_input", "total_input", "cache_write", "output",
    "reasoning_output", "cost_cached_usd", "cost_uncached_usd", "savings_usd", "total_cost_usd",
    "cache_hit_rate", "session_count", "call_count", "unpriced_model_count", "cost_complete",
    "unpriced_models", "estimate_coverage", "cost_split_usd",
}
_LANDING_MODEL = {
    "key", "model", "tool", "provider", "total_tokens", "cached_input", "call_count",
    "est_cost_cached_usd", "estimated", "token_source", "unpriced", "priced", "cost_available", "tools",
}


def _valid_landing(data: Any) -> bool:
    """Accept only the fields needed by the visible dashboard."""
    if not isinstance(data, dict) or data.keys() != {"summary", "landing"}:
        return False
    summary, landing = data["summary"], data["landing"]
    if not isinstance(summary, dict) or summary.keys() != _LANDING_SUMMARY:
        return False
    scalar = _LANDING_SUMMARY - {"cost_complete", "unpriced_models", "estimate_coverage", "cost_split_usd"}
    if not all(_number(summary[key]) for key in scalar) or type(summary["cost_complete"]) is not bool:
        return False
    if not isinstance(summary["unpriced_models"], list) or not all(type(x) is str for x in summary["unpriced_models"]):
        return False
    coverage = summary["estimate_coverage"]
    if not isinstance(coverage, dict) or coverage.keys() != {"estimated_tokens", "total_tokens", "estimated_pct", "unknown_tokens"}:
        return False
    if not all(_number(coverage[k]) for k in ("estimated_tokens", "total_tokens", "unknown_tokens")):
        return False
    if coverage["estimated_pct"] is not None and not _number(coverage["estimated_pct"]):
        return False
    split = summary["cost_split_usd"]
    if not isinstance(split, dict) or split.keys() != {"cache_read", "cache_write", "input", "output"} or not all(map(_number, split.values())):
        return False
    if not isinstance(landing, dict) or landing.keys() != {"models", "timeline", "timeline_by_model", "model_index"}:
        return False
    models, timeline, series, index = (landing[k] for k in ("models", "timeline", "timeline_by_model", "model_index"))
    if not isinstance(models, list) or not isinstance(timeline, list) or not isinstance(series, dict) or not isinstance(index, dict):
        return False
    for model in models:
        if not isinstance(model, dict) or model.keys() != _LANDING_MODEL:
            return False
        if not all(type(model[k]) is str for k in ("key", "model", "tool", "provider", "token_source")):
            return False
        if not all(type(model[k]) is bool for k in ("estimated", "unpriced", "priced", "cost_available")):
            return False
        if not all(_number(model[k]) for k in ("total_tokens", "cached_input", "call_count", "est_cost_cached_usd")):
            return False
        if not isinstance(model["tools"], list):
            return False
        for tool in model["tools"]:
            if not isinstance(tool, dict) or tool.keys() != {"tool", "total_tokens", "cost_cached_usd", "call_count"}:
                return False
            if type(tool["tool"]) is not str or not all(_number(tool[k]) for k in ("total_tokens", "cost_cached_usd", "call_count")):
                return False
    keys = {model["key"] for model in models}
    if len(keys) != len(models) or keys != series.keys() or keys != index.keys():
        return False
    for day in timeline:
        if not isinstance(day, dict) or day.keys() != {"date", "total_tokens", "call_count", "cost_cached_usd"}:
            return False
        if type(day["date"]) is not str or not all(_number(day[k]) for k in ("total_tokens", "call_count", "cost_cached_usd")):
            return False
    for key in keys:
        item = index[key]
        if not isinstance(item, dict) or item.keys() != {"tool", "model"} or not all(type(v) is str for v in item.values()):
            return False
        days = series[key]
        if not isinstance(days, list) or len(days) != len(timeline):
            return False
        if any(not isinstance(day, dict) or day.keys() != {"total_tokens", "cached_input"} or not all(map(_number, day.values())) for day in days):
            return False
    return True


def _valid_landing_dates(data: dict[str, Any], as_of: datetime) -> bool:
    """A cached monthly series must cover the local month through its saved day."""
    days = data["landing"]["timeline"]
    first = as_of.date().replace(day=1)
    try:
        return len(days) == as_of.day and all(
            date.fromisoformat(row["date"]) == first + timedelta(days=index)
            for index, row in enumerate(days)
        )
    except (TypeError, ValueError, OverflowError):
        return False


class LandingCache:
    """A small private monthly snapshot for an unchanged store revision."""

    def __init__(self, db_path: Path, catalog: PricingCatalog, version: int, tz: tzinfo, *, store_revision: str) -> None:
        self._cache = MonthCache(db_path, catalog, version, tz, store_revision=store_revision)
        if self._cache._prefix and isinstance(store_revision, str) and store_revision:
            self._cache._prefix = b"landing-1 " + self._cache._prefix
        else:
            self._cache._prefix = b""

    def load(self, now: datetime) -> dict[str, Any] | None:
        cache = self._cache
        if not cache._prefix or now.tzinfo is None:
            return None
        try:
            body = cache._read_body(max_bytes=_LANDING_MAX_BYTES)
            if body is None or not cache._current():
                return None
            record = json.loads(body, parse_float=_json_float, parse_constant=_json_float)
            if not isinstance(record, dict) or record.keys() != {"revision", "as_of", "data"}:
                return None
            saved = _aware_datetime(record["as_of"]).astimezone(cache._tz)
            current = now.astimezone(cache._tz)
            if (record["revision"] != cache._store_revision or saved.date() != current.date()
                    or current.timestamp() < saved.timestamp() or not _valid_landing(record["data"])
                    or not _valid_landing_dates(record["data"], saved)):
                return None
            return record["data"] if cache._current() else None
        except (*_IO_ERRORS, *_DATA_ERRORS):
            return None

    def save(self, data: dict[str, Any], now: datetime, *, is_current: Callable[[], bool]) -> bool:
        cache = self._cache
        if not cache._prefix or now.tzinfo is None:
            return False
        try:
            if not _valid_landing(data) or not _valid_landing_dates(data, now.astimezone(cache._tz)):
                return False
            body = _json_bytes({"revision": cache._store_revision, "as_of": now.astimezone(cache._tz).isoformat(), "data": data})
            if len(body) + _HEADER_BYTES > _LANDING_MAX_BYTES or not cache._current(timeout=_WRITE_BUSY_TIMEOUT):
                return False
            cache._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            return _private_directory(cache._path.parent) and cache._publish(bytearray(body), is_current)
        except (*_IO_ERRORS, *_DATA_ERRORS):
            return False
