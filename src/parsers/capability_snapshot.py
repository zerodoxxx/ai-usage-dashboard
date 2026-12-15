"""Read validated, locally supplied capability evidence."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import json
import math
import os
from pathlib import Path
import re
import stat
from typing import Any


_PROVIDERS = {
    "claude": "claude", "claude-code": "claude", "anthropic": "claude",
    "codex": "codex", "openai": "codex", "chatgpt": "codex",
    "antigravity": "antigravity", "agy": "antigravity", "gemini": "antigravity", "google": "antigravity",
}
_EFFORTS = ("low", "medium", "high", "xhigh", "max", "non-reasoning")
_VERSIONS = {"intelligence": "5.0.2", "frontiercode": "2.0", "terminalbench": "4.1"}
SNAPSHOT_PATH = Path(__file__).resolve().parents[1] / "data" / "capabilities.json"
# Claude names in either word order, with or without the "claude" prefix, then an optional
# "latest" or YYYYMMDD suffix: claude-opus-5-5, claude-5.5-opus-20261214, sonnet-5-5-latest.
_CLAUDE_VERSION = r"\d{1,2}(?: \d{1,2})?"
_CLAUDE_NAMES = (
    re.compile(rf"(?:claude )?(?P<family>opus|sonnet|haiku) (?P<version>{_CLAUDE_VERSION})(?: (?P<suffix>latest|\d{{8}}))?"),
    re.compile(rf"claude (?P<version>{_CLAUDE_VERSION}) (?P<family>opus|sonnet|haiku)(?: (?P<suffix>latest|\d{{8}}))?"),
)


def _identity(value: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", value.casefold()))


def _model_identity(provider: str, model: str, *, strict: bool = False) -> str:
    identity = _identity(model)
    if provider == "claude":
        for pattern in _CLAUDE_NAMES:
            match = pattern.fullmatch(identity)
            if not match:
                continue
            suffix = match["suffix"]
            if suffix and suffix != "latest":
                try:
                    date.fromisoformat(suffix)
                except ValueError:
                    if strict:
                        raise
                    return identity
            return f"claude {match['family']} {match['version']}"
    return identity


class _DuplicateKey(ValueError):
    pass


def _unique_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise _DuplicateKey
        result[key] = value
    return result


def _has_explicit_generation(provider: str, identity: str) -> bool:
    if re.search(r"[a-z]", identity) and any(part.isdecimal() for part in identity.split()):
        return True
    # The OpenAI catalog also uses compact names such as gpt-4o and o3-mini.
    return provider == "codex" and bool(re.match(r"(?:gpt \d+o|o\d+)(?: |$)", identity))


def default_effort(model: str) -> str:
    """Return the effort used by the legacy task-cost index."""
    model = re.sub(
        r"\s*\(\s*(?:low|medium|high|xhigh|max|non-reasoning)\s*(?:,\s*default fallback\s*)?\)\s*$",
        "", model, flags=re.IGNORECASE,
    )
    identity = _identity(model)
    return "medium" if re.fullmatch(r"(?:gemini(?: \d+)* neon|gpt(?: \d+)* astra)", identity) else "high"


@dataclass(frozen=True, slots=True)
class Evidence:
    provider: str
    model: str
    effort: str
    intelligence: float
    frontiercode: float
    terminalbench: float
    cost_per_task: float


@dataclass(slots=True)
class Snapshot:
    reason: str | None = None
    provenance: dict[str, Any] = field(default_factory=dict)
    _rows: dict[tuple[str, str, str], Evidence] = field(default_factory=dict)

    def task_cost_rows(self) -> list[dict[str, Any]]:
        return [
            {"name": f"{entry.model} ({entry.effort})", "cost_per_task": entry.cost_per_task}
            for entry in self._rows.values()
        ]

    def lookup(self, provider: str, model: str, effort: str) -> Evidence | None:
        normalized_provider = _PROVIDERS.get(provider.casefold(), "")
        return self._rows.get((normalized_provider, _model_identity(normalized_provider, model), effort.casefold()))

    def efforts(self, provider: str, model: str) -> list[str]:
        normalized_provider = _PROVIDERS.get(provider.casefold(), "")
        identity = _model_identity(normalized_provider, model)
        return [effort for effort in _EFFORTS if (normalized_provider, identity, effort) in self._rows]


def _number(value: Any, *, score: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError
    number = float(value)
    if not math.isfinite(number) or (not 0 <= number <= 100 if score else number <= 0):
        raise ValueError
    return number


def _parse(data: Any) -> Snapshot:
    if not isinstance(data, dict):
        raise ValueError
    date_value, source, versions = data.get("date"), data.get("source"), data.get("versions")
    if not isinstance(date_value, str) or date.fromisoformat(date_value).isoformat() != date_value:
        raise ValueError
    if not isinstance(source, str) or not source.strip() or not isinstance(versions, dict):
        raise ValueError
    if not all(isinstance(versions.get(key), str) and versions[key] for key in _VERSIONS):
        raise ValueError
    if any(versions[key] != value for key, value in _VERSIONS.items()):
        return Snapshot(reason="version_mismatch")
    if data.get("units") != "percentage_points" or not isinstance(data.get("rows"), list) or not data["rows"]:
        raise ValueError
    result = Snapshot(provenance={
        "date": date_value, "source": source,
        "versions": {key: versions[key] for key in _VERSIONS},
    })
    for row in data["rows"]:
        if not isinstance(row, dict):
            raise ValueError
        provider, model, effort = row.get("provider"), row.get("model"), row.get("effort")
        if not all(isinstance(value, str) and value.strip() for value in (provider, model, effort)):
            raise ValueError
        provider = _PROVIDERS.get(provider.casefold())
        effort = effort.casefold()
        identity = _model_identity(provider or "", model, strict=True)
        if provider is None or effort not in _EFFORTS or not _has_explicit_generation(provider, identity):
            raise ValueError
        entry = Evidence(
            provider, model, effort,
            *(_number(row.get(key), score=True) for key in ("intelligence", "frontiercode", "terminalbench")),
            _number(row.get("cost_per_task"), score=False),
        )
        key = (provider, identity, effort)
        if key in result._rows:
            return Snapshot(reason="snapshot_ambiguous")
        result._rows[key] = entry
    return result


def load_snapshot(path: Path | None = None) -> Snapshot:
    """Read a snapshot, returning a reason when it cannot be assessed."""
    path = path if path is not None else SNAPSHOT_PATH
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return Snapshot(reason="snapshot_invalid")
        descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        with os.fdopen(descriptor, encoding="utf-8") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return Snapshot(reason="snapshot_invalid")
            return _parse(json.load(handle, object_pairs_hook=_unique_object))
    except OSError:
        return Snapshot(reason="snapshot_unavailable")
    except _DuplicateKey:
        return Snapshot(reason="snapshot_ambiguous")
    except (ValueError, TypeError, OverflowError, UnicodeError, RecursionError):
        return Snapshot(reason="snapshot_invalid")
