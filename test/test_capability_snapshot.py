import json

import pytest

from src.parsers.capability_snapshot import default_effort, load_snapshot
from src import pricing
from src.pricing import PRICING_CATALOG


@pytest.fixture
def snapshot_data():
    return {
        "date": "2026-12-15",
        "source": "synthetic fixture",
        "versions": {"intelligence": "5.0.2", "frontiercode": "2.0", "terminalbench": "4.1"},
        "units": "percentage_points",
        "rows": [
            {"provider": "claude", "model": "Claude Opus 5.5", "effort": "high", "intelligence": 50, "frontiercode": 40, "terminalbench": 60, "cost_per_task": 4},
            {"provider": "claude", "model": "Claude Opus 5.6", "effort": "max", "intelligence": 51, "frontiercode": 41, "terminalbench": 61, "cost_per_task": 5},
        ],
    }


def write_snapshot(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")
    path.chmod(0o600)
    return path


def test_exact_generations_efforts_and_provenance(tmp_path, snapshot_data):
    snapshot = load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data))
    assert snapshot.reason is None
    assert snapshot.provenance == {key: snapshot_data[key] for key in ("date", "source", "versions")}
    assert snapshot.lookup("anthropic", "claude-opus-5-5", "high").intelligence == 50
    assert snapshot.lookup("anthropic", "claude-5.5-opus", "high").intelligence == 50
    assert snapshot.lookup("claude", "Claude Opus 5.6", "max").intelligence == 51
    assert snapshot.lookup("claude", "Claude Opus 5.6", "high") is None
    assert snapshot.lookup("claude", "claude-opus-5-7", "high") is None
    assert snapshot.efforts("claude", "Claude Opus 5.5") == ["high"]


def test_duplicate_normalized_identity_is_ambiguous(tmp_path, snapshot_data):
    snapshot_data["rows"].append({**snapshot_data["rows"][0], "provider": "anthropic", "model": "claude-opus-5-5"})
    assert load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data)).reason == "snapshot_ambiguous"


def test_dated_claude_generation_matches_exact_snapshot(tmp_path, snapshot_data):
    snapshot_data["rows"][0]["model"] = "Claude Haiku 4.5"
    snapshot = load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data))
    assert snapshot.lookup("claude", "claude-haiku-4-5-20251001", "high").model == "Claude Haiku 4.5"
    assert snapshot.efforts("anthropic", "claude-haiku-4-5-20251001") == ["high"]
    assert snapshot.lookup("claude", "claude-haiku-4-6-20251001", "high") is None
    assert snapshot.lookup("claude", "claude-haiku-4-5-20250230", "high") is None
    assert snapshot.lookup("claude", "claude-haiku-4-5-future", "high") is None
    assert snapshot.lookup("codex", "claude-haiku-4-5-20251001", "high") is None


def test_dated_claude_alias_rows_are_ambiguous(tmp_path, snapshot_data):
    snapshot_data["rows"].append({**snapshot_data["rows"][0], "model": "claude-opus-5-5-20260922"})
    assert load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data)).reason == "snapshot_ambiguous"


def test_invalid_dated_claude_row_is_rejected(tmp_path, snapshot_data):
    snapshot_data["rows"][0]["model"] = "claude-haiku-4-5-20250230"
    assert load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data)).reason == "snapshot_invalid"


def test_duplicate_json_object_keys_are_ambiguous(tmp_path, snapshot_data):
    path = write_snapshot(tmp_path / "scores.json", snapshot_data)
    content = path.read_text(encoding="utf-8").replace('"intelligence": 50', '"intelligence": 49, "intelligence": 50')
    path.write_text(content, encoding="utf-8")
    assert load_snapshot(path).reason == "snapshot_ambiguous"


def test_fuzzy_pricing_does_not_supply_benchmark_identity(tmp_path, snapshot_data):
    assert PRICING_CATALOG.resolve("claude-opus-5-7", "claude").status == "known"
    snapshot = load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data))
    assert snapshot.lookup("claude", "claude-opus-5-7", "high") is None


@pytest.mark.parametrize("model", ["gpt-4o", "o1", "o3-mini"])
def test_compact_openai_generations_remain_valid(tmp_path, snapshot_data, model):
    snapshot_data["rows"][0].update(provider="codex", model=model)
    snapshot = load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data))
    assert snapshot.reason is None
    assert snapshot.lookup("openai", model, "high").model == model


@pytest.mark.parametrize(
    "field,value",
    [
        ("intelligence", None), ("frontiercode", float("nan")), ("terminalbench", float("inf")),
        ("terminalbench", 101), ("cost_per_task", 0), ("effort", "unknown"), ("provider", "unknown"),
        ("model", "mystery"), ("model", "mystery123"), ("model", "123"),
    ],
)
def test_invalid_rows_are_rejected(tmp_path, snapshot_data, field, value):
    snapshot_data["rows"][0][field] = value
    assert load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data)).reason == "snapshot_invalid"


