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
                return jsonify(
                    {
                        "locale": locale,
                        "invocationName": _effective_invocation(language_model),
                        "intents": _intent_utterances(language_model),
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

        report = shared_store.get_report(player)
        if report is not None:
            shared_store.set_request_player(player)
            activity = report.get("activity")
            if activity == "PLAYING" and not shared_store.page_live(player):
                activity = "STOPPED"
            latest = None
            try:
                store = shared_store._store
                if isinstance(store, dict):
                    latest = store.get("streamUrl")
            except Exception:
                latest = None
            current = bool(latest) and shared_store.stream_key(
                report.get("streamUrl")
            ) == shared_store.stream_key(latest)
            import time as _time

            return jsonify(
                {
                    "activity": activity,
                    "offsetMs": report.get("offsetMs"),
                    "current": current,
                    "observedAt": report.get("observedAt"),
                    "ageSeconds": max(
                        0.0,
                        _time.time() - float(report.get("observedAt", _time.time())),
                    ),
                }
            )
        return jsonify(echo_position.report(player))
