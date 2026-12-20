import json

from src.parsers.codex import _capture_codex_session_for_capture


def record(kind, payload):
    return {"timestamp": "2026-12-20T12:00:00Z", "type": kind, "payload": payload}


def setting(thread, tier):
    return record("event_msg", {"type": "thread_settings_applied", "thread_id": thread,
                                 "thread_settings": {"service_tier": tier}})


def usage(response, turn, thread="child", **extra):
    return record("token_usage_record", {"thread_id": thread, "turn_id": turn,
        "response_id": response, "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}, **extra})


def capture(tmp_path, lines, *, model="gpt-6.3-astra"):
    path = tmp_path / "rollout-test.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    session, status = _capture_codex_session_for_capture(path, "child", model=model, codex_dir=tmp_path)
    assert status == "ok"
    return session.events


def test_tiers_follow_thread_settings_and_explicit_response(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        usage("unknown", "a"), setting("parent", "priority"),
        record("session_meta", {"id": "parent"}), usage("foreign", "b", "parent"),
        setting("child", "priority"), record("turn_context", {"turn_id": "c"}), usage("fast", "c"),
        setting("child", "default"), record("turn_context", {"turn_id": "d"}), usage("normal", "d"),
        usage("explicit", "d", service_tier="fast"),
    ])
    assert [event.metadata.get("service_tier") for event in events] == [None, None, "priority", "default", "fast"]


def test_legacy_status_only_uses_tier_for_matching_increment(tmp_path):
    def status(last, total):
        return record("event_msg", {"type": "token_count", "info": {"last_token_usage": last, "total_token_usage": total}})
    u = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    two = {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}
    events = capture(tmp_path, [record("session_meta", {"id": "child"}), setting("child", "priority"), status(u, u),
                                setting("child", "default"), status(u, two)])
    assert [event.metadata.get("service_tier") for event in events] == ["priority", "default"]


def test_reconciled_usage_does_not_claim_tier(tmp_path):
    total = {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}
    events = capture(tmp_path, [record("session_meta", {"id": "child"}), setting("child", "priority"),
                                usage("one", "a", thread_token_usage=total)])
    assert events[0].metadata.get("service_tier") is None
    assert events[0].metadata["_clear_service_tier"] is True


def test_first_setting_after_context_only_applies_to_subsequent_responses(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a"}), usage("before", "a"),
        setting("child", "priority"), usage("after", "a")])
    assert [event.metadata.get("service_tier") for event in events] == [None, "priority"]
    assert "_clear_service_tier" not in events[0].metadata


def test_conflicting_settings_remain_ambiguous_until_next_turn(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "default"), record("turn_context", {"turn_id": "a"}),
        usage("before", "a"), setting("child", "priority"), usage("after", "a"),
        setting("child", None), setting("child", "priority"), usage("still-ambiguous", "a"),
        usage("explicit", "a", service_tier="fast"),
        record("turn_context", {"turn_id": "b"}), usage("next", "b")])
    assert [e.metadata.get("service_tier") for e in events] == ["default", None, None, "fast", "priority"]
    assert [e.metadata.get("_clear_service_tier") for e in events] == [None, True, True, None, None]


def test_legacy_late_setting_and_conflicting_switch(tmp_path):
    def status(total):
        return record("event_msg", {"type": "token_count", "info": {
            "last_token_usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
            "total_token_usage": {"input_tokens": total * 10, "output_tokens": total * 2, "total_tokens": total * 12}}})
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a"}), setting("child", "priority"), status(1),
        setting("child", "default"), status(2)])
    assert [e.metadata.get("service_tier") for e in events] == ["priority", None]
    assert events[1].metadata["_clear_service_tier"] is True


def test_mixed_stream_prefers_response_and_ambiguous_late_turn_is_unknown(tmp_path):
    u = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}
    two = {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "priority"), record("turn_context", {"turn_id": "a"}), usage("first", "a"),
        setting("child", "default"), record("turn_context", {"turn_id": "b"}),
        usage("late", "a"), record("event_msg", {"type": "token_count", "info": {
            "last_token_usage": u, "total_token_usage": two}})])
    assert [event.metadata.get("service_tier") for event in events] == ["priority", None]


