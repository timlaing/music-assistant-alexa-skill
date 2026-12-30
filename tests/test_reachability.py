import ipaddress
import json
import socket
import time
from types import SimpleNamespace

import pytest
import reachability
import requests
import urllib3.exceptions
from reachability import Reachability, probe, targets
from shared_store import set_ma


@pytest.fixture(autouse=True)
def fixed_dns(monkeypatch):
    """Resolve every test host to one public address — no live DNS.

    probe() preflight-resolves each target and pins its request to that
    answer, so the tests must own the lookup instead of depending on the
    network being reachable.
    """
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
    monkeypatch.setattr(
        reachability.socket, "getaddrinfo", lambda *_args, **_kwargs: answer
    )


class Response:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self.body = body if body is not None else {"status": "ok"}
        self.headers = (
            headers if headers is not None else {"Content-Type": "audio/mpeg"}
        )

    def iter_content(self, _size):
        yield json.dumps(self.body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        pass


class Session:
    def __init__(self, response):
        self.response = response
        self.calls = []
        self.mounts = []

    def mount(self, prefix, adapter):
        self.mounts.append((prefix, adapter))

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


def test_skill_probe_checks_service_health_and_proxy_prefix():
    """Verify skill probe checks service health and proxy prefix."""
    session = Session(Response())
    result = probe("Skill", "https://example.com/ma-alexa-skill/", "skill", session)
    assert result["status"] == "reachable"
    assert session.calls[0][1] == "https://example.com/ma-alexa-skill/health"
    assert session.calls[0][2]["allow_redirects"] is False
    assert "headers" not in session.calls[0][2]


def test_skill_probe_keeps_the_http_status_when_json_is_malformed():
    """A body that arrived but does not parse keeps its HTTP status.

    Only transport and body-read failures must omit ``http_status``
    (issue #48 review); a response that was received and merely failed to
    decode is still worth showing in diagnostics (Sourcery review).
    """

    class Malformed(Response):
        def iter_content(self, _size):
            yield b'{"status": "ok"'

    malformed = Malformed()
    result = probe("Skill", "https://example.com/", "skill", Session(malformed))
    assert result["status"] == "failed"
    assert "unexpected response" in result["message"]
    assert result["http_status"] == 200  # the response itself was received


@pytest.mark.parametrize(
    "error,message",
    [
        (requests.exceptions.SSLError(), "TLS"),
        (requests.Timeout(), "timed out"),
        (requests.ConnectionError(), "DNS"),
    ],
)
def test_network_errors_reported_without_exception_text(error, message):
    """Verify network errors reported without exception text."""
    result = probe("Skill", "https://example.com/", "skill", Session(error))
    assert result["status"] == "failed"
    assert message in result["message"]


def test_wrong_route_and_audio_failure_are_not_green():
    """Verify wrong route and audio failure are not green."""
    assert (
        probe(
            "Skill",
            "https://example.com/",
            "skill",
            Session(Response(body={"other": True})),
        )["status"]
        == "warning"
    )
    assert (
        probe(
            "Audio",
            "https://example.com/track?secret=token",
            "audio",
            Session(Response(404)),
        )["status"]
        == "failed"
    )
    assert (
        probe("Host", "https://example.com/", "host", Session(Response(404)))["status"]
        == "warning"
    )
    assert (
        "secret"
        not in probe(
            "Audio",
            "https://example.com/track?secret=token",
            "audio",
            Session(Response()),
        )["url"]
    )


def test_actual_stream_url_uses_configured_public_base(monkeypatch):
    """Verify actual stream url uses configured public base."""
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    set_ma({"url": "http://ma.local:8097/flow/track.mp3"})
    assert targets()[-1][1] == "https://streams.example.com/music/flow/track.mp3"


def test_current_audio_target_reads_stream_url_key(monkeypatch):
    """Verify the streamUrl store key drives the current-audio target."""
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    set_ma(
        {
            "streamUrl": "http://ma.local:8097/flow/track.mp3",
            "url": "http://ma.local:8097/older/track.mp3",
        }
    )
    assert (
        "Current audio",
        "https://streams.example.com/music/flow/track.mp3",
        "audio",
    ) in targets()


def test_testaudio_target_follows_skill_host(monkeypatch):
    """Verify testaudio target follows skill host."""
    monkeypatch.setenv("SKILL_HOSTNAME", "https://example.com/ma-alexa-skill")
    assert (
        "Public audio delivery",
        "https://example.com/ma-alexa-skill",
        "testaudio",
    ) in targets()


def test_testaudio_probe_checks_content_type():
    """Verify testaudio probe checks content type."""
    ok = probe(
        "Public audio delivery",
        "https://example.com/ma-alexa-skill/",
        "testaudio",
        Session(Response()),
    )
    assert ok["status"] == "reachable"
    assert ok["kind"] == "testaudio"
    assert ok["url"] == "https://example.com/ma-alexa-skill/test-audio.mp3"
    wrong_type = probe(
        "Public audio delivery",
        "https://example.com/",
        "testaudio",
        Session(Response(headers={"Content-Type": "text/html"})),
    )
    assert wrong_type["status"] == "warning"
    missing = probe(
        "Public audio delivery",
        "https://example.com/",
        "testaudio",
        Session(Response(404)),
    )
    assert missing["status"] == "failed"


def test_testaudio_html_embeds_player():
    """Verify testaudio html embeds player."""
    from reachability import html

    rendered = html(
        {
            "checks": [
                {
                    "label": "Public audio delivery",
                    "kind": "testaudio",
                    "status": "reachable",
                    "message": "ok",
                    "url": "https://example.com/test-audio.mp3",
                }
            ],
            "checking": False,
            "perspective": "p",
        }
    )
    assert "<audio controls" in rendered
    assert 'src="https://example.com/test-audio.mp3"' in rendered


def test_testaudio_probe_streams_get_and_requires_data():
    """Verify testaudio probe streams get and requires data."""
    session = Session(Response())
    ok = probe("Public audio delivery", "https://example.com/", "testaudio", session)
    assert session.calls[0][0] == "GET"
    assert ok["status"] == "reachable"

    class EmptyAudio(Response):
        def iter_content(self, _size):
            return iter(())

    empty = probe(
        "Public audio delivery",
        "https://example.com/",
        "testaudio",
        Session(EmptyAudio()),
    )
    assert empty["status"] == "failed"

    no_content = probe(
        "Public audio delivery",
        "https://example.com/",
        "testaudio",
        Session(Response(204)),
    )
    assert no_content["status"] == "failed"

    audio_session = Session(Response())
    probe(
        "Current audio",
        "https://streams.example.com/track.mp3",
        "audio",
        audio_session,
    )
    assert audio_session.calls[0][0] == "GET"
    assert audio_session.calls[0][2]["headers"] == {"Range": "bytes=0-4095"}


def test_checks_cached_and_status_does_not_block(monkeypatch):
    """Verify checks cached and status does not block."""
    import reachability

    class FakeSession(Session):
        def __init__(self):
            super().__init__(Response())

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    monkeypatch.setattr(reachability.requests, "Session", FakeSession)
    monkeypatch.setenv("SKILL_HOSTNAME", "https://example.com/")
    checker = Reachability()
    checker.snapshot()
    checker.thread.join(2)
    result = checker.snapshot()
    assert result["checked_at"]
    assert len(result["checks"]) == 3
    old_thread = checker.thread
    checker.snapshot()
    assert checker.thread is old_thread


def test_status_html_preserves_markup_and_escapes_values():
    """Verify status html preserves markup and escapes values."""
    from markupsafe import escape

    from reachability import diagnostics, html

    result = {
        "checks": [{"label": "<script>", "status": "failed", "message": "Failed"}],
        "checking": False,
        "perspective": "<img src=x>",
    }
    rendered = html(result)
    assert "&lt;script&gt;" in rendered  # row title is escaped
    assert "&lt;div" not in rendered  # markup stays intact
    diag = str(escape(diagnostics(result)))
    assert "&lt;img" in diag  # perspective is escaped at render time
    assert "&lt;div" not in diag


def test_summary_readiness_states():
    """Verify summary readiness states."""
    from reachability import summary

    base = {"checked_at": 1.0, "checking": False, "checks": [], "perspective": "p"}
    ready = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "reachable", "message": "ok"},
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
        ],
    )
    state = summary(ready)
    assert state["kind"] == "good"
    assert state["title"] == "Service is ready for an Echo test"
    failing = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "failed", "message": "DNS"},
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
        ],
    )
    assert summary(failing)["kind"] == "error"
    assert "1 of 2" in summary(failing)["description"]
    split_horizon = dict(
        base,
        checks=[
            {
                "label": "Skill endpoint",
                "status": "warning",
                "message": "ok",
                "note": "Resolves internally (LAN) — this check does not test the public/Echo path",
            },
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
        ],
    )
    assert summary(split_horizon)["kind"] == "error"  # never a false green
    unconfigured = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "unconfigured", "message": "n/a"},
            {
                "label": "Public audio delivery",
                "status": "unconfigured",
                "message": "n/a",
            },
        ],
    )
    assert summary(unconfigured)["kind"] == "warning"
    checking = dict(base, checked_at=None, checking=True, checks=[])
    assert summary(checking)["kind"] == "neutral"


