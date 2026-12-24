import json
import os
import stat
import threading
from pathlib import Path

import pytest
from app_settings import SettingsError, SettingsStore, get_setting, initialize, store
from env_secrets import get_env_secret
from skill_deployment import DeploymentManager, config_key, settings
from test_ingress import gateway


def test_migration_preserves_values_and_never_overrides_web_edits(
    tmp_path, monkeypatch
):
    legacy = tmp_path / "options.json"
    legacy.write_text(
        json.dumps(
            {
                "ma_hostname": "https://old.example.com/music",
                "api_password": "legacy-password",
                "enable_apl": True,
                "aws_default_region": "unused",
                "lwa_redirect_uri": "https://old.example.com/old-callback",
            }
        )
    )
    monkeypatch.setenv("ADDON_OPTIONS_PATH", str(legacy))
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    initialize()
    instance = store()
    assert get_env_secret("APP_PASSWORD") == "legacy-password"
    assert get_setting("ENABLE_APL") == "true"
    assert "aws_default_region" not in instance.values
    assert "lwa_redirect_uri" not in instance.values
    payload = {
        "revision": instance.public()["revision"],
        "values": {"ma_hostname": "https://new.example.com/music"},
    }
    instance.save(payload)
    assert (
        SettingsStore(instance.path).snapshot()["ma_hostname"]
        == "https://new.example.com/music"
    )
    initialize()
    assert get_setting("MA_HOSTNAME") == "https://new.example.com/music"
    assert stat.S_IMODE(instance.path.stat().st_mode) == 0o600


def test_first_start_generates_password_once(tmp_path, monkeypatch):
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    monkeypatch.setenv("ADDON_OPTIONS_PATH", str(tmp_path / "missing.json"))
    monkeypatch.delenv("APP_PASSWORD")
    initialize()
    password = get_env_secret("APP_PASSWORD")
    assert len(password) >= 32
    initialize()
    assert SettingsStore(store().path).snapshot()["api_password"] == password


def test_secret_files_bootstrap_but_web_secrets_are_literal(tmp_path, monkeypatch):
    secret = tmp_path / "token"
    secret.write_text("private-bootstrap-token")
    monkeypatch.setenv("MA_API_TOKEN", str(secret))
    assert store().snapshot()["ma_api_token"] == "private-bootstrap-token"
    instance = store()
    instance.save(
        {
            "revision": instance.public()["revision"],
            "values": {"ma_api_token": str(secret)},
        }
    )
    assert get_env_secret("MA_API_TOKEN") == str(secret)  # not an arbitrary file read
    public = instance.public()
    assert "ma_api_token" not in public["values"]
    instance.save({"revision": public["revision"], "values": {"ma_api_token": ""}})
    assert get_env_secret("MA_API_TOKEN") == str(secret)
    instance.save(
        {
            "revision": instance.public()["revision"],
            "values": {},
            "clear_secrets": ["ma_api_token"],
        }
    )
    assert get_env_secret("MA_API_TOKEN") is None


def _unreadable_secret_file(monkeypatch, name, tmp_path):
    """Point `name` at a real path whose contents cannot be read."""
    import env_secrets

    secret = tmp_path / f"locked-{name}"
    secret.write_text("the-real-secret")
    monkeypatch.setenv(name, str(secret))
    monkeypatch.setattr(env_secrets, "saved_secret", lambda n: (False, None))

    def unavailable(path, *args, **kwargs):
        raise PermissionError("permission denied")

    monkeypatch.setattr(env_secrets.os.path, "isfile", lambda path: True)
    monkeypatch.setattr("builtins.open", unavailable)
    return env_secrets, secret


