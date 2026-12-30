# -*- coding: utf-8 -*-
"""Send player commands to Music Assistant via music_assistant_client.

Next/Previous seek to chapter boundaries for audiobooks and podcast episodes.
Other Next/Previous/StartOver commands operate on queue items, and MA reacts
by pushing new content via /ma/push-url,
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
import math
import threading
import time
from urllib.parse import unquote, urlsplit

import aiohttp
from music_assistant_client import MusicAssistantClient
from music_assistant_client.exceptions import (
    CannotConnect,
    ConnectionFailed,
    InvalidServerVersion,
)
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import MusicAssistantError

from env_secrets import get_env_secret
from . import playback_requests

logger = logging.getLogger(__name__)

SUPPORTED_COMMANDS = (
    "next",
    "previous",
    "start_over",
    "pause",
    "stop",
    "resume",
    "seek",
)
# Seconds a command waits for a background write to the same player.
COMMAND_LOCK_WAIT = 2

# How long to suppress the echoed intent caused by pause/stop/resume.
# Alexa.TextCommand is a direct API call (not acoustic), so the round trip
# is consistently fast; this just needs to comfortably cover it.
_ECHO_SUPPRESS_SECONDS = 8

# Queue stream path segments (/flow/, /single/) that can carry a bounded track.
_QUEUE_STREAM_SEGMENTS = ("flow", "single")
# Deadline for the read-only timing fallback during /ma/push-url so a slow MA
# control API never holds up stream delivery for long.
TIMING_QUERY_TIMEOUT_SECONDS = 2.5
# Brief cooldown after a failed timing lookup so an unreachable control API
# does not add its full timeout to every subsequent push.
TIMING_FAILURE_COOLDOWN_SECONDS = 10
_timing_failure_lock = threading.Lock()
_timing_failure_until = {}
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


async def _seek_relative_chapter(client, queue, offset):
    """Seek within chaptered media, not to another queue item.

    Return False for ordinary tracks so their existing transport controls
    remain unchanged. Never jump to another book when chapters are missing.
    """
    media = getattr(getattr(queue, "current_item", None), "media_item", None)
    if getattr(media, "media_type", None) not in (
        MediaType.AUDIOBOOK,
        MediaType.PODCAST_EPISODE,
    ):
        return False

    duration = getattr(queue.current_item, "duration", None)
    chapters = getattr(getattr(media, "metadata", None), "chapters", None) or []
    starts = sorted(
        {
            chapter.start
            for chapter in chapters
            if math.isfinite(chapter.start)
            and chapter.start >= 0
            and (not duration or chapter.start < duration)
        }
    )
    if not starts:
        logger.warning("Missing chapter metadata for active queue %s", queue.queue_id)
        raise ValueError("The current audiobook has no chapter information.")
    elapsed = queue.corrected_elapsed_time
    if not math.isfinite(elapsed):
        raise ValueError("The current chapter position is unavailable.")

    if offset > 0:
        target = next((start for start in starts if start > elapsed), None)
        if target is None:
            logger.info("Already at last chapter for active queue %s", queue.queue_id)
            return True
    else:
        current = max(
            (index for index, start in enumerate(starts) if start <= elapsed),
            default=0,
        )
        target = starts[current - 1] if current else 0
    # Round up only the selected boundary so playback never starts before it.
    target = math.ceil(target)
    logger.info(
        "Chapter seek queue=%s elapsed=%.2f target=%d direction=%d",
        queue.queue_id,
        elapsed,
        target,
        offset,
    )
    await client.player_queues.seek(queue.queue_id, target)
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
    if offset == -1 and await _seek_relative_chapter(client, queue, offset):
        return
    if queue is None or queue.current_index is None:
        raise ValueError(f"No active queue/current track for player {player_id}")
    target_index = max(queue.current_index + offset, 0)
    await client.player_queues.play_index(queue.queue_id, target_index)


async def _send_command(server_url, token, player_id, command, position_ms=None):
    async with (
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        if command == "seek":
            queue = await client.player_queues.get_active_queue(player_id)
            if queue is None:
                raise ValueError(f"No active queue for player {player_id}")
            if (
                not isinstance(position_ms, (int, float))
                or isinstance(position_ms, bool)
                or not math.isfinite(position_ms)
                or position_ms < 0
            ):
                raise ValueError("A non-negative seek position is required")
            await client.player_queues.seek(
                queue.queue_id, max(0, position_ms) / 1000.0
            )
        elif command == "next":
            queue = await client.player_queues.get_active_queue(player_id)
            if not await _seek_relative_chapter(client, queue, 1):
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


def _finite_seconds(value):
    """Return a finite, non-negative second value as float, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0:
            return None
    except OverflowError:
        return None
    return float(value)


