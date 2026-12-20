"""Capability assessments preserve the existing routing simulation."""

import json

import pytest

from src.parsers.capability_snapshot import load_snapshot
from src.parsers.routing_capability import CapabilityRequest
from src.parsers.routing_simulator import simulate_model_routing


@pytest.fixture
def snapshot(tmp_path):
    path = tmp_path / "capabilities.json"
    rows = []
    for model, effort, cost, frontier, terminal in (
        ("Claude Opus 4.6", "high", 4, 40, 60),
        ("Claude Opus 4.6", "max", 8, 42, 62),
        ("Claude Sonnet 4.6", "high", 1, 38, 54),
    ):
        rows.append(dict(provider="claude", model=model, effort=effort,
                         intelligence=50, frontiercode=frontier,
                         terminalbench=terminal, cost_per_task=cost))
    path.write_text(json.dumps(dict(date="2026-12-01", source="synthetic",
                                   versions=dict(intelligence="5.0.2", frontiercode="2.0", terminalbench="4.1"),
                                   units="percentage_points", rows=rows)))
    path.chmod(0o600)
    return load_snapshot(path)


def session(model="claude-opus-4-6", tokens=20_000_000, **extra):
    return dict(id="test", tool="claude-code", model=model, uncached_input=tokens,
                total_tokens=tokens, call_count=1, **extra)


def simulate(snapshot, sessions, destination="Claude Sonnet 4.6", **kwargs):
    request = CapabilityRequest(snapshot, kwargs.pop("source_effort", None),
                                kwargs.pop("destination_effort", None), kwargs.pop("weight", 0.6))
    args = dict(source_model="Claude Opus 4.6", destination_model=destination, **kwargs)
    legacy = simulate_model_routing(sessions, **args)
    result = simulate_model_routing(sessions, capability=request, **args)
    assessment = result.pop("assessment")
    assert result == legacy
    return result, assessment


def test_routed_basis_with_untouched_usage(snapshot):
    result, assessment = simulate(snapshot, [session(), session("claude-sonnet-4-6", 1_000_000)])
    assert result["untouched"]["cost_usd"] == pytest.approx(3)
    assert assessment["baseline_cost_usd"] == pytest.approx(100)
    assert assessment["estimated_cost_usd"] == pytest.approx(25)
    assert assessment["estimated_cost_change"] == pytest.approx(-75)
    assert assessment["credited_savings_usd"] == pytest.approx(75 * 6.4 / 7)
    assert assessment["coverage"] == {"partial": False, "excluded": False, "routed": True}


@pytest.mark.parametrize("marker", [dict(cost_source="reported", cost_cached_usd=7), dict(cost_source="mixed", cost_cached_usd=7)])
def test_reported_and_mixed_repriced_in_identity(snapshot, marker):
    result, assessment = simulate(snapshot, [session(**marker)], destination="Claude Opus 4.6", destination_effort="max")
    assert result["is_identity"]
    assert assessment["baseline_cost_usd"] == pytest.approx(100)
    assert assessment["estimated_cost_change"] == pytest.approx(100)
    assert assessment["credited_savings_usd"] == 0
    assert assessment["inputs"]["identity"] is False


def test_unavailable_and_no_matching_usage(snapshot, tmp_path):
    _, missing = simulate(load_snapshot(tmp_path / "missing"), [session()])
    assert missing["status"] == "unassessed"
    assert missing["reason"] == "snapshot_unavailable"
    assert missing["credited_savings_usd"] is None
    _, empty = simulate(snapshot, [session("claude-sonnet-4-6")])
    assert empty["status"] == "unassessed"
    assert empty["reason"] == "no_matching_usage"


def test_partial_exclusion_and_unknown_effort(snapshot):
    result, assessment = simulate(snapshot, [session(), session("unknown-model")])
    assert result["status"] == "partial"
    assert assessment["coverage"]["partial"] is False
    assert assessment["coverage"]["excluded"] is False
    assert assessment["coverage"]["routed"] is True
    _, missing = simulate(snapshot, [session()], source_effort="low")
    assert missing["status"] == "unassessed"
    assert missing["credited_savings_usd"] is None


