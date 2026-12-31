"""Tests for APL rendering alongside native AudioPlayer playback (issue #191)."""

import json

import pytest
import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl, data, device_mapping, echo_position, ma_control, util
from skill import lambda_function as handlers
from test_live_page_contract import STREAM, _apl_event
from test_playback import AUTH, event, invoke


def _directive_types(response):
    return [d.get("type") for d in response.get("directives", [])]


def _commands(response):
    return [
        command
        for directive in response.get("directives", [])
        for command in directive.get("commands", [])
    ]


def _property(commands, prop, component_id="AudioPlayerRoot"):
    for command in commands:
        if (
            command.get("type") == "SetValue"
            and command.get("componentId") == component_id
            and command.get("property") == prop
        ):
            return command["value"]
    return None


@pytest.fixture
def mapped_echo():
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")


@pytest.fixture
def recorded_commands(monkeypatch):
    calls = []

    def fake_send(player_id, command, position_ms=None):
        calls.append((player_id, command, position_ms))
        return True

    monkeypatch.setattr(ma_control, "send_player_command", fake_send)
    return calls


@pytest.mark.parametrize("video_playback", [False, True])
def test_launch_with_apl_emits_expected_playback_directives(
    client, monkeypatch, video_playback
):
    monkeypatch.setenv("ENABLE_APL", "true")
    if video_playback:
        monkeypatch.setenv("APL_VIDEO_PLAYBACK", "1")
    assert (
        client.post(
            "/ma/push-url",
            json={
                "streamUrl": STREAM,
                "playerId": "Echo Dot 1",
                "title": "Song",
                "artist": "Artist",
                "imageUrl": "https://cdn.example.com/cover.jpg",
                "durationMs": 210000,
                "elapsedMs": 3000,
            },
            headers=AUTH,
        ).status_code
        == 200
    )
    response = invoke(event("LaunchRequest", apl=True))
    expected = ["Alexa.Presentation.APL.RenderDocument"]
    if not video_playback:
        expected.append("AudioPlayer.Play")
    assert _directive_types(response) == expected
    document = response["directives"][0]["document"]
    item = document["mainTemplate"]["items"][0]
    assert item["primaryText"] == "Song"
    assert item["coverImageSource"] == "https://cdn.example.com/cover.jpg"
    assert item["durationMs"] == 210000
    # The slider starts at the same offset as AudioPlayer.Play (0 on launch).
    assert item["elapsedMs"] == 0
    assert item["timingAgeMs"] == 0
    assert "shouldEndSession" not in response
    if video_playback:
        assert item["audioSources"] == STREAM
        assert '"videoPlayer"' in json.dumps(document)
        return
    stream = response["directives"][1]["audioItem"]["stream"]
    assert stream["offsetInMilliseconds"] == 0
    assert stream["url"] == STREAM
    assert stream["token"] == STREAM
    # Unset (not True) keeps the session alive for MetadataRefresh UserEvents;
    # unset (not False) avoids opening the mic on the screen Echo (#101, #203).
    assert "shouldEndSession" not in response
    # Audio is streamed by AudioPlayer, never by an APL Video component.
    assert "Video" not in str(document["layouts"])
    assert "ControlMedia" not in str(document)


class _Resp:
    def __init__(self, status_code):
        self.status_code = status_code

    def close(self):
        pass


def test_apl_play_validates_stream_url_before_emitting_directives(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(util.requests, "head", lambda *a, **kw: _Resp(500))
    monkeypatch.setattr(util.requests, "get", lambda *a, **kw: _Resp(500))
    shared_store.set_ma({"streamUrl": STREAM, "title": "Song"})
    from ask_sdk_core.response_helper import ResponseFactory

    response = util.play(
        url=STREAM,
        offset=0,
        text=None,
        response_builder=ResponseFactory(),
        supports_apl=True,
    )
    assert "can't reach the audio file" in response.output_speech.ssml
    assert not response.directives


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        (["Transport", "pause"], "pause"),
        (["Transport", "play"], "resume"),
        (["Transport", "next"], "next"),
        (["Transport", "previous"], "previous"),
    ],
)
def test_transport_user_event_calls_ma_control(
    mapped_echo, recorded_commands, monkeypatch, arguments, expected
):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {"streamUrl": STREAM, "playerId": "Echo Dot 1", "title": "Song"}
    )
    response = invoke(_apl_event(arguments=arguments))
    assert recorded_commands == [("Echo Dot 1", expected, None)]
    assert "shouldEndSession" not in response


