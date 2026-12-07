"""Tests for the data-only session entry codec and CompactUsageEvents state export."""

from __future__ import annotations

import ast
import json
import math
import random
from array import array
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

import pytest

import src.parsers.aggregator as aggregator
from src.parsers.compact_events import CompactUsageEvents
from src.parsers.contracts import CostEstimate, TokenUsage, UsageEvent, UsageSession
from src.parsers.entry_codec import CodecError, UnsupportedValue, decode_entry, encode_entry
from tests_support import legacy_file_source_registry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _realistic_session(*, reported: bool = False) -> UsageSession:
    t0 = datetime(2026, 9, 16, 1, 0, tzinfo=timezone.utc)
    t_offset = datetime(2026, 9, 16, 14, 30, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    events = [
        UsageEvent(
            event_id="ev-1",
            timestamp=t0,
            model="deepseek-v4-flash",
            usage=TokenUsage(input_tokens=1_000, cached_input_tokens=300, output_tokens=400),
            metadata={
                "tps_trustworthy": True,
                "tps_duration_seconds": 4.0,
                "tps_output_tokens": 400,
                "ttft_seconds": 0.5,
                "ttft_kind": "recorded",
            },
        ),
        UsageEvent(
            event_id="ev-2",
            timestamp=t_offset,
            model="gpt-5.6-sol",
            usage=TokenUsage(input_tokens=2_000, cached_input_tokens=500, output_tokens=300),
            cost=CostEstimate(cached_usd=0.25, reported_usd=0.25, source="reported") if reported else None,
            metadata={"call_count": 2, "ttft_seconds": 1.25, "ttft_kind": "turn"},
        ),
        UsageEvent(
            event_id="ev-3",
            timestamp=None,
            model="deepseek-v4-flash",
            usage=TokenUsage(input_tokens=500, cached_input_tokens=100, output_tokens=100),
        ),
    ]
    return UsageSession(
        id="codec-session-1",
        tool="codex",
        provider="codex",
        model="mixed",
        title="Codec Roundtrip",
        created_at=t0,
        start_time=t0,
        end_time=t_offset,
        activity_at=t_offset,
        usage=TokenUsage(input_tokens=3_500, cached_input_tokens=900, output_tokens=800),
        events=events,
        call_count=4,
    )


def _assert_values_equal(actual, expected) -> None:
    if isinstance(expected, float) and math.isnan(expected):
        assert isinstance(actual, float) and math.isnan(actual)
        return
    if type(expected) is dict:
        assert type(actual) is dict
        assert set(actual.keys()) == set(expected.keys())
        for k in expected:
            _assert_values_equal(actual[k], expected[k])
        return
    if type(expected) is list:
        assert type(actual) is list
        assert len(actual) == len(expected)
        for a, e in zip(actual, expected):
            _assert_values_equal(a, e)
        return
    if type(expected) is tuple:
        assert type(actual) is tuple
        assert len(actual) == len(expected)
        for a, e in zip(actual, expected):
            _assert_values_equal(a, e)
        return
    if type(expected) is datetime:
        assert type(actual) is datetime
        assert (actual.tzinfo is None) == (expected.tzinfo is None)
        assert actual == expected
        if expected.tzinfo is not None:
            assert actual.utcoffset() == expected.utcoffset()
        return
    if type(expected) is CompactUsageEvents:
        assert type(actual) is CompactUsageEvents
        assert len(actual) == len(expected)
        for a_ev, e_ev in zip(actual, expected):
            e_clean = {k: v for k, v in e_ev.items() if k != "_priced_cost"}
            assert "_priced_cost" not in a_ev
            _assert_values_equal(a_ev, e_clean)
        return
    assert type(actual) is type(expected)
    assert actual == expected


def test_legacy_file_source_registry_session_round_trip(tmp_path: Path) -> None:
    codex_dir = tmp_path / "codex"
    sessions_dir = codex_dir / "sessions"
    sessions_dir.mkdir(parents=True)
    rollout = sessions_dir / "rollout-fixture.jsonl"
    rollout.write_text(
        "\n".join([
            json.dumps({"timestamp": "2026-09-16T01:00:00+00:00", "type": "session_meta", "payload": {"id": "fx-1", "model": "gpt-6-luna"}}),
            json.dumps({
                "timestamp": "2026-09-16T01:00:05+00:00",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "last_token_usage": {"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 300, "total_tokens": 1500},
                        "total_token_usage": {"input_tokens": 1200, "cached_input_tokens": 200, "output_tokens": 300, "total_tokens": 1500},
                    },
                },
            }),
        ]) + "\n",
        encoding="utf-8",
    )
    registry = legacy_file_source_registry()
    codex_source = registry.lookup("codex")
    assert codex_source is not None
    extracted = list(codex_source.extract_sessions(codex_dir))
    assert len(extracted) == 1

    serialized = aggregator._serialize_extracted_session(extracted[0])
    used_models = frozenset(aggregator._session_used_models(extracted[0]))
    text, blob = encode_entry(serialized, used_models, str(extracted[0].activity_at or extracted[0].id))
    decoded, dec_models, _ = decode_entry(text, blob)
    assert dec_models == used_models
    _assert_values_equal(decoded, serialized)
    assert aggregator._build_usage_data([decoded], "all") == aggregator._build_usage_data([serialized], "all")