def test_fork_without_event_thread_identity_stays_unknown(tmp_path):
    event = usage("x", "a")
    del event["payload"]["thread_id"]
    events = capture(tmp_path, [record("session_meta", {"id": "child", "forked_from_id": "parent"}),
                                setting("child", "priority"), event])
    assert events[0].metadata.get("service_tier") is None


def test_fast_events_keep_model_from_their_matching_turn(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "priority"), record("turn_context", {"turn_id": "a", "model": "gpt-6.1-terra"}),
        usage("terra", "a"), setting("child", "default"),
        record("turn_context", {"turn_id": "b", "model": "gpt-6.3-astra"}), usage("astra", "b")])
    assert events[0].metadata["service_tier"] == "priority"
    assert events[0].model == "gpt-6.1-terra"
    assert events[1].model == "gpt-6.3-astra"


def test_switch_within_turn_stays_unknown_until_new_context(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "default"), record("turn_context", {"turn_id": "a", "model": "gpt-6.1-terra"}),
        usage("before", "a"), setting("child", "priority"), usage("ambiguous", "a"),
        usage("explicit", "a", service_tier="fast"),
        record("turn_context", {"turn_id": "b", "model": "gpt-6.1-terra"}), usage("after", "b")])
    assert [event.metadata.get("service_tier") for event in events] == ["default", None, "fast", "priority"]


def test_fast_event_prefers_response_model_over_turn_context(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}), setting("child", "priority"),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}),
        usage("terra", "a", model="gpt-6.1-terra")])
    assert events[0].model == "gpt-6.1-terra"


def test_standard_and_unknown_child_records_keep_their_model(tmp_path):
    standard = usage("standard-child", "a", session_id="parent", model="gpt-6.1-terra")
    unknown = usage("unknown-child", "b", session_id="parent", model="gpt-6.1-terra")
    events = capture(tmp_path, [record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        setting("child", "default"), record("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}),
        standard, setting("child", "invalid"), record("turn_context", {"turn_id": "b", "model": "gpt-6.3-astra"}),
        unknown, record("turn_context", {"turn_id": "c", "model": "gpt-6.3-astra"})])
    assert [event.metadata.get("service_tier") for event in events] == ["default", None]
    assert [event.model for event in events] == ["gpt-6.1-terra", "gpt-6.1-terra"]


def test_unknown_child_record_uses_matching_turn_model_when_response_omits_it(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.1-terra"}), usage("one", "a", session_id="parent"),
        record("turn_context", {"turn_id": "b", "model": "gpt-6.3-astra"})])
    assert events[0].model == "gpt-6.1-terra"


def test_reconciled_totals_preserve_scoped_response_model(tmp_path):
    total = {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}
    events = capture(tmp_path, [record("session_meta", {"id": "child"}), setting("child", "priority"),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.1-terra"}),
        usage("one", "a", model="gpt-6.1-terra", thread_token_usage=total),
        record("turn_context", {"turn_id": "b", "model": "gpt-6.3-astra"})])
    assert events[0].metadata.get("service_tier") is None
    assert events[0].model == "gpt-6.1-terra"


