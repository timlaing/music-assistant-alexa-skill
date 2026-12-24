"""Live skill ID reporting and SDK validation across upgrades and redeploys."""

import json

import app as app_module
import private_access
import skill_id_store

AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
OLD = "amzn1.ask.skill.old"
NEW = "amzn1.ask.skill.new"


def _request(skill_id):
    return {
        "version": "1.0",
        "context": {"System": {"application": {"applicationId": skill_id}}},
        "request": {
            "type": "SessionEndedRequest",
            "requestId": "test-request",
            "timestamp": "2026-10-02T20:00:00Z",
            "reason": "USER_INITIATED",
        },
    }


def _disable_signature_checks(monkeypatch):
    # Skip Amazon's signature/timestamp verifiers while still running the
    # SDK's own skill-ID check inside CustomSkill.invoke().
    monkeypatch.setattr(app_module.skill_adapter._webservice_handler, "_verifiers", [])


def test_intents_reports_verified_id_on_existing_installation(
    client, tmp_path, monkeypatch
):
    # A deployment finished before the ASK-directory file existed: the wizard
    # recorded only its complete deployment state and access restriction.
    state = tmp_path / "skill-deployment.json"
    monkeypatch.setenv("SKILL_DEPLOYMENT_PATH", str(state))
    state.write_text(json.dumps({"phase": "complete", "skill_id": OLD}))
    assert not skill_id_store.skill_id_file().exists()

    response = client.get("/alexa/intents", headers=AUTH)
    assert response.status_code == 200
    assert response.json["skillId"] == OLD
    assert private_access.get_allowed_skill_id() == OLD

    # An installation that already has skill-access.json (no upgrade
    # migration) must also report its verified ID, not null.
    private_access.save_allowed_skill_id(NEW)
    response = client.get("/alexa/intents", headers=AUTH)
    assert response.json["skillId"] == NEW


def test_intents_uses_saved_file_when_unverified_and_honors_env_override(
    client, monkeypatch
):
    skill_id_store.save_skill_id(OLD)
    assert client.get("/alexa/intents", headers=AUTH).json["skillId"] == OLD

    monkeypatch.setenv("SKILL_ID", NEW)
    assert client.get("/alexa/intents", headers=AUTH).json["skillId"] == NEW


def test_redeploy_takes_effect_without_restarting(client, monkeypatch):
    _disable_signature_checks(monkeypatch)
    private_access.save_allowed_skill_id(OLD)
    skill_id_store.save_skill_id(OLD)

    assert client.post("/", json=_request(OLD)).status_code == 200
    assert client.post("/", json=_request(NEW)).status_code == 403

    # Same writes DeploymentManager.finish() performs on a verified redeploy.
    private_access.save_allowed_skill_id(NEW)
    skill_id_store.save_skill_id(NEW)

    assert app_module.app.config["ALEXA_SKILL"].skill_id == NEW
    assert client.get("/alexa/intents", headers=AUTH).json["skillId"] == NEW
    assert client.post("/", json=_request(NEW)).status_code == 200
    assert client.post("/", json=_request(OLD)).status_code == 403

    # The simulator invokes the in-app skill directly using skill.skill_id.
    simulated = client.post(
        "/simulator/send", json={"intent": "AMAZON.HelpIntent"}, headers=AUTH
    )
    assert simulated.status_code == 200
    assert simulated.json["status_code"] == 200