def test_task_method_uses_same_snapshot_prices(snapshot):
    rows = (
        dict(name="Claude Opus 4.6 (High)", slug="claude-opus-4-6-high", cost_per_task=4),
        dict(name="Claude Sonnet 4.6 (High)", slug="claude-sonnet-4-6-high", cost_per_task=1),
    )
    result, assessment = simulate(snapshot, [session()], task_cost_rows=rows)
    assert result["estimate"]["method"] == "task"
    assert result["routed"]["baseline_cost_usd"] == assessment["baseline_cost_usd"]
    assert result["routed"]["simulated_cost_usd"] == assessment["estimated_cost_usd"]


def test_equal_task_costs_preserve_legacy_parity(snapshot, tmp_path):
    path = tmp_path / "capabilities.json"
    data = json.loads(path.read_text())
    data["rows"][2]["cost_per_task"] = 4
    path.write_text(json.dumps(data))
    rows = (
        dict(name="Claude Opus 4.6 (High)", slug="claude-opus-4-6-high", cost_per_task=4),
        dict(name="Claude Sonnet 4.6 (High)", slug="claude-sonnet-4-6-high", cost_per_task=4),
    )
    result, assessment = simulate(load_snapshot(path), [session()], task_cost_rows=rows)
    assert result["estimate"]["method"] == "task"
    assert assessment["inputs"]["source_effort"] == "high"
    assert assessment["inputs"]["destination_effort"] == "high"
    assert result["routed"]["baseline_cost_usd"] == assessment["baseline_cost_usd"]
    assert result["routed"]["simulated_cost_usd"] == assessment["estimated_cost_usd"]
    assert assessment["estimated_cost_change"] == 0


def test_unknown_raw_generation_is_not_assessed(snapshot):
    result, assessment = simulate(snapshot, [session("claude-opus-4-6-future")])
    assert result["routed"]["total_tokens"] == 20_000_000
    assert assessment["status"] == "unassessed"
    assert assessment["reason"] == "source_identity_unavailable"


def test_dated_source_generation_is_assessed(snapshot, tmp_path):
    path = tmp_path / "capabilities.json"
    data = json.loads(path.read_text())
    data["rows"][0]["model"] = "Claude Haiku 4.5"
    path.write_text(json.dumps(data))
    request = CapabilityRequest(load_snapshot(path), None, None, 0.6)
    args = dict(source_model="Claude Haiku 4.5", destination_model="Claude Sonnet 4.6")
    dated = simulate_model_routing([session("claude-haiku-4-5-20251001")], capability=request, **args)
    unknown = simulate_model_routing([session("claude-haiku-4-5-future")], capability=request, **args)
    assert dated["assessment"]["status"] == "comparable"
    assert unknown["assessment"]["reason"] == "source_identity_unavailable"


def test_model_fallback_checks_original_model(snapshot):
    row = dict(model="claude-opus-4-6-future", canonical_model="Claude Opus 4.6",
               provider="claude", uncached_input=20_000_000, total_tokens=20_000_000)
    request = CapabilityRequest(snapshot, None, None, 0.6)
    args = dict(source_model="Claude Opus 4.6", destination_model="Claude Sonnet 4.6", models=[row])
    legacy = simulate_model_routing(None, **args)
    result = simulate_model_routing(None, capability=request, **args)
    assessment = result.pop("assessment")
    assert result == legacy
    assert assessment["reason"] == "source_identity_unavailable"


def test_unknown_lineage_does_not_erase_assessed_route(snapshot):
    unknown = session()
    unknown["id"] = ""
    result, assessment = simulate(snapshot, [session(), unknown], role="driver", parents={})
    assert result["status"] == "partial"
    assert assessment["baseline_cost_usd"] == pytest.approx(100)
    assert assessment["coverage"] == {"partial": True, "excluded": True, "routed": True}


def test_unknown_lineage_for_other_model_does_not_reduce_routed_coverage(snapshot):
    unknown = session("claude-sonnet-4-6")
    unknown["id"] = ""
    result, assessment = simulate(snapshot, [session(), unknown], role="driver", parents={})
    assert result["status"] == "partial"
    assert assessment["coverage"] == {"partial": False, "excluded": False, "routed": True}


def test_unpriced_source_reduces_routed_coverage(snapshot):
    result, assessment = simulate(snapshot, [session(), session(cost_available=False)])
    assert result["status"] == "partial"
    assert assessment["coverage"] == {"partial": True, "excluded": True, "routed": True}


