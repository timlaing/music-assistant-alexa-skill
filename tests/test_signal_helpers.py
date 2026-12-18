"""SIGTERM/SIGINT must stop the setup children and then exit the process."""

import os
import signal

import signal_helpers


def test_register_signal_handlers_installs_both_signals(monkeypatch):
    installed = {}
    monkeypatch.setattr(
        signal_helpers.signal, "signal", lambda s, h: installed.__setitem__(s, h)
    )

    signal_helpers.register_signal_handlers(lambda: {})

    assert set(installed) == {signal.SIGINT, signal.SIGTERM}


def test_shutdown_stops_children_then_reraises_signal(monkeypatch):
    def get_procs():
        return {}

    events = []
    monkeypatch.setattr(
        signal_helpers,
        "_shutdown_children",
        lambda procs, signum, frame: events.append(("children", procs, signum)),
    )
    monkeypatch.setattr(
        signal_helpers.signal,
        "signal",
        lambda signum, handler: events.append(("signal", signum, handler)),
    )
    monkeypatch.setattr(
        signal_helpers.os,
        "kill",
        lambda pid, signum: events.append(("kill", pid, signum)),
    )

    signal_helpers._shutdown(get_procs, signal.SIGTERM, None)

    assert events == [
        ("children", get_procs, signal.SIGTERM),
        ("signal", signal.SIGTERM, signal.SIG_DFL),
        ("kill", os.getpid(), signal.SIGTERM),
    ]


def test_registered_handler_runs_shutdown(monkeypatch):
    installed = {}
    monkeypatch.setattr(
        signal_helpers.signal, "signal", lambda s, h: installed.__setitem__(s, h)
    )
    calls = []
    monkeypatch.setattr(
        signal_helpers,
        "_shutdown",
        lambda get_procs, signum, frame: calls.append((get_procs, signum)),
    )

    def get_procs():
        return {}

    signal_helpers.register_signal_handlers(get_procs)
    for signum in (signal.SIGINT, signal.SIGTERM):
        installed[signum](signum, None)

    assert calls == [(get_procs, signal.SIGINT), (get_procs, signal.SIGTERM)]
