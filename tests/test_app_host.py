"""The Flask dev server binds to $HOST, defaulting to all interfaces."""

from app import _dev_server_host


def test_dev_server_host_defaults_to_all_interfaces(monkeypatch):
    monkeypatch.delenv("HOST", raising=False)
    assert _dev_server_host() == "0.0.0.0"


def test_dev_server_host_honours_host_env(monkeypatch):
    monkeypatch.setenv("HOST", "127.0.0.1")
    assert _dev_server_host() == "127.0.0.1"


def test_dev_server_host_treats_empty_host_as_unset(monkeypatch):
    monkeypatch.setenv("HOST", "")
    assert _dev_server_host() == "0.0.0.0"
