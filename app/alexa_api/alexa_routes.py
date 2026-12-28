"""Route definitions for alexa_api (alexa_routes)."""

import json
import logging
import time
from pathlib import Path

import shared_store
from app_settings import get_setting
from flask import jsonify, request

logger = logging.getLogger(__name__)


def _live_page_response(player, report):
    """Build a playback-state response from an MA 2.11 live-page report."""
    activity = report.get("activity")
    if activity == "PLAYING" and not shared_store.page_live(player):
        activity = "STOPPED"
    try:
        store = shared_store.get_player_snapshot(player)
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


def register_routes(bp):
    @bp.route("/push-url", methods=["POST"])
    def push_url():
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({"error": "Expected a JSON object"}), 400
        stream_url = data.get("streamUrl")
        if not isinstance(stream_url, str) or not stream_url:
            return jsonify({"error": "Missing required fields"}), 400

        from music_assistant_api import ma_routes

        shared_store.set_alexa(
            {
                "streamUrl": stream_url,
                "title": data.get("title"),
                "secondary": data.get("secondary"),
                "imageUrl": data.get("imageUrl"),
                **ma_routes.track_timing(data),
            }
        )
        return jsonify({"status": "ok"})

    @bp.route("/latest-url", methods=["GET"])
    def latest_url():
        payload = shared_store.get_alexa()
        if not payload:
            return jsonify(
                {
                    "error": "Check skill invocations and skill logs.  If there are no invocations, you have made a configuration error"
                }
            ), 404
        return jsonify(payload)

    @bp.route("/intents", methods=["GET"])
    def intents():
        locale = get_setting("LOCALE", "en-US")
        intents_file = (
            Path(__file__).parent.parent / "models" / "built-in" / f"{locale}.json"
        )
        try:
            with open(intents_file, "r", encoding="utf-8") as f:
                data = json.load(f)
                language_model = data.get("interactionModel", {}).get(
                    "languageModel", {}
                )
                invocation_name = language_model.get("invocationName")
                intent_list = language_model.get("intents", [])
                intents_with_utterances = [
                    {
                        "intent": intent.get("intent"),
                        "utterances": intent.get("utterances", []),
                    }
                    for intent in intent_list
                    if intent.get("intent")
                ]
                return jsonify(
                    {
                        "locale": locale,
                        "invocationName": invocation_name,
                        "intents": intents_with_utterances,
                    }
                )
        except FileNotFoundError:
            return jsonify(
                {
                    "error": f"Intents file for locale {locale} not found",
                    "locale": locale,
                    "invocationName": None,
                    "intents": [],
                }
            ), 404
        except Exception:
            logger.exception("Error loading intents for locale %s", locale)
            return jsonify(
                {
                    "error": "Error loading intents",
                    "locale": locale,
                    "invocationName": None,
                    "intents": [],
                }
            ), 500

    @bp.route("/playback-state", methods=["GET"])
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
