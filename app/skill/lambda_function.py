# -*- coding: utf-8 -*-

import gettext
import logging
import math
import os
import re
import time
from urllib.parse import urlsplit

import shared_store
from ask_sdk.standard import StandardSkillBuilder
from ask_sdk_core.dispatch_components import (
    AbstractExceptionHandler,
    AbstractRequestHandler,
    AbstractRequestInterceptor,
    AbstractResponseInterceptor,
)
from ask_sdk_core.utils import is_intent_name, is_request_type

from . import (
    apl,
    data,
    device_mapping,
    echo_position,
    ma_control,
    playback_requests,
    util,
    voice_music,
)

sb = StandardSkillBuilder()
logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Repeated log-record component label, kept as a constant.
COMPONENT_UI_WEB = "UI/Web"
_APL_USER_EVENT = "Alexa.Presentation.APL.UserEvent"


def _sanitize_log_value(value, limit=128):
    """Strip control characters (incl. CR/LF) from user-derived log values.

    Keeps request-supplied strings (device ids, command names) from forging
    or breaking log lines (log injection).
    """
    return re.sub(r"[\x00-\x1f\x7f]+", "", str(value))[:limit]


class _ComponentFilter(logging.Filter):
    """Inject a `component` attribute based on logger name.

    This makes it easy to tell whether a message came from the
    API, the Alexa Skill code (Skill), or the UI/Web app.
    """

    def filter(self, record):
        name = record.name or ""
        path = getattr(record, "pathname", "") or ""
        norm_path = path.replace(os.sep, "/") if path else ""
        if name.startswith(("music_assistant_api", "ma_routes")):
            record.component = "API"
        elif name == "lambda_function" or name.startswith(("alexa", "ask_sdk")):
            record.component = "Skill"
        elif norm_path:
            if "/app/skill/" in norm_path:
                record.component = "Skill"
            elif (
                "/app/music_assistant_api/" in norm_path
                or "/app/alexa_api/" in norm_path
            ):
                record.component = "API"
            elif "/app/endpoints/" in norm_path or norm_path.endswith("/app.py"):
                record.component = COMPONENT_UI_WEB
            else:
                record.component = COMPONENT_UI_WEB
        else:
            record.component = COMPONENT_UI_WEB
        return True


_filter = _ComponentFilter()
root_logger = logging.getLogger()
root_logger.addFilter(_filter)

# Ensure every LogRecord has a `component` attribute so formatters
# that reference %(component)s don't fail for third-party loggers
# (e.g. werkzeug) which may emit records before filters run.
_orig_log_record_factory = logging.getLogRecordFactory()


def _component_for(name, norm_path):
    """Derive a LogRecord's `component` label from logger name and path."""
    if name.startswith(("music_assistant_api", "ma_routes")):
        return "API"
    if name == "lambda_function" or name.startswith(("alexa", "ask_sdk")):
        return "Skill"
    if not norm_path:
        return COMPONENT_UI_WEB
    if "/app/skill/" in norm_path:
        return "Skill"
    if "/app/music_assistant_api/" in norm_path or "/app/alexa_api/" in norm_path:
        return "API"
    return COMPONENT_UI_WEB


def _log_record_factory(*args, **kwargs):
    record = _orig_log_record_factory(*args, **kwargs)
    if not hasattr(record, "component"):
        name = getattr(record, "name", "") or ""
        path = getattr(record, "pathname", "") or ""
        norm_path = path.replace(os.sep, "/") if path else ""
        record.component = _component_for(name, norm_path)
    return record


logging.setLogRecordFactory(_log_record_factory)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(component)s] %(name)s %(message)s",
    datefmt="%H:%M:%S %Y-%m-%d %z",
)


def _supports_apl(handler_input):
    return handler_input.attributes_manager.request_attributes.get(
        "supports_apl", False
    )


def _get_stream_url(request, device_id=None, prefer_latest=False):
    """Return (url, audio_data) where url is resolved from util.audio_data.

    Handles multiple shapes returned by util.audio_data and never raises.
    """
    del request  # retained for callers; device context is passed via device_id.
    try:
        audio = util.audio_data(device_id=device_id, prefer_latest=prefer_latest)
    except Exception:
        audio = None

    url = None
    if isinstance(audio, dict):
        url = (
            audio.get("url")
            or audio.get("audioSources")
            or audio.get("audio_sources")
            or audio.get("stream")
            or ""
        )
    elif isinstance(audio, str):
        url = audio

    if url == "":
        url = None
    return url, audio


def _play_succeeded(response):
    """True when util.play added a Play or APL RenderDocument directive."""
    return any(
        getattr(directive, "object_type", None)
        in ("AudioPlayer.Play", "Alexa.Presentation.APL.RenderDocument")
        for directive in (getattr(response, "directives", None) or [])
    )


# ######################### INTENT HANDLERS #########################
# This section contains handlers for the built-in intents and generic
# request handlers like launch, session end, skill events etc.


class CheckAudioInterfaceHandler(AbstractRequestHandler):
    """Check if device supports audio play.

    This can be used as the first handler to be checked, before invoking
    other handlers, thus making the skill respond to unsupported devices
    without doing much processing.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        if (
            handler_input.request_envelope.context
            and handler_input.request_envelope.context.system
            and handler_input.request_envelope.context.system.device
            and handler_input.request_envelope.context.system.device.supported_interfaces
        ):
            # Since skill events won't have device information
            return (
                handler_input.request_envelope.context.system.device.supported_interfaces.audio_player
                is None
            )
        else:
            return False

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In CheckAudioInterfaceHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]
        handler_input.response_builder.speak(
            _(data.DEVICE_NOT_SUPPORTED)
        ).set_should_end_session(True)
        return handler_input.response_builder.response


class SkillEventHandler(AbstractRequestHandler):
    """Close session for skill events or when session ends.

    Handler to handle session end or skill events (SkillEnabled,
    SkillDisabled etc.)
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return handler_input.request_envelope.request.object_type.startswith(
            "AlexaSkillEvent"
        ) or is_request_type("SessionEndedRequest")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In SkillEventHandler")
        return handler_input.response_builder.response


