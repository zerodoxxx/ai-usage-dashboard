"""Shared, provider-aware SQLite store for normalized token usage.

The store lives in a tool-neutral SQLite file (``~/.local/share/ai-usage/usage.db``). It keeps
only normalized usage records and dashboard metadata; transcript bodies are
never stored here. Codex and Claude IDs are namespaced in SQLite; Antigravity
keeps native IDs for compatibility with its external tracker.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Collection, Iterable, Iterator
from urllib.parse import quote

from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession, _timestamp

DB_PATH_ENV_VAR = "AI_USAGE_DB_PATH"
DEFAULT_DB_RELATIVE_PATH = Path(".local") / "share" / "ai-usage" / "usage.db"
# Pre-migration location, kept only so scripts/migrate_usage_db.py can find it.
LEGACY_DB_RELATIVE_PATH = Path(".gemini") / "antigravity-cli" / "token_usage.db"
SCHEMA_VERSION = 1
_BUSY_TIMEOUT_MS = 2000
_WRITE_ATTEMPTS = 3

_SESSION_ADDITIONS: dict[str, str] = {
    "provider": "TEXT NOT NULL DEFAULT 'antigravity'",
    "usage_semantics_version": "INTEGER NOT NULL DEFAULT 1",
    "cache_write_mode": "TEXT NOT NULL DEFAULT 'embedded_in_input'",
    "cache_write_5m_tokens": "INTEGER NOT NULL DEFAULT 0",
    "cache_write_1h_tokens": "INTEGER NOT NULL DEFAULT 0",
    "cost_uncached_usd": "REAL NOT NULL DEFAULT 0.0",
    "cost_cached_estimate_usd": "REAL NOT NULL DEFAULT 0.0",
    "savings_usd": "REAL NOT NULL DEFAULT 0.0",
    "reported_cost_usd": "REAL",
    "cost_source": "TEXT NOT NULL DEFAULT 'estimated'",
    "cost_currency": "TEXT NOT NULL DEFAULT 'USD'",
    "created_at": "TEXT",
    "start_time": "TEXT",
    "end_time": "TEXT",
    "activity_at": "TEXT",
    "reasoning_effort": "TEXT",
    "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
}

_EVENT_ADDITIONS: dict[str, str] = {
    "provider": "TEXT NOT NULL DEFAULT 'antigravity'",
    "usage_semantics_version": "INTEGER NOT NULL DEFAULT 1",
    "cache_write_mode": "TEXT NOT NULL DEFAULT 'embedded_in_input'",
    "cache_write_5m_tokens": "INTEGER NOT NULL DEFAULT 0",
    "cache_write_1h_tokens": "INTEGER NOT NULL DEFAULT 0",
    "event_id": "TEXT",
    "timestamp_missing": "INTEGER NOT NULL DEFAULT 0",
    "cost_uncached_usd": "REAL NOT NULL DEFAULT 0.0",
    "cost_cached_estimate_usd": "REAL NOT NULL DEFAULT 0.0",
    "savings_usd": "REAL NOT NULL DEFAULT 0.0",
    "reported_cost_usd": "REAL",
    "cost_source": "TEXT NOT NULL DEFAULT 'estimated'",
    "cost_currency": "TEXT NOT NULL DEFAULT 'USD'",
    "metadata_json": "TEXT NOT NULL DEFAULT '{}'",
}

# The dashboard only needs these compact facts from parser metadata. Keeping an
# allowlist here prevents a future parser from accidentally persisting prompt,
# response, or tool-output text in the shared usage database.
_SESSION_METADATA_KEYS = frozenset({
    "estimated",
    "token_source",
    "merged_session_count",
    "capture_quality",
    "capture_source_hash",
    "capture_sources",
    "capture_mtime_ns",
    "capture_ctime_ns",
    "capture_size",
    "token_origin",
    "t3_capture_fingerprint",
})
_EVENT_METADATA_KEYS = frozenset({
    "service_tier",
    "request_input_tokens",
    "capture_source_hash",
    "capture_source_hashes",
    "message_id",
    "request_id",
    "tps_duration_seconds",
    "tps_output_tokens",
    "tps_trustworthy",
    "ttft_seconds",
    "ttft_kind",
    "synthetic",
    "call_count",
})
_CODEX_SERVICE_TIERS = frozenset({"default", "priority", "fast", "ultrafast", "unknown"})


def _request_size_eligible(provider: str, metadata: dict[str, Any], session_metadata: dict[str, Any]) -> bool:
    return (
        provider == "codex"
        and not metadata.get("synthetic")
        and metadata.get("call_count", 1) == 1
        and session_metadata.get("capture_quality") != "state-summary"
    )


def resolve_db_path(db_path: str | Path | None = None) -> Path:
    """Resolve an explicit path, or environment override, else the shared default path."""
    if db_path is not None:
        return Path(db_path).expanduser()
    override = os.environ.get(DB_PATH_ENV_VAR)
    if override:
        return Path(override).expanduser()
    return Path.home() / DEFAULT_DB_RELATIVE_PATH


def _canonical_provider(provider: str) -> str:
    value = str(provider or "").strip().casefold()
    aliases = {"agy": "antigravity", "gemini": "antigravity", "claude": "claude-code"}
    value = aliases.get(value, value)
    if not value:
        raise ValueError("provider must be a non-empty string")
    return value


def _namespaced_id(provider: str, session_id: str) -> str:
    native_id = str(session_id)
    prefix = f"{provider}:"
    if native_id.startswith(prefix):
        native_id = native_id[len(prefix):]
    return native_id if provider == "antigravity" else f"{prefix}{native_id}"


def _original_id(provider: str, stored_id: str) -> str:
    prefix = f"{provider}:"
    return stored_id[len(prefix):] if stored_id.startswith(prefix) else stored_id


def _metadata_json(value: dict[str, Any] | None, allowed: frozenset[str]) -> str:
    value = value if isinstance(value, dict) else {}
    safe = {key: value[key] for key in allowed if key in value}
    try:
        return json.dumps(safe, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        # Parser metadata is advisory. Preserve only JSON-safe scalar values.
        scalar = {
            key: item
            for key, item in safe.items()
            if item is None or isinstance(item, (str, bool, int, float))
        }
        try:
            return json.dumps(scalar, sort_keys=True, separators=(",", ":"), allow_nan=False)
        except (TypeError, ValueError):
            return "{}"


# How trustworthy an Antigravity snapshot's token counts are, from the session
# ``token_origin`` metadata. A higher rank is never replaced by a lower one;
# a missing or unknown origin (legacy rows, local estimates) ranks 0.
_ANTIGRAVITY_TOKEN_ORIGIN_RANKS = {"agy-conversation-db": 2, "agy-transcript-json": 1}


def _token_origin_rank(provider: str, metadata: dict[str, Any]) -> int:
    if provider != "antigravity":
        return 0
    origin = metadata.get("token_origin")
    return _ANTIGRAVITY_TOKEN_ORIGIN_RANKS.get(origin, 0) if isinstance(origin, str) else 0


def _decode_metadata(value: Any) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _timestamp_text(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        normalized = value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return normalized.isoformat()
    raw = str(value).strip()
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw)
    except (ValueError, OverflowError):
        return raw
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).isoformat()


def _money(value: Any) -> float:
    if value is None or isinstance(value, bool):
        return 0.0
    try:
        amount = Decimal(str(value))
        if not amount.is_finite():
            return 0.0
        return float(amount)
    except (InvalidOperation, TypeError, ValueError, OverflowError):
        return 0.0


class UsageStoreDeadlineExceeded(TimeoutError):
    """The caller's monotonic deadline passed before a store operation finished."""


def _remaining_ms(deadline: float | None) -> int:
    """Return the busy-timeout budget in ms, or raise once the deadline passed."""
    if deadline is None:
        return _BUSY_TIMEOUT_MS
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise UsageStoreDeadlineExceeded("usage store deadline exceeded")
    return max(1, min(_BUSY_TIMEOUT_MS, int(remaining * 1000)))


def _bound_busy_timeout(connection: sqlite3.Connection, deadline: float | None) -> None:
    if deadline is not None:
        connection.execute(f"PRAGMA busy_timeout = {_remaining_ms(deadline)}")


def _connect_read_only(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(str(path.resolve()), safe='/')}?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
    connection.execute("PRAGMA query_only = ON")
    return connection


_READ_CONNECTIONS: ContextVar[dict[Path, sqlite3.Connection] | None] = ContextVar(
    "usage_read_connections", default=None,
)


@contextmanager
def _usage_read_batch() -> Iterator[None]:
    """Pin one read transaction per physical database for a synchronous load."""
    connections: dict[Path, sqlite3.Connection] = {}
    token = _READ_CONNECTIONS.set(connections)
    try:
        yield
    finally:
        _READ_CONNECTIONS.reset(token)
        for connection in connections.values():
            connection.close()


@contextmanager
def _usage_reader(path: Path) -> Iterator[sqlite3.Connection]:
    """Standalone readers own their transaction. Dashboard batches share it."""
    batch = _READ_CONNECTIONS.get()
    if batch is None:
        with closing(_connect_read_only(path)) as connection:
            connection.execute("BEGIN")
            yield connection
        return
    key = path.resolve()
    if key not in batch:
        connection = batch[key] = _connect_read_only(key)
        connection.execute("BEGIN")
    yield batch[key]


def _connect_read_write(path: Path, deadline: float | None = None) -> sqlite3.Connection:
    busy_ms = _remaining_ms(deadline)  # Checked before touching the filesystem.
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(path), timeout=busy_ms / 1000)
    connection.row_factory = sqlite3.Row
    connection.execute(f"PRAGMA busy_timeout = {busy_ms}")
    return connection


def _table_columns(connection: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in connection.execute(f"PRAGMA table_info({table})")}


def _add_missing_columns(
    connection: sqlite3.Connection,
    table: str,
    additions: dict[str, str],
) -> None:
    present = _table_columns(connection, table)
    for name, declaration in additions.items():
        if name not in present:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def _create_legacy_tables(connection: sqlite3.Connection) -> None:
    connection.execute(
        """CREATE TABLE IF NOT EXISTS sessions (
            session_id TEXT PRIMARY KEY,
            timestamp TEXT NOT NULL,
            date TEXT NOT NULL,
            model TEXT NOT NULL,
            workspace TEXT,
            title TEXT,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            call_count INTEGER NOT NULL DEFAULT 0,
            step_count INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            last_step_index INTEGER NOT NULL DEFAULT -1,
            updated_at TEXT NOT NULL
        )"""
    )
    connection.execute(
        """CREATE TABLE IF NOT EXISTS token_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NOT NULL,
            step_index INTEGER NOT NULL,
            timestamp TEXT NOT NULL,
            model TEXT NOT NULL,
            input_tokens INTEGER NOT NULL DEFAULT 0,
            cached_input_tokens INTEGER NOT NULL DEFAULT 0,
            output_tokens INTEGER NOT NULL DEFAULT 0,
            cache_write_tokens INTEGER NOT NULL DEFAULT 0,
            reasoning_output_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            cost_usd REAL NOT NULL DEFAULT 0.0,
            UNIQUE(session_id, step_index)
        )"""
    )


