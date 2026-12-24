import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import shared_store
from public_urls import public_base, rewrite_url
from skill import data, device_mapping, ma_control, util
from skill import lambda_function as handlers

AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}


def event(
    request_type="LaunchRequest",
    device="echo-1",
    intent=None,
    apl=False,
    token=None,
    offset=0,
):
    request = {
        "type": request_type,
        "requestId": "test-request",
        "timestamp": "2026-10-02T20:00:00Z",
        "locale": "en-US",
    }
    if intent:
        request["intent"] = {"name": intent, "slots": {}}
    if token:
        request.update(token=token, offsetInMilliseconds=offset)
    return {
        "version": "1.0",
        "context": {
            "System": {
                "application": {"applicationId": "test-skill"},
                "user": {"userId": "test-user"},
                "device": {
                    "deviceId": device,
                    "supportedInterfaces": {
                        "AudioPlayer": {},
                        **({"Alexa.Presentation.APL": {}} if apl else {}),
                    },
                },
            },
            "AudioPlayer": {"token": token or "", "offsetInMilliseconds": offset},
        },
        "request": request,
    }


def invoke(payload):
    return handlers.lambda_handler(payload, None)["response"]


def push(client, **extra):
    payload = {
        "streamUrl": "http://ma.local:8097/flow/queue/song.mp3",
        "title": "Track",
        "artist": "Artist",
        "album": "Album",
        "imageUrl": "http://ma.local:8097/imageproxy/image",
    }
    payload.update(extra)
    return client.post("/ma/push-url", json=payload, headers=AUTH)


@pytest.mark.parametrize(
    "source",
    [
        "http://192.168.1.10:8097/flow/track%20one.mp3?key=a%2Fb#part",
        "http://ma.local:8097/flow/track%20one.mp3?key=a%2Fb#part",
        "http://[::1]:8097/flow/track%20one.mp3?key=a%2Fb#part",
    ],
)
def test_proxy_url_rewriting(source):
    expected = (
        "https://streams.example.com:8443/music/flow/track%20one.mp3?key=a%2Fb#part"
    )
    assert rewrite_url(source, "streams.example.com:8443/music") == expected
    assert rewrite_url(expected, "https://streams.example.com:8443/music") == expected


def test_url_validation_and_unicode():
    assert public_base(' "streams.example.com/" ') == "https://streams.example.com"
    assert "B%C3%BCro%20Echo.mp3" in rewrite_url(
        "http://ma/flow/Büro Echo.mp3", "streams.example.com"
    )
    for value in [
        "http://streams.example.com",
        "https://user:password@host",
        "https://host?query=1",
    ]:
        with pytest.raises(ValueError):
            public_base(value)


def test_stream_url_encoding_for_alexa():
    # Music Assistant puts the player name in the stream path and query.
    source = (
        "http://ma.local:8097/flow/John's Echo/track one.mp3"
        "?title=John's Echo&token=a+b c"
    )
    assert rewrite_url(source, "streams.example.com") == (
        "https://streams.example.com/flow/John%27s%20Echo/track%20one.mp3"
        "?title=John%27s%20Echo&token=a%2Bb%20c"
    )


@pytest.mark.parametrize(
    ("base_path", "encoded"),
    [("music+room", "music%2Broom"), ("music room", "music%20room")],
)
def test_prefix_with_special_characters_is_not_added_twice(base_path, encoded):
    base = f"streams.example.com/{base_path}"
    first = rewrite_url("http://ma.local:8097/flow/a.mp3", base)
    assert first == f"https://streams.example.com/{encoded}/flow/a.mp3"
    assert rewrite_url(first, base) == first


@pytest.mark.parametrize(
    ("base_path", "encoded"),
    [("music+room", "music%2Broom"), ("music room", "music%20room")],
)
def test_raw_source_path_matches_encoded_prefix(base_path, encoded):
    base = f"streams.example.com/{base_path}"
    source = f"https://streams.example.com/{base_path}/flow/a.mp3"
    expected = f"https://streams.example.com/{encoded}/flow/a.mp3"
    assert rewrite_url(source, base) == expected
    assert rewrite_url(expected, base) == expected


def test_literal_percent_signs_are_encoded():
    source = "http://ma.local:8097/flow/100% done.mp3?title=100% done&token=a%2Fb"
    assert rewrite_url(source, "streams.example.com") == (
        "https://streams.example.com/flow/100%25%20done.mp3"
        "?title=100%25%20done&token=a%2Fb"
    )