@pytest.mark.parametrize(
    "stream,url",
    [
        ("http://streams.example.com", "http://ma.local/track"),
        ("https://streams.example.com", "file:///private/track"),
        ("https://streams.example.com", {"invalid": "type"}),
    ],
)
def test_invalid_rewrite_still_reports_failed_audio_check(
    client, monkeypatch, stream, url
):
    """Verify invalid rewrite still reports failed audio check."""
    import reachability
    from app import app
    from test_skill_deployment import AUTH

    class FakeSession(Session):
        def __init__(self):
            super().__init__(Response())

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    monkeypatch.setenv("MA_HOSTNAME", stream)
    set_ma({"url": url})
    monkeypatch.setattr(reachability.requests, "Session", FakeSession)
    app.extensions["reachability"] = Reachability()
    assert client.get("/status/urls", headers=AUTH).status_code == 200
    app.extensions["reachability"].thread.join(2)
    response = client.get("/status/urls", headers=AUTH)
    assert response.status_code == 200
    audio = response.json["checks"][-1]
    assert audio["label"] == "Current audio"
    assert audio["status"] == "failed"
    assert "Invalid HTTPS URL" in audio["message"]


@pytest.mark.parametrize(
    ("kind", "expected"),
    [
        ("host", "reachable"),
        ("skill", "failed"),
        ("audio", "failed"),
        ("testaudio", "failed"),
    ],
)
def test_method_not_allowed_is_success_only_for_stream_host(kind, expected):
    """Verify method not allowed is success only for stream host."""
    session = Session(Response(405))
    result = probe("Check", "https://example.com/", kind, session)
    assert result["status"] == expected
    assert result["http_status"] == 405
    if kind == "host":
        assert session.calls[0][0] == "HEAD"
        assert "HEAD not supported" in result["message"]


# --- resolution views: pushed-URL guard + split-horizon note (issue #49) -----


def _audio_probe_with_views(monkeypatch, local_view, public_view, kind="audio"):
    """Probe a target with stubbed local and DoH resolution."""
    import reachability

    monkeypatch.setattr(reachability, "_resolved_addresses", lambda _host: local_view)
    monkeypatch.setattr(reachability, "_public_addresses", lambda _host: public_view)
    session = Session(Response())
    result = probe(
        "Current audio", "https://streams.example/music/track.mp3", kind, session
    )
    return result, session


def test_audio_probe_allows_split_dns_public_view(monkeypatch):
    """A privately-resolving host with a public DNS view still gets probed."""
    result, session = _audio_probe_with_views(
        monkeypatch,
        {ipaddress.ip_address("10.0.0.5")},
        {ipaddress.ip_address("93.184.216.34")},
    )
    assert session.calls
    # Issue #48: the audio row reads real bytes via a range GET, and issue
    # #49 still requires the split-horizon pass to stay yellow.
    assert session.calls[0][0] == "GET"
    assert session.calls[0][2]["headers"] == {"Range": "bytes=0-4095"}
    assert result["status"] == "warning"
    assert result["note"] == (
        "Resolves internally (LAN) — this check does not test the public/Echo path"
    )


def test_skill_probe_warns_when_only_the_local_view_is_private(monkeypatch):
    """The split-horizon note applies to every kind, not just stream URLs."""
    result, session = _audio_probe_with_views(
        monkeypatch,
        {ipaddress.ip_address("192.168.1.10")},
        {ipaddress.ip_address("93.184.216.34")},
        kind="skill",
    )
    assert result["status"] == "warning"
    assert "Resolves internally (LAN)" in result["note"]
    assert session.calls  # probing continues — only the plain pass is denied


def test_public_local_resolution_passes_plainly_without_doh(monkeypatch):
    """A host that resolves publicly locally is a plain pass; no DoH query."""
    import reachability

    def _no_doh(_host):
        pytest.fail("public local resolution must never trigger a DoH query")

    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {ipaddress.ip_address("93.184.216.34")},
    )
    monkeypatch.setattr(reachability, "_public_addresses", _no_doh)
    result = probe("Skill", "https://example.com/", "skill", Session(Response()))
    assert result["status"] == "reachable"
    assert "note" not in result


def test_audio_probe_refuses_internal_only_stream_url(monkeypatch):
    """A host private on both views never receives a request from this add-on."""
    result, session = _audio_probe_with_views(
        monkeypatch, {ipaddress.ip_address("10.0.0.5")}, set()
    )
    assert result["status"] == "warning"
    assert "private or internal" in result["message"]
    assert session.calls == []


def test_audio_probe_proceeds_when_doh_unavailable(monkeypatch):
    """An unreachable resolver degrades to probing, never to blocking."""
    result, session = _audio_probe_with_views(
        monkeypatch, {ipaddress.ip_address("10.0.0.5")}, None
    )
    assert result["status"] == "reachable"
    assert "note" not in result
    assert session.calls


def test_split_horizon_note_renders_as_warning_not_green():
    """The note renders in the row and diagnostics; the pill is not green."""
    from reachability import diagnostics, html

    result = {
        "checks": [
            {
                "label": "Skill endpoint",
                "status": "warning",
                "message": "HTTPS reachable; add-on health confirmed",
                "note": "Resolves internally (LAN) — this check does not test the public/Echo path",
                "url": "https://example.com/ma-alexa-skill/health",
            }
        ],
        "checking": False,
        "perspective": "p",
    }
    rendered = html(result)
    assert "ma-state ma-warning" in rendered  # yellow pill, not success
    assert "ma-state ma-ok" not in rendered
    assert "Resolves internally (LAN)" in rendered
    assert "[Resolves internally (LAN)" in diagnostics(result)


# --- Current audio: range-limited byte delivery (issue #48; #190) -----------


