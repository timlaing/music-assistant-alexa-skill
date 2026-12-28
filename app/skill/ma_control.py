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
from . import playback_requests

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


def mark_ma_triggered(device_id, command):
    """Record that we're about to send `command` to MA for device_id.

    Call this immediately before send_player_command() for pause/stop/resume,
    so the intent MA's alexa provider echoes back gets recognized and not
    re-forwarded to MA again.
    """
    if not device_id:
        return
    with _recent_lock:
        _recent_ma_triggered[(device_id, command)] = (
            time.time() + _ECHO_SUPPRESS_SECONDS
        )


def is_echo_of_ma_command(device_id, command):
    """Check (and consume) whether this looks like the echo of our own MA command."""
    if not device_id:
        return False
    key = (device_id, command)
    with _recent_lock:
        expires_at = _recent_ma_triggered.pop(key, None)
    return expires_at is not None and expires_at >= time.time()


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


async def _send_command(server_url, token, player_id, command):
    async with (
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        if command == "next":
            await client.players.next_track(player_id)
        elif command == "previous":
            await _play_relative_index(client, player_id, -1)
        elif command == "start_over":
            await _play_relative_index(client, player_id, 0)
        elif command == "pause":
            await client.players.pause(player_id)
        elif command == "stop":
            await client.players.stop(player_id)
        elif command == "resume":
            # Not players.resume(): the alexa provider only overrides
            # play(), which is what speaks the AMAZON.ResumeIntent
            # utterance back into the device.
            await client.players.play(player_id)
        else:
            raise ValueError(f"Unsupported MA command: {command}")


# The /devices page lists MA's players by display name, but only the player id
# may ever be stored in the mapping. The list changes rarely, so it is cached
# briefly: a page render and the save that follows it share one connection.
_PLAYERS_TTL = 15
_players_lock = threading.Lock()
_players_cache = {"at": 0.0, "players": None}
_users_lock = threading.Lock()
_users_cache = {"at": 0.0, "users": None}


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


async def _fetch_users(server_url, token):
    async with (
        # Timeout FIRST so it also covers the connection handshake.
        asyncio.timeout(5),
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        return await client.auth.list_users()


def list_ma_users():
    """Return ``[{"user_id", "label"}]`` for every MA user, or None.

    Listing users requires an admin MA token. ``None`` means Music Assistant
    is unreachable, unconfigured, or the token cannot list users; callers must
    fall back to accepting a raw user id instead of failing the request.
    """
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server_url or not token:
        return None
    with _users_lock:
        if time.time() - _users_cache["at"] < _PLAYERS_TTL:
            return _users_cache["users"]
    try:
        raw = asyncio.run(_fetch_users(server_url, token)) or []
    except Exception:
        # Class name only: exception messages must never reach a response
        # (CWE-209); full detail goes to the log.
        logger.exception("Could not list Music Assistant users")
        users = None
    else:
        users = [
            {
                "user_id": getattr(user, "user_id", None),
                "label": (
                    getattr(user, "display_name", None)
                    or getattr(user, "username", None)
                    or getattr(user, "user_id", None)
                ),
            }
            for user in raw
            if getattr(user, "user_id", None)
        ]
        users.sort(key=lambda u: (u["label"] or u["user_id"]).lower())
    with _users_lock:
        _users_cache.update(at=time.time(), users=users)
    return users


def send_player_command(player_id, command):
    """Send a command to a Music Assistant player. Returns True on success.

    This opens a short-lived connection per call; commands are infrequent
    (voice-triggered), so the connection overhead is not a concern here.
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
    try:
        asyncio.run(_send_command(server_url, token, player_id, command))
        return True
    except (CannotConnect, ConnectionFailed, InvalidServerVersion):
        # Do not log the MA server URL or exception detail: they can carry
        # credentials or tokens inserted by the caller (CWE-532).
        logger.error("Could not connect to Music Assistant")
        return False
    except MusicAssistantError:
        logger.error("Music Assistant rejected %s command", command)
        return False
    except Exception:
        logger.exception(
            "Unexpected error sending %s command to MA player %s", command, player_id
        )
        return False
    finally:
        if locked:
            lock.release()
