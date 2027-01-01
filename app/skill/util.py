# -*- coding: utf-8 -*-
import logging
import math
import threading
from urllib.parse import unquote, urlsplit, urlunsplit

import requests
from app_settings import get_setting
from ask_sdk_model.interfaces.alexa.presentation.apl import (
    ExecuteCommandsDirective,
    RenderDocumentDirective,
)
from ask_sdk_model.interfaces.audioplayer import (
    AudioItem,
    AudioItemMetadata,
    ClearBehavior,
    ClearQueueDirective,
    PlayBehavior,
    PlayDirective,
    StopDirective,
    Stream,
)
from ask_sdk_model.interfaces.display import Image, ImageInstance

from public_urls import quote_url, rewrite_stream_url

from . import data
from .apl import (
    DEFAULT_APL_TOKEN,
    add_apl,
    displayed_token,
    last_rendered_token,
    video_playback_enabled,
)


def apl_enabled():
    return get_setting("ENABLE_APL", "true").lower() in ("true", "1", "yes")


# APL expressions for ExecuteCommands directives. Command `when` clauses are
# evaluated during inflation in the document context (without `event.target`),
# so conditional logic belongs in `value`, where `event.target.bind` resolves
# the target component's local bindings.
_APL_ROOT = "AudioPlayerRoot"
_APL_FRESH_STAMP = "event.target.bind.timingStamp != event.target.bind.lastTimingStamp"
_APL_TRANSPORT_BUTTONS = (
    "playPauseToggleButtonId",
    "livePlayPauseToggleButtonId",
    "indeterminatePlayPauseToggleButtonId",
)


def _apl_set(prop, value, when=None, component_id=_APL_ROOT):
    command = {
        "type": "SetValue",
        "componentId": component_id,
        "property": prop,
        "value": value,
    }
    if when:
        command["when"] = when
    return command


def _apl_paused_commands(paused):
    """Freeze or resume the local progress clock without `when` guards."""
    if paused:
        return [
            _apl_set(
                "pausedAt",
                "${event.target.bind.paused ? event.target.bind.pausedAt : utcTime}",
            ),
            _apl_set("paused", True),
        ]
    # Shifting anchorTime forward by the pause duration discards time spent
    # paused while keeping the frozen progress position, without reading
    # progressMs (which is only available in component scope).
    return [
        _apl_set(
            "anchorTime",
            "${event.target.bind.paused ? event.target.bind.anchorTime "
            "+ (utcTime - event.target.bind.pausedAt) : event.target.bind.anchorTime}",
        ),
        _apl_set("paused", False),
    ]


# Last known playback-stopped position per device, so Resume can continue
# from where it left off instead of always restarting at 0. MA's players/cmd/play
# (used for AMAZON.ResumeIntent) doesn't push a fresh stream URL, so on resume
# we're replaying the same stream - the offset only makes sense for that same URL.
_last_stopped = {}
_last_stopped_lock = threading.Lock()


def record_stopped_position(device_id, url, offset_ms):
    if not device_id or not url:
        return
    with _last_stopped_lock:
        _last_stopped[device_id] = {"url": url, "offset": offset_ms or 0}


def get_resume_offset(device_id, url):
    """Return the offset (ms) to resume at for this device+url, or 0 if unknown/stale."""
    if not device_id:
        return 0
    with _last_stopped_lock:
        entry = _last_stopped.get(device_id)
    if entry and entry.get("url") == url:
        return entry.get("offset", 0)
    return 0


def get_ma_hostname(raise_on_http_scheme=True):
    from public_urls import public_base

    try:
        return public_base(get_setting("MA_HOSTNAME", ""))
    except ValueError:
        if raise_on_http_scheme:
            raise
        return ""


def replace_ip_in_url(url, hostname):
    from public_urls import rewrite_url

    return rewrite_url(url, hostname)


def audio_data(request=None, device_id=None, prefer_latest=False):
    del request  # upstream PR #98 signature; device routing uses device_id.
    try:
        if device_id is not None or prefer_latest:
            result = data.get_latest(
                device_id=device_id, prefer_latest=prefer_latest, enrich_timing=False
            )
            if isinstance(result, dict) and isinstance(result.get("info"), dict):
                return result["info"]
        # No device context: read the request's pinned snapshot without
        # replacing it with the globally latest push (issue #189 review).
        return data.get_info()
    except Exception:
        return


