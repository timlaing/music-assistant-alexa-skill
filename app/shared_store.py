"""Locked, independent snapshots for MA streams and Alexa playback metadata."""

import math
import re
import threading
import time
from copy import deepcopy
from threading import RLock
from urllib.parse import unquote, urlsplit

_lock = RLock()
_ma = None
_alexa = None
_version = 0
_player_snapshots = {}
_resume_handoffs = {}
_device_players = {}

_STREAM_EXTENSIONS = ("mp3", "flac", "wav", "aac", "pcm", "ogg")
_EXT_RE = re.compile(r"\.(?:{})$".format("|".join(_STREAM_EXTENSIONS)), re.IGNORECASE)


def extract_player_key(stream_url):
    """Extract the MA player name from the final stream URL path segment."""
    if not stream_url or not isinstance(stream_url, str):
        return None
    try:
        parts = [part for part in urlsplit(stream_url).path.split("/") if part]
        if not parts:
            return None
        candidate = unquote(parts[-1]).strip()
        if not _EXT_RE.search(candidate):
            return None
        return _EXT_RE.sub("", candidate).strip() or None
    except (TypeError, ValueError):
        return None


def bind_device_player(device_id, player_key):
    """Remember which MA player a device last began playing (issue #189)."""
    if not device_id or not player_key:
        return
    with _lock:
        _device_players[device_id] = player_key


def get_device_player(device_id):
    with _lock:
        return _device_players.get(device_id) if device_id else None


def begin_resume_handoff(player, ticket=None):
    """Reserve a fresh push for the pending native Alexa resume response."""
    with _lock:
        previous = _resume_handoffs.pop(player, None)
        if previous:
            previous["event"].set()
        snapshot = _player_snapshots.get(player) or {}
        handoff = {
            "event": threading.Event(),
            "old_url": snapshot.get("streamUrl"),
            "ticket": ticket,
            "url": None,
        }
        _resume_handoffs[player] = handoff
        return handoff


def claim_resume_stream(player, url):
    """Only claim a newly pushed stream of the exact waiting player."""
    with _lock:
        handoff = _resume_handoffs.get(player)
        if not handoff or not url or url == handoff["old_url"] or handoff["url"]:
            return False
        if handoff["ticket"] is not None:
            from skill import playback_requests

            if not playback_requests.current(handoff["ticket"]):
                return False
        handoff["url"] = url
        handoff["event"].set()
        return True


def cancel_resume_handoff(player, handoff):
    """Release only this reservation, leaving a newer resume untouched."""
    with _lock:
        if _resume_handoffs.get(player) is handoff:
            _resume_handoffs.pop(player, None)
            handoff["event"].set()


def wait_resume_stream(player, handoff, timeout):
    """Return a claimed stream, or let subsequent pushes use normal speech."""
    handoff["event"].wait(timeout)
    with _lock:
        if _resume_handoffs.get(player) is not handoff:
            return None
        _resume_handoffs.pop(player, None)
        return handoff["url"]


# Live-page (MA 2.11) state.
LIVE_PAGE_TIMEOUT = 6
_live_lock = threading.Lock()
_live_pages = {}
_pending = {}
_rendered_stream = {}
_reports = {}


def page_live(player_id):
    if not player_id:
        return False
    with _live_lock:
        return _page_live(player_id)


def _page_live(player_id):
    last_seen = _live_pages.get(player_id)
    return last_seen is not None and time.time() - last_seen < LIVE_PAGE_TIMEOUT


def mark_page_live(player_id):
    if not player_id:
        return
    with _live_lock:
        if not _page_live(player_id):
            _pending.pop(player_id, None)
            _rendered_stream.pop(player_id, None)
        _live_pages[player_id] = time.time()


def queue_live_action(player_id, action, stream_url=None):
    """Queue an action only if MA can still rely on the open screen."""
    with _live_lock:
        if not _page_live(player_id):
            return False
        if action != "stream" or stream_key(stream_url) != stream_key(
            _rendered_stream.get(player_id)
        ):
            # Only the last pending action of each kind is needed for a screen.
            actions = _pending.setdefault(player_id, [])
            if action in actions:
                actions.remove(action)
            actions.append(action)
        return True


def rendered_stream(player_id, initial_url):
    with _live_lock:
        if initial_url:
            return _rendered_stream.setdefault(player_id, initial_url)
        return _rendered_stream.get(player_id)


def set_rendered_stream(player_id, url):
    with _live_lock:
        _rendered_stream[player_id] = url


def pop_pending(player_id):
    with _live_lock:
        return _pending.pop(player_id, [])