@pytest.mark.parametrize("video_playback", [False, True])
def test_transport_pause_freezes_progress(
    mapped_echo, recorded_commands, monkeypatch, video_playback
):
    monkeypatch.setenv("ENABLE_APL", "true")
    if video_playback:
        monkeypatch.setenv("APL_VIDEO_PLAYBACK", "1")
    response = invoke(_apl_event(arguments=["Transport", "pause"]))
    expected = ["Alexa.Presentation.APL.ExecuteCommands"]
    if not video_playback:
        expected.insert(0, "AudioPlayer.Stop")
    assert _directive_types(response)[: len(expected)] == expected
    commands = _commands(response)
    if video_playback:
        assert {
            "type": "ControlMedia",
            "componentId": "videoPlayer",
            "command": "pause",
        } in commands
    assert _property(commands, "paused") is True
    assert _property(commands, "checked", "playPauseToggleButtonId") is False


@pytest.mark.parametrize("video_playback", [False, True])
def test_transport_play_resumes_the_selected_player(
    mapped_echo, recorded_commands, monkeypatch, video_playback
):
    monkeypatch.setenv("ENABLE_APL", "true")
    if video_playback:
        monkeypatch.setenv("APL_VIDEO_PLAYBACK", "1")
    shared_store.set_ma(
        {"streamUrl": STREAM, "playerId": "Echo Dot 1", "title": "Song"}
    )
    util.record_stopped_position("echo-1", STREAM, 12_345)
    response = invoke(_apl_event(arguments=["Transport", "play"]))
    assert recorded_commands == [("Echo Dot 1", "resume", None)]
    if video_playback:
        assert _directive_types(response) == ["Alexa.Presentation.APL.ExecuteCommands"]
        assert {
            "type": "ControlMedia",
            "componentId": "videoPlayer",
            "command": "play",
        } in _commands(response)
        return
    assert _directive_types(response) == [
        "Alexa.Presentation.APL.RenderDocument",
        "AudioPlayer.Play",
        "Alexa.Presentation.APL.ExecuteCommands",
    ]
    assert response["directives"][1]["audioItem"]["stream"]["offsetInMilliseconds"] == (
        12_345
    )
    item = response["directives"][0]["document"]["mainTemplate"]["items"][0]
    assert item["paused"] is False


def test_transport_seek_calls_ma_with_track_position(
    mapped_echo, recorded_commands, monkeypatch
):
    monkeypatch.setenv("ENABLE_APL", "true")
    response = invoke(_apl_event(arguments=["Transport", "seek", "45.5"]))
    assert recorded_commands == [("Echo Dot 1", "seek", 45)]
    assert _property(_commands(response), "paused") is False


@pytest.mark.parametrize("value", ["oops", "-5", None])
def test_transport_seek_ignores_invalid_position(
    mapped_echo, recorded_commands, monkeypatch, value
):
    monkeypatch.setenv("ENABLE_APL", "true")
    invoke(_apl_event(arguments=["Transport", "seek", value]))
    assert recorded_commands == []


def test_transport_user_event_without_mapping_does_not_call_ma(
    recorded_commands, monkeypatch
):
    monkeypatch.setenv("ENABLE_APL", "true")
    response = invoke(_apl_event(arguments=["Transport", "next"]))
    assert recorded_commands == []
    assert "shouldEndSession" not in response


@pytest.mark.parametrize(("activity", "paused"), [("PLAYING", False), ("PAUSED", True)])
def test_progress_refresh_uses_echo_playback_state(
    mapped_echo, monkeypatch, activity, paused
):
    monkeypatch.setenv("ENABLE_APL", "true")
    monkeypatch.setattr(echo_position, "_reports", {})
    bounded = "https://streams.example.com/music/single/session/queue/item/Echo.mp3"
    shared_store.set_ma(
        {
            "streamUrl": bounded,
            "playerId": "Echo Dot 1",
            "title": "Song",
            "durationMs": 210000,
        }
    )
    echo_position._reports["Echo Dot 1"] = {
        "token": bounded,
        "offsetMs": 30_000,
        "activity": activity,
        "observedAt": 1000.0,
        "sentAt": None,
    }
    response = invoke(_apl_event())
    commands = _commands(response)
    # MA pushed no elapsedMs sample, so Echo's /alexa/playback-state position
    # seeds the slider while durationMs still comes from MA's timing push.
    assert _property(commands, "incomingElapsedMs") == 30_000
    assert _property(commands, "durationMs") == 210000
    assert _property(commands, "paused") is paused
    if paused:
        assert _property(commands, "pausedAt") == (
            "${event.target.bind.paused ? event.target.bind.pausedAt : utcTime}"
        )