def _normalize_artwork_url(url):
    """Publish MA-served artwork on ``MA_HOSTNAME``, preserving provider URLs.

    Metadata refreshes only see the already-published stream URL, so set
    ``MA_API_URL`` or ``MA_ARTWORK_ORIGIN`` to identify a LAN artwork origin
    when MA's internal host differs from ``MA_HOSTNAME``.
    """
    if not url:
        return ""
    try:
        hostname = get_ma_hostname(raise_on_http_scheme=False)
        if not hostname:
            return quote_url(url)
        from public_urls import normalize_artwork_url

        return quote_url(
            normalize_artwork_url(
                url,
                hostname,
                ma_api_url=get_setting("MA_API_URL", ""),
                ma_artwork_origin=get_setting("MA_ARTWORK_ORIGIN", ""),
                stream_url=data.get_info().get("audioSources", ""),
            )
        )
    except Exception:
        pass
    return quote_url(url)


def _now_playing_metadata():
    """Build an ``AudioItemMetadata`` from the current playback snapshot.

    Returns ``None`` when no usable title/artist/artwork is available, so
    callers can degrade cleanly to a plain ``AudioPlayer.Play`` directive.
    """
    try:
        info = data.get_info()
    except Exception:
        return None
    if not info:
        return None

    title = (info.get("primaryText") or "").strip() or None
    subtitle = (info.get("secondaryText") or "").strip() or None
    artwork_url = _normalize_artwork_url(info.get("coverImageSource") or "")

    if not (title or subtitle or artwork_url):
        return None

    art = None
    if artwork_url:
        try:
            art = Image(sources=[ImageInstance(url=artwork_url)])
        except Exception:
            art = None

    try:
        return AudioItemMetadata(title=title, subtitle=subtitle, art=art)
    except Exception:
        return None


# Backwards/alternative names kept for compatibility with callers and tests.
audio_item_metadata = _now_playing_metadata
build_audio_item_metadata = _now_playing_metadata
build_audio_metadata = _now_playing_metadata


def push_alexa_metadata(url):
    payload = {
        "streamUrl": url,
        "title": data.get_info().get("primaryText"),
        "secondary": data.get_info().get("secondaryText"),
        "imageUrl": data.get_info().get("coverImageSource"),
    }

    import shared_store

    shared_store.set_alexa(payload)


def validate_stream_url(url):
    """HEAD the stream URL on the configured MA host; True when HTTP < 400.

    Stream URLs are pushed by Music Assistant, so only probe the host that
    was configured for this add-on - never an arbitrary target (SSRF).
    Used by play() before sending the Play directive, and by the launch/play
    handler to detect a stale flow URL (issue #40): Music Assistant answers
    404 for it once the queue's flow session has streamed to the end.
    """
    base = get_setting("MA_HOSTNAME", "").strip()
    if not base.startswith(("http://", "https://")):
        logging.info("No valid MA host configured; skipping stream URL probe")
        return None
    allowed = urlsplit(base)
    if not allowed.hostname:
        logging.warning("Invalid MA host configured; skipping stream URL probe")
        return None
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False
    if parsed.scheme not in ("http", "https") or parsed.hostname != allowed.hostname:
        logging.warning("Refusing to probe stream URL outside the configured MA host")
        return False
    # Rebuild the URL on the configured host: only path and query come from
    # the pushed payload, so the request can never target another host.
    probe_url = urlunsplit(
        (allowed.scheme, allowed.netloc, parsed.path, parsed.query, "")
    )
    try:
        head_resp = requests.head(probe_url, allow_redirects=False, timeout=5)
        resp = head_resp
        if head_resp.status_code >= 400:
            head_resp.close()
            resp = requests.get(
                probe_url, stream=True, allow_redirects=False, timeout=5
            )

        status_code = resp.status_code
        resp.close()
        if status_code >= 400:
            logging.error("Audio URL returned HTTP %s", status_code)
            return False
        return True
    except requests.RequestException:
        logging.exception("Stream URL probe failed")
        return False


def skip_url_validation():
    """True when SKIP_URL_VALIDATION turns off stream URL reachability checks."""
    return get_setting("SKIP_URL_VALIDATION", "false").lower() in (
        "true",
        "1",
        "yes",
    )


