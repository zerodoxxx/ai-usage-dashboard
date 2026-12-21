import json

import pytest

from src.parsers.codex import _parse_rollout_file_uncached, _codex_thread_session


def record(kind, payload):
    return {"timestamp": "2026-12-20T12:00:00Z", "type": kind, "payload": payload}


def parse(tmp_path, records):
    path = tmp_path / "rollout-test.jsonl"
    path.write_text("".join(json.dumps(item) + "\n" for item in records))
    parsed, ok = _parse_rollout_file_uncached(path)
    assert ok
    return parsed


def modern(response, inputs, cached=0, **kwargs):
    return record("token_usage_record", {"thread_id": "child", "turn_id": "turn", "response_id": response,
        "model": "gpt-6.1-terra", "usage": {"input_tokens": inputs, "cached_input_tokens": cached,
        "output_tokens": 100, "total_tokens": inputs + 100}, **kwargs})


def test_request_input_size_survives_reconciliation(tmp_path):
    total = {"input_tokens": 600000, "cached_input_tokens": 500000, "output_tokens": 200, "total_tokens": 600200}
    parsed = parse(tmp_path, [record("session_meta", {"id": "child"}),
        modern("one", 272000, 200000), modern("two", 272001, 200000, thread_token_usage=total)])
    events = parsed["usage_events"]
    assert [event["metadata"]["request_input_tokens"] for event in events] == [272000, 272001]
    assert sum(event["input_tokens"] for event in events) == 600000


def test_legacy_only_exact_delta_has_request_size(tmp_path):
    def status(last, total):
        return record("event_msg", {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": total}})
    one = {"input_tokens": 10, "cached_input_tokens": 5, "output_tokens": 2, "total_tokens": 12}
    three = {"input_tokens": 30, "cached_input_tokens": 15, "output_tokens": 6, "total_tokens": 36}
    parsed = parse(tmp_path, [record("session_meta", {"id": "child"}), status(one, one), status(one, three)])
    assert parsed["usage_events"][0]["metadata"]["request_input_tokens"] == 10
    assert "request_input_tokens" not in parsed["usage_events"][1]["metadata"]


def test_session_cost_prices_each_request_not_session_total(tmp_path):
    parsed = parse(tmp_path, [record("session_meta", {"id": "child", "model": "gpt-6.1-terra"}),
        modern("one", 200000, 0), modern("two", 200000, 0)])
    session = _codex_thread_session("child", model="gpt-6.1-terra", parsed=parsed)
    # 400k short input at $1/M plus 200 output at $5/M.
    assert session["cost_cached_usd"] == pytest.approx(0.401)
    parsed_long = parse(tmp_path, [record("session_meta", {"id": "child", "model": "gpt-6.1-terra"}),
        modern("long", 272001, 0)])
    session_long = _codex_thread_session("child", model="gpt-6.1-terra", parsed=parsed_long)
    assert session_long["cost_cached_usd"] == pytest.approx(0.544002 + 0.00075)


def test_state_summary_does_not_claim_request_size():
    session = _codex_thread_session("child", model="gpt-6.1-terra", tokens_used=1000)
    assert "request_input_tokens" not in session["usage_events"][0].get("metadata", {})


def test_zero_input_and_legacy_without_cumulative_usage(tmp_path):
    parsed = parse(tmp_path, [record("session_meta", {"id": "child"}), modern("zero", 0)])
    assert parsed["usage_events"][0]["metadata"]["request_input_tokens"] == 0
    last = {"input_tokens": 300000, "output_tokens": 100, "total_tokens": 300100}
    legacy = parse(tmp_path, [record("session_meta", {"id": "child", "model": "gpt-6.1-terra"}),
        record("event_msg", {"type": "token_count", "info": {"last_token_usage": last}})])
    assert legacy["usage_events"][0]["metadata"]["request_input_tokens"] == 300000
    session = _codex_thread_session("child", model="gpt-6.1-terra", parsed=legacy)
    assert session["cost_cached_usd"] == pytest.approx(0.60075)
    zero = parse(tmp_path, [record("session_meta", {"id": "child"}),
        record("event_msg", {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 0, "output_tokens": 2, "total_tokens": 2}}})])
    assert zero["usage_events"][0]["metadata"]["request_input_tokens"] == 0


def test_fork_legacy_usage_tier_follows_child_boundary(tmp_path):
    last = {"input_tokens": 300000, "output_tokens": 100, "total_tokens": 300100}
    def status():
        return record("event_msg", {"type": "token_count", "info": {"last_token_usage": last}})
    parsed = parse(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("turn_context", {"turn_id": "parent-turn", "model": "gpt-6.3-astra"}),
        status(),
        record("event_msg", {"type": "thread_settings_applied", "thread_id": "child",
                             "thread_settings": {"model": "gpt-6.1-terra", "service_tier": "priority"}}),
        record("turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        status(),
    ])
    before, after = parsed["usage_events"]
    assert before["metadata"].get("service_tier") is None
    assert after["metadata"]["service_tier"] == "priority"
    assert after["metadata"]["request_input_tokens"] == 300000


def test_fork_legacy_cumulative_child_uses_tier_only_for_matching_delta(tmp_path):
    last = {"input_tokens": 300000, "output_tokens": 100, "total_tokens": 300100}
    twice = {"input_tokens": 600000, "output_tokens": 200, "total_tokens": 600200}
    parsed = parse(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("event_msg", {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": last}}),
        record("event_msg", {"type": "thread_settings_applied", "thread_id": "child",
                             "thread_settings": {"model": "gpt-6.1-terra", "service_tier": "priority"}}),
        record("turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        record("event_msg", {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": twice}}),
    ])
    before, after = parsed["usage_events"]
    assert before["metadata"].get("service_tier") is None
    assert after["metadata"]["service_tier"] == "priority"
    assert after["metadata"]["request_input_tokens"] == 300000


def test_session_cost_sums_mixed_model_and_service_tier(tmp_path):
    fast = modern("fast", 300000, 250000, service_tier="priority")
    normal = modern("normal", 100000, 0, service_tier="default")
    parsed = parse(tmp_path, [record("session_meta", {"id": "child", "model": "gpt-6.1-terra"}), fast, normal])
    session = _codex_thread_session("child", model="gpt-6.1-terra", parsed=parsed)
    # Long Fast input $0.25 and output $0.0015, plus Standard $0.1005.
    assert session["cost_cached_usd"] == pytest.approx(0.352)


def test_session_with_unpriced_tier_retains_only_known_subtotal(tmp_path):
    normal = modern("normal", 100000, 0, service_tier="default")
    unpriced = modern("future", 300000, 0, service_tier="future_speed")
    parsed = parse(tmp_path, [record("session_meta", {"id": "child", "model": "gpt-6.1-terra"}), normal, unpriced])
    session = _codex_thread_session("child", model="gpt-6.1-terra", parsed=parsed)
    assert session["cost_cached_usd"] == pytest.approx(0.1005)
