"""Route definitions for alexa_api (alexa_routes)."""

import json
import logging
from pathlib import Path

import shared_store
from skill_id_store import get_skill_id
from app_settings import get_setting
from flask import jsonify, request
from skill_deployment import deployment_invocation

logger = logging.getLogger(__name__)


def register_routes(bp):
    @bp.route("/push-url", methods=["POST"])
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
                live_name, deployed = deployment_invocation()
                configured = (get_setting("INVOCATION_NAME", "") or "").strip()
                if live_name:
                    invocation_name = live_name
                elif deployed:
                    # No verified live name: never advertise a pending or
                    # failed rename as an invocation Alexa has accepted.
                    invocation_name = language_model.get("invocationName")
                else:
                    invocation_name = configured or language_model.get("invocationName")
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
                        "skillId": get_skill_id() or None,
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
        return jsonify(echo_position.report(player))