@pytest.mark.parametrize("field,value", [("date", "2026-02-30"), ("source", ""), ("units", "fractions"), ("rows", [])])
def test_invalid_snapshot_metadata(tmp_path, snapshot_data, field, value):
    snapshot_data[field] = value
    assert load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data)).reason == "snapshot_invalid"


def test_incompatible_versions(tmp_path, snapshot_data):
    snapshot_data["versions"]["intelligence"] = "5.0"
    assert load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data)).reason == "version_mismatch"


def test_provenance_excludes_extra_version_metadata(tmp_path, snapshot_data):
    snapshot_data["versions"]["private"] = "private value"
    snapshot = load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data))
    assert snapshot.reason is None
    assert snapshot.provenance["versions"] == {
        "intelligence": "5.0.2", "frontiercode": "2.0", "terminalbench": "4.1"
    }


def test_deeply_nested_json_is_invalid(tmp_path):
    path = tmp_path / "scores.json"
    path.write_text("[" * 100000 + "]" * 100000, encoding="utf-8")
    path.chmod(0o600)
    assert load_snapshot(path).reason == "snapshot_invalid"


def test_missing_and_unsafe_file(tmp_path, snapshot_data):
    path = tmp_path / "scores.json"
    assert load_snapshot(path).reason == "snapshot_unavailable"
    write_snapshot(path, snapshot_data).chmod(0o644)
    assert load_snapshot(path).reason is None
    path.chmod(0o600)
    link = tmp_path / "link.json"
    link.symlink_to(path)
    assert load_snapshot(link).reason == "snapshot_invalid"


def test_bundled_data_ignores_home_and_exposes_complete_rows(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    snapshot = load_snapshot()
    assert snapshot.reason is None
    assert snapshot.provenance["date"] == "2026-12-14"
    assert snapshot.provenance["versions"] == {"intelligence": "5.0.2", "frontiercode": "2.0", "terminalbench": "4.1"}
    for provider, model in [("codex", "GPT-6.3 Astra"), ("codex", "GPT-6.2 Sol"), ("codex", "GPT-6.1 Terra"), ("codex", "GPT-6 Luna"), ("claude", "Claude Opus 5.5"), ("claude", "Claude Sonnet 5.5"), ("claude", "Claude Haiku 5.5"), ("antigravity", "Gemini 4 Neon"), ("antigravity", "Gemini 4 Hydrogen")]:
        assert snapshot.lookup(provider, model, "high") is not None
    assert snapshot.lookup("codex", "gpt-6-luna", "high").cost_per_task == 0.08
    assert snapshot.lookup("codex", "GPT-6 Luna", "low") is None
    assert snapshot.lookup("codex", "GPT-6.3 Astra", "persistent") is None
    assert snapshot.lookup("codex", "GPT-6.1 Sol", "high") is None
    rows = snapshot.task_cost_rows()
    assert len(rows) == 44
    assert {"name": "GPT-6 Luna (high)", "cost_per_task": 0.08} in rows


@pytest.mark.parametrize("model,effort", [("GPT-6.3 Astra", "medium"), ("GPT-6.3 Astra (Medium)", "medium"), ("Gemini 3 Neon", "medium"), ("Claude Opus 5.5", "high")])
def test_default_effort(model, effort):
    assert default_effort(model) == effort


def _bundled_claude_aliases():
    snapshot = load_snapshot()
    models = {row.model.casefold() for row in snapshot._rows.values() if row.provider == "claude"}
    return snapshot, [(alias, target) for alias, target in pricing._ALIASES if target.casefold() in models]


def test_bundled_snapshot_resolves_every_pricing_alias_of_its_claude_models():
    snapshot, aliases = _bundled_claude_aliases()
    assert aliases
    for alias, target in aliases:
        names = (alias,) if alias.endswith("-latest") else (alias, f"{alias}-20261214", f"{alias}-latest")
        for name in names:
            found = snapshot.lookup("anthropic", name, "high")
            assert found is not None and found.model == target, name
            assert snapshot.efforts("claude", name) == snapshot.efforts("claude", target), name


def test_dated_reversed_claude_name_matches_snapshot(tmp_path, snapshot_data):
    snapshot = load_snapshot(write_snapshot(tmp_path / "scores.json", snapshot_data))
    assert snapshot.lookup("claude", "claude-5-5-opus-20261214", "high").model == "Claude Opus 5.5"
    assert snapshot.lookup("claude", "claude-5-5-opus-20261340", "high") is None
