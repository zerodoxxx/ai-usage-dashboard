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


def test_reconciled_unknown_tier_is_preserved(tmp_path):
    total = {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}
    for source in ("settings", "response"):
        records = [record("session_meta", {"id": "child"}), setting("child", "future-tier" if source == "settings" else "priority"),
            record("turn_context", {"turn_id": "a"})]
        fields = {"service_tier": "future-tier"} if source == "response" else {}
        records.append(usage("one", "a", thread_token_usage=total, **fields))
        event = capture(tmp_path, records)[0]
        assert event.metadata["service_tier"] == "unknown"
        assert "_clear_service_tier" not in event.metadata


def test_unknown_tier_transition_marks_same_turn_unpriced(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "priority"), record("turn_context", {"turn_id": "a"}),
        usage("before", "a"), setting("child", "future-tier"), usage("unknown", "a"),
        usage("explicit", "a", service_tier="default")])
    assert [e.metadata.get("service_tier") for e in events] == ["priority", "unknown", "default"]
    assert "_clear_service_tier" not in events[1].metadata


def test_unknown_then_known_remains_unknown_until_new_turn(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "future-tier"), record("turn_context", {"turn_id": "a"}),
        setting("child", "priority"), usage("ambiguous", "a"),
        record("turn_context", {"turn_id": "b"}), usage("confirmed", "b")])
    assert [e.metadata.get("service_tier") for e in events] == ["unknown", "priority"]


def test_legacy_unknown_tier_transition_and_reconciliation(tmp_path):
    status = record("event_msg", {"type": "token_count", "info": {
        "last_token_usage": {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12},
        "total_token_usage": {"input_tokens": 20, "output_tokens": 4, "total_tokens": 24}}})
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "priority"), record("turn_context", {"turn_id": "a"}),
        setting("child", "future-tier"), status])
    assert events[0].metadata["service_tier"] == "unknown"
    assert "_clear_service_tier" not in events[0].metadata


def test_first_setting_after_context_only_applies_to_subsequent_responses(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        record("turn_context", {"turn_id": "a"}), usage("before", "a"),
        setting("child", "priority"), usage("after", "a")])
    assert [event.metadata.get("service_tier") for event in events] == [None, "priority"]
    assert "_clear_service_tier" not in events[0].metadata


def test_child_settings_after_own_context_resolves_matching_response(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("turn_context", {"turn_id": "parent-turn", "model": "gpt-6.3-astra"}),
        record("response_item", {"type": "message", "role": "assistant"}),
        record("event_msg", {"type": "task_started", "turn_id": "child-turn"}),
        record("turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        setting("child", "priority"),
        usage("own", "child-turn", model="gpt-6.1-terra"),
        usage("different", "other-turn", model="gpt-6.1-terra"),
    ])
    assert [e.metadata.get("service_tier") for e in events] == ["priority", None]
    assert [e.model for e in events] == ["gpt-6.1-terra", "gpt-6.1-terra"]
    assert events[0].metadata["tps_trustworthy"] is False


def test_child_context_before_settings_without_task_started(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("turn_context", {"turn_id": "parent-turn", "model": "gpt-6.3-astra"}),
        record("response_item", {"type": "message", "role": "assistant"}),
        record("turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        setting("child", "priority"),
        usage("foreign", "child-turn", "parent"),
        usage("mismatched", "other-turn"),
        usage("child", "child-turn"),
    ], model=None)
    assert [e.metadata.get("service_tier") for e in events] == [None, None, "priority"]
    assert [e.model for e in events] == ["unknown", "unknown", "gpt-6.1-terra"]
    assert events[2].metadata["tps_trustworthy"] is False


def test_ultrafast_setting_and_explicit_response_tier(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "ultrafast"), record("turn_context", {"turn_id": "a"}),
        usage("ultra", "a"), usage("fast", "a", service_tier="fast"),
        usage("response-ultra", "a", service_tier="ultrafast")])
    assert [e.metadata.get("service_tier") for e in events] == ["ultrafast", "fast", "ultrafast"]


def test_unrecognised_explicit_tier_does_not_fall_back_to_priority(tmp_path, caplog):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "priority"), record("turn_context", {"turn_id": "a"}),
        usage("bad", "a", service_tier="future-private-tier")])
    assert events[0].metadata.get("service_tier") == "unknown"
    assert "future-private-tier" not in caplog.text


def test_unrecognised_setting_marks_usage_unknown(tmp_path, caplog):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "future-private-tier"), record("turn_context", {"turn_id": "a"}),
        usage("one", "a"), usage("explicit", "a", service_tier="ultrafast")])
    assert [e.metadata.get("service_tier") for e in events] == ["unknown", "ultrafast"]
    assert "future-private-tier" not in caplog.text


def test_standard_alias_and_auto_do_not_inherit_explicit_fast(tmp_path):
    events = capture(tmp_path, [record("session_meta", {"id": "child"}),
        setting("child", "priority"), record("turn_context", {"turn_id": "a"}),
        usage("standard", "a", service_tier="standard"),
        usage("auto", "a", service_tier="auto"),
        usage("malformed", "a", service_tier={"not": "a string"})])
    assert [e.metadata.get("service_tier") for e in events] == ["default", None, None]
    assert [e.metadata.get("_clear_service_tier") for e in events] == [None, True, True]


def test_child_late_settings_followed_by_switch_stays_ambiguous(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("event_msg", {"type": "task_started", "turn_id": "child-turn"}),
        record("turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        setting("child", "priority"), usage("first", "child-turn"),
        setting("child", "ultrafast"), usage("second", "child-turn"),
        usage("served", "child-turn", service_tier="ultrafast"),
    ])
    assert [e.metadata.get("service_tier") for e in events] == ["priority", None, "ultrafast"]
    assert events[1].metadata["_clear_service_tier"] is True


def test_child_late_settings_preserve_matching_turn_ttft(tmp_path):
    events = capture(tmp_path, [
        record("session_meta", {"id": "child", "forked_from_id": "parent"}),
        record("turn_context", {"turn_id": "parent", "model": "gpt-6.3-astra"}),
        record("response_item", {"type": "message", "role": "assistant"}),
        record("event_msg", {"type": "task_started", "turn_id": "child-turn"}),
        record("turn_context", {"turn_id": "child-turn", "model": "gpt-6.1-terra"}),
        setting("child", "priority"),
        record("response_item", {"type": "message", "role": "user"}),
        record("response_item", {"type": "message", "role": "assistant"}),
        usage("own", "child-turn", model="gpt-6.1-terra"),
        record("event_msg", {"type": "task_complete", "turn_id": "child-turn", "time_to_first_token_ms": 500}),
    ])
    assert events[0].model == "gpt-6.1-terra"
    assert events[0].metadata["service_tier"] == "priority"
    assert events[0].metadata["ttft_seconds"] == 0.5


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
    assert [event.metadata.get("service_tier") for event in events] == ["default", "unknown"]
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