def test_missing_lineage_excludes_selected_source(snapshot):
    _, assessment = simulate(snapshot, [session()], role="driver")
    assert assessment["coverage"] == {"partial": True, "excluded": True, "routed": False}


def test_same_model_same_effort_identity(snapshot):
    _, assessment = simulate(snapshot, [session()], destination="Claude Opus 4.6")
    assert assessment["inputs"]["identity"] is True
    assert assessment["estimated_cost_change"] == 0
    assert assessment["credited_savings_usd"] == 0


def test_incompatible_snapshot_and_unpriced_target(snapshot, tmp_path):
    path = tmp_path / "capabilities.json"
    data = json.loads(path.read_text())
    data["versions"]["intelligence"] = "other"
    path.write_text(json.dumps(data))
    _, incompatible = simulate(load_snapshot(path), [session()])
    assert incompatible["reason"] == "version_mismatch"
    _, unpriced = simulate(snapshot, [session(cost_available=False)])
    assert unpriced["status"] == "unassessed"
    assert unpriced["credited_savings_usd"] is None
    assert unpriced["coverage"]["excluded"] is True


def test_zero_weight_loss_still_limits_credit(snapshot, tmp_path):
    path = tmp_path / "capabilities.json"
    data = json.loads(path.read_text())
    data["rows"][2]["frontiercode"] = 28
    data["rows"][2]["terminalbench"] = 60
    path.write_text(json.dumps(data))
    _, assessment = simulate(load_snapshot(path), [session()], weight=0)
    assert assessment["coding_gap"] == 0
    assert assessment["status"] == "trade_off"
    assert assessment["final_credit"] == 0.4
    assert assessment["caveats"]


def test_reversed_claude_alias_is_assessed_against_bundled_snapshot():
    request = CapabilityRequest(load_snapshot(), None, None, 0.6)
    result = simulate_model_routing(
        [session("claude-5-5-sonnet")], capability=request,
        source_model="Claude Sonnet 5.5", destination_model="Claude Opus 5.5",
    )
    assert result["assessment"]["reason"] != "source_identity_unavailable"
    assert result["assessment"]["status"] == "comparable"


def test_empty_route_is_not_blamed_on_unrelated_unpriced_usage(snapshot):
    driver = dict(session(), id="driver")
    unrelated = dict(session("mystery-model"), id="other")
    result, assessment = simulate(snapshot, [driver, unrelated], role="subagent", parents={})
    assert assessment["coverage"] == {"partial": False, "excluded": False, "routed": False}
    assert assessment["reason"] == "no_matching_usage"


def test_empty_route_reports_the_sources_own_exclusion_reason(snapshot):
    source = dict(session(), id="")
    unrelated = dict(session("mystery-model"), id="other")
    result, assessment = simulate(snapshot, [source, unrelated], role="driver", parents={})
    assert result["status"] == "partial"
    assert assessment["coverage"] == {"partial": True, "excluded": True, "routed": False}
    assert assessment["reason"] == "unknown_lineage"


def test_codex_fast_capability_uses_fast_api_baseline(tmp_path):
    path = tmp_path / 'capabilities.json'
    rows = [dict(provider='openai', model=model, effort='high', intelligence=50,
                 frontiercode=40, terminalbench=60, cost_per_task=cost)
            for model, cost in [('gpt-6-luna', 1), ('gpt-6-astra', 2)]]
    path.write_text(json.dumps(dict(date='2026-12-01', source='synthetic',
        versions=dict(intelligence='5.0.2', frontiercode='2.0', terminalbench='4.1'),
        units='percentage_points', rows=rows)))
    path.chmod(0o600)
    capability = CapabilityRequest(load_snapshot(path), 'high', 'high', 0.6)
    event = dict(model='gpt-6-luna', input_tokens=1_000_000, output_tokens=0,
                 metadata={'service_tier': 'priority'})
    row = dict(id='fast', tool='codex', model='gpt-6-luna', uncached_input=1_000_000,
               total_tokens=1_000_000, call_count=1, usage_events=[event])
    result = simulate_model_routing([row], source_model='gpt-6-luna',
                                    destination_model='gpt-6-astra', capability=capability)
    assert result['assessment']['baseline_cost_usd'] == pytest.approx(0.2)
