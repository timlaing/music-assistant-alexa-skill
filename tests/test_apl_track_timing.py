"""Tests for APL slider timing driven by Music Assistant's track duration/position."""

import time

import pytest

import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl, data, util
from test_live_page_contract import STREAM, _apl_event
from test_playback import AUTH, invoke

BOUNDED_FALLBACK_WHEN = "${!liveStream && durationMs <= 0}"
EXPECTED_PROGRESS = (
    "${event.paused ? videoProgressValue : (durationMs > 0 ? "
    "Math.min(durationMs, Math.max(0, progressAnchor + (utcTime - anchorTime))) "
    ": (liveStream ? 0 : event.currentTime))}"
)


def _directive(response_builder):
    return response_builder.response.directives[0]


def _video(document):
    return document["layouts"]["AudioPlayer"]["item"][0]["items"][2]["items"][1][
        "items"
    ][0]


def _containers(document):
    return document["layouts"]["AudioPlayer"]["item"][0]["items"][2]["items"][1][
        "items"
    ]


def _bind(document):
    return {
        entry["name"]: entry["value"]
        for entry in document["layouts"]["AudioPlayer"]["item"][0]["bind"]
    }


def _commands(response_builder):
    return _directive(response_builder).commands


def _duration_fallbacks(node):
    """Find every command that reads event.duration in an APL document."""
    if isinstance(node, dict):
        if node.get("value") == "${event.duration}":
            yield node
        for child in node.values():
            yield from _duration_fallbacks(child)
    elif isinstance(node, list):
        for child in node:
            yield from _duration_fallbacks(child)


def _property(commands, component_id, prop):
    for command in commands:
        if (
            command.get("type") == "SetValue"
            and command.get("componentId") == component_id
            and command.get("property") == prop
        ):
            return command["value"]
    return None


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

    binds = _bind(document)
    assert binds["paused"] == "${paused}"
    assert binds["timingAnchor"] == (
        "${Math.min(durationMs > 0 ? durationMs : elapsedMs + (paused ? 0 : timingAgeMs), elapsedMs + (paused ? 0 : timingAgeMs))}"
    )
    assert binds["videoProgressValue"] == "${paused ? progressAnchor : timingAnchor}"
    assert binds["progressAnchor"] == "${timingAnchor}"
    assert binds["anchorTime"] == "${utcTime}"
    assert binds["lastTimingStamp"] == 0
    assert binds["wasPaused"] is False
    assert binds["mediaTotalMs"] == 0
    assert binds["videoTotalValue"] == (
        "${durationMs > 0 ? durationMs : (liveStream ? 0 : mediaTotalMs)}"
    )

    video = _video(document)
    fallbacks = list(_duration_fallbacks(video))
    assert fallbacks
    assert all(command["when"] == BOUNDED_FALLBACK_WHEN for command in fallbacks)
    assert all(command["property"] == "mediaTotalMs" for command in fallbacks)
    assert video["onTimeUpdate"][0]["value"].startswith("${event.currentTime}|")
    assert video["onTimeUpdate"][-1]["value"] == EXPECTED_PROGRESS
    resume = [
        command
        for command in video["onTimeUpdate"]
        if command.get("when") == "${wasPaused && !event.paused}"
    ]
    assert {command["property"] for command in resume} == {
        "progressAnchor",
        "anchorTime",
        "wasPaused",
    }
    assert any(
        command.get("when") == "${event.paused}"
        and command.get("property") == "wasPaused"
        for command in video["onTimeUpdate"]
    )
    assert any(
        command.get("property") == "wasPaused" and command.get("value") is True
        for command in video["onPause"]
    )
    reanchor = [
        command
        for command in video["onTimeUpdate"]
        if command.get("when") == "${timingStamp != lastTimingStamp}"
    ]
    assert {command["property"] for command in reanchor} == {
        "progressAnchor",
        "anchorTime",
        "mediaTotalMs",
        "lastTimingStamp",
    }
    assert (
        next(
            command["value"]
            for command in reanchor
            if command["property"] == "progressAnchor"
        )
        == "${timingAnchor}"
    )

    fail = video["onTrackFail"]
    assert not [
        command for command in fail if command.get("property") == "videoTotalValue"
    ]
    assert any(
        command.get("property") == "mediaTotalMs" and command.get("value") == 0
        for command in fail
    )

    slider = _containers(document)[1]["items"][0]["item"][0]
    assert slider["type"] == "AlexaSlider"
    assert slider["progressValue"] == "${videoProgressValue}"
    assert slider["totalValue"] == "${videoTotalValue}"
    assert [command["when"] for command in slider["onUpCommand"]] == [
        "${!liveStream}"
    ] * 4
    assert slider["onUpCommand"][0]["command"] == "seek"
    assert (
        slider["onUpCommand"][0]["value"]
        == "${sliderThumbPosition - videoProgressValue}"
    )
    assert [
        command["property"]
        for command in slider["onUpCommand"]
        if command["type"] == "SetValue"
    ] == ["progressAnchor", "anchorTime", "videoProgressValue"]
    assert slider["onUpCommand"][-1]["value"] == "${sliderThumbPosition}"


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
    # event.duration is only read behind the bounded-stream guard.
    fallbacks = list(_duration_fallbacks(document))
    assert fallbacks
    assert all(command["when"] == BOUNDED_FALLBACK_WHEN for command in fallbacks)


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
    assert _property(commands, "AudioPlayerRoot", "durationMs") == 395000
    assert _property(commands, "AudioPlayerRoot", "incomingElapsedMs") == 22000
    assert (
        _property(commands, "AudioPlayerRoot", "incomingTimingStamp")
        == shared_store.get_ma()["version"]
    )
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"
    # videoTotalValue stays bound to the document so a bounded media-reported
    # total survives refreshes while paused.
    assert not [
        command
        for command in commands
        if command.get("componentId") == "AudioPlayerState"
    ]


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
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "indeterminate"
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "none"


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
    assert _property(commands, "AudioPlayerRoot", "durationMs") == 210000
    assert _property(commands, "AudioPlayerRoot", "incomingElapsedMs") == 3000
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "none"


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


