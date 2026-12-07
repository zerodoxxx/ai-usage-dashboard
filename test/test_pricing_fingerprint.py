"""Tests for per-entry pricing fingerprint determinism and selective invalidation."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import src.pricing as pricing_module
from src.pricing import (
    PRICING_CATALOG,
    PRICING_RULES_VERSION,
    apply_used_model_rates,
    entry_pricing_fingerprint,
    refresh_pricing,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_cache_file(
    path: Path,
    *,
    gpt_luna_input: float = 0.1,
    gpt_sol_input: float = 4.0,
    fetched_at: str = "2026-12-01T00:00:00+00:00",
    etag: str | None = '"etag-1"',
    extra_models: dict[str, dict] | None = None,
) -> None:
    index: dict[str, dict] = {
        "gpt-6-luna": {
            "litellm_provider": "openai",
            "uncached_input": gpt_luna_input,
            "cached_input": gpt_luna_input * 0.1,
            "output": 0.5,
        },
        "gpt-5.6-sol": {
            "litellm_provider": "openai",
            "uncached_input": gpt_sol_input,
            "cached_input": gpt_sol_input * 0.1,
            "output": 20.0,
        },
        "claude-sonnet-4-5": {
            "litellm_provider": "anthropic",
            "uncached_input": 3.0,
            "cached_input": 0.3,
            "output": 15.0,
            "cache_creation": 3.75,
            "cache_write": 3.75,
            "cache_write_5m": 3.75,
            "cache_write_1h": 6.0,
        },
        "deepseek-v4-pro": {
            "litellm_provider": "deepseek",
            "uncached_input": 1.32,
            "cached_input": 0.044,
            "output": 3.96,
        },
    }
    for i in range(1, 18):
        index[f"filler-openai-{i}"] = {
            "litellm_provider": "openai",
            "uncached_input": 1.0,
            "cached_input": 0.1,
            "output": 2.0,
        }
    if extra_models:
        index.update(extra_models)

    payload = {
        "source": "litellm",
        "schema_version": 1,
        "source_url": pricing_module.LITELLM_PRICING_URL,
        "fetched_at": fetched_at,
        "etag": etag,
        "last_modified": "Tue, 01 Dec 2026 00:00:00 GMT",
        "index": index,
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, sort_keys=True), encoding="utf-8")


@pytest.fixture(autouse=True)
def _isolate_pricing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    orig_entries = dict(pricing_module.PRICING_CATALOG._entries)
    orig_model_pricing = dict(pricing_module.MODEL_PRICING)
    orig_pricing_states = {k: dict(v) for k, v in pricing_module._PRICING_STATES.items()}
    orig_index_by_key = {k: dict(v) for k, v in pricing_module._PRICING_INDEX_BY_KEY.items()}
    orig_active_key = pricing_module._ACTIVE_PRICING_CACHE_KEY
    orig_used_models = set(pricing_module._USED_MODELS)
    orig_applied_pairs = dict(pricing_module._APPLIED_PAIRS_VERSION)
    orig_version = pricing_module._PRICING_INDEX_VERSION

    monkeypatch.setenv("AI_USAGE_PRICING_CACHE", str(tmp_path / "isolated-pricing.json"))
    yield

    pricing_module.PRICING_CATALOG._entries = orig_entries
    pricing_module.MODEL_PRICING.clear()
    pricing_module.MODEL_PRICING.update(orig_model_pricing)
    pricing_module._PRICING_STATES.clear()
    pricing_module._PRICING_STATES.update(orig_pricing_states)
    pricing_module._PRICING_INDEX_BY_KEY.clear()
    pricing_module._PRICING_INDEX_BY_KEY.update(orig_index_by_key)
    pricing_module._ACTIVE_PRICING_CACHE_KEY = orig_active_key
    pricing_module._USED_MODELS.clear()
    pricing_module._USED_MODELS.update(orig_used_models)
    pricing_module._APPLIED_PAIRS_VERSION.clear()
    pricing_module._APPLIED_PAIRS_VERSION.update(orig_applied_pairs)
    pricing_module._PRICING_INDEX_VERSION = orig_version


def _subprocess_fingerprint(cache_path: Path, used_models: list[tuple[str | None, str]]) -> str:
    script = (
        "import json, sys\n"
        "import src.pricing as pricing_module\n"
        "def _offline(*_a, **_kw): raise OSError('offline')\n"
        "pricing_module.urlopen = _offline\n"
        "cache_path = sys.argv[1]\n"
        "models = [tuple(item) for item in json.loads(sys.argv[2])]\n"
        "pricing_module.refresh_pricing(cache_path=cache_path)\n"
        "pricing_module.apply_used_model_rates(models)\n"
        "print(pricing_module.entry_pricing_fingerprint(models))\n"
    )
    env = dict(os.environ)
    env["AI_USAGE_PRICING_CACHE"] = str(cache_path)
    proc = subprocess.run(
        [sys.executable, "-c", script, str(cache_path), json.dumps([list(m) for m in used_models])],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def test_same_fingerprint_across_two_fresh_subprocesses(tmp_path: Path) -> None:
    cache_path = tmp_path / "pricing.json"
    _write_cache_file(cache_path, fetched_at=datetime.now(timezone.utc).isoformat())

    models = [("codex", "gpt-6-luna"), ("claude", "claude-sonnet-4-5"), ("deepseek", "deepseek-v4-pro")]
    fp1 = _subprocess_fingerprint(cache_path, models)
    fp2 = _subprocess_fingerprint(cache_path, models)

    assert len(fp1) == 64
    assert fp1 == fp2


def test_fingerprint_changes_when_used_model_rate_changes_in_cache(tmp_path: Path) -> None:
    cache_path = tmp_path / "pricing.json"
    now_iso = datetime.now(timezone.utc).isoformat()
    _write_cache_file(cache_path, gpt_luna_input=0.1, fetched_at=now_iso)
    fp_before = _subprocess_fingerprint(cache_path, [("codex", "gpt-6-luna")])

    _write_cache_file(cache_path, gpt_luna_input=0.99, fetched_at=now_iso)
    fp_after = _subprocess_fingerprint(cache_path, [("codex", "gpt-6-luna")])

    assert fp_before != fp_after


def test_fingerprint_unchanged_when_only_cache_metadata_changes(tmp_path: Path) -> None:
    cache_path = tmp_path / "pricing.json"
    _write_cache_file(cache_path, fetched_at="2026-12-01T00:00:00+00:00", etag='"etag-a"')
    # Even if stale/expired or metadata differs, rate resolution is unchanged (without network).
    fp1 = _subprocess_fingerprint(cache_path, [("codex", "gpt-6-luna")])

    _write_cache_file(cache_path, fetched_at="2026-12-06T12:34:56+00:00", etag='"etag-b"')
    fp2 = _subprocess_fingerprint(cache_path, [("codex", "gpt-6-luna")])

    assert fp1 == fp2


def test_fingerprint_unchanged_for_entry_x_when_unrelated_model_discovered(tmp_path: Path) -> None:
    cache_path = tmp_path / "pricing.json"
    _write_cache_file(
        cache_path,
        fetched_at=datetime.now(timezone.utc).isoformat(),
        extra_models={
            "brand-new-model-y": {
                "litellm_provider": "openai",
                "uncached_input": 7.5,
                "cached_input": 0.75,
                "output": 30.0,
            }
        },
    )
    refresh_pricing(cache_path=cache_path)
    apply_used_model_rates([("codex", "gpt-6-luna")])
    fp_before = entry_pricing_fingerprint([("codex", "gpt-6-luna")])

    # Discovering an unrelated model bumps PRICING_CATALOG.version and updates state["models"]
    # but must NOT change entry X's fingerprint.
    version_before = PRICING_CATALOG.version
    apply_used_model_rates([("codex", "brand-new-model-y")])
    assert PRICING_CATALOG.version > version_before
    fp_after = entry_pricing_fingerprint([("codex", "gpt-6-luna")])

    assert fp_before == fp_after


def test_fingerprint_changes_when_pricing_rules_version_bumps(monkeypatch: pytest.MonkeyPatch) -> None:
    assert isinstance(PRICING_RULES_VERSION, int)
    models = [("codex", "gpt-6-luna")]
    fp_v1 = entry_pricing_fingerprint(models)

    monkeypatch.setattr(pricing_module, "PRICING_RULES_VERSION", PRICING_RULES_VERSION + 1)
    fp_v2 = entry_pricing_fingerprint(models)

    assert fp_v1 != fp_v2
