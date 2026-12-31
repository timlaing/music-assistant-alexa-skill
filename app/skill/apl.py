# -*- coding: utf-8 -*-

import json
import logging
import math
import os
import sys
import threading
import time
import uuid

from ask_sdk_model.interfaces.alexa.presentation.apl import RenderDocumentDirective

from . import data

# Ensure /app/src is on the Python path so shared modules can be imported
_app_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _app_src not in sys.path:
    sys.path.insert(0, _app_src)

from public_urls import quote_url, rewrite_stream_url  # noqa: E402


def _load_apl_template():
    # type: () -> dict
    """Load the APL document template from JSON file."""
    template_path = os.path.join(os.path.dirname(__file__), "apl_document.json")
    with open(template_path, "r") as f:
        document = json.load(f)
    if not video_playback_enabled():
        document["layouts"]["AudioPlayer"]["item"][0]["items"][2]["items"][1][
            "items"
        ].pop()
    return document


def video_playback_enabled():
    """Opt in to the local APL media playback experiment."""
    return os.environ.get("APL_VIDEO_PLAYBACK") == "1"


def _set_autoplay(apl_document, autoplay):
    """Keep the transport control icons in sync with AudioPlayer's paused state."""
    try:
        slider_container = apl_document["layouts"]["AudioPlayer"]["item"][0]["items"][
            2
        ]["items"][1]["items"]
        slider_container[0]["items"][0]["item"][1]["autoplay"] = autoplay
        slider_container[0]["items"][0]["item"][2]["autoplay"] = autoplay
        slider_container[2]["items"][1]["autoplay"] = autoplay
        if video_playback_enabled():
            slider_container[3]["autoplay"] = autoplay
    except (KeyError, IndexError):
        logging.debug("Could not set transport autoplay in APL template")


def _paused_elapsed(paused_offset_ms, duration, elapsed):
    if not isinstance(paused_offset_ms, (int, float)) or isinstance(
        paused_offset_ms, bool
    ):
        return elapsed
    # A session-new pause has no onPause event in this session, so use the
    # device's last authoritative paused position when available.
    return min(paused_offset_ms, duration) if duration > 0 else max(0, paused_offset_ms)


def _initial_elapsed(initial_offset_ms, duration, elapsed):
    if (
        not isinstance(initial_offset_ms, (int, float))
        or isinstance(initial_offset_ms, bool)
        or not math.isfinite(initial_offset_ms)
        or initial_offset_ms < 0
    ):
        return elapsed, False
    return (
        min(initial_offset_ms, duration) if duration > 0 else int(initial_offset_ms)
    ), True


def _template_values(metadata, start_paused, paused_offset_ms, initial_offset_ms=None):
    duration = metadata.get("durationMs") or 0
    live_stream = bool(metadata.get("liveStream"))
    stamp = metadata.get("timingStamp") or 0
    queue_item = metadata.get("queueItemId") or ""
    elapsed = metadata.get("elapsedMs") or 0
    use_initial_offset = False
    if start_paused:
        elapsed = _paused_elapsed(paused_offset_ms, duration, elapsed)
    elif initial_offset_ms is not None:
        elapsed, use_initial_offset = _initial_elapsed(
            initial_offset_ms, duration, elapsed
        )
    # MA's track timing (not the unbounded live stream's event.duration)
    # drives the slider; bounded streams can fall back to event.duration.
    slider_type = metadata.get("sliderType") or (
        "determinate" if duration > 0 or not live_stream else "indeterminate"
    )
    return {
        "audioSources": metadata.get("audioSources", ""),
        "backgroundImageSource": metadata.get("backgroundImageSource", ""),
        "coverImageSource": metadata.get("coverImageSource", ""),
        "headerAttributionImage": metadata.get("headerAttributionImage", ""),
        "headerTitle": metadata.get("headerTitle", ""),
        "headerSubtitle": metadata.get("headerSubtitle", ""),
        "primaryText": metadata.get("primaryText", ""),
        "secondaryText": metadata.get("secondaryText", ""),
        "durationMs": duration,
        "elapsedMs": elapsed,
        # The sample's age keeps a delayed render in sync with playback; a
        # paused render or a PlayDirective starting at `offset` must not age it.
        "timingAgeMs": (
            0
            if start_paused or use_initial_offset
            else (metadata.get("timingAgeMs") or 0)
        ),
        "paused": bool(start_paused),
        "queueItemId": queue_item,
        "incomingElapsedMs": elapsed,
        "incomingTimingStamp": stamp,
        "incomingQueueItemId": queue_item,
        "timingStamp": stamp,
        "hasElapsedSample": bool(metadata.get("hasElapsedSample")),
        "liveStream": live_stream,
        # Live/radio has no queue to skip; play/pause stays available.
        "audioControlType": "none" if live_stream else "skip",
        "sliderType": slider_type,
    }


