"""Tests for APL slider timing driven by Music Assistant's track duration/position."""

import time
from unittest.mock import MagicMock

import pytest

import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from music_assistant_models.enums import MediaType
from skill import apl, data, ma_control, util
from test_live_page_contract import STREAM, _apl_event
from test_playback import AUTH, invoke

FRESH_STAMP = "event.target.bind.timingStamp != event.target.bind.lastTimingStamp"


def _directive(response_builder):
    return response_builder.response.directives[0]


def _containers(document):
    return document["layouts"]["AudioPlayer"]["item"][0]["items"][2]["items"][1][
        "items"
    ]


def _slider(document):
    return _containers(document)[0]["items"][0]["item"][0]


def _bind(document):
    return {
        entry["name"]: entry["value"]
        for entry in document["layouts"]["AudioPlayer"]["item"][0]["bind"]
    }


def _commands(response_builder):
    return _directive(response_builder).commands


def _property(commands, component_id, prop, default="AudioPlayerRoot"):
    target = component_id if component_id is not None else default
    for command in commands:
        if (
            command.get("type") == "SetValue"
            and command.get("componentId") == target
            and command.get("property") == prop
        ):
            return command["value"]
    return None


def _has_video_or_control_media(node):
    """True when the document still uses a Video component or ControlMedia."""
    if isinstance(node, dict):
        if node.get("type") == "Video" or node.get("command") == "ControlMedia":
            return True
        return any(_has_video_or_control_media(v) for v in node.values())
    if isinstance(node, list):
        return any(_has_video_or_control_media(v) for v in node)
    return False


def test_push_url_persists_track_timing(client):
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": STREAM,
            "playerId": "Echo Dot 1",
            "title": "The Crow and the Nightingale",
            "queueItemId": "item-42",
            "durationMs": 395000,
            "elapsedMs": 22000,
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    snapshot = shared_store.get_player_snapshot("Echo Dot 1")
    assert snapshot["queueItemId"] == "item-42"
    assert snapshot["durationMs"] == 395000
    assert snapshot["elapsedMs"] == 22000


@pytest.mark.parametrize(
    ("timing", "expected"),
    [
        ({"durationMs": -1, "elapsedMs": "22", "queueItemId": 7}, {}),
        ({"durationMs": 0, "elapsedMs": 0}, {"elapsedMs": 0}),
        ({"durationMs": True, "elapsedMs": False}, {}),
        ({"durationMs": float("inf"), "elapsedMs": 1000}, {"elapsedMs": 1000}),
        ({"durationMs": 10**400, "elapsedMs": 10**400}, {}),
    ],
)
def test_push_url_ignores_unusable_timing(client, timing, expected):
    assert (
        client.post(
            "/ma/push-url", json={"streamUrl": STREAM, **timing}, headers=AUTH
        ).status_code
        == 200
    )
    stored = shared_store.get_ma()
    for key in ("queueItemId", "durationMs", "elapsedMs"):
        assert stored.get(key) == expected.get(key)


@pytest.mark.parametrize(
    ("payload", "duration", "elapsed"),
    [
        ({"durationMs": 395000, "elapsedMs": 22000}, 395000, 22000),
        ({"durationMs": 395000, "elapsedMs": 500000}, 395000, 395000),
        ({"durationMs": 395000}, 395000, 0),
        ({"elapsedMs": 22000}, 0, 22000),
        ({}, 0, 0),
        ({"durationMs": -100, "elapsedMs": -100}, 0, 0),
    ],
)
def test_metadata_keeps_milliseconds_and_clamps_timing(payload, duration, elapsed):
    info = data._metadata(payload)
    assert info["durationMs"] == duration
    assert info["elapsedMs"] == elapsed


