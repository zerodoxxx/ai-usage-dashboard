"""Capability scoring policy at its public boundary."""

from dataclasses import dataclass

import pytest

from src.parsers.capability_scoring import score_capability


@dataclass
class Evidence:
    intelligence: float = 50
    frontiercode: float = 40
    terminalbench: float = 60
    cost_per_task: float = 4


def score(*, intelligence=0, frontier=0, terminal=0, weight=0.6, cost=1):
    source = Evidence()
    destination = Evidence(
        source.intelligence - intelligence,
        source.frontiercode - frontier,
        source.terminalbench - terminal,
        cost,
    )
    return score_capability(source, destination, 100, weight)


def test_synthetic_example_keeps_full_precision():
    result = score(frontier=2, terminal=6)
    assert result['coding_gap'] == 3.6
    assert result['estimated_cost_usd'] == 25
    assert result['estimated_cost_change'] == -75
    assert result['credited_savings_usd'] == pytest.approx(75 * 6.4 / 7)
    assert round(result['credited_savings_usd'], 2) == 68.57


@pytest.mark.parametrize(
    ('intelligence', 'frontier', 'terminal', 'weight', 'status', 'credit'),
    [
        (0, 3, 3, 0.6, 'comparable', 1),
        (0, 5, 5, 0.6, 'comparable', 5 / 7),
        (5.5, 0, 0, 0.6, 'trade_off', 1 - (5.5 / 6) ** 2),
        (6, 0, 0, 0.6, 'downgrade', 0),
        (0, 10, 0, 0, 'trade_off', 0.4),
        (0, 0, 10, 1, 'trade_off', 0.4),
        (0, 10, 10, 0.6, 'downgrade', 0),
        (0, 15, 0, 0, 'downgrade', 0),
        (-6, -4, -5, 0.6, 'comparable', 1),
    ],
)
def test_policy_boundaries(intelligence, frontier, terminal, weight, status, credit):
    result = score(intelligence=intelligence, frontier=frontier, terminal=terminal, weight=weight)
    assert result['status'] == status
    assert result['final_credit'] == pytest.approx(credit)


def test_zero_weight_loss_still_caps_and_warns():
    result = score(frontier=12, weight=0)
    assert result['coding_gap'] == 0
    assert result['status'] == 'trade_off'
    assert result['coding_credit'] == 0.4
    assert result['caveats']


def test_thresholds_use_nine_decimal_rounding():
    assert score(intelligence=5.9999999996)['status'] == 'downgrade'
    assert score(frontier=9.9999999996, weight=0)['coding_credit'] == 0.4
    assert score(frontier=4.9999999996)['caveats']


def test_half_values_round_like_guide_for_losses_and_gap():
    source = Evidence(intelligence=1.2345678905, frontiercode=1.2345678905, terminalbench=0)
    destination = Evidence(intelligence=0, frontiercode=0, terminalbench=0)
    result = score_capability(source, destination, 100, 1)
    assert result['intelligence_loss'] == 1.234567891
    assert result['frontiercode_loss'] == 1.234567891

    source = Evidence(frontiercode=1.234567890, terminalbench=1.234567891)
    result = score_capability(source, destination, 100, 0.5)
    assert result['coding_gap'] == 1.234567891


def test_credit_tie_tolerance():
    assert score(intelligence=3, frontier=4.75, terminal=4.75)['limiting_factor'] == 'both'
    assert score(intelligence=3, frontier=4.750000005, terminal=4.750000005)['limiting_factor'] == 'both'
    assert score(intelligence=3, frontier=4.750000014, terminal=4.750000014)['limiting_factor'] == 'coding'


@pytest.mark.parametrize(('cost', 'change', 'credit'), [(1, -75, 75), (4, 0, 0), (5, 25, 0)])
def test_cost_change_and_savings(cost, change, credit):
    result = score(cost=cost)
    assert result['baseline_cost_usd'] == 100
    assert result['estimated_cost_usd'] == 100 + change
    assert result['estimated_cost_change'] == change
    assert result['credited_savings_usd'] == credit
