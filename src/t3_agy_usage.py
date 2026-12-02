"""Capture recorded Antigravity usage from T3 Code managed profiles."""
from __future__ import annotations

import argparse
import hashlib
import logging
import os
import sqlite3
import sys
from pathlib import Path
from time import monotonic
from typing import NamedTuple, TypeAlias

from src.agy_conversation_usage import read_conversation_calls
from src.agy_usage import build_recorded_session, read_session_titles, source_file_time
from src.parsers.contracts import UsageSession
from src.usage_store import read_t3_capture_fingerprints, resolve_db_path, write_usage_sessions

logger = logging.getLogger(__name__)

_ACTIVE_DELAY_SECONDS = 30
_MAX_DELAY_SECONDS = 300
_WRITE_BATCH_SIZE = 64
# Increment when the conversation decoder or stored T3 snapshot semantics change.
_CAPTURE_VERSION = 1

FingerprintPart: TypeAlias = tuple[int, int, int, int, int] | None
Fingerprint: TypeAlias = tuple[FingerprintPart, FingerprintPart]
Captured: TypeAlias = tuple[Fingerprint, str | None]


class _Retry(NamedTuple):
    fingerprint: Fingerprint
    retry_at: float
    delay: int


def _default_state_dir() -> Path:
    t3_home = Path(os.environ.get("T3CODE_HOME") or "~/.t3").expanduser()
    return t3_home / "userdata"


def _fingerprint(path: Path) -> Fingerprint:
    def part(source: Path) -> FingerprintPart:
        try:
            stat = source.stat()
        except FileNotFoundError:
            return None
        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    return part(path), part(Path(f"{path}-wal"))


def _source_checkpoint(path: Path, revision: Fingerprint) -> str:
    source = repr((_CAPTURE_VERSION, str(path), revision))
    return hashlib.sha256(source.encode("utf-8", errors="surrogateescape")).hexdigest()


