"""Capture recorded Antigravity usage from T3 Code managed profiles."""
from __future__ import annotations

import argparse
import logging
import os
import sqlite3
import sys
import time
from pathlib import Path
from typing import TypeAlias

from src.agy_conversation_usage import read_conversation_calls
from src.agy_usage import build_recorded_session, read_session_title, source_file_time
from src.usage_store import resolve_db_path, write_usage_sessions

logger = logging.getLogger(__name__)

FingerprintPart: TypeAlias = tuple[int, int, int, int] | None
Fingerprint: TypeAlias = tuple[FingerprintPart, FingerprintPart]


def _default_state_dir() -> Path:
    t3_home = Path(os.environ.get("T3CODE_HOME") or "~/.t3").expanduser()
    return t3_home / "userdata"


def _fingerprint(path: Path) -> Fingerprint:
    def part(source: Path) -> FingerprintPart:
        try:
            stat = source.stat()
        except FileNotFoundError:
            return None
        return (stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)

    return part(path), part(Path(f"{path}-wal"))


class T3AntigravityCapture:
    """Import real Antigravity calls retained by T3 Code on this host."""

    def __init__(self, t3_state_dir: Path | None = None, db_path: str | Path | None = None) -> None:
        self.t3_state_dir = Path(t3_state_dir).expanduser() if t3_state_dir else _default_state_dir()
        self.db_path = resolve_db_path(db_path)
        self._captured: dict[Path, Fingerprint] = {}

    def _conversation_files(self) -> list[Path]:
        profiles = self.t3_state_dir / "providers" / "antigravity"
        if not profiles.is_dir():
            return []
        return sorted(profiles.glob("*/antigravity-acp/conversations/*.db"))

    def sync(self) -> int:
        """Import changed conversation databases and return sessions written."""
        files = self._conversation_files()
        present = set(files)
        self._captured = {
            path: fingerprint
            for path, fingerprint in self._captured.items()
            if path in present
        }
        pending = []
        revisions: dict[Path, Fingerprint] = {}

        for path in files:
            try:
                revision = _fingerprint(path)
            except OSError:
                continue
            if revision[0] is None or revision == self._captured.get(path):
                continue
            try:
                calls = read_conversation_calls(path)
                if calls is None:
                    continue
                if calls:
                    session = build_recorded_session(
                        path.stem,
                        calls,
                        title=read_session_title(path.parents[1] / "conversation_summaries.db", path.stem),
                        fallback_time=source_file_time(path),
                    )
                    pending.append(session)
            except Exception:
                logger.exception("Skipping unreadable T3 Antigravity conversation %s", path)
                continue
            # Keep the pre-read fingerprint so any concurrent append is retried.
            revisions[path] = revision

        written = 0
        if pending:
            written = write_usage_sessions(
                "antigravity",
                pending,
                db_path=self.db_path,
                deadline=time.monotonic() + 10,
            )
        self._captured.update(revisions)
        return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--t3-state-dir", type=Path, help="T3 Code userdata directory")
    parser.add_argument("--db", type=Path, help="shared dashboard usage database")
    args = parser.parse_args(argv)
    try:
        count = T3AntigravityCapture(args.t3_state_dir, args.db).sync()
    except (OSError, sqlite3.Error) as exc:
        print(f"T3 Antigravity usage import failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(f"Imported {count} T3 Antigravity sessions.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