def set_report(
    player_id,
    activity,
    offset_ms,
    stream_url,
    observed_at=None,
    track_offset_ms=None,
    queue_item_id=None,
    anchor_at=None,
    resumed_at=None,
    sample_key=None,
):
    if not player_id or not math.isfinite(offset_ms) or offset_ms < 0:
        return
    with _live_lock:
        _reports[player_id] = {
            "activity": activity,
            "offsetMs": int(offset_ms),
            "observedAt": observed_at if observed_at is not None else time.time(),
            "streamUrl": stream_url,
            "trackOffsetMs": track_offset_ms,
            "queueItemId": queue_item_id,
            "anchorAt": anchor_at,
            "resumedAt": resumed_at,
            "sampleKey": sample_key,
        }


def get_report(player_id):
    with _live_lock:
        report = _reports.get(player_id)
        return dict(report) if report else None


def stream_key(url):
    """Identity of a stream URL: its path, decoded, without the extension."""
    if not url:
        return None
    path = unquote(urlsplit(url).path)
    head, dot, ext = path.rpartition(".")
    return head if dot and "/" not in ext else path


def get_ma():
    with _lock:
        return deepcopy(_ma)


def get_alexa():
    with _lock:
        return deepcopy(_alexa)


def set_ma(payload):
    global _ma, _version
    with _lock:
        _version += 1
        player = payload.get("playerId") or player_from_stream(payload.get("streamUrl"))
        if not payload.get("playerId") and player and player not in _player_snapshots:
            # A metadata-only push from the alexa_devices provider can omit
            # playerId while its stream filename carries the Echo serial instead
            # of the MA player id. Match the existing snapshot by stream path so
            # the richer track metadata updates the same player slot.
            key = stream_key(payload.get("streamUrl"))
            if key:
                for known, snapshot in _player_snapshots.items():
                    if (
                        snapshot.get("playerId") == known
                        and stream_key(snapshot.get("streamUrl")) == key
                    ):
                        player = known
                        break

        # Get the previous snapshot for this player (if any) to preserve streamFirstSeen
        old_snapshot = _player_snapshots.get(player) if player else None

        # Extract player-specific old stream for comparison
        old_stream = None
        if old_snapshot:
            old_stream = old_snapshot.get("streamUrl")
        elif _ma and player and player == _ma.get("playerId"):
            # Only use global _ma history if its playerId matches the resolved player
            old_stream = _ma.get("streamUrl")

        # Extract player-specific old first_seen for comparison
        old_first_seen = None
        if old_snapshot:
            old_first_seen = old_snapshot.get("streamFirstSeen")
        elif _ma and player and player == _ma.get("playerId"):
            # Only use global _ma history if its playerId matches the resolved player
            old_first_seen = _ma.get("streamFirstSeen")

        new_stream = payload.get("streamUrl")
        _ma = deepcopy(payload)

        # Track when this stream URL was first pushed. Preserve stream_first_seen
        # when the same player continues playing the same stream URL (re-push of
        # same stream), and only reset when the playback identity changes.
        # The query string is part of the identity: a changed query (a new
        # playback's token) resets the grace window, while a byte-identical URL
        # preserves it.
        from skill import echo_position

        # Use player-specific old stream for comparison when available
        if (
            old_stream
            and new_stream
            and echo_position._stream_key(old_stream, include_query=True)
            == echo_position._stream_key(new_stream, include_query=True)
            and old_first_seen is not None
        ):
            stream_first_seen = old_first_seen
        else:
            stream_first_seen = time.time()
        _ma.update(
            playerId=player,
            version=_version,
            timestamp=time.time(),
            streamFirstSeen=stream_first_seen,
        )
        if player and new_stream:
            _player_snapshots[player] = deepcopy(_ma)
        elif not player:
            # The push may replace any player's stream; serve it to all, as upstream
            # does, rather than an older per-player stream.
            _player_snapshots.clear()
        return _version


def set_alexa(payload):
    global _alexa
    with _lock:
        _alexa = deepcopy(payload)


def player_from_stream(url):
    """Stock MA stream URLs identify the output player in the final filename.

    Queue streams are /flow|single/<session>/<queue>/<item>/<player>.<fmt>; plugin
    sources (e.g. line-in) are /source/<session>/<source player>/<player>.<fmt>.
    """
    if not isinstance(url, str):
        return None
    parts = urlsplit(url).path.strip("/").split("/")
    queue_stream = len(parts) >= 5 and parts[-5] in ("flow", "single")
    source_stream = len(parts) >= 4 and parts[-4] == "source"
    if not queue_stream and not source_stream:
        return None
    filename, separator, extension = parts[-1].rpartition(".")
    if not separator or extension.lower() not in _STREAM_EXTENSIONS:
        return None
    return unquote(filename) or None


def get_player_snapshot(player):
    with _lock:
        snapshot = _player_snapshots.get(player)
        if snapshot is None and _ma and not _ma.get("playerId"):
            snapshot = _ma  # stream URLs that do not name their player
        return deepcopy(snapshot)
