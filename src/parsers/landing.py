"""Build the visible month from ordinary priced calls before running full analytics.

Only complete, normalized sessions with time-independent prices are eligible.
Anything requiring placement, reconciliation or attribution stays on the normal
aggregation path. The store and pricing revisions guard the entire read.
"""
from __future__ import annotations

import concurrent.futures
import hashlib
import os
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from functools import partial
from itertools import groupby
from operator import itemgetter
from pathlib import Path
from typing import Any

from .. import usage_store as store
from ..pricing import _CODEX_LONG_THRESHOLD, _event_tariff, _round_usd
from . import aggregator as ag
from .restart_cache import LandingCache

_MODEL_FIELDS = (
    "key", "model", "tool", "provider", "total_tokens", "cached_input", "call_count",
    "est_cost_cached_usd", "estimated", "token_source", "unpriced", "priced", "cost_available", "tools",
)
_DAY_FIELDS = ("date", "total_tokens", "cost_cached_usd", "call_count")
_PROJECTIONS = ("monthly_projection_usd", "projected_30d_usd", "projection_basis")


def bill_from_summary(data: dict[str, Any]) -> dict[str, Any]:
    """Use the same small response shape when the store needs general aggregation."""
    return {
        "view": "bill", "tool": data["tool"], "time_range": data["time_range"], "timezone": data["timezone"],
        "summary": data["summary"], "analytics": {key: data["analytics"][key] for key in _PROJECTIONS},
        "landing": {
            "models": [{key: row[key] for key in _MODEL_FIELDS} for row in data["models"]],
            "timeline": [{key: row[key] for key in _DAY_FIELDS} for row in data["timeline"]],
            "timeline_by_model": {
                key: [{"total_tokens": day["total_tokens"], "cached_input": day["cached_input"]} for day in days]
                for key, days in data["timeline_by_model"].items()
            },
            "model_index": {row["key"]: data["model_index"][row["key"]] for row in data["models"]},
        },
    }


class _NeedsAggregation(Exception):
    """The normalized projection cannot represent a stored record losslessly."""


def _events(connection, provider, ids):
    cursor = connection.cursor()
    cursor.row_factory = None
    for offset in range(0, len(ids), 500):
        batch = ids[offset:offset + 500]
        placeholders = ",".join("?" for _ in batch)
        yield from cursor.execute(
            "SELECT session_id,model,timestamp,input_tokens,cached_input_tokens,output_tokens,"
            "reasoning_output_tokens,total_tokens,cache_write_tokens,cache_write_5m_tokens,"
            "cache_write_1h_tokens,metadata_json,event_id,timestamp_missing,reported_cost_usd,"
            "cost_source,cache_write_mode FROM token_events "
            f"WHERE provider=? AND session_id IN ({placeholders}) ORDER BY session_id,step_index",
            (provider, *batch),
        )