def _track_media_type(queue, media):
    item = getattr(queue, "current_item", None)
    media_item = getattr(item, "media_item", None)
    for candidate in (
        getattr(media_item, "media_type", None),
        media.get("media_type"),
    ):
        value = getattr(candidate, "value", candidate)
        if isinstance(value, str) and value and value != MediaType.FLOW_STREAM.value:
            return value
    return None


def _find_player_info(players, player_id):
    """Find a players/all entry by player_id, falling back to display name."""
    # Stream URL filenames sometimes carry the player name instead of MA's
    # player_id; match either before giving up.
    for field in ("player_id", "name"):
        match = next(
            (p for p in players if isinstance(p, dict) and p.get(field) == player_id),
            None,
        )
        if match is not None:
            return match
    return None


def _timing_ms(seconds):
    value = _finite_seconds(seconds)
    return int(round(value * 1000)) if value is not None else None


def _stream_queue_identity(stream_url):
    """Return (queue_id, ("item", id) | ("pos", index)) from an MA queue URL.

    MA builds queue stream URLs as
    ``/{flow|single}/{session_id}/{queue_id}/{queue_item_id}/{player}.{fmt}``
    or ``/single/{session_id}/{queue_id}/pos/{queue_index}/{player}.{fmt}``.
    Structural segments are matched case-insensitively; identifier segments keep
    their case and are percent-unquoted for equality checks. Returns
    (None, None) when no item identity can be read from the URL.
    """
    parts = [
        unquote(part) for part in urlsplit(stream_url or "").path.split("/") if part
    ]
    mode = next(
        (i for i, part in enumerate(parts) if part.lower() in _QUEUE_STREAM_SEGMENTS),
        None,
    )
    if mode is None or len(parts) < mode + 5:
        return None, None
    queue_id = parts[mode + 2]
    item = parts[mode + 3]
    if item.lower() == "pos":
        if len(parts) < mode + 6 or not parts[mode + 4].isdigit():
            return queue_id, None
        return queue_id, ("pos", int(parts[mode + 4]))
    return queue_id, ("item", item)


def _matches_url_item(queue, identity):
    """True when the active queue still names the item in the pushed stream URL."""
    queue_id, item = identity
    if item is None or queue is None:
        return False
    kind, value = item
    if kind == "item":
        current = getattr(queue, "current_item", None)
        return getattr(current, "queue_item_id", None) == value
    if queue_id and getattr(queue, "queue_id", None) not in (None, queue_id):
        return False
    return getattr(queue, "current_index", None) == value


def _matches_pushed_track(queue, media, expected):
    """True when MA's current state matches the track metadata in the push.

    A flow stream URL names the item that started the session, so later tracks
    pushed through on_player_media_updated reuse that URL. Comparing pushed
    metadata (or an explicit queueItemId) lets those later tracks get timing
    while still rejecting a genuinely stale push after playback advanced.
    """
    title, queue_item_id = expected
    if queue_item_id:
        current = getattr(queue, "current_item", None)
        item_id = getattr(current, "queue_item_id", None) or media.get("queue_item_id")
        return item_id == queue_item_id
    if title:
        media_title = media.get("title")
        if isinstance(media_title, str) and media_title:
            return media_title.casefold() == title.casefold()
    return None


def _extract_track_timing(queue, media):
    """Build the push timing dict from a queue and player current_media dict."""
    item = getattr(queue, "current_item", None)
    duration_ms = _timing_ms(getattr(item, "duration", None))
    if not duration_ms:
        duration_ms = _timing_ms(media.get("duration"))

    elapsed_ms = (
        _timing_ms(getattr(queue, "corrected_elapsed_time", None))
        if queue is not None
        else None
    )
    if elapsed_ms is None:
        elapsed_ms = _timing_ms(media.get("elapsed_time"))

    timing = {}
    if duration_ms:
        timing["durationMs"] = duration_ms
    if elapsed_ms is not None:
        timing["elapsedMs"] = (
            min(elapsed_ms, duration_ms) if duration_ms else elapsed_ms
        )
    queue_item_id = getattr(item, "queue_item_id", None) or media.get("queue_item_id")
    if isinstance(queue_item_id, str) and queue_item_id:
        timing["queueItemId"] = queue_item_id
    media_type = _track_media_type(queue, media)
    if media_type:
        timing["mediaType"] = media_type
    return timing


