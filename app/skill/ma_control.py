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
    ConnectionClosed,
    ConnectionFailed,
    InvalidServerVersion,
    InvalidState,
    NotConnected,
    TransportError,
)
from music_assistant_models.enums import MediaType
from music_assistant_models.errors import (
    AuthenticationFailed,
    AuthenticationRequired,
    InvalidToken,
    MusicAssistantError,
)

from env_secrets import get_env_secret
from . import playback_requests

logger = logging.getLogger(__name__)

PLAYERS_ALL_COMMAND = "players/all"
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
        return await client.send_command(PLAYERS_ALL_COMMAND)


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
        players = await client.send_command(PLAYERS_ALL_COMMAND) or []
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


# Track timing fallback for pushes that omit durationMs/elapsedMs/queueItemId
# (issue #204). Each query opens a short-lived WebSocket connection, so results
# and failures are cached briefly to stay well clear of per-refresh polling.
_TIMING_TTL = 2.0
_TIMING_FAILURE_TTL = 30.0
_TIMING_FETCH_TIMEOUT = 2.5
_TIMING_CANCEL_TIMEOUT = 0.5
_TIMING_CACHE_MAX_AGE = 120.0
_timing_lock = threading.Lock()
_timing_cache = {}

_LIVE_MEDIA_TYPES = {
    MediaType.RADIO.value,
    MediaType.PLUGIN_SOURCE.value,
    MediaType.AUDIO_SOURCE.value,
    MediaType.FLOW_STREAM.value,
}

# Connection/credential failures must reach fetch_player_timing's server-wide
# failure cache; only local per-player/queue command misses are swallowed.
_MA_UNAVAILABLE_ERRORS = (
    TransportError,
    ConnectionClosed,
    InvalidServerVersion,
    InvalidState,
    NotConnected,
    AuthenticationFailed,
    AuthenticationRequired,
    InvalidToken,
    aiohttp.ClientError,
    OSError,
    TimeoutError,
)


