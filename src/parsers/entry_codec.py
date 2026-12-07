"""Data-only codec for serialized session entries (JSON + little-endian BLOBs).

Encodes ``(serialized, used_models, sort_key)`` using only explicit JSON-safe
types and little-endian ``int64`` / ``float64`` numeric column arrays for
``CompactUsageEvents``. Never uses ``pickle``, ``marshal``, ``shelve``,
``eval``, or ``exec``.
"""

from __future__ import annotations

import json
import math
import struct
import sys
from array import array
from collections.abc import Iterable
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from .compact_events import CompactUsageEvents

_CODEC_VERSION = 1
_TAG_KEY = "__type__"
_MAX_DEPTH = 64
_ALLOWED_DTYPES = {"int64": ("q", 8), "float64": ("d", 8)}


def _resolve_stdlib_type(cls: type, module_name: str, type_name: str) -> type:
    for base in getattr(cls, "__mro__", ()):
        if base.__module__ == module_name and base.__name__ == type_name:
            return base
    return cls


_BASE_DATE = _resolve_stdlib_type(date, "datetime", "date")
_BASE_DATETIME = _resolve_stdlib_type(datetime, "datetime", "datetime")


class CodecError(ValueError):
    """Raised when encoded checkpoint entry text or binary BLOB is malformed."""


class UnsupportedValue(TypeError):
    """Raised when an entry contains a Python type outside the codec allowlist."""


class _BlobWriter:
    """Append-only builder for little-endian numeric array slices."""

    def __init__(self) -> None:
        self._chunks: list[bytes] = []
        self._offset = 0

    def append_array(self, values: array, dtype: str) -> dict[str, Any]:
        typecode, elem_size = _ALLOWED_DTYPES[dtype]
        arr = values if (isinstance(values, array) and values.typecode == typecode) else array(typecode, values)
        if arr.itemsize == elem_size:
            if sys.byteorder != "little":
                arr = array(typecode, arr)
                arr.byteswap()
            raw = arr.tobytes()
        else:
            fmt = f"<{len(arr)}{typecode}"
            raw = struct.pack(fmt, *arr)
        descriptor = {"offset": self._offset, "count": len(arr), "dtype": dtype}
        self._chunks.append(raw)
        self._offset += len(raw)
        return descriptor

    def finish(self) -> bytes:
        return b"".join(self._chunks)


class _BlobReader:
    """Validated reader that tracks consumed slices to reject gaps or trailing garbage."""

    def __init__(self, blob: bytes | bytearray | memoryview) -> None:
        if not isinstance(blob, (bytes, bytearray, memoryview)):
            raise CodecError("Entry blob must be bytes-like")
        try:
            view = memoryview(blob)
            if not view.c_contiguous or view.ndim != 1:
                raise CodecError("Entry blob must be a contiguous 1D bytes-like object")
            self._view = view.cast("B")
        except CodecError:
            raise
        except (BufferError, TypeError, ValueError) as exc:
            raise CodecError(f"Entry blob is not a valid contiguous buffer: {exc}") from exc
        self._consumed = 0

    def read_array(self, descriptor: Any, expected_dtype: str) -> array:
        if type(descriptor) is not dict:
            raise CodecError("Array descriptor must be a dict")
        if set(descriptor.keys()) != {"offset", "count", "dtype"}:
            raise CodecError("Array descriptor keys mismatch")
        offset = descriptor["offset"]
        count = descriptor["count"]
        dtype = descriptor["dtype"]
        if type(offset) is not int or type(count) is not int or offset < 0 or count < 0:
            raise CodecError("Invalid array slice bounds")
        if dtype != expected_dtype or dtype not in _ALLOWED_DTYPES:
            raise CodecError(f"Unexpected array dtype: {dtype!r}")
        typecode, elem_size = _ALLOWED_DTYPES[dtype]
        byte_len = count * elem_size
        if offset != self._consumed or offset + byte_len > len(self._view):
            raise CodecError("Array slice out of bounds or non-contiguous")
        raw = self._view[offset:offset + byte_len]
        self._consumed += byte_len
        arr = array(typecode)
        if arr.itemsize == elem_size:
            arr.frombytes(raw)
            if sys.byteorder != "little":
                arr.byteswap()
        else:
            arr.extend(struct.unpack(f"<{count}{typecode}", raw))
        return arr

    def verify_complete(self) -> None:
        if self._consumed != len(self._view):
            raise CodecError(
                f"Blob length mismatch: consumed {self._consumed} bytes, got {len(self._view)}"
            )