class SequenceSession(Session):
    """Session returning a different response per call (e.g. GET then HEAD)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []
        self.mounts = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


class EmptyAudio(Response):
    def iter_content(self, _size):
        return iter(())


def test_audio_probe_reports_bytes_it_received():
    """The audio row is green only after real audio bytes arrive."""
    session = Session(Response())
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3?token=secret",
        "audio",
        session,
    )
    method, url, kwargs = session.calls[0]
    assert method == "GET"
    assert kwargs["headers"] == {"Range": "bytes=0-4095"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["stream"] is True  # never buffer the one-shot body eagerly
    assert url.endswith("/music/track.mp3?token=secret")  # live token preserved
    assert result["status"] == "reachable"
    delivered = len(json.dumps({"status": "ok"}).encode())  # the fixture body
    assert f"{delivered} bytes of audio/mpeg" in result["message"]
    assert "secret" not in result["url"]  # query still stripped for display


def test_audio_probe_fails_when_no_bytes_are_delivered():
    """A 200/206 that delivers nothing is a failure, not a green row."""
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        Session(EmptyAudio()),
    )
    assert result["status"] == "failed"
    assert "delivered no data" in result["message"]


def test_audio_probe_warns_on_non_audio_content_type():
    """Bytes that are not audio stay visible as a warning."""

    class CountingHtml(Response):
        def __init__(self):
            super().__init__(headers={"Content-Type": "text/html"})
            self.consumed = 0

        def iter_content(self, _size):
            self.consumed += 1
            yield json.dumps({"status": "ok"}).encode()

    counted = CountingHtml()
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        Session(counted),
    )
    assert result["status"] == "warning"
    assert "not audio" in result["message"]
    assert counted.consumed == 1  # the body was read before it was judged


def test_audio_probe_fails_when_a_non_audio_response_delivers_no_bytes():
    """Headers cannot make an empty delivery pass: no bytes is a failure.

    A classifier that warns from the Content-Type alone never needs the
    body, so a response that sends nothing would pass as a warning; the
    row must fail on the missing bytes whatever the headers claim
    (Sourcery review).
    """
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        Session(EmptyAudio(headers={"Content-Type": "text/html"})),
    )
    assert result["status"] == "failed"
    assert "delivered no data" in result["message"]


@pytest.mark.parametrize("code", [406, 416, 501])
def test_audio_probe_falls_back_to_head_when_range_unsupported(code):
    """Rejected range requests fall back to the previous HEAD probe."""
    session = SequenceSession(Response(code), Response(200))
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert session.calls[0][0] == "GET"
    assert session.calls[0][2]["headers"] == {"Range": "bytes=0-4095"}
    fallback_method, _url, fallback_kwargs = session.calls[1]
    assert fallback_method == "HEAD"
    assert "headers" not in fallback_kwargs  # plain HEAD, no Range
    # A HEAD cannot prove byte delivery, so a refused range request keeps the
    # row yellow rather than green.
    assert result["status"] == "warning"
    assert result["http_status"] == 200
    assert "not verified" in result["message"]


def test_audio_probe_fallback_failure_reports_no_stale_status():
    """A failed HEAD fallback must not keep the ranged GET's HTTP code."""
    session = SequenceSession(Response(416), requests.Timeout())
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "failed"
    assert "http_status" not in result  # no stale 416 beside a timeout


def test_audio_probe_fallback_still_reports_head_failure():
    """The HEAD fallback keeps the old failure classification too."""
    session = SequenceSession(Response(416), Response(404))
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "failed"
    assert result["http_status"] == 404


def test_audio_probe_fallback_head_fits_the_remaining_budget(monkeypatch):
    """The fallback HEAD rescales its timeouts to the budget left."""
    monkeypatch.setattr(reachability, "_FAILOVER_BUDGET_SECONDS", 4.0)
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {ipaddress.ip_address("93.184.216.34")},
    )
    # Each clock call advances 1s: the ranged GET starts with 3s of the 4s
    # budget and the fallback HEAD with 2s, so reusing the GET's larger
    # timeouts would overrun what is left (Sourcery review).
    monkeypatch.setattr(reachability, "time", SteppingTime(step=1.0))
    session = SequenceSession(Response(416), Response(200))
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert session.calls[1][0] == "HEAD"
    assert "headers" not in session.calls[1][2]  # plain HEAD, no Range
    connect, read = session.calls[1][2]["timeout"]
    assert connect > 0  # a degenerate (0, 0) timeout would fit any budget
    assert read > 0
    assert connect + read <= 2.0
    assert result["status"] == "warning"
    assert "not verified" in result["message"]


def test_audio_probe_fallback_retries_the_remaining_addresses(monkeypatch):
    """A refused range falls back through the same address failover."""
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("1.1.1.1"),
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
        },
    )
    # The first address refuses the range, its own HEAD fallback cannot
    # connect, and the next validated address must still get its turn
    # instead of failing the probe outright (Sourcery review).
    session = SequenceSession(Response(406), requests.ConnectionError(), Response(200))
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "warning"
    assert [call[0] for call in session.calls] == ["GET", "HEAD", "HEAD"]
    assert "headers" not in session.calls[1][2]
    assert "headers" not in session.calls[2][2]
    # Each attempt is pinned to the address it was meant to reach: the
    # refusing address keeps its own HEAD, then the connection failure
    # there advances the pin to the next validated address (Sourcery
    # review).
    assert [adapter.address for _prefix, adapter in session.mounts] == [
        "1.1.1.1",
        "1.1.1.1",
        "8.8.8.8",
    ]
    assert "not verified" in result["message"]


def test_audio_probe_416_on_an_empty_stream_fails_without_a_fallback():
    """416 with Content-Range bytes */0 is an empty resource, not a proxy.

    For bytes=0-4095 an unsatisfiable range means the representation has
    no bytes at all (RFC 7233), so the check must fail as no-data instead
    of falling back to a HEAD that turns it into an inconclusive warning
    (Sourcery review).
    """
    empty = Response(
        416, headers={"Content-Range": "bytes */0", "Content-Type": "audio/mpeg"}
    )
    session = SequenceSession(empty)
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "failed"
    assert result["http_status"] == 416
    assert "empty resource" in result["message"]
    assert len(session.calls) == 1  # no HEAD fallback for an empty resource


def test_audio_probe_never_re_sends_an_ambiguous_ranged_get(monkeypatch):
    """An ambiguous connection error must not trigger a second ranged GET.

    A connection error does not say whether the request reached the
    server: re-sending a range-limited GET could hit the audio URL twice
    or start a second session, so it is sent exactly once and its failure
    is classified instead of retried (Sourcery review; issue #190 keeps
    this guard on non-one-shot URLs while one-shot MA streams use HEAD).
    """
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
        },
    )
    session = SequenceSession(requests.ConnectionError())
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "failed"
    assert [call[0] for call in session.calls] == ["GET"]  # no second send
    assert session.calls[0][2]["headers"] == {"Range": "bytes=0-4095"}


def test_audio_probe_advances_past_a_connection_never_opened(monkeypatch):
    """Only ambiguous failures are one-shot: a connection that never
    opened cannot have reached the stream URL, so the next validated
    address still gets its turn instead of failing the audio check while
    a reachable address waits (Sourcery review).
    """
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
        },
    )
    refused = requests.ConnectionError(
        urllib3.exceptions.NewConnectionError(None, "connection refused")
    )
    session = SequenceSession(refused, Response())
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "reachable"
    assert len(session.calls) == 2  # the second validated address was tried
    assert session.calls[1][0] == "GET"
    assert session.calls[1][2]["headers"] == {"Range": "bytes=0-4095"}
    # The failover pinned the second request to the next sorted address —
    # retrying the refused first one would still pass with this fixture.
    pinned = [adapter.address for _prefix, adapter in session.mounts]
    assert pinned == ["8.8.8.8", "93.184.216.34"]


def test_audio_probe_reports_a_stalled_read_as_a_timeout():
    """A streamed read timeout must not read as a connection failure.

    requests wraps the read-inactivity timeout of a streamed body in
    ConnectionError, which probe()'s generic branch would report as
    "DNS lookup or connection failed" (Sourcery review).
    """

    class Stalled(Response):
        def iter_content(self, _size):
            yield b""  # the stream opens, then goes silent
            raise requests.ConnectionError(
                urllib3.exceptions.ReadTimeoutError(
                    None,
                    "https://streams.example.com/music/track.mp3",
                    "read timed out",
                )
            )

    stalled = Stalled()
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        Session(stalled),
    )
    assert result["status"] == "failed"
    assert "timed out" in result["message"]


def test_audio_probe_does_not_follow_redirects():
    """Redirect behaviour is unchanged: a 3xx still fails the row."""
    session = Session(Response(302))
    result = probe(
        "Current audio",
        "https://streams.example.com/music/track.mp3",
        "audio",
        session,
    )
    assert result["status"] == "failed"
    assert result["http_status"] == 302
    assert len(session.calls) == 1  # no fallback, no redirect follow
    assert session.calls[0][2]["allow_redirects"] is False


# --- Current audio: one-shot MA streams use HEAD (issue #190) ---------------


class NoBody(Response):
    def iter_content(self, _size):
        pytest.fail("a one-shot stream probe must never read a response body")