def _scan_session(session, rows, count, rates, cutoff, current, calls):
    """Price one source session in step order, checking all counters before slicing."""
    if (session.cost and (session.cost.reported_usd is not None or session.cost.source == "reported")
            or session.metadata.get("capture_quality") == "state-summary" or session.call_count != count):
        raise _NeedsAggregation
    is_codex = session.tool == "codex"
    token_source = session.metadata.get("token_source")
    if token_source not in ("reported", "estimated"):
        raise _NeedsAggregation
    uncached = cached = output = reasoning = writes = w5 = w1 = 0
    cost = baseline = savings = 0.0
    read_cost = write_cost = input_cost = output_cost = 0.0
    last = None
    points = []
    calls_in_month = 0
    earlier = [0] * 7
    previous_calls = 0
    for (_, raw, stamp, inputs, c, o, r, total, w, short, long, meta, event_id, missing,
         reported, cost_source, write_mode) in rows:
        if not all(type(n) is int for n in (inputs, c, o, r, total, w, short, long)):
            raise _NeedsAggregation
        u = inputs - c
        if (missing or not stamp.endswith("+00:00") or not raw or raw.strip() != raw or reported is not None
                or cost_source == "reported" or write_mode != "additive" or total != inputs + w + o
                or min(u, c, o, r, w - short - long, short, long) < 0):
            raise _NeedsAggregation
        when = datetime.fromisoformat(stamp).astimezone(current.tzinfo)
        if when.fold or when > current:
            raise _NeedsAggregation
        metadata = store._decode_metadata(meta)
        if (metadata.get("synthetic") or metadata.get("call_count", 1) != 1
                or metadata.get("token_source", token_source) != token_source
                or metadata.get("estimated", token_source == "estimated") != (token_source == "estimated")):
            raise _NeedsAggregation
        tier = metadata.get("service_tier") if is_codex else None
        size = metadata.get("request_input_tokens") if is_codex else None
        if type(size) is not int or size < 0:
            size = inputs if is_codex and isinstance(event_id, str) and event_id.startswith("resp_") else None
        key = (raw, tier, size is not None and size > _CODEX_LONG_THRESHOLD)
        rate = rates.get(key)
        if rate is None:
            provider = ag._model_provider(raw, session.provider)
            tariff = _event_tariff(raw, provider, tier, size, stamp, catalog=ag.PRICING_CATALOG)
            if tariff is None or provider != session.provider:
                raise _NeedsAggregation
            rates[key] = rate = (tariff.charge, (provider, tariff.model))
        charge, model = rate
        value, base, saved, split = charge(u, c, o, w, short, long)
        if calls is not None:
            if size is None:
                metadata.pop("request_input_tokens", None)
            else:
                metadata["request_input_tokens"] = size
            calls.append((raw, stamp, u, c, o, r, w, short, long, metadata, value, base, saved, split))
        if when < cutoff:
            previous_calls += 1
            for index, n in enumerate((u, c, o, r, w, short, long)):
                earlier[index] += n
            continue
        last = when if last is None or last < when else last
        # Keep consecutive calls together. Cost addition order matters at a
        # half-microdollar, so retain the original floats within each run.
        day = when.day - 1
        if not points or points[-1][0] != model or points[-1][1] != day:
            points.append([model, day, 0, 0, []])
        run = points[-1]
        run[2] += total
        run[3] += c
        run[4].append(value)
        calls_in_month += 1
        uncached += u
        cached += c
        output += o
        reasoning += r
        writes += w
        w5 += short
        w1 += long
        cost += value
        baseline += base
        savings += saved
        read_cost += split[0]
        write_cost += split[1]
        input_cost += split[2]
        output_cost += split[3]

    # A positive residual carries its own timestamp and price in the general path.
    usage = session.usage
    values = (uncached, cached, output, reasoning, writes, w5, w1)
    expected = (usage.uncached_input_tokens, usage.cached_input_tokens, usage.output_tokens,
                usage.reasoning_output_tokens, usage.cache_write_tokens, usage.cache_write_5m_tokens,
                usage.cache_write_1h_tokens)
    full = tuple(a + b for a, b in zip(values, earlier)) if previous_calls else values
    if (calls_in_month + previous_calls != count or not count or any(a < b for a, b in zip(full, expected))
            or sum(full[:3]) + full[4] < usage.total_tokens or full[4] != usage.cache_write_tokens):
        raise _NeedsAggregation
    if last is None:
        return None
    return {
        "activity_at": last.isoformat(), "token_source": token_source, "tool": session.tool,
        "uncached_input": uncached, "cached_input": cached, "cache_write": writes,
        "output": output, "reasoning_output": reasoning, "total_tokens": uncached + cached + output + writes,
        "call_count": calls_in_month, "cost_cached_usd": cost, "cost_uncached_usd": baseline,
        "savings_usd": savings, "_cost_split_usd": (read_cost, write_cost, input_cost, output_cost),
        "points": points, "sort_key": ag.session_sort_key(session),
    }


def _scan(path, cutoff, current, task, pending=None):
    source, targets = task
    provider = source.store_provider
    selection = ",".join(sorted(store._READ_SESSION_COLUMNS))
    rates = {}
    result = {}
    with store._usage_reader(Path(path)) as connection:
        headers = {
            row["session_id"]: store._session_from_row(
                row, provider, store._READ_SESSION_COLUMNS, store._read_session_metadata(row["metadata_json"], provider), [],
            )
            for row in store._read_session_rows_by_id(connection, provider, targets, selection=selection, has_provider=True)
        }
        with closing(_events(connection, provider, list(targets))) as events:
            for stored_id, rows in groupby(events, itemgetter(0)):
                session = headers.pop(stored_id)
                session.tool = source.session_tool
                session.provider = source.provider
                calls = [] if pending is not None else None
                result[stored_id] = _scan_session(session, rows, targets[stored_id], rates, cutoff, current, calls)
                if pending is not None:
                    pending[stored_id] = (session, calls)
        if headers or result.keys() != targets.keys():
            raise _NeedsAggregation
    return result