def test_rewrite_url_is_idempotent():
    base = "streams.example.com/music+room"
    rewritten = rewrite_url(
        "http://ma.local:8097/flow/John's Echo/100% done.mp3?title=100% done", base
    )
    assert rewrite_url(rewritten, base) == rewritten


def test_already_encoded_stream_url_is_not_double_encoded():
    source = "http://ma.local:8097/flow/John%27s%20Echo.mp3?token=a%2Fb%20c&name=%C3%9C"
    assert rewrite_url(source, "streams.example.com") == (
        "https://streams.example.com/flow/John%27s%20Echo.mp3"
        "?token=a%2Fb%20c&name=%C3%9C"
    )


def test_auth_health_and_idle_status(client):
    assert client.get("/health").json == {"status": "ok"}
    assert client.get("/ma/latest-url").status_code == 401
    assert client.get("/alexa/intents").status_code == 401
    assert client.get("/ma/latest-url", headers=AUTH).status_code == 404
    assert client.get("/alexa/intents", headers=AUTH).status_code == 200
    assert (
        "No stream has been sent yet."
        in client.get("/status/ma", headers=AUTH).json["ma_api_html"]
    )
    assert (
        "Ready for the first playback request."
        in client.get("/status/alexa", headers=AUTH).json["alexa_api_html"]
    )
    response = client.post("/", json=event())
    assert response.status_code != 200  # Missing Alexa signature must not be accepted.


def test_intents_reports_only_verified_invocation_for_existing_deployment(
    client, monkeypatch, tmp_path
):
    """A saved name must not be advertised until Amazon verifies the package."""
    path = tmp_path / "skill-deployment.json"
    monkeypatch.setenv("SKILL_DEPLOYMENT_PATH", str(path))
    monkeypatch.setenv("INVOCATION_NAME", "my radio")

    def state(**values):
        path.write_text(json.dumps(values))

    # An existing deployment advertises the live name, not the saved name.
    state(skill_id="amzn1.ask.skill.personal", live_invocation="music assistant")
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"]
        == "music assistant"
    )

    # A pending or failed rename keeps the last verified name (a second rename
    # must not fall back to the bundled name while Amazon still serves "my radio").
    state(skill_id="amzn1.ask.skill.personal", live_invocation="my radio")
    monkeypatch.setenv("INVOCATION_NAME", "new radio")
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"] == "my radio"
    )

    # After verification, the new name is live.
    state(skill_id="amzn1.ask.skill.personal", live_invocation="new radio")
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"] == "new radio"
    )

    # Before the first deployment, the configured name prepares the new skill.
    path.unlink()
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"] == "new radio"
    )
    path.write_text("not json")
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"] == "new radio"
    )
    path.write_text("[]")
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"] == "new radio"
    )
    state(live_invocation=42, skill_id="amzn1.ask.skill.personal")
    assert (
        client.get("/alexa/intents", headers=AUTH).json["invocationName"]
        == "ask music assistant to"
    )


def test_intents_returns_generic_error_on_unexpected_failure(client, monkeypatch):
    import alexa_api.alexa_routes as alexa_routes

    def boom(*args, **kwargs):
        raise RuntimeError("internal detail")

    monkeypatch.setattr(alexa_routes.json, "load", boom)
    response = client.get("/alexa/intents", headers=AUTH)
    assert response.status_code == 500
    assert response.json["error"] == "Error loading intents"
    assert "internal detail" not in response.get_data(as_text=True)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        ["url"],
        {"streamUrl": 42},
        {"streamUrl": ""},
        {"streamUrl": "file:///tmp/file"},
    ],
)
def test_invalid_push(client, payload):
    assert client.post("/ma/push-url", json=payload, headers=AUTH).status_code == 400


def test_invalid_push_does_not_log_parser_details(client, monkeypatch, caplog):
    from music_assistant_api import ma_routes

    def invalid_url(*args):
        raise ValueError("private parser detail")

    monkeypatch.setattr(ma_routes, "rewrite_url", invalid_url)
    response = client.post(
        "/ma/push-url", json={"streamUrl": "https://example.com/stream"}, headers=AUTH
    )
    assert response.status_code == 400
    assert response.json["error"] == "Invalid streamUrl or imageUrl"
    assert "Rejected MA push payload with invalid URLs" in caplog.text
    assert "private parser detail" not in caplog.text