@pytest.mark.parametrize(
    "url",
    [
        "https://streams.example.com/flow/session/queue/item/Echo.mp3?token=secret",
        "https://streams.example.com/single/session/queue/item/Echo.mp3",
        "https://streams.example.com/source/session/line-in/Echo.mp3",
        "https://streams.example.com/pluginsource/session/source/Echo.mp3",
        "https://streams.example.com/announcement/session/Echo.mp3",
    ],
)
def test_one_shot_audio_urls_are_probed_with_head(url):
    """A one-shot MA stream must never receive a ranged GET during status checks.

    Even a 4 KiB GET opens a fresh flow session and makes MA reset the active
    Echo's stream; HEAD answers 200 on MA and nginx without consuming a
    session (issue #190). Issue #48's byte verification stays on non-one-shot
    URLs and the test-audio route.
    """
    session = Session(NoBody())
    result = probe("Current audio", url, "audio", session)
    assert len(session.calls) == 1
    method, requested, kwargs = session.calls[0]
    assert method == "HEAD"
    assert requested == url
    assert "headers" not in kwargs  # no Range header
    assert kwargs["stream"] is True
    assert kwargs["allow_redirects"] is False
    assert result["status"] == "reachable"
    assert result["http_status"] == 200
    assert "one-shot" in result["message"]
    assert "secret" not in result["url"]


@pytest.mark.parametrize("code", [302, 404, 405])
def test_one_shot_head_failure_is_classified(code):
    """A failed HEAD on a one-shot stream still reports its status."""
    session = Session(NoBody(code))
    result = probe(
        "Current audio",
        "https://streams.example.com/flow/session/queue/item/Echo.mp3",
        "audio",
        session,
    )
    assert [call[0] for call in session.calls] == ["HEAD"]
    assert result["status"] == "failed"
    assert result["http_status"] == code


def test_one_shot_head_failover_retries_an_ambiguous_connection_error(monkeypatch):
    """HEAD is repeatable, so failover can still try the next address."""
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
        },
    )
    session = SequenceSession(requests.ConnectionError(), NoBody())
    result = probe(
        "Current audio",
        "https://streams.example.com/flow/session/queue/item/Echo.mp3",
        "audio",
        session,
    )
    assert [call[0] for call in session.calls] == ["HEAD", "HEAD"]
    assert result["status"] == "reachable"
    assert [adapter.address for _prefix, adapter in session.mounts] == [
        "8.8.8.8",
        "93.184.216.34",
    ]


def test_non_one_shot_segment_name_still_gets_byte_verification():
    """Only exact MA stream path segments switch to HEAD."""
    session = Session(Response())
    result = probe(
        "Current audio",
        "https://streams.example.com/music/my-flow-file/track.mp3",
        "audio",
        session,
    )
    assert session.calls[0][0] == "GET"
    assert session.calls[0][2]["headers"] == {"Range": "bytes=0-4095"}
    assert result["status"] == "reachable"
    assert "bytes of audio/mpeg" in result["message"]


def test_status_urls_probes_the_active_flow_stream_with_head(client, monkeypatch):
    """The add-on status poller never GETs a live /flow/ stream URL."""
    from app import app
    from test_skill_deployment import AUTH

    calls = []

    class RecordingSession(Session):
        def __init__(self):
            super().__init__(None)
            calls.append(self)

        def request(self, method, url, **kwargs):
            if url.endswith("/health"):
                self.response = Response()
            elif url.endswith("/test-audio.mp3"):
                self.response = Response(headers={"Content-Type": "audio/mpeg"})
            else:
                self.response = NoBody()
            return super().request(method, url, **kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com")
    set_ma(
        {
            "streamUrl": "http://ma.local:8097/flow/session/queue/item/Echo.mp3",
            "playerId": "Echo",
        }
    )
    monkeypatch.setattr(reachability.requests, "Session", RecordingSession)
    app.extensions["reachability"] = Reachability()
    assert client.get("/status/urls", headers=AUTH).status_code == 200
    app.extensions["reachability"].thread.join(2)
    response = client.get("/status/urls", headers=AUTH)
    assert response.status_code == 200
    audio = response.json["checks"][-1]
    assert audio["label"] == "Current audio"
    assert audio["status"] == "reachable"
    assert audio["http_status"] == 200
    flow_calls = [
        call for session in calls for call in session.calls if "/flow/" in call[1]
    ]
    assert len(flow_calls) == 1
    assert flow_calls[0][0] == "HEAD"
    assert "headers" not in flow_calls[0][2]


def test_public_addresses_reads_doh_answers_and_falls_back(monkeypatch):
    """DoH answers are parsed per record type; a failing resolver moves on."""
    import reachability

    queries = []

    class DohResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class DohSession:
        def __init__(self, fail):
            self.fail = fail

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def get(self, endpoint, params=None, **_kwargs):
            queries.append((endpoint, params["type"]))
            if self.fail:
                raise requests.ConnectionError()
            answers = (
                [{"data": "93.184.216.34"}]
                if params["type"] == "A"
                else [{"data": "2606:2800:220:1:248:1893:25c8:1946"}]
            )
            return DohResponse({"Status": 0, "Answer": answers})

    monkeypatch.setattr(reachability.requests, "Session", lambda: DohSession(fail=True))
    assert reachability._public_addresses("streams.example") is None
    assert queries[-1][0] == reachability._DOH_ENDPOINTS[-1]  # fell back to Google

    monkeypatch.setattr(reachability.requests, "Session", lambda: DohSession(False))
    assert reachability._public_addresses("streams.example") == {
        ipaddress.ip_address("93.184.216.34"),
        ipaddress.ip_address("2606:2800:220:1:248:1893:25c8:1946"),
    }


def test_doh_malformed_payload_is_treated_as_resolver_failure(monkeypatch):
    """A non-object JSON answer fails that resolver and falls back."""
    import reachability

    class DohResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class DohSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def get(self, endpoint, params=None, **_kwargs):
            if endpoint == reachability._DOH_ENDPOINTS[0]:
                return DohResponse(["not", "an", "object"])  # malformed
            answers = [{"data": "93.184.216.34"}] if params["type"] == "A" else []
            return DohResponse({"Status": 0, "Answer": answers})

    monkeypatch.setattr(reachability.requests, "Session", lambda: DohSession())
    # The first resolver answers with malformed JSON; the probe must treat it
    # as a failure and use the second resolver's valid answer instead of
    # raising AttributeError and aborting the check run.
    assert reachability._public_addresses("streams.example") == {
        ipaddress.ip_address("93.184.216.34")
    }


def test_doh_malformed_answer_is_treated_as_resolver_failure(monkeypatch):
    """A non-list Answer field fails that resolver and falls back."""
    import reachability

    class DohResponse:
        def __init__(self, payload):
            self.payload = payload

        def json(self):
            return self.payload

    class DohSession:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            pass

        def get(self, endpoint, params=None, **_kwargs):
            if endpoint == reachability._DOH_ENDPOINTS[0]:
                return DohResponse({"Status": 0, "Answer": "not-a-list"})
            answers = [{"data": "93.184.216.34"}] if params["type"] == "A" else []
            return DohResponse({"Status": 0, "Answer": answers})

    monkeypatch.setattr(reachability.requests, "Session", lambda: DohSession())
    assert reachability._public_addresses("streams.example") == {
        ipaddress.ip_address("93.184.216.34")
    }


def test_lan_only_names_never_reach_public_resolvers(monkeypatch):
    """An internal-only hostname is not sent to Cloudflare/Google DoH."""
    import reachability

    def _no_doh(_host):
        pytest.fail("LAN-only names must never trigger a DoH query")

    private = {ipaddress.ip_address("192.168.1.10")}
    monkeypatch.setattr(reachability, "_public_addresses", _no_doh)
    monkeypatch.setattr(reachability, "_resolved_addresses", lambda _host: private)
    # .local/.lan/single-label names and private IP literals all skip DoH and
    # record an empty public view (a definitive "none"), never None.
    for hostname in (
        "homeassistant.local",
        "music-assistant",
        "haos.lan.",
        "192.168.1.50",
    ):
        local, public = reachability._resolution_views(hostname)
        assert local == private
        assert public == set()  # no DoH query; a definitive "no public view"


def test_resolution_views_are_cached_per_run(monkeypatch):
    """Checks sharing a hostname resolve it once, not once each."""
    import reachability

    local_lookups = []
    doh_lookups = []

    def _local(host):
        local_lookups.append(host)
        return {ipaddress.ip_address("10.0.0.5")}

    def _doh(host):
        doh_lookups.append(host)
        return {ipaddress.ip_address("93.184.216.34")}

    monkeypatch.setattr(reachability, "_resolved_addresses", _local)
    monkeypatch.setattr(reachability, "_public_addresses", _doh)
    cache = {}
    first = reachability._resolution_views("streams.example", cache)
    second = reachability._resolution_views("streams.example", cache)
    assert first == second
    assert doh_lookups == ["streams.example"]  # one DoH query
    assert local_lookups == ["streams.example"]  # and one local lookup


def test_audio_probe_blocks_lan_only_host_without_doh(monkeypatch):
    """A LAN-only audio host is blocked without ever querying public DNS."""
    import reachability

    def _no_doh(_host):
        pytest.fail("LAN-only names must never trigger a DoH query")

    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {ipaddress.ip_address("192.168.1.10")},
    )
    monkeypatch.setattr(reachability, "_public_addresses", _no_doh)
    session = Session(Response())
    result = probe("Current audio", "https://hass.local/track.mp3", "audio", session)
    assert result["status"] == "warning"
    assert "private or internal" in result["message"]
    assert session.calls == []  # never probed, and no DoH query


