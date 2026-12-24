"""Tests for the scoped /imageproxy/<hex> artwork proxy."""

import base64

import pytest

import app as app_module

IMAGE_ID = "0123456789abcdef"
MAX_BYTES = app_module._IMAGEPROXY_MAX_BYTES
AUTH_HEADERS = {
    "Authorization": "Basic "
    + base64.b64encode(b"test-user:test-password").decode("ascii")
}


@pytest.fixture(autouse=True)
def imageproxy_env(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.delenv("MA_IMAGE_BASE_URL", raising=False)
    monkeypatch.delattr(app_module._imageproxy_tls, "session", raising=False)


class _FakeUpstream:
    def __init__(self, status_code=200, headers=None, chunks=(), error=None):
        self.status_code = status_code
        self.headers = headers if headers is not None else {}
        self.chunks = chunks
        self.error = error
        self.iterated = False

    def __enter__(self):
        if self.error is not None:
            raise self.error
        return self

    def __exit__(self, *args):
        return False

    def iter_content(self, chunk_size=65536):
        self.iterated = True
        assert chunk_size == 65536
        yield from self.chunks


class _FakeSession:
    def __init__(self, upstream):
        self.upstream = upstream
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.upstream


def _install_session(monkeypatch, upstream):
    session = _FakeSession(upstream)
    monkeypatch.setattr(app_module._imageproxy_tls, "session", session, raising=False)
    return session


@pytest.mark.parametrize("enabled", ["false", "0", "", "maybe"])
def test_proxy_disabled_returns_404(client, monkeypatch, enabled):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", enabled)
    session = _install_session(
        monkeypatch,
        _FakeUpstream(headers={"Content-Type": "image/jpeg"}, chunks=[b"x"]),
    )
    resp = client.get(f"/imageproxy/{IMAGE_ID}", headers=AUTH_HEADERS)
    assert resp.status_code == 404
    assert session.calls == []


@pytest.mark.parametrize(
    "bad_id",
    ["short", "z" * 16, "a" * 15, "a" * 129, "../etc/passwd", "0123456789abcdef/../x"],
)
def test_proxy_rejects_invalid_ids(client, monkeypatch, bad_id):
    session = _install_session(monkeypatch, _FakeUpstream())
    resp = client.get(f"/imageproxy/{bad_id}", headers=AUTH_HEADERS)
    assert resp.status_code == 404
    assert session.calls == []


@pytest.mark.parametrize("ma_base", ["", "ftp://ma.local:8095", "ma.local:8095"])
def test_proxy_rejects_misconfigured_base_url(client, monkeypatch, ma_base):
    monkeypatch.setenv("MA_IMAGE_BASE_URL", ma_base)
    session = _install_session(monkeypatch, _FakeUpstream())
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 502
    assert b"misconfigured" in resp.data
    assert session.calls == []


@pytest.mark.parametrize(
    "raw_type,expected",
    [
        ("image/jpeg; charset=binary", "image/jpeg"),
        ("IMAGE/PNG", "image/png"),
        (" image/webp ", "image/webp"),
        ("image/gif", "image/gif"),
    ],
)
def test_proxy_sanitizes_allowed_content_type(client, monkeypatch, raw_type, expected):
    upstream = _FakeUpstream(
        headers={"Content-Type": raw_type, "Content-Length": "999"},
        chunks=[b"", b"abc"],
    )
    session = _install_session(monkeypatch, upstream)
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 200
    assert resp.data == b"abc"
    assert resp.headers["Content-Type"] == expected
    assert resp.headers["Cache-Control"] == "public, max-age=86400"
    # Upstream Content-Length is only forwarded for HEAD; GET uses the body size.
    assert resp.headers["Content-Length"] == "3"
    assert len(session.calls) == 1
    url, kwargs = session.calls[0]
    assert url == f"http://127.0.0.1:8095/imageproxy/{IMAGE_ID}"
    assert kwargs["timeout"] == 5
    assert kwargs["allow_redirects"] is False
    assert kwargs["stream"] is True
    assert kwargs["params"] == {}


@pytest.mark.parametrize(
    "raw_type",
    [
        "text/html",
        "text/plain; charset=utf-8",
        "image/svg+xml",
        "image/png\r\nX-Injected: 1",
        "",
    ],
)
def test_proxy_blocks_non_allowlisted_content_type(client, monkeypatch, raw_type):
    upstream = _FakeUpstream(headers={"Content-Type": raw_type}, chunks=[b"bad"])
    _install_session(monkeypatch, upstream)
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 502
    assert b"Invalid artwork content type" in resp.data
    assert not upstream.iterated


def test_proxy_missing_content_type_blocked(client, monkeypatch):
    _install_session(monkeypatch, _FakeUpstream(headers={}, chunks=[b"bad"]))
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 502


def test_proxy_forwards_only_validated_params(client, monkeypatch):
    monkeypatch.setenv("MA_IMAGE_BASE_URL", "https://ma.local:8095/")
    upstream = _FakeUpstream(headers={"Content-Type": "image/jpeg"}, chunks=[b"ok"])
    session = _install_session(monkeypatch, upstream)
    resp = client.get(
        f"/imageproxy/{IMAGE_ID}?size=000300&fmt=JPG&host=evil.example&extra=1"
    )
    assert resp.status_code == 200
    url, kwargs = session.calls[0]
    assert url == f"https://ma.local:8095/imageproxy/{IMAGE_ID}"
    assert kwargs["params"] == {"size": "300", "fmt": "jpg"}


@pytest.mark.parametrize("size", ["0", "2049", "-1", "abc", "²", "999999999999999999"])
def test_proxy_drops_invalid_size(client, monkeypatch, size):
    session = _install_session(
        monkeypatch,
        _FakeUpstream(headers={"Content-Type": "image/png"}, chunks=[b"ok"]),
    )
    resp = client.get(f"/imageproxy/{IMAGE_ID}?size={size}&fmt=PNG")
    assert resp.status_code == 200
    assert session.calls[0][1]["params"] == {"fmt": "png"}


def test_proxy_accepts_size_boundaries(client, monkeypatch):
    session = _install_session(
        monkeypatch,
        _FakeUpstream(headers={"Content-Type": "image/png"}, chunks=[b"ok"]),
    )
    for size in ["1", "2048"]:
        resp = client.get(f"/imageproxy/{IMAGE_ID}?size={size}")
        assert resp.status_code == 200
        assert session.calls[-1][1]["params"] == {"size": size}


@pytest.mark.parametrize("fmt", ["gif", "svg", "bmp"])
def test_proxy_drops_invalid_fmt(client, monkeypatch, fmt):
    session = _install_session(
        monkeypatch,
        _FakeUpstream(headers={"Content-Type": "image/png"}, chunks=[b"ok"]),
    )
    resp = client.get(f"/imageproxy/{IMAGE_ID}?fmt={fmt}")
    assert resp.status_code == 200
    assert session.calls[0][1]["params"] == {}


@pytest.mark.parametrize("status,expected", [(404, 404), (500, 502), (302, 502)])
def test_proxy_upstream_status(client, monkeypatch, status, expected):
    upstream = _FakeUpstream(status_code=status)
    _install_session(monkeypatch, upstream)
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == expected
    assert not upstream.iterated


def test_proxy_upstream_exception_returns_502(client, monkeypatch):
    _install_session(monkeypatch, _FakeUpstream(error=OSError("connection refused")))
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 502
    assert b"fetch failed" in resp.data


def test_proxy_head_does_not_read_body_and_copies_length(client, monkeypatch):
    upstream = _FakeUpstream(
        headers={"Content-Type": "image/webp", "Content-Length": "12345"},
        chunks=[b"must not be read"],
    )
    _install_session(monkeypatch, upstream)
    resp = client.head(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 200
    assert resp.data == b""
    assert resp.headers["Content-Type"] == "image/webp"
    assert not upstream.iterated
    assert (
        app_module._imageproxy_response_headers("image/webp", upstream.headers, "HEAD")[
            "Content-Length"
        ]
        == "12345"
    )


@pytest.mark.parametrize("length", ["", "not-a-number", "12\r\nX-Evil: 1", "-5"])
def test_proxy_head_ignores_unsafe_content_length(client, monkeypatch, length):
    upstream = _FakeUpstream(
        headers={"Content-Type": "image/gif", "Content-Length": length}
    )
    _install_session(monkeypatch, upstream)
    resp = client.head(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 200
    # Werkzeug fills in Content-Length: 0 for HEAD; no upstream value is reflected.
    assert resp.headers.get("Content-Length") in (None, "0")
    assert "X-Evil" not in resp.headers


def test_proxy_rejects_oversized_body(client, monkeypatch):
    upstream = _FakeUpstream(
        headers={"Content-Type": "image/jpeg"},
        chunks=[b"a" * (MAX_BYTES - 1), b"b" * 2],
    )
    _install_session(monkeypatch, upstream)
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 502
    assert b"too large" in resp.data


def test_proxy_allows_body_at_size_limit(client, monkeypatch):
    upstream = _FakeUpstream(
        headers={"Content-Type": "image/jpeg"},
        chunks=[b"a" * MAX_BYTES],
    )
    _install_session(monkeypatch, upstream)
    resp = client.get(f"/imageproxy/{IMAGE_ID}")
    assert resp.status_code == 200
    assert len(resp.data) == MAX_BYTES


def test_proxy_auth_bypass_scoped_to_enabled_and_valid_path(client, monkeypatch):
    # Valid proxy path needs no Basic auth while enabled; unrelated paths still do.
    _install_session(
        monkeypatch,
        _FakeUpstream(headers={"Content-Type": "image/png"}, chunks=[b"ok"]),
    )
    assert client.get(f"/imageproxy/{IMAGE_ID}").status_code == 200
    assert client.get("/status").status_code == 401
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "false")
    assert client.get(f"/imageproxy/{IMAGE_ID}").status_code == 401
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    assert client.post(f"/imageproxy/{IMAGE_ID}").status_code == 401


def test_imageproxy_session_is_cached_per_thread(monkeypatch):
    import requests

    created = []

    def make_session():
        session = object()
        created.append(session)
        return session

    monkeypatch.setattr(requests, "Session", make_session)
    first = app_module._imageproxy_session()
    second = app_module._imageproxy_session()
    assert first is second
    assert created == [first]


def test_helper_content_type_and_headers():
    assert app_module._imageproxy_content_type("image/jpeg; q=0.8") == "image/jpeg"
    assert app_module._imageproxy_content_type("image/svg+xml") is None
    assert app_module._imageproxy_content_type(None) is None
    assert app_module._imageproxy_response_headers(
        "image/png", {"Content-Length": "00042"}, "HEAD"
    ) == {
        "Content-Type": "image/png",
        "Cache-Control": "public, max-age=86400",
        "Content-Length": "42",
    }
    assert app_module._imageproxy_response_headers("image/png", {}, "GET") == {
        "Content-Type": "image/png",
        "Cache-Control": "public, max-age=86400",
    }