def test_add_apl_drives_slider_from_track_timing():
    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "The Crow and the Nightingale",
            "durationMs": 395000,
            "elapsedMs": 22000,
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    item = document["mainTemplate"]["items"][0]
    assert item["durationMs"] == 395000
    assert item["elapsedMs"] == 22000
    assert item["timingStamp"] == shared_store.get_ma()["version"]
    assert item["sliderType"] == "determinate"
    assert not _has_video_or_control_media(document)

    binds = _bind(document)
    assert binds["paused"] == "${paused}"
    assert binds["timingAnchor"] == (
        "${Math.min(durationMs > 0 ? durationMs : elapsedMs + (paused ? 0 : timingAgeMs), elapsedMs + (paused ? 0 : timingAgeMs))}"
    )
    assert binds["progressMs"] == (
        "${Math.max(0, progressAnchor + ((paused ? pausedAt : utcTime) - anchorTime))}"
    )
    assert binds["totalMs"] == "${durationMs > 0 ? durationMs : 0}"
    assert binds["progressAnchor"] == "${timingAnchor}"
    assert binds["anchorTime"] == "${utcTime}"
    assert binds["lastTimingStamp"] == "${timingStamp}"
    assert binds["acceptedQueueItemId"] == "${queueItemId}"

    slider = _slider(document)
    assert slider["type"] == "AlexaSlider"
    assert slider["progressValue"] == "${progressMs}"
    assert slider["totalValue"] == "${totalMs}"
    assert [command["when"] for command in slider["onUpCommand"]] == [
        "${!liveStream}"
    ] * 4
    assert slider["onUpCommand"][-1] == {
        "type": "SendEvent",
        "when": "${!liveStream}",
        "arguments": ["Transport", "seek", "${sliderThumbPosition}"],
    }
    assert [
        command["property"]
        for command in slider["onUpCommand"]
        if command["type"] == "SetValue"
    ] == ["progressAnchor", "anchorTime", "sliderActive"]
    assert slider["onUpCommand"][0]["value"] == "${sliderThumbPosition}"
    assert slider["onUpCommand"][1]["value"] == "${utcTime}"


@pytest.mark.parametrize(
    "timing",
    [{}, {"elapsedMs": 22000}, {"durationMs": 0, "elapsedMs": 22000}],
)
def test_add_apl_degrades_to_indeterminate_without_duration(timing):
    shared_store.set_ma({"streamUrl": STREAM, "title": "Radio", **timing})
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    item = document["mainTemplate"]["items"][0]
    assert item["durationMs"] == 0
    assert item["sliderType"] == "indeterminate"
    assert not _has_video_or_control_media(document)
    assert _bind(document)["totalMs"] == "${durationMs > 0 ? durationMs : 0}"


def test_update_apl_metadata_refreshes_timing_without_resetting_progress(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "Song",
            "durationMs": 395000,
            "elapsedMs": 22000,
        }
    )
    data.begin_request()
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "durationMs") == 395000
    assert _property(commands, None, "incomingElapsedMs") == 22000
    assert (
        _property(commands, None, "incomingTimingStamp")
        == shared_store.get_ma()["version"]
    )
    assert _property(commands, None, "sliderType") == "determinate"
    assert not [c for c in commands if "when" in c]
    assert _property(commands, None, "progressAnchor") == (
        "${" + FRESH_STAMP + " ? event.target.bind.timingAnchor "
        ": event.target.bind.progressAnchor}"
    )
    assert _property(commands, None, "anchorTime") == (
        "${" + FRESH_STAMP + " ? utcTime : event.target.bind.anchorTime}"
    )