def _assert_session_key(connection: sqlite3.Connection) -> None:
    info = list(connection.execute("PRAGMA table_info(sessions)"))
    if not any(str(row[1]) == "session_id" and int(row[5] or 0) > 0 for row in info):
        unique_session_id = False
        for index in connection.execute("PRAGMA index_list(sessions)"):
            if not int(index[2] or 0):
                continue
            columns = [str(row[2]) for row in connection.execute(f"PRAGMA index_info({index[1]})")]
            if columns == ["session_id"]:
                unique_session_id = True
                break
        if not unique_session_id:
            raise RuntimeError("usage database sessions.session_id must be a primary or unique key")


_VIEW_NAMES = ("daily_summary", "model_summary", "provider_daily_summary", "provider_model_summary")


def _view_definitions() -> dict[str, str]:
    """Return the CREATE VIEW statement for each summary view, keyed by name."""
    # Hit rate = cache reads / all input the model saw. Additive rows keep cache
    # writes outside ``input_tokens``, so they join the denominator; legacy
    # ``embedded_in_input`` rows already count them in ``input_tokens`` (their
    # stored write count is a diagnostic copy) and must not be added twice.
    total_input = (
        "(input_tokens + CASE WHEN cache_write_mode = 'additive' "
        "THEN cache_write_tokens ELSE 0 END)"
    )
    metric_columns = f"""COUNT(*) AS sessions,
        SUM(input_tokens) AS input_tokens,
        SUM(cached_input_tokens) AS cached_input_tokens,
        SUM(output_tokens) AS output_tokens,
        SUM(cache_write_tokens) AS cache_write_tokens,
        SUM(total_tokens) AS total_tokens,
        ROUND(SUM(cost_usd), 4) AS cost_usd,
        CASE WHEN SUM({total_input}) > 0
             THEN ROUND(CAST(SUM(cached_input_tokens) AS REAL) / SUM({total_input}) * 100.0, 2)
             ELSE 0.0 END AS cache_hit_rate"""
    return {
        "daily_summary": f"""CREATE VIEW daily_summary AS
            SELECT date, {metric_columns}
            FROM sessions WHERE provider = 'antigravity'
            GROUP BY date ORDER BY date DESC""",
        "model_summary": f"""CREATE VIEW model_summary AS
            SELECT model, {metric_columns}
            FROM sessions WHERE provider = 'antigravity'
            GROUP BY model ORDER BY total_tokens DESC""",
        "provider_daily_summary": f"""CREATE VIEW provider_daily_summary AS
            SELECT provider, date, {metric_columns}
            FROM sessions GROUP BY provider, date ORDER BY date DESC, provider""",
        "provider_model_summary": f"""CREATE VIEW provider_model_summary AS
            SELECT provider, model, {metric_columns}
            FROM sessions GROUP BY provider, model ORDER BY total_tokens DESC""",
    }


def _views_current(connection: sqlite3.Connection) -> bool:
    """Return whether every summary view matches the current definition.

    ``user_version`` is deliberately not bumped for view-only changes (older
    installed writers reject a newer schema), so view drift is detected here.
    """
    stored = {
        str(name): " ".join(str(sql or "").split())
        for name, sql in connection.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'view'"
        )
    }
    return all(
        stored.get(name) == " ".join(sql.split())
        for name, sql in _view_definitions().items()
    )


def _recreate_views(connection: sqlite3.Connection) -> None:
    for view_name in _VIEW_NAMES:
        existing = connection.execute(
            "SELECT type FROM sqlite_master WHERE name = ?", (view_name,)
        ).fetchone()
        if existing and existing[0] == "view":
            connection.execute(f"DROP VIEW {view_name}")

    for statement in _view_definitions().values():
        connection.execute(statement)


def ensure_schema(db_path: str | Path | None = None, *, deadline: float | None = None) -> None:
    """Create or migrate the shared database without rewriting old usage rows.

    Existing AGY rows receive additive defaults (provider ``antigravity``,
    semantics version 1). The WAL journal mode is changed only during the
    initial migration, not on each write.
    """
    path = resolve_db_path(db_path)
    for attempt in range(_WRITE_ATTEMPTS):
        connection: sqlite3.Connection | None = None
        try:
            connection = _connect_read_write(path, deadline)
            current_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            session_columns = _table_columns(connection, "sessions")
            event_columns = _table_columns(connection, "token_events")
            migrated = (
                current_version >= SCHEMA_VERSION
                and set(_SESSION_ADDITIONS).issubset(session_columns)
                and set(_EVENT_ADDITIONS).issubset(event_columns)
                and connection.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'usage_capture_state'"
                ).fetchone() is not None
                and _views_current(connection)
            )
            if current_version > SCHEMA_VERSION:
                raise RuntimeError(
                    f"usage database schema {current_version} is newer than supported schema {SCHEMA_VERSION}"
                )
            if migrated:
                return

            # This pragma persists, so keep it out of the per-event write path.
            _bound_busy_timeout(connection, deadline)
            connection.execute("PRAGMA journal_mode = WAL")
            _bound_busy_timeout(connection, deadline)
            connection.execute("BEGIN IMMEDIATE")
            _create_legacy_tables(connection)
            _add_missing_columns(connection, "sessions", _SESSION_ADDITIONS)
            _add_missing_columns(connection, "token_events", _EVENT_ADDITIONS)
            connection.execute(
                """CREATE TABLE IF NOT EXISTS usage_capture_state (
                    provider TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    backfill_completed_at TEXT,
                    updated_at TEXT NOT NULL
                )"""
            )
            _assert_session_key(connection)
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_provider_date ON sessions(provider, date)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_sessions_provider_model ON sessions(provider, model)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_provider_session ON token_events(provider, session_id, step_index)"
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_events_provider_event_id "
                "ON token_events(provider, session_id, event_id) WHERE event_id IS NOT NULL"
            )
            _recreate_views(connection)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            _bound_busy_timeout(connection, deadline)
            connection.commit()
            return
        except sqlite3.OperationalError as exc:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            locked = "locked" in str(exc).casefold() or "busy" in str(exc).casefold()
            if not locked or attempt + 1 >= _WRITE_ATTEMPTS:
                raise
            delay = 0.05 * (2 ** attempt)
            if deadline is not None and time.monotonic() + delay >= deadline:
                raise UsageStoreDeadlineExceeded("usage store deadline exceeded") from exc
            time.sleep(delay)
        except Exception:
            if connection is not None and connection.in_transaction:
                connection.rollback()
            raise
        finally:
            if connection is not None:
                connection.close()


def _cost_from_row(
    row: sqlite3.Row, prefix: str = "", *, keys: set[str] | frozenset[str] | None = None,
) -> CostEstimate | None:
    if keys is None:
        keys = set(row.keys())
    cost_key = f"{prefix}cost_usd"
    if cost_key not in keys:
        return None
    source_key = f"{prefix}cost_source"
    source = str(row[source_key] or "estimated") if source_key in keys else "estimated"
    reported_key = f"{prefix}reported_cost_usd"
    cached_estimate_key = f"{prefix}cost_cached_estimate_usd"
    uncached_key = f"{prefix}cost_uncached_usd"
    savings_key = f"{prefix}savings_usd"
    currency_key = f"{prefix}cost_currency"
    reported = row[reported_key] if reported_key in keys else None
    cached_estimate = row[cached_estimate_key] if cached_estimate_key in keys else row[cost_key]
    if cached_estimate in (None, 0, 0.0) and source != "reported" and row[cost_key]:
        # Legacy Antigravity rows predate the separate estimate field; their
        # cost_usd column already contains the estimate.
        cached_estimate = row[cost_key]
    return CostEstimate(
        cached_usd=cached_estimate or 0.0,
        uncached_usd=row[uncached_key] if uncached_key in keys else 0.0,
        savings_usd=row[savings_key] if savings_key in keys else 0.0,
        reported_usd=reported,
        currency=row[currency_key] if currency_key in keys else "USD",
        source=source,
    )


def _usage_from_row_fields(row: sqlite3.Row, keys: set[str] | frozenset[str]) -> dict[str, int]:
    """Return token fields for a row, normalizing embedded cache writes.

    Rows with ``cache_write_mode='embedded_in_input'`` (semantics version 1,
    Antigravity) already include their cache-write count in ``input_tokens``
    and ``total_tokens``; the count is diagnostic (an estimate of uncached
    input), not a billable cache write. Readers therefore keep ``input_tokens``
    and ``total_tokens`` as stored and zero the cache-write fields so the
    contract never adds or prices them again. Additive rows pass through.
    """
    def value(name: str) -> int:
        return row[name] if name in keys else 0

    embedded = (
        row["cache_write_mode"] == "embedded_in_input"
        if "cache_write_mode" in keys
        else "provider" not in keys or row["provider"] == "antigravity"
    )
    return {
        "input_tokens": value("input_tokens"),
        "cached_input_tokens": value("cached_input_tokens"),
        "output_tokens": value("output_tokens"),
        "reasoning_output_tokens": value("reasoning_output_tokens"),
        "total_tokens": value("total_tokens"),
        "cache_write_tokens": 0 if embedded else value("cache_write_tokens"),
        "cache_write_5m_tokens": 0 if embedded else value("cache_write_5m_tokens"),
        "cache_write_1h_tokens": 0 if embedded else value("cache_write_1h_tokens"),
    }


_READ_USAGE_COLUMNS = frozenset({
    "session_id", "provider", "model", "timestamp", "input_tokens",
    "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens",
    "cache_write_mode", "cache_write_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
    "cost_usd", "cost_source", "reported_cost_usd", "cost_cached_estimate_usd",
    "cost_uncached_usd", "savings_usd", "cost_currency", "metadata_json",
})
_READ_SESSION_COLUMNS = _READ_USAGE_COLUMNS | {
    "title", "created_at", "start_time", "end_time", "updated_at", "activity_at",
    "reasoning_effort", "call_count",
}
_READ_EVENT_COLUMNS = _READ_USAGE_COLUMNS | {"timestamp_missing", "event_id"}


