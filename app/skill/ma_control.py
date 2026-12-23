# -*- coding: utf-8 -*-
"""Send player commands to Music Assistant via music_assistant_client.

Next/Previous/StartOver are safe to send unconditionally: MA handles them
at the queue level and reacts by pushing new content via /ma/push-url,
not by speaking a command-like phrase.

Pause/Stop/Resume are different: the `alexa` MA player provider
implements them by speaking the corresponding phrase back into the
device via alexapy (Alexa.TextCommand - a direct API call, not TTS
through the speaker, so it reliably re-triggers a real intent request).
That would loop back into this same skill. Callers MUST use
mark_ma_triggered()/is_echo_of_ma_command() to suppress exactly the
one echoed intent this causes, rather than calling send_player_command
for these unconditionally.
"""

import asyncio
import logging
import threading
import time

import aiohttp
from music_assistant_client import MusicAssistantClient
from music_assistant_client.exceptions import (
    CannotConnect,
    ConnectionFailed,
    InvalidServerVersion,
)
from music_assistant_models.errors import MusicAssistantError

from env_secrets import get_env_secret
from . import device_mapping, playback_requests

logger = logging.getLogger(__name__)

SUPPORTED_COMMANDS = ("next", "previous", "start_over", "pause", "stop", "resume")
# Seconds a command waits for a background write to the same player.
COMMAND_LOCK_WAIT = 2

# How long to suppress the echoed intent caused by pause/stop/resume.
# Alexa.TextCommand is a direct API call (not acoustic), so the round trip
# is consistently fast; this just needs to comfortably cover it.
_ECHO_SUPPRESS_SECONDS = 8
_recent_ma_triggered = {}
_recent_lock = threading.Lock()


class _EchoMarker:
    """One pending echo suppression, owned by the worker that created it.

    ``ticket`` is the playback generation the command serves. While it has
    not been sent, a newer request (or a remap) can make that ticket stale,
    and the marker must then not suppress the newer request's own echo.
    ``sent`` is set right before the MA call and rolled back if it raises:
    an echo can only follow an actual call.
    """

    __slots__ = ("expires_at", "ticket", "sent")

    def __init__(self, ticket):
        self.expires_at = time.time() + _ECHO_SUPPRESS_SECONDS
        self.ticket = ticket
        self.sent = False


def mark_ma_triggered(device_id, command, ticket=None, is_superseded=None):
    """Record that we're about to send `command` to MA for device_id.

    Call this immediately before send_player_command() for pause/stop/resume,
    so the intent MA's alexa provider echoes back gets recognized and not
    re-forwarded to MA again. Returns the marker for confirm/clear calls.
    """
    if not device_id:
        return None
    with _recent_lock:
        # Installing and checking must be atomic: a newer request may mark
        # between the caller's check and this call, and its marker must win.
        if is_superseded is not None and is_superseded():
            return None
        if ticket is not None and not playback_requests.current(ticket):
            return None
        marker = _EchoMarker(ticket)
        _recent_ma_triggered[(device_id, command)] = marker
    return marker


def confirm_ma_triggered(device_id, command, marker):
    """The command was sent: keep suppressing its echo, whatever comes later."""
    if not device_id or marker is None:
        return
    with _recent_lock:
        if _recent_ma_triggered.get((device_id, command)) is marker:
            marker.sent = True


def clear_ma_triggered(device_id, command, marker):
    """Drop a marker for a command that was never sent (superseded meanwhile).

    Only the marker owned by this worker is removed; a newer worker may have
    replaced it in the meantime.
    """
    if not device_id or marker is None:
        return
    with _recent_lock:
        if _recent_ma_triggered.get((device_id, command)) is marker:
            del _recent_ma_triggered[(device_id, command)]


def is_echo_of_ma_command(device_id, command):
    """Check (and consume) whether this looks like the echo of our own MA command.

    A pending marker (the command has not been sent yet) never matches: no
    echo can exist before the MA call, so the request is genuine. The marker
    is kept for the eventual send, unless a newer request or a remap has
    superseded it.
    """
    if not device_id:
        return False
    key = (device_id, command)
    with _recent_lock:
        marker = _recent_ma_triggered.get(key)
    if marker is None or marker.expires_at < time.time():
        return False
    if not marker.sent:
        if marker.ticket is not None and (
            not playback_requests.current(marker.ticket)
            or device_mapping.get_player_for_device(device_id) != marker.ticket[0]
        ):
            # Superseded before it was sent: drop it.
            with _recent_lock:
                _recent_ma_triggered.pop(key, None)
        return False
    with _recent_lock:
        _recent_ma_triggered.pop(key, None)
    return True


async def _play_relative_index(client, player_id, offset):
    """Jump the active queue to current_index + offset (clamped to 0).

    MA's own queue/cmd/previous restarts the current track instead of
    going to the prior one once more than 5s have elapsed - always true
    for voice-triggered commands. Fetching the queue and calling
    play_index directly bypasses that heuristic. offset=0 restarts the
    current track (used for AMAZON.StartOverIntent).
    """
    queue = await client.player_queues.get_active_queue(player_id)
    if queue is None or queue.current_index is None:
        raise ValueError(f"No active queue/current track for player {player_id}")
    target_index = max(queue.current_index + offset, 0)
    await client.player_queues.play_index(queue.queue_id, target_index)


