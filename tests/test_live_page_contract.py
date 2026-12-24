"""Tests for the MA 2.11 live-page push/control/playback-state contract."""

import json
import time

import pytest

import shared_store
from skill import device_mapping, lambda_function as handlers, ma_control
from test_playback import AUTH, event, invoke

STREAM = "https://streams.example.com/music/flow/session/queue/item/Echo%20Dot%201.mp3"
OTHER_STREAM = "https://streams.example.com/music/flow/session/queue/item/Other.mp3"


def _apl_event(device="echo-1", arguments=None, components=None):
    payload = event("Alexa.Presentation.APL.UserEvent", device=device, apl=True)
    payload["request"]["arguments"] = arguments or ["MetadataRefresh", "1", "", ""]
    if components is not None:
        payload["request"]["components"] = components
    return payload


def _control_media(response):
    return [
        command
        for directive in response.get("directives", [])
        for command in directive.get("commands", [])
        if command.get("type") == "ControlMedia"
    ]


def test_push_url_reports_page_live_and_queues_a_new_stream(client):
    shared_store.mark_page_live("Echo Dot 1")
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": "http://ma.local:8097/flow/session/queue/item/Echo%20Dot%201.flac",
            "playerId": "Echo Dot 1",
            "canSkipSpeech": True,
            "title": "Song",
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json["status"] == "ok"
    assert response.json["pageLive"] is True
    assert shared_store.pop_pending("Echo Dot 1") == ["stream"]

    # A repeat of the same rendered stream does not queue another stream action.
    shared_store._rendered_stream["Echo Dot 1"] = STREAM
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": STREAM,
            "playerId": "Echo Dot 1",
            "canSkipSpeech": True,
        },
        headers=AUTH,
    )
    assert response.json["pageLive"] is True
    assert shared_store.pop_pending("Echo Dot 1") == []


def test_push_url_without_live_page_or_can_skip_speech(client):
    shared_store.mark_page_live("Echo Dot 1")
    response = client.post(
        "/ma/push-url",
        json={"streamUrl": STREAM, "playerId": "Echo Dot 1"},
        headers=AUTH,
    )
    assert response.json["pageLive"] is False
    assert shared_store.pop_pending("Echo Dot 1") == []

    shared_store._live_pages.clear()
    response = client.post(
        "/ma/push-url",
        json={"streamUrl": STREAM, "playerId": "Echo Dot 1", "canSkipSpeech": True},
        headers=AUTH,
    )
    assert response.json["pageLive"] is False


@pytest.mark.parametrize("payload", [[], "text", None, {"command": "seek"}])
def test_control_rejects_bad_payloads(client, payload):
    response = client.post("/ma/control", json=payload, headers=AUTH)
    assert response.status_code == 400
    assert response.json == {"error": "Unsupported command", "pageLive": False}