def test_resolved_addresses_bounds_a_stalled_resolver(monkeypatch):
    """A stalled system resolver times out instead of hanging the check."""
    import reachability

    def _stall(*_args, **_kwargs):
        time.sleep(reachability._DNS_TIMEOUT_SECONDS + 0.3)
        raise OSError("simulated resolver stall")

    monkeypatch.setattr(reachability, "_DNS_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(reachability.socket, "getaddrinfo", _stall)
    monkeypatch.setattr(reachability, "_dns_inflight", {})
    # A timeout is distinct from "does not resolve": the probe must fail the
    # check rather than fire a second DNS lookup (issue #49 review).
    assert (
        reachability._resolved_addresses("example.com") is reachability._DNS_TIMED_OUT
    )


def test_summary_flags_internal_resolution_on_secondary_checks():
    """Skill + audio green cannot mask an internally-resolving stream host."""
    from reachability import summary

    base = {"checked_at": 1.0, "checking": False, "perspective": "p"}
    note = "Resolves internally (LAN) — this check does not test the public/Echo path"
    result = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "reachable", "message": "ok"},
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
            {
                "label": "Stream host",
                "status": "warning",
                "message": "ok",
                "note": note,
                # A confirmed pass that only resolves internally: the note
                # branch reports the unverified public path (issue #49 review).
                "downgraded": True,
            },
        ],
    )
    state = summary(result)
    assert state["kind"] == "warning"  # not a false "good"
    assert "resolve internally" in state["title"]


def test_testaudio_player_survives_split_horizon_downgrade():
    """A downgraded split-horizon test tone keeps its player."""
    from reachability import html

    note = "Resolves internally (LAN) — this check does not test the public/Echo path"
    # A genuine split-horizon pass: the bytes were confirmed, then probe()
    # downgraded the check to a warning and set downgraded=True.
    downgraded = {
        "label": "Public audio delivery",
        "kind": "testaudio",
        "status": "warning",
        "message": "ok",
        "note": note,
        "url": "https://example.com/test-audio.mp3",
        "downgraded": True,
    }
    rendered = html({"checks": [downgraded], "checking": False, "perspective": "p"})
    assert "<audio controls" in rendered  # confirmed audio keeps its player

    # An ordinary warning from a non-test-audio check never verified the
    # bytes, so it gets no player — this must fail if html() starts rendering
    # a player for every warning (issue #48/#49 review).
    non_audio = dict(downgraded, kind=None, downgraded=None, message="not audio")
    assert "<audio controls" not in html(
        {"checks": [non_audio], "checking": False, "perspective": "p"}
    )


# --- review follow-up: DNS timeout, LAN-only green, player, summary ---------


def test_probe_fails_fast_when_local_dns_times_out(monkeypatch):
    """A stalled local resolver fails the check without a second DNS lookup."""
    import reachability

    monkeypatch.setattr(
        reachability, "_resolved_addresses", lambda _host: reachability._DNS_TIMED_OUT
    )
    session = Session(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "failed"
    assert "timed out" in result["message"]
    assert session.calls == []  # never sends a request that would re-resolve


def test_stalled_resolver_worker_is_reused_not_leaked(monkeypatch):
    """A stalled resolver reuses one worker instead of leaking one per run."""
    import threading as _threading

    import reachability

    created = []
    real_thread = _threading.Thread
    release = _threading.Event()  # holds the worker blocked until we're done

    def _counting_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        created.append(thread)
        return thread

    def _stall(*_args, **_kwargs):
        release.wait()  # stay blocked until the test releases us (no timeout)
        raise OSError("simulated resolver stall")

    monkeypatch.setattr(reachability, "_DNS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(reachability.socket, "getaddrinfo", _stall)
    monkeypatch.setattr(reachability, "_dns_inflight", {})
    monkeypatch.setattr(reachability.threading, "Thread", _counting_thread)
    try:
        assert (
            reachability._resolved_addresses("stalled.example")
            is reachability._DNS_TIMED_OUT
        )
        assert (
            reachability._resolved_addresses("stalled.example")
            is reachability._DNS_TIMED_OUT
        )
        # Two lookups, one worker: a stalled resolver is not leaked per run.
        assert len(created) == 1
    finally:
        release.set()  # let the blocked worker finish cleanly
        reachability._dns_inflight.clear()


def test_could_have_public_view_rejects_reserved_names():
    """IANA-reserved/special-use names never reach a public resolver."""
    import reachability

    # ".example" is deliberately absent: the test suite uses it as the mock
    # public namespace (e.g. streams.example).
    for hostname in ("host.test", "foo.onion", "x.invalid"):
        assert reachability._could_have_public_view(hostname) is False


def test_could_have_public_view_rejects_legacy_ip_forms():
    """Legacy IPv4 spellings resolvers accept never reach DoH."""
    import reachability

    for hostname in ("127.1", "10.0.0.1", "192.168.1.50%eth0"):
        assert reachability._could_have_public_view(hostname) is False


def test_skill_probe_flags_empty_public_view(monkeypatch):
    """A skill host with an empty public view is flagged internal, not green."""
    result, session = _audio_probe_with_views(
        monkeypatch,
        {ipaddress.ip_address("10.0.0.5")},
        set(),
        kind="skill",
    )
    assert session.calls  # still probed, but never a plain green pass
    assert result["status"] == "warning"
    assert "Resolves internally (LAN)" in result["note"]


def test_summary_surfaces_failed_check_alongside_reachable_skill_audio():
    """A failed secondary check is not masked by skill+audio being green."""
    from reachability import summary

    base = {"checked_at": 1.0, "checking": False, "perspective": "p"}
    note = "Resolves internally (LAN) — this check does not test the public/Echo path"
    result = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "reachable", "message": "ok"},
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
            {
                "label": "Stream host",
                "status": "failed",
                "message": "DNS",
                "note": note,
            },
        ],
    )
    state = summary(result)
    assert state["kind"] == "warning"
    assert "1 of 3" in state["description"]
    assert "failed" in state["description"]
    assert "resolve internally" not in state["title"]


def test_testaudio_non_audio_warning_gets_no_player(monkeypatch):
    """A non-audio warning with a split-horizon note renders no player."""
    import reachability
    from reachability import html

    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {ipaddress.ip_address("10.0.0.5")},
    )
    monkeypatch.setattr(
        reachability,
        "_public_addresses",
        lambda _host: {ipaddress.ip_address("93.184.216.34")},
    )
    session = Session(Response(headers={"Content-Type": "text/html"}))
    result = probe(
        "Public audio delivery", "https://example.com/", "testaudio", session
    )
    assert result["status"] == "warning"  # reachable but not audio
    assert result.get("note")  # split-horizon note present
    assert "downgraded" not in result  # audio never confirmed
    rendered = html({"checks": [result], "checking": False, "perspective": "p"})
    assert "<audio controls" not in rendered


def test_summary_treats_downgraded_split_horizon_as_warning_not_error():
    """A split-horizon pass on skill/test-tone is a warning, not a red error."""
    from reachability import summary

    base = {"checked_at": 1.0, "checking": False, "perspective": "p"}
    note = "Resolves internally (LAN) — this check does not test the public/Echo path"
    result = dict(
        base,
        checks=[
            {
                "label": "Skill endpoint",
                "status": "warning",
                "message": "ok",
                "note": note,
                "downgraded": True,
            },
            {
                "label": "Public audio delivery",
                "status": "warning",
                "message": "ok",
                "note": note,
                "downgraded": True,
            },
        ],
    )
    state = summary(result)
    assert state["kind"] == "warning"  # not a red "error"
    assert "resolve internally" in state["title"]