def _validated_stream_url(url, response_builder, validate=True):
    """Return (url, None) to keep playing, or (None, response) after speaking an error.

    With validate=False the caller has already checked reachability (the
    launch/play handler's stale-URL detection), so only hostname handling
    runs here - no second HEAD request.
    """
    try:
        hostname = get_ma_hostname(raise_on_http_scheme=True)
    except ValueError:
        response_builder.speak(
            "The domain uses an unsupported scheme (http). Please check your environment variable MA_HOSTNAME."
        ).set_should_end_session(True)
        return None, response_builder.response

    if not hostname:
        response_builder.speak(
            "You did not specify a valid hostname. Please check your environment variable MA_HOSTNAME."
        ).set_should_end_session(True)
        return None, response_builder.response

    url = rewrite_stream_url(replace_ip_in_url(url, hostname))

    if skip_url_validation():
        logging.info("Stream URL (validation skipped via SKIP_URL_VALIDATION): %s", url)
        return url, None

    if not validate:
        logging.info("Stream URL (validation skipped by caller): %s", url)
        return url, None

    if not validate_stream_url(url):
        response_builder.speak(
            "Sorry, I can't reach the audio file. Please check that your stream URL is internet accessible via HTTPS at the MA_HOSTNAME variable you provided."
        )
        response_builder.set_should_end_session(True)
        return None, response_builder.response

    return url, None


def _add_play_directive(response_builder, url, offset):
    """Emit AudioPlayer.Play with the current now-playing metadata."""
    metadata = _now_playing_metadata()
    response_builder.add_directive(
        PlayDirective(
            play_behavior=PlayBehavior.REPLACE_ALL,
            audio_item=AudioItem(
                stream=Stream(
                    token=url,
                    url=url,
                    offset_in_milliseconds=offset,
                    expected_previous_token=None,
                ),
                metadata=metadata,
            ),
        )
    )


def resolve_apl_token(
    response_builder=None,
    token=None,
    handler_input=None,
    device_id=None,
):
    """Resolve the APL token ExecuteCommands must target.

    A RenderDocument already queued in this response wins (Alexa displays it
    first, then runs the commands). Otherwise target the document currently
    on the device, falling back to our last render for this device.
    """
    if token:
        return token
    directives = (
        (response_builder.response.directives or [])
        if response_builder is not None and response_builder.response is not None
        else []
    )
    for directive in directives:
        if isinstance(directive, RenderDocumentDirective) and directive.token:
            return directive.token
    if handler_input is not None:
        screen_token = displayed_token(handler_input)
        if screen_token:
            return screen_token
    return last_rendered_token(device_id) or DEFAULT_APL_TOKEN


def add_apl_commands(
    response_builder,
    commands,
    token=None,
    handler_input=None,
    device_id=None,
):
    """Append commands to the pending ExecuteCommands directive, or create one."""
    if not commands or not apl_enabled():
        return
    token = resolve_apl_token(response_builder, token, handler_input, device_id)
    directives = response_builder.response.directives or []
    for directive in reversed(directives):
        if isinstance(directive, ExecuteCommandsDirective) and directive.token == token:
            directive.commands.extend(commands)
            return
    response_builder.add_directive(
        ExecuteCommandsDirective(commands=list(commands), token=token)
    )


def apl_set_paused(
    response_builder,
    paused,
    token=None,
    handler_input=None,
    device_id=None,
):
    """Freeze or resume the screen's progress clock and transport icon."""
    if not apl_enabled():
        return
    paused = bool(paused)
    commands = _apl_paused_commands(paused)
    if video_playback_enabled():
        commands.append(
            {
                "type": "ControlMedia",
                "componentId": "videoPlayer",
                "command": "pause" if paused else "play",
            }
        )
    commands.extend(
        _apl_set("checked", not paused, component_id=button_id)
        for button_id in _APL_TRANSPORT_BUTTONS
    )
    add_apl_commands(
        response_builder,
        commands,
        token=token,
        handler_input=handler_input,
        device_id=device_id,
    )