@pytest.mark.parametrize("command", ["pause", "resume"])
def test_control_queues_actions_only_when_page_is_live(client, command):
    shared_store.mark_page_live("Echo Dot 1")
    response = client.post(
        "/ma/control",
        json={
            "playerId": "  Echo Dot 1  ",
            "command": command,
            "canSkipSpeech": True,
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json == {"pageLive": True}
    assert shared_store.pop_pending("Echo Dot 1") == [command]

    # Without canSkipSpeech, the command is ignored.
    response = client.post(
        "/ma/control",
        json={"playerId": "Echo Dot 1", "command": command},
        headers=AUTH,
    )
    assert response.json == {"pageLive": False}
    assert shared_store.pop_pending("Echo Dot 1") == []

    # A non-string or blank player ID is also ignored when the page is live.
    for player_id in [None, 7, "   "]:
        response = client.post(
            "/ma/control",
            json={
                "playerId": player_id,
                "command": command,
                "canSkipSpeech": True,
            },
            headers=AUTH,
        )
        assert response.json == {"pageLive": False}
    assert shared_store.pop_pending("Echo Dot 1") == []


def test_playback_state_from_a_live_page_report(client, monkeypatch):
    monkeypatch.setattr(shared_store.time, "time", lambda: 1000.0)
    shared_store.set_ma({"playerId": "Echo Dot 1", "streamUrl": STREAM})
    shared_store.set_report("Echo Dot 1", "PLAYING", 12_345, STREAM, observed_at=994.0)
    shared_store.mark_page_live("Echo Dot 1")

    response = client.get(
        "/alexa/playback-state",
        query_string={"player_id": "Echo Dot 1"},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json == {
        "activity": "PLAYING",
        "offsetMs": 12_345,
        "current": True,
        "observedAt": 994.0,
        "ageSeconds": 6.0,
    }
    assert shared_store.request_player() == "Echo Dot 1"


def test_playback_state_stops_when_live_page_expires(client):
    shared_store.set_ma({"playerId": "Echo Dot 1", "streamUrl": STREAM})
    shared_store.set_report("Echo Dot 1", "PLAYING", 4_000, STREAM)
    response = client.get(
        "/alexa/playback-state",
        query_string={"player_id": "Echo Dot 1"},
        headers=AUTH,
    )
    assert response.json["activity"] == "STOPPED"
    assert response.json["current"] is True
    assert response.json["ageSeconds"] >= 0.0


def test_playback_state_marks_an_old_stream_as_not_current(client):
    shared_store.set_ma({"playerId": "Echo Dot 1", "streamUrl": STREAM})
    shared_store.set_report(
        "Echo Dot 1", "STOPPED", 1_000, "https://streams.example.com/music/other.mp3"
    )
    response = client.get(
        "/alexa/playback-state",
        query_string={"player_id": "Echo Dot 1"},
        headers=AUTH,
    )
    assert response.json["current"] is False
    assert response.json["activity"] == "STOPPED"


def test_playback_state_survives_a_broken_store_lookup(client, monkeypatch):
    shared_store.set_report("Echo Dot 1", "PLAYING", 500, STREAM)
    shared_store.mark_page_live("Echo Dot 1")

    def broken(_player):
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(shared_store, "store_for", broken)
    response = client.get(
        "/alexa/playback-state",
        query_string={"player_id": "Echo Dot 1"},
        headers=AUTH,
    )
    assert response.status_code == 200
    assert response.json["current"] is False


def test_full_live_page_flow(client, monkeypatch):
    """Screen heartbeat -> report -> push -> re-render -> control delivery."""
    monkeypatch.setenv("ENABLE_APL", "true")
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    assert (
        client.post(
            "/ma/push-url",
            json={"streamUrl": STREAM, "playerId": "Echo Dot 1", "title": "First Song"},
            headers=AUTH,
        ).json["pageLive"]
        is False
    )

    # The screen's heartbeat makes the page live and reports its position.
    clock_ms = int(time.time() * 1000)
    response = invoke(_apl_event(components={"maReport": f"4200|true|0|{clock_ms}|0"}))
    assert response.get("shouldEndSession") is None
    assert shared_store.page_live("Echo Dot 1") is True
    report = shared_store.get_report("Echo Dot 1")
    assert report["activity"] == "PLAYING"
    assert report["offsetMs"] == 4200
    assert shared_store.pop_pending("Echo Dot 1") == []
    assert shared_store._rendered_stream["Echo Dot 1"] == STREAM
    state = client.get(
        "/alexa/playback-state",
        query_string={"player_id": "Echo Dot 1"},
        headers=AUTH,
    ).json
    assert (state["activity"], state["offsetMs"], state["current"]) == (
        "PLAYING",
        4200,
        True,
    )

    # MA pushes a new stream while the page is live: voice relaunch is skipped.
    pushed = client.post(
        "/ma/push-url",
        json={
            "streamUrl": OTHER_STREAM,
            "playerId": "Echo Dot 1",
            "canSkipSpeech": True,
            "title": "Live Song",
        },
        headers=AUTH,
    )
    assert pushed.json["pageLive"] is True
    assert shared_store._pending["Echo Dot 1"] == ["stream"]

    # The next refresh re-renders the APL document with the pushed stream.
    response = invoke(_apl_event())
    rendered = json.dumps(response["directives"])
    assert response["directives"][0]["type"] == "Alexa.Presentation.APL.RenderDocument"
    assert "Live Song" in rendered
    assert OTHER_STREAM in rendered
    assert shared_store._rendered_stream["Echo Dot 1"] == OTHER_STREAM
    assert shared_store.pop_pending("Echo Dot 1") == []

    # /ma/control pause and resume reach the screen on the next refresh.
    for command, expected in (("pause", "pause"), ("resume", "play")):
        controlled = client.post(
            "/ma/control",
            json={
                "playerId": "Echo Dot 1",
                "command": command,
                "canSkipSpeech": True,
            },
            headers=AUTH,
        )
        assert controlled.json == {"pageLive": True}
        media = _control_media(invoke(_apl_event()))
        assert media[-1] == {
            "type": "ControlMedia",
            "componentId": "videoPlayer",
            "command": expected,
        }


@pytest.mark.parametrize(
    ("event_type", "command"),
    [("Next", "next"), ("Previous", "previous"), ("VoiceNext", "advance")],
)
def test_apl_skip_events_dispatch_to_mapped_player(monkeypatch, event_type, command):
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    sent = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, cmd, **_: sent.append((player, cmd)) or True,
    )
    response = invoke(_apl_event(arguments=[event_type]))
    assert sent == [("Echo Dot 1", command)]
    assert response.get("shouldEndSession") is None


def test_apl_skip_event_without_mapped_player_is_ignored(monkeypatch):
    sent = []
    monkeypatch.setattr(
        ma_control,
        "send_player_command",
        lambda player, cmd, **_: sent.append((player, cmd)) or True,
    )
    response = invoke(_apl_event(arguments=["Next"]))
    assert sent == []
    assert response.get("shouldEndSession") is None


@pytest.mark.parametrize(
    ("activity", "expected"),
    [("PLAYING", "pause"), ("PAUSED", "play")],
)
def test_apl_play_pause_toggles_screen_player(activity, expected):
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    shared_store.set_report("Echo Dot 1", activity, 1000, STREAM)
    response = invoke(_apl_event(arguments=["PlayPause"]))
    assert _control_media(response) == [
        {"type": "ControlMedia", "componentId": "videoPlayer", "command": expected}
    ]


def test_live_page_heartbeat_is_scoped_to_the_requesting_player(client):
    device_mapping.set_player_for_device("echo-a", "playerA")
    device_mapping.set_player_for_device("echo-b", "playerB")
    shared_store.set_ma({"streamUrl": STREAM, "playerId": "playerA"})

    invoke(_apl_event(device="echo-a"))
    assert shared_store.page_live("playerA") is True
    assert shared_store.page_live("playerB") is False
    assert (
        client.post(
            "/ma/push-url",
            json={
                "streamUrl": OTHER_STREAM,
                "playerId": "playerB",
                "canSkipSpeech": True,
            },
            headers=AUTH,
        ).json["pageLive"]
        is False
    )

    # An unmapped device cannot keep another player's page alive.
    invoke(_apl_event(device="unmapped"))
    assert shared_store.get_report("playerA") is None


@pytest.mark.parametrize("components", [None, "bad", {}, {"maReport": "no-pipe"}])
def test_screen_report_ignores_invalid_components(components):
    handlers._record_screen_report("playerA", components, STREAM)
    assert shared_store.get_report("playerA") is None


def test_screen_report_ignores_bad_offset_and_stale_clock():
    handlers._record_screen_report("playerA", {"maReport": "oops|true"}, STREAM)
    assert shared_store.get_report("playerA") is None

    # A report without a clock falls back to the server's current time.
    handlers._record_screen_report("playerA", {"maReport": "1000|true"}, STREAM)
    report = shared_store.get_report("playerA")
    assert report["activity"] == "PLAYING"
    assert abs(report["observedAt"] - time.time()) < 2

    stale_ms = int((time.time() - 60) * 1000)
    handlers._record_screen_report(
        "playerA", {"maReport": f"1000|end|0|{stale_ms}|0"}, STREAM
    )
    report = shared_store.get_report("playerA")
    assert report["activity"] == "PAUSED"
    assert abs(report["observedAt"] - time.time()) < 2


def test_apl_refresh_survives_live_page_failure(monkeypatch):
    def boom(*_):
        raise RuntimeError("store down")

    monkeypatch.setattr(handlers, "_handle_live_page", boom)
    response = invoke(_apl_event())
    assert response.get("shouldEndSession") is None


def test_apl_event_without_arguments_is_not_claimed():
    response = invoke(_apl_event(arguments=[]))
    assert response.get("directives", []) == []
