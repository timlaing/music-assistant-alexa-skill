"""Music Assistant stream push and snapshot endpoints."""

import logging
from urllib.parse import urlsplit

import shared_store
from app_settings import get_setting
from flask import jsonify, request
from public_urls import rewrite_url

logger = logging.getLogger(__name__)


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


def pushed_image(payload, raw_url, base):
    """Artwork rewritten like the stream, unless it is hosted with its own push."""
    image_url = payload.get("imageUrl")
    if not image_url:
        return image_url
    if not isinstance(image_url, str):
        raise ValueError("imageUrl must be a string")
    # Provider artwork already hosted elsewhere must retain its own host.
    image_base = (
        base if urlsplit(image_url).hostname == urlsplit(raw_url).hostname else ""
    )
    return rewrite_url(image_url, image_base)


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
        logger.warning("Rejected MA push payload with invalid URLs")
        return jsonify({"error": "Invalid streamUrl or imageUrl"}), 400
    player_id = (
        payload.get("playerId") if isinstance(payload.get("playerId"), str) else None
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
            "canSkipSpeech": bool(payload.get("canSkipSpeech")),
        }
    )
    answer = {"status": "ok", "version": version}
    if player_id is not None:
        live = bool(payload.get("canSkipSpeech")) and shared_store.page_live(player_id)
        if live and shared_store.stream_key(stream_url) != shared_store.stream_key(
            shared_store._rendered_stream.get(player_id)
        ):
            shared_store.add_pending(player_id, "stream")
        answer["pageLive"] = live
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
    live = bool(payload.get("canSkipSpeech")) and shared_store.page_live(player_id)
    if live:
        shared_store.add_pending(player_id, command)
    return jsonify({"pageLive": live})


def latest_url():
    payload = shared_store.get_ma()
    if not payload:
        return jsonify({"error": "No URL available"}), 404
    return jsonify(payload)