class T3AntigravityCapture:
    """Import real Antigravity calls retained by T3 Code on this host."""

    def __init__(
        self,
        t3_state_dir: Path | None = None,
        db_path: str | Path | None = None,
        *,
        replay: bool = False,
    ) -> None:
        state_dir = Path(t3_state_dir).expanduser() if t3_state_dir else _default_state_dir()
        self.t3_state_dir = state_dir.absolute()
        self.db_path = resolve_db_path(db_path)
        self.next_sync_delay_seconds = _ACTIVE_DELAY_SECONDS
        self._replay = replay
        self._store_identity: tuple[int, int] | None = None
        self._checkpoints: dict[str, str] = {}
        self._captured: dict[Path, Captured] = {}
        self._retries: dict[Path, _Retry] = {}
        self._summaries: dict[Path, tuple[Fingerprint, dict[str, str]]] = {}

    def _conversation_files(self) -> list[Path]:
        profiles = self.t3_state_dir / "providers" / "antigravity"
        if not profiles.is_dir():
            return []
        return sorted(profiles.glob("*/antigravity-acp/conversations/*.db"))

    def _check_store_identity(self) -> None:
        try:
            info = self.db_path.stat()
            identity = (info.st_dev, info.st_ino)
        except FileNotFoundError:
            identity = None
        if identity == self._store_identity:
            return
        self._store_identity = identity
        self._captured.clear()
        self._checkpoints = (
            read_t3_capture_fingerprints(self.db_path)
            if not self._replay and identity is not None
            else {}
        )

    def _titles(self, path: Path) -> dict[str, str] | None:
        cached = self._summaries.get(path)
        try:
            revision = _fingerprint(path)
        except OSError:
            return cached[1] if cached else None
        if cached is not None and cached[0] == revision:
            return cached[1]
        titles = read_session_titles(path) if revision[0] is not None else {}
        if titles is None:
            return cached[1] if cached else None
        self._summaries[path] = revision, titles
        return titles

    def _back_off_read(self, path: Path, revision: Fingerprint, now: float) -> None:
        retry = self._retries.get(path)
        delay = retry.delay * 2 if retry is not None and retry.fingerprint == revision else 60
        delay = min(delay, _MAX_DELAY_SECONDS)
        self._retries[path] = _Retry(revision, now + delay, delay)

    def _write_batch(self, pending: list[tuple[Path, Captured, UsageSession]]) -> int:
        if not pending:
            return 0
        written = write_usage_sessions(
            "antigravity",
            (session for _, _, session in pending),
            db_path=self.db_path,
            deadline=monotonic() + 10,
        )
        # Rejected snapshots may be less complete than the one in the store.
        # Skip them within this process, but only an accepted write sets a
        # durable checkpoint in the same transaction as its snapshot.
        self._captured.update((path, revision) for path, revision, _ in pending)
        for path, _, _ in pending:
            self._checkpoints.pop(path.stem, None)
        pending.clear()
        return written

    def sync(self) -> int:
        """Import changed conversation databases and return sessions written."""
        files = self._conversation_files()
        if files:
            self._check_store_identity()
        present = set(files)
        self._captured = {path: revision for path, revision in self._captured.items() if path in present}
        self._retries = {path: retry for path, retry in self._retries.items() if path in present}
        summary_paths = {path.parents[1] / "conversation_summaries.db" for path in files}
        titles_by_summary = {path: self._titles(path) for path in summary_paths}
        self._summaries = {path: value for path, value in self._summaries.items() if path in summary_paths}
        pending: list[tuple[Path, Captured, UsageSession]] = []
        written = 0
        active = False
        for path in files:
            try:
                revision = _fingerprint(path)
            except OSError:
                continue
            if revision[0] is None:
                continue
            titles = titles_by_summary[path.parents[1] / "conversation_summaries.db"]
            previous = self._captured.get(path)
            if titles is None:
                title = previous[1] if previous else None
            else:
                title = titles.get(path.stem)
            captured = (revision, title)
            if captured == previous:
                continue
            retry = self._retries.get(path)
            if retry is not None and retry.fingerprint == revision and monotonic() < retry.retry_at:
                continue
            source_checkpoint = _source_checkpoint(path, revision)
            title_checkpoint = hashlib.sha256((title or "").encode("utf-8")).hexdigest()
            checkpoint = f"{source_checkpoint}:{title_checkpoint}"
            saved = self._checkpoints.get(path.stem)
            if titles is None and saved is not None and saved.startswith(f"{source_checkpoint}:"):
                continue  # Keep the stored title until its source is readable.
            if checkpoint == saved:
                self._captured[path] = captured
                continue
            try:
                calls = read_conversation_calls(path)
                if calls:
                    session = build_recorded_session(
                        path.stem, calls, title=title, fallback_time=source_file_time(path),
                    )
            except Exception:
                logger.exception("Skipping unreadable T3 Antigravity conversation %s", path)
                calls = None
            if calls is None:
                self._back_off_read(path, revision, monotonic())
                continue
            self._retries.pop(path, None)
            active = True
            if not calls:
                self._captured[path] = captured
                continue
            # Keep the pre-read fingerprint so any concurrent append is retried.
            session.metadata["t3_capture_fingerprint"] = checkpoint
            pending.append((path, captured, session))
            if len(pending) >= _WRITE_BATCH_SIZE:
                written += self._write_batch(pending)

        written += self._write_batch(pending)
        if active:
            self.next_sync_delay_seconds = _ACTIVE_DELAY_SECONDS
        else:
            self.next_sync_delay_seconds = min(self.next_sync_delay_seconds * 2, _MAX_DELAY_SECONDS)
        if self._retries:
            next_retry = min(retry.retry_at for retry in self._retries.values())
            self.next_sync_delay_seconds = min(
                self.next_sync_delay_seconds, max(_ACTIVE_DELAY_SECONDS, next_retry - monotonic())
            )
        return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--t3-state-dir", type=Path, help="T3 Code userdata directory")
    parser.add_argument("--db", type=Path, help="shared dashboard usage database")
    args = parser.parse_args(argv)
    try:
        count = T3AntigravityCapture(args.t3_state_dir, args.db, replay=True).sync()
    except (OSError, sqlite3.Error) as exc:
        print(f"T3 Antigravity usage import failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Imported {count} T3 Antigravity sessions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