def test_live_radio_renders_indeterminate_slider_and_hides_skip_controls(
    monkeypatch,
):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma({"streamUrl": STREAM, "title": "Radio"})
    response = invoke(event("LaunchRequest", apl=True))
    item = response["directives"][0]["document"]["mainTemplate"]["items"][0]
    assert item["sliderType"] == "indeterminate"
    assert item["audioControlType"] == "none"
    assert response["directives"][1]["type"] == "AudioPlayer.Play"


def test_transport_handler_parses_seek_ms():
    assert handlers._parse_seek_ms("45000") == 45_000
    assert handlers._parse_seek_ms("-1") is None
    assert handlers._parse_seek_ms("bad") is None


def test_refresh_commands_target_inflated_root_in_component_scope(monkeypatch):
    """ExecuteCommands must target the surviving id and qualify local bindings."""
    monkeypatch.setenv("ENABLE_APL", "true")
    document = apl._load_apl_template()
    root = document["layouts"]["AudioPlayer"]["item"][0]
    # mainTemplate's id="AudioPlayerRoot" overrides an id on the inflated item.
    assert "id" not in root
    assert "AudioPlayerState" not in json.dumps(document)
    bind_names = {entry["name"] for entry in root["bind"]}
    assert {"durationMs", "liveStream", "audioControlType", "sliderType"} <= bind_names

    def _find(node, node_type):
        if isinstance(node, dict):
            if node.get("type") == node_type:
                yield node
            for value in node.values():
                yield from _find(value, node_type)
        elif isinstance(node, list):
            for item in node:
                yield from _find(item, node_type)

    slider = next(_find(document, "AlexaSlider"))
    for key in ("onUpCommand", "onMoveCommand", "onDownCommand"):
        for command in slider[key]:
            if command["type"] == "SetValue":
                assert command["componentId"] == "AudioPlayerRoot"

    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "Song",
            "durationMs": 210000,
            "elapsedMs": 3000,
        }
    )
    data.begin_request()
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = [
        command
        for directive in builder.response.directives
        for command in getattr(directive, "commands", [])
    ]
    assert commands
    # `when` is evaluated at inflation time in the document context, before
    # `event.target` exists; only `value` can branch on target component state.
    assert not [command for command in commands if "when" in command]
    for command in commands:
        if command.get("componentId") == "AudioPlayerRoot":
            expr = command.get("value")
            if isinstance(expr, str) and expr.startswith("${"):
                assert "event.target.bind." in expr or "utcTime" in expr


def test_transport_pause_and_play_swallow_ma_echoed_intents(
    mapped_echo, recorded_commands, monkeypatch
):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {"streamUrl": STREAM, "playerId": "Echo Dot 1", "title": "Song"}
    )

    pause = invoke(_apl_event(arguments=["Transport", "pause"]))
    assert _directive_types(pause)[0] == "AudioPlayer.Stop"
    assert invoke(event("IntentRequest", intent="AMAZON.PauseIntent")) == {}

    play = invoke(_apl_event(arguments=["Transport", "play"]))
    assert _directive_types(play)[0] == "Alexa.Presentation.APL.RenderDocument"
    assert _directive_types(play)[1] == "AudioPlayer.Play"
    assert invoke(event("IntentRequest", intent="AMAZON.ResumeIntent")) == {}
    assert recorded_commands == [
        ("Echo Dot 1", "pause", None),
        ("Echo Dot 1", "resume", None),
    ]


