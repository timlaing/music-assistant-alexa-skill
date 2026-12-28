"""Tests for APL slider timing driven by Music Assistant's track duration/position."""

import json

import pytest

import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl, data, util
from test_live_page_contract import STREAM, _apl_event
from test_playback import AUTH, invoke

EXPECTED_PROGRESS = (
    "${event.paused ? videoProgressValue : (durationSeconds > 0 ? "
    "Math.min(durationSeconds, Math.max(0, progressAnchor + (utcTime - anchorTime) / 1000)) : 0)}"
)


def _directive(response_builder):
    return response_builder.response.directives[0]


def _video(document):
    return document["layouts"]["AudioPlayer"]["item"][0]["items"][2]["items"][1][
        "items"
    ][0]


def _bind(document):
    return {
        entry["name"]: entry["value"]
        for entry in document["layouts"]["AudioPlayer"]["item"][0]["bind"]
    }


def _commands(response_builder):
    return _directive(response_builder).commands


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
        ({"durationMs": 395000, "elapsedMs": 22000}, 395.0, 22.0),
        ({"durationMs": 395000, "elapsedMs": 500000}, 395.0, 395.0),
        ({"durationMs": 395000}, 395.0, 0.0),
        ({"elapsedMs": 22000}, 0.0, 22.0),
        ({}, 0.0, 0.0),
        ({"durationMs": -100, "elapsedMs": -100}, 0.0, 0.0),
    ],
)
def test_metadata_converts_and_clamps_timing(payload, duration, elapsed):
    info = data._metadata(payload)
    assert info["durationSeconds"] == duration
    assert info["elapsedSeconds"] == elapsed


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
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert item["durationSeconds"] == 395.0
    assert item["elapsedSeconds"] == 22.0
    assert item["timingStamp"] == shared_store.get_ma()["version"]
    assert item["sliderType"] == "determinate"

    document = _directive(builder).document
    binds = _bind(document)
    assert binds["videoTotalValue"] == "${durationSeconds}"
    assert binds["videoProgressValue"] == "${elapsedSeconds}"
    assert binds["progressAnchor"] == "${elapsedSeconds}"
    assert binds["anchorTime"] == "${utcTime}"
    assert binds["lastTimingStamp"] == "${timingStamp}"

    video = _video(document)
    assert "event.duration" not in json.dumps(video)
    assert video["onTimeUpdate"][0]["value"].startswith("${event.currentTime}|")
    assert video["onTimeUpdate"][-1]["value"] == EXPECTED_PROGRESS
    reanchor = [
        command
        for command in video["onTimeUpdate"]
        if command.get("when") == "${timingStamp != lastTimingStamp}"
    ]
    assert {command["property"] for command in reanchor} == {
        "progressAnchor",
        "anchorTime",
        "lastTimingStamp",
    }

    slider = document["layouts"]["AudioPlayer"]["item"][0]["items"][2]["items"][1][
        "items"
    ][1]["items"][0]["item"][0]
    assert slider["type"] == "AlexaSlider"
    assert slider["progressValue"] == "${videoProgressValue}"
    assert slider["totalValue"] == "${videoTotalValue}"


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
    assert item["durationSeconds"] == 0
    assert item["sliderType"] == "indeterminate"
    assert "event.duration" not in json.dumps(document)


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
    assert _property(commands, "AudioPlayerRoot", "durationSeconds") == 395.0
    assert _property(commands, "AudioPlayerRoot", "elapsedSeconds") == 22.0
    assert (
        _property(commands, "AudioPlayerRoot", "timingStamp")
        == shared_store.get_ma()["version"]
    )
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"
    assert _property(commands, "AudioPlayerState", "videoTotalValue") == 395.0
    # The local progress clock is re-anchored by the APL document only when
    # timingStamp changes; an ordinary refresh must not drag progress backwards.
    assert not [
        command
        for command in commands
        if command.get("componentId") == "AudioPlayerState"
        and command.get("property")
        in {"videoProgressValue", "progressAnchor", "anchorTime"}
    ]


def test_update_apl_metadata_degrades_when_duration_disappears(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set(
        {
            "durationSeconds": 0,
            "elapsedSeconds": 0,
            "timingStamp": 9,
            "primaryText": "Live radio",
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _commands(builder)
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "indeterminate"
    assert _property(commands, "AudioPlayerState", "videoTotalValue") == 0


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
    assert _property(commands, "AudioPlayerRoot", "durationSeconds") == 210.0
    assert _property(commands, "AudioPlayerRoot", "elapsedSeconds") == 3.0
    assert _property(commands, "AudioPlayerRoot", "sliderType") == "determinate"
    assert _property(commands, "AudioPlayerState", "videoTotalValue") == 210.0