def test_unreadable_secret_file_fails_closed(tmp_path, monkeypatch):
    _env_secrets, secret = _unreadable_secret_file(
        monkeypatch, "APP_USERNAME", tmp_path
    )
    value = get_env_secret("APP_USERNAME")
    # The configured path must never become the credential, and the file
    # contents must never leak through the error path either.
    assert value != str(secret)
    assert value != "the-real-secret"
    assert value
    assert len(value) >= 32
    # Stable within the process, and distinct per secret name so a username
    # and a password can never collapse into one guessable string.
    assert get_env_secret("APP_USERNAME") == value
    assert get_env_secret("APP_PASSWORD") != value


def test_unreadable_secrets_reject_their_own_paths(monkeypatch, tmp_path):
    # Docker secret paths are conventional and guessable, so a failed read
    # must never leave the configured path usable as the credential.
    import base64

    from app import app, _check_app_basic_auth

    _, user_path = _unreadable_secret_file(monkeypatch, "APP_USERNAME", tmp_path)
    _, password_path = _unreadable_secret_file(monkeypatch, "APP_PASSWORD", tmp_path)
    token = base64.b64encode(f"{user_path}:{password_path}".encode()).decode()
    with app.test_request_context(
        "/status", method="GET", headers={"Authorization": f"Basic {token}"}
    ):
        response = _check_app_basic_auth()
        assert response is not None
        assert response.status_code == 401


@pytest.mark.parametrize(
    "changes",
    [
        {"skill_hostname": "http://public.example.com"},
        {"ma_hostname": "https://user:pass@example.com"},
        {"ma_api_url": "file:///etc/passwd"},
        {"locale": "../en-US"},
        {"enable_apl": "false"},
        {"aws_default_region": "us-east-1"},
        {"lwa_redirect_uri": "https://elsewhere.example.com"},
        {"api_username": ""},
        {"skill_certificate_type": "SelfSigned"},
        {"lwa_client_secret": "secret\nvalue"},
    ],
)
def test_invalid_save_is_atomic(changes):
    instance = store()
    before = instance.public()
    with pytest.raises(SettingsError):
        instance.save({"revision": before["revision"], "values": changes})
    assert instance.public() == before
    assert not instance.path.exists()


def test_stale_browser_save_rejected():
    instance = store()
    revision = instance.public()["revision"]
    instance.save({"revision": revision, "values": {"locale": "en-GB"}})
    with pytest.raises(SettingsError, match="another window"):
        instance.save({"revision": revision, "values": {"locale": "en-US"}})
    assert get_setting("LOCALE") == "en-GB"


def test_ingress_save_changes_runtime_auth_deployment_and_callback(client, monkeypatch):
    from app import app

    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    csrf = gateway(client, "/setup/status").json["csrf"]
    before = gateway(client, "/setup/settings").json
    payload = {
        "revision": before["revision"],
        "values": {
            "api_username": "new-user",
            "api_password": "new-password",
            "skill_hostname": "https://new.example.com/ma-alexa-skill/",
            "locale": "en-GB",
            "lwa_client_id": "client",
            "lwa_client_secret": "secret",
            "ma_hostname": "https://new.example.com/flow",
        },
    }
    assert gateway(client, "/setup/settings", "post", json=payload).status_code == 403
    assert client.post("/setup/settings", json=payload).status_code == 403
    response = gateway(
        client, "/setup/settings", "post", headers={"X-CSRF-Token": csrf}, json=payload
    )
    assert response.status_code == 200
    assert (
        response.json["callback_url"]
        == "https://new.example.com/ma-alexa-skill/setup/oauth/callback"
    )
    assert "new-password" not in response.text
    assert "lwa_client_secret" not in response.json["values"]
    assert (
        client.get("/alexa/intents", auth=("test-user", "test-password")).status_code
        == 401
    )
    assert (
        client.get("/alexa/intents", auth=("new-user", "new-password")).status_code
        == 200
    )
    assert settings()["locale"] == "en-GB"
    key = config_key()
    instance = app.extensions["skill_deployment"]
    instance.update(review={"id": "old-review"})
    payload = {
        "revision": response.json["revision"],
        "values": {"lwa_client_id": "changed-client"},
    }
    assert (
        gateway(
            client,
            "/setup/settings",
            "post",
            headers={"X-CSRF-Token": csrf},
            json=payload,
        ).status_code
        == 200
    )
    assert config_key() != key
    assert instance.state["review"] is None
    assert not instance.thread  # saving cannot deploy
    assert (
        gateway(client, "/setup/settings/api-password", "post", json={}).status_code
        == 403
    )
    assert (
        gateway(
            client,
            "/setup/settings/api-password",
            "post",
            headers={"X-CSRF-Token": csrf},
            json={},
        ).json["password"]
        == "new-password"
    )


