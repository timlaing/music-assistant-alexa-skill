"""Locked, independent snapshots for MA streams and Alexa playback metadata."""

import sys
import threading
import time
import types
from copy import deepcopy
from threading import RLock
from urllib.parse import unquote, urlsplit

_lock = RLock()
_ma = None
_alexa = None
_version = 0
_player_snapshots = {}

# Live-page (MA 2.11) state.
LIVE_PAGE_TIMEOUT = 6
_live_lock = threading.Lock()
_live_pages = {}
_pending = {}
_rendered_stream = {}
_reports = {}

# Per-player request scoping (thread local), matching upstream's shared_store.
_request = threading.local()
_by_player = _player_snapshots


def page_live(player_id):
    if not player_id:
        return False
    with _live_lock:
        return time.time() - _live_pages.get(player_id, 0) < LIVE_PAGE_TIMEOUT


def mark_page_live(player_id):
    if not player_id:
        return
    with _live_lock:
        _live_pages[player_id] = time.time()


def add_pending(player_id, action):
    if not player_id:
        return
    with _live_lock:
        _pending.setdefault(player_id, []).append(action)


def pop_pending(player_id):
    with _live_lock:
        return _pending.pop(player_id, [])


def set_report(player_id, activity, offset_ms, stream_url, observed_at=None):
    if not player_id:
        return
    with _live_lock:
        _reports[player_id] = {
            "activity": activity,
            "offsetMs": int(offset_ms),
            "observedAt": observed_at if observed_at is not None else time.time(),
            "streamUrl": stream_url,
        }


def get_report(player_id):
    with _live_lock:
        report = _reports.get(player_id)
        return dict(report) if report else None


def stream_key(url):
    """Identity of a stream URL: its path, decoded, without the extension."""
    if not url:
        return None
    from urllib.parse import urlparse, unquote

    path = unquote(urlparse(str(url)).path or "")
    head, dot, ext = path.rpartition(".")
    return head if dot and "/" not in ext else path


def set_request_player(player_id):
    _request.player = player_id or None


def request_player():
    return getattr(_request, "player", None)


def store_for(player_id):
    with _lock:
        if player_id and player_id in _player_snapshots:
            return _player_snapshots[player_id]
        return _ma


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
        if not isinstance(player, str) or not player:
            player = None

        old_snapshot = _player_snapshots.get(player) if player else None

        old_stream = None
        if old_snapshot:
            old_stream = old_snapshot.get("streamUrl")
        elif _ma and player and _ma.get("playerId") == player:
            old_stream = _ma.get("streamUrl")

        old_first_seen = None
        if old_snapshot:
            old_first_seen = old_snapshot.get("streamFirstSeen")
        elif _ma and player and _ma.get("playerId") == player:
            old_first_seen = _ma.get("streamFirstSeen")

        old_stream_at = None
        old_stream_title = None
        if old_snapshot:
            old_stream_at = old_snapshot.get("streamAt")
            old_stream_title = old_snapshot.get("streamTitle")
        elif _ma and player and _ma.get("playerId") == player:
            old_stream_at = _ma.get("streamAt")
            old_stream_title = _ma.get("streamTitle")

        new_stream = payload.get("streamUrl")
        from skill import echo_position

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

        same_stream = bool(old_stream_at) and stream_key(old_stream) == stream_key(
            new_stream
        )
        stream_at = old_stream_at if same_stream else time.time()
        stream_title = old_stream_title if same_stream else payload.get("title")

        _ma = deepcopy(payload)

        _ma.update(
            playerId=player,
            version=_version,
            timestamp=time.time(),
            streamFirstSeen=stream_first_seen,
            streamAt=stream_at,
            streamTitle=stream_title,
        )
        if player and new_stream:
            _player_snapshots[player] = deepcopy(_ma)
        elif not player:
            _player_snapshots.clear()
        return _version


def set_alexa(payload):
    global _alexa
    with _lock:
        _alexa = deepcopy(payload)


def player_from_stream(url):
    if not isinstance(url, str):
        return None
    parts = urlsplit(url).path.strip("/").split("/")
    queue_stream = len(parts) >= 5 and parts[-5] in ("flow", "single")
    source_stream = len(parts) >= 4 and parts[-4] == "source"
    if not queue_stream and not source_stream:
        return None
    filename, separator, extension = parts[-1].rpartition(".")
    if not separator or extension not in ("mp3", "flac", "wav", "aac", "pcm", "ogg"):
        return None
    return unquote(filename) or None


def get_player_snapshot(player):
    with _lock:
        snapshot = _player_snapshots.get(player)
        if snapshot is None and _ma and not _ma.get("playerId"):
            snapshot = _ma
        return deepcopy(snapshot)


# Make shared_store._store behave like upstream's per-player property.
class _StoreModule(types.ModuleType):
    @property
    def _store(self):
        return store_for(request_player())

    @_store.setter
    def _store(self, value):
        global _ma
        player = request_player()
        with _lock:
            if player:
                _player_snapshots[player] = value
            else:
                _ma = value

    @property
    def _by_player(self):
        return _player_snapshots

    @_by_player.setter
    def _by_player(self, value):
        # Keep alias in sync (best effort).
        pass


sys.modules[__name__].__class__ = _StoreModule