def test_live_page_pending_actions_use_latest_pause_or_resume(mapped_echo, monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.mark_page_live("Echo Dot 1")
    shared_store.set_ma(
        {"streamUrl": STREAM, "playerId": "Echo Dot 1", "title": "Song"}
    )
    shared_store.queue_live_action("Echo Dot 1", "pause")
    shared_store.queue_live_action("Echo Dot 1", "resume")
    response = invoke(_apl_event())
    assert _directive_types(response)[:2] == [
        "Alexa.Presentation.APL.RenderDocument",
        "AudioPlayer.Play",
    ]

    shared_store.queue_live_action("Echo Dot 1", "resume")
    shared_store.queue_live_action("Echo Dot 1", "pause")
    response = invoke(_apl_event())
    assert _directive_types(response)[0] == "AudioPlayer.Stop"


def test_resume_anchor_discards_paused_duration(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    builder = ResponseFactory()
    util.apl_set_paused(builder, False)
    commands = [
        command
        for directive in builder.response.directives
        for command in getattr(directive, "commands", [])
    ]
    assert _property(commands, "anchorTime") == (
        "${event.target.bind.paused ? event.target.bind.anchorTime "
        "+ (utcTime - event.target.bind.pausedAt) : event.target.bind.anchorTime}"
    )
    assert _property(commands, "paused") is False
    # progressAnchor=5s at anchorTime=10s, paused at 40s and resumed at 130s:
    # frozen 35s must stay 35s after shifting anchorTime by the paused duration.
    progress_anchor, anchor_time, paused_at, utc_time = 5000, 10000, 40000, 130000
    frozen = progress_anchor + (paused_at - anchor_time)
    shifted = anchor_time + (utc_time - paused_at)
    assert progress_anchor + (utc_time - shifted) == frozen == 35000


def test_live_page_stream_update_normalizes_flac_for_audioplayer(
    mapped_echo, client, monkeypatch
):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.mark_page_live("Echo Dot 1")
    flac = (
        "https://streams.example.com/music/flow/session/queue/item/"
        "Echo%20Dot%201.flac?token=1"
    )
    mp3 = flac.replace(".flac", ".mp3")
    pushed = client.post(
        "/ma/push-url",
        json={
            "streamUrl": flac,
            "playerId": "Echo Dot 1",
            "title": "Song",
            "canSkipSpeech": True,
        },
        headers=AUTH,
    )
    assert pushed.json["pageLive"] is True

    response = invoke(_apl_event())
    assert _directive_types(response)[:2] == [
        "Alexa.Presentation.APL.RenderDocument",
        "AudioPlayer.Play",
    ]
    document_url = response["directives"][0]["document"]["mainTemplate"]["items"][0][
        "audioSources"
    ]
    stream = response["directives"][1]["audioItem"]["stream"]
    assert document_url == mp3
    assert stream["url"] == mp3
    assert stream["token"] == mp3

    # PlaybackStopped records the offset under the Play directive's token, so
    # resume lookups using APL's normalized audioSources match.
    invoke(event("AudioPlayer.PlaybackStopped", token=mp3, offset=30_000))
    assert util.get_resume_offset("echo-1", mp3) == 30_000


def test_apl_play_seeds_slider_from_audioplayer_offset(monkeypatch):
    import time

    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "Song",
            "durationMs": 395000,
            "elapsedMs": 22000,
            "timestamp": time.time() - 60,
        }
    )
    builder = ResponseFactory()
    response = util.play(
        url=STREAM,
        offset=120_000,
        text=None,
        response_builder=builder,
        supports_apl=True,
    )
    assert [d.object_type for d in response.directives] == [
        "Alexa.Presentation.APL.RenderDocument",
        "AudioPlayer.Play",
    ]
    item = response.directives[0].document["mainTemplate"]["items"][0]
    assert item["elapsedMs"] == 120_000
    assert item["incomingElapsedMs"] == 120_000
    assert item["timingAgeMs"] == 0
    assert item["durationMs"] == 395000
    assert response.directives[1].audio_item.stream.offset_in_milliseconds == 120_000


def test_apl_resume_leaves_session_open_for_metadata_refresh(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {"streamUrl": STREAM, "title": "First", "imageUrl": "https://x/a.jpg"}
    )
    resume = invoke(event("IntentRequest", intent="AMAZON.ResumeIntent", apl=True))
    assert _directive_types(resume) == [
        "Alexa.Presentation.APL.RenderDocument",
        "AudioPlayer.Play",
    ]
    assert "shouldEndSession" not in resume

    # Simulate the track/radio song changing on MA while APL stays on screen:
    # the follow-up MetadataRefresh UserEvent must still reach the skill and
    # receive updated artwork/title without ending the session or opening mic.
    shared_store.set_ma(
        {
            "streamUrl": STREAM + "?next=1",
            "title": "Second",
            "artist": "Artist",
            "imageUrl": "https://x/b.jpg",
        }
    )
    refresh = invoke(_apl_event(arguments=["MetadataRefresh", "1"]))
    assert "shouldEndSession" not in refresh
    assert "Alexa.Presentation.APL.ExecuteCommands" in _directive_types(refresh)
    commands = _commands(refresh)
    titles = [
        c["value"]
        for c in commands
        if c.get("componentId") == "Audio_PrimaryText" and c.get("property") == "text"
    ]
    covers = [
        c["value"]
        for c in commands
        if c.get("componentId") == "AudioPlayerRoot"
        and c.get("property") == "coverImageSource"
    ]
    assert "Second" in titles
    assert "https://x/b.jpg" in covers


def test_play_without_apl_device_still_ends_session(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma({"streamUrl": STREAM, "title": "Song"})
    response = invoke(event("LaunchRequest", apl=False))
    assert _directive_types(response) == ["AudioPlayer.Play"]
    assert response["shouldEndSession"] is True