def test_plain_dict_usage_events_round_trip(monkeypatch) -> None:
    def refuse_pack(*_args, **_kwargs):
        raise ValueError("keep plain list")

    monkeypatch.setattr(CompactUsageEvents, "pack", refuse_pack)
    serialized = aggregator._serialize_extracted_session(_realistic_session())
    assert isinstance(serialized["usage_events"], list)

    # Memoized plain dicts hold a PricingCatalog reference and must raise UnsupportedValue.
    with pytest.raises(UnsupportedValue):
        encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "sk")

    # Plain event dicts without PricingCatalog memo round-trip with an empty blob.
    for row in serialized["usage_events"]:
        row.pop("_priced_cost", None)
    text, blob = encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "sk")
    assert blob == b""
    decoded, _, _ = decode_entry(text, blob)
    _assert_values_equal(decoded, serialized)
    assert aggregator._build_usage_data([decoded], "all") == aggregator._build_usage_data([serialized], "all")


@pytest.mark.parametrize("reported", [False, True])
def test_realistic_session_round_trip_and_downstream_equality(reported: bool) -> None:
    session = _realistic_session(reported=reported)
    serialized = aggregator._serialize_extracted_session(session)
    assert isinstance(serialized["usage_events"], CompactUsageEvents)

    # Include edge-case allowed types alongside the serialized session.
    serialized["edge_cases"] = {
        "aware_utc": datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc),
        "aware_offset": datetime(2026, 9, 16, 12, 0, tzinfo=timezone(timedelta(hours=-4))),
        "naive_dt": datetime(2026, 9, 16, 12, 0, 0),
        "plain_date": date(2026, 9, 16),
        "nan_val": float("nan"),
        "inf_val": float("inf"),
        "ninf_val": float("-inf"),
        "tuple_val": (1, "two", (3.5, None, True, False)),
        "__type__": "user-literal-sentinel-key",
        "nested_sentinel": {"__type__": "not-a-tag", "other": [1, 2]},
    }
    used_models = frozenset({("codex", "deepseek-v4-flash"), ("codex", "gpt-5.6-sol"), (None, "unknown")})
    sort_key = serialized["activity_at"]

    text, blob = encode_entry(serialized, used_models, sort_key)
    assert isinstance(text, str)
    assert isinstance(blob, bytes)
    assert len(blob) > 0

    decoded_serialized, decoded_models, decoded_sort_key = decode_entry(text, blob)
    assert decoded_models == used_models
    assert isinstance(decoded_models, frozenset)
    assert decoded_sort_key == sort_key
    _assert_values_equal(decoded_serialized, serialized)

    # Strip the synthetic edge_cases key before passing into aggregator downstream functions.
    orig_clean = {k: v for k, v in serialized.items() if k != "edge_cases"}
    dec_clean = {k: v for k, v in decoded_serialized.items() if k != "edge_cases"}

    for tool in ("codex", "all"):
        assert aggregator._build_usage_data([dec_clean], tool) == aggregator._build_usage_data([orig_clean], tool)

    start = datetime(2026, 9, 16, 0, 0, tzinfo=timezone.utc)
    end = datetime(2026, 9, 16, 23, 59, tzinfo=timezone.utc)
    sliced_orig = aggregator._slice_session(orig_clean, start, end, True)
    sliced_dec = aggregator._slice_session(dec_clean, start, end, True)
    assert aggregator._strip_usage_events(sliced_dec or {}) == aggregator._strip_usage_events(sliced_orig or {})