def _build_landing(selected, cutoff, current):
    """Accumulate in the same session and event order as the full history."""
    selected.sort(key=itemgetter("activity_at"), reverse=True)
    summary, split = ag._summarize_sessions(selected, [])
    summary["cost_split_usd"] = dict(zip(ag._COST_SPLIT_KEYS, split))
    timeline = [
        {"date": (cutoff.date() + timedelta(days=i)).isoformat(), "total_tokens": 0, "cost_cached_usd": 0.0, "call_count": 0}
        for i in range(current.day)
    ]
    models = {}
    series = {}
    index = {}
    for session in selected:
        for key, day, tokens, cached, costs in session["points"]:
            model = models.get(key)
            if model is None:
                provider, name = key
                label = f"{provider}|{name}"
                model = models[key] = {
                    "model": name, "tool": session["tool"], "provider": provider, "key": label,
                    "total_tokens": 0, "cached_input": 0, "call_count": 0, "est_cost_cached_usd": 0.0,
                    "token_source": session["token_source"], "unpriced": False, "priced": True, "cost_available": True,
                }
                series[label] = [{"total_tokens": 0, "cached_input": 0} for _ in timeline]
                index[label] = {"tool": session["tool"], "model": name}
            if model["tool"] != session["tool"]:
                raise _NeedsAggregation
            if model["token_source"] != session["token_source"]:
                model["token_source"] = "mixed"
            model["total_tokens"] += tokens
            model["cached_input"] += cached
            model["call_count"] += len(costs)
            row = timeline[day]
            row["total_tokens"] += tokens
            row["call_count"] += len(costs)
            model_cost, day_cost = model["est_cost_cached_usd"], row["cost_cached_usd"]
            for cost in costs:
                model_cost += cost
                day_cost += cost
            model["est_cost_cached_usd"], row["cost_cached_usd"] = model_cost, day_cost
            point = series[model["key"]][day]
            point["total_tokens"] += tokens
            point["cached_input"] += cached
    for day in timeline:
        day["cost_cached_usd"] = _round_usd(day["cost_cached_usd"])
    for model in models.values():
        model["est_cost_cached_usd"] = _round_usd(model["est_cost_cached_usd"])
        model["estimated"] = model["token_source"] == "estimated"
        model["tools"] = [{
            "tool": model["tool"], "total_tokens": model["total_tokens"], "call_count": model["call_count"],
            "cost_cached_usd": model["est_cost_cached_usd"],
        }]
    return {"summary": summary, "landing": {
        "models": sorted(models.values(), key=itemgetter("total_tokens"), reverse=True),
        "timeline": timeline, "timeline_by_model": series, "model_index": index,
    }}


# Accessed only under the priced-session cache lock. A later query can consume
# these rows once, and only under the exact database, price and timezone revision.
_preparing: tuple[tuple, tuple, list[Future]] | None = None
_LandingResult = tuple[dict, ag._LandingCacheWrite | None] | None
_prepared: tuple[tuple, tuple, datetime, _LandingResult] | None = None


def take_session_rows(signature, context):
    global _preparing
    if _preparing is None:
        return {}
    previous, ctx, jobs = _preparing
    _preparing = None
    if previous != signature or ctx != context:
        return {}
    try:
        return {key: row for job in jobs for key, row in job.result().items()}
    except Exception:
        ag._LOGGER.debug("Could not reuse projected calls", exc_info=True)
        return {}


def _parallel_scan(plans, workers, path, cutoff, current, ctx):
    from concurrent.futures import InterpreterPoolExecutor
    from runpy import run_path
    from ._pricing_worker import prepare_landing, finish_landing

    # Balance by call count. Keep all calls of a session in one worker.
    shards = [{} for _ in range(workers)]
    sizes = [0] * workers
    for source, ids in plans:
        for stored, count in sorted(ids.items(), key=itemgetter(1), reverse=True):
            worker = sizes.index(min(sizes))
            sizes[worker] += count
            shards[worker].setdefault(source, {})[stored] = count

    # A worker owns its normalized calls until its follow-up pack completes.
    # Only the small receipt calculation crosses interpreters before first render.
    worker_file = str(Path(__file__).with_name("_pricing_worker.py").resolve())
    pools = []
    scans = []
    try:
        for shard in shards:
            if not shard:
                continue
            pool = InterpreterPoolExecutor(
                max_workers=1, initializer=all,
                initargs=(map(partial(run_path, run_name="_pricing_bootstrap"), (worker_file,)),),
            )
            pools.append(pool)
            scans.append(pool.submit(prepare_landing, ag.PRICING_CATALOG.models, ctx[1], ctx[2],
                                     str(path), cutoff, current, list(shard.items())))
        results = {key: row for scan in scans for key, row in scan.result().items()}
        jobs = [pool.submit(finish_landing) for pool in pools]
        return results, jobs
    finally:
        for pool in pools:
            pool.shutdown(wait=False)