def test_inherited_parent_output_does_not_contaminate_child_timing(tmp_path):
    def at(seconds, kind, payload):
        return {"timestamp": f"2026-12-20T12:00:{seconds:02d}Z", "type": kind, "payload": payload}
    events = capture(tmp_path, [
        at(0, "session_meta", {"id": "child", "forked_from_id": "parent", "agent_path": "/root/child"}),
        at(1, "turn_context", {"turn_id": "parent-turn", "model": "gpt-6.3-astra"}),
        at(2, "response_item", {"type": "message", "role": "user"}),
        at(3, "response_item", {"type": "message", "role": "assistant"}),
        at(4, "event_msg", {"type": "thread_settings_applied", "thread_id": "child", "thread_settings": {}}),
        at(4, "event_msg", {"type": "task_started", "turn_id": "child-turn"}),
        at(5, "turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        at(6, "inter_agent_communication_metadata", {"trigger_turn": True}),
        at(6, "response_item", {"type": "agent_message", "author": "/root", "recipient": "/root/child"}),
        at(7, "response_item", {"type": "message", "role": "assistant"}),
        at(8, "token_usage_record", {"thread_id": "child", "session_id": "parent",
           "turn_id": "child-turn", "response_id": "r", "model": "gpt-6.1-terra",
           "usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}),
    ])
    assert events[0].model == "gpt-6.1-terra"
    assert events[0].metadata["tps_duration_seconds"] == 2
    assert events[0].metadata["tps_trustworthy"] is True


def test_model_does_not_follow_unrelated_output(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}),
        record("response_item", {"type": "message", "role": "assistant"}),
        record("turn_context", {"turn_id": "b", "model": "gpt-6.1-terra"}),
        usage("one", "b", model="gpt-6.1-terra")])
    assert events[0].model == "gpt-6.1-terra"


def test_unscoped_nonfork_response_uses_its_model_without_tier(tmp_path):
    event = usage("unscoped", "a", model="gpt-6.1-terra")
    del event["payload"]["thread_id"]
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}), event])
    assert events[0].model == "gpt-6.1-terra"


def test_delayed_usage_uses_its_own_turn_model(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.1-terra"}),
        record("turn_context", {"turn_id": "b", "model": "gpt-6.3-astra"}),
        usage("delayed", "a")])
    assert events[0].model == "gpt-6.1-terra"


def test_explicit_record_model_without_session_meta(tmp_path):
    events = capture(tmp_path, [
        record("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}),
        usage("one", "a", model="gpt-6.1-terra"),
    ], model=None)
    assert events[0].model == "gpt-6.1-terra"


def test_unmatched_turn_uses_only_thread_fallback(tmp_path):
    lines = [
        record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.3-astra"}),
        usage("one", "missing"),
    ]
    assert capture(tmp_path, lines, model=None)[0].model == "unknown"
    assert capture(tmp_path, lines, model="gpt-6.1-terra")[0].model == "gpt-6.1-terra"


def test_legacy_model_switch_without_turn_ids(tmp_path):
    status = record("event_msg", {"type": "token_count", "info": {
        "last_token_usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12}}})
    events = capture(tmp_path, [
        record("turn_context", {"model": "gpt-6.1-terra"}), status,
        record("turn_context", {"model": "gpt-6.3-astra"}), status,
    ])
    assert [e.model for e in events] == ["gpt-6.1-terra", "gpt-6.3-astra"]


def test_child_does_not_inherit_replayed_context_or_metadata(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent", "model": "gpt-6.1-terra"}),
        record("session_meta", {"id": "parent", "model": "gpt-6.3-astra"}),
        record("turn_context", {"turn_id": "replay", "model": "gpt-6.3-astra"}),
        setting("child", "default"), usage("one", "child-turn"),
    ], model=None)
    assert events[0].model == "gpt-6.1-terra"


def test_inherited_pending_input_and_non_triggering_messages_do_not_start_child_timer(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent", "agent_path": "/root/child"}),
        record("response_item", {"type": "message", "role": "assistant"}),
        {"timestamp": "2026-12-20T12:00:01Z", "type": "response_item", "payload": {"type": "function_call_output"}},
        setting("child", "default"),
        record("event_msg", {"type": "task_started", "turn_id": "a"}),
        record("turn_context", {"turn_id": "a", "model": "gpt-6.1-terra"}),
        record("inter_agent_communication_metadata", {"trigger_turn": True}),
        record("response_item", {"type": "agent_message", "author": "/root/child", "recipient": "/root"}),
        record("inter_agent_communication_metadata", {"trigger_turn": False}),
        record("response_item", {"type": "agent_message", "author": "/root", "recipient": "/root/child"}),
        record("response_item", {"type": "message", "role": "assistant"}), usage("one", "a"),
    ])
    assert events[0].metadata["tps_duration_seconds"] is None
    assert events[0].metadata["tps_trustworthy"] is False