def test_push_play_does_not_overwrite_ma(client):
    assert push(client).status_code == 200
    before = client.get("/ma/latest-url", headers=AUTH).json
    response = invoke(event())
    assert (
        response["directives"][0]["audioItem"]["stream"]["url"] == before["streamUrl"]
    )
    assert shared_store.get_ma() == before
    assert shared_store.get_alexa()["secondary"] == "Artist - Album"
    assert client.get("/alexa/latest-url", headers=AUTH).status_code == 200


def test_external_artwork_preserved(client):
    assert push(client, imageUrl="https://cdn.example.com/cover.jpg").status_code == 200
    assert shared_store.get_ma()["imageUrl"] == "https://cdn.example.com/cover.jpg"


def test_external_artwork_host_preserved_in_play_metadata(client):
    assert push(client, imageUrl="https://art.example/record.jpg").status_code == 200
    directive = invoke(event())["directives"][0]
    assert directive["type"] == "AudioPlayer.Play"
    assert (
        directive["audioItem"]["metadata"]["art"]["sources"][0]["url"]
        == "https://art.example/record.jpg"
    )


def test_internal_artwork_rewritten_in_play_metadata(client):
    assert (
        push(client, imageUrl="http://ma.local:8095/imageproxy/art.jpg").status_code
        == 200
    )
    directive = invoke(event())["directives"][0]
    assert directive["type"] == "AudioPlayer.Play"
    assert (
        directive["audioItem"]["metadata"]["art"]["sources"][0]["url"]
        == "https://streams.example.com/music/imageproxy/art.jpg"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://ma.local:8097/announcement/echo.mp3",
        "http://ma.local:8097/flow/finite/song.mp3",
        "http://ma.local:8097/pluginsource/radio.mp3",
    ],
)
def test_completion_never_requeues_current_url(client, url):
    push(client, streamUrl=url)
    token = shared_store.get_ma()["streamUrl"]
    for request_type in [
        "AudioPlayer.PlaybackNearlyFinished",
        "AudioPlayer.PlaybackFinished",
        "AudioPlayer.PlaybackFailed",
    ]:
        payload = event(request_type, token=token)
        if request_type.endswith("Failed"):
            payload["request"]["error"] = {
                "type": "MEDIA_ERROR_SERVICE_UNAVAILABLE",
                "message": "unavailable",
            }
        assert not invoke(payload).get("directives")


def test_resume_only_for_matching_device_and_url(client):
    push(client)
    url = shared_store.get_ma()["streamUrl"]
    invoke(event("AudioPlayer.PlaybackStopped", token=url, offset=12345))
    response = invoke(event("IntentRequest", intent="AMAZON.ResumeIntent"))
    assert (
        response["directives"][0]["audioItem"]["stream"]["offsetInMilliseconds"]
        == 12345
    )
    assert util.get_resume_offset("other-device", url) == 0
    assert util.get_resume_offset("echo-1", url + "?new=1") == 0


def test_apl_and_metadata_request_isolation(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    barrier = Barrier(2)

    def capture(apl, title):
        shared_store.set_ma(
            {"streamUrl": "https://streams.example.com/flow/song.mp3", "title": title}
        )
        envelope = SimpleNamespace(
            context=SimpleNamespace(
                system=SimpleNamespace(
                    device=SimpleNamespace(
                        supported_interfaces=SimpleNamespace(
                            alexa_presentation_apl=object() if apl else None
                        )
                    )
                )
            )
        )
        handler = SimpleNamespace(
            request_envelope=envelope,
            attributes_manager=SimpleNamespace(request_attributes={}),
        )
        handlers.APLSupportRequestInterceptor().process(handler)
        barrier.wait(timeout=3)
        return handlers._supports_apl(handler), data.get_info()["primaryText"]

    # Snapshot A before B updates the shared store.
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(capture, True, "A")
        # Wait until first reaches barrier before changing the store.
        import time

        deadline = time.monotonic() + 3
        while barrier.n_waiting != 1 and time.monotonic() < deadline:
            time.sleep(0.001)
        second = pool.submit(capture, False, "B")
        assert first.result() == (True, "A")
        assert second.result() == (False, "B")


def test_atomic_mapping_updates_and_reload():
    with ThreadPoolExecutor(8) as pool:
        assert all(
            pool.map(
                lambda n: device_mapping.set_player_for_device(
                    str(n), "player-" + str(n)
                ),
                range(32),
            )
        )
    assert len(device_mapping.load_mapping()) == 32
    assert device_mapping.get_player_for_device("3") == "player-3"
    assert device_mapping.set_player_for_device("3", None)
    assert device_mapping.get_player_for_device("3") is None


@pytest.mark.parametrize(
    "intent,command",
    [
        ("AMAZON.NextIntent", "next"),
        ("AMAZON.PreviousIntent", "previous"),
        ("AMAZON.StartOverIntent", "start_over"),
    ],
)
def test_voice_controls_route_to_mapped_player(monkeypatch, intent, command):
    device_mapping.set_player_for_device("echo-1", "ma-player")
    called = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, cmd, **_: called.append((player, cmd)) or True,
    )
    invoke(event("IntentRequest", intent=intent))
    assert called == [("ma-player", command)]


