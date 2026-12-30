"""Music Assistant stream push and snapshot endpoints."""

import math
import shared_store
from app_settings import get_setting
from flask import jsonify, request
from public_urls import normalize_artwork_url, rewrite_url
from skill import ma_control


def register_routes(bp):
    bp.add_url_rule("/push-url", "push_url", push_url, methods=["POST"])
    bp.add_url_rule("/latest-url", "latest_url", latest_url, methods=["GET"])
    bp.add_url_rule("/control", "control", control, methods=["POST"])


def stream_error(payload):
    """Why a push payload cannot name a stream, or None when it can."""
    if (
        not isinstance(payload, dict)
        or not isinstance(payload.get("streamUrl"), str)
        or not payload["streamUrl"]
    ):
        return "Missing required fields"
    return None


def _ms(value):
    """Return a finite, non-negative millisecond value, or None when unusable."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        if not math.isfinite(value) or value < 0:
            return None
    except OverflowError:
        # math.isfinite converts huge ints to float, which can overflow.
        return None
    return int(value)


def track_timing(payload):
    """Extract the current track's queue item, duration and position from MA's push."""
    queue_item_id = payload.get("queueItemId")
    duration_ms = _ms(payload.get("durationMs"))
    elapsed_ms = _ms(payload.get("elapsedMs"))
    timing = {}
    if isinstance(queue_item_id, str) and queue_item_id:
        timing["queueItemId"] = queue_item_id
    if duration_ms and duration_ms > 0:
        timing["durationMs"] = duration_ms
    if elapsed_ms is not None:
        timing["elapsedMs"] = elapsed_ms
    return timing


def media_flags(payload):
    """Extract optional explicit live/mediaType hints from MA's push."""
    flags = {}
    if isinstance(payload.get("live"), bool):
        flags["live"] = payload["live"]
    media_type = payload.get("mediaType")
    if media_type is None:
        media_type = payload.get("media_type")
    value = getattr(media_type, "value", media_type)
    if isinstance(value, str) and value.strip():
        flags["mediaType"] = value.strip()
    return flags


def complete_timing(stream_url, player_id, timing, payload=None):
    """Fill missing timing hints from MA's control API (issue #202).

    Never overwrites values MA already pushed; passes the pushed track identity
    so flow-stream URL reuse can be distinguished from a genuinely stale push.
    Degrades to the original ``timing`` dict when MA cannot be queried.
    """
    enriched = {**timing}
    if not enriched.get("durationMs"):
        payload = payload or {}
        title = payload.get("title")
        queue_item_id = payload.get("queueItemId")
        fallback = ma_control.get_stream_track_timing(
            stream_url,
            player_id,
            expected_title=title if isinstance(title, str) and title.strip() else None,
            expected_queue_item_id=queue_item_id
            if isinstance(queue_item_id, str) and queue_item_id
            else None,
        )
        for key, value in fallback.items():
            enriched.setdefault(key, value)
    return enriched


def pushed_image(payload, raw_url, base):
    """Publish MA-served artwork on ``base``, preserving provider origins.

    MA's control API URL is optional; when it is unset, an MA-served stream URL
    or an explicit MA artwork origin supplies the known MA origin (issue #167).
    """
    image_url = payload.get("imageUrl")
    if not image_url:
        return image_url
    if not isinstance(image_url, str):
        raise ValueError("imageUrl must be a string")
    return normalize_artwork_url(
        image_url,
        base,
        ma_api_url=get_setting("MA_API_URL", ""),
        ma_artwork_origin=get_setting("MA_ARTWORK_ORIGIN", ""),
        stream_url=raw_url,
    )


def push_url():
    payload = request.get_json(silent=True)
    error = stream_error(payload)
    if error:
        return jsonify({"error": error}), 400
    raw_url = payload["streamUrl"]
    base = get_setting("MA_HOSTNAME", "").strip()
    try:
        stream_url = rewrite_url(raw_url, base)
        image_url = pushed_image(payload, raw_url, base)
    except (TypeError, ValueError):
        return jsonify({"error": "Invalid streamUrl or imageUrl"}), 400
    player_id = payload.get("playerId")
    if not isinstance(player_id, str):
        player_id = None
    timing = complete_timing(
        stream_url,
        player_id or shared_store.player_from_stream(stream_url),
        track_timing(payload),
        payload,
    )
    version = shared_store.set_ma(
        {
            "streamUrl": stream_url,
            "title": payload.get("title"),
            "artist": payload.get("artist"),
            "album": payload.get("album"),
            "imageUrl": image_url,
            # The scheme://host Music Assistant actually pushed from — the
            # observable truth of its configured api_url. host_url (not
            # url_root) excludes the /ma mount prefix. Redacted to a
            # host placeholder in the diagnostics bundle.
            "push_base": request.host_url.rstrip("/"),
            "playerId": player_id,
            **timing,
            **media_flags(payload),
        }
    )
    answer = {"status": "ok", "version": version}
    if player_id is not None:
        answer["pageLive"] = bool(payload.get("canSkipSpeech")) and (
            shared_store.claim_resume_stream(player_id, stream_url)
            or shared_store.queue_live_action(player_id, "stream", stream_url)
        )
    return jsonify(answer)


def control():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        payload = {}
    player_id = payload.get("playerId")
    if isinstance(player_id, str):
        player_id = player_id.strip() or None
    else:
        player_id = None
    command = payload.get("command")
    if command not in ("pause", "resume"):
        return jsonify({"error": "Unsupported command", "pageLive": False}), 400
    live = bool(payload.get("canSkipSpeech")) and shared_store.queue_live_action(
        player_id, command
    )
    return jsonify({"pageLive": live})


def latest_url():
    payload = shared_store.get_ma()
    if not payload:
        return jsonify({"error": "No URL available"}), 404
    return jsonify(payload)