def test_compact_events_selection_view_round_trip() -> None:
    session = _realistic_session(reported=False)
    serialized = aggregator._serialize_extracted_session(session)
    events: CompactUsageEvents = serialized["usage_events"]
    view = events.select([2, 0], placed={2: "2026-09-16T20:00:00+00:00"})
    serialized["usage_events"] = view

    text, blob = encode_entry(serialized, frozenset({("codex", "deepseek-v4-flash")}), "2026-09-16")
    decoded, _, _ = decode_entry(text, blob)
    decoded_view = decoded["usage_events"]
    assert isinstance(decoded_view, CompactUsageEvents)
    assert len(decoded_view) == 2
    assert decoded_view[0].get("timestamp") == "2026-09-16T20:00:00+00:00"
    assert decoded_view[1].get("timestamp") == events[0].get("timestamp")


def test_decoded_compact_events_rebind_lazily_without_memo(monkeypatch) -> None:
    session = _realistic_session(reported=False)
    serialized = aggregator._serialize_extracted_session(session)
    text, blob = encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "s")
    decoded, _, _ = decode_entry(text, blob)

    decoded_events: CompactUsageEvents = decoded["usage_events"]
    assert decoded_events._pricing_catalog is None
    assert decoded_events._pricing_version is None
    assert all("_priced_cost" not in ev for ev in decoded_events)

    # Mutate PRICING_CATALOG after decoding and verify decoded events pick up new rates.
    monkeypatch.setattr(aggregator.PRICING_CATALOG, "_entries", aggregator.PRICING_CATALOG._entries)
    provider = aggregator._model_provider("gpt-5.6-sol", "codex")
    aggregator.PRICING_CATALOG.register(
        provider, "gpt-5.6-sol", {"uncached_input": 120.0, "cached_input": 12.0, "output": 600.0},
    )

    ev_orig = next(e for e in serialized["usage_events"] if e.get("model") == "gpt-5.6-sol")
    ev_dec = next(e for e in decoded_events if e.get("model") == "gpt-5.6-sol")
    assert aggregator._event_cost(decoded, ev_dec, 1500, 500, 300) == aggregator._event_cost(
        serialized, ev_orig, 1500, 500, 300,
    )


def test_encode_is_deterministic_across_frozenset_order() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session())
    models_a = frozenset([("codex", "gpt-5.6-sol"), ("codex", "deepseek-v4-flash"), (None, "x")])
    models_b = frozenset([(None, "x"), ("codex", "deepseek-v4-flash"), ("codex", "gpt-5.6-sol")])
    out_a = encode_entry(serialized, models_a, "sort-1")
    out_b = encode_entry(serialized, models_b, "sort-1")
    assert out_a == out_b


@pytest.mark.parametrize("bad_value", [
    object(),
    Decimal("1.23"),
    {1, 2, 3},
    b"raw-bytes",
    {1: "non-str-key"},
])
def test_encode_rejects_unsupported_value(bad_value) -> None:
    with pytest.raises(UnsupportedValue):
        encode_entry({"bad": bad_value}, frozenset(), "k")


