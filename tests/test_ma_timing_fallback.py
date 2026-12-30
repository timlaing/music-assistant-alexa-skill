"""Tests for MA control-API track timing fallback when pushes omit timing (#204)."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from music_assistant_client.exceptions import CannotConnect
from music_assistant_models.errors import MusicAssistantError

import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from music_assistant_api import ma_routes
from skill import apl, data, device_mapping, ma_control, util

from test_apl_track_timing import FRESH_STAMP
from test_live_page_contract import _apl_event
from test_playback import AUTH, invoke

FLOW_URL = (
    "https://streams.example.com/music/flow/session/queue/item/Echo%20Dot%201.mp3"
)
SINGLE_URL = "https://streams.example.com/music/single/session/queue/item/Echo.mp3"


def _fake_client_context(client):
    context = AsyncMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    return lambda *a, **kw: context


def _fake_ma_client(monkeypatch, all_players, player, queue, fail_commands=()):
    async def send_command(command, **kwargs):
        if command in fail_commands:
            raise MusicAssistantError("simulated command failure")
        if command == "players/all":
            return all_players
        if command == "players/get":
            if kwargs.get("player_id") == (player or {}).get("player_id"):
                return player
            return None
        if command == "player_queues/get":
            if queue is not None and kwargs.get("queue_id") == queue.get("queue_id"):
                return queue
            return None
        raise AssertionError(f"Unexpected MA command: {command}")

    client = SimpleNamespace(send_command=AsyncMock(side_effect=send_command))
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    return client


@pytest.fixture
def ma_credentials(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma.internal:8095")
    monkeypatch.setenv("MA_API_TOKEN", "secret-token")


def test_fetch_player_timing_unconfigured(monkeypatch):
    monkeypatch.delenv("MA_API_URL", raising=False)
    monkeypatch.delenv("MA_API_TOKEN", raising=False)
    fetch = AsyncMock()
    monkeypatch.setattr(ma_control, "_fetch_player_timing", fetch)
    assert ma_control.fetch_player_timing(["Echo"]) is None
    fetch.assert_not_called()


def test_fetch_player_timing_resolves_name_and_extracts_bounded_track(
    monkeypatch, ma_credentials
):
    now = time.time()
    all_players = [
        {"player_id": "other", "name": "Kitchen"},
        {"player_id": "ma-echo-1", "name": "Echo Dot 1"},
    ]
    player = {
        "player_id": "ma-echo-1",
        "playback_state": "playing",
        "current_media": {
            "duration": 240,
            "elapsed_time": 30,
            "queue_item_id": "item-9",
            "media_type": "track",
        },
    }
    queue = {
        "queue_id": "ma-echo-1",
        "state": "playing",
        "elapsed_time": 30,
        "elapsed_time_last_updated": now - 10,
        "current_item": {
            "queue_item_id": "item-9",
            "media_item": {"media_type": "track"},
        },
    }
    client = _fake_ma_client(monkeypatch, all_players, player, queue)

    overlay = ma_control.fetch_player_timing(
        ["missing-candidate", "echo dot 1"], stream_url=FLOW_URL
    )
    assert overlay["liveStream"] is False
    assert overlay["durationMs"] == 240000
    # 30s sample plus ~10s elapsed since elapsed_time_last_updated.
    assert 39000 <= overlay["elapsedMs"] <= 40500
    assert overlay["queueItemId"] == "item-9"
    assert overlay["timestamp"] == pytest.approx(time.time(), abs=2)

    calls = [c.args[0] for c in client.send_command.call_args_list]
    assert "players/get" in calls
    assert "player_queues/get" in calls
    for call in client.send_command.call_args_list:
        if call.args[0] == "players/get":
            assert call.kwargs == {"player_id": "ma-echo-1"}

    # Second lookup inside the TTL is served from cache (one extra WebSocket
    # connection avoided), while a new stream URL refetches immediately.
    ma_control.fetch_player_timing(
        ["missing-candidate", "echo dot 1"], stream_url=FLOW_URL
    )
    players_get_calls = [
        c for c in client.send_command.call_args_list if c.args[0] == "players/get"
    ]
    assert len(players_get_calls) == 1

    ma_control.fetch_player_timing(
        ["missing-candidate", "echo dot 1"], stream_url=FLOW_URL + "?next=1"
    )
    players_get_calls = [
        c for c in client.send_command.call_args_list if c.args[0] == "players/get"
    ]
    assert len(players_get_calls) == 2


def test_fetch_player_timing_cache_expires_after_ttl(monkeypatch, ma_credentials):
    player = {
        "player_id": "ma-echo-1",
        "playback_state": "paused",
        "current_media": {"duration": 200, "elapsed_time": 12, "media_type": "track"},
    }
    client = _fake_ma_client(monkeypatch, [], player, None)
    clock = {"now": 1000.0}
    monkeypatch.setattr(ma_control.time, "monotonic", lambda: clock["now"])

    first = ma_control.fetch_player_timing(["ma-echo-1"])
    clock["now"] += 1.0
    second = ma_control.fetch_player_timing(["ma-echo-1"])
    assert first == second
    assert len(client.send_command.call_args_list) <= 6

    before = client.send_command.call_count
    clock["now"] += ma_control._TIMING_TTL + 0.1
    ma_control.fetch_player_timing(["ma-echo-1"])
    assert client.send_command.call_count > before


@pytest.mark.parametrize(
    ("media_type", "duration", "expected_live"),
    [
        ("radio", None, True),
        ("radio", 180, True),  # container duration must not make radio bounded
        ("plugin_source", None, True),
        ("track", 195, False),
    ],
)
def test_extract_player_timing_radio_vs_track(media_type, duration, expected_live):
    player = {
        "player_id": "p1",
        "playback_state": "playing",
        "current_media": {
            "duration": duration,
            "elapsed_time": 15.0,
            "queue_item_id": "q-1",
            "media_type": media_type,
        },
    }
    overlay = ma_control._extract_player_timing(player, None, now=100.0)
    assert overlay["liveStream"] is expected_live
    if expected_live:
        assert overlay["durationMs"] == 0
    else:
        assert overlay["durationMs"] == 195000
        assert overlay["elapsedMs"] == 15000
    assert overlay["queueItemId"] == "q-1"


def test_fetch_player_timing_survives_queue_lookup_failure(monkeypatch, ma_credentials):
    player = {
        "player_id": "p1",
        "playback_state": "paused",
        "current_media": {
            "duration": 180,
            "elapsed_time": 45,
            "queue_item_id": "q-from-player",
            "media_type": "track",
        },
    }
    _fake_ma_client(monkeypatch, [], player, None, fail_commands=("player_queues/get",))
    overlay = ma_control.fetch_player_timing(["p1"])
    assert overlay["durationMs"] == 180000
    assert overlay["elapsedMs"] == 45000
    assert overlay["queueItemId"] == "q-from-player"
    assert overlay["liveStream"] is False


def test_fetch_player_timing_unreachable_is_cached_and_clean(
    monkeypatch, ma_credentials, caplog
):
    async def down(server_url, token, candidates):
        raise CannotConnect("http://user:secret-pass@ma.internal:8095 refused")

    monkeypatch.setattr(ma_control, "_fetch_player_timing", down)
    assert ma_control.fetch_player_timing(["p1"], stream_url=FLOW_URL) is None
    assert ma_control.fetch_player_timing(["p1"], stream_url=FLOW_URL) is None
    assert "secret-pass" not in caplog.text


def _push_without_timing(client, url=FLOW_URL, **extra):
    response = client.post(
        "/ma/push-url",
        json={"streamUrl": url, "title": "Pushed Song", **extra},
        headers=AUTH,
    )
    assert response.status_code == 200


def _apl_item(builder):
    return builder.response.directives[0].document["mainTemplate"]["items"][0]


def test_apl_uses_ma_timing_when_flow_push_omits_it(
    client, monkeypatch, ma_credentials
):
    now = time.time()
    _fake_ma_client(
        monkeypatch,
        [{"player_id": "ma-echo-1", "name": "Echo Dot 1"}],
        {
            "player_id": "ma-echo-1",
            "playback_state": "playing",
            "current_media": {"duration": 240, "media_type": "track"},
        },
        {
            "queue_id": "ma-echo-1",
            "state": "playing",
            "elapsed_time": 20,
            "elapsed_time_last_updated": now,
            "current_item": {
                "queue_item_id": "track-7",
                "media_item": {"media_type": "track"},
            },
        },
    )
    _push_without_timing(client, playerId="Echo Dot 1")
    data.begin_request("echo-1")

    builder = ResponseFactory()
    apl.add_apl(builder, device_id="echo-1")
    item = _apl_item(builder)
    assert item["durationMs"] == 240000
    assert item["queueItemId"] == "track-7"
    assert item["sliderType"] == "determinate"
    assert item["liveStream"] is False
    assert item["audioControlType"] == "skip"
    # MA elapsed_time sample (20 s at elapsed_time_last_updated=now) is aged
    # by the time elapsed since the fetch rather than push age.
    assert 20000 <= item["elapsedMs"] + item["timingAgeMs"] <= 21500

    # APL metadata refresh also exposes determinate slider + prev/next skip.
    monkeypatch.setenv("ENABLE_APL", "true")
    refresh = ResponseFactory()
    util.update_apl_metadata(
        refresh, metadata_info=data.get_info(), player_id="ma-echo-1"
    )
    props = {
        (c.get("componentId"), c.get("property")): c.get("value")
        for c in refresh.response.directives[0].commands
        if c.get("type") == "SetValue"
    }
    assert props[("AudioPlayerRoot", "sliderType")] == "determinate"
    assert props[("AudioPlayerRoot", "audioControlType")] == "skip"


def test_apl_radio_fallback_stays_indeterminate_with_play_pause_only(
    client, monkeypatch, ma_credentials
):
    _fake_ma_client(
        monkeypatch,
        [],
        {
            "player_id": "p-radio",
            "playback_state": "playing",
            "current_media": {"elapsed_time": 400, "media_type": "track"},
        },
        {
            "queue_id": "p-radio",
            "state": "playing",
            "current_item": {
                "queue_item_id": "radio-1",
                "media_item": {"media_type": "radio"},
            },
        },
    )
    # Player matched via device_mapping rather than push playerId.
    device_mapping.set_player_for_device("echo-1", "p-radio")
    # Pin the push under p-radio's player snapshot so the mapped Echo reads it.
    client.post(
        "/ma/push-url",
        json={
            "streamUrl": "https://streams.example.com/music/flow/s/q/i/p-radio.mp3",
            "title": "Station",
        },
        headers=AUTH,
    )
    # Store snapshot under mapped player key via shared_store player id.
    snapshot = shared_store.get_ma()
    monkeypatch.setattr(
        shared_store,
        "get_player_snapshot",
        lambda player: snapshot if player == "p-radio" else None,
    )
    data.begin_request("echo-1")
    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _apl_item(builder)
    assert item["durationMs"] == 0
    assert item["sliderType"] == "indeterminate"
    assert item["liveStream"] is True
    assert item["audioControlType"] == "none"


def test_missing_or_unreachable_ma_degrades_without_breaking(client, monkeypatch):
    # Unconfigured MA_API_URL / MA_API_TOKEN (conftest default).
    _push_without_timing(client, url=SINGLE_URL, playerId="Echo")
    data.begin_request("echo-1")
    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _apl_item(builder)
    assert item["durationMs"] == 0
    assert item["sliderType"] == "indeterminate"

    # Configured but unreachable MA: no exception in APL refresh path.
    monkeypatch.setenv("MA_API_URL", "http://ma.internal:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")

    async def down(server_url, token, candidates):
        raise TimeoutError("timed out")

    monkeypatch.setattr(ma_control, "_fetch_player_timing", down)
    _push_without_timing(client, url=SINGLE_URL, playerId="Echo")
    monkeypatch.setenv("ENABLE_APL", "true")
    response = invoke(_apl_event())
    assert isinstance(response, dict)


def test_complete_push_timing_skips_ma_lookup(client, monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma.internal:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")
    monkeypatch.setattr(
        ma_control,
        "fetch_player_timing",
        lambda *a, **kw: pytest.fail("MA lookup should be skipped"),
    )
    assert ma_routes.track_timing(
        {"queueItemId": "q1", "durationMs": 1000, "elapsedMs": 0}
    ) == {"queueItemId": "q1", "durationMs": 1000, "elapsedMs": 0}
    _push_without_timing(
        client,
        url=SINGLE_URL,
        queueItemId="q1",
        durationMs=1000,
        elapsedMs=0,
    )
    info = data.get_latest(device_id="echo-1")["info"]
    assert info["durationMs"] == 1000
    assert info["elapsedMs"] == 0
    assert info["hasElapsedSample"] is True


def test_metadata_refresh_picks_up_ma_timing_once_track_duration_appears(
    client, monkeypatch, ma_credentials
):
    monkeypatch.setenv("ENABLE_APL", "true")
    from test_live_page_contract import _apl_event

    state = {"ready": False}

    async def timing(server_url, token, candidates):
        if not state["ready"]:
            return None
        return {
            "durationMs": 210000,
            "elapsedMs": 4000,
            "queueItemId": "item-late",
            "liveStream": False,
            "timestamp": time.time(),
        }

    monkeypatch.setattr(ma_control, "_fetch_player_timing", timing)
    _push_without_timing(client, url=FLOW_URL, playerId="ma-echo-1")
    device_mapping.set_player_for_device("echo-1", "ma-echo-1")

    # Initial render before MA has a duration stays indeterminate without error.
    data.begin_request("echo-1")
    first = data.get_latest(device_id="echo-1", track_changes=True)
    assert first["info"]["sliderType"] == "indeterminate"

    # Once MA reports track duration (after the 2 s no-match cache TTL expires),
    # timing change alone marks metadata changed and MetadataRefresh emits
    # ExecuteCommands with determinate + skip controls.
    clock = {"now": time.monotonic()}
    monkeypatch.setattr(ma_control.time, "monotonic", lambda: clock["now"])
    clock["now"] += ma_control._TIMING_TTL + 1.0
    state["ready"] = True
    response = invoke(_apl_event(device="echo-1"))
    commands = [
        command
        for directive in response.get("directives", [])
        for command in directive.get("commands", [])
    ]
    props = {
        (c.get("componentId"), c.get("property")): c.get("value")
        for c in commands
        if c.get("type") == "SetValue"
    }
    assert props[("AudioPlayerRoot", "durationMs")] == 210000
    assert props[("AudioPlayerRoot", "sliderType")] == "determinate"
    assert props[("AudioPlayerRoot", "audioControlType")] == "skip"
    assert props[("AudioPlayerRoot", "liveStream")] is False
    # A fresh timingStamp re-anchors the APL progress clock to the newly
    # acquired MA elapsedMs without requiring another /ma/push-url push.
    stamp = props[("AudioPlayerRoot", "incomingTimingStamp")]
    assert stamp != shared_store.get_player_snapshot("ma-echo-1")["version"]
    assert props[("AudioPlayerRoot", "progressAnchor")] == (
        "${" + FRESH_STAMP + " ? event.target.bind.timingAnchor "
        ": event.target.bind.progressAnchor}"
    )
    # Cached refreshes of the same timing keep the stamp stable.
    assert data.get_latest(device_id="echo-1", track_changes=True)["changed"] is False
    assert data.get_info()["timingStamp"] == stamp


def test_same_stream_url_new_push_refetches_ma_timing(client, monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma.internal:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")
    items = iter(["item-old", "item-new"])

    async def timing(server_url, token, candidates, stream_url=None, version=None):
        return {
            "durationMs": 180000,
            "elapsedMs": 3000,
            "queueItemId": next(items),
            "liveStream": False,
            "timestamp": time.time(),
        }

    monkeypatch.setattr(ma_control, "_fetch_player_timing", timing)
    _push_without_timing(client, url=FLOW_URL, title="Song One", playerId="Echo")
    first = data.get_latest(device_id="echo-1", track_changes=True)["info"]
    _push_without_timing(client, url=FLOW_URL, title="Song Two", playerId="Echo")
    second = data.get_latest(device_id="echo-1", track_changes=True)["info"]
    assert first["queueItemId"] == "item-old"
    assert second["queueItemId"] == "item-new"
    assert second["primaryText"] == "Song Two"


def test_transport_command_failure_uses_server_wide_backoff(
    monkeypatch, ma_credentials
):
    async def fail_all(command, **kwargs):
        raise CannotConnect("transport lost")

    client = SimpleNamespace(send_command=AsyncMock(side_effect=fail_all))
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    assert ma_control.fetch_player_timing(["p1"], stream_url=FLOW_URL) is None
    # Different player and stream also short-circuit via the server-wide cache.
    assert ma_control.fetch_player_timing(["p2"], stream_url=SINGLE_URL) is None
    assert client.send_command.call_count == 1


def test_url_only_audio_data_preserves_ma_timing_signature(client, monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma.internal:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")

    async def timing(server_url, token, candidates, stream_url=None, version=None):
        return {
            "durationMs": 210000,
            "elapsedMs": 4000,
            "queueItemId": "item-1",
            "liveStream": False,
            "timestamp": time.time(),
        }

    monkeypatch.setattr(ma_control, "_fetch_player_timing", timing)
    _push_without_timing(client, url=FLOW_URL, playerId="Echo")
    first = data.get_latest(device_id="echo-1", track_changes=True)
    assert first["changed"] is True
    assert data.get_latest(device_id="echo-1", track_changes=True)["changed"] is False

    assert util.audio_data(device_id="echo-1")["primaryText"] == "Pushed Song"
    assert data.get_latest(device_id="echo-1", track_changes=True)["changed"] is False


def test_elapsed_sample_recovery_updates_signature_and_anchor(
    client, monkeypatch, ma_credentials
):
    state = {"elapsed": None}

    async def timing(server_url, token, candidates, stream_url=None, version=None):
        overlay = {"durationMs": 180000, "queueItemId": "q-1", "liveStream": False}
        if state["elapsed"] is not None:
            overlay["elapsedMs"] = state["elapsed"]
            overlay["timestamp"] = time.time()
        return overlay

    monkeypatch.setattr(ma_control, "_fetch_player_timing", timing)
    _push_without_timing(
        client,
        url=SINGLE_URL,
        durationMs=180000,
        queueItemId="q-1",
        playerId="Echo",
    )
    initial = data.get_latest(device_id="echo-1", track_changes=True)
    assert initial["changed"] is True
    assert initial["info"]["hasElapsedSample"] is False
    assert data.get_latest(device_id="echo-1", track_changes=True)["changed"] is False

    clock = {"now": time.monotonic()}
    monkeypatch.setattr(ma_control.time, "monotonic", lambda: clock["now"])
    clock["now"] += ma_control._TIMING_TTL + 1.0
    state["elapsed"] = 45000
    recovered = data.get_latest(device_id="echo-1", track_changes=True)
    assert recovered["changed"] is True
    assert recovered["info"]["hasElapsedSample"] is True
    assert recovered["info"]["elapsedMs"] == 45000
    assert recovered["info"]["timingStamp"] != initial["info"]["timingStamp"]


def test_unavailable_ma_duration_preserves_pushed_timing(
    client, monkeypatch, ma_credentials
):
    _fake_ma_client(
        monkeypatch,
        [],
        {"player_id": "p1", "current_media": {"queue_item_id": "q-1"}},
        None,
        fail_commands=("player_queues/get",),
    )
    pushed_at = time.time() - 10
    shared_store.set_ma(
        {
            "streamUrl": SINGLE_URL,
            "title": "Song",
            "playerId": "p1",
            "durationMs": 180000,
            "elapsedMs": 30000,
            "timestamp": pushed_at,
            "version": 7,
        }
    )
    overlay = ma_control.fetch_player_timing(["p1"], stream_url=SINGLE_URL, version=7)
    assert "liveStream" not in overlay
    assert "durationMs" not in overlay
    assert "timestamp" not in overlay
    assert overlay["queueItemId"] == "q-1"

    snapshot = dict(shared_store.get_ma())
    snapshot["timestamp"] = pushed_at
    info = data._metadata({**snapshot, **overlay})
    assert info["durationMs"] == 180000
    assert info["elapsedMs"] == 30000
    assert info["liveStream"] is False
    assert info["sliderType"] == "determinate"
    assert 9000 <= info["timingAgeMs"] <= 11000


def test_overlay_without_elapsed_keeps_push_timestamp():
    overlay = ma_control._extract_player_timing(
        {"player_id": "p1", "current_media": {"queue_item_id": "q-1"}}, None
    )
    assert "elapsedMs" not in overlay
    assert "timestamp" not in overlay
    pushed_at = time.time() - 10
    info = data._metadata(
        {
            "streamUrl": FLOW_URL,
            "elapsedMs": 30000,
            "timestamp": pushed_at,
            **overlay,
        }
    )
    assert info["elapsedMs"] == 30000
    assert 9000 <= info["timingAgeMs"] <= 11000


def test_expired_player_entry_does_not_hide_failure_backoff(
    monkeypatch, ma_credentials
):
    now = time.monotonic()
    key = (
        "http://ma.internal:8095",
        "secret-token",
        ("p1",),
        FLOW_URL,
        1,
    )
    down_key = ("http://ma.internal:8095", "secret-token", "down")
    monkeypatch.setattr(
        ma_control,
        "_timing_cache",
        {
            key: {"at": now - 5, "overlay": {"durationMs": 1000}, "ttl": 2},
            down_key: {"at": now - 1, "overlay": None, "ttl": 30},
        },
    )
    monkeypatch.setattr(
        ma_control,
        "_fetch_player_timing",
        AsyncMock(side_effect=AssertionError("must honour failure backoff")),
    )
    assert (
        ma_control.fetch_player_timing(["p1"], stream_url=FLOW_URL, version=1) is None
    )
    assert key not in ma_control._timing_cache
