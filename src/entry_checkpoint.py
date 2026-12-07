"""Disposable SQLite sidecar checkpoint for serialized session entries."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import sqlite3
import stat
import tempfile
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote

from .parsers.compact_events import CompactUsageEvents
from .parsers.entry_codec import CodecError, UnsupportedValue, decode_entry, encode_entry

CHECKPOINT_ENV_VAR = "AI_USAGE_ENTRY_CHECKPOINT"
CHECKPOINT_PATH_ENV_VAR = "AI_USAGE_ENTRY_CHECKPOINT_PATH"
FORMAT_VERSION = 1
DEFAULT_MAX_BYTES = 256 * 2**20
DEFAULT_MAX_ROW_BYTES = 8 * 2**20
_BUSY_TIMEOUT_MS = 200
_QUERY_CHUNK_SIZE = 500
_REBUILD_OVERHEAD_BYTES = 65_536
_EMPTY_DB_BYTES = 16_384
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_SQLITE_HEADER_PREFIX = b"SQLite format 3\x00"
_DEFAULT_CHECKPOINT_NAME = "entry-checkpoint.sqlite3"
_STALE_TEMP_AGE_SECONDS = 600.0
_TIMESTAMP_KEYS = ("created_at", "start_time", "end_time", "activity_at")
_NONNEGATIVE_INT_KEYS = (
    "call_count",
    "uncached_input",
    "cached_input",
    "total_input",
    "cache_write",
    "output",
    "reasoning_output",
    "total_tokens",
)

_LOGGER = logging.getLogger(__name__)

_META_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    format_version INTEGER NOT NULL,
    code_fingerprint TEXT NOT NULL,
    db_identity TEXT NOT NULL
)
"""