def test_decode_rejects_malformed_inputs() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session())
    text, blob = encode_entry(serialized, frozenset(), "k")

    # Truncated JSON
    with pytest.raises(CodecError):
        decode_entry(text[:10], blob)

    # Garbage JSON
    with pytest.raises(CodecError):
        decode_entry("not-json{{{", blob)

    # Truncated BLOB
    with pytest.raises(CodecError):
        decode_entry(text, blob[:-4])

    # Trailing garbage in BLOB
    with pytest.raises(CodecError):
        decode_entry(text, blob + b"\x00\x01\x02\x03")

    # Unknown __type__ tag
    payload = json.loads(text)
    payload["serialized"]["x"] = {"__type__": "pickle_bomb", "v": "123"}
    with pytest.raises(CodecError):
        decode_entry(json.dumps(payload), blob)

    # Naive/aware mismatch in datetime tag
    payload = json.loads(text)
    payload["serialized"]["x"] = {"__type__": "datetime", "naive": True, "v": "2026-09-16T00:00:00+00:00"}
    with pytest.raises(CodecError):
        decode_entry(json.dumps(payload), blob)

    payload = json.loads(text)
    payload["serialized"]["x"] = {"__type__": "datetime", "naive": False, "v": "2026-09-16T00:00:00"}
    with pytest.raises(CodecError):
        decode_entry(json.dumps(payload), blob)

    # Wrong top-level version
    for bad_version in (999, True, 1.0, "1"):
        payload = json.loads(text)
        payload["v"] = bad_version
        with pytest.raises(CodecError):
            decode_entry(json.dumps(payload), blob)


def _nest_list(depth: int):
    val = []
    for _ in range(depth):
        val = [val]
    return val


def test_deep_nesting_rejected_both_directions() -> None:
    nested_ok = _nest_list(20)
    text, blob = encode_entry({"a": nested_ok}, frozenset(), "k")
    decoded, _, _ = decode_entry(text, blob)
    assert decoded["a"] == nested_ok

    for bad_depth in (100, 1000):
        with pytest.raises(UnsupportedValue):
            encode_entry({"a": _nest_list(bad_depth)}, frozenset(), "k")

        deep_json = '{"v":1,"serialized":{"a":' + "[" * bad_depth + "]" * bad_depth + '},"used_models":[],"sort_key":null}'
        with pytest.raises(CodecError):
            decode_entry(deep_json, b"")

    circular: list = []
    circular.append(circular)
    with pytest.raises(UnsupportedValue):
        encode_entry({"circ": circular}, frozenset(), "k")


def test_encode_huge_int_raises_unsupported_value() -> None:
    text, blob = encode_entry({"big": 2**70, "neg": -(2**63)}, frozenset(), "k")
    decoded, _, _ = decode_entry(text, blob)
    assert decoded == {"big": 2**70, "neg": -(2**63)}

    with pytest.raises(UnsupportedValue):
        encode_entry({"huge": 10**5000}, frozenset(), "k")


def test_dict_key_insertion_order_preserved() -> None:
    original = {
        "b": 1,
        "a": {"z": 10, "m": 20, "a": 30},
        "c": {"y": 1, "__type__": "literal", "x": 2},
    }
    text, blob = encode_entry(original, frozenset(), "k")
    decoded, _, _ = decode_entry(text, blob)
    assert list(decoded.keys()) == ["b", "a", "c"]
    assert list(decoded["a"].keys()) == ["z", "m", "a"]
    assert list(decoded["c"].keys()) == ["y", "__type__", "x"]


def test_realistic_session_json_dumps_key_order_parity() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session(reported=True))
    text, blob = encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "sk")
    decoded, _, _ = decode_entry(text, blob)

    def _to_json_ready(entry: dict) -> dict:
        return {
            k: (
                [{ek: ev for ek, ev in row.items() if ek != "_priced_cost"} for row in v]
                if k == "usage_events"
                else v
            )
            for k, v in entry.items()
        }

    assert json.dumps(_to_json_ready(decoded), default=str) == json.dumps(
        _to_json_ready(serialized), default=str
    )
    assert json.dumps(aggregator._strip_usage_events(decoded), default=str) == json.dumps(
        aggregator._strip_usage_events(serialized), default=str
    )