def play(
    url,
    offset,
    text,
    response_builder,
    supports_apl=False,
    validate=True,
    device_id=None,
):
    # Use the same FLAC->MP3 normalization as metadata so AudioPlayer's
    # url/token matches APL's audioSources and resume offsets.
    url = data.stream_url_for_echo(url)
    url, error = _validated_stream_url(url, response_builder, validate=validate)
    if error is not None:
        return error
    if supports_apl and apl_enabled():
        add_apl(response_builder, device_id=device_id, initial_offset_ms=offset)
    if not video_playback_enabled():
        _add_play_directive(response_builder, url, offset)
    if any(
        isinstance(d, RenderDocumentDirective)
        for d in (response_builder.response.directives or [])
    ):
        # Leave shouldEndSession unset so the APL document's SendEvent
        # MetadataRefresh UserEvents keep the session (and screen) alive
        # without opening the microphone (#101, #203). shouldEndSession
        # true would end the session and drop those UserEvents.
        response_builder.set_should_end_session(None)
    else:
        if video_playback_enabled():
            _add_play_directive(response_builder, url, offset)
        response_builder.set_should_end_session(True)

    if text:
        response_builder.speak(text)

    try:
        push_alexa_metadata(url)
    except Exception:
        logging.exception("Error while preparing Alexa API push payload")

    return response_builder.response


def play_later(url, response_builder, expected_previous_token=None):
    """Enqueue the next stream without interrupting the one now playing.

    Mirrors the upstream helper; attaches AudioItemMetadata like ``play()``.
    """
    try:
        hostname = get_ma_hostname(raise_on_http_scheme=True)
    except ValueError:
        logging.error(
            "MA_HOSTNAME uses an unsupported scheme (http); cannot enqueue next stream."
        )
        return response_builder.response

    if not hostname:
        logging.error("MA_HOSTNAME is not set; cannot enqueue next stream.")
        return response_builder.response

    url = rewrite_stream_url(replace_ip_in_url(url, hostname))

    if not expected_previous_token:
        logging.warning(
            "No current playback token available; skipping enqueue of next stream."
        )
        return response_builder.response

    if url == expected_previous_token:
        logging.info("Next stream URL matches the current one; nothing to enqueue.")
        return response_builder.response

    metadata = _now_playing_metadata()
    response_builder.add_directive(
        PlayDirective(
            play_behavior=PlayBehavior.ENQUEUE,
            audio_item=AudioItem(
                stream=Stream(
                    token=url,
                    url=url,
                    offset_in_milliseconds=0,
                    expected_previous_token=expected_previous_token,
                ),
                metadata=metadata,
            ),
        )
    )

    try:
        push_alexa_metadata(url)
    except Exception:
        logging.exception("Error while preparing Alexa API push payload")

    return response_builder.response


def stop(text, response_builder, device_id=None, handler_input=None):
    if (
        video_playback_enabled()
        and apl_enabled()
        and (
            not handler_input
            or handler_input.attributes_manager.request_attributes.get(
                "supports_apl", False
            )
        )
    ):
        add_apl_commands(
            response_builder,
            [
                {
                    "type": "ControlMedia",
                    "componentId": "videoPlayer",
                    "command": "pause",
                }
            ],
            token=displayed_token(handler_input) if handler_input else None,
            device_id=device_id,
        )
        response_builder.set_should_end_session(None)
    else:
        response_builder.add_directive(StopDirective())
        if not video_playback_enabled():
            apl_set_paused(response_builder, True, device_id=device_id)

    if text:
        response_builder.speak(text)

    response_builder.set_should_end_session(True)

    return response_builder.response


def _playback_identity(url):
    """Normalized stream path plus query, so changed tokens mean a new playback."""
    import shared_store

    return (shared_store.stream_key(url), unquote(urlsplit(url or "").query))


def _paused_offset_ms(player_id):
    """Return the track-relative paused position for the current stream."""
    import shared_store

    report = shared_store.get_report(player_id) if player_id else None
    if not report or report.get("activity") != "PAUSED":
        return None
    info = data.get_info()
    track_offset = report.get("trackOffsetMs")
    has_track_offset = (
        bool(info.get("queueItemId"))
        and isinstance(track_offset, (int, float))
        and not isinstance(track_offset, bool)
        and report.get("queueItemId") == info.get("queueItemId")
    )
    offset = track_offset if has_track_offset else report.get("offsetMs")
    if isinstance(offset, bool) or not isinstance(offset, (int, float)):
        return None
    if not math.isfinite(offset) or offset < 0:
        return None
    current = info.get("audioSources") or ""
    if not current or _playback_identity(current) != _playback_identity(
        report.get("streamUrl")
    ):
        return None
    # Raw stream offsets are only track-relative when the stream is not a
    # continuing /flow/ whose ExoPlayer position accumulates across tracks.
    if not has_track_offset and "/flow/" in urlsplit(current).path.lower():
        return None
    return int(offset)


