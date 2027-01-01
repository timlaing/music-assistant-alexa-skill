"""Local runtime settings page: applies immediately, never triggers deployment."""

from app import app
from skill_deployment import manager, settings

AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}


def test_settings_page_renders_runtime_fields_and_navigation(client):
    response = client.get("/settings", headers=AUTH)
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert "__NAV__" not in body
    assert '<a href="/settings" aria-current="page">' in body
    for field in (
        "enable_apl",
        "api_username",
        "api_password",
        "ma_api_url",
        "ma_api_token",
        "clear_ma_api_token",
        "skip_url_validation",
    ):
        assert f'id="{field}"' in body
    assert "no Amazon skill redeploy" in body
    assert 'id="skill_hostname"' not in body
    assert 'id="locale"' not in body


def test_settings_page_updates_apl_without_changing_deployment_settings(client):
    review = {"id": "pending-review"}
    with app.app_context():
        manager().update(review=review, deployed_settings={**settings(), "apl": False})
    assert client.get("/setup/status", headers=AUTH).json["apl_deployment_needed"]
    csrf = client.get("/setup/status", headers=AUTH).json["csrf"]
    before = settings()
    response = client.post(
        "/setup/settings",
        json={
            "values": {"enable_apl": True},
            "clear_secrets": [],
            "revision": client.get("/setup/settings", headers=AUTH).json["revision"],
        },
        headers={**AUTH, "X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    assert response.json["values"]["enable_apl"] is True
    assert response.json["apl_deployment_needed"] is True
    assert settings() == before
    assert client.get("/setup/status", headers=AUTH).json["review"] == review
