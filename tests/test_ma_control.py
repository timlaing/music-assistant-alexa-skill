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
from music_assistant_models.errors import MusicAssistantError
from skill import device_mapping, ma_control, playback_requests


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
    marker = ma_control.mark_ma_triggered("dev-y", "stop")
    ma_control.confirm_ma_triggered("dev-y", "stop", marker)
    assert ma_control.is_echo_of_ma_command("dev-y", "stop") is True
    assert ma_control.is_echo_of_ma_command("dev-y", "stop") is False


def test_pending_echo_marker_is_not_an_echo_and_is_kept():
    marker = ma_control.mark_ma_triggered("dev-pending", "resume")
    # No MA call has happened yet, so this cannot be its echo.
    assert ma_control.is_echo_of_ma_command("dev-pending", "resume") is False
    # The marker survives for the eventual send, which still suppresses it.
    ma_control.confirm_ma_triggered("dev-pending", "resume", marker)
    assert ma_control.is_echo_of_ma_command("dev-pending", "resume") is True


def test_expired_echo_marker_is_not_an_echo(monkeypatch):
    monkeypatch.setattr(ma_control.time, "time", lambda: 100)
    ma_control.mark_ma_triggered("dev-z", "resume")
    monkeypatch.setattr(ma_control.time, "time", lambda: 100 + 9)
    assert ma_control.is_echo_of_ma_command("dev-z", "resume") is False


def test_unsent_marker_of_a_superseded_worker_is_not_an_echo():
    device_mapping.set_player_for_device("dev-stale", "player")
    ticket = playback_requests.begin("player")
    ma_control.mark_ma_triggered("dev-stale", "pause", ticket)
    # A newer request takes over the player while the command waits.
    playback_requests.begin("player")
    assert ma_control.is_echo_of_ma_command("dev-stale", "pause") is False


def test_unsent_marker_from_the_previous_mapping_is_not_an_echo():
    device_mapping.set_player_for_device("dev-map", "old-player")
    ticket = playback_requests.begin("old-player")
    ma_control.mark_ma_triggered("dev-map", "pause", ticket)
    device_mapping.set_player_for_device("dev-map", "new-player")
    assert ma_control.is_echo_of_ma_command("dev-map", "pause") is False


def test_sent_marker_survives_a_remap():
    device_mapping.set_player_for_device("dev-map-sent", "old-player")
    ticket = playback_requests.begin("old-player")
    marker = ma_control.mark_ma_triggered("dev-map-sent", "pause", ticket)
    ma_control.confirm_ma_triggered("dev-map-sent", "pause", marker)
    device_mapping.set_player_for_device("dev-map-sent", "new-player")
    assert ma_control.is_echo_of_ma_command("dev-map-sent", "pause") is True


def test_superseded_worker_cannot_replace_a_newer_marker():
    ticket = playback_requests.begin("player")
    # A newer request marks while the older worker is between check and mark.
    marker = ma_control.mark_ma_triggered("dev-race", "pause")
    playback_requests.begin("player")
    assert ma_control.mark_ma_triggered("dev-race", "pause", ticket) is None
    # The newer marker is untouched and still suppresses its echo once sent.
    ma_control.confirm_ma_triggered("dev-race", "pause", marker)
    assert ma_control.is_echo_of_ma_command("dev-race", "pause") is True


def test_sent_marker_still_suppresses_after_a_newer_request():
    ticket = playback_requests.begin("player")
    marker = ma_control.mark_ma_triggered("dev-sent", "pause", ticket)
    ma_control.confirm_ma_triggered("dev-sent", "pause", marker)
    playback_requests.begin("player")
    assert ma_control.is_echo_of_ma_command("dev-sent", "pause") is True


def test_clear_keeps_a_newer_workers_marker():
    first = ma_control.mark_ma_triggered("dev-own", "stop")
    replacement = ma_control.mark_ma_triggered("dev-own", "stop")
    ma_control.clear_ma_triggered("dev-own", "stop", first)
    # The replacement marker still suppresses its own echo once sent.
    ma_control.confirm_ma_triggered("dev-own", "stop", replacement)
    assert ma_control.is_echo_of_ma_command("dev-own", "stop") is True


def test_send_player_command_rejects_unknown_command():
    with pytest.raises(ValueError, match="Unsupported MA command"):
        ma_control.send_player_command("player", "seek")


