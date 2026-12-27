"""Compact, immutable storage for the per-call events of one priced session.

The priced-session cache keeps every call of every session for the life of the
process. One dict per call costs about 2.4 KB; this columnar form costs about a
tenth of that. Events are rebuilt as plain dicts, with the same keys and values
the aggregation helpers read, whenever a view iterates them, so consumers are
unchanged and the transient dicts are freed as soon as the loop moves on.

Only the fields the helpers in ``aggregator`` read are kept: token counts, the
timestamp and model, provider-reported cost, the memoized price, and the
call-count / tokens-per-second / time-to-first-token values derived from event
metadata.
"""
from __future__ import annotations

import sys
from array import array
from base64 import b64decode, b64encode
from collections.abc import Iterable, Iterator, Mapping, Sequence
from datetime import datetime
from math import isfinite
from typing import Any, NamedTuple, overload

_TTFT_KINDS = ("recorded", "derived", "turn")

# Bit flags stored per event in the last integer column.
_MEMO = 1
_MEMO_REPORTED = 2
_TIME_DEPENDENT = 4
_TIMED = 8
_TTFT = 16
_KIND_SHIFT = 5
_MEMO_SPLIT = 128
_PROVENANCE_SHIFT = 8
_PROVENANCE_MASK = 3 << _PROVENANCE_SHIFT
_TIER_SHIFT = 10
_TIER_MASK = 7 << _TIER_SHIFT
_TIERS = (None, "default", "priority", "fast", "ultrafast", "unknown")

_PROVENANCE_NONE = 0
_PROVENANCE_REPORTED = 1
_PROVENANCE_ESTIMATED = 2
_PROVENANCE_UNKNOWN = 3

# Integer columns: input, cached, uncached, output, reasoning, total,
# cache_write, cache_write_5m, cache_write_1h, call_count, tps_output,
# original request input tokens (-1 when unknown), flags.
_INT_STRIDE = 13
# Float columns: tps_duration, ttft_seconds, then the memoized cached,
# uncached and savings cost, followed by the four cost split components.
_FLOAT_STRIDE = 9


class _FullWindowTotals(NamedTuple):
    first: datetime
    last: datetime
    uncached: int
    cached: int
    cache_write: int
    cache_write_5m: int
    cache_write_1h: int
    output: int
    reasoning: int
    total: int
    calls: int
    cost: float
    baseline: float
    savings: float
    split: tuple[float, float, float, float]
    unreported_models: set[str]


def _int(value: Any) -> int:
    return int(value or 0)


def _pack_provenance(row: Mapping[str, Any]) -> int:
    """Encode optional per-event token provenance into 2 flag bits."""
    metadata = row.get("metadata")
    meta = metadata if isinstance(metadata, Mapping) else {}

    raw_source = row.get("token_source")
    if raw_source is None or str(raw_source).strip() == "":
        raw_source = meta.get("token_source")
    source = str(raw_source).strip().lower() if raw_source is not None else ""
    if source == "reported":
        return _PROVENANCE_REPORTED
    if source == "estimated":
        return _PROVENANCE_ESTIMATED
    if source:
        return _PROVENANCE_UNKNOWN

    raw_estimated = row.get("estimated")
    if raw_estimated is None:
        raw_estimated = meta.get("estimated")
    if isinstance(raw_estimated, bool):
        return _PROVENANCE_ESTIMATED if raw_estimated else _PROVENANCE_REPORTED

    return _PROVENANCE_NONE


_MEMO_FLAG_MASK = _MEMO | _MEMO_REPORTED | _TIME_DEPENDENT | _MEMO_SPLIT
_KIND_MASK = 3 << _KIND_SHIFT
_EVENT_FLAG_MASK = _MEMO_FLAG_MASK | _TIMED | _TTFT | _KIND_MASK | _PROVENANCE_MASK | _TIER_MASK


def _clear_memo_columns(ints: array, floats: array, row_count: int) -> None:
    """Clear pricing memo flag bits and memo float columns in place."""
    nan = float("nan")
    memo_reset = array("d", (nan, nan, nan, 0.0, 0.0, 0.0, 0.0))
    for row_index in range(row_count):
        flag_offset = row_index * _INT_STRIDE + (_INT_STRIDE - 1)
        if ints[flag_offset] & _MEMO_FLAG_MASK:
            ints[flag_offset] &= ~_MEMO_FLAG_MASK
            float_offset = row_index * _FLOAT_STRIDE + 2
            floats[float_offset:float_offset + 7] = memo_reset