def test_missing_and_invalid_ma_credentials(monkeypatch):
    assert ma_control.send_player_command("player", "next") is False
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    from music_assistant_client.exceptions import CannotConnect

    monkeypatch.setattr(
        ma_control, "_send_command", AsyncMock(side_effect=CannotConnect("unreachable"))
    )
    assert ma_control.send_player_command("player", "next") is False


def test_pause_stop_resume_echo_is_consumed_once(monkeypatch):
    device_mapping.set_player_for_device("echo-1", "player")
    # The MA sync runs in the background in production; run it inline here so
    # the echoed intent is checked after the marker was set.
    monkeypatch.setattr(handlers, "_background", lambda target, name: target())
    called = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, command, **_: called.append(command) or True,
    )
    invoke(event("IntentRequest", intent="AMAZON.PauseIntent"))
    invoke(event("IntentRequest", intent="AMAZON.PauseIntent"))
    assert called == ["pause"]
    assert not ma_control.is_echo_of_ma_command("echo-1", "pause")


def test_signal_ownership():
    # Use a fresh subprocess because importing the app in the test suite has already occurred.
    code = "import signal; old=signal.getsignal(signal.SIGTERM); import app; assert signal.getsignal(signal.SIGTERM)==old"
    subprocess.run(
        [sys.executable, "-c", code],
        cwd=os.environ.get(
            "SKILL_APP_PATH", str(Path(__file__).resolve().parents[1] / "app")
        ),
        check=True,
    )


def test_apl_opt_in_uses_request_snapshot(client, monkeypatch):
    push(client)
    assert invoke(event(apl=True))["directives"][0]["type"] == "AudioPlayer.Play"
    monkeypatch.setenv("ENABLE_APL", "true")
    assert (
        invoke(event(apl=True))["directives"][0]["type"]
        == "Alexa.Presentation.APL.RenderDocument"
    )


def test_internal_artwork_on_separate_port(client):
    assert (
        push(client, imageUrl="http://ma.local:8095/imageproxy/art").status_code == 200
    )
    assert (
        shared_store.get_ma()["imageUrl"]
        == "https://streams.example.com/music/imageproxy/art"
    )


def test_stream_snapshot_is_independent_of_updates():
    shared_store.set_ma(
        {"streamUrl": "https://streams.example.com/flow/a.mp3", "title": "A"}
    )
    snapshot = shared_store.get_ma()
    snapshot["title"] = "Changed by caller"
    assert shared_store.get_ma()["title"] == "A"
    shared_store.set_alexa({"streamUrl": "https://streams.example.com/flow/b.mp3"})
    assert shared_store.get_ma()["title"] == "A"


@pytest.mark.parametrize(
    "command,method",
    [("next", "next_track"), ("pause", "pause"), ("stop", "stop"), ("resume", "play")],
)
def test_ma_client_command_interface(monkeypatch, command, method):
    import asyncio
    from unittest.mock import MagicMock

    client = MagicMock()
    client.players = SimpleNamespace(
        **{name: AsyncMock() for name in ("next_track", "pause", "stop", "play")}
    )
    context = MagicMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", lambda *args, **kwargs: context
    )
    asyncio.run(ma_control._send_command("http://ma:8095", "token", "player", command))
    getattr(client.players, method).assert_awaited_once_with("player")


@pytest.mark.parametrize("offset,index,expected", [(-1, 0, 0), (-1, 3, 2), (0, 3, 3)])
def test_relative_queue_index(offset, index, expected):
    import asyncio

    client = SimpleNamespace(
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(
                return_value=SimpleNamespace(queue_id="queue", current_index=index)
            ),
            play_index=AsyncMock(),
        )
    )
    asyncio.run(ma_control._play_relative_index(client, "player", offset))
    client.player_queues.play_index.assert_awaited_once_with("queue", expected)