def test_update_apl_metadata_degrades_when_duration_disappears(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set(
        {
            "durationMs": 0,
            "elapsedMs": 0,
            "timingStamp": 9,
            "liveStream": True,
            "primaryText": "Live radio",
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "sliderType") == "indeterminate"
    assert _property(commands, None, "audioControlType") == "none"


def test_metadata_refresh_delivers_new_track_timing(client, monkeypatch):
    from skill import device_mapping

    monkeypatch.setenv("ENABLE_APL", "true")
    client.post(
        "/ma/push-url", json={"streamUrl": STREAM, "title": "First"}, headers=AUTH
    )
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    client.post(
        "/ma/push-url",
        json={
            "streamUrl": STREAM,
            "playerId": "Echo Dot 1",
            "title": "Second",
            "queueItemId": "item-99",
            "durationMs": 210000,
            "elapsedMs": 3000,
        },
        headers=AUTH,
    )
    response = invoke(_apl_event())
    commands = [
        command
        for directive in response.get("directives", [])
        for command in directive.get("commands", [])
    ]
    assert _property(commands, None, "durationMs") == 210000
    assert _property(commands, None, "incomingElapsedMs") == 3000
    assert _property(commands, None, "liveStream") is False
    assert _property(commands, None, "sliderType") == "determinate"
    assert _property(commands, None, "audioControlType") == "skip"


@pytest.mark.parametrize(
    ("url", "live", "slider_type"),
    [
        ("https://ma/flow/session/queue/item/Echo.mp3", True, "indeterminate"),
        ("https://ma/source/session/source/Echo.mp3", True, "indeterminate"),
        ("https://ma/pluginsource/session/source/Echo.mp3", True, "indeterminate"),
        ("https://ma/announcement/session/Echo.mp3", True, "indeterminate"),
        ("https://ma/single/session/queue/item/Echo.mp3", True, "indeterminate"),
        ("https://cdn.example.com/song.mp3", False, "determinate"),
        ("https://cdn.example.com/my-flow-file/song.mp3", False, "determinate"),
    ],
)
def test_stream_classification_without_ma_timing(url, live, slider_type):
    info = data._metadata({"streamUrl": url})
    assert info["liveStream"] is live
    assert info["sliderType"] == slider_type


def test_bounded_single_with_track_timing_allows_seek():
    info = data._metadata(
        {
            "streamUrl": "https://ma/single/session/queue/item/Echo.mp3",
            "durationMs": 395000,
        }
    )
    assert info["liveStream"] is False
    assert info["sliderType"] == "determinate"


def test_flow_track_with_ma_duration_is_bounded_with_skip_and_seek():
    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "Sinful!",
            "durationMs": 395000,
            "elapsedMs": 22000,
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    item = document["mainTemplate"]["items"][0]
    assert item["liveStream"] is False
    assert item["sliderType"] == "determinate"
    assert item["audioControlType"] == "skip"
    assert item["durationMs"] == 395000
    slider = _slider(document)
    assert [command["when"] for command in slider["onUpCommand"]] == [
        "${!liveStream}"
    ] * 4
    assert slider["onUpCommand"][-1] == {
        "type": "SendEvent",
        "when": "${!liveStream}",
        "arguments": ["Transport", "seek", "${sliderThumbPosition}"],
    }
    assert not _has_video_or_control_media(document)


@pytest.mark.parametrize(
    "hint",
    [{"live": True}, {"mediaType": "radio"}, {"media_type": "radio"}],
)
def test_live_radio_hint_keeps_indeterminate_bar_without_seek(hint):
    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "Radio",
            "durationMs": 395000,
            "elapsedMs": 22000,
            **hint,
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    item = document["mainTemplate"]["items"][0]
    assert item["liveStream"] is True
    assert item["sliderType"] == "indeterminate"
    assert item["audioControlType"] == "none"
    assert item["durationMs"] == 0
    slider = _slider(document)
    assert [command["when"] for command in slider["onUpCommand"]] == [
        "${!liveStream}"
    ] * 4
    assert slider["onUpCommand"][-1]["type"] == "SendEvent"
    assert not _has_video_or_control_media(document)


@pytest.mark.parametrize(
    ("payload", "live", "slider_type", "duration"),
    [
        ({"durationMs": 350133}, False, "determinate", 350133),
        ({"durationMs": 350133, "live": False}, False, "determinate", 350133),
        ({"durationMs": 350133, "live": True}, True, "indeterminate", 0),
        ({"durationMs": 350133, "mediaType": "track"}, False, "determinate", 350133),
        (
            {"durationMs": 350133, "mediaType": MediaType.RADIO},
            True,
            "indeterminate",
            0,
        ),
        (
            {"durationMs": 350133, "live": False, "mediaType": "radio"},
            False,
            "determinate",
            350133,
        ),
        ({"durationMs": 0, "live": False}, True, "indeterminate", 0),
        ({}, True, "indeterminate", 0),
    ],
)
def test_flow_stream_classification_hints(payload, live, slider_type, duration):
    info = data._metadata({"streamUrl": "https://ma/flow/s/q/i/Echo.wav", **payload})
    assert info["liveStream"] is live
    assert info["sliderType"] == slider_type
    assert info["durationMs"] == duration


def test_source_stream_stays_live_despite_duration():
    info = data._metadata(
        {"streamUrl": "https://ma/source/session/linein/Echo.mp3", "durationMs": 5000}
    )
    assert info["liveStream"] is True


def test_push_without_timing_uses_ma_control_fallback(client, monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "secret-token")
    flow_url = "https://streams.example.com/music/flow/UudpmUCB/q/G0911B06105306HE.wav"
    fallback = {
        "durationMs": 350133,
        "elapsedMs": 12000,
        "queueItemId": "qi-42",
        "mediaType": "track",
    }
    lookup = MagicMock(return_value=fallback)
    monkeypatch.setattr(ma_control, "get_stream_track_timing", lookup)

    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": flow_url,
            "title": "Sinful!",
            "artist": "Pete Wylie",
            "album": "Now 7",
            "playerId": "pl0d5d542c029f",
            "canSkipSpeech": True,
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    lookup.assert_called_once()
    assert lookup.call_args.args[1] == "pl0d5d542c029f"
    assert lookup.call_args.kwargs == {
        "expected_title": "Sinful!",
        "expected_queue_item_id": None,
    }
    snapshot = shared_store.get_player_snapshot("pl0d5d542c029f")
    assert snapshot["durationMs"] == 350133
    assert snapshot["elapsedMs"] == 12000
    assert snapshot["queueItemId"] == "qi-42"

    info = data._metadata(snapshot)
    assert info["durationMs"] == 350133
    assert info["queueItemId"] == "qi-42"
    assert info["liveStream"] is False
    assert info["sliderType"] == "determinate"

    data.begin_request()
    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert item["sliderType"] == "determinate"
    assert item["liveStream"] is False
    assert item["audioControlType"] == "skip"
    assert item["durationMs"] == 350133


def test_push_with_explicit_timing_skips_control_fallback(client, monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "secret-token")
    lookup = MagicMock(return_value={"durationMs": 1, "queueItemId": "wrong"})
    monkeypatch.setattr(ma_control, "get_stream_track_timing", lookup)
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": STREAM,
            "playerId": "pl1",
            "durationMs": 210000,
            "elapsedMs": 5000,
            "queueItemId": "item-1",
        },
        headers=AUTH,
    )
    assert response.status_code == 200
    lookup.assert_not_called()
    snapshot = shared_store.get_player_snapshot("pl1")
    assert snapshot["durationMs"] == 210000
    assert snapshot["elapsedMs"] == 5000
    assert snapshot["queueItemId"] == "item-1"


