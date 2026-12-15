from __future__ import annotations

import pytest

from src.parsers.task_costs import TaskCostIndex


def row(name: str, cost: float = 1.0, slug: str = "unused") -> dict:
    return {"name": name, "slug": slug, "cost_per_task": cost}


def test_only_unique_high_is_selected_for_each_model() -> None:
    high = row("Claude Sonnet 5.5 (High, Default Fallback)", 2.0)
    entries = [row("Claude Sonnet 5.5 (Medium)"), high, row("Claude Sonnet 5.5 (Xhigh)")]
    index = TaskCostIndex(entries)
    assert index.row_count == 3
    entry = index.lookup("claude-sonnet-5-5")
    assert entry is not None and entry.row is high and entry.cost_per_task == 2.0
    assert TaskCostIndex([high, dict(high)]).lookup("claude-sonnet-5-5") is None


@pytest.mark.parametrize(("name", "model"), [
    ("Claude Opus 5.5 (HIGH)", "claude-opus-5-5"),
    ("GPT-6.2 Sol (High)", "gpt-6.2-sol"),
    ("Gemini 4 Hydrogen (high)", "GEMINI-4-hydrogen"),
])
def test_exact_normalized_name(name: str, model: str) -> None:
    candidate = row(name)
    entry = TaskCostIndex([candidate]).lookup(model)
    assert entry is not None and entry.row is candidate


def test_name_prevents_cross_version_and_variant_matches() -> None:
    entries = [
        row("Claude Opus 5.6 (High)", slug="claude-opus-5-5"),
        row("Claude Opus 5.5 Latest (High)"),
        row("Gemini 4 Hydrogen Flash (High)"),
        row("Claude Opus 5.5 (Experimental) (High)"),
    ]
    index = TaskCostIndex(entries)
    assert index.lookup("Claude Opus 5.5") is None
    assert index.lookup("Gemini 4 Hydrogen") is None


def test_lookup_ignores_explicit_effort_in_model_label() -> None:
    high = row("Gemini 3.8 Flash (High)")
    index = TaskCostIndex([high])
    for model in ("Gemini 3.8 Flash (High)", "Gemini 3.8 Flash (Low)",
                  "Gemini 3.8 Flash (Medium, Default Fallback)"):
        entry = index.lookup(model)
        assert entry is not None and entry.row is high
    assert index.lookup("Gemini 3.9 Flash (High)") is None


@pytest.mark.parametrize("suffix", ["", " (Low)", " (Medium)", " (Xhigh)", " (Max)", " (Non-reasoning)", " (Experimental)"])
def test_other_efforts_do_not_substitute_for_high(suffix: str) -> None:
    index = TaskCostIndex([row(f"Claude Opus 5.5{suffix}")])
    assert index.row_count == 1
    assert index.lookup("Claude Opus 5.5") is None


@pytest.mark.parametrize("cost", [0, -1, float("nan"), float("inf"), None, "1", True, 10**400])
def test_invalid_cost_is_not_a_match(cost: object) -> None:
    assert TaskCostIndex([row("Claude Opus 5.5 (High)", cost)]).lookup("Claude Opus 5.5") is None


@pytest.mark.parametrize(("name", "model"), [
    ("Gemini 4 Neon", "gemini-4-neon"),
    ("GPT-6.2 Astra", "gpt-6.2-astra"),
    ("GPT-6.3 Astra", "gpt-6.3-astra (High)"),
])
def test_exceptions_use_unique_medium(name: str, model: str) -> None:
    medium = row(f"{name} (Medium, Default Fallback)", 2.0)
    high = row(f"{name} (High)", 4.0)
    entry = TaskCostIndex([high, medium]).lookup(model)
    assert entry is not None and entry.row is medium
    assert TaskCostIndex([high]).lookup(model) is None
    assert TaskCostIndex([medium, dict(medium)]).lookup(model) is None


def test_exceptions_do_not_absorb_other_versions_or_variants() -> None:
    index = TaskCostIndex([
        row("GPT-6.2 Astra (Medium)"),
        row("GPT-6.3 Astra Mini (Medium)"),
        row("GPT-6.3 Astra Mini (High)", 3.0),
        row("Gemini 4 Neon Flash (High)", 4.0),
    ])
    assert index.lookup("GPT-6.3 Astra") is None
    assert index.lookup("Gemini 5 Neon") is None
    assert index.lookup("GPT-6.3 Astra Mini").cost_per_task == 3.0
    assert index.lookup("Gemini 4 Neon Flash").cost_per_task == 4.0


def test_rows_are_read_once_when_indexed() -> None:
    class CountingRow(dict):
        reads = 0

        def get(self, key, default=None):
            self.reads += 1
            return super().get(key, default)

    candidate = CountingRow(row("GPT-6.2 Astra (Medium)"))
    index = TaskCostIndex([candidate])
    for _ in range(10):
        assert index.lookup("GPT-6.2 Astra") is not None
    assert candidate.reads == 2