def _finite_non_negative(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0:
            return None
    except OverflowError:
        return None
    return float(value)


def _enum_value(value):
    return getattr(value, "value", value)


def _match_player_id(all_players, candidates):
    if not isinstance(all_players, list):
        return None
    rows = [
        row
        for row in all_players
        if isinstance(row, dict) and isinstance(row.get("player_id"), str)
    ]
    for candidate in candidates:
        for row in rows:
            if row["player_id"] == candidate:
                return row["player_id"]
    folded = [(row, row.get("name")) for row in rows]
    for candidate in candidates:
        wanted = candidate.casefold()
        for row, name in folded:
            if isinstance(name, str) and name.casefold() == wanted:
                return row["player_id"]
    return None


def _as_dict(value):
    return value if isinstance(value, dict) else {}


def _positive_duration(*sources):
    for source in sources:
        value = _finite_non_negative(source.get("duration"))
        if value and value > 0:
            return value
    return None


def _elapsed_sample(*sources):
    for source in sources:
        value = _finite_non_negative(source.get("elapsed_time"))
        if value is not None:
            updated = _finite_non_negative(source.get("elapsed_time_last_updated"))
            return value, updated
    return None, None


def _current_elapsed(elapsed_s, last_updated, state, now):
    if elapsed_s is None:
        return None
    if state == "playing" and last_updated and 0 < last_updated <= now + 60:
        elapsed_s += max(0.0, now - last_updated)
    return int(elapsed_s * 1000)


def _extract_player_timing(player, queue, now=None):
    """Build a timing overlay from raw ``players/get`` and ``player_queues/get``."""
    now = time.time() if now is None else now
    queue = _as_dict(queue)
    current_media = _as_dict(player.get("current_media"))
    current_item = _as_dict(queue.get("current_item"))
    media_item = _as_dict(current_item.get("media_item"))

    media_type = (
        media_item.get("media_type")
        or current_media.get("media_type")
        or player.get("media_type")
    )
    media_type = str(_enum_value(media_type) or "").lower()
    duration_s = _positive_duration(current_media, current_item, media_item)
    elapsed_s, last_updated = _elapsed_sample(
        current_item, queue, current_media, player
    )
    state = _enum_value(queue.get("state")) or _enum_value(player.get("playback_state"))
    elapsed_ms = _current_elapsed(elapsed_s, last_updated, state, now)

    confirmed_live = media_type in _LIVE_MEDIA_TYPES
    overlay = {}
    if confirmed_live:
        # Radio/live streams must stay indeterminate even if MA reports a
        # container duration or the push carried a stale durationMs.
        overlay["liveStream"] = True
        overlay["durationMs"] = 0
        if elapsed_ms is not None:
            overlay["elapsedMs"] = elapsed_ms
    elif duration_s:
        duration_ms = int(duration_s * 1000)
        overlay["liveStream"] = False
        overlay["durationMs"] = duration_ms
        if elapsed_ms is not None:
            overlay["elapsedMs"] = min(elapsed_ms, duration_ms)
    # Without a duration or confirmed live media_type, keep the push's own
    # duration/live classification rather than downgrading a bounded track.
    if "elapsedMs" in overlay:
        # Only a freshly fetched elapsed sample is timestamped at fetch time;
        # otherwise the merge must retain the push timestamp to age its sample.
        overlay["timestamp"] = now
    queue_item_id = current_item.get("queue_item_id") or current_media.get(
        "queue_item_id"
    )
    if isinstance(queue_item_id, str) and queue_item_id:
        overlay["queueItemId"] = queue_item_id
    return overlay


async def _safe_command(client, command, **kwargs):
    try:
        return await client.send_command(command, **kwargs)
    except _MA_UNAVAILABLE_ERRORS:
        raise
    except Exception:
        # Local per-player/queue misses (unknown player, empty queue, etc.).
        return None


async def _lookup_player(client, candidates):
    all_players = await _safe_command(client, PLAYERS_ALL_COMMAND)
    resolved_id = _match_player_id(all_players, candidates)
    order = ([resolved_id] if resolved_id else []) + list(candidates)
    for player_id in order:
        player = await _safe_command(client, "players/get", player_id=player_id)
        if isinstance(player, dict):
            return player, player.get("player_id") or player_id
    return None, None


async def _lookup_queue(client, resolved_id, player):
    queue_ids = [resolved_id]
    active_source = player.get("active_source")
    if isinstance(active_source, str) and active_source:
        queue_ids.insert(0, active_source)
    for queue_id in queue_ids:
        queue = await _safe_command(client, "player_queues/get", queue_id=queue_id)
        if isinstance(queue, dict):
            return queue
    return None


async def _fetch_player_timing(server_url, token, candidates):
    """Query ``players/get`` and ``player_queues/get`` for matching timing."""
    async with (
        asyncio.timeout(_TIMING_FETCH_TIMEOUT),
        aiohttp.ClientSession() as session,
        MusicAssistantClient(server_url, session, token=token) as client,
    ):
        player, resolved_id = await _lookup_player(client, candidates)
        if not player:
            return None
        queue = await _lookup_queue(client, resolved_id, player)
        return _extract_player_timing(player, queue)


def _dedupe_refs(candidates):
    refs = []
    for ref in candidates or ():
        if isinstance(ref, str) and ref.strip() and ref.strip() not in refs:
            refs.append(ref.strip())
    return refs


def _cached_timing(key, down_key):
    now = time.monotonic()
    with _timing_lock:
        entry = _timing_cache.get(key)
        if entry and now - entry["at"] < entry["ttl"]:
            return True, entry["overlay"]
        if entry:
            _timing_cache.pop(key, None)
        # An expired player entry must not hide a still-valid server-wide
        # failure entry (30 s backoff), so check down_key independently.
        down = _timing_cache.get(down_key)
        if down and now - down["at"] < down["ttl"]:
            return True, down["overlay"]
        cutoff = now - _TIMING_CACHE_MAX_AGE
        for old_key in [k for k, item in _timing_cache.items() if item["at"] < cutoff]:
            _timing_cache.pop(old_key, None)
    return False, None


def fetch_player_timing(candidates, stream_url=None, version=None):
    """Return cached MA track-timing overlay for ``candidates``, or None.

    ``candidates`` are player ids or display names in priority order (mapped
    player, push ``playerId``, bound player key, stream filename stem). Returns
    None when ``MA_API_URL``/``MA_API_TOKEN`` are unset, MA is unreachable, or no
    player matches; never raises into the Alexa response path.
    """
    server_url = get_env_secret("MA_API_URL")
    token = get_env_secret("MA_API_TOKEN")
    refs = _dedupe_refs(candidates)
    if not server_url or not token or not refs:
        return None

    key = (server_url, token, tuple(refs), stream_url or "", version)
    down_key = (server_url, token, "down")
    hit, cached_overlay = _cached_timing(key, down_key)
    if hit:
        return dict(cached_overlay) if cached_overlay else None

    try:
        overlay = _run_player_timing(server_url, token, refs)
        failed = False
    except Exception as exc:
        # Never log exception strings or URLs here: they can embed tokens or
        # MA host details. Class name only is enough to diagnose.
        logger.warning(
            "Could not query Music Assistant track timing (%s)",
            type(exc).__name__,
        )
        overlay = None
        failed = True

    # Cache transport failures server-wide so a down MA does not stall every
    # player's refresh; successful (and no-match) answers stay per player/URL.
    with _timing_lock:
        _timing_cache[down_key if failed else key] = {
            "at": time.monotonic(),
            "overlay": overlay if not failed else None,
            "ttl": _TIMING_FAILURE_TTL if failed else _TIMING_TTL,
        }
    return dict(overlay) if overlay else None


def _run_player_timing(server_url, token, refs):
    """Run one timing query with a bounded close that never joins DNS threads.

    ``asyncio.run`` calls ``loop.shutdown_default_executor()`` with a 300s
    join timeout (Python 3.15), which blocks the Alexa response for minutes
    when DNS resolution stalls. Managing the loop here and calling
    ``loop.close()`` (non-blocking executor shutdown) keeps the 2.5s cap real.
    """
    loop = asyncio.new_event_loop()
    task = None
    try:
        task = loop.create_task(_fetch_player_timing(server_url, token, refs))
        return loop.run_until_complete(
            asyncio.wait_for(task, timeout=_TIMING_FETCH_TIMEOUT)
        )
    finally:
        if task is not None and not task.done():
            task.cancel()
            try:
                loop.run_until_complete(
                    asyncio.wait_for(task, timeout=_TIMING_CANCEL_TIMEOUT)
                )
            except (Exception, asyncio.CancelledError):
                pass
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        except Exception:
            pass
        loop.close()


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
