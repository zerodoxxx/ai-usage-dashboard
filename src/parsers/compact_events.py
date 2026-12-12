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
from collections.abc import Iterable, Iterator, Mapping, Sequence
from typing import Any, overload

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

_PROVENANCE_NONE = 0
_PROVENANCE_REPORTED = 1
_PROVENANCE_ESTIMATED = 2
_PROVENANCE_UNKNOWN = 3

# Integer columns: input, cached, uncached, output, reasoning, total,
# cache_write, cache_write_5m, cache_write_1h, call_count, tps_output, flags.
_INT_STRIDE = 12
# Float columns: tps_duration, ttft_seconds, then the memoized cached,
# uncached and savings cost, followed by the four cost split components.
_FLOAT_STRIDE = 9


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
        nan = float("nan")
        for index, (row, call_count, timing, ttft) in enumerate(rows):
            flags = _pack_provenance(row) << _PROVENANCE_SHIFT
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
                    catalog, version = memo_catalog, memo_version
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
                _int(row.get("cache_write_1h_tokens")), call_count, tps_output, flags,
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

    def _event_at(self, index: int) -> dict[str, Any]:
        ints = self._ints[index * _INT_STRIDE:(index + 1) * _INT_STRIDE]
        floats = self._floats[index * _FLOAT_STRIDE:(index + 1) * _FLOAT_STRIDE]
        return self._event(index, ints, floats, self._timestamps[index], self._models[index])

    def _event(
        self, index: int, ints: Iterable[int], floats: Iterable[float], timestamp: str | None, model: str | None,
    ) -> dict[str, Any]:
        (input_tokens, cached, uncached, output, reasoning, total,
         cache_write, write_5m, write_1h, call_count, tps_output, flags) = ints
        (duration, ttft_seconds, cost_cached, cost_uncached, savings,
         cache_read_cost, cache_write_cost, input_cost, output_cost) = floats
        event: dict[str, Any] = {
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
        if call_count != 1 or flags & (_TIMED | _TTFT):
            metadata: dict[str, Any] = {"call_count": call_count}
            if flags & _TIMED:
                metadata["tps_trustworthy"] = True
                metadata["tps_duration_seconds"] = duration
                metadata["tps_output_tokens"] = tps_output
            if flags & _TTFT:
                metadata["ttft_seconds"] = ttft_seconds
                metadata["ttft_kind"] = _TTFT_KINDS[(flags >> _KIND_SHIFT) & 3]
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
        if len(floats) != n_events * _FLOAT_STRIDE:
            raise ValueError("CompactUsageEvents floats array length mismatch")

        # Never carry pricing memo flags/values into reconstructed instances.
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

        return cls(
            count, ints, floats, timestamps, models, reported,
            None, None, fallback_time, selection, placed,
        )

    def __repr__(self) -> str:
        return f"CompactUsageEvents({self._count} events)"