def test_memoryview_blob_variants() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session(reported=True))
    text, blob = encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "sk")
    assert len(blob) % 8 == 0

    for mv in (
        bytearray(blob),
        memoryview(array("q", memoryview(blob).cast("q"))),
        memoryview(bytearray(blob)).cast("Q"),
    ):
        decoded, _, _ = decode_entry(text, mv)
        _assert_values_equal(decoded, serialized)

    with pytest.raises(CodecError):
        decode_entry(text, memoryview(blob + blob)[::2])

    with pytest.raises(CodecError):
        decode_entry(text, memoryview(blob).cast("B", (len(blob) // 8, 8)))

    released = memoryview(bytearray(blob))
    released.release()
    with pytest.raises(CodecError):
        decode_entry(text, released)


def test_decode_rejects_malformed_compact_events_state() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session(reported=True))
    events: CompactUsageEvents = serialized["usage_events"]
    serialized["usage_events"] = events.select([2, 0], placed={2: "2026-09-16T20:00:00+00:00"})
    text, blob = encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "sk")

    # Mutate selection indices in BLOB (selection is the 3rd array descriptor)
    base_payload = json.loads(text)
    sel_desc = base_payload["serialized"]["usage_events"]["selection"]
    assert sel_desc is not None

    for bad_sel in ([99, 0], [-1, 0]):
        mut_blob = bytearray(blob)
        bad_bytes = array("q", bad_sel).tobytes()
        mut_blob[sel_desc["offset"]:sel_desc["offset"] + len(bad_bytes)] = bad_bytes
        with pytest.raises(CodecError):
            decode_entry(text, bytes(mut_blob))

    # Mismatched selection descriptor length
    p = json.loads(text)
    p["serialized"]["usage_events"]["count"] = 1
    with pytest.raises(CodecError):
        decode_entry(json.dumps(p), blob)

    # Mismatched ints/floats/timestamps/models lengths
    p = json.loads(text)
    p["serialized"]["usage_events"]["timestamps"].append(None)
    with pytest.raises(CodecError):
        decode_entry(json.dumps(p), blob)

    p = json.loads(text)
    p["serialized"]["usage_events"]["n_events"] = 1
    p["serialized"]["usage_events"]["timestamps"] = p["serialized"]["usage_events"]["timestamps"][:1]
    p["serialized"]["usage_events"]["models"] = p["serialized"]["usage_events"]["models"][:1]
    with pytest.raises(CodecError):
        decode_entry(json.dumps(p), blob)

    # Bad reported shapes via decode_entry
    for bad_reported in (
        [[1, {"__type__": "tuple", "v": [0.25]}]],
        [[1, {"__type__": "tuple", "v": ["x", "y", "z"]}]],
        [[1, {"__type__": "tuple", "v": [None, 0.0, 0.0]}]],
        [[1, {"__type__": "tuple", "v": [True, 0.0, 0.0]}]],
        [[-1, {"__type__": "tuple", "v": [0.25, 0.0, 0.0]}]],
        [[999, {"__type__": "tuple", "v": [0.25, 0.0, 0.0]}]],
    ):
        p = json.loads(text)
        p["serialized"]["usage_events"]["reported"] = bad_reported
        with pytest.raises(CodecError):
            decode_entry(json.dumps(p), blob)

    # Bad placed shapes via decode_entry
    for bad_placed in (
        [[0, 123]],
        [[-1, "2026-09-16T20:00:00+00:00"]],
        [[999, "2026-09-16T20:00:00+00:00"]],
    ):
        p = json.loads(text)
        p["serialized"]["usage_events"]["placed"] = bad_placed
        with pytest.raises(CodecError):
            decode_entry(json.dumps(p), blob)

    # Direct from_state checks do not leak OverflowError
    state = events.to_state()
    for bad_sel in ([2**40], [-1], ["x"], [True]):
        with pytest.raises((ValueError, TypeError)):
            CompactUsageEvents.from_state({**state, "count": 1, "selection": bad_sel})
    with pytest.raises(ValueError):
        CompactUsageEvents.from_state({**state, "reported": {0: ("x", "y", "z")}})


def test_compact_events_empty_placed_dict_round_trips_as_empty_dict() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session(reported=False))
    events: CompactUsageEvents = serialized["usage_events"]
    state_with_empty_placed = {**events.to_state(), "placed": {}}
    rebuilt = CompactUsageEvents.from_state(state_with_empty_placed)
    assert rebuilt.to_state()["placed"] == {}

    serialized["usage_events"] = rebuilt
    text, blob = encode_entry(serialized, frozenset(), "k")
    decoded, _, _ = decode_entry(text, blob)
    assert decoded["usage_events"].to_state()["placed"] == {}

    state_with_none_placed = {**events.to_state(), "placed": None}
    rebuilt_none = CompactUsageEvents.from_state(state_with_none_placed)
    assert rebuilt_none.to_state()["placed"] is None