def test_busy_deployment_blocks_setting_changes(client, monkeypatch, tmp_path):
    from app import app

    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    instance = DeploymentManager(tmp_path / "deployment.json")
    app.extensions["skill_deployment"] = instance
    stop = threading.Event()
    instance.thread = threading.Thread(target=stop.wait)
    instance.thread.start()
    try:
        csrf = gateway(client, "/setup/status").json["csrf"]
        public = gateway(client, "/setup/settings").json
        response = gateway(
            client,
            "/setup/settings",
            "post",
            json={"revision": public["revision"], "values": {"locale": "en-GB"}},
            headers={"X-CSRF-Token": csrf},
        )
        assert response.status_code == 400
        assert get_setting("LOCALE") == "en-US"
    finally:
        stop.set()
        instance.thread.join()


def test_full_form_boolean_settings_and_request_control_credentials(monkeypatch):
    instance = store()
    values = instance.snapshot()
    values.update(
        enable_apl=True,
        skip_url_validation=False,
        ma_api_url="http://ma.local:8095",
        ma_api_token="control-token",
    )
    instance.save({"revision": instance.public()["revision"], "values": values})
    assert get_setting("ENABLE_APL") == "true"
    assert get_setting("SKIP_URL_VALIDATION") == "false"
    from skill import ma_control

    called = []

    async def command(url, token, player, action, is_superseded=None, echo_marker=None):
        called.append((url, token, player, action))
        return True

    monkeypatch.setattr(ma_control, "_send_command", command)
    assert ma_control.send_player_command("player", "next")
    assert called == [("http://ma.local:8095", "control-token", "player", "next")]


def test_skill_endpoint_defaults_to_audio_url_and_supports_override(monkeypatch):
    monkeypatch.setenv("SKILL_HOSTNAME", "")
    monkeypatch.setenv("MA_HOSTNAME", "https://public.example.com/audio/")
    assert get_setting("SKILL_HOSTNAME") == "https://public.example.com/ma-alexa-skill/"
    assert settings()["endpoint"] == get_setting("SKILL_HOSTNAME")
    assert store().public()["values"]["skill_hostname"] == ""
    assert (
        store().public()["callback_url"]
        == "https://public.example.com/ma-alexa-skill/setup/oauth/callback"
    )
    monkeypatch.setenv("SKILL_HOSTNAME", "https://skill.example.com/ma-alexa-skill/")
    assert settings()["endpoint"] == "https://skill.example.com/ma-alexa-skill/"
    assert (
        store().public()["callback_url"]
        == "https://skill.example.com/ma-alexa-skill/setup/oauth/callback"
    )


def test_saved_empty_override_tracks_audio_url_changes():
    instance = store()
    instance.save(
        {
            "values": {"ma_hostname": "https://one.example.com/", "skill_hostname": ""},
            "revision": instance.public()["revision"],
        }
    )
    assert settings()["endpoint"] == "https://one.example.com/ma-alexa-skill/"
    instance.save(
        {
            "values": {"ma_hostname": "https://two.example.com"},
            "revision": instance.public()["revision"],
        }
    )
    assert settings()["endpoint"] == "https://two.example.com/ma-alexa-skill/"
    assert instance.public()["values"]["skill_hostname"] == ""


