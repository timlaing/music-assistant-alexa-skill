# -*- coding: utf-8 -*-

import json
import logging
import os
import sys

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
        return json.load(f)


def _set_autoplay(apl_document, autoplay):
    try:
        video_component = apl_document["layouts"]["AudioPlayer"]["item"][0]["items"][2][
            "items"
        ][1]["items"][0]
        video_component["autoplay"] = autoplay
    except (KeyError, IndexError):
        logging.debug("Could not set video autoplay in APL template")
    try:
        slider_container = apl_document["layouts"]["AudioPlayer"]["item"][0]["items"][
            2
        ]["items"][1]["items"]
        slider_container[1]["items"][0]["item"][1]["autoplay"] = autoplay
        slider_container[1]["items"][0]["item"][2]["autoplay"] = autoplay
        slider_container[3]["items"][1]["autoplay"] = autoplay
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


def _template_values(metadata, start_paused, paused_offset_ms):
    duration = metadata.get("durationMs") or 0
    live_stream = bool(metadata.get("liveStream"))
    stamp = metadata.get("timingStamp") or 0
    queue_item = metadata.get("queueItemId") or ""
    elapsed = metadata.get("elapsedMs") or 0
    if start_paused:
        elapsed = _paused_elapsed(paused_offset_ms, duration, elapsed)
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
        # The sample's age keeps a delayed render in sync with playback;
        # a paused render must not count time spent paused as playback.
        "timingAgeMs": 0 if start_paused else (metadata.get("timingAgeMs") or 0),
        "paused": bool(start_paused),
        "queueItemId": queue_item,
        "incomingElapsedMs": elapsed,
        "incomingTimingStamp": stamp,
        "incomingQueueItemId": queue_item,
        "timingStamp": stamp,
        "liveStream": live_stream,
        # Live/radio has no queue to skip; play/pause stays available.
        "audioControlType": "none" if live_stream else "skip",
        "sliderType": slider_type,
    }


def add_apl(
    response_builder, start_paused=False, paused_offset_ms=None, device_id=None
):
    # type: (ResponseFactory, bool, object, object) -> None
    """Add the RenderDocumentDirective to the response with APL document."""
    metadata = _get_metadata(device_id) if device_id else _get_metadata()
    if not metadata:
        logging.warning("No metadata available for APL rendering")
        return

    apl_document = _load_apl_template()
    _set_autoplay(apl_document, not start_paused)
    try:
        apl_document["mainTemplate"]["items"][0].update(
            _template_values(metadata, start_paused, paused_offset_ms)
        )
    except (KeyError, IndexError):
        logging.warning("Could not update mainTemplate in APL document")

    response_builder.add_directive(
        RenderDocumentDirective(
            token="playbackToken", document=apl_document, datasources={}
        )
    )


def _get_metadata(device_id=None):
    """Use the same request snapshot as AudioPlayer playback.

    Normalize stream and artwork URLs here too, so APL rendering stays
    consistent even when the snapshot was supplied without going through
    ``data._metadata()`` (upstream PR #98).
    """
    if device_id and data._request_info.get() is None:
        data.begin_request(device_id)
    metadata = dict(data.get_info())
    for key in ("audioSources", "coverImageSource", "backgroundImageSource"):
        value = metadata.get(key)
        if isinstance(value, str) and value:
            metadata[key] = (
                rewrite_stream_url(value) if key == "audioSources" else quote_url(value)
            )
    return metadata
