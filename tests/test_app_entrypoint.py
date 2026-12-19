"""The application entry point wires signal handling and deployment cleanup."""

import pytest

import app as app_module


def test_serve_registers_signal_handlers(monkeypatch):
    registered = {}
    monkeypatch.setattr(
        app_module,
        "register_signal_handlers",
        lambda get_procs, on_shutdown=None: registered.update(
            get_procs=get_procs, on_shutdown=on_shutdown
        ),
    )
    monkeypatch.setattr(app_module.app, "run", lambda **kwargs: None)

    class Manager:
        def stop(self):
            registered["stopped"] = True

    monkeypatch.setitem(app_module.app.extensions, "skill_deployment", Manager())

    app_module._serve()

    assert registered["get_procs"]() == {}
    registered["on_shutdown"]()
    assert registered["stopped"] is True


def test_serve_binds_host_and_port(monkeypatch):
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "8080")
    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    registered = {}
    monkeypatch.setattr(
        app_module,
        "register_signal_handlers",
        lambda get_procs, on_shutdown=None: registered.update(get_procs=get_procs),
    )
    run_kwargs = {}
    monkeypatch.setattr(
        app_module.app, "run", lambda **kwargs: run_kwargs.update(kwargs)
    )

    app_module._serve()

    assert run_kwargs == {
        "debug": False,
        "use_reloader": False,
        "host": "127.0.0.1",
        "port": 8080,
    }


def test_serve_stops_deployment_when_server_exits(monkeypatch):
    """The reloader's SIGTERM handler exits without the signal handler above."""
    monkeypatch.setattr(
        app_module, "register_signal_handlers", lambda *args, **kwargs: None
    )
    stopped = []

    class Manager:
        def stop(self):
            stopped.append(True)

    monkeypatch.setitem(app_module.app.extensions, "skill_deployment", Manager())

    def fake_run(**kwargs):
        raise SystemExit(0)

    monkeypatch.setattr(app_module.app, "run", fake_run)

    with pytest.raises(SystemExit):
        app_module._serve()

    assert stopped == [True]


def test_serve_uses_graceful_reloader(monkeypatch):
    monkeypatch.setenv("FLASK_DEBUG", "1")
    monkeypatch.setenv("FLASK_RELOADER", "1")
    monkeypatch.setattr(app_module, "register_signal_handlers", lambda *a, **k: None)
    options = {}
    monkeypatch.setattr(app_module.app, "run", lambda **kwargs: options.update(kwargs))
    app_module._serve()
    assert options["use_reloader"] is True
    assert options["reloader_type"] == "graceful"