def test_live_radio_push_without_timing_stays_indeterminate(client, monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "secret-token")
    monkeypatch.setattr(
        ma_control,
        "get_stream_track_timing",
        MagicMock(return_value={"elapsedMs": 45000, "mediaType": "radio"}),
    )
    flow_url = "https://streams.example.com/music/flow/radio-sess/q/G0911.wav"
    response = client.post(
        "/ma/push-url",
        json={"streamUrl": flow_url, "title": "Radio", "playerId": "pl-radio"},
        headers=AUTH,
    )
    assert response.status_code == 200
    snapshot = shared_store.get_ma()
    info = data._metadata(snapshot)
    assert info["liveStream"] is True
    assert info["sliderType"] == "indeterminate"
    assert info["durationMs"] == 0

    data.begin_request()
    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert item["sliderType"] == "indeterminate"
    assert item["liveStream"] is True
    assert item["audioControlType"] == "none"


def test_push_without_timing_degrades_cleanly_when_fallback_unavailable(
    client, monkeypatch
):
    monkeypatch.setattr(
        ma_control, "get_stream_track_timing", MagicMock(return_value={})
    )
    response = client.post(
        "/ma/push-url",
        json={"streamUrl": STREAM, "title": "Flow track", "playerId": "pl-x"},
        headers=AUTH,
    )
    assert response.status_code == 200
    info = data._metadata(shared_store.get_ma())
    assert info["durationMs"] == 0
    assert info["liveStream"] is True
    assert info["sliderType"] == "indeterminate"


