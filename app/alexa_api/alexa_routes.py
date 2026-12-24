"""Route definitions for alexa_api (alexa_routes)."""

import json
import logging
import time
from pathlib import Path

import shared_store
from app_settings import get_setting
from flask import jsonify, request
from skill_deployment import deployment_invocation
from skill_id_store import get_skill_id

logger = logging.getLogger(__name__)


def _effective_invocation(language_model):
    """Return the invocation Alexa has accepted, or the configured next one."""
    live_name, deployed = deployment_invocation()
    if live_name:
        return live_name
    if deployed:
        # No verified live name: never advertise a pending or failed rename.
        return language_model.get("invocationName")
    return (get_setting("INVOCATION_NAME", "") or "").strip() or language_model.get(
        "invocationName"
    )


def _intent_utterances(language_model):
    return [
        {"intent": intent.get("intent"), "utterances": intent.get("utterances", [])}
        for intent in language_model.get("intents", [])
        if intent.get("intent")
    ]


def push_url():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Expected a JSON object"}), 400
    stream_url = data.get("streamUrl")
    if not isinstance(stream_url, str) or not stream_url:
        return jsonify({"error": "Missing required fields"}), 400

    shared_store.set_alexa(
        {
            "streamUrl": stream_url,
            "title": data.get("title"),
            "secondary": data.get("secondary"),
            "imageUrl": data.get("imageUrl"),
        }
    )
    return jsonify({"status": "ok"})


def latest_url():
    payload = shared_store.get_alexa()
    if not payload:
        return jsonify(
            {
                "error": "Check skill invocations and skill logs.  If there are no invocations, you have made a configuration error"
            }
        ), 404
    return jsonify(payload)


def intents():
    locale = get_setting("LOCALE", "en-US")
    intents_file = (
        Path(__file__).parent.parent / "models" / "built-in" / f"{locale}.json"
    )
    try:
        with open(intents_file, "r", encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return _intents_error(
            f"Intents file for locale {locale} not found", locale, 404
        )
    except Exception:
        logger.exception("Error loading intents for locale %s", locale)
        return _intents_error("Error loading intents", locale, 500)

    language_model = data.get("interactionModel", {}).get("languageModel", {})
    return jsonify(
        {
            "locale": locale,
            "invocationName": _effective_invocation(language_model),
            "intents": _intent_utterances(language_model),
            "skillId": get_skill_id() or None,
        }
    )


def _intents_error(message, locale, status):
    return jsonify(
        {
            "error": message,
            "locale": locale,
            "invocationName": None,
            "intents": [],
        }
    ), status


def _live_page_response(player, report):
    """Build a playback-state response from an MA 2.11 live-page report."""
    shared_store.set_request_player(player)
    activity = report.get("activity")
    if activity == "PLAYING" and not shared_store.page_live(player):
        activity = "STOPPED"
    try:
        store = shared_store._store
        latest = store.get("streamUrl") if isinstance(store, dict) else None
    except Exception:
        latest = None
    current = bool(latest) and shared_store.stream_key(
        report.get("streamUrl")
    ) == shared_store.stream_key(latest)
    observed_at = report.get("observedAt", time.time())
    return jsonify(
        {
            "activity": activity,
            "offsetMs": report.get("offsetMs"),
            "current": current,
            "observedAt": report.get("observedAt"),
            "ageSeconds": max(0.0, time.time() - float(observed_at)),
        }
    )


def playback_state():
    """Where the player's Echo really is; read by Music Assistant's Alexa player."""
    from skill import echo_position

    player = request.args.get("player_id", "").strip()
    if not player:
        return jsonify({"error": "player_id is required"}), 400

    report = shared_store.get_report(player)
    if report is not None:
        return _live_page_response(player, report)
    return jsonify(echo_position.report(player))


def register_routes(bp):
    bp.add_url_rule("/push-url", "push_url", push_url, methods=["POST"])
    bp.add_url_rule("/latest-url", "latest_url", latest_url, methods=["GET"])
    bp.add_url_rule("/intents", "intents", intents, methods=["GET"])
    bp.add_url_rule(
        "/playback-state", "playback_state", playback_state, methods=["GET"]
    )
