"""Server/auth hardening from issue #187 (upstream PR #98)."""

import io
import logging

import pytest

import app as app_module

AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
BAD_AUTH = {"Authorization": "Basic dGVzdC11c2VyOnR3cm9uZw=="}


def test_basic_auth_drains_bounded_body(monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "test-user")
    monkeypatch.setenv("APP_PASSWORD", "test-password")
    body = io.BytesIO(b"x" * 1024)
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/push-url",
        "CONTENT_LENGTH": "1024",
        "wsgi.input": body,
        "REMOTE_ADDR": "127.0.0.1",
        "HTTP_AUTHORIZATION": BAD_AUTH["Authorization"],
    }
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = headers

    middleware = app_module.BasicAuthMiddleware(
        lambda environ, start_response: pytest.fail("unauthorized request dispatched")
    )
    result = b"".join(middleware(environ, start_response))

    assert captured["status"] == "401 Unauthorized"
    assert ("Content-Length", "13") in captured["headers"]
    assert ("WWW-Authenticate", 'Basic realm="music-assistant-skill"') in captured[
        "headers"
    ]
    assert body.read() == b""
    assert result == b"Access denied"


def test_basic_auth_drains_only_up_to_64_kib(monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "test-user")
    monkeypatch.setenv("APP_PASSWORD", "test-password")
    body = io.BytesIO(b"x" * 65537)
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/push-url",
        "CONTENT_LENGTH": "65537",
        "wsgi.input": body,
        "HTTP_AUTHORIZATION": BAD_AUTH["Authorization"],
    }
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status
        captured["headers"] = headers

    middleware = app_module.BasicAuthMiddleware(
        lambda environ, start_response: pytest.fail("unauthorized request dispatched")
    )
    middleware(environ, start_response)

    assert captured["status"] == "401 Unauthorized"
    assert body.tell() == 65536
    assert body.read() == b"x"


def test_basic_auth_drains_chunked_body(monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "test-user")
    monkeypatch.setenv("APP_PASSWORD", "test-password")
    body = io.BytesIO(b"y" * 128)
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/push-url",
        "HTTP_TRANSFER_ENCODING": "chunked",
        "wsgi.input": body,
        "HTTP_AUTHORIZATION": BAD_AUTH["Authorization"],
    }
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status

    middleware = app_module.BasicAuthMiddleware(
        lambda environ, start_response: pytest.fail("unauthorized request dispatched")
    )
    middleware(environ, start_response)

    assert captured["status"] == "401 Unauthorized"
    assert body.read() == b""


@pytest.mark.parametrize("host", ["", "*", "0.0.0.0", "::"])
def test_waitress_listen_wildcard_dual_stack(host):
    assert app_module._waitress_listen(host, 5000, ipv6_available=True) == (
        "0.0.0.0:5000 [::]:5000"
    )
    assert app_module._waitress_listen(host, 5000, ipv6_available=False) == (
        "0.0.0.0:5000"
    )


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1:5000"),
        ("::1", "[::1]:5000"),
        ("[::1]", "[::1]:5000"),
    ],
)
def test_waitress_listen_explicit_host(host, expected):
    assert app_module._waitress_listen(host, 5000) == expected


def test_waitress_threads(monkeypatch):
    monkeypatch.delenv("WAITRESS_THREADS", raising=False)
    assert app_module._waitress_threads() == 8
    monkeypatch.setenv("WAITRESS_THREADS", "12")
    assert app_module._waitress_threads() == 12
    monkeypatch.setenv("WAITRESS_THREADS", "0")
    assert app_module._waitress_threads() == 1
    monkeypatch.setenv("WAITRESS_THREADS", "not-a-number")
    assert app_module._waitress_threads() == 8


def test_basic_auth_drain_tolerates_invalid_content_length(monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "test-user")
    monkeypatch.setenv("APP_PASSWORD", "test-password")
    body = io.BytesIO(b"x" * 64)
    environ = {
        "REQUEST_METHOD": "POST",
        "PATH_INFO": "/push-url",
        "CONTENT_LENGTH": "not-a-number",
        "wsgi.input": body,
        "HTTP_AUTHORIZATION": BAD_AUTH["Authorization"],
    }
    captured = {}

    def start_response(status, headers, exc_info=None):
        captured["status"] = status

    middleware = app_module.BasicAuthMiddleware(
        lambda environ, start_response: pytest.fail("unauthorized request dispatched")
    )
    assert middleware(environ, start_response) == [b"Access denied"]
    assert captured["status"] == "401 Unauthorized"
    assert body.tell() == 0


def test_server_host(monkeypatch):
    monkeypatch.delenv("HOST", raising=False)
    assert app_module._server_host() == "0.0.0.0"
    monkeypatch.setenv("HOST", "127.0.0.1")
    assert app_module._server_host() == "127.0.0.1"


def test_ipv6_available(monkeypatch):
    assert isinstance(app_module._ipv6_available(), bool)

    def _no_ipv6(*_args, **_kwargs):
        raise OSError("IPv6 unavailable")

    monkeypatch.setattr(app_module.socket, "socket", _no_ipv6)
    assert app_module._ipv6_available() is False


def test_waitress_listen_uses_ipv6_probe(monkeypatch):
    for available, expected in [
        (True, "0.0.0.0:5000 [::]:5000"),
        (False, "0.0.0.0:5000"),
    ]:
        monkeypatch.setattr(
            app_module, "_ipv6_available", lambda value=available: value
        )
        assert app_module._waitress_listen("0.0.0.0", 5000) == expected


def test_serve_runs_waitress_without_proxy_header_rewriting(monkeypatch):
    import waitress

    monkeypatch.delenv("FLASK_DEBUG", raising=False)
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "5001")
    monkeypatch.setenv("WAITRESS_THREADS", "4")
    captured = {}
    monkeypatch.setattr(
        waitress, "serve", lambda app, **kwargs: captured.update(app=app, **kwargs)
    )

    app_module._serve()

    assert captured == {
        "app": app_module.app.wsgi_app,
        "listen": "127.0.0.1:5001",
        "threads": 4,
        "clear_untrusted_proxy_headers": False,
    }


def test_serve_runs_flask_in_debug(monkeypatch):
    monkeypatch.setenv("FLASK_DEBUG", "1")
    monkeypatch.setenv("FLASK_RELOADER", "1")
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("PORT", "5002")
    captured = {}
    monkeypatch.setattr(app_module.app, "run", lambda **kwargs: captured.update(kwargs))

    app_module._serve()

    assert captured == {
        "debug": True,
        "use_reloader": True,
        "host": "127.0.0.1",
        "port": 5002,
    }


def test_api_logging_suppresses_latest_url_polls(client, caplog):
    with caplog.at_level(logging.INFO, logger="app"):
        assert client.get("/ma/latest-url", headers=AUTH).status_code == 404
        assert client.get("/alexa/latest-url", headers=AUTH).status_code == 404
        assert client.post("/ma/push-url", json={}, headers=AUTH).status_code == 400

    messages = caplog.messages
    assert not any("API GET /ma/latest-url" in msg for msg in messages)
    assert not any("API GET /alexa/latest-url" in msg for msg in messages)
    assert any("API POST /ma/push-url" in msg for msg in messages)