def test_decode_rejects_nonstandard_json_literals_and_duplicate_keys() -> None:
    base_text, _ = encode_entry({"x": 1.5, "n": float("nan"), "i": float("inf")}, frozenset(), "k")
    decoded, _, _ = decode_entry(base_text, b"")
    assert math.isnan(decoded["n"])
    assert decoded["i"] == float("inf")

    for lit in ("NaN", "Infinity", "-Infinity"):
        with pytest.raises(CodecError):
            decode_entry(base_text.replace("1.5", lit, 1), b"")

    dup_env = base_text.replace('"v":1,', '"v":1,"v":1,', 1)
    with pytest.raises(CodecError):
        decode_entry(dup_env, b"")

    dup_nested = '{"v":1,"serialized":{"a":1,"a":2},"used_models":[],"sort_key":null}'
    with pytest.raises(CodecError):
        decode_entry(dup_nested, b"")


def test_decode_fuzz_only_raises_codec_error() -> None:
    serialized = aggregator._serialize_extracted_session(_realistic_session(reported=True))
    text, blob = encode_entry(serialized, frozenset({("codex", "gpt-5.6-sol")}), "sk")
    rng = random.Random(1234)
    for _ in range(500):
        b = bytearray(blob)
        t = text
        op = rng.randrange(4)
        if op == 0:
            pos = rng.randrange(len(t))
            t = t[:pos] + rng.choice('{}[],:"0a-\\ e.9') + t[pos + 1:]
        elif op == 1:
            t = t[: rng.randrange(len(t))]
        elif op == 2 and b:
            pos = rng.randrange(len(b))
            b[pos] ^= 1 << rng.randrange(8)
        else:
            b = b[: rng.randrange(len(b) + 1)]
        try:
            decode_entry(t, bytes(b))
        except CodecError:
            pass


def test_source_forbids_pickle_marshal_shelve_eval_exec() -> None:
    forbidden_modules = {"pickle", "marshal", "shelve"}
    forbidden_calls = {"eval", "exec"}
    targets = [
        REPO_ROOT / "src" / "parsers" / "entry_codec.py",
        REPO_ROOT / "src" / "entry_checkpoint.py",
        REPO_ROOT / "src" / "parsers" / "compact_events.py",
    ]
    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in forbidden_modules, f"{path}: imports {alias.name}"
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    assert node.module.split(".")[0] not in forbidden_modules, f"{path}: imports {node.module}"
            elif isinstance(node, ast.Call):
                if isinstance(node.func, ast.Name):
                    assert node.func.id not in forbidden_calls, f"{path}: calls {node.func.id}"
                elif isinstance(node.func, ast.Attribute):
                    assert node.func.attr not in forbidden_calls, f"{path}: calls .{node.func.attr}"


