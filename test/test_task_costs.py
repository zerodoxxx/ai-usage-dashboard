from __future__ import annotations

import pytest

from src.parsers.task_costs import TaskCostIndex, find_task_cost


def row(name: str, cost: float = 1.0, slug: str = "unused") -> dict:
    return {"name": name, "slug": slug, "cost_per_task": cost}


@pytest.mark.parametrize(("name", "model"), [
    ("Claude Opus 5.5", "claude-opus-5-5"),
    ("GPT-6.2 Sol", "gpt-6.2-sol"),
    ("Gemini 4 Hydrogen", "GEMINI-4-hydrogen"),
])
def test_exact_normalized_name(name: str, model: str) -> None:
    candidate = row(name)
    assert find_task_cost([candidate], model) is candidate


def test_name_prevents_cross_version_and_variant_matches() -> None:
    candidate = row("Claude Opus 5.6", slug="claude-opus-5-5")
    assert find_task_cost([candidate], "Claude Opus 5.5") is None
    assert find_task_cost([row("Claude Opus 5.5 Latest")], "Claude Opus 5.5") is None
    assert find_task_cost([row("Gemini 4 Hydrogen Flash")], "Gemini 4 Hydrogen") is None


def test_effort_selection_and_ambiguity() -> None:
    high = row("GPT-6.2 Sol (High, Default Fallback)")
    medium = row("GPT-6.2 Sol (Medium)")
    neutral = row("GPT-6.2 Sol")
    assert find_task_cost([high, medium], "gpt-6.2-sol", "high") is high
    assert find_task_cost([high, medium], "GPT-6.2 Sol (Medium)") is medium
    assert find_task_cost([high, medium], "gpt-6.2-sol") is None
    assert find_task_cost([high, medium], "gpt-6.2-sol", "low") is None
    assert find_task_cost([high, neutral], "gpt-6.2-sol", "low") is neutral
    assert find_task_cost([high, neutral], "gpt-6.2-sol") is neutral
    assert find_task_cost([high], "gpt-6.2-sol") is high
    assert find_task_cost([high, dict(high)], "gpt-6.2-sol", "high") is None


@pytest.mark.parametrize("effort", ["xhigh", "Max", "Non-reasoning"])
def test_known_effort_names(effort: str) -> None:
    candidate = row(f"Claude Opus 5.5 ({effort})")
    assert find_task_cost([candidate], "claude-opus-5-5", effort) is candidate


def test_unknown_parenthetical_is_part_of_model_name() -> None:
    assert find_task_cost([row("Claude Opus 5.5 (Experimental)")], "Claude Opus 5.5") is None


@pytest.mark.parametrize("cost", [0, -1, float("nan"), float("inf"), None, "1", True])
def test_invalid_cost_is_not_a_match(cost: object) -> None:
    assert find_task_cost([row("Claude Opus 5.5", cost)], "Claude Opus 5.5") is None


def test_unknown_raw_effort_does_not_match_lone_specified_variant() -> None:
    high = row("GPT-6.2 Sol (High)", 0.3)
    assert find_task_cost([high], "gpt-6.2-sol", "unknown-raw-effort") is None
    assert find_task_cost([high], "gpt-6.2-sol") is high


def test_task_cost_index_variants_and_ambiguity() -> None:
    high = row("GPT-6.2 Sol (High)", 0.3)
    medium = row("GPT-6.2 Sol (Medium)", 0.15)
    neutral = row("GPT-6.2 Sol", 0.2)
    opus = row("Claude Opus 5.5", 0.4)

    idx = TaskCostIndex([high, medium, opus])
    assert idx.row_count == 3
    entry = idx.lookup("gpt-6.2-sol", "high")
    assert entry is not None and entry.row is high and entry.cost_per_task == 0.3
    assert idx.has_effort_variants("gpt-6.2-sol") is True
    assert idx.has_effort_variants("claude-opus-5-5") is False
    assert idx.has_effort_variants("missing-model") is False

    # Ambiguous effort must not fall back to neutral when requested explicitly.
    dup_high_idx = TaskCostIndex([high, dict(high), neutral])
    assert dup_high_idx.lookup("gpt-6.2-sol", "high") is None
    low_match = dup_high_idx.lookup("gpt-6.2-sol", "low")
    assert low_match is not None and low_match.row is neutral
    assert dup_high_idx.has_effort_variants("gpt-6.2-sol") is False

    # Ambiguous neutral still allows unique effort lookup.
    dup_neutral_idx = TaskCostIndex([high, neutral, dict(neutral)])
    high_match = dup_neutral_idx.lookup("gpt-6.2-sol", "high")
    assert high_match is not None and high_match.row is high
    assert dup_neutral_idx.lookup("gpt-6.2-sol", "low") is None
    assert dup_neutral_idx.has_effort_variants("gpt-6.2-sol") is True
