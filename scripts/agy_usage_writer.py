#!/usr/bin/env python3
"""Capture Antigravity token usage through the shared usage store.

A session is captured by the first of three tiers that has data for it:

1. Conversation database (token_origin "agy-conversation-db"): real per-call
   counts and per-call model ids read from <agy dir>/conversations/<id>.db.
2. Transcript JSON (token_origin "agy-transcript-json"): the real per-call
   counts newer agy versions write on every PLANNER_RESPONSE transcript line.
3. Estimate (no token_origin): counts estimated from the transcript text with
   tiktoken or a regex fallback. Only used when no recorded counts exist.

The store never lets a lower tier replace a higher one. Cache writes are always
stored as zero: no cache-write field has been observed in agy's recorded usage.
We use additive store semantics, matching read-side normalization of the
external tracker's embedded_in_input rows. The store keeps native IDs so
existing tracker sessions are updated in place.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from src.agy_usage import (  # noqa: E402
    ANTIGRAVITY_DATA_DIR_NAMES,
    build_recorded_event,
    build_recorded_session,
    build_recorded_snapshot,
    estimate_cost,
    read_session_title,
    source_file_time,
)

if TYPE_CHECKING:
    from src.agy_conversation_usage import AgyCall
    from src.parsers.contracts import UsageSession

PROVIDER = "antigravity"
ORIGIN_TRANSCRIPT_JSON = "agy-transcript-json"
TIER_CONVERSATION_DB, TIER_TRANSCRIPT_JSON, TIER_ESTIMATE = "tier1", "tier2", "tier3"
TIER_SKIPPED = "skipped"
_TIER_RANK = {TIER_CONVERSATION_DB: 3, TIER_TRANSCRIPT_JSON: 2, TIER_ESTIMATE: 1}
_SESSION_ID_PATTERN = re.compile(r"[A-Za-z0-9._-]+")
_ENC = None
_ENCODING_ATTEMPTED = False


def count_tokens(text: str) -> int:
    """Match track_usage.py, including its regex-before-chars fallback."""
    global _ENC, _ENCODING_ATTEMPTED
    if not text:
        return 0
    if not _ENCODING_ATTEMPTED:
        _ENCODING_ATTEMPTED = True
        try:
            import tiktoken
            _ENC = tiktoken.get_encoding("cl100k_base")
        except Exception:
            pass
    if _ENC is not None:
        try:
            return len(_ENC.encode(text))
        except Exception:
            pass
    tokens = re.findall(r"\w+|[^\w\s]|\s+", text)
    return len(tokens) if tokens else max(1, int(len(text) / 3.85))


def _gemini_home(gemini_home: str | Path | None = None) -> Path:
    configured = gemini_home or os.environ.get("GEMINI_HOME")
    return Path(configured).expanduser() if configured else Path.home() / ".gemini"


def _base_dirs(
    base_dir: str | Path | None = None,
    gemini_home: str | Path | None = None,
) -> list[Path]:
    if base_dir is not None:
        return [Path(base_dir).expanduser()]
    home = _gemini_home(gemini_home)
    return [home / name for name in ANTIGRAVITY_DATA_DIR_NAMES]


def get_session_metadata(base_dir: Path, session_id: str) -> dict[str, str]:
    title = read_session_title(base_dir / "conversation_summaries.db", session_id)
    meta = {"title": title or f"Session {session_id[:8]}", "model": "Gemini 3.8 Flash"}
    settings = base_dir / "settings.json"
    if settings.is_file():
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
            if data.get("model"):
                meta["model"] = str(data["model"]).strip()
        except Exception:
            pass
    return meta


def _capture_file_metadata(path: Path) -> dict[str, Any] | None:
    """Return a transcript identity and revision for ordering snapshots."""
    try:
        resolved = path.expanduser().resolve()
        stat = resolved.stat()
    except (OSError, RuntimeError):
        return None
    return {
        "capture_source_hash": hashlib.sha256(str(resolved).encode("utf-8")).hexdigest(),
        "capture_mtime_ns": stat.st_mtime_ns,
        "capture_ctime_ns": stat.st_ctime_ns,
        "capture_size": stat.st_size,
    }


def _resolve_transcript(
    base_dir: Path, session_id: str, hint: str | os.PathLike | None = None,
) -> Path | None:
    """Resolve a conversation transcript using the hook's canonical order.

    ``hint`` is the hook payload's ``transcriptPath`` (a string) or a path the
    backfill discovered. It only locates a transcript, never a conversation database.
    """
    candidates = []
    if isinstance(hint, (str, os.PathLike)) and hint:
        candidates.append(Path(hint).expanduser())
    candidates.extend((
        base_dir / "brain" / session_id / "transcript.jsonl",
        base_dir / "brain" / session_id / ".system_generated/logs/transcript.jsonl",
    ))
    for path in candidates:
        try:
            if path.is_file():
                return path
        except (OSError, RuntimeError):
            continue
    return None


def conversation_db_path(base_dir: str | Path, session_id: str) -> Path | None:
    """Locate a conversation database from the session id alone, or ``None``.

    Ids that could escape ``conversations/`` are refused; the hook payload's
    ``transcriptPath`` is deliberately never involved.
    """
    if (
        not isinstance(session_id, str) or session_id.startswith(".")
        or _SESSION_ID_PATTERN.fullmatch(session_id) is None
    ):
        return None
    return Path(base_dir) / "conversations" / f"{session_id}.db"


def parse_transcript(transcript_path: Path, session_id: str, base_dir: Path):
    """Port the legacy context accumulation, call detection and 45% cache rule."""
    from decimal import Decimal
    from src.agy_usage import model_provider
    from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession

    capture_metadata = _capture_file_metadata(transcript_path)
    if capture_metadata is None:
        return None
    meta = get_session_metadata(base_dir, session_id)
    provider = model_provider(meta["model"])
    context_tokens = 0
    first_ts = last_ts = None
    step_count = 0
    events = []
    # A failed read must not overwrite a previous snapshot with zero usage.
    with transcript_path.open("r", encoding="utf-8", errors="ignore") as stream:
        for idx, line in enumerate(stream):
            if not line.strip():
                continue
            try:
                step = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(step, dict):
                continue
            step_count += 1
            ts = str(step.get("created_at") or datetime.now(timezone.utc).isoformat())
            if first_ts is None:
                first_ts = ts
            last_ts = ts
            source, kind = step.get("source"), step.get("type")
            content = str(step.get("content") or "")
            thinking = str(step.get("thinking") or "")
            tool_calls = step.get("tool_calls")
            if tool_calls:
                try:
                    content += json.dumps(tool_calls, default=str)
                except Exception:
                    pass
            if source in ("USER_EXPLICIT", "USER", "SYSTEM") or kind in (
                "USER_INPUT", "CHECKPOINT", "SYSTEM_MESSAGE", "GENERIC",
            ):
                context_tokens += count_tokens(content)
            if kind == "PLANNER_RESPONSE" or source == "MODEL":
                reasoning = count_tokens(thinking)
                output = count_tokens(content) + reasoning
                cached = min(context_tokens, int(context_tokens * 0.45)) if events else 0
                usage = TokenUsage(
                    input_tokens=context_tokens, cached_input_tokens=cached,
                    output_tokens=output, reasoning_output_tokens=reasoning,
                    total_tokens=context_tokens + output, cache_write_tokens=0,
                )
                events.append(UsageEvent(
                    timestamp=ts, model=meta["model"], usage=usage,
                    cost=estimate_cost(meta["model"], usage, ts, provider),
                    event_id=f"{session_id}:step:{idx}",
                ))
    first_ts = first_ts or datetime.now(timezone.utc).isoformat()
    last_ts = last_ts or first_ts
    usage = TokenUsage(**{
        key: sum(getattr(event.usage, key) for event in events)
        for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "total_tokens")
    })
    if events:
        priced = [event.cost for event in events if event.cost is not None]
        session_cost = CostEstimate(
            cached_usd=sum((item.cached_usd for item in priced), Decimal("0")),
            uncached_usd=sum((item.uncached_usd for item in priced), Decimal("0")),
            savings_usd=sum((item.savings_usd for item in priced), Decimal("0")),
            source="estimated",
        ) if priced else None
    else:
        session_cost = estimate_cost(meta["model"], usage, first_ts, provider)
    return UsageSession(
        id=session_id, tool=PROVIDER, provider=PROVIDER, model=meta["model"],
        title=meta["title"], created_at=first_ts, start_time=first_ts,
        end_time=last_ts, activity_at=last_ts, usage=usage, events=events,
        cost=session_cost, call_count=len(events),
        metadata={
            "estimated": True, "token_source": "estimated", "step_count": step_count,
            **capture_metadata,
        },
    )


def build_real_session(session_id: str, calls: list[AgyCall], base_dir: Path) -> UsageSession:
    """Tier 1: one event per recorded call, using the model id each call ran on."""
    meta = get_session_metadata(base_dir, session_id)
    return build_recorded_session(
        session_id,
        calls,
        title=meta["title"],
        fallback_model=meta["model"],
        fallback_time=source_file_time(conversation_db_path(base_dir, session_id)),
    )


def parse_transcript_json_usage(transcript_path: Path, session_id: str, base_dir: Path):
    """Tier 2: real counts from PLANNER_RESPONSE transcript lines, all or nothing.

    Returns ``None`` unless every PLANNER_RESPONSE line carries integer
    ``input_tokens`` (uncached), ``cache_read_tokens`` and ``output_tokens``.
    """
    from src.agy_conversation_usage import MAX_TOKEN_COUNT, UNPAIRED_STEP_BASE

    def is_count(value):
        return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= MAX_TOKEN_COUNT

    rows = []
    with transcript_path.open("r", encoding="utf-8", errors="ignore") as stream:
        for idx, line in enumerate(stream):
            if not line.strip():
                continue
            try:
                step = json.loads(line)
            except (ValueError, TypeError):
                continue
            if not isinstance(step, dict) or step.get("type") != "PLANNER_RESPONSE":
                continue
            counts = [step.get(key) for key in ("input_tokens", "cache_read_tokens", "output_tokens")]
            if not all(is_count(value) for value in counts):
                return None
            rows.append((idx, step, *counts))
    meta = get_session_metadata(base_dir, session_id)
    events, seen = [], set()
    for idx, step, uncached, cache_read, output in rows:
        if not (uncached or cache_read or output):
            continue
        step_index = step.get("step_index")
        if not is_count(step_index) or step_index in seen:
            step_index = UNPAIRED_STEP_BASE + idx
        seen.add(step_index)
        created = step.get("created_at")
        events.append(build_recorded_event(
            session_id, step_index, created if isinstance(created, str) and created else None,
            meta["model"], uncached, cache_read, output, 0,
        ))
    if not events:
        return None
    return build_recorded_snapshot(
        session_id, meta["title"], events, ORIGIN_TRANSCRIPT_JSON, source_file_time(transcript_path),
    )


def _skip(stage: str, exc: Exception) -> None:
    print(f"Antigravity {stage} skipped ({type(exc).__name__}).", file=sys.stderr)


def capture_session(base_dir, session_id, hint=None):
    """Return ``(session, tier)`` from the best tier that has data, else ``(None, "skipped")``.

    A tier that fails for any reason degrades to the next one.
    """
    db_path = conversation_db_path(base_dir, session_id)
    if db_path is not None:
        try:
            from src.agy_conversation_usage import read_conversation_calls

            calls = read_conversation_calls(db_path)
            if calls:
                return build_real_session(session_id, calls, base_dir), TIER_CONVERSATION_DB
        except Exception as exc:
            _skip("conversation database", exc)
    path = _resolve_transcript(base_dir, session_id, hint)
    if path is None:
        return None, TIER_SKIPPED
    try:
        session = parse_transcript_json_usage(path, session_id, base_dir)
        if session is not None:
            return session, TIER_TRANSCRIPT_JSON
    except Exception as exc:
        _skip("transcript token counts", exc)
    session = parse_transcript(path, session_id, base_dir)
    return (session, TIER_ESTIMATE) if session is not None else (None, TIER_SKIPPED)


def _hint_belongs_to_root(hint: Path, base_dir: Path, session_id: str) -> bool:
    try:
        return hint.is_relative_to((base_dir / "brain" / session_id).resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _root_holding_session(base_dirs: list[Path], session_id: str) -> Path | None:
    """First root with the session's conversation database, else the first with its brain directory."""
    # os.path predicates answer False on OS errors, so one unreadable root cannot drop the hook payload.
    for base in base_dirs:
        database = conversation_db_path(base, session_id)
        if database is not None and os.path.isfile(database):
            return base
    for base in base_dirs:
        if os.path.isdir(base / "brain" / session_id):
            return base
    return None