# --- request pinning + bounded DNS workers (issue #49 review) ---------------


def test_pinned_adapter_targets_the_preflight_address():
    """The pool connects to the validated address; SNI/cert keep the host."""
    from reachability import _PinnedAdapter

    request = requests.Request("HEAD", "https://example.com/x").prepare()
    adapter = _PinnedAdapter("example.com", ipaddress.ip_address("93.184.216.34"))
    try:
        host_params, pool_kwargs = adapter.build_connection_pool_key_attributes(
            request, True
        )
    finally:
        adapter.close()
    assert host_params["host"] == "93.184.216.34"
    assert pool_kwargs["server_hostname"] == "example.com"
    assert pool_kwargs["assert_hostname"] == "example.com"
    # urllib3 derives the HTTP Host header from the pool host; the adapter
    # must pin it back to the real hostname so name-based origins route the
    # probe correctly.
    assert request.headers["Host"] == "example.com"


def test_pinned_adapter_keeps_the_host_header_on_the_real_host():
    """The pinned address must not leak into the Host header (v1.6.0 regression)."""
    from reachability import _PinnedAdapter

    request = requests.Request("GET", "https://example.com/x").prepare()
    assert "Host" not in request.headers
    adapter = _PinnedAdapter("example.com", ipaddress.ip_address("93.184.216.34"))
    try:
        adapter.build_connection_pool_key_attributes(request, True)
    finally:
        adapter.close()
    assert request.headers["Host"] == "example.com"