def _plan_sessions(sources, cutoff):
    recent = ((cutoff.astimezone(timezone.utc) - timedelta(days=1)).isoformat(),
              (cutoff.date() - timedelta(days=1)).isoformat())
    plans = []
    total = 0
    for source in sources:
        markers = source.extract_session_markers(recent_since=recent)
        if markers is None or len({row[1] for row in markers}) != len(markers):
            raise _NeedsAggregation
        ids = {stored: marker[1] for stored, _, marker, include in markers if include}
        plans.append((source, ids))
        total += sum(ids.values())
    return plans, total


def _scan_all(plans, total, path, cutoff, current, ctx):
    if not total:
        raise _NeedsAggregation
    workers = min(3, os.cpu_count() or 1)
    parallel = (total >= ag._PARALLEL_MIN_EVENTS and workers > 1
                and getattr(concurrent.futures, "InterpreterPoolExecutor", None) is not None)
    if parallel:
        results, jobs = _parallel_scan(plans, workers, path, cutoff, current, ctx)
    else:
        jobs = []
        results = {(source.key, key): row for source, ids in plans if ids
                   for key, row in _scan(path, cutoff, current, (source, ids)).items()}
    selected = []
    for source, ids in plans:
        rows = (results[source.key, key] for key in ids)
        selected.extend(sorted(filter(None, rows), key=itemgetter("sort_key"), reverse=True))
    return _build_landing(selected, cutoff, current), jobs


def prewarm():
    """Overlap the local SQLite scan with ASGI initialization on a single-process launch."""
    from ..pricing import load_local_pricing

    load_local_pricing()
    _, sources = ag._resolve_usage_sources("all", ag.DEFAULT_SOURCE_REGISTRY)
    if len(sources) != len(ag._BUILTIN_STORE_SOURCES) or not all(s in ag._BUILTIN_STORE_SOURCES for s in sources):
        return
    cutoff, current = ag._time_range_cutoff("month")
    with ag._SESSION_CACHE_LOCK:
        read_landing(sources, cutoff, current, prewarming=True)


def read_landing(sources, cutoff, current, *, prewarming=False) -> _LandingResult:
    """Read a revision-guarded month, or let the caller use the full aggregator."""
    global _prepared, _preparing
    signature = ag._store_signature(sources)
    if (not signature or len({item[1] for item in signature}) != 1 or signature[0][2] is None
            or current.year < ag._MIN_PLAUSIBLE_USAGE_YEAR):
        return None
    if _prepared is not None:
        previous, ctx, saved, result = _prepared
        _prepared = None
        if (signature == previous and ctx == ag._session_entry_context()
                and current.date() == saved.date() and current.timestamp() >= saved.timestamp()):
            return result
    # The normal read path can render an existing monthly history directly.
    # It rechecks window membership and recalculates the projection at request time.
    revision_key = (signature, ag.PRICING_CATALOG, ag.PRICING_CATALOG.version, ag.timezone_name(current.tzinfo))
    matched = ag._find_matching_snapshot(revision_key, cutoff)
    if matched is not None and ag._MONTH_HISTORY_KEY in matched[1].rolling_ranges:
        return None
    path = Path(signature[0][1])
    stats = signature[0][2:]
    revision = hashlib.sha256(repr(stats).encode()).hexdigest()
    try:
        # Model discovery and the marker scan use independent read transactions.
        # Validate the shared revision after both, including any worker reads.
        with ThreadPoolExecutor(max_workers=1) as pool, store._usage_read_batch():
            markers = pool.submit(_plan_sessions, sources, cutoff)
            for source in sources:
                models = source.extract_used_models()
                if models is None:
                    return None
                ag.apply_used_model_rates({(ag._model_provider(name, source.provider), name) for name in models})
            ctx = ag._session_entry_context()
            cache = LandingCache(path, ag.PRICING_CATALOG, ctx[1], current.tzinfo, store_revision=revision)
            data = cache.load(current)
            write = None
            jobs = []
            if data is None:
                try:
                    data, jobs = _scan_all(*markers.result(), path, cutoff, current, ctx)
                except _NeedsAggregation:
                    # Hand off an unsupported month just like a successful scan.
                    # Unexpected worker or database errors remain retryable.
                    data = None
                else:
                    write = ag._LandingCacheWrite(path, stats, cache, data, current)
        if ag._store_signature(sources) == signature and ag._session_entry_context() == ctx:
            if jobs:
                _preparing = signature, ctx, jobs
            result = (data, write) if data is not None else None
            if prewarming:
                _prepared = signature, ctx, current, result
            return result
    except Exception:
        # Old schemas or an unavailable interpreter pool still have the normal read path.
        ag._LOGGER.debug("Monthly projection unavailable", exc_info=True)
    return None
