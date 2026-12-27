"""Isolated interpreter entry points for pricing stored usage sessions."""


if __name__ == "_pricing_bootstrap":
    # The launcher may be outside the checkout, so bootstrap before unpickling
    # any application callable or pricing values in the isolated interpreter.
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


_initialized = False


def initialize(entries, version, tz_name):
    from src.parsers import aggregator
    from src.timezones import local_timezone, timezone_name

    if timezone_name(local_timezone()) != tz_name:
        raise RuntimeError("Dashboard timezone changed during parallel pricing")
    aggregator.PRICING_CATALOG._entries = entries
    aggregator.PRICING_CATALOG._version = version


def price_chunk(entries, version, tz_name, task):
    from src.parsers import aggregator
    from src.usage_store import _read_usage_fingerprints

    global _initialized
    if not _initialized:
        initialize(entries, version, tz_name)
        _initialized = True

    source, targets = task
    fetched = aggregator._fetch_stale_sessions(source, targets)
    if fetched is None:
        raise RuntimeError("Stored sessions changed during parallel pricing")
    fingerprints = _read_usage_fingerprints(
        source.store_provider, [stored for _, stored in targets], db_path=targets[0][0][0],
    ) or {}
    sort_keys = {key: aggregator.session_sort_key(session) for key, session in fetched.items()}
    aggregator._merge_usage_sessions(list(fetched.values()))
    result = []
    for key, stored_id in targets:
        session = fetched[key]
        used = frozenset(aggregator._session_used_models(session))
        serialized = aggregator._serialize_extracted_session(session)
        events = serialized.get("usage_events")
        if isinstance(events, aggregator.CompactUsageEvents):
            events._pricing_catalog = None
        elif events:
            # A rare unsupported packed value takes the original serial path.
            raise ValueError("Events could not be packed")
        result.append((key, serialized, used, sort_keys[key], fingerprints.get(stored_id)))
    return result


# Private to one isolated interpreter. Raw source values never leave the worker.
_landing_calls = []


def prepare_landing(entries, version, tz_name, path, cutoff, current, tasks):
    from .landing import _scan
    import gc

    # No cycles are built while collecting ordinary calls. This interpreter
    # lives for a single scan and pack, so avoid repeatedly tracing every row.
    gc.disable()
    initialize(entries, version, tz_name)
    results = {}
    for source, targets in tasks:
        pending = {}
        rows = _scan(path, cutoff, current, (source, targets), pending)
        results.update(((source.key, stored_id), row) for stored_id, row in rows.items())
        _landing_calls.append((path, source, pending))
    return results


def finish_landing():
    from .landing_sessions import materialize
    from src.usage_store import _read_usage_fingerprints

    results = {}
    while _landing_calls:
        path, source, pending = _landing_calls.pop()
        fingerprints = _read_usage_fingerprints(source.store_provider, list(pending), db_path=path) or {}
        for stored_id, (session, calls) in pending.items():
            row = materialize(session, calls)
            if row is not None:
                serialized, used, sort_key = row
                serialized["usage_events"]._pricing_catalog = None
                results[path, source.key, session.id] = (serialized, used, sort_key, fingerprints.get(stored_id))
    return results