def _token_provenance(metadata: dict[str, Any], provider: str) -> dict[str, Any]:
    estimated = provider == "antigravity"
    metadata.setdefault("estimated", metadata.get("token_source", "estimated" if estimated else "reported") == "estimated")
    metadata.setdefault("token_source", "estimated" if metadata["estimated"] else "reported")
    return metadata


def _read_session_metadata(value: Any, provider: str) -> dict[str, Any]:
    return _token_provenance(_decode_metadata(value), provider)


def _read_session_rows_by_id(
    connection: sqlite3.Connection,
    provider: str,
    stored_ids: Collection[str],
    *,
    selection: str,
    has_provider: bool,
) -> Iterator[sqlite3.Row]:
    if not has_provider and provider != "antigravity":
        return
    provider_filter = "AND provider = ?" if has_provider else ""
    ids = list(stored_ids)
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        placeholders = ",".join("?" for _ in batch)
        parameters = (*batch, provider) if has_provider else tuple(batch)
        yield from connection.execute(
            f"SELECT {selection} FROM sessions WHERE session_id IN ({placeholders}) {provider_filter}",
            parameters,
        )


def read_session_identities(
    keys: Iterable[tuple[str, str]],
    db_path: str | Path | None = None,
) -> dict[tuple[str, str], dict[str, Any]]:
    """Look up driver display fields without loading or pricing historical usage."""
    by_provider: dict[str, set[str]] = {}
    for provider, session_id in keys:
        canonical = _canonical_provider(provider)
        by_provider.setdefault(canonical, set()).add(_namespaced_id(canonical, session_id))
    if not by_provider:
        return {}

    path = resolve_db_path(db_path)
    if not path.is_file():
        return {}

    identities: dict[tuple[str, str], dict[str, Any]] = {}
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        connection.execute("BEGIN")
        columns = _table_columns(connection, "sessions")
        if not {"session_id", "model"} <= columns:
            return {}
        title_column = "title" if "title" in columns else "NULL AS title"
        has_provider = "provider" in columns
        for provider, ids in by_provider.items():
            for row in _read_session_rows_by_id(
                connection, provider, sorted(ids), selection=f"session_id, model, {title_column}",
                has_provider=has_provider,
            ):
                session_id = _original_id(provider, str(row["session_id"]))
                identities[(provider, session_id)] = {
                    "id": session_id, "tool": provider, "model": row["model"], "title": row["title"],
                }
    except sqlite3.Error:
        return {}
    finally:
        if connection is not None:
            connection.close()
    return identities


def _read_session_display_fields(
    provider: str,
    stored_ids: Collection[str],
    *,
    db_path: str | Path | None = None,
) -> dict[str, tuple[str | None, dict[str, Any]]]:
    """Read current titles and metadata for priced cache hits without loading events."""
    canonical = _canonical_provider(provider)
    path = resolve_db_path(db_path)
    if not stored_ids or not path.is_file():
        return {}

    with suppress(sqlite3.Error), _usage_reader(path) as connection:
        columns = _table_columns(connection, "sessions")
        if not {"session_id", "model"} <= columns:
            return {}
        title_column = "title" if "title" in columns else "NULL AS title"
        metadata_column = "metadata_json" if "metadata_json" in columns else "NULL AS metadata_json"
        rows = _read_session_rows_by_id(
            connection, canonical, stored_ids,
            selection=f"session_id, {title_column}, {metadata_column}",
            has_provider="provider" in columns,
        )
        return {
            str(row["session_id"]): (
                str(row["title"]) if row["title"] is not None else None,
                _read_session_metadata(row["metadata_json"], canonical),
            )
            for row in rows
        }
    return {}


def _session_from_row(
    row: sqlite3.Row, canonical: str, row_keys: set[str] | frozenset[str], session_metadata: dict[str, Any],
    raw_events: list[UsageEvent],
) -> UsageSession:
    stored_id = str(row["session_id"] or "")
    usage = TokenUsage(
        **_usage_from_row_fields(row, row_keys),
        preserve_total=True,
    )
    return UsageSession(
        id=_original_id(canonical, stored_id),
        tool=canonical,
        provider=canonical,
        model=row["model"],
        title=row["title"] if "title" in row_keys else None,
        created_at=row["created_at"] if "created_at" in row_keys else None,
        start_time=row["start_time"] if "start_time" in row_keys else row["timestamp"],
        end_time=row["end_time"] if "end_time" in row_keys else row["updated_at"] if "updated_at" in row_keys else None,
        activity_at=row["activity_at"] if "activity_at" in row_keys else None,
        reasoning_effort=row["reasoning_effort"] if "reasoning_effort" in row_keys else None,
        usage=usage,
        events=raw_events,
        cost=_cost_from_row(row, keys=row_keys),
        metadata=session_metadata,
        call_count=row["call_count"] if "call_count" in row_keys else len(raw_events),
    )


def read_usage_sessions(
    provider: str,
    db_path: str | Path | None = None,
    *,
    session_ids: Collection[str] | None = None,
) -> list[UsageSession]:
    """Read normalized sessions for one provider without creating or migrating.

    Missing databases and older schemas return an empty list. If the provider
    column has not yet been added, existing rows are recognized only as legacy
    Antigravity records; other providers never claim those rows. ``session_ids``
    restricts the read to the given stored ids (``sessions.session_id``).
    """
    canonical = _canonical_provider(provider)
    if session_ids is not None and not session_ids:
        return []
    path = resolve_db_path(db_path)
    if not path.is_file():
        return []

    with suppress(sqlite3.Error), _usage_reader(path) as connection:
        session_columns = _table_columns(connection, "sessions")
        if "session_id" not in session_columns or "model" not in session_columns:
            return []
        row_keys = session_columns & _READ_SESSION_COLUMNS
        selection = ", ".join(sorted(row_keys))
        has_provider = "provider" in session_columns
        if has_provider:
            filters = ["provider = ?"]
            filter_parameters: list[Any] = [canonical]
        elif canonical == "antigravity":
            filters = []
            filter_parameters = []
        else:
            return []
        id_batches: list[list[str] | None] = [None]
        if session_ids is not None:
            stored_ids = list(session_ids)
            id_batches = [stored_ids[offset:offset + 500] for offset in range(0, len(stored_ids), 500)]
        session_rows: list[sqlite3.Row] = []
        for batch in id_batches:
            batch_filters = list(filters)
            batch_parameters = list(filter_parameters)
            if batch is not None:
                batch_filters.append(f"session_id IN ({','.join('?' for _ in batch)})")
                batch_parameters.extend(batch)
            where = f" WHERE {' AND '.join(batch_filters)}" if batch_filters else ""
            session_rows.extend(connection.execute(
                f"SELECT {selection} FROM sessions{where} ORDER BY timestamp, session_id",
                tuple(batch_parameters),
            ).fetchall())

        if not session_rows:
            return []

        events_by_session: dict[str, list[sqlite3.Row]] = {}
        event_columns = _table_columns(connection, "token_events")
        keys = event_columns & _READ_EVENT_COLUMNS
        event_selection = ", ".join(f"e.{name}" for name in sorted(keys))
        if "session_id" in event_columns:
            ids = [str(row["session_id"]) for row in session_rows]
            event_provider_clause = " AND e.provider = ?" if "provider" in event_columns else ""
            for offset in range(0, len(ids), 500):
                batch = ids[offset:offset + 500]
                placeholders = ",".join("?" for _ in batch)
                parameters: tuple[Any, ...] = tuple(batch) + (
                    (canonical,) if "provider" in event_columns else ()
                )
                event_rows = connection.execute(
                    f"SELECT {event_selection} FROM token_events AS e "
                    f"WHERE e.session_id IN ({placeholders}){event_provider_clause} "
                    "ORDER BY e.session_id, e.step_index",
                    parameters,
                ).fetchall()
                for event_row in event_rows:
                    events_by_session.setdefault(str(event_row["session_id"]), []).append(event_row)

        sessions: list[UsageSession] = []
        for row in session_rows:
            stored_id = str(row["session_id"] or "")
            session_metadata = _read_session_metadata(
                row["metadata_json"] if "metadata_json" in row_keys else None, canonical,
            )
            raw_events: list[UsageEvent] = []
            for event_row in events_by_session.get(stored_id, []):
                event_usage = TokenUsage(
                    **_usage_from_row_fields(event_row, keys),
                    preserve_total=True,
                )
                event_id = event_row["event_id"] if "event_id" in keys else None
                metadata = _decode_metadata(event_row["metadata_json"] if "metadata_json" in keys else None)
                size = metadata.get("request_input_tokens")
                eligible = _request_size_eligible(canonical, metadata, session_metadata)
                if type(size) is not int or size < 0 or not eligible:
                    metadata.pop("request_input_tokens", None)
                if (eligible and "request_input_tokens" not in metadata
                        and isinstance(event_id, str) and event_id.startswith("resp_")
                        ):
                    metadata["request_input_tokens"] = event_usage.input_tokens
                raw_events.append(UsageEvent(
                    timestamp=(
                        None
                        if "timestamp_missing" in keys and bool(event_row["timestamp_missing"])
                        else event_row["timestamp"] if "timestamp" in keys else None
                    ),
                    usage=event_usage,
                    model=event_row["model"] if "model" in keys else row["model"],
                    cost=_cost_from_row(event_row, keys=keys),
                    event_id=event_id,
                    metadata=metadata,
                ))

            sessions.append(_session_from_row(row, canonical, row_keys, session_metadata, raw_events))
        return sessions
    return []


_CANONICAL_UTC_TIMESTAMP_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]T*+00:00"
_ISO_DATE_GLOB = "[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]"
_SESSION_RECENCY_TIME_COLUMNS = ("timestamp", "created_at", "start_time", "end_time", "activity_at")