def _hook_sources(base_dirs: list[Path], session_id: str, hint: Any) -> list[tuple[Path, Path | None]]:
    if not isinstance(hint, (str, os.PathLike)) or not hint:
        return [(base, None) for base in base_dirs]
    try:
        transcript = Path(hint).expanduser().resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return [(base, None) for base in base_dirs]
    # The payload can prioritize a known root and locate a transcript only.
    matching_root = next(
        (base for base in base_dirs if _hint_belongs_to_root(transcript, base, session_id)), None,
    )
    if matching_root is None:
        matching_root = _root_holding_session(base_dirs, session_id) or base_dirs[0]
    return [(matching_root, transcript), *((base, None) for base in base_dirs if base != matching_root)]


def _capture_best(
    session_id: str, sources: Iterable[tuple[Path, Path | None]],
) -> tuple[UsageSession | None, str]:
    """Capture one best snapshot across roots while keeping candidate ties stable."""
    candidates: list[tuple[UsageSession, str]] = []
    failures = []
    for base_dir, hint in sources:
        try:
            session, tier = capture_session(base_dir, session_id, hint)
        except Exception as exc:
            failures.append(exc)
            continue
        if session is not None:
            candidates.append((session, tier))
    if not candidates:
        if failures:
            raise failures[0]
        return None, TIER_SKIPPED
    for failure in failures:
        _skip("capture in another Antigravity root", failure)
    return max(candidates, key=lambda item: (
        _TIER_RANK[item[1]], item[0].call_count, item[0].usage.total_tokens,
    ))