def test_send_command_rejects_unknown_command(monkeypatch):
    client = SimpleNamespace(players=SimpleNamespace())
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    command = ma_control._send_command("http://ma:8095", "tok", "player", "seek")
    with pytest.raises(ValueError, match="Unsupported MA command"):
        asyncio.run(command)


def test_send_player_command_success(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    sent = AsyncMock()
    monkeypatch.setattr(ma_control, "_send_command", sent)
    assert ma_control.send_player_command("player", "next") is True
    sent.assert_awaited_once_with("http://ma:8095", None, "player", "next", None, None)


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


@pytest.mark.parametrize("command", ["pause", "stop"])
def test_pause_or_stop_commits_its_marker_before_the_call(monkeypatch, command):
    client = SimpleNamespace(
        players=SimpleNamespace(pause=AsyncMock(), stop=AsyncMock())
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    ticket = playback_requests.begin("player")
    marker = ma_control.mark_ma_triggered("dev-commit", command, ticket)

    async def action(player):
        # The echo can arrive before send_player_command returns, so the
        # marker must already suppress it while the call is in flight.
        assert marker.sent is True
        assert ma_control.is_echo_of_ma_command("dev-commit", command) is True

    getattr(client.players, command).side_effect = action
    assert asyncio.run(
        ma_control._send_command(
            "http://ma:8095", "tok", "player", command, None, marker
        )
    )


def test_resume_commits_its_marker_before_the_call(monkeypatch):
    client = SimpleNamespace(players=SimpleNamespace(play=AsyncMock()))
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    marker = ma_control.mark_ma_triggered("dev-resume", "resume")

    async def action(player):
        # The echo can arrive before send_player_command returns, so the
        # marker must already suppress it while the call is in flight.
        assert marker.sent is True
        assert ma_control.is_echo_of_ma_command("dev-resume", "resume") is True

    client.players.play.side_effect = action
    assert asyncio.run(
        ma_control._send_command(
            "http://ma:8095", "tok", "player", "resume", None, marker
        )
    )


def test_failed_pause_keeps_its_marker_for_a_possible_echo(monkeypatch):
    client = SimpleNamespace(
        players=SimpleNamespace(pause=AsyncMock(side_effect=RuntimeError("boom")))
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    ticket = playback_requests.begin("player")
    marker = ma_control.mark_ma_triggered("dev-uncertain", "pause", ticket)
    with pytest.raises(RuntimeError):
        asyncio.run(
            ma_control._send_command(
                "http://ma:8095", "tok", "player", "pause", None, marker
            )
        )
    # The command may have reached MA before the error: keep suppressing.
    assert marker.sent is True


@pytest.mark.parametrize("command", ["pause", "stop"])
def test_send_command_drops_a_superseded_pause_or_stop(monkeypatch, command):
    client = SimpleNamespace(
        players=SimpleNamespace(pause=AsyncMock(), stop=AsyncMock())
    )
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    sent = asyncio.run(
        ma_control._send_command(
            "http://ma:8095", "tok", "player", command, lambda: True
        )
    )
    assert sent is False
    getattr(client.players, command).assert_not_awaited()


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


def test_superseded_check_is_forwarded_to_the_command(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    sent = AsyncMock(return_value=True)
    monkeypatch.setattr(ma_control, "_send_command", sent)
    check = lambda: True  # noqa: E731 - identity is what is forwarded
    assert ma_control.send_player_command("player", "pause", is_superseded=check)
    sent.assert_awaited_once_with(
        "http://ma:8095", None, "player", "pause", check, None
    )


def test_superseded_command_is_not_sent_after_a_lock_timeout(monkeypatch):
    # The check must run even when the wait for a stalled background write
    # timed out, since that is exactly when an older pause/stop is stale.
    monkeypatch.setenv("MA_API_URL", "http://ma:8095")
    monkeypatch.setattr(ma_control, "COMMAND_LOCK_WAIT", 0.01)
    client = SimpleNamespace(players=SimpleNamespace(pause=AsyncMock()))
    monkeypatch.setattr(
        ma_control, "MusicAssistantClient", _fake_client_context(client)
    )
    stalled = playback_requests.write_lock("player")
    stalled.acquire()
    try:
        assert (
            ma_control.send_player_command(
                "player", "pause", is_superseded=lambda: True
            )
            is False
        )
        client.players.pause.assert_not_awaited()
    finally:
        stalled.release()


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