_ENTRIES_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS entries (
    source_key TEXT NOT NULL,
    original_id TEXT NOT NULL,
    marker TEXT NOT NULL,
    tz TEXT NOT NULL,
    pricing_fp TEXT NOT NULL,
    used_models TEXT NOT NULL,
    sort_key TEXT NOT NULL,
    doc TEXT NOT NULL,
    arrays BLOB NOT NULL,
    PRIMARY KEY (source_key, original_id)
)
"""


def checkpoint_enabled() -> bool:
    """Return True only when AI_USAGE_ENTRY_CHECKPOINT=1 is set."""
    return os.environ.get(CHECKPOINT_ENV_VAR, "").strip() == "1"


def default_cache_dir() -> Path:
    """Return our own cache dir (never affected by the path override env var)."""
    return Path.home() / "Library" / "Caches" / "ai-usage"


def default_checkpoint_path() -> Path:
    """Return the default or env-overridden checkpoint SQLite file path."""
    override = os.environ.get(CHECKPOINT_PATH_ENV_VAR, "").strip()
    if override:
        return Path(override).expanduser()
    return default_cache_dir() / _DEFAULT_CHECKPOINT_NAME


def db_identity_for(path: str | Path) -> tuple[str, int, int]:
    """Return ``(resolved_path, st_dev, st_ino)`` for ``path`` (``0, 0`` if absent)."""
    resolved = Path(path).expanduser().resolve()
    try:
        stat_result = resolved.stat()
    except OSError:
        return (str(resolved), 0, 0)
    return (str(resolved), int(stat_result.st_dev), int(stat_result.st_ino))


def _canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _encode_marker(marker: Any) -> str | None:
    try:
        return _canonical_json(marker)
    except (TypeError, ValueError):
        return None


def _is_sqlite_busy(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and (code & 0xFF) in (5, 6):
        return True
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _is_sqlite_os_error(exc: sqlite3.Error) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if code is not None and (code & 0xFF) in (3, 8, 10, 13, 14):
        return True
    msg = str(exc).lower()
    return any(
        needle in msg
        for needle in ("readonly", "unable to open", "disk full", "no space", "permission", "i/o error")
    )


def _chmod_if_exists(path: Path, mode: int) -> None:
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _precreate_0600(path: Path) -> None:
    fd = os.open(path, os.O_CREAT | os.O_RDWR | _O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _precreate_wal_sidecars_0600(db_path: Path, *, include_db: bool = True) -> None:
    if include_db:
        _precreate_0600(db_path)
    _precreate_0600(Path(f"{db_path}-wal"))
    _precreate_0600(Path(f"{db_path}-shm"))


def _is_wal_sqlite_file(db_path: Path) -> bool:
    try:
        fd = os.open(db_path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return False
    try:
        hdr = os.read(fd, 20)
    except OSError:
        return False
    finally:
        os.close(fd)
    return len(hdr) >= 20 and hdr[:16] == _SQLITE_HEADER_PREFIX and hdr[18] == 2 and hdr[19] == 2


def _open_lock_file(lock_path: Path) -> tuple[int, bool]:
    uid = os.getuid()
    for _ in range(3):
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_RDWR | _O_NOFOLLOW, 0o600)
            created = True
            pre_st: os.stat_result | None = None
        except FileExistsError:
            try:
                pre_st = os.lstat(lock_path)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(pre_st.st_mode) or pre_st.st_uid != uid:
                raise OSError(f"Refusing to use lock file at {lock_path}")
            try:
                fd = os.open(lock_path, os.O_RDWR | _O_NOFOLLOW)
            except FileNotFoundError:
                continue
            created = False
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                raise OSError(f"Refusing to use lock file at {lock_path}")
            if pre_st is not None and (st.st_dev, st.st_ino) != (pre_st.st_dev, pre_st.st_ino):
                raise OSError(f"Refusing to use lock file at {lock_path}: file changed while opening")
            if created:
                os.fchmod(fd, 0o600)
            return fd, created
        except Exception:
            try:
                os.close(fd)
            except OSError:
                pass
            raise
    raise OSError(f"Refusing to use lock file at {lock_path}")


def _acquire_exclusive_lock(lock_path: Path, timeout_s: float) -> tuple[int, bool] | None:
    fd, created = _open_lock_file(lock_path)
    try:
        deadline = time.monotonic() + max(0.0, timeout_s)
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return fd, created
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return None
                time.sleep(0.01)
            except OSError as exc:
                if exc.errno in (11, 35):  # EAGAIN / EWOULDBLOCK / EACCES
                    if time.monotonic() >= deadline:
                        os.close(fd)
                        return None
                    time.sleep(0.01)
                else:
                    raise
    except Exception:
        try:
            os.close(fd)
        except OSError:
            pass
        raise


def _release_exclusive_lock(lock_fd: int | None) -> None:
    if lock_fd is None:
        return
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(lock_fd)
    except OSError:
        pass


def _safe_ro_uri(db_path: Path, *, immutable: bool = False) -> str:
    encoded = quote(str(db_path), safe="/", errors="surrogateescape")
    suffix = "&immutable=1" if immutable else ""
    return f"file:{encoded}?mode=ro{suffix}"


def _unlink_wal_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        try:
            Path(f"{db_path}{suffix}").unlink(missing_ok=True)
        except OSError:
            pass


def _link_no_follow(src: Path, dst: Path) -> None:
    st = os.lstat(src)
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"Refusing to move non-regular file at {src}")
    if os.link in os.supports_follow_symlinks:
        os.link(src, dst, follow_symlinks=False)
        return
    os.link(src, dst)
    post_st = os.lstat(dst)
    if not stat.S_ISREG(post_st.st_mode) or (post_st.st_dev, post_st.st_ino) != (st.st_dev, st.st_ino):
        try:
            os.unlink(dst)
        except OSError:
            pass
        raise OSError(f"Refusing to move non-regular file at {src}")


def _is_our_temp_name(name: str) -> bool:
    """True for ``.<checkpoint>.<token>.tmp`` rebuild temp names and their WAL/SHM sidecars."""
    return re.fullmatch(
        rf"\.{re.escape(_DEFAULT_CHECKPOINT_NAME)}\.[A-Za-z0-9_]+\.tmp(-wal|-shm)?", name
    ) is not None


def _cleanup_stale_temp_files(directory: Path, checkpoint_name: str) -> None:
    """Best-effort removal of rebuild temps (and sidecars) orphaned by a killed process."""
    pattern = re.compile(
        rf"\.{re.escape(checkpoint_name)}\.[A-Za-z0-9_]+\.tmp(-wal|-shm)?"
    )
    cutoff = time.time() - _STALE_TEMP_AGE_SECONDS
    try:
        uid = os.getuid()
        for child in os.scandir(directory):
            if pattern.fullmatch(child.name) is None:
                continue
            try:
                st = child.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_uid != uid or st.st_mtime > cutoff:
                    continue
                os.unlink(child.path)
            except OSError:
                continue
    except OSError:
        return


def _checkpoint_total_bytes(db_path: Path) -> int:
    total = 0
    for candidate in (db_path, Path(f"{db_path}-wal")):
        try:
            total += candidate.stat().st_size
        except OSError:
            pass
    return total


def _encoded_row_bytes(
    source_key: str,
    original_id: str,
    marker_json: str,
    tz: str,
    pricing_fp: str,
    used_models_json: str,
    sort_key_json: str,
    doc: str,
    arrays: bytes,
) -> int:
    return (
        len(doc.encode("utf-8"))
        + len(arrays)
        + len(marker_json.encode("utf-8"))
        + len(used_models_json.encode("utf-8"))
        + len(sort_key_json.encode("utf-8"))
        + len(source_key.encode("utf-8"))
        + len(original_id.encode("utf-8"))
        + len(tz.encode("utf-8"))
        + len(pricing_fp.encode("utf-8"))
    )


def _validate_decoded_entry(
    original_id: str,
    decoded: tuple[dict[str, Any], frozenset[tuple[str | None, str]], Any],
) -> None:
    """Validate identity and required aggregator fields on a decoded checkpoint row."""
    serialized, _used_models, sort_key = decoded
    if type(sort_key) is not str:
        raise CodecError("Entry sort_key must be a str")
    if type(serialized) is not dict:
        raise CodecError("Entry doc must be a dict")
    entry_id = serialized.get("id")
    if type(entry_id) is not str or entry_id != original_id:
        raise CodecError("Entry id mismatch")
    entry_tool = serialized.get("tool")
    if type(entry_tool) is not str or not entry_tool:
        raise CodecError("Entry tool must be a non-empty str")

    has_timestamp = False
    for ts_key in _TIMESTAMP_KEYS:
        if ts_key not in serialized:
            raise CodecError(f"Entry missing {ts_key}")
        ts_val = serialized[ts_key]
        if ts_val is not None:
            if type(ts_val) is not str:
                raise CodecError(f"Entry {ts_key} must be a str or None")
            if ts_val:
                has_timestamp = True

    if "usage_events" not in serialized:
        raise CodecError("Entry missing usage_events")
    raw_events = serialized["usage_events"]
    if isinstance(raw_events, CompactUsageEvents):
        event_count = len(raw_events)
    elif type(raw_events) is list:
        if not all(type(event) is dict for event in raw_events):
            raise CodecError("Entry usage_events items must be dicts")
        event_count = len(raw_events)
    else:
        raise CodecError("Entry usage_events must be a list or CompactUsageEvents")

    if not has_timestamp and event_count == 0:
        raise CodecError("Entry missing session timestamps and usage_events")

    for count_key in _NONNEGATIVE_INT_KEYS:
        val = serialized.get(count_key)
        if type(val) is not int or val < 0:
            raise CodecError(f"Entry {count_key} must be a non-negative int")

    bounds = serialized.get("_usage_bounds")
    if bounds is not None and (
        type(bounds) is not tuple
        or len(bounds) != 2
        or not isinstance(bounds[0], datetime)
        or not isinstance(bounds[1], datetime)
    ):
        raise CodecError("Entry _usage_bounds must be a 2-tuple of datetimes")


class EntryCheckpoint:
    """Private, disposable SQLite checkpoint sidecar for serialized session entries."""

    def __init__(
        self,
        path: str | Path,
        *,
        db_identity: tuple[str, int, int],
        code_fingerprint: str,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_row_bytes: int = DEFAULT_MAX_ROW_BYTES,
    ) -> None:
        self.path = Path(path).expanduser()
        self.db_identity = (str(db_identity[0]), int(db_identity[1]), int(db_identity[2]))
        self.code_fingerprint = str(code_fingerprint)
        self.max_bytes = int(max_bytes)
        self.max_row_bytes = int(max_row_bytes)
        self._db_identity_json = _canonical_json(list(self.db_identity))
        self._os_error_logged = False
        self.skipped_row_counts: dict[str, int] = {
            "bad_marker": 0,
            "encode_error": 0,
            "over_row_cap": 0,
            "decode_error": 0,
        }

    def _log_os_error_once(self, exc: BaseException) -> None:
        if not self._os_error_logged:
            self._os_error_logged = True
            _LOGGER.warning("Entry checkpoint unavailable at %s: %s", self.path, exc)

    def _meta_matches(self, conn: sqlite3.Connection) -> bool:
        try:
            rows = conn.execute(
                "SELECT format_version, code_fingerprint, db_identity FROM meta"
            ).fetchall()
        except sqlite3.Error:
            return False
        if len(rows) != 1:
            return False
        format_version, code_fp, db_id_json = rows[0]
        return (
            type(format_version) is int
            and format_version == FORMAT_VERSION
            and code_fp == self.code_fingerprint
            and db_id_json == self._db_identity_json
        )

    def _owned_paths(self) -> tuple[Path, ...]:
        return (
            self.path,
            Path(f"{self.path}-wal"),
            Path(f"{self.path}-shm"),
            Path(f"{self.path}.lock"),
        )

    def _usage_db_collision(self, extra_candidates: Iterable[Path] = ()) -> str | None:
        """Return a reason if any file we own would alias the usage DB (or its sidecars/backups)."""
        usage_path = self.db_identity[0]
        if not usage_path:
            return None
        suffixes = ("", "-wal", "-shm", "-journal")
        names = {f"{usage_path}{suffix}".casefold() for suffix in suffixes}
        backups = (str(Path(usage_path).parent / "backups") + os.sep).casefold()
        usage_inodes: set[tuple[int, int]] = set()
        if self.db_identity[2]:
            usage_inodes.add((self.db_identity[1], self.db_identity[2]))
        for suffix in suffixes:
            try:
                st = os.stat(f"{usage_path}{suffix}")
            except OSError:
                continue
            usage_inodes.add((int(st.st_dev), int(st.st_ino)))
        for candidate in (*self._owned_paths(), *extra_candidates):
            try:
                resolved = str(candidate.resolve())
            except (OSError, RuntimeError):
                resolved = os.path.abspath(candidate)
            folded = resolved.casefold()
            if folded in names or folded.startswith(backups):
                return f"{candidate} is the usage database, one of its sidecars, or inside its backups dir"
            try:
                st = os.stat(candidate)
            except OSError:
                continue
            if (int(st.st_dev), int(st.st_ino)) in usage_inodes:
                return f"{candidate} is a hardlink to the usage database"
        return None

    def _refuse(self, reason: str) -> None:
        self._log_os_error_once(OSError(f"Refusing to use checkpoint path: {reason}"))

    def _refused_usage_db(self) -> bool:
        reason = self._usage_db_collision()
        if reason is None:
            return False
        self._refuse(reason)
        return True

    def _in_default_cache_dir(self) -> bool:
        try:
            return self.path.parent.resolve() == default_cache_dir().resolve()
        except (OSError, RuntimeError):
            return False

    def _classify_existing(self) -> tuple[str, tuple[int, int] | None]:
        """Classify the file at ``self.path`` without writing to it.

        Returns ``(state, (st_dev, st_ino))`` with state one of ``absent``, ``ours``
        (valid SQLite with our meta table, any format_version), ``foreign`` (valid
        SQLite without it), ``garbage`` (empty / no SQLite header), ``damaged`` (SQLite
        header but a corrupt body) or ``unidentified``.
        """
        try:
            st = os.lstat(self.path)
        except FileNotFoundError:
            return "absent", None
        except OSError:
            return "unidentified", None
        if not stat.S_ISREG(st.st_mode):
            return "unidentified", None
        ident = (int(st.st_dev), int(st.st_ino))
        try:
            fd = os.open(self.path, os.O_RDONLY | _O_NOFOLLOW)
            try:
                header = os.read(fd, len(_SQLITE_HEADER_PREFIX))
            finally:
                os.close(fd)
        except OSError:
            return "unidentified", ident
        if header != _SQLITE_HEADER_PREFIX:
            return "garbage", ident
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(
                _safe_ro_uri(self.path, immutable=True),
                uri=True,
                timeout=_BUSY_TIMEOUT_MS / 1000.0,
                isolation_level=None,
            )
            meta_cols = {row[1] for row in conn.execute("PRAGMA table_info(meta)")}
            entry_cols = {row[1] for row in conn.execute("PRAGMA table_info(entries)")}
            if not (
                {"format_version", "code_fingerprint", "db_identity"} <= meta_cols
                and {"source_key", "original_id", "marker"} <= entry_cols
            ):
                return "foreign", ident
            rows = conn.execute("SELECT format_version FROM meta").fetchall()
            if len(rows) != 1 or type(rows[0][0]) is not int:
                return "foreign", ident
            return "ours", ident
        except sqlite3.Error as exc:
            if (
                type(exc) is sqlite3.DatabaseError
                and not _is_sqlite_busy(exc)
                and not _is_sqlite_os_error(exc)
            ):
                return "damaged", ident
            return "unidentified", ident
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _is_our_checkpoint_name(self) -> bool:
        name = self.path.name
        return name == _DEFAULT_CHECKPOINT_NAME or _is_our_temp_name(name)

    def _may_quarantine(self, state: str) -> bool:
        """True for files we may move aside: ``ours``, or our checkpoint name in our own cache dir."""
        if state == "ours":
            return True
        if state in ("garbage", "damaged"):
            # Only self-heal garbage/damaged files for our own checkpoint name
            # in our own cache dir; anything else could be somebody else's file.
            return self._in_default_cache_dir() and self._is_our_checkpoint_name()
        return False

    def _require_ours(self) -> bool:
        """True if the existing file is positively our checkpoint (logs once if it isn't)."""
        state, _ = self._classify_existing()
        if state == "ours":
            return True
        if state in ("garbage", "damaged") and self._may_quarantine(state):
            return False  # disposable junk in our own cache dir; publish() will quarantine it
        if state != "absent":
            self._refuse(f"{self.path} is not a recognised checkpoint file ({state})")
        return False

    def _check_no_symlinks(self) -> bool:
        for candidate in self._owned_paths():
            try:
                st = os.lstat(candidate)
            except FileNotFoundError:
                continue
            if stat.S_ISLNK(st.st_mode):
                self._log_os_error_once(OSError(f"Refusing to follow symlink at {candidate}"))
                return False
        return True

    def load(
        self,
        keys: Iterable[tuple[str, str]],
        *,
        markers: Mapping[tuple[str, str], tuple],
        tz: str,
        pricing_fp: str | Callable[[frozenset[tuple[str | None, str]]], str],
    ) -> dict[tuple[str, str], tuple[dict[str, Any], frozenset[tuple[str | None, str]], Any]]:
        """Load matching valid entries from the checkpoint; never raises."""
        conn: sqlite3.Connection | None = None
        try:
            key_list = list(keys)
            if not key_list:
                return {}
            if not self._check_no_symlinks() or self._refused_usage_db():
                return {}
            try:
                st = os.lstat(self.path)
            except FileNotFoundError:
                return {}
            if not stat.S_ISREG(st.st_mode):
                return {}
            if not self._require_ours():
                return {}

            expected_markers: dict[tuple[str, str], str] = {}
            by_source: dict[str, list[str]] = {}
            seen_keys: set[tuple[str, str]] = set()
            for key in key_list:
                if key in seen_keys or key not in markers:
                    continue
                seen_keys.add(key)
                marker_json = _encode_marker(markers[key])
                if marker_json is None:
                    continue
                expected_markers[key] = marker_json
                source_key, original_id = key
                by_source.setdefault(source_key, []).append(original_id)

            if not by_source:
                return {}

            fp_callable = pricing_fp if callable(pricing_fp) else None
            fp_cache: dict[frozenset[tuple[str | None, str]], str] = {}
            results: dict[tuple[str, str], tuple[dict[str, Any], frozenset[tuple[str | None, str]], Any]] = {}

            if _is_wal_sqlite_file(self.path):
                try:
                    _precreate_wal_sidecars_0600(self.path, include_db=False)
                except OSError:
                    pass

            uri = _safe_ro_uri(self.path)
            conn = sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            conn.execute("BEGIN")
            if not self._meta_matches(conn):
                return {}

            load_decode_errors = 0
            load_error_classes: set[str] = set()
            for source_key, original_ids in by_source.items():
                for offset in range(0, len(original_ids), _QUERY_CHUNK_SIZE):
                    chunk = original_ids[offset:offset + _QUERY_CHUNK_SIZE]
                    placeholders = ",".join("?" for _ in chunk)
                    rows = conn.execute(
                        f"SELECT original_id, marker, tz, pricing_fp, doc, arrays "
                        f"FROM entries WHERE source_key = ? AND original_id IN ({placeholders})",
                        (source_key, *chunk),
                    )
                    for original_id, row_marker, row_tz, row_pricing_fp, doc, arrays in rows:
                        key = (source_key, original_id)
                        if row_tz != tz:
                            continue
                        if fp_callable is None and row_pricing_fp != pricing_fp:
                            continue
                        if row_marker != expected_markers.get(key):
                            continue
                        try:
                            decoded = decode_entry(doc, bytes(arrays))
                            _validate_decoded_entry(original_id, decoded)
                        except (CodecError, UnsupportedValue, ValueError, TypeError) as exc:
                            load_decode_errors += 1
                            load_error_classes.add(type(exc).__name__)
                            continue
                        if fp_callable is not None:
                            used_models = decoded[1]
                            expected_fp = fp_cache.get(used_models)
                            if expected_fp is None:
                                try:
                                    expected_fp = fp_callable(used_models)
                                except Exception:
                                    continue
                                fp_cache[used_models] = expected_fp
                            if row_pricing_fp != expected_fp:
                                continue
                        results[key] = decoded
            if load_decode_errors:
                self.skipped_row_counts["decode_error"] += load_decode_errors
                _LOGGER.debug(
                    "Entry checkpoint skipped %d unreadable rows on load (errors=%s)",
                    load_decode_errors,
                    ",".join(sorted(load_error_classes)) or "none",
                )
            return results
        except (sqlite3.Error, OSError):
            return {}
        except Exception as exc:
            self._log_os_error_once(exc)
            return {}
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def has_non_live(self, live_keys: Mapping[str, set[str]]) -> bool:
        """Return True if the checkpoint currently holds rows absent from ``live_keys``."""
        conn: sqlite3.Connection | None = None
        try:
            if not live_keys:
                return False
            if not self._check_no_symlinks() or self._refused_usage_db():
                return False
            try:
                st = os.lstat(self.path)
            except FileNotFoundError:
                return False
            if not stat.S_ISREG(st.st_mode):
                return False
            if not self._require_ours():
                return False

            if _is_wal_sqlite_file(self.path):
                try:
                    _precreate_wal_sidecars_0600(self.path, include_db=False)
                except OSError:
                    pass

            uri = _safe_ro_uri(self.path)
            conn = sqlite3.connect(uri, uri=True, timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
            conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            conn.execute("BEGIN")
            if not self._meta_matches(conn):
                return False
            for source_key, live_ids in live_keys.items():
                rows = conn.execute(
                    "SELECT original_id FROM entries WHERE source_key = ?",
                    (source_key,),
                )
                for (original_id,) in rows:
                    if original_id not in live_ids:
                        return True
            return False
        except (sqlite3.Error, OSError):
            return False
        except Exception as exc:
            self._log_os_error_once(exc)
            return False
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass

    def _prepare_upserts(
        self,
        upserts: Mapping[tuple[str, str], tuple[tuple, str, str, dict[str, Any], Any, Any]],
    ) -> list[tuple[str, str, str, str, str, str, str, str, bytes, int]]:
        prepared: list[tuple[str, str, str, str, str, str, str, str, bytes, int]] = []
        batch_skipped = {"bad_marker": 0, "encode_error": 0, "over_row_cap": 0}
        error_classes: set[str] = set()
        for (source_key, original_id), item in upserts.items():
            marker, tz, pricing_fp, serialized, used_models, sort_key = item
            marker_json = _encode_marker(marker)
            if marker_json is None:
                batch_skipped["bad_marker"] += 1
                continue
            try:
                doc, arrays = encode_entry(serialized, used_models, sort_key)
                top_payload = json.loads(doc)
                used_models_json = _canonical_json(top_payload["used_models"])
                sort_key_json = _canonical_json(top_payload["sort_key"])
            except (UnsupportedValue, CodecError, TypeError, ValueError) as exc:
                batch_skipped["encode_error"] += 1
                error_classes.add(type(exc).__name__)
                continue

            row_bytes = _encoded_row_bytes(
                source_key, original_id, marker_json, tz, pricing_fp,
                used_models_json, sort_key_json, doc, arrays,
            )
            if row_bytes > self.max_row_bytes:
                batch_skipped["over_row_cap"] += 1
                continue
            prepared.append((
                source_key,
                original_id,
                marker_json,
                tz,
                pricing_fp,
                used_models_json,
                sort_key_json,
                doc,
                arrays,
                row_bytes,
            ))
        skipped_total = sum(batch_skipped.values())
        if skipped_total:
            for reason, count in batch_skipped.items():
                self.skipped_row_counts[reason] += count
            _LOGGER.debug(
                "Entry checkpoint skipped %d/%d upsert rows "
                "(bad_marker=%d encode_error=%d over_row_cap=%d errors=%s)",
                skipped_total,
                len(upserts),
                batch_skipped["bad_marker"],
                batch_skipped["encode_error"],
                batch_skipped["over_row_cap"],
                ",".join(sorted(error_classes)) or "none",
            )
        return prepared

    def _ensure_parent_dir(self) -> None:
        parent = self.path.parent
        existed = parent.exists()
        parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if (not existed or self._in_default_cache_dir()) and not parent.is_symlink():
            os.chmod(parent, 0o700)

    def _bound_prepared_upserts(
        self,
        prepared_rows: list[tuple[str, str, str, str, str, str, str, str, bytes, int]],
    ) -> list[tuple[str, str, str, str, str, str, str, str, bytes, int]]:
        if not prepared_rows:
            return []
        row_budget = self.max_bytes - _EMPTY_DB_BYTES if self.max_bytes >= _EMPTY_DB_BYTES else max(0, self.max_bytes)
        sorted_rows = sorted(prepared_rows, key=lambda r: (r[6], r[0], r[1]), reverse=True)
        bounded: list[tuple[str, str, str, str, str, str, str, str, bytes, int]] = []
        used = 0
        for row in sorted_rows:
            row_bytes = row[9]
            if row_bytes > self.max_row_bytes or used + row_bytes > row_budget:
                continue
            used += row_bytes
            bounded.append(row)
        return bounded

    def _collect_surviving_rows(
        self,
        old_conn: sqlite3.Connection,
        upsert_keys: set[tuple[str, str]],
        live_keys: Mapping[str, set[str]],
        budget_bytes: int,
    ) -> list[tuple[str, str, str, str, str, str, str, str, bytes]]:
        if budget_bytes <= 0:
            return []
        kept: list[tuple[str, str, str, str, str, str, str, str, bytes]] = []
        used = 0
        try:
            cursor = old_conn.execute(
                "SELECT source_key, original_id, marker, tz, pricing_fp, used_models, sort_key, doc, arrays "
                "FROM entries ORDER BY sort_key DESC, source_key DESC, original_id DESC"
            )
            for row in cursor:
                source_key, original_id, marker_j, tz, pricing_fp, um_j, sk_j, doc, arrays = row
                key = (source_key, original_id)
                if key in upsert_keys:
                    continue
                if source_key in live_keys and original_id not in live_keys[source_key]:
                    continue
                arrays_bytes = bytes(arrays)
                row_size = _encoded_row_bytes(
                    str(source_key), str(original_id), str(marker_j), str(tz),
                    str(pricing_fp), str(um_j), str(sk_j), str(doc), arrays_bytes,
                )
                if row_size > self.max_row_bytes or used + row_size > budget_bytes:
                    continue
                used += row_size
                kept.append((source_key, original_id, marker_j, tz, pricing_fp, um_j, sk_j, doc, arrays_bytes))
        except sqlite3.Error:
            return []
        return kept

    def _trim_rebuild_to_max_bytes(
        self,
        tmp_conn: sqlite3.Connection,
        tmp_path: Path,
        ordered_rows: list[tuple[str, str, str, str, str, str, str, str, bytes]],
        insert_sql: str,
    ) -> None:
        if self.max_bytes < _EMPTY_DB_BYTES or tmp_path.stat().st_size <= self.max_bytes:
            return
        lo = 0
        hi = len(ordered_rows) - 1
        best = 0
        last_count = len(ordered_rows)
        while lo <= hi:
            mid = (lo + hi) // 2
            tmp_conn.execute("BEGIN IMMEDIATE")
            tmp_conn.execute("DELETE FROM entries")
            if mid > 0:
                tmp_conn.executemany(insert_sql, ordered_rows[:mid])
            tmp_conn.execute("COMMIT")
            tmp_conn.execute("VACUUM")
            tmp_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            last_count = mid
            if tmp_path.stat().st_size <= self.max_bytes:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if last_count != best:
            tmp_conn.execute("BEGIN IMMEDIATE")
            tmp_conn.execute("DELETE FROM entries")
            if best > 0:
                tmp_conn.executemany(insert_sql, ordered_rows[:best])
            tmp_conn.execute("COMMIT")
            tmp_conn.execute("VACUUM")
            tmp_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def _rebuild(
        self,
        prepared_rows: list[tuple[str, str, str, str, str, str, str, str, bytes, int]],
        live_keys: Mapping[str, set[str]],
        *,
        preserve_live: bool,
        target: tuple[int, int] | None,
        old_conn: sqlite3.Connection | None = None,
    ) -> bool:
        # ``target`` is the (st_dev, st_ino) of the file we may replace; None = path must be absent.
        tmp_path: Path | None = None
        tmp_conn: sqlite3.Connection | None = None
        try:
            bounded_upserts = self._bound_prepared_upserts(prepared_rows)
            surviving_rows: list[tuple[str, str, str, str, str, str, str, str, bytes]] = []
            if preserve_live and old_conn is not None:
                all_upsert_keys = {(row[0], row[1]) for row in prepared_rows}
                upserts_bytes = sum(row[9] for row in bounded_upserts)
                overhead = _REBUILD_OVERHEAD_BYTES if self.max_bytes > _REBUILD_OVERHEAD_BYTES else _EMPTY_DB_BYTES
                budget = max(0, self.max_bytes - upserts_bytes - overhead)
                surviving_rows = self._collect_surviving_rows(old_conn, all_upsert_keys, live_keys, budget)

            _cleanup_stale_temp_files(self.path.parent, self.path.name)
            fd, raw_tmp = tempfile.mkstemp(
                dir=self.path.parent,
                prefix=f".{self.path.name}.",
                suffix=".tmp",
            )
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            tmp_path = Path(raw_tmp)
            _precreate_wal_sidecars_0600(tmp_path, include_db=True)

            tmp_conn = sqlite3.connect(tmp_path, isolation_level=None)
            tmp_conn.execute("PRAGMA journal_mode = WAL")
            tmp_conn.execute("BEGIN IMMEDIATE")
            tmp_conn.execute(_META_TABLE_SQL)
            tmp_conn.execute(_ENTRIES_TABLE_SQL)
            tmp_conn.execute("DELETE FROM meta")
            tmp_conn.execute(
                "INSERT INTO meta (format_version, code_fingerprint, db_identity) VALUES (?, ?, ?)",
                (FORMAT_VERSION, self.code_fingerprint, self._db_identity_json),
            )
            insert_sql = (
                "INSERT INTO entries "
                "(source_key, original_id, marker, tz, pricing_fp, used_models, sort_key, doc, arrays) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
            )
            ordered_rows = [row[:9] for row in bounded_upserts] + surviving_rows
            if ordered_rows:
                tmp_conn.executemany(insert_sql, ordered_rows)
            tmp_conn.execute("COMMIT")
            tmp_conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self._trim_rebuild_to_max_bytes(tmp_conn, tmp_path, ordered_rows, insert_sql)
            tmp_conn.close()
            tmp_conn = None

            os.chmod(tmp_path, 0o600)
            _unlink_wal_sidecars(tmp_path)
            try:
                current = os.lstat(self.path)
                current_ident: tuple[int, int] | None = (
                    None if stat.S_ISLNK(current.st_mode) else (int(current.st_dev), int(current.st_ino))
                )
                path_present = True
            except FileNotFoundError:
                current_ident = None
                path_present = False
            if (path_present and current_ident != target) or (not path_present and target is not None):
                raise OSError(f"Refusing to replace {self.path}: file changed since it was identified")
            if self._usage_db_collision() is not None:
                raise OSError(f"Refusing to replace {self.path}: aliases the usage database")
            if target is None:
                # Nothing at the path is positively ours, so any -wal/-shm here may belong to
                # another database; deleting them could lose its uncheckpointed writes.
                for suffix in ("-wal", "-shm"):
                    if os.path.lexists(f"{self.path}{suffix}"):
                        raise OSError(f"Refusing to create {self.path}: unrelated {suffix} sidecar already exists")
            else:
                _unlink_wal_sidecars(self.path)
            os.replace(tmp_path, self.path)
            tmp_path = None
            _chmod_if_exists(self.path, 0o600)
            self._os_error_logged = False
            return True
        except OSError as exc:
            self._log_os_error_once(exc)
            return False
        except sqlite3.Error as exc:
            if _is_sqlite_busy(exc):
                return False
            if _is_sqlite_os_error(exc):
                self._log_os_error_once(exc)
            return False
        except Exception as exc:
            self._log_os_error_once(exc)
            return False
        finally:
            if tmp_conn is not None:
                try:
                    tmp_conn.close()
                except sqlite3.Error:
                    pass
            if tmp_path is not None:
                _unlink_wal_sidecars(tmp_path)
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            if old_conn is not None:
                try:
                    old_conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                try:
                    old_conn.close()
                except sqlite3.Error:
                    pass

    def _prune_non_live(
        self,
        conn: sqlite3.Connection,
        live_keys: Mapping[str, set[str]],
    ) -> None:
        for source_key, live_ids in live_keys.items():
            if not live_ids:
                conn.execute("DELETE FROM entries WHERE source_key = ?", (source_key,))
                continue
            existing = conn.execute(
                "SELECT original_id FROM entries WHERE source_key = ?",
                (source_key,),
            ).fetchall()
            dead_ids = [oid for (oid,) in existing if oid not in live_ids]
            for offset in range(0, len(dead_ids), _QUERY_CHUNK_SIZE):
                chunk = dead_ids[offset:offset + _QUERY_CHUNK_SIZE]
                placeholders = ",".join("?" for _ in chunk)
                conn.execute(
                    f"DELETE FROM entries WHERE source_key = ? AND original_id IN ({placeholders})",
                    (source_key, *chunk),
                )

    def _quarantine_corrupt(self) -> None:
        if not self._check_no_symlinks():
            raise OSError(f"Refusing to quarantine {self.path}: symlink detected")
        if self._usage_db_collision() is not None:
            raise OSError(f"Refusing to quarantine {self.path}: aliases the usage database")
        state, _ = self._classify_existing()
        if state == "absent":
            return
        if not self._may_quarantine(state):
            raise OSError(
                f"Refusing to quarantine {self.path}: not positively identified as our checkpoint ({state})"
            )

        sidecar_suffixes = ("-wal", "-shm")
        for suffix in sidecar_suffixes:
            sidecar = Path(f"{self.path}{suffix}")
            try:
                st = os.lstat(sidecar)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Refusing to quarantine {sidecar}: not a regular file")

        stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
        pid = os.getpid()
        for attempt in range(1000):
            suffix_n = "" if attempt == 0 else f"-{attempt}"
            corrupt_path = Path(f"{self.path}.corrupt-{stamp}-{pid}{suffix_n}")
            dst_group = (
                corrupt_path,
                *(Path(f"{corrupt_path}{suffix}") for suffix in sidecar_suffixes),
            )
            if any(os.path.lexists(candidate) for candidate in dst_group):
                continue
            if self._usage_db_collision(dst_group) is not None:
                raise OSError(f"Refusing to quarantine {self.path}: destination aliases the usage database")

            created_links: list[Path] = []
            sources_to_unlink: list[Path] = []
            collided = False
            try:
                try:
                    _link_no_follow(self.path, corrupt_path)
                except FileNotFoundError:
                    return
                except FileExistsError:
                    continue
                created_links.append(corrupt_path)
                sources_to_unlink.append(self.path)

                for suffix in sidecar_suffixes:
                    sidecar_src = Path(f"{self.path}{suffix}")
                    sidecar_dst = Path(f"{corrupt_path}{suffix}")
                    try:
                        _link_no_follow(sidecar_src, sidecar_dst)
                    except FileNotFoundError:
                        continue
                    except FileExistsError:
                        collided = True
                        break
                    created_links.append(sidecar_dst)
                    sources_to_unlink.append(sidecar_src)

                if collided:
                    for link_path in created_links:
                        try:
                            os.unlink(link_path)
                        except OSError:
                            pass
                    continue

                for dst in created_links:
                    _chmod_if_exists(dst, 0o600)
                for src in sources_to_unlink:
                    src.unlink(missing_ok=True)
                return
            except Exception:
                if os.path.lexists(self.path):
                    for link_path in created_links:
                        try:
                            os.unlink(link_path)
                        except OSError:
                            pass
                raise

        raise OSError(f"Refusing to quarantine {self.path}: unable to allocate unique quarantine path")

    def _open_and_verify_inode(
        self, expected: tuple[int, int] | None = None
    ) -> tuple[sqlite3.Connection, int, int] | None:
        try:
            pre_st = os.lstat(self.path)
        except FileNotFoundError:
            return None
        if stat.S_ISLNK(pre_st.st_mode):
            self._log_os_error_once(OSError(f"Refusing to follow symlink at {self.path}"))
            raise OSError(f"Refusing to follow symlink at {self.path}")
        if expected is not None and (pre_st.st_dev, pre_st.st_ino) != expected:
            raise sqlite3.OperationalError("database is locked")
        _precreate_wal_sidecars_0600(self.path, include_db=True)
        conn = sqlite3.connect(
            self.path,
            timeout=_BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            post_st = os.lstat(self.path)
            if (
                stat.S_ISLNK(post_st.st_mode)
                or (post_st.st_dev, post_st.st_ino) != (pre_st.st_dev, pre_st.st_ino)
            ):
                conn.execute("ROLLBACK")
                conn.close()
                raise sqlite3.OperationalError("database is locked")
            return conn, int(pre_st.st_dev), int(pre_st.st_ino)
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            try:
                conn.close()
            except sqlite3.Error:
                pass
            raise

    def publish(
        self,
        upserts: Mapping[tuple[str, str], tuple[tuple, str, str, dict[str, Any], Any, Any]],
        live_keys: Mapping[str, set[str]],
    ) -> bool:
        """Atomically publish upserts and prune non-live rows; never raises."""
        lock_fd: int | None = None
        lock_created = False
        conn: sqlite3.Connection | None = None
        prepared_rows: list[tuple[str, str, str, str, str, str, str, str, bytes, int]] = []

        def _finish(ok: bool, *, tighten_lock: bool = True) -> bool:
            if ok and tighten_lock and lock_fd is not None and not lock_created:
                os.fchmod(lock_fd, 0o600)
            return ok

        try:
            if not self._check_no_symlinks() or self._refused_usage_db():
                return False
            pre_state, _ = self._classify_existing()
            if pre_state not in ("absent", "ours") and not (
                pre_state in ("garbage", "damaged") and self._may_quarantine(pre_state)
            ):
                self._refuse(f"{self.path} is not a recognised checkpoint file ({pre_state})")
                return False
            self._ensure_parent_dir()
            acquired = _acquire_exclusive_lock(Path(f"{self.path}.lock"), _BUSY_TIMEOUT_MS / 1000.0)
            if acquired is None:
                return False
            lock_fd, lock_created = acquired

            prepared_rows = self._prepare_upserts(upserts)
            state, ident = self._classify_existing()
            if state == "absent":
                return _finish(
                    self._rebuild(prepared_rows, live_keys, preserve_live=False, target=None),
                    tighten_lock=self._in_default_cache_dir(),
                )
            if state in ("garbage", "damaged") and self._may_quarantine(state):
                self._quarantine_corrupt()  # raises OSError (-> False) unless safe to move aside
                return _finish(self._rebuild(prepared_rows, live_keys, preserve_live=False, target=None))
            if state != "ours":
                self._refuse(f"{self.path} is not a recognised checkpoint file ({state})")
                return False

            opened = self._open_and_verify_inode(expected=ident)
            if opened is None:
                return _finish(self._rebuild(prepared_rows, live_keys, preserve_live=False, target=None))

            conn, pre_dev, pre_ino = opened

            if not self._meta_matches(conn):
                conn_ref = conn
                conn = None
                return _finish(
                    self._rebuild(
                        prepared_rows, live_keys, preserve_live=False, target=(pre_dev, pre_ino), old_conn=conn_ref
                    )
                )

            incoming_bytes = sum(row[9] for row in prepared_rows)
            current_bytes = _checkpoint_total_bytes(self.path)
            if current_bytes > self.max_bytes or current_bytes + incoming_bytes > self.max_bytes:
                conn_ref = conn
                conn = None
                return _finish(
                    self._rebuild(
                        prepared_rows, live_keys, preserve_live=True, target=(pre_dev, pre_ino), old_conn=conn_ref
                    )
                )

            if prepared_rows:
                conn.executemany(
                    "INSERT INTO entries "
                    "(source_key, original_id, marker, tz, pricing_fp, used_models, sort_key, doc, arrays) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(source_key, original_id) DO UPDATE SET "
                    "marker = excluded.marker, "
                    "tz = excluded.tz, "
                    "pricing_fp = excluded.pricing_fp, "
                    "used_models = excluded.used_models, "
                    "sort_key = excluded.sort_key, "
                    "doc = excluded.doc, "
                    "arrays = excluded.arrays",
                    [row[:9] for row in prepared_rows],
                )

            self._prune_non_live(conn, live_keys)
            conn.execute("COMMIT")

            if self.max_bytes >= _EMPTY_DB_BYTES and _checkpoint_total_bytes(self.path) > self.max_bytes:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                if _checkpoint_total_bytes(self.path) > self.max_bytes:
                    conn.execute("BEGIN IMMEDIATE")
                    post_st = os.lstat(self.path)
                    if stat.S_ISLNK(post_st.st_mode) or (post_st.st_dev, post_st.st_ino) != (pre_dev, pre_ino):
                        return False
                    conn_ref = conn
                    conn = None
                    return _finish(
                        self._rebuild(
                            prepared_rows, live_keys, preserve_live=True, target=(pre_dev, pre_ino), old_conn=conn_ref
                        )
                    )

            _chmod_if_exists(self.path, 0o600)
            _chmod_if_exists(Path(f"{self.path}-wal"), 0o600)
            _chmod_if_exists(Path(f"{self.path}-shm"), 0o600)
            self._os_error_logged = False
            return _finish(True)
        except OSError as exc:
            self._log_os_error_once(exc)
            return False
        except sqlite3.DatabaseError as exc:
            if _is_sqlite_busy(exc):
                return False
            if _is_sqlite_os_error(exc):
                self._log_os_error_once(exc)
                return False
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
                conn = None
            try:
                self._quarantine_corrupt()
                return self._rebuild(prepared_rows, live_keys, preserve_live=False, target=None)
            except OSError as os_exc:
                self._log_os_error_once(os_exc)
                return False
            except Exception as exc2:
                self._log_os_error_once(exc2)
                return False
        except sqlite3.Error as exc:
            if _is_sqlite_busy(exc):
                return False
            if _is_sqlite_os_error(exc):
                self._log_os_error_once(exc)
            return False
        except Exception as exc:
            self._log_os_error_once(exc)
            return False
        finally:
            if conn is not None:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
            _release_exclusive_lock(lock_fd)