def _encode_compact_events(value: CompactUsageEvents, blob: _BlobWriter, depth: int = 0) -> dict[str, Any]:
    if depth > _MAX_DEPTH:
        raise UnsupportedValue(f"Nesting depth exceeds {_MAX_DEPTH}")
    state = value.to_state()
    ints_desc = blob.append_array(state["ints"], "int64")
    floats_desc = blob.append_array(state["floats"], "float64")
    selection = state["selection"]
    selection_desc = (
        blob.append_array(array("q", selection), "int64")
        if selection is not None
        else None
    )
    reported_items = [
        [idx, _encode_value(vals, blob, depth + 1)]
        for idx, vals in sorted(state["reported"].items(), key=lambda item: item[0])
    ]
    placed = state["placed"]
    placed_items = (
        [[idx, ts] for idx, ts in sorted(placed.items(), key=lambda item: item[0])]
        if placed is not None
        else None
    )
    return {
        _TAG_KEY: "compact_events",
        "count": state["count"],
        "n_events": len(state["timestamps"]),
        "ints": ints_desc,
        "floats": floats_desc,
        "selection": selection_desc,
        "timestamps": list(state["timestamps"]),
        "models": list(state["models"]),
        "reported": reported_items,
        "fallback_time": state["fallback_time"],
        "placed": placed_items,
    }


def _decode_compact_events(obj: dict[str, Any], blob: _BlobReader, depth: int = 0) -> CompactUsageEvents:
    if depth > _MAX_DEPTH:
        raise CodecError(f"Nesting depth exceeds {_MAX_DEPTH}")
    expected_keys = {
        _TAG_KEY, "count", "n_events", "ints", "floats", "selection",
        "timestamps", "models", "reported", "fallback_time", "placed",
    }
    if set(obj.keys()) != expected_keys:
        raise CodecError("Malformed compact_events payload")
    count = obj["count"]
    n_events = obj["n_events"]
    if type(count) is not int or type(n_events) is not int or count < 0 or n_events < 0:
        raise CodecError("Invalid compact_events counts")

    ints = blob.read_array(obj["ints"], "int64")
    floats = blob.read_array(obj["floats"], "float64")
    raw_sel_desc = obj["selection"]
    selection: array | None = None
    if raw_sel_desc is not None:
        sel_q = blob.read_array(raw_sel_desc, "int64")
        if len(sel_q) != count:
            raise CodecError("Invalid selection length in compact_events")
        for pos in sel_q:
            if not 0 <= pos < n_events:
                raise CodecError("Invalid selection index in compact_events")
        try:
            selection = array("I", sel_q)
        except (OverflowError, TypeError, ValueError) as exc:
            raise CodecError("Invalid selection index in compact_events") from exc

    timestamps = obj["timestamps"]
    models = obj["models"]
    if type(timestamps) is not list or type(models) is not list:
        raise CodecError("compact_events timestamps/models must be lists")
    if len(timestamps) != n_events or len(models) != n_events:
        raise CodecError("compact_events timestamps/models length mismatch")

    raw_reported = obj["reported"]
    if type(raw_reported) is not list:
        raise CodecError("compact_events reported must be a list")
    reported: dict[int, tuple[Any, Any, Any]] = {}
    for pair in raw_reported:
        if type(pair) is not list or len(pair) != 2 or type(pair[0]) is not int:
            raise CodecError("compact_events reported pair malformed")
        if not 0 <= pair[0] < n_events or pair[0] in reported:
            raise CodecError("compact_events reported index invalid")
        vals = _decode_value(pair[1], blob, depth + 1)
        if type(vals) is not tuple or len(vals) != 3:
            raise CodecError("compact_events reported value must be a 3-tuple")
        if type(vals[0]) not in (int, float) or any(
            v is not None and type(v) not in (int, float) for v in vals[1:]
        ):
            raise CodecError("compact_events reported values must be numbers or None")
        reported[pair[0]] = vals

    raw_placed = obj["placed"]
    placed: dict[int, str] | None = None
    if raw_placed is not None:
        if type(raw_placed) is not list:
            raise CodecError("compact_events placed must be a list")
        placed = {}
        for pair in raw_placed:
            if type(pair) is not list or len(pair) != 2 or type(pair[0]) is not int or type(pair[1]) is not str:
                raise CodecError("compact_events placed pair malformed")
            if not 0 <= pair[0] < n_events or pair[0] in placed:
                raise CodecError("compact_events placed index invalid")
            placed[pair[0]] = pair[1]

    try:
        return CompactUsageEvents.from_state({
            "count": count,
            "ints": ints,
            "floats": floats,
            "timestamps": timestamps,
            "models": models,
            "reported": reported,
            "fallback_time": obj["fallback_time"],
            "selection": selection,
            "placed": placed,
        })
    except (OverflowError, TypeError, ValueError, KeyError, IndexError) as exc:
        raise CodecError(f"Invalid compact_events state: {exc}") from exc


