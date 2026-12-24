# -*- coding: utf-8 -*-
import logging
import os
import re
import threading
from urllib.parse import urlsplit, urlunsplit

import requests
from app_settings import get_setting
from urllib.parse import quote
from ask_sdk_model.interfaces.alexa.presentation.apl import (
    ControlMediaCommand,
    ExecuteCommandsDirective,
    MediaCommandType,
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

from . import data
from .apl import add_apl
from ask_sdk_model.interfaces.display import Image as DisplayImage
from ask_sdk_model.interfaces.display import ImageInstance


def apl_enabled():
    return get_setting("ENABLE_APL", "false").lower() in ("true", "1", "yes")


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


_IMAGEPROXY_URL_RE = re.compile(
    r"^https?://[^/]+(/imageproxy/[0-9a-fA-F]{16,128}(?:\?.*)?)$"
)
_HTTPS_SCHEME = "https://"


def _image_proxy_base():
    """Resolve the effective public skill endpoint for the /imageproxy/ route."""
    from public_urls import public_base

    try:
        raw = (
            str(get_setting("SKILL_HOSTNAME", "") or "")
            .strip()
            .strip("\"' ")
            .rstrip("/")
        )
        if not raw:
            return ""
        if "://" in raw:
            if not raw.startswith((_HTTPS_SCHEME, "http://")):
                return ""
            raw = _HTTPS_SCHEME + raw.split("://", 1)[1]
        else:
            raw = _HTTPS_SCHEME + raw
        return public_base(raw)
    except (ValueError, OSError):
        return ""


def _proxy_image_url(url):
    """Return the skill-proxy URL for MA /imageproxy/<hex> artwork, else url."""
    if not url or not isinstance(url, str):
        return url
    proxy_via_skill = os.environ.get("IMAGE_PROXY_VIA_SKILL", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    match = _IMAGEPROXY_URL_RE.match(url) if proxy_via_skill else None
    if not match:
        return url
    skill_base = _image_proxy_base()
    if not skill_base:
        return url
    return quote(f"{skill_base}{match.group(1)}", safe=":/%?=&")


def rewrite_apl_image_url(url):
    """Rewrite MA imageproxy URLs to the skill proxy (when enabled) or MA_HOSTNAME."""
    if not url or not isinstance(url, str):
        return url
    proxied = _proxy_image_url(url)
    if proxied != url:
        return proxied
    try:
        ma_host = get_ma_hostname(raise_on_http_scheme=False)
    except ValueError:
        ma_host = ""
    if ma_host:
        return replace_ip_in_url(url, ma_host)
    return quote(url, safe=":/%?=&")


def proxy_apl_metadata(metadata):
    """Return a copy of playback metadata with skill-proxied MA artwork URLs.

    Provider-hosted artwork is deliberately left untouched so the MA hostname
    rewrite does not hijack URLs that were never served by MA's imageproxy.
    """
    rewritten = dict(metadata or {})
    for key in ("coverImageSource", "backgroundImageSource"):
        if rewritten.get(key):
            rewritten[key] = _proxy_image_url(rewritten[key])
    return rewritten


def replace_ip_in_url(url, hostname):
    from public_urls import rewrite_url

    return rewrite_url(url, hostname)


def audio_data():
    try:
        return data.get_info()
    except Exception:
        return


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
    """HEAD the stream URL, falling back to a streaming GET.

    Return None when the probe is skipped or the configured host redirects.

    Used by play() before sending the Play directive, and by the launch/play
    handler to detect a stale flow URL (issue #40): Music Assistant answers
    404 for it once the queue's flow session has streamed to the end.
    """
    # Stream URLs are pushed by Music Assistant, so only probe the host that
    # was configured for this add-on - never an arbitrary target (SSRF).
    allowed = urlsplit(get_ma_hostname(raise_on_http_scheme=False))
    if not allowed.hostname:
        # Nothing to compare against: skip the probe instead of requesting an
        # untrusted URL.
        logging.info("No MA host configured; skipping stream URL probe")
        return None
    try:
        parsed = urlsplit(url)
    except (TypeError, ValueError):
        return False
    if parsed.scheme not in ("http", "https") or parsed.hostname != allowed.hostname:
        logging.warning("Refusing to probe stream URL outside the configured MA host")
        return False
    # Rebuild the URL on the configured host: only the path and query come
    # from the pushed payload, so the request can never target another host.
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
        return True if status_code < 300 else None
    except requests.RequestException:
        logging.warning("Audio URL probe failed")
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

    url = replace_ip_in_url(url, hostname)

    if skip_url_validation():
        logging.info("Stream URL (validation skipped via SKIP_URL_VALIDATION): %s", url)
        return url, None

    if not validate:
        logging.info("Stream URL (validation skipped by caller): %s", url)
        return url, None

    if validate_stream_url(url) is False:
        response_builder.speak(
            "Sorry, I can't reach the audio file. Please check that your stream URL is internet accessible via HTTPS at the MA_HOSTNAME variable you provided."
        )
        response_builder.set_should_end_session(True)
        return None, response_builder.response

    return url, None


def _get_metadata_info():
    """Return the latest MA push info, falling back to audio_data()."""
    for getter in (data.get_info, audio_data):
        try:
            info = getter()
            if info:
                return info
        except Exception:
            logging.debug("Could not read audio metadata from %s", getter.__name__)
    return None


def _build_cover_art(image_url):
    """Build a DisplayImage from the already-normalized metadata URL, or None.

    pushed_image() has already rewritten MA-hosted artwork to the public HTTPS
    base while leaving provider-hosted artwork on its own host; rewriting it
    again here would point provider artwork at the MA hostname.
    """
    if isinstance(image_url, str) and image_url.startswith("https://"):
        return DisplayImage(sources=[ImageInstance(url=image_url)])
    return None


def _build_audio_metadata():
    """Build an AudioItemMetadata from the latest MA push, or None when empty."""
    info = _get_metadata_info()
    if not info:
        return None

    title = info.get("primaryText") or None
    subtitle = info.get("secondaryText") or None
    art = _build_cover_art(info.get("coverImageSource"))

    if title is None and subtitle is None and art is None:
        return None

    try:
        return AudioItemMetadata(title=title, subtitle=subtitle, art=art)
    except Exception:
        logging.exception("Failed to build audio metadata")
        return None


def play(url, offset, text, response_builder, supports_apl=False, validate=True):
    if supports_apl and apl_enabled():
        add_apl(response_builder)
    else:
        url, error = _validated_stream_url(url, response_builder, validate=validate)
        if error is not None:
            return error

        metadata = _build_audio_metadata()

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
        response_builder.set_should_end_session(True)

    if text:
        response_builder.speak(text)

    try:
        push_alexa_metadata(url)
    except Exception:
        logging.exception("Error while preparing Alexa API push payload")

    return response_builder.response


def stop(text, response_builder):
    response_builder.add_directive(StopDirective())

    if text:
        response_builder.speak(text)

    response_builder.set_should_end_session(True)

    return response_builder.response


def pause(text, response_builder, supports_apl=False, session_new=False):
    if supports_apl and apl_enabled():
        try:
            if session_new:
                try:
                    add_apl(response_builder, start_paused=True)
                except Exception:
                    logging.exception("Failed to re-render APL on session new")
                response_builder.set_should_end_session(False)
            else:
                cmd = ControlMediaCommand(
                    command=MediaCommandType.pause, component_id="videoPlayer"
                )
                response_builder.add_directive(
                    ExecuteCommandsDirective(commands=[cmd], token="playbackToken")
                ).set_should_end_session(False)
        except Exception:
            logging.exception("Failed to add APL pause command; falling back to Stop")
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


def update_apl_metadata(response_builder):
    """Update the APL document with the latest metadata without interrupting playback.

    This function sends ExecuteCommands directives to update only the text and image
    components, avoiding a full document re-render that would restart audio playback.
    This is called in response to UserEvent requests from the APL document.
    """
    if not apl_enabled():
        return
    try:
        info = proxy_apl_metadata(data.get_info())
        cover_image = info.get("coverImageSource", "")
        background_image = info.get("backgroundImageSource", "")

        # Build SetValue commands to update individual components
        commands = []

        # Update primary text (song title)
        if info.get("primaryText"):
            commands.append(
                {
                    "type": "SetValue",
                    "componentId": "Audio_PrimaryText",
                    "property": "text",
                    "value": info["primaryText"],
                }
            )

        # Update secondary text (artist/album)
        if info.get("secondaryText"):
            commands.append(
                {
                    "type": "SetValue",
                    "componentId": "Audio_SecondaryText",
                    "property": "text",
                    "value": info["secondaryText"],
                }
            )

        # Update cover image and bound data so conditional rendering refreshes.
        if cover_image:
            commands.append(
                {
                    "type": "SetValue",
                    "componentId": "AudioPlayerRoot",
                    "property": "coverImageSource",
                    "value": cover_image,
                }
            )
            commands.append(
                {
                    "type": "SetValue",
                    "componentId": "Audio_CoverArt",
                    "property": "imageSource",
                    "value": cover_image,
                }
            )

        # Update background image and bound data so layouts recompute.
        if background_image:
            commands.append(
                {
                    "type": "SetValue",
                    "componentId": "AudioPlayerRoot",
                    "property": "backgroundImageSource",
                    "value": background_image,
                }
            )
            commands.append(
                {
                    "type": "SetValue",
                    "componentId": "AlexaBackground",
                    "property": "backgroundImageSource",
                    "value": background_image,
                }
            )

        # Send ExecuteCommands directive if we have any commands
        if commands:
            response_builder.add_directive(
                ExecuteCommandsDirective(commands=commands, token="playbackToken")
            )
        else:
            logging.warning("No SetValue commands generated - no metadata to update")

    except Exception:
        logging.exception("Error while updating APL metadata")


def schedule_apl_refresh(response_builder, delay_ms=1000):
    """Schedule the next APL metadata refresh via a UserEvent.

    This keeps refreshes alive even if the onMount loop does not repeat.
    """
    if not apl_enabled():
        return
    try:
        commands = [
            {"type": "Idle", "delay": int(delay_ms)},
            {"type": "SendEvent", "arguments": ["MetadataRefresh", "${refreshTick}"]},
        ]

        response_builder.add_directive(
            ExecuteCommandsDirective(commands=commands, token="playbackToken")
        )
    except Exception:
        logging.exception("Error while scheduling APL refresh")
