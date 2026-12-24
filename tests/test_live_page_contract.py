"""Tests for the MA 2.11 live-page push/control/playback-state contract."""

import pytest

import shared_store
from test_playback import AUTH

STREAM = "https://streams.example.com/music/flow/session/queue/item/Echo%20Dot%201.mp3"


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