def test_ma_command_echo_expires(monkeypatch):
    monkeypatch.setattr(ma_control.time, "time", lambda: 100)
    ma_control.mark_ma_triggered("echo", "stop")
    monkeypatch.setattr(ma_control.time, "time", lambda: 109)
    assert not ma_control.is_echo_of_ma_command("echo", "stop")


def test_apl_preserves_provider_artwork_on_render_and_refresh(client, monkeypatch):
    from ask_sdk_core.response_helper import ResponseFactory

    monkeypatch.setenv("ENABLE_APL", "true")
    artwork = "https://art.provider.example/cover%20one.jpg"
    assert push(client, imageUrl=artwork).status_code == 200
    response = invoke(event(apl=True))
    document = response["directives"][0]["document"]
    assert document["mainTemplate"]["items"][0]["coverImageSource"] == artwork
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = builder.response.directives[0].commands
    images = [
        command["value"]
        for command in commands
        if command["property"]
        in ("coverImageSource", "imageSource", "backgroundImageSource")
    ]
    assert images
    assert all(value == artwork for value in images)


# --- stale stream URL refresh (issue #40) -------------------------------

STALE_URL = "https://streams.example.com/music/flow/stale.mp3"
FRESH_URL = "https://streams.example.com/music/flow/fresh.mp3"


@pytest.fixture
def echo_marks():
    """Scope MA echo-suppression marks to tests that create them."""
    ma_control._recent_ma_triggered.clear()
    yield
    ma_control._recent_ma_triggered.clear()


def test_launch_refreshes_stale_stream_url(monkeypatch, echo_marks):
    device_mapping.set_player_for_device("echo-1", "ma-player")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(handlers, "_REFRESH_WAIT_SECONDS", 1)
    monkeypatch.setattr(handlers, "_REFRESH_POLL_SECONDS", 0.01)
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "Track"})
    monkeypatch.setattr(util, "validate_stream_url", lambda url: False)
    sent = []

    def fake_send(player, command, **_):
        sent.append((player, command))
        # MA starts a new flow session and pushes its URL like /ma/push-url.
        shared_store.set_ma({"streamUrl": FRESH_URL, "title": "Track"})
        return True

    monkeypatch.setattr(ma_control, "send_player_command", fake_send)

    response = invoke(event())
    assert sent == [("ma-player", "resume")]
    stream = response["directives"][0]["audioItem"]["stream"]
    assert stream["url"] == FRESH_URL


def test_launch_stale_url_unmapped_device_speaks(monkeypatch, echo_marks):
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "Track"})
    monkeypatch.setattr(util, "validate_stream_url", lambda url: False)
    sent = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, command, **_: sent.append((player, command)) or True,
    )

    response = invoke(event())
    assert not sent  # no player to resume without a mapping
    assert data.DEVICE_NOT_MAPPED_MSG in response["outputSpeech"]["ssml"]


def test_launch_stale_url_refresh_timeout_speaks_error(monkeypatch, echo_marks):
    device_mapping.set_player_for_device("echo-1", "ma-player")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(handlers, "_REFRESH_WAIT_SECONDS", 0.05)
    monkeypatch.setattr(handlers, "_REFRESH_POLL_SECONDS", 0.01)
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "Track"})
    monkeypatch.setattr(util, "validate_stream_url", lambda url: False)
    monkeypatch.setattr(
        ma_control, "send_player_command", lambda player, cmd, **_: True
    )

    response = invoke(event())
    # Refresh failed: play() re-validates the stored URL and speaks the
    # reachability error instead of handing Alexa a 404 URL.
    assert "can't reach the audio file" in response["outputSpeech"]["ssml"]
    assert "directives" not in response


# CHUNK2


# --- stale stream URL refresh (issue #40) ----------------------------------

STALE_URL = "https://streams.example.com/music/flow/stale.mp3"
FRESH_URL = "https://streams.example.com/music/flow/fresh.mp3"