def _pause_apl(response_builder, session_new, player_id, device_id):
    """Render or update the APL screen for a pause; returns None on success."""
    if session_new:
        try:
            add_apl(
                response_builder,
                start_paused=True,
                paused_offset_ms=_paused_offset_ms(player_id),
                device_id=device_id,
            )
        except Exception:
            logging.exception("Failed to re-render APL on session new")
            return response_builder.set_should_end_session(False).response
    if not video_playback_enabled():
        response_builder.add_directive(StopDirective())
        apl_set_paused(response_builder, True, device_id=device_id)
        response_builder.set_should_end_session(False)
    elif session_new:
        response_builder.set_should_end_session(None)
    else:
        apl_set_paused(response_builder, True, device_id=device_id)
        response_builder.set_should_end_session(None)
    return None


def pause(
    text,
    response_builder,
    supports_apl=False,
    session_new=False,
    player_id=None,
    device_id=None,
):
    if supports_apl and apl_enabled():
        try:
            result = _pause_apl(response_builder, session_new, player_id, device_id)
            if result is not None:
                return result
        except Exception:
            logging.exception(
                "Failed to pause AudioPlayer / update APL; falling back to Stop"
            )
            if not any(
                isinstance(d, StopDirective)
                for d in response_builder.response.directives
            ):
                response_builder.add_directive(StopDirective())
            response_builder.set_should_end_session(True)
    else:
        response_builder.add_directive(StopDirective())
        response_builder.set_should_end_session(True)

    if text:
        response_builder.speak(text)

    return response_builder.response


def clear(response_builder):
    response_builder.add_directive(
        ClearQueueDirective(clear_behavior=ClearBehavior.CLEAR_ENQUEUED)
    )
    return response_builder.response


_ECHO_ACTIVITIES = ("PLAYING", "PAUSED", "STOPPED", "FINISHED")
_PAUSED_ACTIVITIES = ("PAUSED", "STOPPED", "FINISHED")


def _current_echo_report(player_id):
    """Return the Echo's current AudioPlayer report, or None."""
    if not player_id:
        return None
    from skill import echo_position

    report = echo_position.report(player_id)
    if report.get("current") and report.get("activity") in _ECHO_ACTIVITIES:
        return report
    return None


def _echo_fallback_timing(report, paused):
    """Return (elapsedMs, ageMs) from the Echo report, or (None, None)."""
    offset = report.get("offsetMs")
    if (
        isinstance(offset, (int, float))
        and not isinstance(offset, bool)
        and offset >= 0
    ):
        age = 0 if paused else int((report.get("ageSeconds") or 0) * 1000)
        return int(offset), age
    return None, None


def _apl_echo_timing(info, player_id, duration, live_stream):
    """Return (paused, elapsedMs, timingAgeMs) from MA timing and Echo state."""
    elapsed = info.get("elapsedMs") or 0
    timing_age = info.get("timingAgeMs") or 0
    report = _current_echo_report(player_id)
    if report is None:
        return None, elapsed, timing_age
    paused = report["activity"] in _PAUSED_ACTIVITIES
    if not info.get("hasElapsedSample") and not (duration > 0 and live_stream):
        echo_elapsed, echo_age = _echo_fallback_timing(report, paused)
        if echo_elapsed is not None:
            elapsed, timing_age = echo_elapsed, echo_age
    return paused, elapsed, timing_age