def _encode_value(value: Any, blob: _BlobWriter, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        raise UnsupportedValue(f"Nesting depth exceeds {_MAX_DEPTH}")
    if value is None:
        return None
    val_type = type(value)
    if val_type is bool or val_type is int or val_type is str:
        return value
    if val_type is float:
        if math.isnan(value):
            return {_TAG_KEY: "float", "v": "nan"}
        if math.isinf(value):
            return {_TAG_KEY: "float", "v": "inf" if value > 0 else "-inf"}
        return value
    if val_type is list:
        return [_encode_value(item, blob, depth + 1) for item in value]
    if val_type is tuple:
        return {_TAG_KEY: "tuple", "v": [_encode_value(item, blob, depth + 1) for item in value]}
    if val_type is dict:
        encoded: dict[str, Any] = {}
        for key, item in value.items():
            if type(key) is not str:
                raise UnsupportedValue(f"Dict keys must be str, got {type(key).__name__}")
            encoded[key] = _encode_value(item, blob, depth + 1)
        if _TAG_KEY in encoded:
            return {_TAG_KEY: "dict", "v": encoded}
        return encoded
    if isinstance(value, _BASE_DATETIME):
        is_naive = value.tzinfo is None or value.tzinfo.utcoffset(value) is None
        encoded_dt: dict[str, Any] = {
            _TAG_KEY: "datetime", "naive": is_naive, "v": _BASE_DATETIME.isoformat(value),
        }
        if not is_naive:
            # A ZoneInfo-aware value compares by wall clock against values sharing its
            # tzinfo, so the zone (and fold) must survive for exact output parity.
            zone_key = getattr(value.tzinfo, "key", None) if isinstance(value.tzinfo, ZoneInfo) else None
            if type(zone_key) is str:
                encoded_dt["tz"] = zone_key
            if value.fold:
                encoded_dt["fold"] = 1
        return encoded_dt
    if isinstance(value, _BASE_DATE):
        return {_TAG_KEY: "date", "v": _BASE_DATE.isoformat(value)}
    if val_type is CompactUsageEvents:
        return _encode_compact_events(value, blob, depth)
    raise UnsupportedValue(f"Unsupported value type for checkpoint codec: {val_type.__name__}")


def _decode_value(obj: Any, blob: _BlobReader, depth: int = 0) -> Any:
    if depth > _MAX_DEPTH:
        raise CodecError(f"Nesting depth exceeds {_MAX_DEPTH}")
    if obj is None:
        return None
    obj_type = type(obj)
    if obj_type is bool or obj_type is int or obj_type is float or obj_type is str:
        return obj
    if obj_type is list:
        return [_decode_value(item, blob, depth + 1) for item in obj]
    if obj_type is dict:
        if _TAG_KEY not in obj:
            return {k: _decode_value(v, blob, depth + 1) for k, v in obj.items()}
        tag = obj[_TAG_KEY]
        if tag == "dict":
            if set(obj.keys()) != {_TAG_KEY, "v"} or type(obj["v"]) is not dict:
                raise CodecError("Malformed tagged dict")
            return {k: _decode_value(v, blob, depth + 1) for k, v in obj["v"].items()}
        if tag == "tuple":
            if set(obj.keys()) != {_TAG_KEY, "v"} or type(obj["v"]) is not list:
                raise CodecError("Malformed tagged tuple")
            return tuple(_decode_value(item, blob, depth + 1) for item in obj["v"])
        if tag == "float":
            if set(obj.keys()) != {_TAG_KEY, "v"}:
                raise CodecError("Malformed tagged float")
            raw_float = obj["v"]
            if raw_float == "nan":
                return float("nan")
            if raw_float == "inf":
                return float("inf")
            if raw_float == "-inf":
                return float("-inf")
            raise CodecError(f"Unknown tagged float value: {raw_float!r}")
        if tag == "datetime":
            if (
                not {_TAG_KEY, "naive", "v"} <= set(obj.keys())
                or not set(obj.keys()) <= {_TAG_KEY, "naive", "v", "tz", "fold"}
                or type(obj["naive"]) is not bool
                or type(obj["v"]) is not str
            ):
                raise CodecError("Malformed tagged datetime")
            try:
                parsed = _BASE_DATETIME.fromisoformat(obj["v"])
            except ValueError as exc:
                raise CodecError("Invalid ISO datetime") from exc
            parsed_naive = parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None
            if parsed_naive != obj["naive"]:
                raise CodecError("Datetime naive/aware mismatch")
            fold = obj.get("fold", 0)
            if type(fold) is not int or fold not in (0, 1):
                raise CodecError("Invalid datetime fold")
            if parsed_naive and ("tz" in obj or fold):
                raise CodecError("Naive datetime cannot carry a zone or fold")
            zone_key = obj.get("tz")
            if zone_key is not None:
                if type(zone_key) is not str:
                    raise CodecError("Invalid datetime zone key")
                try:
                    zone = ZoneInfo(zone_key)
                except (ValueError, KeyError, OSError) as exc:
                    raise CodecError("Unknown datetime zone key") from exc
                restored = parsed.replace(tzinfo=zone, fold=fold)
                if restored.utcoffset() != parsed.utcoffset():
                    raise CodecError("Datetime zone does not match recorded offset")
                return restored
            return parsed.replace(fold=fold) if fold else parsed
        if tag == "date":
            if set(obj.keys()) != {_TAG_KEY, "v"} or type(obj["v"]) is not str:
                raise CodecError("Malformed tagged date")
            try:
                return _BASE_DATE.fromisoformat(obj["v"])
            except ValueError as exc:
                raise CodecError("Invalid ISO date") from exc
        if tag == "compact_events":
            return _decode_compact_events(obj, blob, depth)
        raise CodecError(f"Unknown codec tag: {tag!r}")
    raise CodecError(f"Unexpected JSON value type: {obj_type.__name__}")


def _encode_used_models(used_models: Iterable[tuple[str | None, str]]) -> list[list[str | None]]:
    if not isinstance(used_models, (frozenset, set, list, tuple)):
        raise UnsupportedValue(f"Unsupported used_models container: {type(used_models).__name__}")
    normalized: list[tuple[str | None, str]] = []
    for item in used_models:
        if type(item) is not tuple or len(item) != 2:
            raise UnsupportedValue("used_models items must be 2-tuples")
        provider, model = item
        if provider is not None and type(provider) is not str:
            raise UnsupportedValue("used_models provider must be str or None")
        if type(model) is not str:
            raise UnsupportedValue("used_models model must be str")
        normalized.append((provider, model))
    normalized.sort(key=lambda pair: (pair[0] is not None, pair[0] or "", pair[1]))
    return [[provider, model] for provider, model in normalized]


def _decode_used_models(raw: Any) -> frozenset[tuple[str | None, str]]:
    if type(raw) is not list:
        raise CodecError("used_models must be a list")
    items: set[tuple[str | None, str]] = set()
    for pair in raw:
        if type(pair) is not list or len(pair) != 2:
            raise CodecError("used_models item must be a 2-element list")
        provider, model = pair
        if provider is not None and type(provider) is not str:
            raise CodecError("used_models provider must be str or None")
        if type(model) is not str:
            raise CodecError("used_models model must be str")
        items.add((provider, model))
    return frozenset(items)


def _reject_json_constant(literal: str) -> Any:
    raise CodecError(f"Non-standard JSON constant not allowed: {literal!r}")


def _no_duplicate_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise CodecError(f"Duplicate JSON object key: {key!r}")
        obj[key] = value
    return obj


def encode_entry(
    serialized: dict[str, Any],
    used_models: Iterable[tuple[str | None, str]],
    sort_key: Any,
) -> tuple[str, bytes]:
    """Encode a session entry into deterministic JSON text and a little-endian BLOB."""
    if type(serialized) is not dict:
        raise UnsupportedValue(f"serialized entry must be a dict, got {type(serialized).__name__}")
    try:
        blob = _BlobWriter()
        payload = {
            "v": _CODEC_VERSION,
            "serialized": _encode_value(serialized, blob),
            "used_models": _encode_used_models(used_models),
            "sort_key": _encode_value(sort_key, blob),
        }
        text = json.dumps(payload, separators=(",", ":"), allow_nan=False)
        return text, blob.finish()
    except UnsupportedValue:
        raise
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise UnsupportedValue(f"Unsupported or oversized value for checkpoint codec: {exc}") from exc


def decode_entry(
    text: str,
    blob: bytes | bytearray | memoryview,
) -> tuple[dict[str, Any], frozenset[tuple[str | None, str]], Any]:
    """Decode JSON text and numeric BLOB back into ``(serialized, used_models, sort_key)``."""
    if not isinstance(text, str):
        raise CodecError("Entry text must be a str")
    try:
        reader = _BlobReader(blob)
        try:
            payload = json.loads(
                text,
                parse_constant=_reject_json_constant,
                object_pairs_hook=_no_duplicate_keys,
            )
        except CodecError:
            raise
        except (json.JSONDecodeError, ValueError, TypeError, RecursionError) as exc:
            raise CodecError(f"Malformed JSON entry text: {exc}") from exc

        if type(payload) is not dict or set(payload.keys()) != {"v", "serialized", "used_models", "sort_key"}:
            raise CodecError("Malformed entry envelope")
        if type(payload["v"]) is not int or payload["v"] != _CODEC_VERSION:
            raise CodecError(f"Unsupported codec version: {payload['v']!r}")

        serialized = _decode_value(payload["serialized"], reader)
        if type(serialized) is not dict:
            raise CodecError("Decoded serialized entry must be a dict")
        used_models = _decode_used_models(payload["used_models"])
        sort_key = _decode_value(payload["sort_key"], reader)
        reader.verify_complete()
        return serialized, used_models, sort_key
    except CodecError:
        raise
    except (
        RecursionError,
        ValueError,
        TypeError,
        OverflowError,
        BufferError,
        struct.error,
        KeyError,
        IndexError,
    ) as exc:
        raise CodecError(f"Malformed checkpoint entry: {exc}") from exc
