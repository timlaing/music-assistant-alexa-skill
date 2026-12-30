# -*- coding: utf-8 -*-
import gettext
import math
import os
import re
import sys
import threading
import time
import zlib
from contextvars import ContextVar
from urllib.parse import urlsplit

# Fuege /app/src/ zum Python-Pfad hinzu
_app_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _app_src not in sys.path:
    sys.path.insert(0, _app_src)

# shared_store lives beside this package, so the sys.path insert above must
# run first (E402 is deliberate here).
import shared_store  # noqa: E402
from public_urls import quote_url, rewrite_stream_url  # noqa: E402

_ = gettext.gettext

WELCOME_MSG = _("")
HELP_MSG = _(
    "Welcome to {}. You can play, stop, resume listening.  How can I help you ?"
)
UNHANDLED_MSG = _("Sorry, I could not understand what you've just said.")
CANNOT_SKIP_MSG = _(
    "This is radio, you have to wait for previous or next track to play."
)
RESUME_MSG = _("Resuming {}")
NOT_POSSIBLE_MSG = _(
    "This is radio, you can not do that.  You can ask me to stop or pause to stop listening."
)
STOP_MSG = _("")
DEVICE_NOT_SUPPORTED = _("Sorry, this skill is not supported on this device")
DEVICE_NOT_MAPPED_MSG = _(
    "This device is not paired with a Music Assistant player yet. Please configure it on the status page."
)
MA_COMMAND_FAILED_MSG = _("Sorry, I could not reach Music Assistant to skip the track.")

_request_info = ContextVar("playback_metadata", default=None)
_request_payload = ContextVar("playback_payload", default=None)
_request_player_key = ContextVar("playback_player_key", default=None)

# Per-device metadata signatures so APL refresh only emits ExecuteCommands
# when this Echo's own track metadata changed (issue #189).
_meta_lock = threading.Lock()
_device_meta_sig = {}

# Non-queue source endpoints (line-in, plugin sources, announcements) are
# unbounded even when a duration happens to be reported.
SOURCE_STREAM_SEGMENTS = ("source", "pluginsource", "announcement")
# Queue-backed endpoints (/flow/ and /single/) carry a bounded track once MA
# reports a finite track duration.
QUEUE_STREAM_SEGMENTS = ("flow", "single")
# Media types with no skip queue, even when MA reports current-song duration
# from radio now-playing metadata.
LIVE_MEDIA_TYPES = ("radio", "audio_source", "plugin_source", "announcement")


def _media_type_value(media_type):
    value = getattr(media_type, "value", media_type)
    return value.strip().lower() if isinstance(value, str) else ""


def _explicit_live(live, media_type):
    """True for explicit live/radio hints; live=false overrides media-type inference."""
    if live is True:
        return True
    if live is False:
        return False
    return _media_type_value(media_type) in LIVE_MEDIA_TYPES


def _is_live_stream(url, duration=0, live=None, media_type=None):
    if _explicit_live(live, media_type):
        return True
    segments = [part for part in urlsplit(url or "").path.lower().split("/") if part]
    if any(part in SOURCE_STREAM_SEGMENTS for part in segments):
        return True
    if any(part in QUEUE_STREAM_SEGMENTS for part in segments):
        # MA flow-mode queue streams carry a finite track when durationMs > 0.
        # Without a track duration, treat the unbounded WAV header conservatively
        # as live so it gets an indeterminate bar and no seek/skip controls.
        return duration <= 0
    return False


def _slider_type(live_stream, duration):
    """Track timing or a bounded stream gives a determinate; otherwise indeterminate."""
    return "determinate" if duration > 0 or not live_stream else "indeterminate"


def _milliseconds(value):
    """Return a finite, positive millisecond duration, or 0 when unknown."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if not math.isfinite(value) or value <= 0:
        return 0
    return int(value)


def _elapsed_ms(value):
    """Return a finite, non-negative millisecond position, or None when unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return int(value)


def _timing_age_ms(payload):
    """Age of MA's timing sample in ms, so a delayed render starts at the right position.

    shared_store.set_ma stamps each push with ``timestamp`` (epoch seconds).
    Painting an APL screen seconds after MA pushed elapsedMs would otherwise
    seed the progress clock with an old position and add the render delay as
    lost playback.
    """
    timestamp = payload.get("timestamp")
    if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
        return 0
    try:
        age = (time.time() - timestamp) * 1000
    except (OverflowError, OSError, ValueError):
        return 0
    if not math.isfinite(age) or age <= 0:
        return 0
    return int(age)


def stream_url_for_echo(url):
    """Convert MA's FLAC stream URL suffix to the MP3 variant Echo requests."""
    return re.sub(r"(?i)\.flac(?=$|\?)", ".mp3", url or "")


def _timing_stamp(payload, version):
    """Return the APL re-anchor stamp: MA fallback identity or push version."""
    stamp = payload.get("timingStamp")
    if isinstance(stamp, int) and not isinstance(stamp, bool):
        return stamp
    return version if isinstance(version, int) and not isinstance(version, bool) else 0