DEFAULT_APL_TOKEN = "playbackToken"
_DEFAULT_DEVICE_KEY = "__default__"
_REASSERT_INTERVAL_SECONDS = 5.0

_token_lock = threading.Lock()
_device_tokens = {}
_reassert_times = {}


def _record_rendered_token(device_id, token):
    key = device_id or _DEFAULT_DEVICE_KEY
    now = time.monotonic()
    with _token_lock:
        if len(_device_tokens) > 256 and key not in _device_tokens:
            oldest = next(iter(_device_tokens))
            _device_tokens.pop(oldest, None)
            _reassert_times.pop(oldest, None)
        _device_tokens[key] = token
        # A fresh render also resets the screen re-assertion throttle.
        _reassert_times[key] = now


def last_rendered_token(device_id=None):
    """Most recent RenderDocument token sent for this device, if any."""
    with _token_lock:
        return _device_tokens.get(device_id) or _device_tokens.get(_DEFAULT_DEVICE_KEY)


def displayed_token(handler_input):
    """Token of the APL document the device reports in its visual context."""
    context = getattr(handler_input.request_envelope, "context", None)
    apl_state = getattr(context, "alexa_presentation_apl", None)
    return getattr(apl_state, "token", None)


def can_reassert(device_id):
    """Rate-limit full APL re-assertions when the native player covers the screen."""
    key = device_id or _DEFAULT_DEVICE_KEY
    now = time.monotonic()
    with _token_lock:
        last = _reassert_times.get(key)
        if last is not None and now - last < _REASSERT_INTERVAL_SECONDS:
            return False
        _reassert_times[key] = now
        return True


def add_apl(
    response_builder,
    start_paused=False,
    paused_offset_ms=None,
    device_id=None,
    initial_offset_ms=None,
):
    # type: (ResponseFactory, bool, object, object, object) -> object
    """Add a RenderDocumentDirective with a unique presentation token."""
    metadata = _get_metadata(device_id) if device_id else _get_metadata()
    if not metadata:
        logging.warning("No metadata available for APL rendering")
        return None

    apl_document = _load_apl_template()
    _set_autoplay(apl_document, not start_paused)
    try:
        apl_document["mainTemplate"]["items"][0].update(
            _template_values(
                metadata, start_paused, paused_offset_ms, initial_offset_ms
            )
        )
    except (KeyError, IndexError):
        logging.warning("Could not update mainTemplate in APL document")

    # Unique token per render: reusing one token lets Alexa keep showing an
    # earlier inflated presentation under that token instead of the new values.
    token = "{}-{}".format(DEFAULT_APL_TOKEN, uuid.uuid4().hex)
    _record_rendered_token(device_id, token)
    response_builder.add_directive(
        RenderDocumentDirective(token=token, document=apl_document, datasources={})
    )
    return token


def _get_metadata(device_id=None):
    """Use the same request snapshot as AudioPlayer playback.

    Normalize stream and artwork URLs here too, so APL rendering stays
    consistent even when the snapshot was supplied without going through
    ``data._metadata()`` (upstream PR #98).
    """
    if device_id and not data.has_pinned_stream():
        data.begin_request(device_id)
    metadata = data.enrich_pinned_timing(device_id=device_id)
    for key in ("audioSources", "coverImageSource", "backgroundImageSource"):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            metadata[key] = (
                rewrite_stream_url(value) if key == "audioSources" else quote_url(value)
            )
    return metadata
