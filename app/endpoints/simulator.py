import json
from copy import deepcopy
from pathlib import Path

from app_settings import get_setting
from ask_sdk_model import RequestEnvelope
from flask import Blueprint, Response, current_app, jsonify, render_template, request
from page_nav import nav_html

simulator_bp = Blueprint("simulator_bp", __name__)


# Internal sample payload used by the simulator UI. This avoids reading
# repository-local payload.json files and prevents leaking account data.
SAMPLE_PAYLOAD = {
    "version": "1.0",
    "session": {
        "new": True,
        "sessionId": "SessionId.simulator",
        "application": {"applicationId": ""},
        "user": {"userId": "amzn1.ask.account.simulator"},
    },
    "context": {
        "System": {
            "apiAccessToken": "",
            "application": {"applicationId": ""},
            "device": {"deviceId": "amzn1.ask.device.simulator"},
        },
        "Advertising": {"advertisingId": ""},
    },
    "request": {
        "type": "IntentRequest",
        "requestId": "EdwRequestId.simulator",
        "locale": "en-US",
        "timestamp": "2020-01-01T00:00:00Z",
        "intent": {"name": "", "slots": {}},
    },
}


@simulator_bp.route("/simulator", methods=["GET"])
def simulator_index():
    page = render_template("simulator.html")
    page = page.replace("__NAV__", nav_html("simulator"))
    return Response(page, mimetype="text/html")


def _load_model_intents():
    # Prefer en-US model; fall back to first model file if missing
    try:
        model_path = Path(__file__).parent.parent / "models" / "en-US.json"
        if not model_path.exists():
            # try scanning models dir
            mdir = Path(__file__).parent.parent / "models"
            for p in mdir.glob("*.json"):
                model_path = p
                break
        data = json.loads(model_path.read_text())
        intents = (
            data.get("interactionModel", {}).get("languageModel", {}).get("intents", [])
        )
        intents_out = []
        for it in intents:
            intents_out.append(
                {"name": it.get("name"), "samples": it.get("samples", [])}
            )
        return intents_out
    except Exception:
        return []


@simulator_bp.route("/simulator/api", methods=["GET"])
def simulator_api():
    """Return available intents and server-side config for the simulator UI."""
    intents = _load_model_intents()
    return jsonify(
        {"intents": intents, "skill_hostname": get_setting("SKILL_HOSTNAME", "")}
    )


@simulator_bp.route("/simulator/payload", methods=["GET"])
def simulator_payload():
    """Return the default constructed Alexa IntentRequest payload for an intent."""
    intent = request.args.get("intent")
    if not intent:
        return jsonify({"error": "missing intent parameter"}), 400
    # Use the internal SAMPLE_PAYLOAD to avoid reading repo-local files
    payload = deepcopy(SAMPLE_PAYLOAD)
    # set the requested intent name and ensure slots exist
    payload["request"]["intent"]["name"] = intent
    payload["request"]["intent"].setdefault("slots", {})
    return jsonify(payload)


def _build_payload(intent, override):
    """Return (payload, error_response); exactly one side is None."""
    if not override:
        return {
            "version": "1.0",
            "session": {
                "new": True,
                "sessionId": "SessionId.simulator",
                "application": {"applicationId": ""},
                "user": {"userId": "amzn1.ask.account.simulator"},
            },
            "context": {},
            "request": {
                "type": "IntentRequest",
                "requestId": "EdwRequestId.simulator",
                "locale": "en-US",
                "timestamp": "2020-01-01T00:00:00Z",
                "intent": {"name": intent, "slots": {}},
            },
        }, None
    try:
        payload = json.loads(override) if isinstance(override, str) else override
        return payload, None
    except Exception:
        current_app.logger.exception("Invalid override_payload JSON")
        return None, (jsonify({"error": "invalid override_payload JSON"}), 400)


def _set_application_ids(payload, skill_id):
    """Point the envelope's application IDs at the skill being simulated."""
    context = payload.get("context")
    if not isinstance(context, dict):
        context = {}
        payload["context"] = context
    system = context.get("System")
    if not isinstance(system, dict):
        system = {}
        context["System"] = system
    for holder in (system, payload.get("session")):
        if isinstance(holder, dict):
            application = holder.get("application")
            if not isinstance(application, dict):
                application = {}
                holder["application"] = application
            application["applicationId"] = skill_id


@simulator_bp.route("/simulator/send", methods=["POST"])
def simulator_send():
    """Run a constructed Alexa IntentRequest against the in-app skill.

    Request JSON fields:
    - intent: intent name (required)
    - override_payload: optional full request envelope (object or JSON string)
    - sample: optional sample utterance (unused, kept for future)
    """
    # Global UI authentication is optional when no credentials are configured.
    # Invoking unsigned skill requests must still require authenticated ingress
    # or configured UI credentials, as the old simulator bypass did.
    from env_secrets import get_env_secret

    if not request.environ.get("ma.trusted_ingress") and not (
        get_env_secret("APP_USERNAME") and get_env_secret("APP_PASSWORD")
    ):
        return jsonify({"error": "Simulator authentication required"}), 403
    data = request.get_json(silent=True) or {}
    intent = data.get("intent")
    if not intent:
        return jsonify({"error": "missing intent"}), 400

    # build minimal Alexa intent request envelope (unless override provided)
    payload, error = _build_payload(intent, data.get("override_payload"))
    if error:
        return error
    if not isinstance(payload, dict):
        return jsonify({"error": "override_payload must be a JSON object"}), 400

    # Run it in the app: the skill endpoint only takes requests signed by
    # Amazon. This page is behind the web UI's password, like setup and /ma.
    skill = current_app.config["ALEXA_SKILL"]
    _set_application_ids(payload, skill.skill_id or "")
    try:
        envelope = skill.serializer.deserialize(json.dumps(payload), RequestEnvelope)
        response = skill.invoke(request_envelope=envelope, context=None)
        return jsonify(
            {
                "status_code": 200,
                "body": json.dumps(skill.serializer.serialize(response)),
            }
        )
    except Exception:
        current_app.logger.exception("Simulator request failed")
        # Keep exception details in the server log: the response is shown in a
        # web page and must not expose stack traces or internal paths.
        return jsonify(
            {
                "status_code": 500,
                "body": "Simulator request failed; check the server log for details.",
            }
        )