def _read_usage_fingerprints(
    provider: str,
    stored_ids: Collection[str],
    *,
    db_path: str | Path | None = None,
) -> dict[str, str] | None:
    """Hash the session and event values used when pricing each stored session."""
    if not stored_ids:
        return {}
    canonical = _canonical_provider(provider)
    path = resolve_db_path(db_path)
    if not path.is_file():
        return None

    with suppress(sqlite3.Error, OSError, TypeError, ValueError), _usage_reader(path) as connection:
        session_columns = _table_columns(connection, "sessions")
        event_columns = _table_columns(connection, "token_events")
        if not {"session_id", "model", "provider"} <= session_columns:
            return None
        if not {"session_id", "provider", "step_index"} <= event_columns:
            return None

        session_fields = sorted(session_columns & _READ_SESSION_COLUMNS)
        event_fields = sorted((event_columns & _READ_EVENT_COLUMNS) | {"step_index"} | (event_columns & {"id"}))
        prefix = json.dumps([session_fields, event_fields], separators=(",", ":")).encode() + b"\n"
        encode_row = json.JSONEncoder(separators=(",", ":"), allow_nan=False).encode
        session_id_index = session_fields.index("session_id")
        event_session_id_index = event_fields.index("session_id")
        cursor = connection.cursor()
        cursor.row_factory = None
        session_selection = ", ".join(session_fields)
        event_selection = ", ".join(event_fields)
        order = "session_id, step_index" + (", id" if "id" in event_columns else "")
        hashes = {}
        ids = list(dict.fromkeys(stored_ids))
        for offset in range(0, len(ids), 500):
            batch = ids[offset:offset + 500]
            placeholders = ",".join("?" for _ in batch)
            parameters = (canonical, *batch)
            for row in cursor.execute(
                f"SELECT {session_selection} FROM sessions WHERE provider = ? "
                f"AND session_id IN ({placeholders})",
                parameters,
            ):
                digest = hashlib.sha256(prefix)
                digest.update(encode_row(row).encode())
                hashes[str(row[session_id_index])] = digest
            for row in cursor.execute(
                f"SELECT {event_selection} FROM token_events WHERE provider = ? "
                f"AND session_id IN ({placeholders}) ORDER BY {order}",
                parameters,
            ):
                digest = hashes.get(str(row[event_session_id_index]))
                if digest is not None:
                    digest.update(b"\n")
                    digest.update(encode_row(row).encode())
        return {stored_id: digest.hexdigest() for stored_id, digest in hashes.items()}
    return None


def read_usage_session_markers(
    provider: str,
    *,
    db_path: str | Path | None = None,
    recent_since: tuple[str, str] | None = None,
) -> list[tuple[str, str, tuple]] | list[tuple[str, str, tuple, bool]] | None:
    """Return ``(stored_id, original_id, marker)`` per session, in read order.

    The marker is ``(updated_at, event_count, max_event_id)`` from one query.
    Event ids are reassigned whenever a session's events are rewritten and
    folds can change events without touching ``updated_at``, so the pair is
    needed to notice every change. When ``recent_since`` ``(utc_iso, local_date)``
    is provided, each tuple includes a fourth ``recent`` boolean indicating
    whether the session or any of its events may fall on or after the bound
    (never consulting ``updated_at``). Returns None when the database is missing
    or unreadable so callers can fall back to a full read.
    """
    canonical = _canonical_provider(provider)
    path = resolve_db_path(db_path)
    if not path.is_file():
        return None

    with suppress(sqlite3.Error), _usage_reader(path) as connection:
        if recent_since is None:
            # One covering-index range per returned session. Pack both counters
            # into a scalar to avoid a second range scan or a materialized join.
            rows = connection.execute(
                "SELECT s.session_id, s.updated_at, ("
                "  SELECT printf('%lld:%lld', COUNT(*), COALESCE(MAX(e.id), 0)) "
                "  FROM token_events AS e WHERE e.provider = s.provider AND e.session_id = s.session_id"
                ") AS event_marker FROM sessions AS s "
                "WHERE s.provider = ? ORDER BY s.timestamp, s.session_id",
                (canonical,),
            )
            markers: list[tuple[str, str, tuple]] = []
            for row in rows:
                stored_id = str(row["session_id"] or "")
                event_count, _, max_event_id = row["event_marker"].partition(":")
                marker = (row["updated_at"], int(event_count), int(max_event_id))
                markers.append((stored_id, _original_id(canonical, stored_id), marker))
            return markers

        session_columns = _table_columns(connection, "sessions")
        event_columns = _table_columns(connection, "token_events")
        if not {"session_id", "updated_at", "provider"} <= session_columns:
            return None
        if not {"session_id", "provider", "id"} <= event_columns:
            return None

        instant_bound, date_bound = recent_since
        recency_clauses: list[str] = []
        recency_params: list[Any] = []

        if "timestamp" in event_columns:
            event_checks: list[str] = []
            if "timestamp_missing" in event_columns:
                event_checks.append("COALESCE(e.timestamp_missing, 0) != 0")
            event_checks.extend([
                "e.timestamp IS NULL",
                "e.timestamp >= ?",
                "e.timestamp < '2020-'",
                f"e.timestamp NOT GLOB '{_CANONICAL_UTC_TIMESTAMP_GLOB}'",
            ])
            recency_params.append(instant_bound)
            recency_clauses.append(
                "EXISTS (SELECT 1 FROM token_events AS e "
                "WHERE e.provider = s.provider AND e.session_id = s.session_id "
                f"AND ({' OR '.join(event_checks)}))"
            )
        else:
            recency_clauses.append("1")

        time_cols = [col for col in _SESSION_RECENCY_TIME_COLUMNS if col in session_columns]
        # Legacy schemas have no end_time column; the session reader then falls
        # back to ``end_time = updated_at``, so updated_at is a real session time
        # there and must count toward recency (never for normal schemas).
        if "end_time" not in session_columns:
            time_cols.append("updated_at")
        if time_cols:
            for col in time_cols:
                recency_clauses.append(
                    f"(s.{col} >= ? OR s.{col} NOT GLOB '{_CANONICAL_UTC_TIMESTAMP_GLOB}')"
                )
                recency_params.append(instant_bound)
            recency_clauses.append("(" + " AND ".join(f"s.{col} IS NULL" for col in time_cols) + ")")
        else:
            recency_clauses.append("1")

        if "date" in session_columns:
            recency_clauses.append(
                f"(s.date IS NULL OR s.date >= ? OR s.date NOT GLOB '{_ISO_DATE_GLOB}')"
            )
            recency_params.append(date_bound)
        else:
            recency_clauses.append("1")

        order_by = "s.timestamp, s.session_id" if "timestamp" in session_columns else "s.session_id"
        rows = connection.execute(
            "SELECT s.session_id, s.updated_at, ("
            "  SELECT printf('%lld:%lld', COUNT(*), COALESCE(MAX(e.id), 0)) "
            "  FROM token_events AS e WHERE e.provider = s.provider AND e.session_id = s.session_id"
            ") AS event_marker, "
            f"CASE WHEN ({' OR '.join(recency_clauses)}) THEN 1 ELSE 0 END AS is_recent "
            "FROM sessions AS s "
            f"WHERE s.provider = ? ORDER BY {order_by}",
            (*recency_params, canonical),
        )
        bounded_markers: list[tuple[str, str, tuple, bool]] = []
        for row in rows:
            stored_id = str(row["session_id"] or "")
            event_count, _, max_event_id = row["event_marker"].partition(":")
            marker = (row["updated_at"], int(event_count), int(max_event_id))
            bounded_markers.append((
                stored_id,
                _original_id(canonical, stored_id),
                marker,
                bool(row["is_recent"]),
            ))
        return bounded_markers
    return None


def read_usage_models(
    provider: str,
    *,
    db_path: str | Path | None = None,
) -> set[str] | None:
    """Return every distinct model name stored for a provider's sessions and events.

    Lets a caller learn which models a bulk read will contain before reading it.
    Returns None when the database is missing, unreadable or too old to filter by
    provider, so callers can fall back to learning models from the read itself.
    """
    canonical = _canonical_provider(provider)
    path = resolve_db_path(db_path)
    if not path.is_file():
        return None

    with suppress(sqlite3.Error), _usage_reader(path) as connection:
        session_columns = _table_columns(connection, "sessions")
        event_columns = _table_columns(connection, "token_events")
        if not {"session_id", "provider", "model"} <= session_columns:
            return None
        if not {"session_id", "provider", "model"} <= event_columns:
            return None
        names = {
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT model FROM sessions WHERE provider = ?", (canonical,),
            )
        }
        names.update(
            row[0]
            for row in connection.execute(
                "SELECT DISTINCT e.model FROM token_events AS e WHERE e.provider = ? "
                "AND e.session_id IN (SELECT session_id FROM sessions WHERE provider = ?)",
                (canonical, canonical),
            )
        )
        return {text for name in names if name is not None and (text := str(name).strip())}
    return None


def is_provider_capture_enabled(
    provider: str,
    db_path: str | Path | None = None,
) -> bool:
    """Return the persisted capture-mode flag without creating or migrating."""
    canonical = _canonical_provider(provider)
    path = resolve_db_path(db_path)
    if not path.is_file():
        return False
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        connection.execute("BEGIN")
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "usage_capture_state" not in tables:
            return False
        row = connection.execute(
            "SELECT enabled FROM usage_capture_state WHERE provider = ?",
            (canonical,),
        ).fetchone()
        return bool(row and row[0])
    except sqlite3.Error:
        return False
    finally:
        if connection is not None:
            connection.close()


def mark_provider_capture_enabled(
    provider: str,
    db_path: str | Path | None = None,
    *, deadline: float | None = None,
) -> None:
    """Mark a provider's full usage backfill complete, enabling DB-only reads."""
    canonical = _canonical_provider(provider)
    path = resolve_db_path(db_path)
    ensure_schema(path, deadline=deadline)
    now = datetime.now(timezone.utc).isoformat()
    connection = _connect_read_write(path, deadline)
    try:
        with connection:
            connection.execute(
                """INSERT INTO usage_capture_state (
                    provider, enabled, backfill_completed_at, updated_at
                ) VALUES (?, 1, ?, ?)
                ON CONFLICT(provider) DO UPDATE SET
                    enabled = 1,
                    backfill_completed_at = COALESCE(
                        usage_capture_state.backfill_completed_at,
                        excluded.backfill_completed_at
                    ),
                    updated_at = excluded.updated_at""",
                (canonical, now, now),
            )
    finally:
        connection.close()


def read_store_health(db_path: str | Path | None = None) -> dict[str, Any]:
    """Distinguish an absent store from an unreadable or empty SQLite database.

    This probe never creates or migrates the database. ``readable`` describes
    SQLite access, including a valid empty database with no usage tables yet.
    """
    return _read_store_health(db_path, include_providers=False)


def read_dashboard_store_health(db_path: str | Path | None = None) -> dict[str, Any]:
    """Read database health and capture chips without reading token events."""
    return _read_store_health(db_path, include_providers=True)


def _read_store_health(db_path: str | Path | None, *, include_providers: bool) -> dict[str, Any]:
    path = resolve_db_path(db_path)
    health: dict[str, Any] = {
        "database_exists": path.is_file(), "readable": False, "error": None, "path": str(path),
    }
    if include_providers:
        health["providers"] = {}
    if not health["database_exists"]:
        return health
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        if include_providers:
            connection.execute("BEGIN")
            health["providers"] = _read_capture_chip_status(connection)
        else:
            connection.execute("SELECT name FROM sqlite_master LIMIT 1").fetchone()
        health["readable"] = True
    except (sqlite3.Error, OSError) as exc:
        health["error"] = str(exc)
    finally:
        if connection is not None:
            connection.close()
    return health


