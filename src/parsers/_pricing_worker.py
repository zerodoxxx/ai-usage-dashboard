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