async def _pause_or_stop(action, player_id, superseded, echo_marker):
    """Run one pause/stop unless superseded, keeping its echo marker honest."""
    if superseded:
        return False
    _commit_echo_marker(echo_marker)
    # A failure here is ambiguous (the command may have reached MA), so the
    # marker is deliberately left committed; the worker lets it expire.
    await action(player_id)
    return True


def _commit_echo_marker(echo_marker):
    """Start the echo suppression window right before the MA call.

    The echo can only follow the actual call, and it may arrive before the
    worker confirms the marker, so it is committed here. The window starts at
    the call, not at marker creation, since connecting can take a while.
    """
    if echo_marker is not None:
        echo_marker.expires_at = time.time() + _ECHO_SUPPRESS_SECONDS
        echo_marker.sent = True


async def _send_command(
    server_url, token, player_id, command, is_superseded=None, echo_marker=None
):
    async with (
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        # Last check right before the pause/stop reaches MA: opening the
        # connection takes time, and a newer request may have started
        # playback meanwhile. Returns False when the command was dropped.
        superseded = is_superseded is not None and is_superseded()
        if command == "next":
            await client.players.next_track(player_id)
        elif command == "previous":
            await _play_relative_index(client, player_id, -1)
        elif command == "start_over":
            await _play_relative_index(client, player_id, 0)
        elif command == "pause":
            return await _pause_or_stop(
                client.players.pause, player_id, superseded, echo_marker
            )
        elif command == "stop":
            return await _pause_or_stop(
                client.players.stop, player_id, superseded, echo_marker
            )
        elif command == "resume":
            # Not players.resume(): the alexa provider only overrides
            # play(), which is what speaks the AMAZON.ResumeIntent
            # utterance back into the device.
            _commit_echo_marker(echo_marker)
            await client.players.play(player_id)
        else:
            raise ValueError(f"Unsupported MA command: {command}")
        return True


# The /devices page lists MA's players by display name, but only the player id
# may ever be stored in the mapping. The list changes rarely, so it is cached
# briefly: a page render and the save that follows it share one connection.
_PLAYERS_TTL = 15
_players_lock = threading.Lock()
_players_cache = {"at": 0.0, "players": None}


async def _fetch_players(server_url, token):
    async with (
        # Timeout FIRST so it also covers the connection handshake.
        asyncio.timeout(5),
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        return await client.send_command("players/all")


def list_ma_players():
    """Return ``[{"player_id", "name"}]`` for every MA player, or None.

    ``None`` means Music Assistant is unreachable or unconfigured; callers
    must keep working without the list instead of failing the request. Failures
    are cached for the same TTL so a down server doesn't stall every page.
    """
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server_url or not token:
        return None
    with _players_lock:
        if time.time() - _players_cache["at"] < _PLAYERS_TTL:
            return _players_cache["players"]
    try:
        raw = asyncio.run(_fetch_players(server_url, token)) or []
    except Exception:
        # Class name only: exception messages must never reach a response
        # (CWE-209); full detail goes to the log.
        logger.exception("Could not list Music Assistant players")
        players = None
    else:
        players = [
            {"player_id": player.get("player_id"), "name": player.get("name")}
            for player in raw
            if isinstance(player, dict) and player.get("player_id")
        ]
        players.sort(key=lambda p: (p["name"] or p["player_id"]).lower())
    with _players_lock:
        _players_cache.update(at=time.time(), players=players)
    return players


def send_player_command(player_id, command, is_superseded=None, echo_marker=None):
    """Send a command to a Music Assistant player. Returns True on success.

    This opens a short-lived connection per call; commands are infrequent
    (voice-triggered), so the connection overhead is not a concern here.

    ``is_superseded`` is an optional callable passed down to the pause/stop
    call: it is checked after the player's write lock has been settled
    (waited for or timed out) and again once the Music Assistant connection
    is open, right before the command is sent. A newer request may have
    taken over the player meanwhile, and its playback must not be paused or
    stopped by the older command.

    ``echo_marker`` is the caller's pending echo suppression: it is committed
    right before pause/stop is sent (and rolled back if that call raises).
    """
    if command not in SUPPORTED_COMMANDS:
        raise ValueError(f"Unsupported MA command: {command}")

    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")

    if not server_url:
        logger.error("MA_API_URL is not set; cannot send %s command to MA", command)
        return False

    lock = playback_requests.write_lock(player_id)
    # A stalled background start can hold the lock for long, and Alexa waits only
    # 8 s for the answer; the command has superseded that start, so go ahead.
    locked = lock.acquire(timeout=COMMAND_LOCK_WAIT)
    connect_failed = False
    try:
        sent = bool(
            asyncio.run(
                _send_command(
                    server_url,
                    token,
                    player_id,
                    command,
                    is_superseded,
                    echo_marker,
                )
            )
        )
    except (CannotConnect, ConnectionFailed, InvalidServerVersion):
        # Do not log the server URL or the exception text: both may embed the
        # MA API URL/token.
        connect_failed = True
        sent = False
    except MusicAssistantError:
        logger.exception("Music Assistant rejected the command for the player")
        return False
    except Exception:
        logger.exception("Unexpected error sending a command to MA player")
        return False
    finally:
        if locked:
            lock.release()
    if connect_failed:
        logger.error("Could not connect to Music Assistant")
    return sent
