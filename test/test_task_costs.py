from __future__ import annotations

import pytest

from src.parsers.task_costs import find_task_cost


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
