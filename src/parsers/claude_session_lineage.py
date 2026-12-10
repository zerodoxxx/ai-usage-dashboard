"""Recover pruned Claude subagent links from recorded transcript path hashes."""
from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping
from functools import lru_cache
from hashlib import sha256
from pathlib import Path

_PROVIDER = "claude-code"


def _project_dirs(projects_dir: Path) -> frozenset[str]:
    resolved = set()
    try:
        for path in projects_dir.iterdir():
            try:
                if path.is_dir():
                    resolved.add(str(path.resolve()))
            except (OSError, RuntimeError):
                continue
    except OSError:
        pass
    return frozenset(resolved)


def _path_hash(path: str) -> str | None:
    try:
        return sha256(path.encode("utf-8")).hexdigest()
    except UnicodeEncodeError:
        # The capture writer uses strict UTF-8, so no hash can match this path.
        return None


def _safe_name(raw_id: str) -> bool:
    return bool(raw_id.strip()) and raw_id not in {".", ".."} and not any(
        separator in raw_id for separator in ("/", "\\", "\0")
    )


@lru_cache(maxsize=4)
def _recover(
    project_dirs: frozenset[str],
    capture_hashes: frozenset[tuple[str, tuple[str, ...]]],
    known_child_ids: frozenset[str],
) -> tuple[tuple[str, str], ...]:
    drivers = {}
    children = {}
    for raw_id, source_hashes in capture_hashes:
        if not _safe_name(raw_id) or not source_hashes:
            continue
        if raw_id.startswith("agent-"):
            if raw_id not in known_child_ids:
                children[raw_id] = source_hashes
        else:
            drivers[raw_id] = source_hashes

    matches: defaultdict[str, set[str]] = defaultdict(set)
    for directory in project_dirs:
        for driver_id, source_hashes in drivers.items():
            driver_path = f"{directory}/{driver_id}"
            driver_hash = _path_hash(f"{driver_path}.jsonl")
            if driver_hash is None or driver_hash not in source_hashes:
                continue
            for child_id, child_hashes in children.items():
                child_hash = _path_hash(f"{driver_path}/subagents/{child_id}.jsonl")
                if child_hash is not None and child_hash in child_hashes:
                    matches[child_id].add(driver_id)
    return tuple(
        (child_id, next(iter(parent_ids)))
        for child_id, parent_ids in matches.items()
        if len(parent_ids) == 1
    )


def recover_claude_session_parents(
    projects_dir: Path,
    capture_hashes: Mapping[str, tuple[str, ...]],
    known_child_ids: Collection[str],
) -> dict[tuple[str, str], tuple[str, str]]:
    """Return links for unique child hashes under a verified driver transcript path."""
    project_dirs = _project_dirs(projects_dir)
    if not project_dirs:
        return {}
    links = _recover(project_dirs, frozenset(capture_hashes.items()), frozenset(known_child_ids))
    return {(_PROVIDER, child_id): (_PROVIDER, driver_id) for child_id, driver_id in links}