@pytest.mark.parametrize("reachable", [False, None])
def test_launch_refreshes_stale_stream_url_via_ma_resume(monkeypatch, reachable):
    device_mapping.set_player_for_device("echo-1", "ma-player")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(util, "validate_stream_url", lambda url: reachable)
    monkeypatch.setattr(handlers, "_REFRESH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(handlers, "_REFRESH_WAIT_SECONDS", 1)
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "t"})
    sent = []

    def fake_send(player, command, **_):
        sent.append((player, command))
        # MA starts a new flow session and pushes its URL, as /ma/push-url would.
        shared_store.set_ma({"streamUrl": FRESH_URL, "title": "t"})
        return True

    monkeypatch.setattr(ma_control, "send_player_command", fake_send)
    response = invoke(event())

    assert sent == [("ma-player", "resume")]
    stream = response["directives"][0]["audioItem"]["stream"]
    assert stream["url"] == FRESH_URL
    # Leaves a one-shot mark for the ResumeIntent echo MA sends back.
    assert ma_control.is_echo_of_ma_command("echo-1", "play_refresh")


def test_launch_unmapped_device_plays_when_probe_is_unconfirmed(monkeypatch):
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(util, "validate_stream_url", lambda url: None)
    shared_store.set_ma({"streamUrl": FRESH_URL, "title": "t"})

    response = invoke(event())

    assert response["directives"][0]["audioItem"]["stream"]["url"] == FRESH_URL


def test_launch_stale_url_unmapped_device_speaks_not_mapped(monkeypatch):
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(util, "validate_stream_url", lambda url: False)
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "t"})

    response = invoke(event())

    expected = " ".join(data.DEVICE_NOT_MAPPED_MSG.split())
    assert expected in " ".join(response["outputSpeech"]["ssml"].split())
    assert not response.get("directives")
    assert response["shouldEndSession"] is True


def test_launch_refresh_timeout_speaks_reachability_error(monkeypatch):
    device_mapping.set_player_for_device("echo-1", "ma-player")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(util, "validate_stream_url", lambda url: False)
    monkeypatch.setattr(handlers, "_REFRESH_POLL_SECONDS", 0.01)
    monkeypatch.setattr(handlers, "_REFRESH_WAIT_SECONDS", 0.05)
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "t"})
    sent = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, command, **_: sent.append((player, command)) or True,
    )

    response = invoke(event())

    assert sent == [("ma-player", "resume")]
    assert "can't reach the audio file" in response["outputSpeech"]["ssml"]
    assert response["shouldEndSession"] is True
    # Consumes the play_refresh mark this test leaves behind.
    assert ma_control.is_echo_of_ma_command("echo-1", "play_refresh")


def test_resume_swallows_play_refresh_echo_once():
    shared_store.set_ma({"streamUrl": FRESH_URL, "title": "t"})
    ma_control.mark_ma_triggered("echo-1", "play_refresh")

    echoed = invoke(event("IntentRequest", intent="AMAZON.ResumeIntent"))
    assert not echoed.get("directives")
    assert "outputSpeech" not in echoed

    # The mark is one-shot: the next resume is a genuine user action.
    played = invoke(event("IntentRequest", intent="AMAZON.ResumeIntent"))
    assert played["directives"][0]["audioItem"]["stream"]["url"] == FRESH_URL


def test_launch_stale_detection_skipped_when_validation_disabled(monkeypatch):
    device_mapping.set_player_for_device("echo-1", "ma-player")

    def must_not_run(url):
        raise AssertionError(
            "stream URL must not be validated when SKIP_URL_VALIDATION is set"
        )

    monkeypatch.setattr(util, "validate_stream_url", must_not_run)
    sent = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, command, **_: sent.append(command) or True,
    )
    shared_store.set_ma({"streamUrl": STALE_URL, "title": "t"})

    response = invoke(event())

    assert sent == []
    assert response["directives"][0]["audioItem"]["stream"]["url"] == STALE_URL


def test_validate_stream_url_statuses(monkeypatch):
    def resp(code):
        return SimpleNamespace(status_code=code, close=lambda: None)

    monkeypatch.setattr(util.requests, "head", lambda url, **kw: resp(200))
    assert util.validate_stream_url(FRESH_URL) is True

    monkeypatch.setattr(util.requests, "head", lambda url, **kw: resp(404))
    monkeypatch.setattr(util.requests, "get", lambda url, **kw: resp(404))
    assert util.validate_stream_url(FRESH_URL) is False

    def boom(url, **kw):
        raise util.requests.RequestException("dns down")

    monkeypatch.setattr(util.requests, "head", boom)
    assert util.validate_stream_url(FRESH_URL) is False
