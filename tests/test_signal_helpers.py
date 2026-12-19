"""SIGTERM/SIGINT must stop the setup children and then exit the process."""

import os
import signal

import pytest

import signal_helpers


@pytest.fixture(autouse=True)
def _not_pid_1(monkeypatch):
    """Never let a shutdown test reach a real os._exit when pytest is PID 1."""
    monkeypatch.setattr(signal_helpers.os, "getpid", lambda: 4242)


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


def test_shutdown_runs_cleanup_then_reraises_signal(monkeypatch):
    events = []
    monkeypatch.setattr(
        signal_helpers,
        "_shutdown_children",
        lambda procs, signum, frame: events.append("children"),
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

    signal_helpers._shutdown(
        lambda: {}, signal.SIGINT, None, on_shutdown=lambda: events.append("cleanup")
    )

    assert events == [
        "children",
        "cleanup",
        ("signal", signal.SIGINT, signal.SIG_DFL),
        ("kill", os.getpid(), signal.SIGINT),
    ]


def test_shutdown_cleanup_error_still_reraises_signal(monkeypatch):
    events = []
    monkeypatch.setattr(signal_helpers, "_shutdown_children", lambda *args: None)
    monkeypatch.setattr(signal_helpers.signal, "signal", lambda *args: None)
    monkeypatch.setattr(
        signal_helpers.os,
        "kill",
        lambda pid, signum: events.append(("kill", pid, signum)),
    )

    def failing_cleanup():
        raise RuntimeError("cleanup failed")

    signal_helpers._shutdown(
        lambda: {}, signal.SIGTERM, None, on_shutdown=failing_cleanup
    )

    assert events == [("kill", os.getpid(), signal.SIGTERM)]


def test_shutdown_exits_explicitly_as_pid_1(monkeypatch):
    class ExitCalled(Exception):
        pass

    events = []
    monkeypatch.setattr(signal_helpers.os, "getpid", lambda: 1)

    def fake_exit(status):
        events.append(("exit", status))
        raise ExitCalled

    monkeypatch.setattr(signal_helpers.os, "_exit", fake_exit)
    monkeypatch.setattr(
        signal_helpers,
        "_shutdown_children",
        lambda *args: events.append("children"),
    )
    monkeypatch.setattr(
        signal_helpers.signal, "signal", lambda *args: events.append("signal")
    )
    monkeypatch.setattr(signal_helpers.os, "kill", lambda *args: events.append("kill"))

    with pytest.raises(ExitCalled):
        signal_helpers._shutdown(lambda: {}, signal.SIGTERM, None)

    assert events == ["children", ("exit", 128 + signal.SIGTERM)]


def test_registered_handler_runs_shutdown(monkeypatch):
    installed = {}
    monkeypatch.setattr(
        signal_helpers.signal, "signal", lambda s, h: installed.__setitem__(s, h)
    )
    calls = []
    monkeypatch.setattr(
        signal_helpers,
        "_shutdown",
        lambda get_procs, signum, frame, on_shutdown=None: calls.append(
            (get_procs, signum, on_shutdown)
        ),
    )

    def get_procs():
        return {}

    def cleanup():
        return None

    signal_helpers.register_signal_handlers(get_procs, on_shutdown=cleanup)
    for signum in (signal.SIGINT, signal.SIGTERM):
        installed[signum](signum, None)

    assert calls == [
        (get_procs, signal.SIGINT, cleanup),
        (get_procs, signal.SIGTERM, cleanup),
    ]