def _read_capture_chip_status(connection: sqlite3.Connection) -> dict[str, dict[str, Any]]:
    tables = {
        str(row["name"])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' "
            "AND name IN ('sessions', 'usage_capture_state')"
        )
    }
    if "sessions" not in tables:
        return {}
    known_providers = {"codex", "claude-code", "antigravity"}
    columns = _table_columns(connection, "sessions")
    provider = "provider" if "provider" in columns else "'antigravity'"
    last_write = "MAX(updated_at)" if "updated_at" in columns else "NULL"
    providers = {
        str(row["provider"]): {"sessions": int(row["sessions"]), "last_write_at": row["last_write_at"]}
        for row in connection.execute(
            f"SELECT {provider} AS provider, COUNT(*) AS sessions, {last_write} AS last_write_at "
            f"FROM sessions GROUP BY {provider}"
        )
        if row["provider"] in known_providers
    }
    if "usage_capture_state" in tables:
        for row in connection.execute("SELECT provider FROM usage_capture_state"):
            if row["provider"] in known_providers:
                providers.setdefault(str(row["provider"]), {"sessions": 0, "last_write_at": None})
    return dict(sorted(providers.items()))


def get_usage_store_status(db_path: str | Path | None = None) -> dict[str, Any]:
    """Return safe aggregate database diagnostics, without session identities."""
    path = resolve_db_path(db_path)
    status: dict[str, Any] = {
        "database_exists": path.is_file(), "path": str(path), "schema_version": None, "providers": {},
    }
    if not status["database_exists"]:
        return status

    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        connection.execute("BEGIN")
        status["schema_version"] = int(connection.execute("PRAGMA user_version").fetchone()[0])
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if "sessions" not in tables:
            return status

        session_columns = _table_columns(connection, "sessions")
        provider_expression = "provider" if "provider" in session_columns else "'antigravity'"
        total_expression = "SUM(total_tokens)" if "total_tokens" in session_columns else "0"
        last_write_expression = "MAX(updated_at)" if "updated_at" in session_columns else "NULL"
        aggregates = connection.execute(
            f"SELECT {provider_expression} AS provider, COUNT(*) AS sessions, "
            f"COALESCE({total_expression}, 0) AS total_tokens, {last_write_expression} AS last_write_at "
            f"FROM sessions GROUP BY {provider_expression}"
        ).fetchall()
        providers: dict[str, dict[str, Any]] = {
            str(row["provider"]): {
                "sessions": int(row["sessions"] or 0),
                "events": 0,
                "total_tokens": int(row["total_tokens"] or 0),
                "last_write_at": row["last_write_at"],
                "capture_enabled": False,
                "backfill_completed_at": None,
            }
            for row in aggregates
        }

        if "token_events" in tables:
            event_columns = _table_columns(connection, "token_events")
            if "provider" in event_columns:
                event_rows = connection.execute(
                    "SELECT provider, COUNT(*) AS events FROM token_events GROUP BY provider"
                ).fetchall()
            elif "provider" in session_columns:
                event_rows = connection.execute(
                    "SELECT s.provider, COUNT(*) AS events FROM token_events AS e "
                    "JOIN sessions AS s ON s.session_id = e.session_id "
                    "GROUP BY s.provider"
                ).fetchall()
            else:
                event_rows = [connection.execute(
                    "SELECT 'antigravity' AS provider, COUNT(*) AS events FROM token_events"
                ).fetchone()]
            for row in event_rows:
                providers.setdefault(
                    str(row["provider"]),
                    {
                        "sessions": 0,
                        "events": 0,
                        "total_tokens": 0,
                        "last_write_at": None,
                        "capture_enabled": False,
                        "backfill_completed_at": None,
                    },
                )["events"] = int(row["events"] or 0)

        if "usage_capture_state" in tables:
            for row in connection.execute(
                "SELECT provider, enabled, backfill_completed_at FROM usage_capture_state"
            ):
                provider = str(row["provider"])
                providers.setdefault(
                    provider,
                    {
                        "sessions": 0,
                        "events": 0,
                        "total_tokens": 0,
                        "last_write_at": None,
                        "capture_enabled": False,
                        "backfill_completed_at": None,
                    },
                )
                providers[provider]["capture_enabled"] = bool(row["enabled"])
                providers[provider]["backfill_completed_at"] = row["backfill_completed_at"]

        status["providers"] = dict(sorted(providers.items()))
        return status
    except sqlite3.Error:
        status["read_error"] = True
        return status
    finally:
        if connection is not None:
            connection.close()


def _session_cost(
    session: UsageSession,
) -> tuple[float, float, float, float, float | None, str, str]:
    cost = session.cost
    if cost is None:
        return 0.0, 0.0, 0.0, 0.0, None, "unpriced", "USD"
    amount = _money(cost.total_usd)
    cached_estimate = _money(cost.cached_usd)
    reported = _money(cost.reported_usd) if cost.reported_usd is not None else None
    return (
        amount,
        cached_estimate,
        _money(cost.uncached_usd),
        _money(cost.savings_usd),
        reported,
        cost.source or "estimated",
        cost.currency or "USD",
    )


def _event_cost(
    event: UsageEvent,
) -> tuple[float, float, float, float, float | None, str, str]:
    cost = event.cost
    if cost is None:
        return 0.0, 0.0, 0.0, 0.0, None, "unpriced", "USD"
    amount = _money(cost.total_usd)
    cached_estimate = _money(cost.cached_usd)
    reported = _money(cost.reported_usd) if cost.reported_usd is not None else None
    return (
        amount,
        cached_estimate,
        _money(cost.uncached_usd),
        _money(cost.savings_usd),
        reported,
        cost.source or "estimated",
        cost.currency or "USD",
    )


def _event_id(provider: str, session_id: str, index: int, event: UsageEvent) -> str:
    identity = _response_identity(event)
    if identity is not None:
        return identity
    material = "|".join((
        provider,
        session_id,
        str(index),
        _timestamp_text(event.timestamp) or "",
        event.model or "",
        str(event.usage.input_tokens),
        str(event.usage.cached_input_tokens),
        str(event.usage.output_tokens),
        str(event.usage.total_tokens),
    ))
    return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()


def _session_row(provider: str, session: UsageSession) -> tuple[Any, ...]:
    native_id = _original_id(provider, str(session.id))
    stored_id = _namespaced_id(provider, native_id)
    event_times = [event.timestamp for event in session.events if event.timestamp is not None]
    timestamp = (
        _timestamp_text(session.start_time)
        or _timestamp_text(session.created_at)
        or min((_timestamp_text(value) for value in event_times if value is not None), default=None)
        or _timestamp_text(session.activity_at)
        or datetime.now(timezone.utc).isoformat()
    )
    model = str(session.model or "unknown").strip() or "unknown"
    cost, cached_estimate, uncached_cost, savings, reported_cost, cost_source, currency = _session_cost(session)
    call_count = max(session.call_count, len(session.events))
    metadata = dict(session.metadata or {})
    metadata.setdefault("token_source", "reported")
    metadata.setdefault("estimated", False)
    step_count = max(int(metadata.get("step_count") or 0), call_count)
    now = datetime.now(timezone.utc).isoformat()
    return (
        stored_id,
        timestamp,
        timestamp[:10],
        model,
        None,
        session.title,
        session.usage.input_tokens,
        session.usage.cached_input_tokens,
        session.usage.output_tokens,
        session.usage.cache_write_tokens,
        session.usage.reasoning_output_tokens,
        session.usage.total_tokens,
        call_count,
        step_count,
        cost,
        len(session.events) - 1,
        now,
        provider,
        2,
        "additive",
        session.usage.cache_write_5m_tokens,
        session.usage.cache_write_1h_tokens,
        cached_estimate,
        uncached_cost,
        savings,
        reported_cost,
        cost_source,
        currency,
        _timestamp_text(session.created_at),
        _timestamp_text(session.start_time),
        _timestamp_text(session.end_time),
        _timestamp_text(session.activity_at),
        session.reasoning_effort,
        _metadata_json(metadata, _SESSION_METADATA_KEYS),
    )


_SESSION_WRITE_COLUMNS = (
    "session_id, timestamp, date, model, workspace, title, input_tokens, "
    "cached_input_tokens, output_tokens, cache_write_tokens, reasoning_output_tokens, "
    "total_tokens, call_count, step_count, cost_usd, last_step_index, updated_at, "
    "provider, usage_semantics_version, cache_write_mode, cache_write_5m_tokens, "
    "cache_write_1h_tokens, cost_cached_estimate_usd, cost_uncached_usd, savings_usd, reported_cost_usd, "
    "cost_source, cost_currency, created_at, start_time, end_time, activity_at, "
    "reasoning_effort, metadata_json"
)
_SESSION_WRITE_PLACEHOLDERS = ",".join("?" for _ in range(34))


def _capture_revision(metadata: dict[str, Any]) -> tuple[int, int, int] | None:
    """Return the stat revision used to guard overlapping transcript hooks."""
    if not metadata.get("capture_source_hash"):
        return None
    try:
        return (
            int(metadata["capture_mtime_ns"]),
            int(metadata["capture_ctime_ns"]),
            int(metadata["capture_size"]),
        )
    except (KeyError, TypeError, ValueError, OverflowError):
        return None


