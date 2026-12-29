# -*- coding: utf-8 -*-

import json
import logging
import os
import sys

from ask_sdk_model.interfaces.alexa.presentation.apl import RenderDocumentDirective

from . import data

# Ensure /app/src is on the Python path so shared_store can be imported
_app_src = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _app_src not in sys.path:
    sys.path.insert(0, _app_src)


def _load_apl_template():
    # type: () -> dict
    """Load the APL document template from JSON file."""
    template_path = os.path.join(os.path.dirname(__file__), "apl_document.json")
    with open(template_path, "r") as f:
        return json.load(f)


def add_apl(response_builder, start_paused=False, paused_offset_ms=None):
    # type: (ResponseFactory, bool, object) -> None
    """Add the RenderDocumentDirective to the response with APL document."""
    metadata = _get_metadata()
    if not metadata:
        logging.warning("No metadata available for APL rendering")
        return

    # The MA API already normalizes local artwork and preserves provider hosts.
    cover_image = metadata.get("coverImageSource", "")
    background_image = metadata.get("backgroundImageSource", "")

    # Load the APL document template
    apl_document = _load_apl_template()

    # Set the dynamic autoplay value based on start_paused
    autoplay = not start_paused

    # Update autoplay in Video component and AlexaTransportControls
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

    # Update mainTemplate with metadata values
    try:
        main_template_item = apl_document["mainTemplate"]["items"][0]
        duration = metadata.get("durationMs") or 0
        live_stream = bool(metadata.get("liveStream"))
        elapsed = metadata.get("elapsedMs") or 0
        if (
            start_paused
            and isinstance(paused_offset_ms, (int, float))
            and not isinstance(paused_offset_ms, bool)
        ):
            # A session-new pause has no onPause event in this session, so use
            # the device's last authoritative paused position when available.
            elapsed = (
                min(paused_offset_ms, duration)
                if duration > 0
                else max(0, paused_offset_ms)
            )
        main_template_item.update(
            {
                "audioSources": metadata.get("audioSources", ""),
                "backgroundImageSource": background_image,
                "coverImageSource": cover_image,
                "headerAttributionImage": metadata.get("headerAttributionImage", ""),
                "headerTitle": metadata.get("headerTitle", ""),
                "headerSubtitle": metadata.get("headerSubtitle", ""),
                "primaryText": metadata.get("primaryText", ""),
                "secondaryText": metadata.get("secondaryText", ""),
                # MA's track timing (not the unbounded live stream's event.duration)
                # drives the slider; bounded streams can fall back to event.duration.
                "durationMs": duration,
                "elapsedMs": elapsed,
                # The sample's age keeps a delayed render in sync with playback;
                # a paused render must not count time spent paused as playback.
                "timingAgeMs": 0
                if start_paused
                else (metadata.get("timingAgeMs") or 0),
                "paused": bool(start_paused),
                "queueItemId": metadata.get("queueItemId") or "",
                "incomingElapsedMs": elapsed,
                "incomingTimingStamp": metadata.get("timingStamp") or 0,
                "incomingQueueItemId": metadata.get("queueItemId") or "",
                "timingStamp": metadata.get("timingStamp") or 0,
                "liveStream": live_stream,
                # Live/radio has no queue to skip; play/pause stays available.
                "audioControlType": "none" if live_stream else "skip",
                "sliderType": metadata.get("sliderType")
                or (
                    "determinate"
                    if duration > 0 or not live_stream
                    else "indeterminate"
                ),
            }
        )
    except (KeyError, IndexError):
        logging.warning("Could not update mainTemplate in APL document")

    response_builder.add_directive(
        RenderDocumentDirective(
            token="playbackToken", document=apl_document, datasources={}
        )
    )


def _get_metadata():
    """Use the same request snapshot as AudioPlayer playback."""
    return data.get_info()
