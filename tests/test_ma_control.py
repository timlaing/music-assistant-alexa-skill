"""Additional tests for skill/ma_control.py command dispatch."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from music_assistant_client.exceptions import (
    CannotConnect,
    ConnectionFailed,
    InvalidServerVersion,
)
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MusicAssistantError
from skill import ma_control, playback_requests


def _fake_client_context(client):
    context = AsyncMock()
    context.__aenter__ = AsyncMock(return_value=client)
    context.__aexit__ = AsyncMock(return_value=False)
    return lambda *a, **kw: context


def test_mark_and_is_echo_edge_cases():
    # Falsy device ids are ignored on both sides.
    ma_control.mark_ma_triggered("", "pause")
    assert ma_control.is_echo_of_ma_command("", "pause") is False
    assert ma_control.is_echo_of_ma_command(None, "pause") is False
    # An unset marker never reports an echo.
    assert ma_control.is_echo_of_ma_command("dev-x", "pause") is False


def test_echo_marker_is_consumed_once():
    ma_control.mark_ma_triggered("dev-y", "stop")
    assert ma_control.is_echo_of_ma_command("dev-y", "stop") is True
    assert ma_control.is_echo_of_ma_command("dev-y", "stop") is False


def test_expired_echo_marker_is_not_an_echo(monkeypatch):
    monkeypatch.setattr(ma_control.time, "time", lambda: 100)
    ma_control.mark_ma_triggered("dev-z", "resume")
    monkeypatch.setattr(ma_control.time, "time", lambda: 100 + 9)
    assert ma_control.is_echo_of_ma_command("dev-z", "resume") is False


def test_send_player_command_rejects_unknown_command():
    with pytest.raises(ValueError, match="Unsupported MA command"):
        ma_control.send_player_command("player", "bogus")


def test_send_command_rejects_unknown_command(monkeypatch):
    client = SimpleNamespace(players=SimpleNamespace())
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    command = ma_control._send_command("http://ma:8095", "tok", "player", "bogus")
    with pytest.raises(ValueError, match="Unsupported MA command"):
        asyncio.run(command)


@pytest.mark.parametrize("position_ms", [None, -1, "12000", True, float("inf")])
def test_send_player_command_rejects_bad_seek_position(position_ms):
    with pytest.raises(ValueError, match="non-negative seek position"):
        ma_control.send_player_command("player", "seek", position_ms=position_ms)


def test_send_command_seek_converts_ms_to_seconds(monkeypatch):
    client = SimpleNamespace(
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(
                return_value=SimpleNamespace(queue_id="queue-1")
            ),
            seek=AsyncMock(),
        )
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    asyncio.run(
        ma_control._send_command(
            "http://ma:8095", "tok", "player", "seek", position_ms=45_500
        )
    )
    client.player_queues.seek.assert_awaited_once_with("queue-1", 45.5)


def test_send_player_command_success(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    sent = AsyncMock()
    monkeypatch.setattr(ma_control, "_send_command", sent)
    assert ma_control.send_player_command("player", "next") is True
    sent.assert_awaited_once_with("http://ma:8095", None, "player", "next")


@pytest.mark.parametrize(
    "error",
    [
        CannotConnect("down"),
        ConnectionFailed("down"),
        InvalidServerVersion("old"),
        MusicAssistantError("rejected"),
        RuntimeError("unexpected"),
    ],
)
def test_send_player_command_failure_returns_false(monkeypatch, error):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setattr(ma_control, "_send_command", AsyncMock(side_effect=error))
    assert ma_control.send_player_command("player", "next") is False


def test_play_relative_index_requires_active_track():
    client = SimpleNamespace(
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(return_value=None),
            play_index=AsyncMock(),
        )
    )
    first = ma_control._play_relative_index(client, "player", -1)
    with pytest.raises(ValueError, match="No active queue"):
        asyncio.run(first)
    client.player_queues.get_active_queue = AsyncMock(
        return_value=SimpleNamespace(queue_id="q", current_index=None)
    )
    second = ma_control._play_relative_index(client, "player", -1)
    with pytest.raises(ValueError, match="No active queue"):
        asyncio.run(second)


def test_send_command_previous_and_start_over_use_queue_index(monkeypatch):
    client = SimpleNamespace(
        players=SimpleNamespace(
            next_track=AsyncMock(),
            pause=AsyncMock(),
            stop=AsyncMock(),
            play=AsyncMock(),
        ),
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(
                return_value=SimpleNamespace(queue_id="q", current_index=3)
            ),
            play_index=AsyncMock(),
        ),
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    asyncio.run(ma_control._send_command("http://ma:8095", "tok", "player", "previous"))
    client.player_queues.play_index.assert_awaited_once_with("q", 2)
    client.player_queues.play_index.reset_mock()
    asyncio.run(
        ma_control._send_command("http://ma:8095", "tok", "player", "start_over")
    )
    client.player_queues.play_index.assert_awaited_once_with("q", 3)


def _chapter_queue(elapsed, kind=MediaType.AUDIOBOOK, starts=(0, 30, 65)):
    return SimpleNamespace(
        queue_id="child-queue",
        current_index=0,
        corrected_elapsed_time=elapsed,
        current_item=SimpleNamespace(
            duration=180,
            media_item=SimpleNamespace(
                media_type=kind,
                metadata=SimpleNamespace(
                    chapters=[SimpleNamespace(start=start) for start in starts]
                ),
            ),
        ),
    )


@pytest.mark.parametrize(
    ("command", "elapsed", "expected"),
    [
        ("next", 16, 30),
        ("next", 31, 65),
        ("previous", 46, 0),
        ("previous", 70, 30),
        ("previous", 10, 0),
    ],
)
def test_audiobook_transport_seeks_chapters(monkeypatch, command, elapsed, expected):
    client = SimpleNamespace(
        players=SimpleNamespace(next_track=AsyncMock()),
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(return_value=_chapter_queue(elapsed)),
            seek=AsyncMock(),
            play_index=AsyncMock(),
        ),
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    asyncio.run(
        ma_control._send_command("http://ma:8095", "tok", "child-echo", command)
    )
    client.player_queues.get_active_queue.assert_awaited_once_with("child-echo")
    client.player_queues.seek.assert_awaited_once_with("child-queue", expected)
    client.player_queues.play_index.assert_not_awaited()
    client.players.next_track.assert_not_awaited()


def test_chapter_seek_uses_absolute_positions_from_audiobook():
    client = SimpleNamespace(
        player_queues=SimpleNamespace(seek=AsyncMock()),
    )
    queue = _chapter_queue(195, starts=(0, 78, 179, 269, 358))
    queue.current_item.duration = 2550
    assert asyncio.run(ma_control._seek_relative_chapter(client, queue, 1))
    client.player_queues.seek.assert_awaited_once_with("child-queue", 269)


@pytest.mark.parametrize(
    ("elapsed", "direction", "expected"), [(30.25, 1, 31), (65.25, -1, 31)]
)
def test_fractional_chapter_boundaries(elapsed, direction, expected):
    client = SimpleNamespace(player_queues=SimpleNamespace(seek=AsyncMock()))
    queue = _chapter_queue(elapsed, starts=(0, 30.5, 65))
    assert asyncio.run(ma_control._seek_relative_chapter(client, queue, direction))
    client.player_queues.seek.assert_awaited_once_with("child-queue", expected)


def test_audiobook_last_chapter_does_not_skip_to_another_book(monkeypatch):
    client = SimpleNamespace(
        players=SimpleNamespace(next_track=AsyncMock()),
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(return_value=_chapter_queue(100)),
            seek=AsyncMock(),
        ),
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    asyncio.run(ma_control._send_command("http://ma:8095", "tok", "child-echo", "next"))
    client.player_queues.seek.assert_not_awaited()
    client.players.next_track.assert_not_awaited()


def test_missing_audiobook_chapter_metadata_does_not_skip_book(monkeypatch):
    client = SimpleNamespace(
        players=SimpleNamespace(next_track=AsyncMock()),
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(return_value=_chapter_queue(12, starts=())),
            seek=AsyncMock(),
        ),
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    with pytest.raises(ValueError, match="chapter information"):
        asyncio.run(
            ma_control._send_command("http://ma:8095", "tok", "child-echo", "next")
        )
    client.player_queues.seek.assert_not_awaited()
    client.players.next_track.assert_not_awaited()


def test_tracks_still_use_normal_next_command(monkeypatch):
    client = SimpleNamespace(
        players=SimpleNamespace(next_track=AsyncMock()),
        player_queues=SimpleNamespace(
            get_active_queue=AsyncMock(
                return_value=_chapter_queue(16, kind=MediaType.TRACK)
            ),
            seek=AsyncMock(),
        ),
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    asyncio.run(ma_control._send_command("http://ma:8095", "tok", "child-echo", "next"))
    client.players.next_track.assert_awaited_once_with("child-echo")
    client.player_queues.seek.assert_not_awaited()


def test_send_command_resume_uses_players_play(monkeypatch):
    client = SimpleNamespace(
        players=SimpleNamespace(
            next_track=AsyncMock(),
            pause=AsyncMock(),
            stop=AsyncMock(),
            play=AsyncMock(),
        )
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    asyncio.run(ma_control._send_command("http://ma:8095", "tok", "player", "resume"))
    client.players.play.assert_awaited_once_with("player")


def test_command_does_not_wait_long_for_a_stalled_background_write(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setattr(ma_control, "COMMAND_LOCK_WAIT", 0.01)
    sent = AsyncMock()
    monkeypatch.setattr(ma_control, "_send_command", sent)
    stalled = playback_requests.write_lock("player")
    stalled.acquire()
    try:
        assert ma_control.send_player_command("player", "pause") is True
        sent.assert_awaited_once()
        # The background write still owns its lock.
        assert stalled.locked()
    finally:
        stalled.release()


@pytest.fixture
def players_cache(monkeypatch):
    """Isolate the module-level player-list cache for one test."""
    monkeypatch.setattr(ma_control, "_players_cache", {"at": 0.0, "players": None})
    return ma_control._players_cache


def test_list_ma_players_without_credentials(monkeypatch, players_cache):
    monkeypatch.delenv("MA_API_URL", raising=False)
    monkeypatch.delenv("MA_API_TOKEN", raising=False)
    assert ma_control.list_ma_players() is None
    assert players_cache["players"] is None


def test_list_ma_players_sorts_and_drops_incomplete_rows(monkeypatch, players_cache):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")
    calls = []

    async def fetch(server_url, token):
        calls.append((server_url, token))
        return [
            {"player_id": "b", "name": "Zebra"},
            {"player_id": "a", "name": "apple"},
            {"player_id": None, "name": "no id"},
            "not a dict",
        ]

    monkeypatch.setattr(ma_control, "_fetch_players", fetch)
    players = ma_control.list_ma_players()
    assert players == [
        {"player_id": "a", "name": "apple"},
        {"player_id": "b", "name": "Zebra"},
    ]
    # A second read inside the TTL is served from the cache, not the network.
    assert ma_control.list_ma_players() == players
    assert len(calls) == 1


def test_list_ma_players_caches_failures(monkeypatch, players_cache):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")
    calls = []

    async def fetch(server_url, token):
        calls.append(1)
        raise OSError("MA is down")

    monkeypatch.setattr(ma_control, "_fetch_players", fetch)
    assert ma_control.list_ma_players() is None
    assert ma_control.list_ma_players() is None
    assert len(calls) == 1


@pytest.fixture
def users_cache(monkeypatch):
    monkeypatch.setattr(
        ma_control, "_users_cache", {"at": None, "key": None, "users": None}
    )
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")
    return ma_control._users_cache


def test_list_ma_users_handles_missing_name_and_caches(monkeypatch, users_cache):
    records = [
        SimpleNamespace(user_id="z", display_name=None, username=None, enabled=True),
        SimpleNamespace(
            user_id="a", display_name="Apple", username="apple", enabled=True
        ),
        SimpleNamespace(user_id="b", display_name="Bee", username="bee", enabled=False),
    ]
    fetch = AsyncMock(return_value=records)
    clock = [100.0]
    monkeypatch.setattr(ma_control.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ma_control, "_fetch_users", fetch)
    expected = [{"user_id": "a", "name": "Apple"}, {"user_id": "z", "name": "z"}]
    assert ma_control.list_ma_users() == expected
    assert ma_control.list_ma_users() == expected
    assert fetch.await_count == 1
    clock[0] += ma_control._PLAYERS_TTL + 1
    assert ma_control.list_ma_users() == expected
    assert fetch.await_count == 2


def test_list_ma_users_caches_failure_and_invalidates_changed_credentials(
    monkeypatch, users_cache
):
    fetch = AsyncMock(side_effect=OSError("offline"))
    monkeypatch.setattr(ma_control, "_fetch_users", fetch)
    assert ma_control.list_ma_users() is None
    assert ma_control.list_ma_users() is None
    assert fetch.await_count == 1
    monkeypatch.setenv("MA_API_TOKEN", "changed")
    assert ma_control.list_ma_users() is None
    assert fetch.await_count == 2


def _queue_item(queue_item_id="qi-1", duration=350.133, media_type=MediaType.TRACK):
    return SimpleNamespace(
        queue_item_id=queue_item_id,
        duration=duration,
        media_item=SimpleNamespace(media_type=media_type),
    )


def _timing_client(players, queue):
    return SimpleNamespace(
        send_command=AsyncMock(return_value=players),
        player_queues=SimpleNamespace(get_active_queue=AsyncMock(return_value=queue)),
    )


def test_get_stream_track_timing_requires_config_queue_url_and_player(
    monkeypatch,
):
    fetch = AsyncMock(return_value={"durationMs": 1000})
    monkeypatch.setattr(ma_control, "_fetch_stream_track_timing", fetch)
    flow = "http://ma/flow/s/q/i/Echo.mp3"

    # conftest leaves MA_API_URL / MA_API_TOKEN unset.
    assert ma_control.get_stream_track_timing(flow, "pl1") == {}

    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    assert ma_control.get_stream_track_timing(flow, "pl1") == {}
    monkeypatch.setenv("MA_API_TOKEN", "tok")

    assert ma_control.get_stream_track_timing(flow, "") == {}
    assert ma_control.get_stream_track_timing(flow, None) == {}
    assert (
        ma_control.get_stream_track_timing("http://ma/source/s/in/Echo.mp3", "pl1")
        == {}
    )
    assert fetch.await_count == 0

    assert ma_control.get_stream_track_timing(flow, "pl1") == {"durationMs": 1000}
    assert fetch.await_count == 1
    assert fetch.call_args.args[3] == ("q", ("item", "i"))
    assert fetch.call_args.args[4] == (None, None)

    # A flow URL without the queue-item segment carries no usable identity.
    assert (
        ma_control.get_stream_track_timing("http://ma/flow/s/q/Echo.mp3", "pl1") == {}
    )
    assert fetch.await_count == 1

    assert ma_control.get_stream_track_timing(
        flow, "pl1", expected_title="Sinful!", expected_queue_item_id="Qi-42"
    ) == {"durationMs": 1000}
    assert fetch.call_args.args[4] == ("Sinful!", "Qi-42")


def test_get_stream_track_timing_hides_error_details(monkeypatch, caplog):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "super-secret-token")
    monkeypatch.setattr(ma_control, "_timing_failure_until", {})
    fetch = AsyncMock(
        side_effect=RuntimeError("boom http://user:super-secret-token@ma:8095")
    )
    monkeypatch.setattr(ma_control, "_fetch_stream_track_timing", fetch)
    assert ma_control.get_stream_track_timing("http://ma/flow/s/q/i/a.mp3", "pl1") == {}
    assert "super-secret-token" not in caplog.text


def test_get_stream_track_timing_cooldown_after_failure(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setenv("MA_API_TOKEN", "tok")
    monkeypatch.setattr(ma_control, "_timing_failure_until", {})
    clock = [100.0]
    monkeypatch.setattr(ma_control.time, "monotonic", lambda: clock[0])
    fetch = AsyncMock(side_effect=OSError("offline"))
    monkeypatch.setattr(ma_control, "_fetch_stream_track_timing", fetch)
    url = "http://ma/flow/s/q/i/a.mp3"

    assert ma_control.get_stream_track_timing(url, "pl1") == {}
    assert ma_control.get_stream_track_timing(url, "pl1") == {}
    assert fetch.await_count == 1

    clock[0] += ma_control.TIMING_FAILURE_COOLDOWN_SECONDS + 1
    fetch.side_effect = None
    fetch.return_value = {"durationMs": 120000}
    assert ma_control.get_stream_track_timing(url, "pl1") == {"durationMs": 120000}
    assert fetch.await_count == 2


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://ma/flow/sess/q-1/qi-7/Echo.mp3", ("q-1", ("item", "qi-7"))),
        ("http://ma/single/sess/q-1/qi-7/Echo.flac", ("q-1", ("item", "qi-7"))),
        ("http://ma/single/sess/q-1/pos/3/Echo.mp3", ("q-1", ("pos", 3))),
        # Identifiers keep their case and percent-encoding is decoded.
        (
            "http://ma/SINGLE/sess/Q-1/Qi%2DMixed/Echo%20Dot.mp3",
            ("Q-1", ("item", "Qi-Mixed")),
        ),
        ("http://ma/flow/sess/q-1/Echo.mp3", (None, None)),
        ("http://ma/source/sess/in/Echo.mp3", (None, None)),
        (None, (None, None)),
    ],
)
def test_stream_queue_identity(url, expected):
    assert ma_control._stream_queue_identity(url) == expected


def test_fetch_stream_track_timing_requires_matching_track(monkeypatch):
    """Fallback uses pushed track identity, not a stale URL item from a flow session."""
    players = [
        {
            "player_id": "pl1",
            "current_media": {
                "duration": 999,
                "title": "Next Song",
                "queue_item_id": "qi-next",
            },
        }
    ]
    queue = SimpleNamespace(
        queue_id="q-1",
        current_item=_queue_item(queue_item_id="qi-next", duration=210.0),
        corrected_elapsed_time=5.0,
    )
    client = _timing_client(players, queue)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    flow_identity = ("q-1", ("item", "qi-old"))

    # No pushed track metadata: URL item identity must still match.
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", flow_identity, (None, None)
            )
        )
        == {}
    )
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", ("q-1", ("item", "qi-next")), (None, None)
            )
        )["durationMs"]
        == 210000
    )
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", ("q-2", ("pos", 3)), (None, None)
            )
        )
        == {}
    )
    queue.current_index = 3
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", ("q-1", ("pos", 3)), (None, None)
            )
        )["queueItemId"]
        == "qi-next"
    )

    # MA reuses a flow URL across tracks: pushed title/queueItemId identify the
    # new track even though the URL still names the session's start item.
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", flow_identity, ("Next Song", None)
            )
        )["durationMs"]
        == 210000
    )
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", flow_identity, ("Old Song", None)
            )
        )
        == {}
    )
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", flow_identity, ("Next Song", "qi-old")
            )
        )
        == {}
    )
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "pl1", flow_identity, ("Next Song", "qi-next")
            )
        )["queueItemId"]
        == "qi-next"
    )


def test_fetch_stream_track_timing_from_queue(monkeypatch):
    players = [
        {
            "player_id": "pl1",
            "name": "Kitchen Echo",
            "current_media": {"duration": 999, "elapsed_time": 1},
        }
    ]
    queue = SimpleNamespace(
        current_item=_queue_item(duration=350.133),
        corrected_elapsed_time=12.5,
    )
    client = _timing_client(players, queue)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    timing = asyncio.run(
        ma_control._fetch_stream_track_timing(
            "http://ma", "tok", "pl1", (None, ("item", "qi-1")), (None, None)
        )
    )
    assert timing == {
        "durationMs": 350133,
        "elapsedMs": 12500,
        "queueItemId": "qi-1",
        "mediaType": "track",
    }
    client.player_queues.get_active_queue.assert_awaited_once_with("pl1")


def test_fetch_stream_track_timing_matches_player_by_name(monkeypatch):
    players = [{"player_id": "pl-real", "name": "Kitchen Echo"}]
    queue = SimpleNamespace(
        current_item=_queue_item(queue_item_id="qi-9", duration=60.0),
        corrected_elapsed_time=500.0,  # must be clamped to durationMs
    )
    client = _timing_client(players, queue)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    timing = asyncio.run(
        ma_control._fetch_stream_track_timing(
            "http://ma", "tok", "Kitchen Echo", (None, ("item", "qi-9")), (None, None)
        )
    )
    assert timing["durationMs"] == 60000
    assert timing["elapsedMs"] == 60000
    assert timing["queueItemId"] == "qi-9"
    client.player_queues.get_active_queue.assert_awaited_once_with("pl-real")


def test_fetch_stream_track_timing_falls_back_to_current_media(monkeypatch):
    players = [
        {
            "player_id": "pl1",
            "current_media": {
                "duration": 120.5,
                "elapsed_time": 10.25,
                "queue_item_id": "qi-media",
                "media_type": MediaType.FLOW_STREAM,
            },
        }
    ]
    client = _timing_client(players, None)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    timing = asyncio.run(
        ma_control._fetch_stream_track_timing(
            "http://ma", "tok", "pl1", (None, None), (None, None)
        )
    )
    # flow_stream is not a distinguishing media type; omit it so flow URL rules apply.
    assert timing == {
        "durationMs": 120500,
        "elapsedMs": 10250,
        "queueItemId": "qi-media",
    }


def test_fetch_stream_track_timing_radio_item_and_missing_player(monkeypatch):
    players = [{"player_id": "pl1", "current_media": None}]
    queue = SimpleNamespace(
        current_item=_queue_item(
            queue_item_id="qi-r", duration=None, media_type=MediaType.RADIO
        ),
        corrected_elapsed_time=45.0,
    )
    client = _timing_client(players, queue)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    timing = asyncio.run(
        ma_control._fetch_stream_track_timing(
            "http://ma", "tok", "pl1", (None, ("item", "qi-r")), (None, None)
        )
    )
    assert timing == {
        "elapsedMs": 45000,
        "queueItemId": "qi-r",
        "mediaType": "radio",
    }

    missing_client = _timing_client(players, queue)
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(missing_client)
    )
    assert (
        asyncio.run(
            ma_control._fetch_stream_track_timing(
                "http://ma", "tok", "other", (None, ("item", "qi-r")), (None, None)
            )
        )
        == {}
    )


@pytest.mark.parametrize("value", [True, -1, "12", float("nan"), float("inf"), 10**400])
def test_finite_seconds_rejects_non_finite_or_negative(value):
    assert ma_control._finite_seconds(value) is None