def _source_hash(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized or len(normalized) > 128:
        return None
    if any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789:_-" for character in normalized):
        return None
    return normalized


def _source_manifest(metadata: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Return the safe per-transcript stat revision map from session metadata."""
    manifest: dict[str, dict[str, int]] = {}
    raw_sources = metadata.get("capture_sources")
    if isinstance(raw_sources, dict):
        items = raw_sources.items()
    elif isinstance(raw_sources, list):
        items = (
            (entry.get("capture_source_hash"), entry)
            for entry in raw_sources
            if isinstance(entry, dict)
        )
    else:
        items = ()

    for raw_hash, raw_revision in items:
        source_hash = _source_hash(raw_hash)
        if source_hash is None or not isinstance(raw_revision, dict):
            continue
        try:
            revision = {
                "capture_mtime_ns": int(raw_revision.get("capture_mtime_ns", raw_revision.get("mtime_ns"))),
                "capture_ctime_ns": int(raw_revision.get("capture_ctime_ns", raw_revision.get("ctime_ns"))),
                "capture_size": int(raw_revision.get("capture_size", raw_revision.get("size"))),
            }
        except (TypeError, ValueError, OverflowError):
            continue
        if min(revision.values()) < 0:
            continue
        manifest[source_hash] = revision

    if not manifest:
        source_hash = _source_hash(metadata.get("capture_source_hash"))
        revision = _capture_revision(metadata)
        if source_hash is not None and revision is not None:
            manifest[source_hash] = {
                "capture_mtime_ns": revision[0],
                "capture_ctime_ns": revision[1],
                "capture_size": revision[2],
            }
    return manifest


def _revision_tuple(value: dict[str, int]) -> tuple[int, int, int]:
    return (
        value["capture_mtime_ns"],
        value["capture_ctime_ns"],
        value["capture_size"],
    )


def _response_identity(event: UsageEvent) -> str | None:
    for value in (event.event_id, event.metadata.get("message_id"), event.metadata.get("request_id")):
        if value:
            return str(value)
    return None


def _event_sources(event: UsageEvent) -> set[str]:
    values = event.metadata.get("capture_source_hashes", [])
    values = values if isinstance(values, list) else []
    sources = {source for value in values if (source := _source_hash(value)) is not None}
    if source := _source_hash(event.metadata.get("capture_source_hash")):
        sources.add(source)
    return sources


def _set_event_sources(event: UsageEvent, sources: set[str]) -> None:
    event.metadata = dict(event.metadata or {})
    if not sources:
        event.metadata.pop("capture_source_hash", None)
        event.metadata.pop("capture_source_hashes", None)
        return
    if sources:
        event.metadata["capture_source_hashes"] = sorted(sources)
        if event.metadata.get("capture_source_hash") not in sources:
            event.metadata["capture_source_hash"] = min(sources)


def _deduplicate_responses(
    events: list[UsageEvent],
    revisions: dict[str, dict[str, int]] | None = None,
) -> list[UsageEvent]:
    """Count each response once while retaining every transcript that contains it.

    ``revisions`` (source hash -> stat revision) breaks timestamp ties in favor
    of the event captured from the newest transcript revision.
    """
    def rank(event: UsageEvent) -> tuple[int, int, int]:
        # The other sources may only have seen an earlier streaming block.
        # Their file mtimes cannot establish the revision of the winning block.
        source = _source_hash(event.metadata.get("capture_source_hash"))
        if source and revisions and source in revisions:
            return _revision_tuple(revisions[source])
        return max(
            (_revision_tuple(revisions[source]) for source in _event_sources(event)
             if revisions and source in revisions),
            default=(-1, -1, -1),
        )

    result: list[UsageEvent] = []
    positions: dict[str, int] = {}
    for event in events:
        identity = _response_identity(event)
        if identity is None or identity not in positions:
            if identity is not None:
                positions[identity] = len(result)
            _set_event_sources(event, _event_sources(event))
            result.append(event)
            continue
        index = positions[identity]
        previous = result[index]
        sources = _event_sources(previous) | _event_sources(event)
        # Prefer the final response revision, including corrections at the same timestamp.
        if previous.timestamp is not None and (
            event.timestamp is None or previous.timestamp > event.timestamp
        ):
            winner = previous
        elif previous.timestamp == event.timestamp and revisions and rank(previous) > rank(event):
            winner = previous
        else:
            winner = event
        _set_event_sources(winner, sources)
        result[index] = winner
    return result


def _prepare_capture_session(session: UsageSession) -> UsageSession:
    """Clone a session and annotate events with its transcript source identity."""
    prepared = deepcopy(session)
    metadata = dict(prepared.metadata or {})
    sources = _source_manifest(metadata)
    if sources:
        metadata["capture_sources"] = sources
        if len(sources) == 1:
            source_hash, revision = next(iter(sources.items()))
            metadata["capture_source_hash"] = source_hash
            metadata.update(revision)
            for event in prepared.events:
                event.metadata = dict(event.metadata or {})
                event.metadata.setdefault("capture_source_hash", source_hash)
        elif metadata.get("capture_quality") is None:
            metadata["capture_quality"] = "merged-fragments"
    prepared.metadata = metadata
    events = _deduplicate_responses(prepared.events)
    if len(events) != len(prepared.events):
        prepared.usage = _sum_event_usage(events)
        prepared.cost = _sum_event_cost(events, prepared.cost)
        prepared.call_count = len(events)
    prepared.events = events
    return prepared


def _usage_from_row(row: sqlite3.Row, keys: set[str]) -> TokenUsage:
    # Write-side merge helper: keeps stored values verbatim (no read-side
    # embedded-cache-write normalization).
    return TokenUsage(
        input_tokens=row["input_tokens"] if "input_tokens" in keys else 0,
        cached_input_tokens=row["cached_input_tokens"] if "cached_input_tokens" in keys else 0,
        output_tokens=row["output_tokens"] if "output_tokens" in keys else 0,
        reasoning_output_tokens=(
            row["reasoning_output_tokens"] if "reasoning_output_tokens" in keys else 0
        ),
        total_tokens=row["total_tokens"] if "total_tokens" in keys else 0,
        cache_write_tokens=row["cache_write_tokens"] if "cache_write_tokens" in keys else 0,
        cache_write_5m_tokens=(
            row["cache_write_5m_tokens"] if "cache_write_5m_tokens" in keys else 0
        ),
        cache_write_1h_tokens=(
            row["cache_write_1h_tokens"] if "cache_write_1h_tokens" in keys else 0
        ),
        preserve_total=True,
    )


def _stored_session(
    connection: sqlite3.Connection,
    provider: str,
    stored_id: str,
) -> UsageSession | None:
    row = connection.execute(
        "SELECT * FROM sessions WHERE provider = ? AND session_id = ?",
        (provider, stored_id),
    ).fetchone()
    if row is None:
        return None
    row_keys = set(row.keys())
    event_rows = connection.execute(
        "SELECT * FROM token_events WHERE provider = ? AND session_id = ? ORDER BY step_index",
        (provider, stored_id),
    ).fetchall()
    events: list[UsageEvent] = []
    metadata = _decode_metadata(row["metadata_json"] if "metadata_json" in row_keys else None)
    sources = _source_manifest(metadata)
    only_source = next(iter(sources)) if len(sources) == 1 else None
    for event_row in event_rows:
        event_keys = set(event_row.keys())
        event_metadata = _decode_metadata(
            event_row["metadata_json"] if "metadata_json" in event_keys else None
        )
        if only_source is not None:
            event_metadata.setdefault("capture_source_hash", only_source)
        events.append(UsageEvent(
            timestamp=(
                None
                if "timestamp_missing" in event_keys and bool(event_row["timestamp_missing"])
                else event_row["timestamp"] if "timestamp" in event_keys else None
            ),
            usage=_usage_from_row(event_row, event_keys),
            model=event_row["model"] if "model" in event_keys else row["model"],
            cost=_cost_from_row(event_row),
            event_id=event_row["event_id"] if "event_id" in event_keys else None,
            metadata=event_metadata,
        ))

    return UsageSession(
        id=_original_id(provider, stored_id),
        tool=provider,
        provider=provider,
        model=row["model"],
        title=row["title"] if "title" in row_keys else None,
        created_at=row["created_at"] if "created_at" in row_keys else None,
        start_time=row["start_time"] if "start_time" in row_keys else row["timestamp"],
        end_time=row["end_time"] if "end_time" in row_keys else row["updated_at"] if "updated_at" in row_keys else None,
        activity_at=row["activity_at"] if "activity_at" in row_keys else None,
        reasoning_effort=row["reasoning_effort"] if "reasoning_effort" in row_keys else None,
        usage=_usage_from_row(row, row_keys),
        events=events,
        cost=_cost_from_row(row),
        metadata=metadata,
        call_count=row["call_count"] if "call_count" in row_keys else len(events),
    )


def _sum_event_usage(events: list[UsageEvent]) -> TokenUsage:
    return TokenUsage(
        input_tokens=sum(event.usage.input_tokens for event in events),
        cached_input_tokens=sum(event.usage.cached_input_tokens for event in events),
        output_tokens=sum(event.usage.output_tokens for event in events),
        reasoning_output_tokens=sum(event.usage.reasoning_output_tokens for event in events),
        total_tokens=sum(event.usage.total_tokens for event in events),
        cache_read_tokens=sum(event.usage.cache_read_tokens or 0 for event in events),
        cache_write_tokens=sum(event.usage.cache_write_tokens for event in events),
        cache_write_5m_tokens=sum(event.usage.cache_write_5m_tokens for event in events),
        cache_write_1h_tokens=sum(event.usage.cache_write_1h_tokens for event in events),
        preserve_total=True,
    )


def _sum_event_cost(events: list[UsageEvent], fallback: CostEstimate | None) -> CostEstimate | None:
    costs = [event.cost for event in events if event.cost is not None]
    if not costs:
        return fallback
    reported = (
        sum((cost.reported_usd for cost in costs), Decimal("0"))
        if len(costs) == len(events) and all(cost.reported_usd is not None for cost in costs)
        else None
    )
    currencies = {cost.currency for cost in costs}
    sources = {cost.source for cost in costs}
    return CostEstimate(
        cached_usd=sum((cost.cached_usd for cost in costs), Decimal("0")),
        uncached_usd=sum((cost.uncached_usd for cost in costs), Decimal("0")),
        savings_usd=sum((cost.savings_usd for cost in costs), Decimal("0")),
        reported_usd=reported,
        currency=next(iter(currencies)) if len(currencies) == 1 else "USD",
        source=("reported" if reported is not None else "estimated")
        if sources != {"unpriced"} else "unpriced",
    )


def _time_bound(values: list[datetime | None], *, latest: bool) -> datetime | None:
    present = [value for value in values if value is not None]
    if not present:
        return None
    return max(present) if latest else min(present)


def _current_sources(
    incoming: dict[str, dict[str, int]], stored: dict[str, dict[str, int]],
) -> dict[str, dict[str, int]]:
    """Reject stale transcript fragments before they can update any session."""
    return {
        source: revision for source, revision in incoming.items()
        if source not in stored or _revision_tuple(revision) >= _revision_tuple(stored[source])
    }


def _merge_capture_snapshots(
    connection: sqlite3.Connection,
    provider: str,
    stored_id: str,
    incoming: UsageSession,
    stored_sources: dict[str, dict[str, int]],
    *,
    copied_responses: bool = False,
) -> UsageSession | None:
    """Replace only the source fragments revised by an incoming snapshot."""
    incoming_metadata = dict(incoming.metadata or {})
    incoming_sources = _source_manifest(incoming_metadata)
    if not incoming_sources:
        return None
    if len(incoming_sources) > 1:
        missing_source = any(
            not _event_sources(event).intersection(incoming_sources)
            for event in incoming.events
        )
        if missing_source:
            raise ValueError("merged events must identify their source transcript")

    old_session = _stored_session(connection, provider, stored_id)
    if old_session is None:
        return None
    accepted_sources = _current_sources(incoming_sources, stored_sources)
    if not accepted_sources:
        return None

    events = []
    for event in old_session.events:
        event_sources = _event_sources(event)
        if not event_sources and len(stored_sources) == 1:
            event_sources = set(stored_sources)
        # A resumed transcript can finish an earlier session's response,
        # but it cannot tell us which other responses that session removed.
        remaining = event_sources if copied_responses else event_sources - accepted_sources.keys()
        if remaining or not event_sources:
            _set_event_sources(event, remaining)
            events.append(event)
    for event in incoming.events:
        event_sources = _event_sources(event)
        if not event_sources and len(incoming_sources) == 1:
            event_sources = set(incoming_sources)
        accepted = event_sources.intersection(accepted_sources)
        if accepted:
            _set_event_sources(event, accepted)
            events.append(event)
    sources = dict(stored_sources)
    sources.update(accepted_sources)
    events = _deduplicate_responses(events, sources)
    events.sort(
        key=lambda event: (
            event.timestamp is None,
            event.timestamp or datetime.max.replace(tzinfo=timezone.utc),
            event.event_id or "",
        )
    )

    metadata = dict(old_session.metadata or {})
    metadata.update(incoming_metadata)
    metadata["capture_sources"] = sources
    if len(sources) > 1:
        metadata["capture_quality"] = "merged-fragments"
        composite = "merged:" + hashlib.sha256(
            "\n".join(sorted(sources)).encode("utf-8")
        ).hexdigest()
        metadata["capture_source_hash"] = composite
        metadata.pop("capture_mtime_ns", None)
        metadata.pop("capture_ctime_ns", None)
        metadata.pop("capture_size", None)
    else:
        source_hash, revision = next(iter(sources.items()))
        metadata["capture_source_hash"] = source_hash
        metadata.update(revision)

    event_times = [event.timestamp for event in events]
    usage = _sum_event_usage(events)
    return UsageSession(
        id=incoming.id,
        tool=provider,
        provider=provider,
        model=incoming.model or old_session.model,
        title=incoming.title or old_session.title,
        created_at=old_session.created_at or incoming.created_at,
        start_time=_time_bound([old_session.start_time, incoming.start_time, *event_times], latest=False),
        end_time=_time_bound([old_session.end_time, incoming.end_time, *event_times], latest=True),
        activity_at=_time_bound([old_session.activity_at, incoming.activity_at, *event_times], latest=True),
        reasoning_effort=incoming.reasoning_effort or old_session.reasoning_effort,
        usage=usage,
        events=events,
        cost=_sum_event_cost(events, incoming.cost or old_session.cost),
        metadata=metadata,
        call_count=len(events) if events else max(incoming.call_count, old_session.call_count),
    )


def _fold_antigravity_id(connection: sqlite3.Connection, session_id: str) -> None:
    """Fold the old prefixed snapshot while holding the writer's transaction."""
    native_id = _namespaced_id("antigravity", session_id)
    prefixed_id = f"antigravity:{native_id}"
    raw_exists = connection.execute(
        "SELECT 1 FROM sessions WHERE session_id = ?", (native_id,),
    ).fetchone() is not None
    if raw_exists:
        connection.execute(
            "DELETE FROM token_events WHERE provider = 'antigravity' AND session_id = ?",
            (prefixed_id,),
        )
        connection.execute(
            "DELETE FROM sessions WHERE provider = 'antigravity' AND session_id = ?",
            (prefixed_id,),
        )
    else:
        connection.execute(
            "UPDATE sessions SET session_id = ? WHERE provider = 'antigravity' AND session_id = ?",
            (native_id, prefixed_id),
        )
        connection.execute(
            "UPDATE token_events SET session_id = ? WHERE provider = 'antigravity' AND session_id = ?",
            (native_id, prefixed_id),
        )


def _upsert_session(
    connection: sqlite3.Connection, provider: str, session: UsageSession, *, copied_responses: bool = False,
) -> bool:
    session = _prepare_capture_session(session)
    values = _session_row(provider, session)
    existing = connection.execute(
        "SELECT metadata_json, call_count, total_tokens FROM sessions WHERE session_id = ? AND provider = ?",
        (values[0], provider),
    ).fetchone()
    if copied_responses and existing is None:
        return False
    if existing is not None:
        stored_metadata = _decode_metadata(existing["metadata_json"])
        incoming_metadata = dict(session.metadata or {})
        stored_source = stored_metadata.get("capture_source_hash")
        incoming_source = incoming_metadata.get("capture_source_hash")
        replace_snapshot = False
        if provider == "antigravity":
            incoming_rank = _token_origin_rank(provider, incoming_metadata)
            stored_rank = _token_origin_rank(provider, stored_metadata)
            # Estimates from different paths are competing snapshots of the
            # same conversation. Copied transcripts can shift event indexes.
            alternate_estimate = (
                incoming_metadata.get("estimated") is True
                and stored_metadata.get("estimated") is True
                and incoming_source and stored_source and incoming_source != stored_source
            )
            if incoming_rank < stored_rank:
                return False
            if incoming_rank > stored_rank:
                replace_snapshot = True
            elif incoming_rank >= 1 or alternate_estimate:
                # Keep the fuller snapshot across pruning or migration.
                # ``values``: total_tokens at 11, call_count at 12.
                if (values[12], values[11]) < (existing["call_count"], existing["total_tokens"]):
                    return False
                replace_snapshot = True
        stored_sources = {} if replace_snapshot else _source_manifest(stored_metadata)
        incoming_sources = _source_manifest(incoming_metadata)
        if copied_responses:
            # A fragment must never replace an unrevisioned legacy snapshot.
            if not stored_sources or not incoming_sources:
                return False
            if all(stored_sources.get(key) == revision for key, revision in incoming_sources.items()):
                return False
        if replace_snapshot:
            stored_source = None
        stored_revision = _capture_revision(stored_metadata)
        incoming_revision = _capture_revision(incoming_metadata)
        if stored_sources and not incoming_sources:
            # A missing transcript can make Codex fall back to the coarse
            # state_5.sqlite total. Never let that unrevisioned fallback erase
            # a richer transcript-backed snapshot.
            return False
        if stored_sources and incoming_sources:
            merged_session = _merge_capture_snapshots(
                connection,
                provider,
                values[0],
                session,
                stored_sources,
                copied_responses=copied_responses,
            )
            if merged_session is None:
                return False
            session = merged_session
            values = _session_row(provider, session)
        elif stored_source and not incoming_source:
            # Preserve compatibility with rows written before source manifests
            # were introduced.
            return False
        if (
            not stored_sources
            and stored_source
            and incoming_source == stored_source
            and stored_revision is not None
            and incoming_revision is not None
            and incoming_revision < stored_revision
        ):
            # An overlapping Stop/Interrupt/SessionEnd hook may finish later
            # after parsing an older version of an appended rollout.
            return False

    connection.execute(
        f"INSERT INTO sessions ({_SESSION_WRITE_COLUMNS}) VALUES ({_SESSION_WRITE_PLACEHOLDERS}) "
        "ON CONFLICT(session_id) DO UPDATE SET "
        "timestamp=excluded.timestamp, date=excluded.date, model=excluded.model, "
        "workspace=excluded.workspace, title=excluded.title, input_tokens=excluded.input_tokens, "
        "cached_input_tokens=excluded.cached_input_tokens, output_tokens=excluded.output_tokens, "
        "cache_write_tokens=excluded.cache_write_tokens, "
        "reasoning_output_tokens=excluded.reasoning_output_tokens, "
        "total_tokens=excluded.total_tokens, call_count=excluded.call_count, "
        "step_count=excluded.step_count, cost_usd=excluded.cost_usd, "
        "last_step_index=excluded.last_step_index, updated_at=excluded.updated_at, "
        "provider=excluded.provider, usage_semantics_version=excluded.usage_semantics_version, "
        "cache_write_mode=excluded.cache_write_mode, "
        "cache_write_5m_tokens=excluded.cache_write_5m_tokens, "
        "cache_write_1h_tokens=excluded.cache_write_1h_tokens, "
        "cost_cached_estimate_usd=excluded.cost_cached_estimate_usd, "
        "cost_uncached_usd=excluded.cost_uncached_usd, savings_usd=excluded.savings_usd, "
        "reported_cost_usd=excluded.reported_cost_usd, cost_source=excluded.cost_source, "
        "cost_currency=excluded.cost_currency, created_at=excluded.created_at, "
        "start_time=excluded.start_time, end_time=excluded.end_time, "
        "activity_at=excluded.activity_at, reasoning_effort=excluded.reasoning_effort, "
        "metadata_json=excluded.metadata_json",
        values,
    )

    stored_id = values[0]
    stored_tiers: dict[str, tuple[str, tuple[Any, ...]]] = {}
    stored_request_sizes: dict[str, int] = {}
    tier_identity_fields = (
        "model", "input_tokens", "cached_input_tokens", "output_tokens", "cache_write_tokens",
        "reasoning_output_tokens", "total_tokens", "cache_write_5m_tokens", "cache_write_1h_tokens",
    )
    if provider == "codex":
        for row in connection.execute(
            f"SELECT event_id, metadata_json, {', '.join(tier_identity_fields)} "
            "FROM token_events WHERE provider = ? AND session_id = ?",
            (provider, stored_id),
        ):
            stored_metadata = _decode_metadata(row["metadata_json"])
            tier = stored_metadata.get("service_tier")
            size = stored_metadata.get("request_input_tokens")
            if (row["event_id"] and type(size) is int and size >= 0
                    and _request_size_eligible(provider, stored_metadata, session.metadata)):
                stored_request_sizes[row["event_id"]] = size
            if row["event_id"] and isinstance(tier, str) and tier in _CODEX_SERVICE_TIERS:
                stored_tiers[row["event_id"]] = (tier, tuple(row[field] for field in tier_identity_fields))
    connection.execute(
        "DELETE FROM token_events WHERE provider = ? AND session_id = ?",
        (provider, stored_id),
    )
    for index, event in enumerate(session.events):
        (
            event_cost,
            event_cached_estimate,
            event_uncached_cost,
            event_savings,
            event_reported_cost,
            source,
            currency,
        ) = _event_cost(event)
        event_model = str(event.model or session.model or "unknown").strip() or "unknown"
        event_timestamp = _timestamp_text(event.timestamp) or values[1]
        usage = event.usage
        event_id = _event_id(provider, stored_id, index, event)
        event_metadata = dict(event.metadata or {})
        size = event_metadata.get("request_input_tokens")
        eligible = _request_size_eligible(provider, event_metadata, session.metadata)
        if not eligible or type(size) is not int or size < 0:
            event_metadata.pop("request_input_tokens", None)
            if eligible and event_id in stored_request_sizes:
                event_metadata["request_input_tokens"] = stored_request_sizes[event_id]
        clear_tier = event_metadata.pop("_clear_service_tier", False) is True
        tier = event_metadata.get("service_tier")
        if clear_tier or provider != "codex" or not isinstance(tier, str) or tier not in _CODEX_SERVICE_TIERS:
            event_metadata.pop("service_tier", None)
            prior = stored_tiers.get(event_id) if provider == "codex" else None
            identity = (event_model, *(getattr(usage, field) for field in tier_identity_fields[1:]))
            if not clear_tier and tier is None and prior is not None and prior[1] == identity:
                event_metadata["service_tier"] = prior[0]
        connection.execute(
            """INSERT INTO token_events (
                session_id, step_index, timestamp, timestamp_missing, model, input_tokens,
                cached_input_tokens, output_tokens, cache_write_tokens,
                reasoning_output_tokens, total_tokens, cost_usd, provider,
                usage_semantics_version, cache_write_mode, cache_write_5m_tokens,
                cache_write_1h_tokens, event_id, cost_cached_estimate_usd,
                cost_uncached_usd, savings_usd,
                reported_cost_usd, cost_source, cost_currency, metadata_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                stored_id,
                index,
                event_timestamp,
                int(event.timestamp is None),
                event_model,
                usage.input_tokens,
                usage.cached_input_tokens,
                usage.output_tokens,
                usage.cache_write_tokens,
                usage.reasoning_output_tokens,
                usage.total_tokens,
                event_cost,
                provider,
                2,
                "additive",
                usage.cache_write_5m_tokens,
                usage.cache_write_1h_tokens,
                event_id,
                event_cached_estimate,
                event_uncached_cost,
                event_savings,
                event_reported_cost,
                source,
                currency,
                _metadata_json(event_metadata, _EVENT_METADATA_KEYS),
            ),
        )
    return True


def _owned_snapshot(
    connection: sqlite3.Connection, provider: str, session: UsageSession,
) -> UsageSession | None:
    """Resolve response ownership while holding the snapshot writer's lock."""
    wanted = sorted({identity for event in session.events if (identity := _response_identity(event))})
    stored_id = _namespaced_id(provider, session.id)
    owners: dict[str, sqlite3.Row] = {}
    for offset in range(0, len(wanted), 500):
        batch = wanted[offset:offset + 500]
        marks = ",".join("?" for _ in batch)
        for row in connection.execute(
            f"SELECT event_id, session_id, timestamp, timestamp_missing, metadata_json FROM token_events "
            f"WHERE provider=? AND event_id IN ({marks}) AND session_id != ?",
            (provider, *batch, stored_id),
        ):
            owners.setdefault(str(row["event_id"]), row)
    if not owners:
        return session

    kept: list[UsageEvent] = []
    updates: dict[str, list[UsageEvent]] = {}
    for event in session.events:
        identity = _response_identity(event)
        owner = owners.get(identity) if identity else None
        if owner is None:
            kept.append(event)
        elif provider == "claude-code" and event.timestamp is not None:
            # Claude records cumulative usage for each message. The first
            # session keeps ownership, even if a later copy finishes the call.
            previous = None if owner["timestamp_missing"] else _timestamp(owner["timestamp"])
            if previous is None or event.timestamp > previous or (
                event.timestamp == previous
                and _decode_metadata(owner["metadata_json"]).get("capture_source_hash") in _event_sources(event)
            ):
                updates.setdefault(owner["session_id"], []).append(event)

    existing = connection.execute(
        "SELECT metadata_json FROM sessions WHERE provider=? AND session_id=?", (provider, stored_id),
    ).fetchone()
    if updates:
        stored = _source_manifest(_decode_metadata(existing["metadata_json"])) if existing else {}
        sources = _current_sources(_source_manifest(session.metadata), stored)
        for owner_id, events in updates.items():
            observed_sources = {source for event in events for source in _event_sources(event)}
            current = {key: sources[key] for key in observed_sources if key in sources}
            if not current:
                continue
            fragment = UsageSession(
                id=_original_id(provider, owner_id), tool=provider,
                events=[event for event in events if _event_sources(event).intersection(current)],
                metadata={"capture_sources": current},
            )
            _upsert_session(connection, provider, fragment, copied_responses=True)
    if not kept and existing is None:
        return None
    return replace(
        session, events=kept, usage=_sum_event_usage(kept),
        cost=_sum_event_cost(kept, None), call_count=len(kept),
    )


def write_usage_sessions(
    provider: str, sessions: Iterable[UsageSession], db_path: str | Path | None = None,
    *, deadline: float | None = None,
) -> int:
    """Atomically replace snapshots; preserve the existing writer API.

    ``deadline`` is an optional ``time.monotonic()`` value. Busy waits are
    bounded to the remaining time and ``UsageStoreDeadlineExceeded`` is raised
    (without retrying) once it passes.
    """
    return len(_write_usage_sessions(provider, sessions, db_path, deadline=deadline))


def write_owned_usage_sessions(
    provider: str, sessions: Iterable[UsageSession], db_path: str | Path | None = None,
    *, deadline: float | None = None,
) -> list[UsageSession]:
    """Claim response IDs and write snapshots in one BEGIN IMMEDIATE transaction.

    Existing owners keep copied responses, including later Claude usage
    observations for the same message. Earlier snapshots in this batch
    claim unowned responses before later snapshots can see them. Return the
    accepted incoming snapshots after filtering, for capture counts.
    """
    return _write_usage_sessions(
        provider, sessions, db_path, resolve_ownership=True, deadline=deadline,
    )


def _write_usage_sessions(
    provider: str,
    sessions: Iterable[UsageSession],
    db_path: str | Path | None = None,
    *, resolve_ownership: bool = False,
    deadline: float | None = None,
) -> list[UsageSession]:
    """Atomically upsert full session snapshots and replace their event rows.

    Replaying a snapshot is idempotent. Replacing its event list also removes
    stale tail events after a corrected or shorter transcript parse.
    """
    canonical = _canonical_provider(provider)
    prepared = list(sessions)
    if not prepared:
        return []
    for session in prepared:
        session_provider = _canonical_provider(session.provider or session.tool)
        if session_provider != canonical:
            raise ValueError(
                f"session provider {session_provider!r} does not match writer provider {canonical!r}"
            )
        if not str(session.id).strip():
            raise ValueError("usage session id must be non-empty")

    path = resolve_db_path(db_path)
    ensure_schema(path, deadline=deadline)
    for attempt in range(_WRITE_ATTEMPTS):
        connection = _connect_read_write(path, deadline)
        try:
            connection.execute("BEGIN IMMEDIATE")
            written = []
            for session in prepared:
                if canonical == "antigravity":
                    _fold_antigravity_id(connection, session.id)
                if resolve_ownership:
                    session = _prepare_capture_session(session)
                    session = _owned_snapshot(connection, canonical, session)
                    if session is None:
                        continue
                if _upsert_session(connection, canonical, session):
                    written.append(session)
            _bound_busy_timeout(connection, deadline)
            connection.commit()
            return written
        except sqlite3.OperationalError as exc:
            if connection.in_transaction:
                connection.rollback()
            locked = "locked" in str(exc).casefold() or "busy" in str(exc).casefold()
            if not locked or attempt + 1 >= _WRITE_ATTEMPTS:
                raise
            delay = 0.05 * (2 ** attempt)
            if deadline is not None:
                if time.monotonic() + delay >= deadline:
                    raise UsageStoreDeadlineExceeded("usage store deadline exceeded") from exc
            time.sleep(delay)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


def read_t3_capture_fingerprints(db_path: str | Path | None = None) -> dict[str, str]:
    """Read T3 import checkpoints without hydrating usage sessions or events."""
    path = resolve_db_path(db_path)
    if not path.is_file():
        return {}
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        rows = connection.execute(
            "SELECT session_id, metadata_json FROM sessions "
            "WHERE provider = 'antigravity' AND metadata_json LIKE '%\"t3_capture_fingerprint\"%'"
        )
        fingerprints = {}
        for row in rows:
            fingerprint = _decode_metadata(row["metadata_json"]).get("t3_capture_fingerprint")
            if isinstance(fingerprint, str):
                fingerprints[_original_id("antigravity", str(row["session_id"]))] = fingerprint
        return fingerprints
    except (OSError, sqlite3.Error):
        # Older stores have no checkpoints, so perform a normal import.
        return {}
    finally:
        if connection is not None:
            connection.close()


def find_event_owners(
    provider: str,
    event_ids: Iterable[str],
    db_path: str | Path | None = None,
) -> dict[str, str]:
    """Map stored event IDs to the (native) session ID that currently owns them.

    Read-only and additive. Writers use it to avoid counting the same provider
    response under a second session, such as when a resumed transcript copies
    earlier history. An absent or unreadable database yields an empty mapping.
    """
    canonical = _canonical_provider(provider)
    wanted = sorted({str(value) for value in event_ids if value})
    path = resolve_db_path(db_path)
    if not wanted or not path.is_file():
        return {}
    owners: dict[str, str] = {}
    connection: sqlite3.Connection | None = None
    try:
        connection = _connect_read_only(path)
        for start in range(0, len(wanted), 500):
            chunk = wanted[start:start + 500]
            marks = ",".join("?" for _ in chunk)
            for row in connection.execute(
                "SELECT event_id, session_id FROM token_events "
                f"WHERE provider = ? AND event_id IN ({marks})",
                (canonical, *chunk),
            ):
                owners.setdefault(str(row["event_id"]), _original_id(canonical, str(row["session_id"])))
    except sqlite3.Error:
        return {}
    finally:
        if connection is not None:
            connection.close()
    return owners


__all__ = [
    "DB_PATH_ENV_VAR",
    "DEFAULT_DB_RELATIVE_PATH",
    "LEGACY_DB_RELATIVE_PATH",
    "ensure_schema",
    "find_event_owners",
    "get_usage_store_status",
    "is_provider_capture_enabled",
    "mark_provider_capture_enabled",
    "read_usage_sessions",
    "read_store_health",
    "resolve_db_path",
    "write_usage_sessions",
    "write_owned_usage_sessions",
]