def test_update_apl_metadata_tracks_live_stream_switch(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set(
        {
            "durationMs": 395000,
            "elapsedMs": 0,
            "timingStamp": 5,
            "liveStream": False,
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "liveStream") is False
    assert _property(commands, None, "audioControlType") == "skip"
    assert _property(commands, None, "sliderType") == "determinate"

    # A live track with MA timing stays determinate but must lose prev/next.
    data._request_info.set(
        {
            "durationMs": 210000,
            "elapsedMs": 0,
            "timingStamp": 6,
            "liveStream": True,
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "liveStream") is True
    assert _property(commands, None, "audioControlType") == "none"
    assert _property(commands, None, "sliderType") == "determinate"

    # Without MA duration on a live stream, degrade to indeterminate.
    data._request_info.set(
        {"durationMs": 0, "elapsedMs": 0, "timingStamp": 7, "liveStream": True}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "audioControlType") == "none"
    assert _property(commands, None, "sliderType") == "indeterminate"


def test_runtime_visibility_transitions_on_one_rendered_document(monkeypatch):
    """All variants inflate once; dynamic display bindings switch them on refresh."""
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma({"streamUrl": STREAM, "title": "Track", "durationMs": 395000})
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    containers = _containers(document)
    assert (
        containers[0]["display"]
        == "${sliderType != 'indeterminate' ? 'normal' : 'none'}"
    )
    assert (
        containers[2]["display"]
        == "${sliderType == 'indeterminate' ? 'normal' : 'none'}"
    )
    assert "when" not in containers[0]
    assert "when" not in containers[2]

    bounded_controls = containers[0]["items"][0]["item"][1]
    live_controls = containers[0]["items"][0]["item"][2]
    indeterminate_controls = containers[2]["items"][1]
    assert bounded_controls["display"] == "${!liveStream ? 'normal' : 'none'}"
    assert (
        bounded_controls["secondaryControls"]
        == "${audioControlType == 'skip' ? 'skip' : 'none'}"
    )
    assert "skip" in bounded_controls["secondaryControlsAVGLeft"]
    assert "skip" in bounded_controls["secondaryControlsAVGRight"]
    assert bounded_controls["secondaryControlsLeftAction"]["arguments"] == [
        "Transport",
        "previous",
    ]
    assert bounded_controls["secondaryControlsRightAction"]["arguments"] == [
        "Transport",
        "next",
    ]
    assert live_controls["display"] == "${liveStream ? 'normal' : 'none'}"
    assert live_controls["secondaryControls"] == "none"
    assert indeterminate_controls["type"] == "AlexaTransportControls"
    assert indeterminate_controls["secondaryControls"] == "none"
    assert (
        indeterminate_controls["playPauseToggleButtonId"]
        == "indeterminatePlayPauseToggleButtonId"
    )
    assert containers[2]["items"][0]["progressBarType"] == "indeterminate"
    assert {
        bounded_controls["playPauseToggleButtonId"],
        live_controls["playPauseToggleButtonId"],
        indeterminate_controls["playPauseToggleButtonId"],
    } == {
        "playPauseToggleButtonId",
        "livePlayPauseToggleButtonId",
        "indeterminatePlayPauseToggleButtonId",
    }
    for controls in (bounded_controls, live_controls, indeterminate_controls):
        assert controls["primaryControlPauseAction"]["arguments"] == [
            "Transport",
            "pause",
        ]
        assert controls["primaryControlPlayAction"]["arguments"] == [
            "Transport",
            "play",
        ]
        assert "mediaComponentId" not in controls

    # Bounded (determinate + prev/next) -> live with MA timing (determinate, play/pause only)
    data._request_info.set(
        {"durationMs": 210000, "elapsedMs": 0, "timingStamp": 6, "liveStream": True}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "sliderType") == "determinate"
    assert _property(commands, None, "liveStream") is True
    assert _property(commands, None, "audioControlType") == "none"

    # -> live without MA timing (indeterminate bar + play/pause only)
    data._request_info.set(
        {"durationMs": 0, "elapsedMs": 0, "timingStamp": 7, "liveStream": True}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "sliderType") == "indeterminate"
    assert _property(commands, None, "liveStream") is True

    # -> back to bounded with MA timing (determinate + prev/next)
    data._request_info.set(
        {"durationMs": 395000, "elapsedMs": 0, "timingStamp": 8, "liveStream": False}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, None, "sliderType") == "determinate"
    assert _property(commands, None, "liveStream") is False
    assert _property(commands, None, "audioControlType") == "skip"


def test_timing_age_accounts_for_delayed_render_and_pause():
    pushed_at = time.time() - 60
    info = data._metadata(
        {
            "streamUrl": STREAM,
            "durationMs": 395000,
            "elapsedMs": 22000,
            "timestamp": pushed_at,
        }
    )
    assert 59000 <= info["timingAgeMs"] <= 61000
    data._request_info.set(info)

    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert 59000 <= item["timingAgeMs"] <= 61000
    parameters = {
        param["name"]
        for param in _directive(builder).document["layouts"]["AudioPlayer"][
            "parameters"
        ]
    }
    assert "timingAgeMs" in parameters

    # A paused render must not count the time spent paused as playback.
    paused = ResponseFactory()
    apl.add_apl(paused, start_paused=True)
    assert _directive(paused).document["mainTemplate"]["items"][0]["timingAgeMs"] == 0


def test_metadata_refresh_updates_timing_age(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set(
        {
            "durationMs": 395000,
            "elapsedMs": 22000,
            "timingAgeMs": 1500,
            "timingStamp": 5,
            "liveStream": False,
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    assert _property(_commands(builder), None, "timingAgeMs") == 1500


def test_duration_refresh_keeps_bounded_total(monkeypatch):
    """totalMs derives solely from MA's durationMs on every refresh."""
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {
            "streamUrl": STREAM,
            "title": "Song",
            "durationMs": 395000,
            "elapsedMs": 22000,
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    binds = _bind(document)
    assert binds["totalMs"] == "${durationMs > 0 ? durationMs : 0}"
    data._request_info.set(
        {
            "durationMs": 395000,
            "elapsedMs": 22000,
            "timingStamp": shared_store.get_ma()["version"],
            "liveStream": False,
        }
    )
    refresh = ResponseFactory()
    util.update_apl_metadata(refresh)
    commands = _commands(refresh)
    duration = _property(commands, None, "durationMs")
    total = duration if duration > 0 else 0
    assert total == 395000


def test_oversized_timing_values_do_not_break_alexa_push():
    from music_assistant_api import ma_routes

    assert ma_routes.track_timing({"durationMs": 10**400, "elapsedMs": 10**400}) == {}


def test_sample_age_requires_a_valid_elapsed_sample():
    pushed_at = time.time() - 60
    missing = data._metadata(
        {"streamUrl": STREAM, "durationMs": 395000, "timestamp": pushed_at}
    )
    assert missing["elapsedMs"] == 0
    assert missing["timingAgeMs"] == 0
    invalid = data._metadata(
        {
            "streamUrl": STREAM,
            "durationMs": 395000,
            "elapsedMs": "unknown",
            "timestamp": pushed_at,
        }
    )
    assert invalid["timingAgeMs"] == 0
    explicit_zero = data._metadata(
        {
            "streamUrl": STREAM,
            "durationMs": 395000,
            "elapsedMs": 0,
            "timestamp": pushed_at,
        }
    )
    assert 59000 <= explicit_zero["timingAgeMs"] <= 61000


def test_paused_document_holds_position_across_refreshes():
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    binds = _bind(document)
    assert "(paused ? 0 : timingAgeMs)" in binds["timingAnchor"]
    assert binds["progressMs"] == (
        "${Math.max(0, progressAnchor + ((paused ? pausedAt : utcTime) - anchorTime))}"
    )
    assert not _has_video_or_control_media(document)


def test_paused_session_new_render_uses_reported_offset(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    track = "https://streams.example.com/music/single/session/queue/item/Echo.mp3"
    shared_store.set_ma(
        {
            "streamUrl": track,
            "queueItemId": "item-A",
            "durationMs": 395000,
            "elapsedMs": 22000,
        }
    )
    player_id = "Echo Dot 1"
    shared_store.set_report(player_id, "PAUSED", 110_000, track)
    data.select_stream(shared_store.get_ma())
    builder = ResponseFactory()
    util.pause(None, builder, supports_apl=True, session_new=True, player_id=player_id)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert item["paused"] is True
    assert item["elapsedMs"] == 110_000
    assert item["timingAgeMs"] == 0
    assert item["queueItemId"] == "item-A"
    assert item["incomingQueueItemId"] == "item-A"
    assert item["incomingElapsedMs"] == 110_000
    # A report for a different stream is never reused as the paused position.
    shared_store.set_report(
        player_id, "PAUSED", 110_000, "http://ma.local:8097/other.mp3"
    )
    builder = ResponseFactory()
    util.pause(None, builder, supports_apl=True, session_new=True, player_id=player_id)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert item["elapsedMs"] == 22000


def test_refresh_does_not_overwrite_paused_elapsed(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set(
        {
            "durationMs": 395000,
            "elapsedMs": 22000,
            "timingStamp": 5,
            "liveStream": False,
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert not [c for c in commands if "when" in c]
    assert _property(commands, None, "elapsedMs") == (
        "${event.target.bind.incomingElapsedMs}"
    )
    assert _property(commands, None, "timingStamp") == (
        "${event.target.bind.incomingTimingStamp}"
    )
    document = apl._load_apl_template()
    binds = _bind(document)
    assert binds["acceptedQueueItemId"] == "${queueItemId}"
    assert binds["elapsedMs"] == "${elapsedMs}"
    assert binds["timingStamp"] == "${timingStamp}"


def test_paused_report_matches_playback_query_and_flow_clock():
    from skill import lambda_function

    flow = "https://streams.example.com/flow/session/queue/item/Echo.mp3?token=new"
    player_id = "Echo Dot 1"
    snapshot = {
        "streamUrl": flow,
        "queueItemId": "item-A",
        "durationMs": 395000,
        "elapsedMs": 22000,
        "timestamp": time.time() - 60,
    }
    shared_store.set_ma(snapshot)
    data.select_stream(snapshot)
    shared_store.set_report(player_id, "PAUSED", 900_000, flow)
    # A raw cumulative flow offset must not be used as track elapsed time.
    assert util._paused_offset_ms(player_id) is None
    # A report recorded with a track-relative offset uses that instead.
    shared_store.set_report(
        player_id,
        "PAUSED",
        900_000,
        flow,
        track_offset_ms=88_000,
        queue_item_id="item-A",
    )
    assert util._paused_offset_ms(player_id) == 88_000
    # A changed queue item invalidates the old track-relative offset.
    data.select_stream({**snapshot, "queueItemId": "item-B", "elapsedMs": 3000})
    assert util._paused_offset_ms(player_id) is None
    data.select_stream(snapshot)
    # A changed playback query invalidates the old paused report.
    shared_store.set_report(
        player_id,
        "PAUSED",
        900_000,
        flow.replace("token=new", "token=old"),
        track_offset_ms=88_000,
        queue_item_id="item-A",
    )
    assert util._paused_offset_ms(player_id) is None
    # The screen report handler derives a track-relative offset for flow pauses.
    components = {"maReport": f"900000|false|0|{int(time.time() * 1000)}"}
    aged_info = data._metadata({**snapshot, "timestamp": time.time() - 60})
    lambda_function._record_screen_report(player_id, components, flow, aged_info)
    report = shared_store.get_report(player_id)
    assert report["offsetMs"] == 900_000
    assert 80_000 <= report["trackOffsetMs"] <= 95_000
    # Subsequent paused refreshes keep the position captured at the transition.
    time.sleep(0.05)
    lambda_function._record_screen_report(player_id, components, flow, aged_info)
    assert (
        shared_store.get_report(player_id)["trackOffsetMs"] == report["trackOffsetMs"]
    )
    # A .flac URL is normalized to the rewritten .mp3 metadata URL.
    lambda_function._record_screen_report(
        player_id, components, flow.replace(".mp3", ".flac"), aged_info
    )
    assert (
        shared_store.get_report(player_id)["trackOffsetMs"] == report["trackOffsetMs"]
    )
    # A later pause with a changed raw stream offset re-derives the position
    # instead of retaining the earlier pause's captured offset.
    shared_store.set_report(
        player_id,
        "PAUSED",
        900_000,
        flow,
        track_offset_ms=70_000,
        queue_item_id="item-A",
    )
    later = {"maReport": f"1280000|false|0|{int(time.time() * 1000)}"}
    lambda_function._record_screen_report(player_id, later, flow, aged_info)
    assert shared_store.get_report(player_id)["trackOffsetMs"] > 75_000
    # An empty queue-item identity never reuses the previous track's offset.
    data.select_stream({**snapshot, "queueItemId": ""})
    shared_store.set_report(
        player_id,
        "PAUSED",
        900_000,
        flow,
        track_offset_ms=88_000,
        queue_item_id="item-A",
    )
    assert util._paused_offset_ms(player_id) is None
    # Bounded streams keep the device's track-relative offset unchanged.
    bounded = "https://streams.example.com/music/single/session/queue/item/Echo.mp3"
    data.select_stream({**snapshot, "streamUrl": bounded})
    lambda_function._record_screen_report(player_id, components, bounded)
    assert shared_store.get_report(player_id)["trackOffsetMs"] is None
    assert util._paused_offset_ms(player_id) == 900_000


def test_paused_playing_paused_advances_only_playing_time(monkeypatch):
    from skill import lambda_function

    flow = "https://streams.example.com/flow/session/queue/item/Echo.mp3?token=new"
    player_id = "Echo Dot 1"
    snapshot = {
        "streamUrl": flow,
        "queueItemId": "item-A",
        "durationMs": 395000,
        "elapsedMs": 22000,
        "timestamp": 0,
    }
    clock = {"now": 0.0}
    monkeypatch.setattr(lambda_function.time, "time", lambda: clock["now"])
    monkeypatch.setattr(data.time, "time", lambda: clock["now"])
    shared_store.set_ma(snapshot)
    data.select_stream(snapshot)
    report = lambda_function._record_screen_report

    # t=0: MA pushes 22000 ms; t=30 s: first pause -> 52000 ms anchor.
    clock["now"] = 30.0
    report(player_id, {"maReport": "100000|false|0|30000"}, flow)
    assert shared_store.get_report(player_id)["trackOffsetMs"] == 52_000
    # t=40 s: playback resumes; an intermediate PLAYING report at t=50 s must
    # not lose the elapsed playing time; t=60 s: second pause -> 72000 ms.
    clock["now"] = 40.0
    report(player_id, {"maReport": "110000|true|0|40000"}, flow)
    clock["now"] = 50.0
    report(player_id, {"maReport": "120000|true|0|50000"}, flow)
    clock["now"] = 60.0
    report(player_id, {"maReport": "130000|false|0|60000"}, flow)
    assert shared_store.get_report(player_id)["trackOffsetMs"] == 72_000
    assert util._paused_offset_ms(player_id) == 72_000


def test_fresh_ma_timing_supersedes_retained_pause_anchor(monkeypatch):
    from skill import lambda_function

    flow = "https://streams.example.com/flow/session/queue/item/Echo.mp3?token=new"
    player_id = "Echo Dot 1"
    snapshot = {
        "streamUrl": flow,
        "queueItemId": "item-A",
        "durationMs": 395000,
        "elapsedMs": 22000,
        "timestamp": 0,
    }
    clock = {"now": 0.0}
    monkeypatch.setattr(lambda_function.time, "time", lambda: clock["now"])
    monkeypatch.setattr(data.time, "time", lambda: clock["now"])
    shared_store.set_ma(snapshot)
    data.select_stream(snapshot)
    report = lambda_function._record_screen_report

    clock["now"] = 30.0
    report(player_id, {"maReport": "100000|false|0|30000"}, flow)
    clock["now"] = 40.0
    report(player_id, {"maReport": "110000|true|0|40000"}, flow)
    # A fresh MA push for the same queue item supersedes the retained anchor,
    # even when a PLAYING report arrives between the push and the next pause.
    clock["now"] = 55.0
    fresh = {**snapshot, "elapsedMs": 200000, "timestamp": 55.0}
    shared_store.set_ma(fresh)
    data.select_stream(shared_store.get_ma())
    report(player_id, {"maReport": "125000|true|0|55000"}, flow)
    clock["now"] = 65.0
    report(player_id, {"maReport": "135000|false|0|65000"}, flow)
    expected = 200_000 + (65 - 55) * 1000
    assert shared_store.get_report(player_id)["trackOffsetMs"] == expected
    assert util._paused_offset_ms(player_id) == expected


def test_partial_timing_push_preserves_retained_pause_anchor(monkeypatch):
    from skill import lambda_function

    flow = "https://streams.example.com/flow/session/queue/item/Echo.mp3?token=new"
    player_id = "Echo Dot 1"
    snapshot = {
        "streamUrl": flow,
        "queueItemId": "item-A",
        "durationMs": 395000,
        "elapsedMs": 22000,
        "timestamp": 0,
    }
    clock = {"now": 0.0}
    monkeypatch.setattr(lambda_function.time, "time", lambda: clock["now"])
    monkeypatch.setattr(data.time, "time", lambda: clock["now"])
    shared_store.set_ma(snapshot)
    data.select_stream(snapshot)
    report = lambda_function._record_screen_report

    clock["now"] = 30.0
    report(player_id, {"maReport": "100000|false|0|30000"}, flow)
    clock["now"] = 40.0
    report(player_id, {"maReport": "110000|true|0|40000"}, flow)
    # A same-item push with only durationMs must not erase the retained anchor.
    clock["now"] = 60.0
    partial = {"streamUrl": flow, "queueItemId": "item-A", "durationMs": 395000}
    shared_store.set_ma(partial)
    data.select_stream(shared_store.get_ma())
    report(player_id, {"maReport": "130000|false|0|60000"}, flow)
    assert shared_store.get_report(player_id)["trackOffsetMs"] == 72_000
    assert util._paused_offset_ms(player_id) == 72_000
    # An explicit elapsedMs=0 is a valid sample and supersedes the old anchor.
    zero = {**partial, "elapsedMs": 0}
    shared_store.set_ma(zero)
    data.select_stream(shared_store.get_ma())
    report(player_id, {"maReport": "130000|false|0|60000"}, flow)
    assert shared_store.get_report(player_id)["trackOffsetMs"] == 0


def test_component_side_acceptance_holds_paused_position():
    """Refresh conditions live in `value`, never in inflation-time `when`."""
    document = apl._load_apl_template()
    commands = util._apl_timing_commands({"durationMs": 0, "elapsedMs": 0})
    assert not [c for c in commands if "when" in c]
    assert _property(commands, None, "elapsedMs") == (
        "${event.target.bind.incomingElapsedMs}"
    )
    assert _property(commands, None, "progressAnchor") == (
        "${" + FRESH_STAMP + " ? event.target.bind.timingAnchor "
        ": event.target.bind.progressAnchor}"
    )
    binds = _bind(document)
    assert binds["pausedAt"] == "${utcTime}"
    assert binds["progressMs"] == (
        "${Math.max(0, progressAnchor + ((paused ? pausedAt : utcTime) - anchorTime))}"
    )