def test_live_stream_with_ma_timing_shows_track_duration_without_seek():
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
    item = document["mainTemplate"]["items"][0]
    assert item["liveStream"] is True
    assert item["sliderType"] == "determinate"
    assert item["audioControlType"] == "none"
    assert item["durationMs"] == 395000
    slider = _containers(document)[1]["items"][0]["item"][0]
    assert [command["when"] for command in slider["onUpCommand"]] == [
        "${!liveStream}"
    ] * 4
    assert slider["onUpCommand"][0]["command"] == "seek"
    bounded_fallbacks = [
        command
        for command in _video(document)["onTimeUpdate"]
        if command.get("value") == "${event.duration}"
    ]
    assert all(
        command["when"] == BOUNDED_FALLBACK_WHEN for command in bounded_fallbacks
    )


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
    assert _property(commands, "AudioPlayerRoot", "liveStream") is False
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "skip"
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"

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
    assert _property(commands, "AudioPlayerRoot", "liveStream") is True
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "none"
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"

    # Without MA duration on a live stream, degrade to indeterminate.
    data._request_info.set(
        {"durationMs": 0, "elapsedMs": 0, "timingStamp": 7, "liveStream": True}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "none"
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "indeterminate"


def test_runtime_visibility_transitions_on_one_rendered_document(monkeypatch):
    """All variants inflate once; dynamic display bindings switch them on refresh."""
    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma({"streamUrl": STREAM, "title": "Track", "durationMs": 395000})
    builder = ResponseFactory()
    apl.add_apl(builder)
    document = _directive(builder).document
    containers = _containers(document)
    assert (
        containers[1]["display"]
        == "${sliderType != 'indeterminate' ? 'normal' : 'none'}"
    )
    assert (
        containers[3]["display"]
        == "${sliderType == 'indeterminate' ? 'normal' : 'none'}"
    )
    assert "when" not in containers[1]
    assert "when" not in containers[3]

    bounded_controls = containers[1]["items"][0]["item"][1]
    live_controls = containers[1]["items"][0]["item"][2]
    indeterminate_controls = containers[3]["items"][1]
    assert bounded_controls["display"] == "${!liveStream ? 'normal' : 'none'}"
    assert bounded_controls["secondaryControls"] == "${audioControlType}"
    assert live_controls["display"] == "${liveStream ? 'normal' : 'none'}"
    assert live_controls["secondaryControls"] == "none"
    assert indeterminate_controls["type"] == "AlexaTransportControls"
    assert indeterminate_controls["secondaryControls"] == "none"
    assert (
        indeterminate_controls["playPauseToggleButtonId"]
        == "indeterminatePlayPauseToggleButtonId"
    )
    assert containers[3]["items"][0]["progressBarType"] == "indeterminate"
    assert {
        bounded_controls["playPauseToggleButtonId"],
        live_controls["playPauseToggleButtonId"],
        indeterminate_controls["playPauseToggleButtonId"],
    } == {
        "playPauseToggleButtonId",
        "livePlayPauseToggleButtonId",
        "indeterminatePlayPauseToggleButtonId",
    }

    # Bounded (determinate + prev/next) -> live with MA timing (determinate, play/pause only)
    data._request_info.set(
        {"durationMs": 210000, "elapsedMs": 0, "timingStamp": 6, "liveStream": True}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"
    assert _property(commands, "AudioPlayerRoot", "liveStream") is True
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "none"

    # -> live without MA timing (indeterminate bar + play/pause only)
    data._request_info.set(
        {"durationMs": 0, "elapsedMs": 0, "timingStamp": 7, "liveStream": True}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "indeterminate"
    assert _property(commands, "AudioPlayerRoot", "liveStream") is True

    # -> back to bounded with MA timing (determinate + prev/next)
    data._request_info.set(
        {"durationMs": 395000, "elapsedMs": 0, "timingStamp": 8, "liveStream": False}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"
    assert _property(commands, "AudioPlayerRoot", "liveStream") is False
    assert _property(commands, "AudioPlayerRoot", "audioControlType") == "skip"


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
    assert _property(_commands(builder), "AudioPlayerRoot", "timingAgeMs") == 1500


def test_track_fail_preserves_derived_total_on_same_duration_refresh(monkeypatch):
    """Removing the videoTotalValue override keeps the bound total after a refresh."""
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
    video = _video(document)
    assert not [
        command
        for command in video["onTrackFail"]
        if command.get("property") == "videoTotalValue"
    ]
    # Simulate the document's videoTotalValue binding after onTrackFail plus a
    # refresh with unchanged durationMs, liveStream and mediaTotalMs.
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
    duration = _property(commands, "AudioPlayerRoot", "durationMs")
    live_stream = _property(commands, "AudioPlayerRoot", "liveStream")
    media_total = 0  # onTrackFail reset mediaTotalMs
    assert binds["videoTotalValue"] == (
        "${durationMs > 0 ? durationMs : (liveStream ? 0 : mediaTotalMs)}"
    )
    total = duration if duration > 0 else (0 if live_stream else media_total)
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
    video = _video(document)
    binds = _bind(document)
    assert "(paused ? 0 : timingAgeMs)" in binds["timingAnchor"]
    assert binds["videoProgressValue"] == "${paused ? progressAnchor : timingAnchor}"
    on_pause = {
        command.get("property"): command.get("value")
        for command in video["onPause"]
        if command.get("type") == "SetValue"
    }
    assert on_pause["progressAnchor"] == (
        "${durationMs > 0 ? videoProgressValue : event.currentTime}"
    )
    assert on_pause["videoProgressValue"] == (
        "${durationMs > 0 ? videoProgressValue : event.currentTime}"
    )
    assert on_pause["paused"] is True
    assert any(
        command.get("componentId") == "maReport"
        and "${event.currentTime}|false|0|${utcTime}" == command.get("value")
        for command in video["onPause"]
    )
    assert [
        command.get("property")
        for command in video["onTimeUpdate"]
        if command.get("property") == "paused"
    ] == ["paused"]
    assert video["onTimeUpdate"][1]["value"] == "${event.paused}"
    play = video["onPlay"]
    assert next(c for c in play if c.get("property") == "progressAnchor")["value"] == (
        "${videoProgressValue}"
    )
    assert next(c for c in play if c.get("property") == "paused")["value"] is False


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
    staged = _commands(builder)
    assert _property(staged, "AudioPlayerRoot", "incomingElapsedMs") == 22000
    assert _property(staged, "AudioPlayerRoot", "incomingTimingStamp") == 5
    # The refresh only stages timing; component-side acceptance evaluates the
    # live paused state in document component scope.
    document = apl._load_apl_template()
    video = _video(document)
    guard = "${!paused || incomingQueueItemId != acceptedQueueItemId}"
    accept = [
        c
        for c in video["onTimeUpdate"]
        if c.get("when") == guard and c.get("property") in ("elapsedMs", "timingStamp")
    ]
    assert {c["property"] for c in accept} == {"elapsedMs", "timingStamp"}
    assert {c["value"] for c in accept} == {
        "${incomingElapsedMs}",
        "${incomingTimingStamp}",
    }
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
    """A paused 110000 ms position is not replaced by a 22000 ms refresh."""
    document = apl._load_apl_template()
    video = _video(document)
    guard = "${!paused || incomingQueueItemId != acceptedQueueItemId}"
    accept = {
        c["property"]: c["value"]
        for c in video["onTimeUpdate"]
        if c.get("when") == guard
    }
    assert accept == {
        "elapsedMs": "${incomingElapsedMs}",
        "timingStamp": "${incomingTimingStamp}",
    }
    # With paused=true and same queue item, the guard is false and the paused
    # render's elapsedMs/timingStamp binds remain untouched.
    assert _bind(document)["timingAnchor"].startswith(
        "${Math.min(durationMs > 0 ? durationMs : elapsedMs + (paused ? 0 : timingAgeMs)"
    )