def _apl_timing_commands(info, player_id=None):
    """Commands that drive the APL slider from MA timing and /alexa/playback-state.

    Only a changed timingStamp re-anchors the local progress clock, so unchanged
    refreshes leave progress alone. Echo AudioPlayer state supplies the paused
    flag and a fallback position when MA has not pushed an elapsed sample.
    """
    if "durationMs" not in info and "elapsedMs" not in info:
        return []
    duration = info.get("durationMs") or 0
    live_stream = bool(info.get("liveStream"))
    paused, elapsed, timing_age = _apl_echo_timing(
        info, player_id, duration, live_stream
    )
    commands = [
        _apl_set("durationMs", duration),
        _apl_set("incomingElapsedMs", elapsed),
        _apl_set("timingAgeMs", timing_age),
        _apl_set("incomingTimingStamp", info.get("timingStamp") or 0),
        _apl_set("incomingQueueItemId", info.get("queueItemId") or ""),
        _apl_set("liveStream", live_stream),
        _apl_set(
            "audioControlType",
            "none" if live_stream else info.get("audioControlType") or "skip",
        ),
        _apl_set("sliderType", data._slider_type(live_stream, duration)),
    ]
    if paused is not None:
        commands.extend(_apl_paused_commands(paused))
    # APL evaluates command `when` during inflation in the document context,
    # before `event.target` exists. Conditional re-anchoring therefore lives in
    # `value` expressions, which are evaluated against the target component.
    commands.extend(
        [
            _apl_set("elapsedMs", "${event.target.bind.incomingElapsedMs}"),
            _apl_set("timingStamp", "${event.target.bind.incomingTimingStamp}"),
            _apl_set("acceptedQueueItemId", "${event.target.bind.incomingQueueItemId}"),
            _apl_set(
                "progressAnchor",
                "${"
                + _APL_FRESH_STAMP
                + " ? event.target.bind.timingAnchor : event.target.bind.progressAnchor}",
            ),
            _apl_set(
                "anchorTime",
                "${" + _APL_FRESH_STAMP + " ? utcTime : event.target.bind.anchorTime}",
            ),
            _apl_set(
                "pausedAt",
                "${event.target.bind.paused && "
                + _APL_FRESH_STAMP
                + " ? utcTime : event.target.bind.pausedAt}",
            ),
            _apl_set("lastTimingStamp", "${event.target.bind.timingStamp}"),
        ]
    )
    return commands


def update_apl_metadata(
    response_builder,
    metadata_info=None,
    player_id=None,
    token=None,
    handler_input=None,
    device_id=None,
):
    """Update the APL document with the latest metadata without interrupting playback.

    This function sends ExecuteCommands directives to update only the text, image and
    timing components, avoiding a full document re-render that would restart audio playback.
    This is called in response to UserEvent requests from the APL document.
    """
    if not apl_enabled():
        return
    try:
        info = metadata_info if isinstance(metadata_info, dict) else data.get_info()
        if not info:
            return

        cover_image = _normalize_artwork_url(info.get("coverImageSource") or "")
        background_image = _normalize_artwork_url(
            info.get("backgroundImageSource") or ""
        )

        # Build SetValue commands to update individual components
        commands = []

        # Always set both text fields so an item missing a title or artist
        # clears the previous item's text (issue #171 review feedback).
        commands.append(
            {
                "type": "SetValue",
                "componentId": "Audio_PrimaryText",
                "property": "text",
                "value": info.get("primaryText") or "",
            }
        )
        commands.append(
            {
                "type": "SetValue",
                "componentId": "Audio_SecondaryText",
                "property": "text",
                "value": info.get("secondaryText") or "",
            }
        )

        # Always set cover and background values (using "" when no artwork is
        # available) so switching to an item without artwork clears stale images
        # left on screen by the previous item (issue #171). Both are root bind
        # variables referenced by AlexaImage/AlexaBackground; setting layout
        # parameter properties (e.g. imageSource) via SetValue is a no-op.
        commands.extend(
            [
                _apl_set("coverImageSource", cover_image),
                _apl_set("backgroundImageSource", background_image),
            ]
        )

        commands.extend(_apl_timing_commands(info, player_id))

        # Send ExecuteCommands directive if we have any commands
        if commands:
            add_apl_commands(
                response_builder,
                commands,
                token=token,
                handler_input=handler_input,
                device_id=device_id,
            )
        else:
            logging.warning("No SetValue commands generated - no metadata to update")

    except Exception:
        logging.exception("Error while updating APL metadata")


def schedule_apl_refresh(
    response_builder,
    delay_ms=1000,
    token=None,
    handler_input=None,
    device_id=None,
):
    """Schedule the next APL metadata refresh via a UserEvent.

    This keeps refreshes alive even if the onMount loop does not repeat.
    """
    if not apl_enabled():
        return
    try:
        commands = [
            {"type": "Idle", "delay": int(delay_ms)},
            {
                "type": "SendEvent",
                "arguments": ["MetadataRefresh", "${refreshTick}"],
                "components": ["maReport"],
            },
        ]

        add_apl_commands(
            response_builder,
            commands,
            token=token,
            handler_input=handler_input,
            device_id=device_id,
        )
    except Exception:
        logging.exception("Error while scheduling APL refresh")