def _write_sessions(sessions, db_path=None) -> int:
    from src.usage_store import write_usage_sessions

    return write_usage_sessions(PROVIDER, sessions, db_path=db_path)


def process_hook_payload(payload: Any, *, db_path=None, agy_dir=None, gemini_home=None) -> int | None:
    if not isinstance(payload, dict):
        return None
    tool_input = payload.get("tool_input")
    session_id = payload.get("conversationId") or (
        tool_input.get("conversationId") if isinstance(tool_input, dict) else None
    )
    if not isinstance(session_id, str) or not session_id.strip():
        return None
    base_dirs = _base_dirs(agy_dir, gemini_home)
    session, _tier = _capture_best(session_id, _hook_sources(base_dirs, session_id, payload.get("transcriptPath")))
    if session is None:
        return None
    # One snapshot per run: when the store rejects it (a better tier already
    # holds this session) nothing lower is tried.
    return session.usage.total_tokens if _write_sessions([session], db_path) else None


def backfill_agy_usage(*, db_path=None, agy_dir=None, gemini_home=None) -> tuple[int, int]:
    base_dirs = _base_dirs(agy_dir, gemini_home)
    if not any((base / "conversations").is_dir() or (base / "brain").is_dir() for base in base_dirs):
        raise FileNotFoundError("Antigravity conversations and brain directories are unavailable")
    grouped: dict[str, dict[Path, Path | None]] = {}
    database_ids: set[str] = set()

    # Visit conversation databases across roots before adding transcript-only IDs.
    for base in base_dirs:
        for db_file in sorted((base / "conversations").glob("*.db")):
            grouped.setdefault(db_file.stem, {})[base] = None
            database_ids.add(db_file.stem)
    for base in base_dirs:
        brain = base / "brain"
        for path in sorted(brain.glob("**/transcript.jsonl")):
            parts = path.relative_to(brain).parts
            if len(parts) > 1:
                grouped.setdefault(parts[0], {})[base] = path

    counts = {TIER_CONVERSATION_DB: 0, TIER_TRANSCRIPT_JSON: 0, TIER_ESTIMATE: 0, TIER_SKIPPED: 0}
    sessions = events = 0

    for session_id, paths in grouped.items():
        if session_id in database_ids and conversation_db_path(base_dirs[0], session_id) is None:
            counts[TIER_SKIPPED] += 1
            continue
        sources = (
            (base, _resolve_transcript(base, session_id) or paths[base])
            for base in base_dirs if base in paths
        )
        try:
            session, tier = _capture_best(session_id, sources)
            if session is not None and _write_sessions([session], db_path):
                counts[tier] += 1
                sessions += 1
                events += len(session.events)
            else:
                counts[TIER_SKIPPED] += 1
        except Exception as exc:
            counts[TIER_SKIPPED] += 1
            print(f"Antigravity backfill skipped {session_id}: {exc}", file=sys.stderr)

    print(
        f"Antigravity backfill: tier1={counts[TIER_CONVERSATION_DB]} tier2={counts[TIER_TRANSCRIPT_JSON]} "
        f"tier3={counts[TIER_ESTIMATE]} skipped={counts[TIER_SKIPPED]}",
        file=sys.stderr,
    )
    return sessions, events