def _live_classification(payload, url, duration):
    """Return ``(live_stream, explicit_live)`` for a stream snapshot."""
    live_flag = payload.get("live")
    live_hint = live_flag if isinstance(live_flag, bool) else None
    media_type = payload.get("mediaType") or payload.get("media_type")
    explicit_live = _explicit_live(live_hint, media_type)
    live_override = payload.get("liveStream")
    if isinstance(live_override, bool):
        return live_override, explicit_live
    return (
        _is_live_stream(url, duration, live=live_hint, media_type=media_type),
        explicit_live,
    )


def _metadata(payload):
    payload = payload or {}
    secondary = " - ".join(
        str(value) for value in (payload.get("artist"), payload.get("album")) if value
    )
    image = quote_url(payload.get("imageUrl") or "")
    url = stream_url_for_echo(rewrite_stream_url(payload.get("streamUrl") or ""))
    # AlexaSlider and MA's timing pushes both work in milliseconds.
    duration = _milliseconds(payload.get("durationMs"))
    elapsed_sample = _elapsed_ms(payload.get("elapsedMs"))
    elapsed = elapsed_sample or 0
    if duration and elapsed:
        elapsed = min(elapsed, duration)
    # MA player snapshots carry a monotonic `version`; that is the timingStamp
    # the APL screen watches to re-anchor its clock on fresh pushes. MA timing
    # fallback supplies an explicit composite stamp when timing arrives without
    # a new push. The /alexa/push-url path (set_alexa) has neither, so its stamp
    # stays 0.
    version = payload.get("version")
    stamp = _timing_stamp(payload, version)
    live_stream, explicit_live = _live_classification(payload, url, duration)
    # Live radio has no seekable duration: even when MA reports a now-playing
    # song length, keep the indeterminate bar and play/pause-only controls.
    if explicit_live:
        duration = 0
        elapsed_sample = None
        elapsed = 0
    return {
        "audioSources": url,
        "backgroundImageSource": image,
        "coverImageSource": image,
        "headerAttributionImage": "",
        "headerTitle": "",
        "headerSubtitle": "",
        "primaryText": payload.get("title") or "",
        "secondaryText": secondary,
        "queueItemId": payload.get("queueItemId") or "",
        # MA pushes the current track's timing on play and on track changes;
        # the APL screen advances elapsed time locally between updates.
        "durationMs": duration,
        "elapsedMs": elapsed,
        "hasElapsedSample": elapsed_sample is not None,
        # Only a real position sample may be aged; a missing elapsedMs must not
        # turn the render delay into a fabricated playback position.
        "timingAgeMs": _timing_age_ms(payload) if elapsed_sample is not None else 0,
        "timingStamp": stamp,
        "liveStream": live_stream,
        "sliderType": _slider_type(live_stream, duration),
    }


def select_stream(payload, player_key=None):
    """Pin one player's stream, metadata and snapshot key to this Alexa response."""
    _request_payload.set(dict(payload) if isinstance(payload, dict) else None)
    _request_info.set(_metadata(payload))
    _request_player_key.set(
        player_key
        or (payload or {}).get("playerId")
        or shared_store.extract_player_key((payload or {}).get("streamUrl"))
    )


def get_player_key():
    """Return the `_player_snapshots` key for the currently pinned stream."""
    return _request_player_key.get()


def has_pinned_stream():
    """True when this request already has a pinned stream snapshot."""
    return _request_info.get() is not None


def _resolve_payload(device_id=None, prefer_latest=False):
    """Return (payload, player_key) for this Echo's own playback slot (issues #33, #189)."""
    player = None
    if device_id:
        from . import device_mapping

        player = device_mapping.get_player_for_device(device_id)
    if player:
        # A mapped player that has not pushed a stream of its own pins nothing:
        # falling back to the latest push would hand this Echo another queue's
        # stream (test_mapped_player_without_stream_cannot_use_another_players_stream).
        return shared_store.get_player_snapshot(player), player
    if not prefer_latest and device_id:
        bound = shared_store.get_device_player(device_id)
        if bound:
            snapshot = shared_store.get_player_snapshot(bound)
            if snapshot is not None:
                return snapshot, bound
    return shared_store.get_ma(), None


def _needs_ma_timing(payload):
    """True when a push left track timing or identity incomplete."""
    if _milliseconds(payload.get("durationMs")) <= 0:
        return True
    if _elapsed_ms(payload.get("elapsedMs")) is None:
        return True
    queue_item_id = payload.get("queueItemId")
    return not (isinstance(queue_item_id, str) and queue_item_id)


