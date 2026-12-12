"""Browser launch waits for a successful health request from the new server."""

from __future__ import annotations

import threading
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from uvicorn import supervisors

import run as launcher


def test_browser_waits_for_listener_and_health(monkeypatch):
    elapsed = 0.0
    probes = []
    opened = []

    def wait(delay):
        nonlocal elapsed
        elapsed += delay
        return False

    def probe(host, port, timeout):
        probes.append((host, port, timeout, elapsed))
        return len(probes) == 4

    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", wait)
    monkeypatch.setattr(launcher, "monotonic", lambda: elapsed)
    monkeypatch.setattr(launcher, "_healthy", probe)
    monkeypatch.setattr(launcher.webbrowser, "open", opened.append)

    launcher._open_when_ready("::1", 8765, stop, listening=lambda: elapsed >= 0.1)

    assert [(host, port) for host, port, _, _ in probes] == [("::1", 8765)] * 4
    assert 0.1 <= probes[0][3] < 0.3
    assert 0 < probes[1][3] - probes[0][3] < 0.2
    assert opened == ["http://[::1]:8765"]


def test_browser_never_opens_if_health_deadline_expires(monkeypatch):
    elapsed = 0.0
    timeouts = []

    def wait(delay):
        nonlocal elapsed
        elapsed += delay
        return False

    def probe(_host, _port, timeout):
        timeouts.append(timeout)
        return False

    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", wait)
    monkeypatch.setattr(launcher, "monotonic", lambda: elapsed)
    monkeypatch.setattr(launcher, "_healthy", probe)
    monkeypatch.setattr(launcher.webbrowser, "open", lambda _url: pytest.fail("opened before readiness"))

    launcher._open_when_ready("127.0.0.1", 8765, stop, timeout=1.0)

    assert elapsed == pytest.approx(1.0)
    assert len(timeouts) > 3
    assert all(0 < timeout <= 0.25 for timeout in timeouts)


def test_browser_waiter_is_canceled_when_server_exits(monkeypatch):
    stop_at_exit = []

    class FailedServer:
        started = False

        def __init__(self, _config):
            pass

        def run(self):
            raise SystemExit(1)

    def start(host, port, stop, *, listening):
        assert (host, port) == ("127.0.0.1", 8765)
        assert not stop.is_set()
        assert not listening()
        stop_at_exit.append(stop)

    monkeypatch.setattr(launcher, "parse_args", lambda: SimpleNamespace(
        host="0.0.0.0", port=8765, no_reload=True, open=True,
    ))
    monkeypatch.setattr(launcher.uvicorn, "Server", FailedServer)
    monkeypatch.setattr(launcher, "_start_browser_waiter", start)

    with pytest.raises(SystemExit, match="1"):
        launcher.main()

    assert stop_at_exit and stop_at_exit[0].is_set()


@pytest.mark.parametrize("has_target", [False, True])
def test_multiworker_launch_uses_supported_uvicorn_signature(monkeypatch, has_target):
    listener = object()
    config = SimpleNamespace(should_reload=False, workers=2, bind_socket=lambda: nullcontext(listener))
    server = SimpleNamespace(run=lambda: pytest.fail("parent ran the server"))
    events = []

    def legacy(received_config, *, sockets, target):
        assert target is server.run
        return modern(received_config, sockets=sockets)

    def modern(received_config, *, sockets):
        assert received_config is config
        assert sockets == [listener]
        return SimpleNamespace(run=lambda: events.append("supervisor ran"))

    def start(host, port, stop):
        assert (host, port) == ("127.0.0.1", 8765)
        assert not stop.is_set()
        events.append("waiter started")

    monkeypatch.setattr(launcher.uvicorn, "Config", lambda *_args, **_kwargs: config)
    monkeypatch.setattr(launcher.uvicorn, "Server", lambda _config: server)
    monkeypatch.setattr(supervisors, "Multiprocess", legacy if has_target else modern)
    monkeypatch.setattr(launcher, "_start_browser_waiter", start)

    launcher._serve_with_browser("127.0.0.1", 8765, reload_enabled=False, display_host="127.0.0.1")

    assert events == ["waiter started", "supervisor ran"]