class LaunchRequestOrPlayAudioHandler(AbstractRequestHandler):
    """Launch radio for skill launch or PlayAudio intent."""

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("LaunchRequest")(handler_input) or is_intent_name(
            "PlayAudio"
        )(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In LaunchRequestOrPlayAudioHandler")

        _ = handler_input.attributes_manager.request_attributes["_"]
        request = handler_input.request_envelope.request
        device_id = _device_id_from(handler_input)
        url, _audio = _get_stream_url(request, device_id=device_id, prefer_latest=True)
        logger.info("URL from util.audio_data: %s", url)

        if not url:
            logger.warning("No streamUrl available for Launch/Play request")
            handler_input.response_builder.speak(
                "Sorry, I could not retrieve the latest music stream from the API. Please check your setup."
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        logger.info("Playing URL: %s", url)

        # Optimistically validate the stored flow URL before handing it to
        # Alexa (issue #40): Music Assistant answers 404 for it once the
        # queue's flow session has streamed to the end, and playback of a
        # stale URL fails with no way to recover.
        validate = True
        if not util.skip_url_validation():
            if util.validate_stream_url(url):
                # Already proven reachable - don't HEAD it again in play().
                validate = False
            else:
                logger.info(
                    "Stored stream URL failed validation; refreshing via MA resume"
                )
                device_id = _device_id_from(handler_input)
                player_id = device_mapping.get_player_for_device(device_id)
                if not player_id:
                    logger.warning(
                        "No MA player mapped for device_id=%s; cannot refresh stale URL",
                        _sanitize_log_value(device_id),
                    )
                    handler_input.response_builder.speak(
                        _(data.DEVICE_NOT_MAPPED_MSG)
                    ).set_should_end_session(True)
                    return handler_input.response_builder.response

                refreshed = _refresh_stream_url(device_id, player_id)
                if refreshed:
                    url = refreshed
                    validate = False
                # On refresh failure fall through with the stored URL and
                # validate=True: play()'s validation speaks the usual
                # reachability error instead of silently serving a 404 URL.

        response = util.play(
            url=url,
            offset=0,
            text=data.WELCOME_MSG,
            response_builder=handler_input.response_builder,
            supports_apl=_supports_apl(handler_input),
            validate=validate,
            device_id=device_id,
        )
        if _play_succeeded(response):
            shared_store.bind_device_player(device_id, data.get_player_key())
        return response


class HelpIntentHandler(AbstractRequestHandler):
    """Handler for providing help information to user."""

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.HelpIntent")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In HelpIntentHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]
        handler_input.response_builder.speak(
            _(data.HELP_MSG).format(util.audio_data())
        ).set_should_end_session(False)
        return handler_input.response_builder.response


class UnhandledIntentHandler(AbstractRequestHandler):
    """Handler for fallback intent, for unmatched utterances.

    2018-July-12: AMAZON.FallbackIntent is currently available in all
    English locales. This handler will not be triggered except in that
    locale, so it can be safely deployed for any locale. More info
    on the fallback intent can be found here:
    https://developer.amazon.com/docs/custom-skills/standard-built-in-intents.html#fallback
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.FallbackIntent")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In UnhandledIntentHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]
        handler_input.response_builder.speak(
            _(data.UNHANDLED_MSG)
        ).set_should_end_session(True)
        return handler_input.response_builder.response


def _device_id_from(handler_input):
    try:
        return handler_input.request_envelope.context.system.device.device_id
    except Exception:
        return None


def _sync_to_ma_unless_echo(handler_input, command):
    """Best-effort: forward pause/stop/resume to MA, unless this request is
    the echo of a command we ourselves just triggered on MA (see ma_control
    docstring for why that echo happens and must be suppressed once).

    Always lets the caller's normal Alexa-side action proceed regardless of
    outcome here - this is a secondary sync, not the primary response.
    """
    device_id = _device_id_from(handler_input)

    if ma_control.is_echo_of_ma_command(device_id, command):
        logger.info(
            "Suppressing MA %s: echo of our own MA-triggered command for device_id=%s",
            _sanitize_log_value(command),
            _sanitize_log_value(device_id),
        )
        return

    player_id = device_mapping.get_player_for_device(device_id)
    if not player_id:
        return

    if command in ("stop", "pause"):
        playback_requests.begin(player_id)
    ma_control.mark_ma_triggered(device_id, command)
    if not ma_control.send_player_command(player_id, command):
        logger.warning(
            "Failed to sync %s to MA player %s",
            _sanitize_log_value(command),
            _sanitize_log_value(player_id),
        )


def _sync_to_ma_for_apl_transport(handler_input, command, echo_command):
    """Forward an APL transport pause/resume to MA and mark its echoed intent.

    The UserEvent response already emits the Alexa-side Stop/Play directive, so
    PauseIntentHandler/ResumeIntentHandler must swallow MA's echoed utterance
    instead of sending a second directive to the Echo.
    """
    device_id = _device_id_from(handler_input)
    player_id = device_mapping.get_player_for_device(device_id)
    if not player_id:
        return
    if command == "pause":
        playback_requests.begin(player_id)
    ma_control.mark_ma_triggered(device_id, echo_command)
    if not ma_control.send_player_command(player_id, command):
        logger.warning(
            "Failed to sync %s to MA player %s",
            _sanitize_log_value(command),
            _sanitize_log_value(player_id),
        )


# How long the launch/play handler waits for MA to push a refreshed stream
# URL after asking it to resume, and the polling interval while waiting.
_REFRESH_WAIT_SECONDS = 2.5
_REFRESH_POLL_SECONDS = 0.25


def _refresh_stream_url(device_id, player_id):
    """Ask MA to resume `player_id` and return a freshly pushed URL.

    Music Assistant flow stream URLs are one-shot: once the queue's flow
    session has streamed to the end, MA answers 404 for it forever (issue
    #40). Resuming the queue makes MA start a new flow session and push its
    URL to /ma/push-url; this waits briefly for that push. Only this player's
    push counts: when several Echoes play at once, MA pushes the other
    players' URLs during the same window and taking one of those would hand
    this Echo another queue's stream (issue #33). Returns the new URL, or
    None if the MA command fails or no new URL arrives in time (the caller
    falls back to the stored URL, whose validation then produces the usual
    reachability error).
    """
    import shared_store

    before = shared_store.get_player_snapshot(player_id) or {}
    # Distinct token: MA's alexa provider echoes an AMAZON.ResumeIntent back
    # into the device when it receives players.play(); that echo is a side
    # effect of this refresh, not a user resume, so ResumeIntentHandler
    # swallows exactly this token instead of playing a second time.
    ma_control.mark_ma_triggered(device_id, "play_refresh")
    if not ma_control.send_player_command(player_id, "resume"):
        return None

    deadline = time.monotonic() + _REFRESH_WAIT_SECONDS
    while time.monotonic() < deadline:
        time.sleep(_REFRESH_POLL_SECONDS)
        current = shared_store.get_player_snapshot(player_id) or {}
        url = current.get("streamUrl")
        if (
            url
            and current.get("version") != before.get("version")
            and url != before.get("streamUrl")
        ):
            logger.info("Refreshed stale stream URL via MA resume")
            return url

    logger.warning("Timed out waiting for MA to push a fresh stream URL")
    return None


class NextOrPreviousIntentHandler(AbstractRequestHandler):
    """Handler for next or previous intents.

    Routed to Music Assistant (not Alexa's own AudioPlayer) since MA is
    the source of truth for what plays next in flow/radio mode. Requires
    the requesting device to be paired with an MA player_id via /devices.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.NextIntent")(handler_input) or is_intent_name(
            "AMAZON.PreviousIntent"
        )(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In NextOrPreviousIntentHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]

        intent_name = handler_input.request_envelope.request.intent.name
        command = "next" if intent_name == "AMAZON.NextIntent" else "previous"

        device_id = _device_id_from(handler_input)
        player_id = device_mapping.get_player_for_device(device_id)
        if not player_id:
            logger.warning("No MA player mapped for device_id=%s", device_id)
            handler_input.response_builder.speak(
                _(data.DEVICE_NOT_MAPPED_MSG)
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        if not ma_control.send_player_command(player_id, command):
            handler_input.response_builder.speak(
                _(data.MA_COMMAND_FAILED_MSG)
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        handler_input.response_builder.set_should_end_session(True)
        return handler_input.response_builder.response


class CancelOrStopIntentHandler(AbstractRequestHandler):
    """Handler for cancel and stop intents."""

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.CancelIntent")(handler_input) or is_intent_name(
            "AMAZON.StopIntent"
        )(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In CancelOrStopIntentHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]
        _sync_to_ma_unless_echo(handler_input, "stop")
        return util.stop(
            _(data.STOP_MSG),
            handler_input.response_builder,
            device_id=_device_id_from(handler_input),
            handler_input=handler_input,
        )


class PauseIntentHandler(AbstractRequestHandler):
    """Handler for AMAZON.PauseIntent."""

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.PauseIntent")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PauseIntentHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]
        session_new = False
        if getattr(handler_input.request_envelope, "session", None):
            session_new = bool(handler_input.request_envelope.session.new)

        device_id = _device_id_from(handler_input)
        if ma_control.is_echo_of_ma_command(device_id, "pause_apl"):
            logger.info(
                "Suppressing pause echo of our own APL transport pause for device_id=%s",
                _sanitize_log_value(device_id),
            )
            return handler_input.response_builder.response

        _sync_to_ma_unless_echo(handler_input, "pause")

        return util.pause(
            text=None,
            response_builder=handler_input.response_builder,
            supports_apl=_supports_apl(handler_input),
            session_new=session_new,
            player_id=device_mapping.get_player_for_device(device_id),
            device_id=device_id,
        )


class ResumeIntentHandler(AbstractRequestHandler):
    """Handler for resume intent."""

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.ResumeIntent")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In ResumeIntentHandler")
        request = handler_input.request_envelope.request
        _ = handler_input.attributes_manager.request_attributes["_"]

        device_id = _device_id_from(handler_input)
        if ma_control.is_echo_of_ma_command(device_id, "play_refresh"):
            # Echo of the launch/play handler's own stale-URL refresh: its
            # resume command makes MA's alexa provider speak a ResumeIntent
            # back into the device. That handler already sent the Play
            # directive for the fresh URL - ack with an empty response
            # instead of playing the stream a second time.
            logger.info(
                "Suppressing resume echo of our own stream URL refresh for device_id=%s",
                _sanitize_log_value(device_id),
            )
            return handler_input.response_builder.response
        if ma_control.is_echo_of_ma_command(device_id, "resume_apl"):
            logger.info(
                "Suppressing resume echo of our own APL transport play for device_id=%s",
                _sanitize_log_value(device_id),
            )
            return handler_input.response_builder.response

        player_id, user_id = device_mapping.get_route(device_id)
        if player_id and voice_music.music_assistant_configured():
            with voice_music.user_route(player_id, user_id):
                resumed = voice_music.resume_for_alexa(
                    handler_input.response_builder,
                    player_id,
                    supports_apl=_supports_apl(handler_input),
                )
            if resumed is not None:
                return resumed
        if user_id:
            return voice_music.say(
                handler_input.response_builder,
                "I could not resume the mapped user's queue.",
            )

        _sync_to_ma_unless_echo(handler_input, "resume")

        url, _audio = _get_stream_url(request, device_id=device_id, prefer_latest=False)
        if not url:
            logger.warning("No stream url available for Resume request")
            handler_input.response_builder.speak(
                "Sorry, I couldn't reach the stream right now."
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        offset = util.get_resume_offset(device_id, url)

        return util.play(
            url=url,
            offset=offset,
            text=data.WELCOME_MSG,
            response_builder=handler_input.response_builder,
            supports_apl=_supports_apl(handler_input),
            device_id=device_id,
        )


class StartOverIntentHandler(AbstractRequestHandler):
    """Handler for AMAZON.StartOverIntent: restart the current track.

    Routed to Music Assistant, same as Next/Previous. Distinct from
    Previous, which skips to the prior track.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_intent_name("AMAZON.StartOverIntent")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In StartOverIntentHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]

        device_id = _device_id_from(handler_input)
        player_id = device_mapping.get_player_for_device(device_id)
        if not player_id:
            logger.warning("No MA player mapped for device_id=%s", device_id)
            handler_input.response_builder.speak(
                _(data.DEVICE_NOT_MAPPED_MSG)
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        if not ma_control.send_player_command(player_id, "start_over"):
            handler_input.response_builder.speak(
                _(data.MA_COMMAND_FAILED_MSG)
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        handler_input.response_builder.set_should_end_session(True)
        return handler_input.response_builder.response


class LoopOrShuffleIntentHandler(AbstractRequestHandler):
    """Handler for loop on/off, shuffle on/off intent."""

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return (
            is_intent_name("AMAZON.LoopOnIntent")(handler_input)
            or is_intent_name("AMAZON.LoopOffIntent")(handler_input)
            or is_intent_name("AMAZON.ShuffleOnIntent")(handler_input)
            or is_intent_name("AMAZON.ShuffleOffIntent")(handler_input)
        )

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In LoopOrShuffleIntentHandler")

        _ = handler_input.attributes_manager.request_attributes["_"]
        speech = _(data.NOT_POSSIBLE_MSG)
        return handler_input.response_builder.speak(speech).response


# ###################################################################

# ########## AUDIOPLAYER INTERFACE HANDLERS #########################
# This section contains handlers related to Audioplayer interface


class PlaybackStartedHandler(AbstractRequestHandler):
    """AudioPlayer.PlaybackStarted Directive received.

    Confirming that the requested audio file began playing.
    Do not send any specific response.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("AudioPlayer.PlaybackStarted")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackStartedHandler")
        logger.info("Playback started")
        return handler_input.response_builder.response


class PlaybackFinishedHandler(AbstractRequestHandler):
    """AudioPlayer.PlaybackFinished Directive received.

    Confirming that the requested audio file completed playing.
    Do not send any specific response.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("AudioPlayer.PlaybackFinished")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackFinishedHandler")
        logger.info("Playback finished")
        return handler_input.response_builder.response


class PlaybackStoppedHandler(AbstractRequestHandler):
    """AudioPlayer.PlaybackStopped Directive received.

    Confirming that the requested audio file stopped playing.
    Do not send any specific response.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("AudioPlayer.PlaybackStopped")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackStoppedHandler")
        logger.info("Playback stopped")
        try:
            request = handler_input.request_envelope.request
            util.record_stopped_position(
                _device_id_from(handler_input),
                getattr(request, "token", None),
                getattr(request, "offset_in_milliseconds", None),
            )
        except Exception:
            logger.exception("Failed to record stopped playback position")
        return handler_input.response_builder.response


class PlaybackNearlyFinishedHandler(AbstractRequestHandler):
    """AudioPlayer.PlaybackNearlyFinished Directive received.

    Replacing queue with the URL again. This should not happen on live streams.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("AudioPlayer.PlaybackNearlyFinished")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackNearlyFinishedHandler")
        logger.info("Playback nearly finished")
        # MA's flow stream already sequences tracks; enqueuing its URL repeats
        # finite queues and announcements after they finish.
        return handler_input.response_builder.response


class PlaybackFailedHandler(AbstractRequestHandler):
    """AudioPlayer.PlaybackFailed Directive received.

    Logging the error and restarting playing with no output speech and card.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("AudioPlayer.PlaybackFailed")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlaybackFailedHandler")
        request = handler_input.request_envelope.request
        logger.info("Playback failed: {}".format(request.error))
        # Await a new play request rather than restart a failed/stale stream.
        return handler_input.response_builder.response


class ExceptionEncounteredHandler(AbstractRequestHandler):
    """Handler to handle exceptions from responses sent by AudioPlayer
    request.
    """

    def can_handle(self, handler_input):
        # type; (HandlerInput) -> bool
        return is_request_type("System.ExceptionEncountered")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("\n**************** EXCEPTION *******************")
        logger.info(handler_input.request_envelope)
        return handler_input.response_builder.response


# ###################################################################

# ########## APL INTERFACE HANDLERS #################################
# This section contains handlers related to APL interface


def _report_clock(parts):
    """Device clock (seconds) in maReport, when close enough to now to trust."""
    try:
        stamp = float(parts[3]) / 1000.0
    except (IndexError, TypeError, ValueError):
        return None
    return stamp if abs(time.time() - stamp) < 10 else None


def _tracking(track_offset_ms, queue_item_id, anchor_at, resumed_at, sample_key):
    return {
        "track_offset_ms": track_offset_ms,
        "queue_item_id": queue_item_id,
        "anchor_at": anchor_at,
        "resumed_at": resumed_at,
        "sample_key": sample_key,
    }


def _playing_tracking(previous, info, queue_item_id, same_track, sample_key, now):
    if not same_track:
        return None
    anchor = previous.get("trackOffsetMs")
    if previous.get("sampleKey") != sample_key:
        # A fresh timing sample supersedes the retained anchor.
        anchor = None
    elif anchor is not None and previous.get("resumedAt") is not None:
        # Advance the retained position before replacing the resume time.
        playing_ms = max(0, (now - previous["resumedAt"]) * 1000)
        anchor = min(anchor + playing_ms, info.get("durationMs", 0) or anchor)
    return _tracking(anchor, queue_item_id, now, now, sample_key)


def _report_tracking(player_id, activity, info, stream_url, offset_ms):
    """Track-relative anchor and pause/resume timing for a screen report."""
    previous = shared_store.get_report(player_id) or {}
    # A partial push without a valid elapsedMs must not invalidate the retained
    # anchor; carry the previous sample key forward until a real position arrives.
    current_key = [info.get("timingStamp"), info.get("timestamp")]
    sample_key = (
        current_key if info.get("hasElapsedSample") else previous.get("sampleKey")
    )
    empty = _tracking(None, None, None, None, sample_key)
    same_stream = util._playback_identity(previous.get("streamUrl")) == (
        util._playback_identity(stream_url)
    )
    queue_item_id = info.get("queueItemId")
    same_track = (
        bool(queue_item_id)
        and same_stream
        and previous.get("queueItemId") == queue_item_id
    )
    now = time.time()
    duration = info.get("durationMs", 0)
    if activity == "PLAYING":
        return (
            _playing_tracking(
                previous, info, queue_item_id, same_track, sample_key, now
            )
            or empty
        )
    if duration <= 0 or util._playback_identity(info.get("audioSources")) != (
        util._playback_identity(stream_url)
    ):
        return empty
    if (
        same_track
        and previous.get("sampleKey") == sample_key
        and previous.get("trackOffsetMs") is not None
        and previous.get("offsetMs") == int(offset_ms)
    ):
        # Repeated paused refresh: hold the position captured at the pause.
        return _tracking(
            previous["trackOffsetMs"],
            queue_item_id,
            previous.get("anchorAt"),
            None,
            sample_key,
        )
    if (
        same_track
        and previous.get("resumedAt") is not None
        and previous.get("sampleKey") == sample_key
        and previous.get("trackOffsetMs") is not None
    ):
        # A later pause after resume: advance only by time spent playing.
        playing_ms = max(0, (now - previous["resumedAt"]) * 1000)
        return _tracking(
            int(min((previous.get("trackOffsetMs") or 0) + playing_ms, duration)),
            queue_item_id,
            now,
            None,
            sample_key,
        )
    if info.get("hasElapsedSample") and "/flow/" in urlsplit(stream_url).path.lower():
        return _tracking(
            int(min(info["elapsedMs"] + info["timingAgeMs"], duration)),
            queue_item_id,
            now,
            None,
            sample_key,
        )
    # Bounded streams already report a track-relative offset from the device.
    return _tracking(None, queue_item_id, None, None, sample_key)


def _record_screen_report(player_id, components, stream_url, info=None):
    """Store the screen's position and playing state from its hidden report."""
    report = components.get("maReport") if isinstance(components, dict) else None
    if not isinstance(report, str) or "|" not in report:
        return
    parts = report.split("|")
    try:
        offset_ms = float(parts[0] or 0)
    except ValueError:
        return
    activity = "PLAYING" if parts[1].strip().lower() == "true" else "PAUSED"
    tracking = _report_tracking(
        player_id,
        activity,
        info if info is not None else data._metadata(shared_store.get_ma()),
        stream_url,
        offset_ms,
    )
    shared_store.set_report(
        player_id,
        activity,
        offset_ms,
        stream_url,
        observed_at=_report_clock(parts),
        **tracking,
    )


def _apply_live_actions(handler_input, player_id, actions, store):
    """Apply MA's pending stream and transport actions to the APL player."""
    from ask_sdk_model.interfaces.audioplayer import StopDirective

    rb = handler_input.response_builder
    device_id = _device_id_from(handler_input)
    stream_changed = "stream" in actions and bool(store.get("streamUrl"))
    after = actions
    if stream_changed:
        url = store["streamUrl"]
        after = actions[actions.index("stream") + 1 :]
        data.select_stream(store)
        util.play(
            url=url,
            offset=0,
            text=None,
            response_builder=rb,
            supports_apl=True,
            validate=False,
            device_id=device_id,
        )
        shared_store.set_rendered_stream(player_id, url)
    last_control = next(
        (action for action in reversed(after) if action in ("pause", "resume")), None
    )
    if last_control == "pause":
        if not apl.video_playback_enabled():
            rb.add_directive(StopDirective())
        util.apl_set_paused(rb, True, handler_input=handler_input, device_id=device_id)
    elif last_control == "resume" and not stream_changed:
        url = store.get("streamUrl") or data.get_info().get("audioSources")
        if url and not apl.video_playback_enabled():
            util.play(
                url=url,
                offset=util.get_resume_offset(device_id, url),
                text=None,
                response_builder=rb,
                supports_apl=True,
                validate=False,
                device_id=device_id,
            )
        else:
            util.apl_set_paused(
                rb, False, handler_input=handler_input, device_id=device_id
            )
    if not stream_changed:
        # Keep text, artwork and timing fresh alongside pause/resume commands
        # instead of returning only Idle + SendEvent.
        util.update_apl_metadata(
            rb,
            player_id=player_id,
            handler_input=handler_input,
            device_id=device_id,
        )
        util.schedule_apl_refresh(rb, handler_input=handler_input, device_id=device_id)
    return rb.set_should_end_session(None).response


def _handle_live_page(handler_input, player_id):
    """Record the open screen and its position; apply what MA queued for it."""
    if not player_id:
        return None
    shared_store.mark_page_live(player_id)
    store = shared_store.get_player_snapshot(player_id) or {}
    rendered = shared_store.rendered_stream(player_id, store.get("streamUrl"))
    components = getattr(handler_input.request_envelope.request, "components", None)
    _record_screen_report(
        player_id, components, rendered, data._metadata(store or shared_store.get_ma())
    )
    actions = shared_store.pop_pending(player_id)
    if not actions:
        return None
    return _apply_live_actions(handler_input, player_id, actions, store)


class APLUserEventHandler(AbstractRequestHandler):
    """Handle the metadata refresh and live-page heartbeat from the APL screen."""

    def can_handle(self, handler_input):
        if not is_request_type(_APL_USER_EVENT)(handler_input):
            return False
        arguments = getattr(handler_input.request_envelope.request, "arguments", None)
        return bool(
            isinstance(arguments, list)
            and arguments
            and arguments[0] == "MetadataRefresh"
        )

    def handle(self, handler_input):
        player_id = device_mapping.get_player_for_device(_device_id_from(handler_input))
        return self._handle_refresh(handler_input, player_id)

    def _apply_refresh_directives(
        self, handler_input, player_id, device_id, info, changed
    ):
        """Re-assert APL when displaced, else apply metadata and schedule refresh."""
        rb = handler_input.response_builder
        if not info.get("audioSources"):
            logger.warning("No audio sources available for metadata refresh")
        elif self._should_reassert_apl(handler_input, device_id):
            logger.info("Re-asserting APL document over native player screen")
            try:
                apl.add_apl(rb, device_id=device_id)
                return rb.set_should_end_session(None).response
            except Exception:
                logger.exception("Failed to re-assert APL document")
        elif changed:
            try:
                util.update_apl_metadata(
                    rb,
                    metadata_info=info,
                    player_id=player_id,
                    handler_input=handler_input,
                    device_id=device_id,
                )
                logger.info("APL metadata update directive added to response")
            except Exception:
                logger.exception("Failed to update APL metadata")

        try:
            util.schedule_apl_refresh(
                rb, handler_input=handler_input, device_id=device_id
            )
        except Exception:
            logger.exception("Failed to schedule APL refresh")
        return None

    @staticmethod
    def _should_reassert_apl(handler_input, device_id):
        """True when APL must be re-rendered (without touching AudioPlayer).

        Native AudioPlayer cards can displace our APL screen on Echo Show, and
        ExecuteCommands responses cannot pull APL back in front. In-session
        UserEvent responses can; throttle re-renders so a refused render does
        not loop on every refresh tick. AudioPlayer event responses (such as
        PlaybackStarted) do not allow APL directives, so re-assert only here.
        """
        if (
            apl.video_playback_enabled()
            or not _supports_apl(handler_input)
            or not util.apl_enabled()
        ):
            return False
        expected = apl.last_rendered_token(device_id)
        if not expected:
            return False
        screen = apl.displayed_token(handler_input)
        if screen is None or screen != expected:
            return apl.can_reassert(device_id)
        return False

    def _handle_refresh(self, handler_input, player_id):
        """Refresh metadata and apply any live-page report or MA command."""
        rb = handler_input.response_builder
        device_id = _device_id_from(handler_input)
        try:
            live_response = _handle_live_page(handler_input, player_id)
            if live_response is not None:
                return live_response
        except Exception:
            logger.warning("Failed to handle live page actions")

        changed = False
        info = None
        try:
            result = data.get_latest(device_id, track_changes=True)
            changed = bool(result and result.get("changed"))
            if isinstance(result, dict) and isinstance(result.get("info"), dict):
                info = result["info"]
            if changed:
                logger.info("Metadata changed")
            else:
                logger.debug("Metadata unchanged, skipping update")
        except Exception:
            logger.exception("Failed to fetch latest metadata")

        info = info if info is not None else data.get_info()
        reasserted = self._apply_refresh_directives(
            handler_input, player_id, device_id, info, changed
        )
        if reasserted is not None:
            return reasserted

        # Leave shouldEndSession unset to allow continued UserEvents.
        # Unset, not False: False opens the mic on every refresh and ducks the
        # music; the APL page keeps the session alive by itself.
        return rb.set_should_end_session(None).response


def _parse_seek_ms(value):
    """Return a finite, non-negative seek position in ms, or None."""
    try:
        ms = float(value)
    except (TypeError, ValueError):
        return None
    return int(ms) if math.isfinite(ms) and ms >= 0 else None


def _apl_transport_pause(handler_input):
    _sync_to_ma_for_apl_transport(handler_input, "pause", "pause_apl")
    from ask_sdk_model.interfaces.audioplayer import StopDirective

    rb = handler_input.response_builder
    if not apl.video_playback_enabled():
        rb.add_directive(StopDirective())
    util.apl_set_paused(
        rb, True, handler_input=handler_input, device_id=_device_id_from(handler_input)
    )


def _apl_transport_play(handler_input):
    device_id = _device_id_from(handler_input)
    rb = handler_input.response_builder
    if not apl.video_playback_enabled():
        url, _audio = _get_stream_url(handler_input.request_envelope.request)
        if url:
            _sync_to_ma_for_apl_transport(handler_input, "resume", "resume_apl")
            util.play(
                url=url,
                offset=util.get_resume_offset(device_id, url),
                text=None,
                response_builder=rb,
                supports_apl=True,
                validate=False,
                device_id=device_id,
            )
            return
        _sync_to_ma_unless_echo(handler_input, "resume")
        util.apl_set_paused(rb, False, handler_input=handler_input, device_id=device_id)
        return
    _sync_to_ma_for_apl_transport(handler_input, "resume", "resume_apl")
    util.apl_set_paused(rb, False, handler_input=handler_input, device_id=device_id)


def _apl_transport_skip(handler_input, command):
    player_id = device_mapping.get_player_for_device(_device_id_from(handler_input))
    if player_id and not ma_control.send_player_command(player_id, command):
        logger.warning(
            "Failed to send %s to MA player %s",
            _sanitize_log_value(command),
            _sanitize_log_value(player_id),
        )
    util.apl_set_paused(
        handler_input.response_builder,
        False,
        handler_input=handler_input,
        device_id=_device_id_from(handler_input),
    )


def _apl_transport_seek(handler_input, value):
    player_id = device_mapping.get_player_for_device(_device_id_from(handler_input))
    position_ms = _parse_seek_ms(value)
    if player_id and position_ms is not None:
        if not ma_control.send_player_command(
            player_id, "seek", position_ms=position_ms
        ):
            logger.warning(
                "Failed to seek MA player %s", _sanitize_log_value(player_id)
            )
        util.apl_set_paused(
            handler_input.response_builder,
            False,
            handler_input=handler_input,
            device_id=_device_id_from(handler_input),
        )


class APLTransportEventHandler(AbstractRequestHandler):
    """Handle play/pause/skip/seek SendEvent UserEvents from the APL screen."""

    def can_handle(self, handler_input):
        if not is_request_type(_APL_USER_EVENT)(handler_input):
            return False
        arguments = getattr(handler_input.request_envelope.request, "arguments", None)
        return bool(
            isinstance(arguments, list) and arguments and arguments[0] == "Transport"
        )

    def handle(self, handler_input):
        logger.info("In APLTransportEventHandler")
        args = handler_input.request_envelope.request.arguments
        command = args[1] if len(args) > 1 else None
        if command == "pause":
            _apl_transport_pause(handler_input)
        elif command == "play":
            _apl_transport_play(handler_input)
        elif command in ("next", "previous"):
            _apl_transport_skip(handler_input, command)
        elif command == "seek":
            _apl_transport_seek(handler_input, args[2] if len(args) > 2 else None)
        else:
            logger.warning(
                "Unsupported APL transport command: %s",
                _sanitize_log_value(command),
            )
        rb = handler_input.response_builder
        util.schedule_apl_refresh(
            rb,
            handler_input=handler_input,
            device_id=_device_id_from(handler_input),
        )
        return rb.set_should_end_session(None).response


# ###################################################################

# ########## PLAYBACK CONTROLLER INTERFACE HANDLERS #################
# This section contains handlers related to Playback Controller interface
# https://developer.amazon.com/docs/custom-skills/playback-controller-interface-reference.html#requests


class PlayCommandHandler(AbstractRequestHandler):
    """Handler for Play command from hardware buttons or touch control.

    This handler handles the play command sent through hardware buttons such
    as remote control or the play control from Alexa-devices with a screen.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("PlaybackController.PlayCommandIssued")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PlayCommandHandler")
        _ = handler_input.attributes_manager.request_attributes["_"]
        request = handler_input.request_envelope.request
        device_id = _device_id_from(handler_input)
        url, _audio = _get_stream_url(request, device_id=device_id, prefer_latest=True)
        if not url:
            logger.warning("No stream url available for PlayCommand; notifying user")
            handler_input.response_builder.speak(
                "Sorry, I couldn't reach the stream right now."
            ).set_should_end_session(True)
            return handler_input.response_builder.response

        response = util.play(
            url=url,
            offset=util.get_resume_offset(device_id, url),
            text=None,
            response_builder=handler_input.response_builder,
            # PlaybackController requests cannot return RenderDocument.
            supports_apl=False,
            device_id=device_id,
        )
        if _play_succeeded(response):
            shared_store.bind_device_player(device_id, data.get_player_key())
        return response


class NextOrPreviousCommandHandler(AbstractRequestHandler):
    """Handler for Next or Previous command from hardware buttons or touch
    control.

    This handler handles the next/previous command sent through hardware
    buttons such as remote control or the next/previous control from
    Alexa-devices with a screen.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("PlaybackController.NextCommandIssued")(
            handler_input
        ) or is_request_type("PlaybackController.PreviousCommandIssued")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In NextOrPreviousCommandHandler")
        req_type = handler_input.request_envelope.request.object_type
        command = "next" if "Next" in req_type else "previous"

        device_id = _device_id_from(handler_input)
        player_id = device_mapping.get_player_for_device(device_id)
        if player_id:
            ma_control.send_player_command(player_id, command)
        else:
            logger.warning(
                "No MA player mapped for device_id=%s (hardware command)", device_id
            )

        return handler_input.response_builder.response


class PauseCommandHandler(AbstractRequestHandler):
    """Handler for Pause command from hardware buttons or touch control.

    This handler handles the pause command sent through hardware
    buttons such as remote control or the pause control from
    Alexa-devices with a screen.
    """

    def can_handle(self, handler_input):
        # type: (HandlerInput) -> bool
        return is_request_type("PlaybackController.PauseCommandIssued")(handler_input)

    def handle(self, handler_input):
        # type: (HandlerInput) -> Response
        logger.info("In PauseCommandHandler")
        player_id = device_mapping.get_player_for_device(_device_id_from(handler_input))
        if player_id:
            # A start still pending after a spoken answer must not override the button.
            playback_requests.begin(player_id)
        return util.stop(
            text=None,
            response_builder=handler_input.response_builder,
            device_id=_device_id_from(handler_input),
        )


# ###################################################################


# ################## EXCEPTION HANDLERS #############################
class CatchAllExceptionHandler(AbstractExceptionHandler):
    """Catch all exception handler, log exception and
    respond with custom message.
    """

    def can_handle(self, handler_input, exception):
        # type: (HandlerInput, Exception) -> bool
        return True

    def handle(self, handler_input, exception):
        # type: (HandlerInput, Exception) -> Response
        logger.info("In CatchAllExceptionHandler")
        logger.error(exception, exc_info=True)
        _ = handler_input.attributes_manager.request_attributes["_"]
        handler_input.response_builder.speak(_(data.UNHANDLED_MSG)).ask(
            _(data.HELP_MSG).format(util.audio_data())
        )

        return handler_input.response_builder.response


# ###################################################################

# ############# REQUEST / RESPONSE INTERCEPTORS #####################


class APLSupportRequestInterceptor(AbstractRequestInterceptor):
    """Capture metadata and device capabilities independently for each request."""

    def process(self, handler_input):
        data.begin_request(_device_id_from(handler_input))
        try:
            echo_position.record(handler_input.request_envelope)
        except Exception:
            logger.exception("Could not record the Echo's playback position")
        context = getattr(handler_input.request_envelope, "context", None)
        system = getattr(context, "system", None)
        device = getattr(system, "device", None)
        interfaces = getattr(device, "supported_interfaces", None)
        handler_input.attributes_manager.request_attributes["supports_apl"] = (
            getattr(interfaces, "alexa_presentation_apl", None) is not None
        )


class RequestLogger(AbstractRequestInterceptor):
    """Log the alexa requests."""

    def process(self, handler_input):
        # type: (HandlerInput) -> None
        request = handler_input.request_envelope.request
        try:
            req_type = getattr(request, "object_type", type(request).__name__)
            # Skip noisy APL UserEvent logs.
            if req_type == _APL_USER_EVENT:
                return

            # If this is an IntentRequest, log intent name and slots
            if hasattr(request, "intent") and request.intent:
                intent_name = getattr(request.intent, "name", None)
                slots = {}
                intent_slots = getattr(request.intent, "slots", None)
                if intent_slots:
                    for slot_key, slot_obj in intent_slots.items():
                        value = getattr(slot_obj, "value", None)
                        slots[slot_key] = (
                            None if value is None else _sanitize_log_value(value)
                        )

                logger.info("Incoming Intent: %s - Slots: %s", intent_name, slots)
            else:
                logger.info("Incoming Request Type: %s", req_type)
        except Exception:
            logger.exception("Failed to log incoming request details")

        # Keep a debug-level dump of the full request for deep troubleshooting
        logger.debug("Alexa Request: %s", request)


def _keep_empty_untranslated(translator):
    """Wrap a gettext function so empty messages stay empty.

    gettext("") returns the catalog header, not "": without this guard
    STOP_MSG/WELCOME_MSG would be spoken as SSML and Alexa rejects the
    whole response (INVALID_RESPONSE: Invalid SSML). Applies to the
    localized catalog and to the global gettext default alike.
    """
    return lambda message: translator(message) if message else message


class LocalizationInterceptor(AbstractRequestInterceptor):
    """Process the locale in request and load localized strings for response.

    This interceptors processes the locale in request, and loads the locale
    specific localization strings for the function `_`, that is used during
    responses.
    """

    def process(self, handler_input):
        # type: (HandlerInput) -> None
        locale = getattr(handler_input.request_envelope.request, "locale", None)
        if locale:
            parts = locale.split("-")
            lang = parts[0]
            region = parts[1] if len(parts) > 1 else None

            mapping = {
                "fr": "fr-CA" if region == "CA" else "fr-FR",
                "it": "it-IT",
                "es": "es-ES",
                "pt": "pt-BR",
                "de": "de-DE",
            }

            locale_file_name = mapping.get(lang, locale)

            i18n = gettext.translation(
                "data", localedir="locales", languages=[locale_file_name], fallback=True
            )
            handler_input.attributes_manager.request_attributes["_"] = (
                _keep_empty_untranslated(i18n.gettext)
            )
        else:
            handler_input.attributes_manager.request_attributes["_"] = (
                _keep_empty_untranslated(gettext.gettext)
            )


class ResponseLogger(AbstractResponseInterceptor):
    """Log the alexa responses."""

    def process(self, handler_input, response):
        # type: (HandlerInput, Response) -> None
        logger.debug("Alexa Response: {}".format(response))


# ###################################################################


# ############# REGISTER HANDLERS #####################
# Request Handlers
sb.add_request_handler(voice_music.VoiceMusicHandler())
sb.add_request_handler(CheckAudioInterfaceHandler())
sb.add_request_handler(SkillEventHandler())
sb.add_request_handler(LaunchRequestOrPlayAudioHandler())
sb.add_request_handler(PlayCommandHandler())
sb.add_request_handler(HelpIntentHandler())
sb.add_request_handler(ExceptionEncounteredHandler())
sb.add_request_handler(APLUserEventHandler())
sb.add_request_handler(APLTransportEventHandler())
sb.add_request_handler(UnhandledIntentHandler())
sb.add_request_handler(NextOrPreviousIntentHandler())
sb.add_request_handler(NextOrPreviousCommandHandler())
sb.add_request_handler(PauseIntentHandler())
sb.add_request_handler(CancelOrStopIntentHandler())
sb.add_request_handler(PauseCommandHandler())
sb.add_request_handler(ResumeIntentHandler())
sb.add_request_handler(StartOverIntentHandler())
sb.add_request_handler(LoopOrShuffleIntentHandler())
sb.add_request_handler(PlaybackStartedHandler())
sb.add_request_handler(PlaybackFinishedHandler())
sb.add_request_handler(PlaybackStoppedHandler())
sb.add_request_handler(PlaybackNearlyFinishedHandler())
sb.add_request_handler(PlaybackFailedHandler())

# Exception handlers
sb.add_exception_handler(CatchAllExceptionHandler())

# Interceptors
sb.add_global_request_interceptor(APLSupportRequestInterceptor())
sb.add_global_request_interceptor(RequestLogger())
sb.add_global_request_interceptor(LocalizationInterceptor())
sb.add_global_response_interceptor(ResponseLogger())

# AWS Lambda handler
lambda_handler = sb.lambda_handler()
