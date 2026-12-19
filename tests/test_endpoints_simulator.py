"""Tests for the Alexa request simulator endpoints (endpoints/simulator.py)."""

import json

import pytest

from ask_sdk_core.skill_builder import SkillBuilder
from ask_sdk_core.utils import is_intent_name
from endpoints import simulator

AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}


def _stub_skill(skill_id=""):
    """A tiny in-app skill that records the envelope it was invoked with."""
    seen = {}
    builder = SkillBuilder()
    builder.skill_id = skill_id

    @builder.request_handler(can_handle_func=is_intent_name("HelloIntent"))
    def hello(handler_input):
        envelope = handler_input.request_envelope
        seen["system"] = envelope.context.system.application.application_id
        if envelope.session:
            seen["session"] = envelope.session.application.application_id
        return handler_input.response_builder.speak("hello").response

    return builder.create(), seen


def test_simulator_index_renders_without_target_selector(client):
    response = client.get("/simulator", headers=AUTH)
    assert response.status_code == 200
    assert response.mimetype == "text/html"
    body = response.get_data(as_text=True)
    assert "__SKILL_HOSTNAME__" not in body
    assert 'name="target"' not in body


def test_simulator_api_lists_model_intents(client):
    payload = client.get("/simulator/api", headers=AUTH).json
    assert "intents" in payload
    assert "skill_hostname" in payload
    intent_names = {intent["name"] for intent in payload["intents"]}
    assert "AMAZON.HelpIntent" in intent_names or payload["intents"] == []


def test_simulator_payload_requires_intent(client):
    response = client.get("/simulator/payload", headers=AUTH)
    assert response.status_code == 400
    assert "missing intent parameter" in response.json["error"]


def test_simulator_payload_builds_intent_request(client):
    payload = client.get("/simulator/payload?intent=PlayAudio", headers=AUTH).json
    assert payload["request"]["type"] == "IntentRequest"
    assert payload["request"]["intent"] == {"name": "PlayAudio", "slots": {}}
    assert payload["session"]["new"] is True


def test_build_payload_without_override():
    payload, error = simulator._build_payload("LaunchIt", None)
    assert error is None
    assert payload["request"]["intent"]["name"] == "LaunchIt"
    assert payload["context"] == {}


def test_build_payload_with_valid_and_invalid_override(client):
    with app_request(client):
        payload, error = simulator._build_payload("X", '{"custom": true}')
        assert error is None
        assert payload == {"custom": True}
        payload, error = simulator._build_payload("X", "{not json")
        assert payload is None
        _, status = error
        assert status == 400
        assert "invalid override_payload JSON" in error[0].json["error"]


def app_request(client):
    return client.application.test_request_context("/")


def test_simulator_send_requires_intent(client):
    response = client.post("/simulator/send", headers=AUTH, json={})
    assert response.status_code == 400
    assert response.json["error"] == "missing intent"


@pytest.mark.parametrize(
    "missing", [("APP_USERNAME",), ("APP_PASSWORD",), ("APP_USERNAME", "APP_PASSWORD")]
)
def test_simulator_requires_configured_credentials(client, monkeypatch, missing):
    for name in missing:
        monkeypatch.delenv(name, raising=False)
    response = client.post("/simulator/send", json={"intent": "HelloIntent"})
    assert response.status_code in (401, 403)


def test_simulator_rejects_unauthenticated_requests(client):
    assert (
        client.post("/simulator/send", json={"intent": "HelloIntent"}).status_code
        == 401
    )


def test_simulator_allows_trusted_ingress_without_app_credentials(client, monkeypatch):
    from test_ingress import gateway

    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    monkeypatch.delenv("APP_USERNAME")
    monkeypatch.delenv("APP_PASSWORD")
    skill, seen = _stub_skill()
    monkeypatch.setitem(client.application.config, "ALEXA_SKILL", skill)
    response = gateway(
        client, "/simulator/send", method="post", json={"intent": "HelloIntent"}
    )
    assert response.json["status_code"] == 200
    assert "system" in seen


def test_simulator_send_runs_the_intent_in_the_app(client, monkeypatch):
    # No HTTP round trip: the skill endpoint only takes requests signed by Amazon.
    skill, seen = _stub_skill("amzn1.ask.skill.test")
    monkeypatch.setitem(client.application.config, "ALEXA_SKILL", skill)
    response = client.post(
        "/simulator/send", headers=AUTH, json={"intent": "HelloIntent"}
    )
    assert response.status_code == 200
    answer = response.json
    assert answer["status_code"] == 200, answer
    body = json.loads(answer["body"])
    assert "hello" in body["response"]["outputSpeech"]["ssml"]
    # The envelope is pointed at the configured skill.
    assert seen == {
        "system": "amzn1.ask.skill.test",
        "session": "amzn1.ask.skill.test",
    }


def test_simulator_send_uses_override_payload(client, monkeypatch):
    skill, seen = _stub_skill("amzn1.ask.skill.test")
    monkeypatch.setitem(client.application.config, "ALEXA_SKILL", skill)
    override = {
        "version": "1.0",
        "context": {},
        "request": {
            "type": "IntentRequest",
            "requestId": "EdwRequestId.simulator",
            "locale": "en-US",
            "timestamp": "2020-01-01T00:00:00Z",
            "intent": {"name": "HelloIntent", "slots": {}},
        },
    }
    response = client.post(
        "/simulator/send",
        headers=AUTH,
        json={"intent": "ignored", "override_payload": override},
    )
    assert response.status_code == 200
    assert response.json["status_code"] == 200
    assert seen["system"] == "amzn1.ask.skill.test"


def test_simulator_send_rejects_non_object_override(client):
    response = client.post(
        "/simulator/send",
        headers=AUTH,
        json={"intent": "HelloIntent", "override_payload": [1, 2]},
    )
    assert response.status_code == 400
    assert "must be a JSON object" in response.json["error"]


def test_simulator_send_reports_a_skill_error(client, monkeypatch):
    skill, _ = _stub_skill()
    monkeypatch.setitem(client.application.config, "ALEXA_SKILL", skill)
    answer = client.post(
        "/simulator/send", headers=AUTH, json={"intent": "NoSuchIntent"}
    ).json
    assert answer["status_code"] == 500
    # Exception details stay in the server log instead of the HTTP response.
    assert (
        answer["body"] == "Simulator request failed; check the server log for details."
    )


def test_load_model_intents_parses_en_us_model():
    intents = simulator._load_model_intents()
    assert isinstance(intents, list)
    if intents:
        assert {"name", "samples"} <= set(intents[0])


def test_load_model_intents_returns_empty_on_error(monkeypatch):
    class BrokenModelPath:
        def __truediv__(self, other):
            return self

        @property
        def parent(self):
            return self

        def exists(self):
            return True

        def read_text(self, *args, **kwargs):
            raise OSError("unreadable")

        def glob(self, pattern):
            return iter(())

    monkeypatch.setattr(simulator, "Path", lambda *a: BrokenModelPath())
    assert simulator._load_model_intents() == []


def test_sample_payload_is_not_mutated_by_route(client):
    before = json.dumps(simulator.SAMPLE_PAYLOAD, sort_keys=True)
    response = client.get("/simulator/payload?intent=PlayAudio", headers=AUTH)
    assert response.status_code == 200
    assert response.json["request"]["intent"]["name"] == "PlayAudio"
    # The route deep-copies SAMPLE_PAYLOAD, so the module constant is untouched.
    assert json.dumps(simulator.SAMPLE_PAYLOAD, sort_keys=True) == before