def _decode_cache_column(data: Any, typecode: str, length: int) -> array:
    column = array(typecode)
    byte_count = length * column.itemsize
    if type(data) is not str or len(data) != ((byte_count + 2) // 3) * 4:
        raise ValueError("CompactUsageEvents cache column length mismatch")
    try:
        raw = b64decode(data, validate=True)
    except ValueError as exc:
        raise ValueError("CompactUsageEvents cache column is not base64") from exc
    if len(raw) != byte_count:
        raise ValueError("CompactUsageEvents cache column byte length mismatch")
    column.frombytes(raw)
    return column


class CompactUsageEvents(Sequence):
    """Read-only sequence of per-call event dicts backed by packed arrays."""

    __slots__ = (
        "_count", "_ints", "_floats", "_timestamps", "_models", "_reported",
        "_pricing_catalog", "_pricing_version", "_fallback_time", "_selection", "_placed",
    )

    def __init__(
        self,
        count: int,
        ints: array,
        floats: array,
        timestamps: list[str | None],
        models: list[str | None],
        reported: dict[int, tuple[Any, Any, Any]],
        pricing_catalog: Any,
        pricing_version: Any,
        fallback_time: str | None,
        selection: array | None = None,
        placed: dict[int, str] | None = None,
    ) -> None:
        self._count = count
        self._ints = ints
        self._floats = floats
        self._timestamps = timestamps
        self._models = models
        self._reported = reported
        self._pricing_catalog = pricing_catalog
        self._pricing_version = pricing_version
        self._fallback_time = fallback_time
        self._selection = selection
        self._placed = placed

    @classmethod
    def pack(
        cls,
        rows: Iterable[tuple[Mapping[str, Any], int, tuple[int, float] | None, tuple[float, str] | None]],
        *,
        fallback_time: str | None,
    ) -> "CompactUsageEvents":
        """Pack ``(row, call_count, timing, ttft)`` tuples of serialized events.

        ``timing`` is ``(output_tokens, duration)`` and ``ttft`` is
        ``(seconds, kind)``, as read from the row's metadata by the aggregator.
        Raises ``OverflowError``/``TypeError``/``ValueError`` for a row that does
        not fit the columns; callers then keep the plain rows.
        """
        ints = array("q")
        floats = array("d")
        timestamps: list[str | None] = []
        models: list[str | None] = []
        reported: dict[int, tuple[Any, Any, Any]] = {}
        catalog: Any = None
        version: Any = None
        has_memos = False
        nan = float("nan")
        for index, (row, call_count, timing, ttft) in enumerate(rows):
            flags = _pack_provenance(row) << _PROVENANCE_SHIFT
            metadata = row.get("metadata")
            tier = metadata.get("service_tier") if isinstance(metadata, Mapping) else None
            request_input = metadata.get("request_input_tokens") if isinstance(metadata, Mapping) else None
            if (type(request_input) is not int or request_input < 0 or call_count != 1
                    or (isinstance(metadata, Mapping) and metadata.get("synthetic"))):
                request_input = -1
            if tier in _TIERS:
                flags |= _TIERS.index(tier) << _TIER_SHIFT
            tps_output = 0
            duration = nan
            ttft_seconds = nan
            if timing is not None:
                flags |= _TIMED
                tps_output, duration = timing
            if ttft is not None:
                flags |= _TTFT | (_TTFT_KINDS.index(ttft[1]) << _KIND_SHIFT)
                ttft_seconds = ttft[0]
            memo_cost = (nan, nan, nan)
            memo_split = (0.0, 0.0, 0.0, 0.0)
            memo = row.get("_priced_cost")
            if memo is not None:
                memo_catalog, memo_version, cost_time, cost = memo
                if cost_time is None or cost_time == ((row.get("timestamp") or fallback_time),):
                    if has_memos and (catalog is not memo_catalog or version != memo_version):
                        raise ValueError("CompactUsageEvents cannot mix event pricing contexts")
                    catalog, version = memo_catalog, memo_version
                    has_memos = True
                    flags |= _MEMO
                    if cost_time is not None:
                        flags |= _TIME_DEPENDENT
                    if cost.get("reported"):
                        flags |= _MEMO_REPORTED
                    memo_cost = (
                        cost["cost_cached_usd"], cost["cost_uncached_usd"], cost["savings_usd"],
                    )
                    if "_cost_split_usd" in cost:
                        flags |= _MEMO_SPLIT
                        memo_split = cost["_cost_split_usd"]
            ints.extend((
                _int(row.get("input_tokens")), _int(row.get("cached_input_tokens")),
                _int(row.get("uncached_input_tokens")), _int(row.get("output_tokens")),
                _int(row.get("reasoning_output_tokens")), _int(row.get("total_tokens")),
                _int(row.get("cache_write_tokens")), _int(row.get("cache_write_5m_tokens")),
                _int(row.get("cache_write_1h_tokens")), call_count, tps_output, request_input, flags,
            ))
            floats.extend((duration, ttft_seconds, *memo_cost, *memo_split))
            timestamps.append(row.get("timestamp"))
            model = row.get("model")
            models.append(sys.intern(model) if isinstance(model, str) else model)
            if row.get("reported_cost_usd") is not None:
                reported[index] = (
                    row.get("reported_cost_usd"), row.get("cost_uncached_usd"), row.get("savings_usd"),
                )
        return cls(
            len(timestamps), ints, floats, timestamps, models, reported, catalog, version, fallback_time,
        )

    def __len__(self) -> int:
        return self._count

    def _full_window_totals(
        self, start: datetime, end: datetime, include_end: bool, catalog: Any,
        version: int, fallback_model: str, collect_models: bool,
    ) -> _FullWindowTotals | None:
        """Sum a complete, currently priced window without materializing events."""
        if (self._selection is not None or self._placed or self._pricing_catalog is not catalog
                or self._pricing_version != version or len(self._timestamps) != self._count
                or len(self._models) != self._count or len(self._ints) != self._count * _INT_STRIDE
                or len(self._floats) != self._count * _FLOAT_STRIDE):
            return None
        ints = zip(*[iter(self._ints)] * _INT_STRIDE)
        floats = zip(*[iter(self._floats)] * _FLOAT_STRIDE)
        uncached = cached = writes = writes5 = writes1 = output = reasoning = total = calls = 0
        cost = baseline = savings = 0.0
        split = [0.0] * 4
        models: set[str] = set()
        first = last = None
        for row, dollars, timestamp, model in zip(ints, floats, self._timestamps, self._models, strict=True):
            inputs, cache, fallback, out, reason, reported_total, write, write5, write1, count, _, _, flags = row
            if (not flags & _MEMO or min(inputs, cache, fallback, out, reason, reported_total,
                                         write, write5, write1, count) < 0
                    or not isinstance(timestamp, str) or not timestamp.endswith('+00:00')):
                return None
            try:
                parsed = datetime.fromisoformat(timestamp)
                if parsed.tzinfo is None:
                    return None
                when = parsed.astimezone(start.tzinfo)
            except (ValueError, TypeError, OverflowError):
                return None
            if when < start or when > end or (not include_end and when == end):
                return None
            first = when if first is None or when < first else first
            last = when if last is None or when > last else last
            if not inputs:
                inputs = fallback + cache
            cache = min(inputs, cache)
            uncached += inputs - cache
            cached += cache
            writes += write
            writes5 += write5
            writes1 += write1
            output += out
            reasoning += reason
            total += inputs + write + out or reported_total
            calls += count
            cost += dollars[2]
            baseline += dollars[3]
            savings += dollars[4]
            if flags & _MEMO_SPLIT:
                for i in range(4):
                    split[i] += dollars[i + 5]
            if collect_models and not flags & _MEMO_REPORTED:
                models.add(str(model or fallback_model or 'unknown'))
        if first is None or last is None:
            return None
        return _FullWindowTotals(first, last, uncached, cached, writes, writes5, writes1,
                                 output, reasoning, total, calls, cost, baseline, savings,
                                 (split[0], split[1], split[2], split[3]), models)

    def _coverage_totals(self, fallback: str) -> tuple[int, int, int]:
        total = estimated = unknown = 0
        positions = self._selection if self._selection is not None else range(self._count)
        ints = self._ints
        for position in positions:
            offset = position * _INT_STRIDE
            inputs = max(0, ints[offset])
            if not inputs:
                inputs = max(0, ints[offset + 1]) + max(0, ints[offset + 2])
            tokens = inputs + max(0, ints[offset + 3]) + max(0, ints[offset + 6])
            tokens = tokens or max(0, ints[offset + 5])
            provenance = (ints[offset + _INT_STRIDE - 1] & _PROVENANCE_MASK) >> _PROVENANCE_SHIFT
            if provenance == _PROVENANCE_ESTIMATED or (provenance == _PROVENANCE_NONE and fallback == "estimated"):
                estimated += tokens
            elif provenance == _PROVENANCE_UNKNOWN or (provenance == _PROVENANCE_NONE and fallback == "unknown"):
                unknown += tokens
            total += tokens
        return total, estimated, unknown

    def select(self, positions: Iterable[int], placed: Mapping[int, str] | None = None) -> "CompactUsageEvents":
        """Return a view of the events at ``positions``, in that order.

        The view shares this instance's columns, so a time-range slice costs a few
        bytes per event instead of a dict. ``placed`` maps a position to the
        timestamp that event reports in the view; its memoized price keeps the
        original timestamp context, as a copied dict would.
        """
        chosen = array("I", positions)
        overrides = dict(self._placed or {})
        if self._selection is not None:
            chosen = array("I", (self._selection[position] for position in chosen))
            overrides.update({self._selection[position]: value for position, value in (placed or {}).items()})
        else:
            overrides.update(placed or {})
        return CompactUsageEvents(
            len(chosen), self._ints, self._floats, self._timestamps, self._models, self._reported,
            self._pricing_catalog, self._pricing_version, self._fallback_time, chosen, overrides or None,
        )

    def __iter__(self) -> Iterator[dict[str, Any]]:
        if self._selection is not None:
            for index in self._selection:
                yield self._event_at(index)
            return
        int_rows = zip(*[iter(self._ints)] * _INT_STRIDE)
        float_rows = zip(*[iter(self._floats)] * _FLOAT_STRIDE)
        for index, (ints, floats, timestamp, model) in enumerate(
            zip(int_rows, float_rows, self._timestamps, self._models)
        ):
            yield self._event(index, ints, floats, timestamp, model)

    def _priced_contributions(self, catalog: Any, version: int) -> Iterator[tuple | dict[str, Any]]:
        """Yield memoized metrics directly when their original price is reusable.

        Complex rows fall back to the normal event representation. A selection
        preserves the event order and any placed timestamp is left to the normal
        decoder, which also handles time-dependent price validation.
        """
        if self._pricing_catalog is not catalog or self._pricing_version != version or self._placed:
            yield from self
            return
        if self._selection is not None:
            for index in self._selection:
                yield self._event_at(index, catalog)
            return
        int_rows = zip(*[iter(self._ints)] * _INT_STRIDE)
        float_rows = zip(*[iter(self._floats)] * _FLOAT_STRIDE)
        for index, row in enumerate(zip(int_rows, float_rows, self._timestamps, self._models)):
            yield self._event(index, *row, catalog)

    def _event_at(self, index: int, project_for: Any = None) -> Any:
        ints = self._ints[index * _INT_STRIDE:(index + 1) * _INT_STRIDE]
        floats = self._floats[index * _FLOAT_STRIDE:(index + 1) * _FLOAT_STRIDE]
        return self._event(index, ints, floats, self._timestamps[index], self._models[index], project_for)

    def _event(
        self, index: int, ints: Iterable[int], floats: Iterable[float], timestamp: str | None, model: str | None,
        project_for: Any = None,
    ) -> dict[str, Any] | tuple:
        (input_tokens, cached, uncached, output, reasoning, total,
         cache_write, write_5m, write_1h, call_count, tps_output, request_input, flags) = ints
        (duration, ttft_seconds, cost_cached, cost_uncached, savings,
         cache_read_cost, cache_write_cost, input_cost, output_cost) = floats
        project = (
            project_for is not None and project_for.version == self._pricing_version
            and flags & _MEMO and not flags & _TIME_DEPENDENT and index not in self._reported
            and min(input_tokens, cached, uncached, output, reasoning, total, cache_write, call_count) >= 0
        )
        event: dict[str, Any] = {} if project else {
            "input_tokens": input_tokens,
            "cached_input_tokens": cached,
            "uncached_input_tokens": uncached,
            "output_tokens": output,
            "reasoning_output_tokens": reasoning,
            "total_tokens": total,
            "cache_write_tokens": cache_write,
            "cache_write_5m_tokens": write_5m,
            "cache_write_1h_tokens": write_1h,
        }
        if call_count != 1 or flags & (_TIMED | _TTFT | _TIER_MASK) or request_input >= 0:
            metadata: dict[str, Any] = {"call_count": call_count}
            if flags & _TIMED:
                metadata["tps_trustworthy"] = True
                metadata["tps_duration_seconds"] = duration
                metadata["tps_output_tokens"] = tps_output
            if flags & _TTFT:
                metadata["ttft_seconds"] = ttft_seconds
                metadata["ttft_kind"] = _TTFT_KINDS[(flags >> _KIND_SHIFT) & 3]
            tier = _TIERS[(flags & _TIER_MASK) >> _TIER_SHIFT]
            if tier:
                metadata["service_tier"] = tier
            if request_input >= 0:
                metadata["request_input_tokens"] = request_input
            event["metadata"] = metadata
        if flags & _MEMO:
            cost: dict[str, Any] = {
                "cost_cached_usd": cost_cached,
                "cost_uncached_usd": cost_uncached,
                "savings_usd": savings,
                "reported": bool(flags & _MEMO_REPORTED),
            }
            if flags & _MEMO_SPLIT:
                cost["_cost_split_usd"] = (cache_read_cost, cache_write_cost, input_cost, output_cost)
            if project:
                if timestamp is not None:
                    event["timestamp"] = timestamp
                inputs = input_tokens or uncached + cached
                cached = min(inputs, cached)
                metrics = (inputs - cached, cached, cache_write, output, reasoning,
                           inputs + cache_write + output or total)
                return event, model, metrics, call_count, cost
            event["_priced_cost"] = (
                self._pricing_catalog, self._pricing_version,
                ((timestamp or self._fallback_time),) if flags & _TIME_DEPENDENT else None,
                cost,
            )
        if self._reported and index in self._reported:
            (event["reported_cost_usd"], event["cost_uncached_usd"],
             event["savings_usd"]) = self._reported[index]
        if self._placed and index in self._placed:
            timestamp = self._placed[index]
        if timestamp is not None:
            event["timestamp"] = timestamp
        if model is not None:
            event["model"] = model
        provenance = (flags & _PROVENANCE_MASK) >> _PROVENANCE_SHIFT
        if provenance == _PROVENANCE_REPORTED:
            event["token_source"] = "reported"
            event["estimated"] = False
        elif provenance == _PROVENANCE_ESTIMATED:
            event["token_source"] = "estimated"
            event["estimated"] = True
        elif provenance == _PROVENANCE_UNKNOWN:
            event["token_source"] = "unknown"
        return event

    @overload
    def __getitem__(self, index: int) -> dict[str, Any]: ...

    @overload
    def __getitem__(self, index: slice) -> list[dict[str, Any]]: ...

    def __getitem__(self, index):
        if isinstance(index, slice):
            return list(self)[index]
        position = index + self._count if index < 0 else index
        if not 0 <= position < self._count:
            raise IndexError("event index out of range")
        return self._event_at(self._selection[position] if self._selection is not None else position)

    def _cache_state(self, catalog: Any, version: Any) -> dict[str, Any]:
        """Encode unsliced events for a local cache keyed by effective prices."""
        if self._selection is not None or self._placed is not None:
            raise ValueError("CompactUsageEvents cache cannot store a view")
        has_memos = self._pricing_catalog is not None or self._pricing_version is not None
        if has_memos and (self._pricing_catalog is not catalog or self._pricing_version != version):
            raise ValueError("CompactUsageEvents cache pricing context mismatch")
        return {
            "byteorder": sys.byteorder,
            "count": self._count,
            "ints": b64encode(self._ints.tobytes()).decode("ascii"),
            "floats": b64encode(self._floats.tobytes()).decode("ascii"),
            "timestamps": list(self._timestamps),
            "models": list(self._models),
            "reported": list(self._reported.items()),
            "fallback_time": self._fallback_time,
        }

    @classmethod
    def _from_cache_state(
        cls, state: Mapping[str, Any], catalog: Any, version: Any,
    ) -> "CompactUsageEvents":
        """Decode local state after the caller validates its pricing fingerprint."""
        if not isinstance(state, Mapping) or state.get("byteorder") != sys.byteorder:
            raise ValueError("CompactUsageEvents cache byte order mismatch")
        if "selection" in state or "placed" in state:
            raise ValueError("CompactUsageEvents cache cannot store a view")
        count = state.get("count")
        if type(count) is not int or count < 0:
            raise ValueError("CompactUsageEvents cache count must be a non-negative int")
        ints = _decode_cache_column(state.get("ints"), "q", count * _INT_STRIDE)
        floats = _decode_cache_column(state.get("floats"), "d", count * _FLOAT_STRIDE)
        for row_index, flags in enumerate(ints[_INT_STRIDE - 1::_INT_STRIDE]):
            if (
                flags & ~_EVENT_FLAG_MASK
                or ((flags & _KIND_MASK) >> _KIND_SHIFT) >= len(_TTFT_KINDS)
                or ((flags & _TIER_MASK) >> _TIER_SHIFT) >= len(_TIERS)
                or (flags & _MEMO_FLAG_MASK and not flags & _MEMO)
            ):
                raise ValueError("CompactUsageEvents cache contains invalid event flags")
            start = row_index * _FLOAT_STRIDE
            cost_end = start + (_FLOAT_STRIDE if flags & _MEMO_SPLIT else 5)
            if (
                (flags & _TIMED and not isfinite(floats[start]))
                or (flags & _TTFT and not isfinite(floats[start + 1]))
                or (flags & _MEMO and not all(map(isfinite, floats[start + 2:cost_end])))
            ):
                raise ValueError("CompactUsageEvents cache contains a nonfinite active event value")
        raw_reported = state.get("reported")
        if not isinstance(raw_reported, list):
            raise ValueError("CompactUsageEvents cache reported costs must be a list")
        try:
            reported = dict(raw_reported)
        except (TypeError, ValueError) as exc:
            raise ValueError("CompactUsageEvents cache reported costs contain invalid entries") from exc
        if len(reported) != len(raw_reported):
            raise ValueError("CompactUsageEvents cache reported costs contain duplicate indices")
        return cls._decode_state(
            {**state, "ints": ints, "floats": floats, "reported": reported,
             "timestamps": state.get("timestamps"), "models": state.get("models")},
            pricing=(catalog, version),
        )

    def to_state(self) -> dict[str, Any]:
        """Return a data-only state mapping without pricing catalog or memo refs."""
        ints = array("q", self._ints)
        floats = array("d", self._floats)
        row_count = min(len(self._timestamps), len(ints) // _INT_STRIDE, len(floats) // _FLOAT_STRIDE)
        _clear_memo_columns(ints, floats, row_count)
        return {
            "count": self._count,
            "ints": ints,
            "floats": floats,
            "timestamps": list(self._timestamps),
            "models": list(self._models),
            "reported": dict(self._reported),
            "fallback_time": self._fallback_time,
            "selection": array("I", self._selection) if self._selection is not None else None,
            "placed": dict(self._placed) if self._placed is not None else None,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "CompactUsageEvents":
        """Rebuild a CompactUsageEvents instance from ``to_state()`` without memo state."""
        return cls._decode_state(state)

    @classmethod
    def _decode_state(
        cls, state: Mapping[str, Any], *, pricing: tuple[Any, Any] | None = None,
    ) -> "CompactUsageEvents":
        if not isinstance(state, Mapping):
            raise TypeError("CompactUsageEvents state must be a mapping")
        count = state["count"]
        if type(count) is not int or count < 0:
            raise ValueError("CompactUsageEvents state 'count' must be a non-negative int")
        raw_timestamps = state["timestamps"]
        raw_models = state["models"]
        if isinstance(raw_timestamps, (str, bytes, bytearray, Mapping)) or not isinstance(raw_timestamps, Iterable):
            raise ValueError("CompactUsageEvents timestamps must be a sequence")
        if isinstance(raw_models, (str, bytes, bytearray, Mapping)) or not isinstance(raw_models, Iterable):
            raise ValueError("CompactUsageEvents models must be a sequence")
        timestamps = list(raw_timestamps)
        models_raw = list(raw_models)
        n_events = len(timestamps)
        if len(models_raw) != n_events:
            raise ValueError("CompactUsageEvents timestamps/models length mismatch")
        for ts in timestamps:
            if ts is not None and type(ts) is not str:
                raise ValueError("CompactUsageEvents timestamps must be str or None")
        models: list[str | None] = []
        for model in models_raw:
            if model is None:
                models.append(None)
            elif type(model) is str:
                models.append(sys.intern(model))
            else:
                raise ValueError("CompactUsageEvents models must be str or None")

        try:
            ints = array("q", state["ints"])
            floats = array("d", state["floats"])
        except (OverflowError, TypeError, ValueError) as exc:
            raise ValueError(f"CompactUsageEvents numeric arrays invalid: {exc}") from exc
        if len(ints) != n_events * _INT_STRIDE:
            raise ValueError("CompactUsageEvents ints array length mismatch")
        if any(value < -1 for value in ints[_INT_STRIDE - 2::_INT_STRIDE]):
            raise ValueError("CompactUsageEvents request input tokens invalid")
        if len(floats) != n_events * _FLOAT_STRIDE:
            raise ValueError("CompactUsageEvents floats array length mismatch")

        # Public state has no price fingerprint and cannot preserve memos.
        if pricing is None:
            _clear_memo_columns(ints, floats, n_events)

        raw_selection = state.get("selection")
        selection: array | None
        if raw_selection is None:
            if count != n_events:
                raise ValueError("CompactUsageEvents count mismatch without selection")
            selection = None
        else:
            if isinstance(raw_selection, (str, bytes, bytearray, Mapping)) or not isinstance(raw_selection, Iterable):
                raise ValueError("CompactUsageEvents selection must be an iterable of ints")
            validated_selection: list[int] = []
            for pos in raw_selection:
                if type(pos) is not int or not 0 <= pos < n_events:
                    raise ValueError("CompactUsageEvents selection index out of range")
                validated_selection.append(pos)
            try:
                selection = array("I", validated_selection)
            except OverflowError as exc:
                raise ValueError("CompactUsageEvents selection index out of range") from exc
            if len(selection) != count:
                raise ValueError("CompactUsageEvents selection length mismatch")

        raw_reported = state.get("reported")
        if raw_reported is None:
            raw_reported = {}
        if not isinstance(raw_reported, Mapping):
            raise ValueError("CompactUsageEvents reported must be a mapping")
        reported: dict[int, tuple[Any, Any, Any]] = {}
        for idx, vals in raw_reported.items():
            if type(idx) is not int or not 0 <= idx < n_events:
                raise ValueError("CompactUsageEvents reported index out of range")
            if not isinstance(vals, (tuple, list)) or len(vals) != 3:
                raise ValueError("CompactUsageEvents reported entry must have 3 elements")
            if type(vals[0]) not in (int, float) or any(
                v is not None and type(v) not in (int, float) for v in vals[1:]
            ):
                raise ValueError("CompactUsageEvents reported values must be numbers or None")
            if pricing is not None:
                try:
                    finite = all(v is None or isfinite(v) for v in vals)
                except OverflowError:
                    finite = False
                if not finite:
                    raise ValueError("CompactUsageEvents cache contains a nonfinite reported cost")
            reported[idx] = (vals[0], vals[1], vals[2])

        fallback_time = state.get("fallback_time")
        if fallback_time is not None and type(fallback_time) is not str:
            raise ValueError("CompactUsageEvents fallback_time must be str or None")

        raw_placed = state.get("placed")
        placed: dict[int, str] | None = None
        if raw_placed is not None:
            if not isinstance(raw_placed, Mapping):
                raise ValueError("CompactUsageEvents placed must be a mapping")
            placed = {}
            for idx, ts in raw_placed.items():
                if type(idx) is not int or not 0 <= idx < n_events or type(ts) is not str:
                    raise ValueError("CompactUsageEvents placed entry invalid")
                placed[idx] = ts

        catalog, version = pricing or (None, None)
        return cls(
            count, ints, floats, timestamps, models, reported,
            catalog, version, fallback_time, selection, placed,
        )

    def __repr__(self) -> str:
        return f"CompactUsageEvents({self._count} events)"