def main(argv: list[str] | None = None) -> int:
    # Imports, CLI errors and hook failures all remain nonfatal to agy.
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        modes = parser.add_mutually_exclusive_group()
        modes.add_argument(
            "--backfill", action="store_true",
            help="capture every conversation database first, then transcript-only sessions",
        )
        modes.add_argument("--status", action="store_true", help="print shared usage database status")
        parser.add_argument("--db", type=Path)
        parser.add_argument("--agy-dir", type=Path, help="Limit capture to one Antigravity data directory")
        parser.add_argument("--gemini-home", type=Path, help="Antigravity GEMINI_HOME containing known history roots")
        args = parser.parse_args(argv)
        if args.status:
            from src.usage_store import get_usage_store_status
            print(json.dumps(get_usage_store_status(args.db), sort_keys=True))
        elif args.backfill:
            sessions, events = backfill_agy_usage(
                db_path=args.db,
                agy_dir=args.agy_dir,
                gemini_home=args.gemini_home,
            )
            print(f"Backfilled {sessions} Antigravity sessions ({events} events).", file=sys.stderr)
        else:
            # The hook protocol expects an empty JSON object on stdout.
            print("{}", flush=True)
            total = process_hook_payload(
                json.load(sys.stdin),
                db_path=args.db,
                agy_dir=args.agy_dir,
                gemini_home=args.gemini_home,
            )
            print(f"Antigravity capture: {total if total is not None else 'skipped'} tokens.", file=sys.stderr)
    except SystemExit as exc:
        if exc.code:
            print("Antigravity usage arguments rejected.", file=sys.stderr)
    except BaseException as exc:
        print(f"Antigravity usage capture skipped ({type(exc).__name__}: {exc}).", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