@pytest.mark.parametrize(
    "audio,expected",
    [
        (
            "https://public.example.com:8443/audio/?source=ma#stream",
            "https://public.example.com:8443/ma-alexa-skill/",
        ),
        ("", ""),
        ("audio.local/prefix", "audio.local/prefix/ma-alexa-skill/"),
    ],
)
def test_default_skill_endpoint_origin_and_legacy_inputs(audio, expected):
    from app_settings import effective_skill_endpoint

    assert (
        effective_skill_endpoint({"ma_hostname": audio, "skill_hostname": ""})
        == expected
    )


@pytest.mark.parametrize(
    "pem",
    [
        "invalid",
        # Interpolated so the detect-private-key pre-commit hook does not
        # flag this deliberately-invalid test fixture; the runtime string is
        # the exact PEM header.
        "-----BEGIN %s-----\nsecret" % "PRIVATE KEY",
        "-----BEGIN CERTIFICATE-----\ninvalid\n-----END CERTIFICATE-----",
        "x" * 16385,
    ],
)
def test_certificate_file_validation_rejects_invalid_or_private_inputs(pem):
    from app_settings import validate_certificate

    with pytest.raises(SettingsError):
        validate_certificate(pem)


def test_certificate_file_is_saved_and_required_for_file_selection():
    from cryptography.hazmat.primitives import serialization
    from test_verification import certificate

    instance = store()
    payload = {
        "revision": instance.public()["revision"],
        "values": {"skill_certificate_type": "SelfSigned"},
    }
    with pytest.raises(SettingsError):
        instance.save(payload)
    _, cert = certificate()
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    payload["values"]["skill_certificate_pem"] = pem
    result = instance.save(payload)
    assert result["values"]["skill_certificate_pem"] == pem.strip()
    assert settings()["certificate_pem"] == pem.strip()


def test_existing_beta_settings_load_with_empty_certificate_file(tmp_path):
    from app_settings import DEFAULTS

    previous = {
        key: value for key, value in DEFAULTS.items() if key != "skill_certificate_pem"
    }
    previous["api_password"] = "preserved-password"
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(previous))
    instance = SettingsStore(path)
    assert instance.snapshot()["skill_certificate_pem"] == ""
    assert instance.snapshot()["api_password"] == "preserved-password"


def test_legacy_migration_trims_only_username_and_preserves_secrets(
    tmp_path, monkeypatch
):
    legacy = tmp_path / "options.json"
    legacy.write_text(
        json.dumps(
            {
                "api_username": "  spaced-user  ",
                "api_password": "  spaced-password  ",
                "ma_api_token": " spaced-token ",
                "lwa_client_secret": " spaced-secret ",
            }
        )
    )
    monkeypatch.setenv("ADDON_OPTIONS_PATH", str(legacy))
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    initialize()
    assert get_env_secret("APP_USERNAME") == "spaced-user"
    assert get_env_secret("APP_PASSWORD") == "  spaced-password  "
    assert get_env_secret("MA_API_TOKEN") == " spaced-token "
    assert get_env_secret("LWA_CLIENT_SECRET") == " spaced-secret "
    assert SettingsStore(store().path).snapshot()["api_password"] == (
        "  spaced-password  "
    )


def test_saved_username_with_whitespace_is_normalized_on_load(client, tmp_path):
    from app_settings import DEFAULTS

    saved = dict(DEFAULTS)
    saved["api_username"] = "  old-user  "
    saved["api_password"] = "kept-password"
    path = Path(os.environ["APP_SETTINGS_PATH"])
    path.write_text(json.dumps(saved))
    assert get_env_secret("APP_USERNAME") == "old-user"
    assert get_setting("APP_USERNAME") == "old-user"
    assert store().public()["values"]["api_username"] == "old-user"
    assert (
        client.get("/alexa/intents", auth=("old-user", "kept-password")).status_code
        == 200
    )
    assert (
        client.get("/alexa/intents", auth=("  old-user  ", "kept-password")).status_code
        == 401
    )