def _ma_timing_stamp(version, overlay):
    """Stable numeric APL re-anchor stamp for a push + MA timing identity.

    Changes when the push version changes or when MA-derived timing appears or
    changes (so late-arriving timing re-anchors the progress clock), but stays
    constant across cached refreshes of the same timing so the clock is not
    reset every 2 s.
    """
    base = version if isinstance(version, int) and not isinstance(version, bool) else 0
    identity = (
        "|".join(
            str(overlay.get(key) or "")
            for key in ("durationMs", "queueItemId", "liveStream")
        )
        + "|elapsed:"
        + str("elapsedMs" in overlay)
    )
    return (base + 1) * 2**32 + zlib.crc32(identity.encode("utf-8"))


def _with_ma_timing(payload, device_id=None, player_key=None):
    """Backfill missing push timing from MA's control API (issue #204).

    Providers such as ``alexa_devices`` push stream URLs and titles without
    timing; when ``MA_API_URL``/``MA_API_TOKEN`` are configured we query MA for
    the player's current track timing and bounded/live classification instead.
    Any failure degrades to the push payload unchanged.
    """
    if not isinstance(payload, dict) or not payload.get("streamUrl"):
        return payload
    if not _needs_ma_timing(payload):
        return payload

    from . import device_mapping, ma_control

    mapped_player = (
        device_mapping.get_player_for_device(device_id) if device_id else None
    )
    stream_url = payload.get("streamUrl")
    candidates = [
        mapped_player,
        payload.get("playerId"),
        player_key,
        shared_store.player_from_stream(stream_url),
        shared_store.extract_player_key(stream_url),
    ]
    version = payload.get("version")
    try:
        overlay = ma_control.fetch_player_timing(
            candidates, stream_url=stream_url, version=version
        )
    except Exception:
        return payload
    if not overlay:
        return payload
    merged = dict(payload)
    merged.update(overlay)
    merged["timingStamp"] = _ma_timing_stamp(version, overlay)
    return merged


def begin_request(device_id=None, prefer_latest=False):
    """Pin this request's stream metadata (issues #33, #189).

    When the requesting Echo is mapped to an MA player (/devices), pin that
    player's own push: several Echoes can play different queues at once, and
    MA pushes every player's URL within a fraction of a second. An unmapped
    device pins its bound player's push, or the latest push on a fresh play
    (``prefer_latest``), exactly as before.
    """
    payload, player_key = _resolve_payload(device_id, prefer_latest=prefer_latest)
    select_stream(payload, player_key)
    return payload


def get_info():
    snapshot = _request_info.get()
    return dict(snapshot) if snapshot is not None else _metadata(shared_store.get_ma())


def enrich_pinned_timing(device_id=None):
    """Return this request's APL metadata backfilled from MA when incomplete.

    Only called on APL render/refresh paths so non-APL intents (voice resume,
    pause, etc.) never open extra WebSocket connections to Music Assistant.
    """
    raw = _request_payload.get()
    if raw is None:
        return get_info()
    player_key = _request_player_key.get()
    enriched = _with_ma_timing(raw, device_id=device_id, player_key=player_key)
    if enriched is not raw:
        select_stream(enriched, player_key)
    return get_info()


def _meta_signature(payload, info, player_key, previous=None, enrich_timing=True):
    """Build the APL change signature, keeping MA timing on URL-only reads."""
    base = (
        (payload or {}).get("version"),
        player_key,
        info.get("audioSources"),
        info.get("primaryText"),
        info.get("secondaryText"),
        info.get("coverImageSource"),
    )
    timing = (
        info.get("timingStamp"),
        info.get("hasElapsedSample"),
        info.get("durationMs"),
        info.get("sliderType"),
        info.get("queueItemId"),
    )
    if (
        not enrich_timing
        and isinstance(previous, tuple)
        and len(previous) == 11
        and previous[:6] == base
    ):
        timing = previous[6:]
    return base + timing


def get_latest(
    device_id=None, prefer_latest=False, track_changes=False, enrich_timing=True
):
    """Read this process directly; an empty store is normal before the first push.

    `device_id` scopes "latest" to the requesting Echo's own player so a
    refresh from one Echo never shows another player's stream (issue #33).
    `track_changes=True` compares this Echo's metadata signature with the last
    one seen, so APLUserEventHandler only emits ExecuteCommands on real changes
    (issue #189). `enrich_timing=False` skips the MA control-API timing fallback
    for callers that only need the stream URL (issue #204).
    """
    payload = begin_request(device_id, prefer_latest=prefer_latest)
    info = enrich_pinned_timing(device_id) if enrich_timing else get_info()
    player_key = (
        _request_player_key.get()
        or (payload or {}).get("playerId")
        or shared_store.extract_player_key(info.get("audioSources"))
    )
    sig_key = device_id or "_default"
    with _meta_lock:
        prev_sig = _device_meta_sig.get(sig_key)
        sig = _meta_signature(
            payload, info, player_key, previous=prev_sig, enrich_timing=enrich_timing
        )
        changed = (prev_sig != sig) if track_changes else True
        if info.get("audioSources"):
            _device_meta_sig[sig_key] = sig
    return {"changed": changed, "info": dict(info), "playerKey": player_key}