def test_probe_fails_over_to_the_next_validated_address(monkeypatch):
    """A dead first address falls back instead of re-resolving the host."""
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
        },
    )

    class FlakySession(Session):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            if len(self.calls) == 1:
                raise requests.ConnectionError()
            return self.response

    session = FlakySession(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "reachable"
    # 8.8.8.8 sorts first and fails; the next validated address is tried —
    # each attempt pinned, none of them re-resolving the host name.
    assert len(session.calls) == 2
    assert len(session.mounts) == 2


def test_probe_does_not_re_resolve_an_unresolved_host(monkeypatch):
    """A preflight miss skips the request instead of repeating the lookup."""
    monkeypatch.setattr(reachability, "_resolved_addresses", lambda _host: None)
    session = Session(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "failed"
    assert "DNS" in result["message"]
    assert session.calls == []  # no request, so no second DNS lookup
    assert session.mounts == []


def test_distinct_stalled_hostnames_stop_at_the_worker_cap(monkeypatch):
    """The resolver-worker pool is bounded, not one blocked thread per name."""
    import threading as _threading

    created = []
    real_thread = _threading.Thread
    release = _threading.Event()

    def _counting_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        created.append(thread)
        return thread

    def _stall(*_args, **_kwargs):
        release.wait()
        raise OSError("simulated resolver stall")

    monkeypatch.setattr(reachability, "_DNS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(reachability.socket, "getaddrinfo", _stall)
    monkeypatch.setattr(reachability, "_dns_inflight", {})
    monkeypatch.setattr(reachability, "_MAX_DNS_WORKERS", 1)
    monkeypatch.setattr(reachability.threading, "Thread", _counting_thread)
    try:
        assert (
            reachability._resolved_addresses("one.example")
            is reachability._DNS_TIMED_OUT
        )
        # A full pool is reported distinctly from one stalled answer
        # (issue #49 review), and still never spawns an extra worker.
        assert (
            reachability._resolved_addresses("two.example")
            is reachability._DNS_UNAVAILABLE
        )
        assert len(created) == 1  # the cap held: no second blocked worker
    finally:
        release.set()
        for worker in created:
            worker.join(2)
        reachability._dns_inflight.clear()


def test_resolver_worker_clears_its_entry_when_it_finishes(monkeypatch):
    """A worker that outlives its caller still drops its in-flight entry."""
    import threading as _threading

    release = _threading.Event()

    def _stall(*_args, **_kwargs):
        release.wait()
        raise OSError("simulated resolver stall")

    monkeypatch.setattr(reachability, "_DNS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(reachability.socket, "getaddrinfo", _stall)
    monkeypatch.setattr(reachability, "_dns_inflight", {})
    try:
        assert (
            reachability._resolved_addresses("late.example")
            is reachability._DNS_TIMED_OUT
        )
        assert reachability._dns_inflight  # stalled: kept for reuse while alive
        release.set()
        deadline = time.time() + 2
        while reachability._dns_inflight and time.time() < deadline:
            time.sleep(0.01)
        assert not reachability._dns_inflight  # self-cleaned after the timeout
    finally:
        release.set()


def test_summary_treats_plain_warning_as_needing_attention():
    """Skill + audio green cannot mask a secondary warning without a note."""
    from reachability import summary

    base = {"checked_at": 1.0, "checking": False, "perspective": "p"}
    result = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "reachable", "message": "ok"},
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
            {
                "label": "Current audio",
                "status": "warning",
                "message": (
                    "Stream URL resolves only to private or internal addresses; "
                    "Alexa cannot fetch it from the internet"
                ),
            },
        ],
    )
    state = summary(result)
    assert state["kind"] == "warning"  # not a false "good"
    assert "1 of 3" in state["description"]
    assert "warning" in state["description"]


def test_summary_keeps_a_noted_warning_in_the_attention_branch():
    """A noted endpoint problem (e.g. HTTP 404) must not hide behind the note."""
    from reachability import summary

    base = {"checked_at": 1.0, "checking": False, "perspective": "p"}
    note = "Resolves internally (LAN) — this check does not test the public/Echo path"
    result = dict(
        base,
        checks=[
            {"label": "Skill endpoint", "status": "reachable", "message": "ok"},
            {"label": "Public audio delivery", "status": "reachable", "message": "ok"},
            {
                "label": "Stream host",
                "status": "warning",
                "message": "HTTPS reachable (HTTP 404); test an actual audio URL",
                "note": note,
                # Not downgraded: the endpoint itself warned, so the banner
                # must surface it instead of the generic note (issue #49 review).
            },
        ],
    )
    state = summary(result)
    assert state["kind"] == "warning"  # not a false "good"
    assert "need attention" in state["title"]  # not only "resolve internally"
    assert "1 of 3" in state["description"]


def test_failover_never_starts_an_attempt_without_budget(monkeypatch):
    """No address may start a fresh timeout once the budget is spent."""
    monkeypatch.setattr(reachability, "_FAILOVER_BUDGET_SECONDS", 0.0)
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
            ipaddress.ip_address("1.1.1.1"),
        },
    )

    class DeadSession(Session):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            raise requests.ConnectionError()

    session = DeadSession(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "failed"
    assert "timed out" in result["message"]
    # The budget is already spent, so not even the first validated address
    # gets a request (issue #53 review).
    assert session.calls == []


class SteppingTime:
    """Stand-in for reachability's ``time`` module with a deterministic clock.

    Each ``monotonic()`` call returns the current mark and advances it by
    ``step``, so deadline arithmetic in the failover loop is exact instead
    of depending on how fast the test process runs. ``time.time()`` keeps
    answering with the real clock for the snapshot paths.
    """

    def __init__(self, step, start=1000.0):
        self.now = start
        self.step = step

    def monotonic(self):
        current = self.now
        self.now += self.step
        return current

    def time(self):
        return time.time()


def test_failover_stops_once_a_failure_spends_the_budget(monkeypatch):
    """The first failure can spend the budget: later addresses never start."""
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: {
            ipaddress.ip_address("8.8.8.8"),
            ipaddress.ip_address("93.184.216.34"),
            ipaddress.ip_address("1.1.1.1"),
        },
    )
    # Each clock call advances 6s, so the 10s budget still covers the first
    # attempt but is spent once that attempt fails — without relying on the
    # real elapsed time of the test process (issue #53 review).
    monkeypatch.setattr(reachability, "time", SteppingTime(step=6.0))

    class DeadSession(Session):
        def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            raise requests.ConnectionError()

    session = DeadSession(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "failed"
    # The budget is spent after the first failure, so the two remaining
    # validated addresses never get their own fresh timeout (issue #49 review).
    assert len(session.calls) == 1


def test_attempt_timeouts_fit_the_remaining_failover_budget(monkeypatch):
    """A fresh (3, 5) per address is scaled down to the budget left."""
    monkeypatch.setattr(reachability, "_FAILOVER_BUDGET_SECONDS", 4.0)
    session = Session(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "reachable"
    connect, read = session.calls[0][2]["timeout"]
    # Fresh (3, 5) timeouts total 8s and could overrun a 4s budget on their
    # own, so both are scaled to what is left: connect + read never exceeds
    # it, and neither is the unbounded fresh timeout (issue #53 review).
    assert connect + read <= 4.0
    assert connect < 3.0
    assert read < 5.0


def test_no_validated_address_fails_instead_of_returning_silently():
    """An empty address list reports a failure, never a missing result."""
    session = Session(Response())
    with pytest.raises(requests.Timeout):
        reachability._request_and_classify(
            session, "skill", "https://example.com/", {}, "example.com", set()
        )


def test_health_read_stops_at_the_deadline_before_the_next_chunk():
    """No blocking read starts once the shared deadline has passed."""

    class CountingResponse(Response):
        def __init__(self):
            super().__init__()
            self.consumed = 0

        def iter_content(self, _size):
            for _ in range(100):
                self.consumed += 1
                yield b"x"

    late = CountingResponse()
    content = reachability._read_health_content(late, deadline=time.monotonic() - 1)
    assert content == b""
    assert late.consumed == 0  # the generator was never asked for a chunk
    # Without a deadline the body is read exactly as before (up to the cap).
    fresh = CountingResponse()
    assert reachability._read_health_content(fresh) == b"x" * 100
    assert fresh.consumed == 100


def test_trickling_response_stops_at_the_shared_deadline(monkeypatch):
    """A body that keeps dripping cannot outlive the failover budget."""

    class TrickleResponse(Response):
        def __init__(self):
            super().__init__()
            self.consumed = 0

        def iter_content(self, _size):
            while True:
                self.consumed += 1
                if self.consumed > 100:
                    raise AssertionError("body read outlived the shared deadline")
                yield b"x"

    monkeypatch.setattr(reachability, "time", SteppingTime(step=1.0))
    session = Session(TrickleResponse())
    result = probe(
        "Public audio delivery", "https://example.com/", "testaudio", session
    )
    # The deadline caught the stream mid-body: dribbled bytes are a
    # timeout, not a delivery pass — a stalled server must not go green
    # (Sourcery review), and the reader stops instead of streaming
    # forever (issue #53 review). Each read costs three clock calls —
    # the deadline check, the clamp and the wait itself — so exactly two
    # chunks land before the budget is spent (Sourcery review).
    assert result["status"] == "failed"
    assert "timed out" in result["message"]
    assert session.response.consumed == 2


def test_read_health_content_raises_when_the_deadline_cuts_a_partial_body(
    monkeypatch,
):
    """Bytes that arrived before the cut do not make a stalled stream green."""

    class Trickle(Response):
        def iter_content(self, _size):
            while True:
                yield b"x"

    # Each clock call advances 3 s and a read costs three clock calls
    # (the deadline check, the clamp and the wait itself), so one chunk
    # lands and the next check finds the deadline passed with bytes in
    # hand.
    monkeypatch.setattr(reachability, "time", SteppingTime(step=3.0))
    deadline = reachability.time.monotonic() + 10.0
    trickle = Trickle()
    with pytest.raises(requests.Timeout):
        reachability._read_health_content(trickle, deadline=deadline)


def test_stalled_pool_reports_unavailable_and_reclaims_capacity(monkeypatch):
    """A full pool reports distinctly and recovers without an add-on restart."""
    import threading as _threading

    created = []
    real_thread = _threading.Thread
    release = _threading.Event()

    def _counting_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        created.append(thread)
        return thread

    def _stall(*_args, **_kwargs):
        release.wait()
        raise OSError("simulated resolver stall")

    monkeypatch.setattr(reachability, "_DNS_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(reachability.socket, "getaddrinfo", _stall)
    monkeypatch.setattr(reachability, "_dns_inflight", {})
    monkeypatch.setattr(reachability, "_MAX_DNS_WORKERS", 1)
    monkeypatch.setattr(reachability.threading, "Thread", _counting_thread)
    try:
        assert (
            reachability._resolved_addresses("one.example")
            is reachability._DNS_TIMED_OUT
        )
        # The pool is full with a young entry: a distinct failure, not a
        # misleading per-host timeout (issue #49 review).
        assert (
            reachability._resolved_addresses("two.example")
            is reachability._DNS_UNAVAILABLE
        )
        assert len(created) == 1  # no extra blocked worker while full
        # Age the stalled entry past the reaping bound: the slot is reclaimed
        # and a fresh lookup runs — no add-on restart needed.
        name, (stalled, found, started) = next(iter(reachability._dns_inflight.items()))
        reachability._dns_inflight[name] = (
            stalled,
            found,
            started - reachability._DNS_WORKER_MAX_AGE_SECONDS - 1,
        )
        assert (
            reachability._resolved_addresses("three.example")
            is reachability._DNS_TIMED_OUT
        )
        assert len(created) == 2  # capacity recovered: a new worker started
    finally:
        release.set()  # let the blocked workers finish cleanly
        for worker in created:
            worker.join(2)
        reachability._dns_inflight.clear()


def test_refused_worker_start_fails_the_check_without_aborting(monkeypatch):
    """A refused resolver thread is a bounded failure, not a crashed run."""
    monkeypatch.setattr(reachability, "_dns_inflight", {})

    class Refused(reachability.threading.Thread):
        def start(self):
            raise RuntimeError("simulated thread-start refusal")

    monkeypatch.setattr(reachability.threading, "Thread", Refused)
    try:
        assert (
            reachability._resolved_addresses("refused.example")
            is reachability._DNS_UNAVAILABLE
        )
        # The in-flight entry was dropped: no unstarted worker lingers
        # (issue #49 review).
        assert reachability._dns_inflight == {}
    finally:
        reachability._dns_inflight.clear()


def test_probe_reports_an_unavailable_resolver_without_requesting(monkeypatch):
    """An unstartable lookup fails the check with its own message."""
    monkeypatch.setattr(
        reachability,
        "_resolved_addresses",
        lambda _host: reachability._DNS_UNAVAILABLE,
    )
    session = Session(Response())
    result = probe("Skill", "https://example.com/", "skill", session)
    assert result["status"] == "failed"
    assert "unavailable" in result["message"]  # distinct from a timeout
    assert session.calls == []  # never sends a request that would re-resolve


# --- Review follow-ups: hard deadline and honest diagnostics ----------------


def test_read_health_content_checkpoints_after_every_byte():
    """A chunk is itself a blocking read, so it must stay deadline-sized.

    A larger chunk only returns once it has filled, which a stream trickling
    one byte at a time can stretch well past the deadline (the 1024-byte
    chunk held a live read for 54 s in testing).
    """
    sizes = []

    class Chunked(Response):
        def iter_content(self, size):
            sizes.append(size)
            yield b"x"

    reachability._read_health_content(Chunked())
    assert sizes == [1]


def test_read_health_content_stops_at_the_four_kib_cap():
    """A server that ignores the Range header cannot push us past 4096."""

    consumed = []

    class Endless(Response):
        def iter_content(self, _size):
            while True:
                consumed.append(1)
                yield b"x"

    content = reachability._read_health_content(Endless())
    assert len(content) == 4096
    # The probe stops pulling bytes at the cap instead of draining one
    # more than it keeps (Sourcery review).
    assert sum(consumed) <= 4096


def test_unclamped_body_read_uses_a_single_reader_thread(monkeypatch):
    """A 4 KiB body costs one reader thread, not one thread per byte.

    The no-socket path used to start a fresh daemon thread for every
    read, so a buffered response near the cap could create thousands of
    threads and eat the shared deadline (Sourcery review).
    """
    import threading as _threading

    created = []
    real_thread = _threading.Thread

    def counting_thread(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        created.append(thread)
        return thread

    monkeypatch.setattr(reachability.threading, "Thread", counting_thread)

    class Buffered(Response):
        def iter_content(self, _size):
            while True:
                yield b"x"

    buffered = Buffered()
    deadline = time.monotonic() + 30
    content = reachability._read_health_content(buffered, deadline=deadline)
    assert len(content) == 4096
    assert len(created) == 1  # the whole body is read by one thread


def test_skill_probe_does_not_trust_a_body_cut_at_the_cap():
    """A body the 4 KiB cap truncated cannot vouch for the add-on.

    The prefix of an oversized body still parses as the health payload
    (valid JSON followed by padding), so reaching exactly the cap means
    the read was cut — the row must stay yellow instead of green
    (Sourcery review).
    """

    class OversizedHealth(Response):
        def iter_content(self, _size):
            yield b'{"status": "ok"}' + b" " * (reachability._BODY_READ_LIMIT + 64)

    oversized = OversizedHealth()
    result = probe("Skill", "https://example.com/", "skill", Session(oversized))
    assert result["status"] == "warning"
    assert "does not identify the add-on" in result["message"]


def test_skill_probe_confirms_a_complete_body_at_the_cap():
    """A body that ends exactly at the cap still vouches for the add-on.

    Filling all 4096 bytes is ambiguous at that instant — a larger body
    would look the same — so the read confirms the end with one more
    chunk: a complete health payload must not be rejected for arriving
    exactly at the cap (Sourcery review).
    """
    head = json.dumps({"status": "ok"}).encode()
    body = head + b" " * (reachability._BODY_READ_LIMIT - len(head))

    class ExactlyCapped(Response):
        def __init__(self):
            super().__init__(headers={"Content-Type": "application/json"})
            self.body = body

        def iter_content(self, _size):
            for start in range(0, len(self.body), 1024):
                yield self.body[start : start + 1024]

    result = probe("Skill", "https://example.com/", "skill", Session(ExactlyCapped()))
    assert result["status"] == "reachable"
    assert "add-on health confirmed" in result["message"]


def test_read_health_content_clamps_each_read_to_the_budget_left(monkeypatch):
    """Every blocking read starts capped to the budget that is left.

    A controlled clock shrinks the budget between reads, so a reader that
    keeps passing the original allowance instead of recomputing the
    remaining deadline fails here (Sourcery review).
    """
    clamps = []
    monkeypatch.setattr(
        reachability,
        "_clamp_read_timeout",
        lambda _response, seconds: clamps.append(seconds) or True,
    )
    # Each clock call advances 0.5 s and a read costs three clock calls
    # (the deadline check, the clamp and the wait itself), so the
    # allowance shrinks 9.0, 7.5, 6.0, 4.5 instead of staying at the
    # original 10 — exact instead of depending on how fast the test runs.
    monkeypatch.setattr(reachability, "time", SteppingTime(step=0.5))

    class Counting(Response):
        def iter_content(self, _size):
            for _ in range(3):
                yield b"x"

    deadline = reachability.time.monotonic() + 10.0
    reachability._read_health_content(Counting(), deadline=deadline)
    assert clamps == [9.0, 7.5, 6.0, 4.5]


def test_read_timeout_is_clamped_to_the_time_the_deadline_has_left():
    """The blocking read itself is bounded, not only checked after it returns."""

    class Sock:
        def __init__(self, timeout):
            self.timeout = timeout

        def gettimeout(self):
            return self.timeout

        def settimeout(self, timeout):
            self.timeout = timeout

    sock = Sock(5.0)  # the request's read timeout
    response = SimpleNamespace(
        raw=SimpleNamespace(
            _fp=SimpleNamespace(fp=SimpleNamespace(raw=SimpleNamespace(_sock=sock)))
        )
    )
    reachability._clamp_read_timeout(response, 2.0)
    assert sock.timeout == 2.0  # lowered to what the deadline has left
    reachability._clamp_read_timeout(response, 30.0)
    assert sock.timeout == 2.0  # never raised above the configured timeout
    # No live socket (mocked probe): the request timeout still bounds it.
    reachability._clamp_read_timeout(SimpleNamespace(raw=None), 1.0)


def test_unclamped_body_read_still_ends_at_the_deadline():
    """With no socket to clamp, the call still returns by the deadline."""
    import threading as _threading

    release = _threading.Event()

    class Blocked(Response):
        def iter_content(self, _size):
            release.wait()  # blocks like a slow stream until released
            yield b"x"

    blocked = Blocked()
    # The deadline is set as late as possible: only a deschedule inside
    # the call itself can expire it before the read starts, and that
    # pre-read case returns empty instead of raising (Sourcery review).
    deadline = time.monotonic() + 0.05
    started = time.monotonic()
    try:
        content = reachability._read_health_content(blocked, deadline=deadline)
    except requests.Timeout:
        pass  # the normal path: the blocked read was abandoned at the deadline
    else:
        assert content == b""  # only an already-expired deadline returns
    finally:
        release.set()  # let the reader finish instead of lingering
    # Bounded close to the 50 ms deadline: a bound of a full second would
    # wave a substantial overrun through (Sourcery review).
    assert time.monotonic() - started < 0.25


def test_read_health_content_propagates_a_cut_off_even_with_bytes():
    """A stream that dies mid-body must not be reported as delivered.

    Bytes that arrived before the failure do not make the endpoint usable:
    swallowing the exception here let a dead stream pass as reachable
    (Sourcery review).
    """

    class CutShort(Response):
        def iter_content(self, _size):
            yield b"audio-bytes"
            raise requests.ConnectionError()

    cut_short = CutShort()
    with pytest.raises(requests.ConnectionError):
        reachability._read_health_content(cut_short)


def test_body_read_failure_is_not_masked_as_a_timeout():
    """A non-requests failure mid-body surfaces as itself, not as a stall.

    Only RequestException used to reach the caller: any other failure
    killed the reader thread, and the caller then waited out the
    deadline, reporting a plain bug as a timeout (Sourcery review).
    """

    class Broken(Response):
        def iter_content(self, _size):
            yield b"x"
            raise RuntimeError("unexpected decoder failure")

    broken = Broken()
    deadline = time.monotonic() + 5
    with pytest.raises(RuntimeError):
        reachability._read_health_content(broken, deadline=deadline)


def test_read_health_content_raises_when_nothing_was_delivered():
    """An empty read is a real failure and must reach the caller."""

    class Dead(Response):
        def iter_content(self, _size):
            raise requests.ConnectionError()

    dead = Dead()
    with pytest.raises(requests.ConnectionError):
        reachability._read_health_content(dead)


@pytest.mark.parametrize("kind", ["audio", "skill"])
def test_body_read_failure_leaves_no_http_status_behind(kind):
    """A failed body read must not show HTTP 200 beside the failure."""

    class BrokenBody(Response):
        def iter_content(self, _size):
            raise requests.Timeout()

    result = probe(
        "Check",
        "https://streams.example.com/music/track.mp3",
        kind,
        Session(BrokenBody()),
    )
    assert result["status"] == "failed"
    assert "timed out" in result["message"]
    assert "http_status" not in result  # diagnostics fall back to the status


# --- Public-view guard for the OAuth callback probe (add-on issue #92) -----


@pytest.mark.parametrize(
    "view,expected",
    [
        (
            {
                ipaddress.ip_address("93.184.216.34"),
                ipaddress.ip_address("2606:2800:220:1:248:1893:25c8:1946"),
            },
            True,
        ),
        (
            {ipaddress.ip_address("93.184.216.34"), ipaddress.ip_address("10.0.0.5")},
            False,
        ),
        ({ipaddress.ip_address("192.168.1.10")}, False),
        (set(), False),
        (None, False),
        (reachability._DNS_TIMED_OUT, False),
        (reachability._DNS_UNAVAILABLE, False),
    ],
)
def test_resolves_publicly_requires_a_fully_public_local_view(
    monkeypatch, view, expected
):
    """Only an all-public local view lets a probe verdict carry to Amazon.

    A private, mixed, unresolved or stalled view (hairpin, split-horizon
    DNS) is not the path the browser and Amazon take, so callers must not
    treat a failed probe against such a host as conclusive (issue #92).
    """
    monkeypatch.setattr(reachability, "_resolved_addresses", lambda _host: view)
    assert reachability.resolves_publicly("callback.example.com") is expected