def test_datetime_and_date_subclasses_and_patched_stdlib_clock_round_trip() -> None:
    import subprocess
    import sys

    class SubDatetime(datetime):
        pass

    class SubDate(date):
        pass

    dt_real = datetime(2026, 9, 16, 12, 0, tzinfo=timezone.utc)
    dt_sub = SubDatetime(2026, 9, 16, 13, 30, tzinfo=timezone(timedelta(hours=-4)))
    d_sub = SubDate(2026, 9, 16)
    payload = {
        "bounds": (dt_real, dt_sub),
        "day": d_sub,
    }
    text, blob = encode_entry(payload, frozenset(), "k")
    decoded, _, _ = decode_entry(text, blob)
    assert type(decoded["bounds"][0]) is datetime and decoded["bounds"][0] == dt_real
    assert type(decoded["bounds"][1]) is datetime and decoded["bounds"][1] == dt_sub
    assert type(decoded["day"]) is date and decoded["day"] == d_sub

    # Also verify when stdlib datetime.datetime is monkeypatched BEFORE entry_codec is imported.
    script = """
import datetime as dtm
import json
from datetime import date, timezone

real_dt = dtm.datetime
class _Meta(type):
    def __instancecheck__(cls, obj):
        return isinstance(obj, real_dt)
    def __subclasscheck__(cls, sub):
        return issubclass(sub, real_dt)

class FrozenDatetime(real_dt, metaclass=_Meta):
    @classmethod
    def now(cls, tz=None):
        return real_dt(2026, 11, 30, 22, 0, tzinfo=tz)

dtm.datetime = FrozenDatetime

from src.parsers.entry_codec import decode_entry, encode_entry

t0 = real_dt(2026, 11, 30, 10, 0, tzinfo=timezone.utc)
t1 = FrozenDatetime(2026, 11, 30, 22, 0, tzinfo=timezone.utc)
d0 = date(2026, 11, 30)
text, blob = encode_entry({"_usage_bounds": (t0, t1), "d": d0}, frozenset(), "sk")
dec, _, _ = decode_entry(text, blob)
assert type(dec["_usage_bounds"][0]) is real_dt and dec["_usage_bounds"][0] == t0
assert type(dec["_usage_bounds"][1]) is real_dt and dec["_usage_bounds"][1] == t1
assert type(dec["d"]) is date and dec["d"] == d0
print(json.dumps({"ok": True}))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(proc.stdout) == {"ok": True}


def _round_trip(value):
    text, blob = encode_entry({"x": value}, frozenset(), "k")
    return decode_entry(text, blob)[0]["x"]


@pytest.mark.parametrize("fold", [0, 1])
def test_zoneinfo_aware_datetime_round_trips_zone_and_fold(fold: int) -> None:
    from zoneinfo import ZoneInfo

    zone = ZoneInfo("America/New_York")
    original = datetime(2026, 11, 1, 1, 30, fold=fold, tzinfo=zone)
    decoded = _round_trip(original)

    assert decoded.tzinfo is zone
    assert decoded.fold == fold
    assert decoded.utcoffset() == original.utcoffset()
    # Same-tzinfo comparisons use wall clock, so these must match the original's.
    probe = datetime(2026, 11, 1, 1, 50, fold=0, tzinfo=zone)
    assert (decoded <= probe) == (original <= probe)


def test_fixed_offset_datetime_round_trips_fold() -> None:
    original = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=timezone(timedelta(hours=-5)))
    decoded = _round_trip(original)
    assert decoded.fold == 1
    assert decoded.utcoffset() == original.utcoffset()


def test_decode_rejects_bad_zoneinfo_key_and_inconsistent_offset() -> None:
    text, blob = encode_entry({}, frozenset(), "k")
    base = {"__type__": "datetime", "naive": False, "v": "2026-11-01T01:30:00-04:00", "fold": 0}
    for extra in (
        {"tz": 123},
        {"tz": "../../etc/passwd"},
        {"tz": "Not/AZone"},
        {"tz": "America/New_York", "fold": 7},
        {"tz": "America/New_York", "fold": True},
        {"tz": "America/Los_Angeles"},  # offset -04:00 is not Los Angeles' offset at that instant
    ):
        payload = json.loads(text)
        payload["serialized"]["x"] = {**base, **extra}
        with pytest.raises(CodecError):
            decode_entry(json.dumps(payload), blob)