def _track_matches(queue, media, identity, expected):
    """True when MA's live state still describes the track named by the push."""
    pushed_match = _matches_pushed_track(queue, media, expected)
    if pushed_match is not None:
        return pushed_match
    return _matches_url_item(queue, identity)


async def _fetch_stream_track_timing(server_url, token, player_id, identity, expected):
    async with (
        asyncio.timeout(TIMING_QUERY_TIMEOUT_SECONDS),
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        players = await client.send_command("players/all") or []
        player_info = _find_player_info(players, player_id)
        if player_info is None or not player_info.get("player_id"):
            return {}
        queue = await client.player_queues.get_active_queue(player_info["player_id"])
        raw_media = player_info.get("current_media")
        media = raw_media if isinstance(raw_media, dict) else {}
        # MA reuses a flow stream URL for later tracks; verify against pushed
        # track metadata first, falling back to the URL's start item.
        if (identity[1] is not None or any(expected)) and not _track_matches(
            queue, media, identity, expected
        ):
            return {}
        return _extract_track_timing(queue, media)


def get_stream_track_timing(
    stream_url, player_id, expected_title=None, expected_queue_item_id=None
):
    """Read current track timing from MA's control API for a queue stream push.

    Best-effort and read-only: returns {} when MA's control API is unconfigured,
    the URL is not a queue stream, no player matches, the active queue has
    moved past the pushed track, or the query fails. Never raises and never logs
    credentials or server URLs.
    """
    if not isinstance(player_id, str) or not player_id.strip():
        return {}
    identity = _stream_queue_identity(stream_url)
    if identity[1] is None:
        return {}
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server_url or not token:
        return {}
    player_id = player_id.strip()
    cooldown_key = (server_url, player_id)
    now = time.monotonic()
    with _timing_failure_lock:
        if _timing_failure_until.get(cooldown_key, 0) > now:
            return {}
    try:
        # Successful lookups are deliberately not cached: a flow URL stays the
        # same while MA pulls later queue items, so a cached duration would go
        # stale on the next track within the same flow session.
        expected = (expected_title, expected_queue_item_id)
        return asyncio.run(
            _fetch_stream_track_timing(server_url, token, player_id, identity, expected)
        )
    except Exception as exc:
        with _timing_failure_lock:
            _timing_failure_until[cooldown_key] = now + TIMING_FAILURE_COOLDOWN_SECONDS
        # Class name only: exception detail can carry URLs or tokens (CWE-532).
        logger.warning(
            "Could not fetch MA track timing fallback (%s)", type(exc).__name__
        )
        return {}


def send_player_command(player_id, command, position_ms=None):
    """Send a command to a Music Assistant player. Returns True on success.

    This opens a short-lived connection per call; commands are infrequent
    (voice-triggered or APL touch events), so the connection overhead is not a
    concern here. ``seek`` requires ``position_ms`` (track-relative position).
    """
    if command not in SUPPORTED_COMMANDS:
        raise ValueError(f"Unsupported MA command: {command}")
    if command == "seek" and (
        not isinstance(position_ms, (int, float))
        or isinstance(position_ms, bool)
        or not math.isfinite(position_ms)
        or position_ms < 0
    ):
        raise ValueError("A non-negative seek position is required")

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
        args = (server_url, token, player_id, command)
        if command == "seek":
            args += (position_ms,)
        asyncio.run(_send_command(*args))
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


_users_lock = threading.Lock()
_users_cache = {"at": None, "key": None, "users": None}


async def _fetch_users(server_url, token):
    async with (
        asyncio.timeout(5),
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        return await client.auth.list_users()


def list_ma_users():
    """Only expose enabled user IDs and names, never credentials.

    Cache successes and failures for the same short TTL as players. A changed
    API URL or token invalidates the cache, and voice commands validate live.
    """
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    if not server_url or not token:
        return None
    key = (server_url, token)
    with _users_lock:
        at = _users_cache["at"]
        if (
            _users_cache["key"] == key
            and at is not None
            and time.monotonic() - at < _PLAYERS_TTL
        ):
            return _users_cache["users"]
        try:
            raw = asyncio.run(_fetch_users(server_url, token))
            users = sorted(
                [
                    {
                        "user_id": user.user_id,
                        "name": user.display_name or user.username or user.user_id,
                    }
                    for user in raw
                    if user.enabled and user.user_id
                ],
                key=lambda user: user["name"].casefold(),
            )
        except Exception:
            logger.warning("Could not list Music Assistant users")
            users = None
        _users_cache.update(at=time.monotonic(), key=key, users=users)
        return users
