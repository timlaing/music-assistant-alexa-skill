"""Exercise Amazon protocol contracts, retry safety and authenticated setup routes."""

import copy
import json
import os
import shutil
import time
from urllib.parse import parse_qs, urlparse

import pytest
import requests
from skill_deployment import (
    API,
    APP_DIR,
    DeploymentError,
    DeploymentManager,
    config_key,
    configure_package,
    pack,
    package_fingerprint,
    package_mismatch,
    settings,
    store_icon_assets,
    unpack_package,
)

SKILL = "amzn1.ask.skill.personal"
OTHER = "amzn1.ask.skill.same-name"
AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
BASE_URL = "https://alexa.example.com"


class Response:
    def __init__(self, body=None, status=200, location=None, content=b""):
        self.body, self.status_code, self.content = body, status, content
        self.headers = {"Location": location} if location else {}

    def json(self):
        return copy.deepcopy(self.body)

    def iter_content(self, size):
        yield self.content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        pass


class Amazon:
    def __init__(self):
        self.calls = []
        self.probes = []  # public callback reachability probes, never API calls
        self.created = 0
        self.imported = False
        self.model_status = "SUCCEEDED"
        self.import_status = "SUCCEEDED"
        self.files = {
            "skill-package/skill.json": (APP_DIR / "skill.json").read_bytes(),
            "skill-package/interactionModels/custom/en-GB.json": (
                APP_DIR / "models/en-GB.json"
            ).read_bytes(),
            "skill-package/interactionModels/custom/de-DE.json": (
                APP_DIR / "models/de-DE.json"
            ).read_bytes(),
            "skill-package/assets/preserve.txt": b"unrelated asset",
        }
        mf = json.loads(self.files["skill-package/skill.json"])
        mf["manifest"]["publishingInformation"]["locales"]["en-GB"]["name"] = (
            "My personal radio"
        )
        mf["manifest"]["apis"]["custom"]["regions"] = {
            "EU": {"endpoint": {"uri": "https://old.example.com"}}
        }
        mf["manifest"]["permissions"] = [
            {"name": "alexa::devices:all:address:country_and_postal_code:read"}
        ]
        self.files["skill-package/skill.json"] = json.dumps(mf).encode()

    def post(self, url, **kwargs):
        self.calls.append(("TOKEN", url, kwargs))
        return Response(
            {
                "access_token": "private-access",
                "refresh_token": "private-refresh",
                "expires_in": 3600,
            }
        )

    def get(self, url, **kwargs):
        # The setup route probes the public callback before opening Amazon's
        # consent screen; the fake models the add-on answering its own route
        # (the fixed code-less 400 that identifies it).
        self.probes.append((url, kwargs))
        return Response(
            {"error": "Sign-in expired or was already returned. Connect Amazon again."},
            status=400,
        )

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        if url.startswith("https://bucket.s3.amazonaws.com/"):
            assert "Authorization" not in kwargs.get("headers", {})
            if method == "PUT":
                self.uploaded, _ = unpack_package(kwargs["data"])
                return Response(status=200)
            return Response(content=pack(self.files))
        assert url.startswith(API)
        path = url[len(API) :]
        if path == "/v1/vendors":
            return Response({"vendors": [{"id": "vendor", "name": "Owner"}]})
        if path == "/v1/skills" and method == "GET":
            return Response(
                {
                    "skills": [
                        {
                            "skillId": value,
                            "nameByLocale": {"en-GB": "Same name"},
                            "stage": "development",
                            "apis": ["custom"],
                        }
                        for value in (SKILL, OTHER)
                    ]
                }
            )
        if path.endswith("/exports"):
            return Response(status=202, location="/v1/skills/exports/export-1")
        if "/exports/" in path:
            return Response(
                {
                    "status": "SUCCEEDED",
                    "skill": {"location": "https://bucket.s3.amazonaws.com/export"},
                }
            )
        if path == "/v1/skills" and method == "POST":
            self.created += 1
            self.new_manifest = kwargs["json"]["manifest"]
            return Response({"skillId": SKILL}, status=202)
        if path == "/v1/skills/uploads":
            return Response(
                {"uploadUrl": "https://bucket.s3.amazonaws.com/upload"}, status=201
            )
        if path.endswith("/imports"):
            self.imported = True
            self.files = self.uploaded
            return Response(status=202, location="/v1/skills/imports/import-1")
        if "/imports/" in path:
            return Response({"status": self.import_status})
        if path.endswith("/status"):
            return Response(
                {
                    "manifest": {"lastUpdateRequest": {"status": "SUCCEEDED"}},
                    "interactionModel": {
                        "en-GB": {"lastUpdateRequest": {"status": self.model_status}}
                    },
                }
            )
        if path.endswith("/manifest"):
            return Response(json.loads(self.files["skill-package/skill.json"]))
        if path.endswith("/sslCertificateSets/~latest"):
            if method == "PUT":
                self.certificates = kwargs["json"]
                return Response(status=204)
            return Response(self.certificates)
        if path.endswith("/enablement"):
            return Response(status=204)
        raise AssertionError((method, path))


@pytest.fixture
def deployment(monkeypatch, tmp_path):
    monkeypatch.setenv("LWA_CLIENT_ID", "client")
    monkeypatch.setenv("LWA_CLIENT_SECRET", "private-client-secret")
    monkeypatch.setenv(
        "LWA_REDIRECT_URI", BASE_URL + "/ma-alexa-skill/setup/oauth/callback"
    )
    monkeypatch.setenv("SKILL_HOSTNAME", BASE_URL + "/ma-alexa-skill/")
    monkeypatch.setenv("LOCALE", "en-GB")
    monkeypatch.setenv("SKILL_CERTIFICATE_TYPE", "Trusted")
    fake = Amazon()
    manager = DeploymentManager(tmp_path / "state.json", fake)
    manager.update(
        tokens={
            "access_token": "private-access",
            "refresh_token": "private-refresh",
            "expires": time.time() + 3600,
        },
        client_key=config_key(),
    )
    return manager, fake


def deploy(manager, create=False):
    manager.prepare("vendor", "" if create else SKILL, create)
    manager.deploy(manager.state["review"]["id"])


def test_existing_skill_preserves_identity_resources_and_adopts_bundled_invocation(
    deployment,
):
    manager, amazon = deployment
    original = copy.deepcopy(amazon.files)
    # The exported package still carries a stale invocation name from an older
    # deployment; the bundled model is the source of truth, so deployment
    # adopts it (issue #71: Music Assistant addresses the skill by the
    # bundled name in every locale).
    stale = json.loads(
        amazon.files["skill-package/interactionModels/custom/en-GB.json"]
    )
    stale["interactionModel"]["languageModel"]["invocationName"] = "my radio"
    amazon.files["skill-package/interactionModels/custom/en-GB.json"] = json.dumps(
        stale
    ).encode()
    deploy(manager)
    assert manager.state["phase"] == "complete"
    assert manager.state["skill_id"] == SKILL
    assert amazon.created == 0
    assert (
        amazon.files["skill-package/assets/preserve.txt"]
        == original["skill-package/assets/preserve.txt"]
    )
    assert (
        amazon.files["skill-package/interactionModels/custom/de-DE.json"]
        == original["skill-package/interactionModels/custom/de-DE.json"]
    )
    manifest = json.loads(amazon.files["skill-package/skill.json"])["manifest"]
    assert (
        manifest["publishingInformation"]["locales"]["en-GB"]["name"]
        == "My personal radio"
    )
    assert (
        manifest["permissions"]
        == json.loads(original["skill-package/skill.json"])["manifest"]["permissions"]
    )
    assert (
        manifest["apis"]["custom"]["regions"]["EU"]["endpoint"]["uri"]
        == settings()["endpoint"]
    )
    model = json.loads(
        amazon.files["skill-package/interactionModels/custom/en-GB.json"]
    )
    assert model["interactionModel"]["languageModel"]["invocationName"] == (
        "music assistant"
    )
    assert not any(method == "DELETE" for method, _, _ in amazon.calls)
    assert all("/live/" not in url for _, url, _ in amazon.calls)


def test_model_without_types_round_trips_through_amazon(
    deployment, monkeypatch, tmp_path
):
    # Amazon's import build canonicalizes models to include the custom slot
    # type list, so a bundled model that omits "types" is re-exported with
    # "types": [] and the approved-package fingerprint never matches.
    manager, amazon = deployment
    doctor = tmp_path / "app"
    shutil.copytree(APP_DIR, doctor)
    model_path = doctor / "models" / "es-ES.json"
    model = json.loads(model_path.read_text())
    del model["interactionModel"]["languageModel"]["types"]
    model_path.write_text(json.dumps(model))
    monkeypatch.setattr("skill_deployment.APP_DIR", doctor)
    monkeypatch.setenv("LOCALE", "es-ES")
    manager.update(client_key=config_key())
    original = amazon.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/imports"):
            for name, content in amazon.files.items():
                if "interactionModels" in name:
                    normalized = json.loads(content)
                    normalized["interactionModel"]["languageModel"].setdefault(
                        "types", []
                    )
                    amazon.files[name] = json.dumps(normalized).encode()
        return response

    monkeypatch.setattr(amazon, "request", request)
    deploy(manager)
    assert manager.state["phase"] == "complete"
    deployed = json.loads(
        amazon.files["skill-package/interactionModels/custom/es-ES.json"]
    )
    assert deployed["interactionModel"]["languageModel"]["types"] == []


def test_create_and_repeat_never_creates_duplicates(deployment):
    manager, amazon = deployment
    deploy(manager, create=True)
    assert amazon.created == 1
    assert list(amazon.new_manifest["publishingInformation"]["locales"]) == ["en-GB"]
    deploy(manager)
    assert amazon.created == 1
    with pytest.raises(DeploymentError, match="already saved"):
        manager.prepare("vendor", "", True)


def test_duplicate_names_require_explicit_id(deployment):
    manager, _amazon = deployment
    with pytest.raises(DeploymentError, match="Select a development"):
        manager.prepare("vendor", "Same name", False)
    manager.prepare("vendor", OTHER, False)
    assert manager.state["review"]["skill"] == OTHER


def test_skills_expose_one_stable_display_name(deployment):
    manager, amazon = deployment
    names = {f"locale-{index}": "Music Assistant" for index in range(11)}
    names["en-GB"] = "Music Assistant"
    original = amazon.request

    def request(method, url, **kwargs):
        if method == "GET" and url == API + "/v1/skills":
            return Response(
                {
                    "skills": [
                        {
                            "skillId": SKILL,
                            "nameByLocale": names,
                            "stage": "development",
                            "apis": ["custom"],
                        }
                    ]
                }
            )
        return original(method, url, **kwargs)

    amazon.request = request
    assert manager.skills("vendor") == [
        {"id": SKILL, "name": "Music Assistant", "names": names}
    ]


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize(
    "names, expected",
    [
        (
            {
                "en-GB": "Configured name",
                "en-US": "US name",
                "de-DE": "German name",
                "fr-FR": "French name",
            },
            "Configured name",
        ),
        (
            {"fr-FR": "French name", "de-DE": "German name", "en-US": "US name"},
            "US name",
        ),
        ({"fr-FR": "French name", "de-DE": "German name"}, "German name"),
        ({}, "Unnamed skill"),
    ],
)
def test_skills_display_name_is_order_independent(deployment, names, expected, reverse):
    manager, amazon = deployment
    names = dict(reversed(list(names.items()))) if reverse else names
    original = amazon.request

    def request(method, url, **kwargs):
        if method == "GET" and url == API + "/v1/skills":
            return Response(
                {
                    "skills": [
                        {
                            "skillId": SKILL,
                            "nameByLocale": names,
                            "stage": "development",
                            "apis": ["custom"],
                        }
                    ]
                }
            )
        return original(method, url, **kwargs)

    amazon.request = request
    assert manager.skills("vendor")[0]["name"] == expected


@pytest.mark.parametrize("names", [None, ["not", "a", "dict"]])
def test_skills_coerces_missing_or_invalid_name_map(deployment, names):
    manager, amazon = deployment
    original = amazon.request

    def request(method, url, **kwargs):
        if method == "GET" and url == API + "/v1/skills":
            return Response(
                {
                    "skills": [
                        {
                            "skillId": SKILL,
                            "nameByLocale": names,
                            "stage": "development",
                            "apis": ["custom"],
                        }
                    ]
                }
            )
        return original(method, url, **kwargs)

    amazon.request = request
    assert manager.skills("vendor") == [
        {"id": SKILL, "name": "Unnamed skill", "names": {}}
    ]


@pytest.mark.parametrize("reverse", [False, True])
def test_redeploy_new_locale_inherits_name_deterministically(
    deployment, monkeypatch, reverse
):
    manager, amazon = deployment
    manifest = json.loads(amazon.files["skill-package/skill.json"])
    pub = manifest["manifest"]["publishingInformation"]
    pub["locales"] = {
        "en-US": {"name": "US name"},
        "en-GB": {"name": "My personal radio"},
    }
    if reverse:
        pub["locales"] = dict(reversed(list(pub["locales"].items())))
    amazon.files["skill-package/skill.json"] = json.dumps(manifest).encode()
    monkeypatch.setenv("LOCALE", "es-ES")
    manager.update(client_key=config_key())
    deploy(manager)
    assert manager.state["phase"] == "complete"
    locales = json.loads(amazon.files["skill-package/skill.json"])["manifest"][
        "publishingInformation"
    ]["locales"]
    assert locales["en-GB"]["name"] == "My personal radio"
    assert locales["es-ES"]["name"] == "US name"


def test_redeploy_without_en_us_inherits_single_existing_name(deployment, monkeypatch):
    manager, amazon = deployment
    manifest = json.loads(amazon.files["skill-package/skill.json"])
    pub = manifest["manifest"]["publishingInformation"]
    pub["locales"] = {"en-GB": pub["locales"]["en-GB"]}
    amazon.files["skill-package/skill.json"] = json.dumps(manifest).encode()
    monkeypatch.setenv("LOCALE", "es-ES")
    manager.update(client_key=config_key())
    deploy(manager)
    assert manager.state["phase"] == "complete"
    locales = json.loads(amazon.files["skill-package/skill.json"])["manifest"][
        "publishingInformation"
    ]["locales"]
    assert locales["es-ES"]["name"] == "My personal radio"


@pytest.mark.parametrize("stage", ["FAILED", "IN_PROGRESS"])
def test_no_success_without_model_build(deployment, stage, monkeypatch):
    manager, amazon = deployment
    amazon.model_status = stage
    if stage == "IN_PROGRESS":
        clock = [0]
        monkeypatch.setattr("skill_deployment.time.monotonic", lambda: clock[0])
        monkeypatch.setattr(manager, "pause", lambda seconds: clock.__setitem__(0, 601))
    with pytest.raises(DeploymentError, match="not confirmed"):
        deploy(manager)
    assert manager.state.get("verified_at") is None
    assert not any(url.endswith("/enablement") for _, url, _ in amazon.calls)


def test_failed_import_not_enabled(deployment):
    manager, amazon = deployment
    amazon.import_status = "FAILED"
    with pytest.raises(DeploymentError, match="package import failed"):
        deploy(manager)
    assert manager.state.get("phase") != "complete"


def test_apl_deployment_notice_survives_failed_import(deployment):
    manager, amazon = deployment
    manager.update(deployed_settings={**settings(), "apl": False})
    amazon.import_status = "FAILED"
    with pytest.raises(DeploymentError, match="package import failed"):
        deploy(manager)
    assert manager.public_status()["apl_deployment_needed"]

    amazon.import_status = "SUCCEEDED"
    manager.finish()
    assert not manager.public_status()["apl_deployment_needed"]


def test_restart_can_resume_accepted_import(deployment):
    manager, amazon = deployment
    manager.prepare("vendor", SKILL, False)
    review = manager.state["review"]
    manager.update(
        phase="running",
        vendor_id="vendor",
        skill_id=SKILL,
        deployed_settings=review["settings"],
        import_path="/v1/skills/imports/import-1",
        import_unknown=True,
    )
    amazon.files, _, _ = configure_package(
        amazon.files, "skill-package/skill.json", settings(), True
    )
    recovered = DeploymentManager(manager.path, amazon)
    assert recovered.state["phase"] == "interrupted"
    assert recovered.public_status()["can_resume"]
    recovered.update(expected_package=package_fingerprint(amazon.files))
    recovered.finish()
    assert recovered.state["phase"] == "complete"
    assert not recovered.state["import_unknown"]
    assert amazon.created == 0


def test_create_timeout_is_ambiguous_and_blocks_recreation(deployment):
    manager, amazon = deployment
    original = amazon.request

    def request(method, url, **kwargs):
        if method == "POST" and url == API + "/v1/skills":
            raise requests.Timeout("secret must not be displayed")
        return original(method, url, **kwargs)

    amazon.request = request
    with pytest.raises(DeploymentError, match="timed out"):
        deploy(manager, create=True)
    recovered = DeploymentManager(manager.path, amazon)
    with pytest.raises(DeploymentError, match="uncertain"):
        recovered.prepare("vendor", "", True)
    assert recovered.state["creation_unknown"]


def test_refresh_and_no_secret_status(deployment):
    manager, amazon = deployment
    manager.update(
        tokens={"access_token": "old", "refresh_token": "private-refresh", "expires": 0}
    )
    manager.accounts()
    assert amazon.calls[0][0] == "TOKEN"
    public = json.dumps(manager.public_status())
    assert "private-" not in public
    assert manager.path.stat().st_mode & 0o777 == 0o600


def test_refresh_rejection_requires_reconnect(deployment):
    manager, amazon = deployment
    manager.state["tokens"]["expires"] = 0
    amazon.post = lambda *args, **kwargs: Response(status=400)
    with pytest.raises(DeploymentError, match="reconnection"):
        manager.accounts()
    assert not manager.public_status()["connected"]


def test_configuration_change_invalidates_connection(deployment, monkeypatch):
    manager, _amazon = deployment
    monkeypatch.setenv("LWA_CLIENT_ID", "another")
    assert not manager.public_status()["connected"]
    with pytest.raises(DeploymentError, match="Connect Amazon"):
        manager.accounts()


def test_review_detects_amazon_concurrent_changes(deployment):
    manager, amazon = deployment
    manager.prepare("vendor", SKILL, False)
    amazon.files["skill-package/assets/new.txt"] = b"added after review"
    with pytest.raises(DeploymentError, match="changed in Amazon"):
        manager.deploy(manager.state["review"]["id"])
    assert not amazon.imported


def test_expired_review_and_settings_changes(deployment, monkeypatch):
    manager, _ = deployment
    manager.prepare("vendor", SKILL, False)
    manager.state["review"]["expires"] = 0
    with pytest.raises(DeploymentError, match="expired"):
        manager.deploy(manager.state["review"]["id"])
    manager.prepare("vendor", SKILL, False)
    monkeypatch.setenv("SKILL_CERTIFICATE_TYPE", "Wildcard")
    with pytest.raises(DeploymentError, match="settings changed"):
        manager.deploy(manager.state["review"]["id"])


@pytest.mark.parametrize("certificate", ["Wildcard", "Trusted"])
def test_certificate_follows_options(deployment, monkeypatch, certificate):
    manager, _ = deployment
    monkeypatch.setenv("SKILL_CERTIFICATE_TYPE", certificate)
    manager.update(client_key=config_key())
    deploy(manager)
    assert manager.state["deployed_settings"]["certificate"] == certificate


@pytest.mark.parametrize("apl", ["true", "false"])
def test_apl_is_local_runtime_setting_and_manifest_always_declares_it(
    deployment, monkeypatch, apl
):
    manager, amazon = deployment
    monkeypatch.setenv("ENABLE_APL", apl)
    expected = settings()
    assert "apl" not in expected
    manager.prepare("vendor", SKILL, False)
    # Toggling APL after a review must not invalidate the approved deployment.
    monkeypatch.setenv("ENABLE_APL", "false" if apl == "true" else "true")
    assert settings() == expected
    manager.deploy(manager.state["review"]["id"])
    assert "apl" not in manager.state["deployed_settings"]
    manifest = json.loads(amazon.files["skill-package/skill.json"])["manifest"]
    interfaces = {
        item["type"]: item for item in manifest["apis"]["custom"]["interfaces"]
    }
    assert "AUDIO_PLAYER" in interfaces
    assert "ALEXA_PRESENTATION_APL" in interfaces
    assert interfaces["ALEXA_PRESENTATION_APL"]["supportedViewports"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("LOCALE", "../en-GB"),
        ("SKILL_HOSTNAME", "http://alexa.example.com"),
        ("SKILL_HOSTNAME", "https://user:secret@example.com"),
        ("SKILL_HOSTNAME", "https://example.com:5000"),
        ("SKILL_CERTIFICATE_TYPE", "SelfSigned"),
    ],
)
def test_invalid_settings_rejected(deployment, monkeypatch, field, value):
    monkeypatch.setenv(field, value)
    with pytest.raises((DeploymentError, ValueError)):
        settings()


def test_oauth_state_single_use_expiry_and_browser_binding(deployment):
    manager, _ = deployment
    url = manager.authorize("browser")
    state1 = parse_qs(urlparse(url).query)["state"][0]
    assert "private-client-secret" not in url
    manager.callback(state1, "browser", "private-code")
    with pytest.raises(DeploymentError, match="expired"):
        manager.callback(state1, "browser", "private-code")
    # A new authorize must wait for the code to be consumed or expired.
    # The first flow is already complete (callback did it), so a new authorize succeeds.
    url = manager.authorize("browser")
    state2 = parse_qs(urlparse(url).query)["state"][0]
    assert "private-client-secret" not in url
    assert state2 != state1
    # Old state (state1) is now invalid; accept_callback should fail.
    with pytest.raises(DeploymentError, match="expired"):
        manager.accept_callback(state1, "private-code")
    # New state (state2) works for accept_callback.
    manager.accept_callback(state2, "private-code")
    # Browser nonce binding: complete_authorization rejects wrong browser.
    with pytest.raises(DeploymentError, match="did not match this browser"):
        manager.complete_authorization("other")
    # After expiry, a new authorize creates a fresh flow that works.
    manager.state["oauth"]["expires"] = 0
    url = manager.authorize("browser")
    state3 = parse_qs(urlparse(url).query)["state"][0]
    manager.callback(state3, "browser", "private-code")
    # The new flow completed successfully.
    assert manager.state.get("oauth", {}).get("code") is None  # consumed
    assert manager.public_status()["connected"] or manager.state.get("tokens")


def test_setup_routes_auth_csrf_callback(deployment, client):
    from app import app

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    assert client.get("/setup/status").status_code == 401
    response = client.get("/setup", headers=AUTH)
    assert response.status_code == 302
    # The deployment fixture saves settings via env and connects Amazon, so
    # the wizard resumes at the first incomplete step: skill selection.
    assert response.headers["Location"].endswith("/setup/step/3")
    assert client.post("/setup/preview", headers=AUTH, json={}).status_code == 403
    status = client.get("/setup/status", headers=AUTH, base_url=BASE_URL).json
    headers = {**AUTH, "X-CSRF-Token": status["csrf"]}
    response = client.post(
        "/setup/oauth/start", headers=headers, json={}, base_url=BASE_URL
    )
    assert response.status_code == 200
    state = parse_qs(urlparse(response.json["url"]).query)["state"][0]
    response = client.get(
        "/setup/oauth/callback",
        query_string={"state": state, "code": "private-code"},
        headers=AUTH,
        base_url=BASE_URL,
    )
    assert response.status_code == 200
    assert client.get("/setup/status", headers=AUTH, base_url=BASE_URL).json[
        "oauth_ready"
    ]
    assert (
        client.post(
            "/setup/oauth/finish", headers=headers, json={}, base_url=BASE_URL
        ).status_code
        == 200
    )
    assert response.headers["Referrer-Policy"] == "no-referrer"
    assert (
        client.get(
            "/setup/oauth/callback",
            query_string={"state": state, "code": "private-code"},
            headers=AUTH,
            base_url=BASE_URL,
        ).status_code
        == 400
    )


def _start_connect(client):
    status = client.get("/setup/status", headers=AUTH).json
    return client.post(
        "/setup/oauth/start",
        headers={**AUTH, "X-CSRF-Token": status["csrf"]},
        json={},
    )


def test_connect_starts_when_the_public_callback_reaches_the_add_on(
    deployment, client, monkeypatch
):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager
    # Bounded lookup returns a public address.
    monkeypatch.setattr(
        "skill_deployment._resolved_addresses",
        lambda h: {__import__("ipaddress").ip_address("93.184.216.34")},
    )
    # Probe response with the dedicated marker.
    import requests

    class ProbeResponse:
        status_code = 400

        def iter_content(self, chunk_size):
            yield b'{"error": "Sign-in expired or was already returned. Connect Amazon again.", "probe": "ma-callback-probe"}'

    def probe_get(*args, **kwargs):
        return ProbeResponse()

    monkeypatch.setattr(requests.Session, "get", probe_get)
    response = _start_connect(client)
    assert response.status_code == 200
    assert response.json["callback_verified"] is True
    assert not response.json["callback_warning"]
    assert manager.state.get("oauth")


def test_connect_refuses_nabu_casa_callback_host(deployment, client, monkeypatch):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager
    monkeypatch.setenv("SKILL_HOSTNAME", "https://example.ui.nabu.casa/ma-alexa-skill/")
    response = _start_connect(client)
    assert response.status_code == 400
    assert "Nabu Casa" in response.json["error"]
    assert "/ma-alexa-skill/" in response.json["error"]
    # Refused outright: no probe, no pending sign-in (issue #92).
    assert not manager.state.get("oauth")


@pytest.mark.parametrize(
    "status,expected_hint",
    [
        (404, "browser's path could differ"),
        (302, "browser's path could differ"),
        (401, "source-dependent denial"),
    ],
)
def test_connect_proceeds_with_warning_on_non_add_on_responses(
    deployment, client, monkeypatch, status, expected_hint
):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager
    monkeypatch.setattr(
        "skill_deployment._resolved_addresses",
        lambda h: {__import__("ipaddress").ip_address("93.184.216.34")},
    )
    import requests

    class WrongResponse:
        status_code = status

        def iter_content(self, chunk_size):
            yield b"{}"

    def wrong_get(*args, **kwargs):
        return WrongResponse()

    monkeypatch.setattr(requests.Session, "get", wrong_get)
    # Non-add-on responses from a public address are now treated as
    # inconclusive (requester-dependent denials / split-horizon). Sign-in
    # proceeds with a warning instead of blocking.
    response = _start_connect(client)
    assert response.status_code == 200
    assert response.json["callback_verified"] is False
    assert expected_hint in response.json["callback_warning"]
    assert manager.state.get("oauth")


def test_connect_proceeds_when_the_callback_host_is_not_publicly_resolved(
    deployment, client, monkeypatch
):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager
    # Private addresses only -> inconclusive, proceed with warning.
    monkeypatch.setattr(
        "skill_deployment._resolved_addresses",
        lambda h: {__import__("ipaddress").ip_address("10.0.0.5")},
    )
    response = _start_connect(client)
    assert response.status_code == 200
    assert response.json["callback_verified"] is False
    assert (
        "verify that the public callback URL routes back here"
        in (response.json["callback_warning"])
    )
    assert manager.state.get("oauth")


@pytest.mark.parametrize("publicly_resolved", [True, False])
def test_connect_tls_failure_blocks_only_for_a_publicly_resolved_host(
    deployment, client, monkeypatch, publicly_resolved
):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager

    def bad_certificate(*args, **kwargs):
        raise requests.exceptions.SSLError("certificate verify failed")

    if publicly_resolved:
        monkeypatch.setattr(
            "skill_deployment._resolved_addresses",
            lambda h: {__import__("ipaddress").ip_address("93.184.216.34")},
        )
    else:
        monkeypatch.setattr(
            "skill_deployment._resolved_addresses",
            lambda h: {__import__("ipaddress").ip_address("10.0.0.5")},
        )
    import requests

    monkeypatch.setattr(requests.Session, "get", bad_certificate)
    response = _start_connect(client)
    if publicly_resolved:
        # A broken certificate on the public hostname is what the browser
        # hits on Amazon's return, so sign-in must not start.
        assert response.status_code == 400
        assert "valid certificate" in response.json["error"]
        assert not manager.state.get("oauth")
    else:
        assert response.status_code == 200
        assert response.json["callback_warning"]
        assert manager.state.get("oauth")


def test_connect_proceeds_when_the_callback_probe_cannot_connect(
    deployment, client, monkeypatch
):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager

    def unreachable(*args, **kwargs):
        raise requests.exceptions.ConnectionError("no route to host")

    import requests

    monkeypatch.setattr(
        "skill_deployment._resolved_addresses",
        lambda h: {__import__("ipaddress").ip_address("93.184.216.34")},
    )
    monkeypatch.setattr(requests.Session, "get", unreachable)
    # From inside the container a transport failure says nothing about the
    # browser's or Amazon's path (hairpin/split-horizon setups), so it must
    # not block the sign-in — but the inconclusive result stays visible.
    response = _start_connect(client)
    assert response.status_code == 200
    assert response.json["callback_verified"] is False
    assert response.json["callback_warning"]
    assert manager.state.get("oauth")


def test_setup_wizard_step_pages_render(client, deployment):
    from app import app

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    for number in (1, 2, 3, 4):
        response = client.get(f"/setup/step/{number}", headers=AUTH)
        assert response.status_code == 200
        body = response.get_data(as_text=True)
        assert "Setup steps" in body
        assert "__NAV__" not in body
        assert body.count('aria-current="step"') == 1
    assert client.get("/setup/step/0", headers=AUTH).status_code == 404
    assert client.get("/setup/step/5", headers=AUTH).status_code == 404
    assert client.get("/setup/step/x", headers=AUTH).status_code == 404


def test_setup_skill_endpoint_field_lives_before_the_callback_step(client, deployment):
    """The callback URL on step 2 is derived from the skill endpoint, so the
    endpoint field must be editable on step 1 — never only on step 3."""
    from app import app

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    step1 = client.get("/setup/step/1", headers=AUTH).get_data(as_text=True)
    step2 = client.get("/setup/step/2", headers=AUTH).get_data(as_text=True)
    step3 = client.get("/setup/step/3", headers=AUTH).get_data(as_text=True)
    assert 'id="skill_hostname"' in step1
    assert "callback URL above is correct" in step2
    # Step 3 must not collect it: a later save would silently override the
    # endpoint the user picked on step 1 after they copied the callback URL.
    assert 'id="skill_hostname"' not in step3


def test_setup_readiness_banners_render(client, deployment):
    from app import app

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    # Connected Amazon -> step 2 readiness banner.
    body = client.get("/setup/step/2", headers=AUTH).get_data(as_text=True)
    assert "Amazon account connected" in body
    # A prepared review that is not yet deployed -> step 4 banner.
    manager.prepare("vendor", SKILL, False)
    body = client.get("/setup/step/4", headers=AUTH).get_data(as_text=True)
    assert "Ready for your review" in body
    # After a deploy the review is consumed and the banner is gone.
    deploy(manager)
    body = client.get("/setup/step/4", headers=AUTH).get_data(as_text=True)
    assert "Ready for your review" not in body


def test_wizard_steps_track_prepare_and_deploy_lifecycle(deployment, client):
    from app import app

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    manager.prepare("vendor", SKILL, False)
    landing = client.get("/setup", headers=AUTH)
    assert landing.status_code == 302
    # The prepared review waits on step 4 even before a skill is deployed.
    assert landing.headers["Location"].endswith("/setup/step/4")
    deploy(manager)
    page = client.get("/setup/step/4", headers=AUTH).get_data(as_text=True)
    # Step 4 stays green after deploy consumes the review.
    assert 'class="ma-stepnum done" data-badge="4"' in page


def test_first_incomplete_step_prefers_earliest_gap():
    from skill_deployment import _first_incomplete_step

    assert _first_incomplete_step({1: False, 2: True, 3: True, 4: True}) == 1
    assert _first_incomplete_step({1: True, 2: False, 3: True, 4: True}) == 2
    assert _first_incomplete_step({1: True, 2: True, 3: False, 4: True}) == 3
    assert _first_incomplete_step({1: True, 2: True, 3: True, 4: False}) == 4
    assert _first_incomplete_step({1: True, 2: True, 3: True, 4: True}) == 4


def test_setup_requires_credentials_outside_ingress(deployment, client, monkeypatch):
    status = client.get("/setup/status", headers=AUTH).json
    headers = {**AUTH, "X-CSRF-Token": status["csrf"]}
    assert (
        client.post("/setup/oauth/start", headers=headers, json={}).status_code == 200
    )
    monkeypatch.delenv("APP_USERNAME")
    monkeypatch.delenv("APP_PASSWORD")
    assert client.get("/setup/status").status_code == 403


def test_zip_path_traversal_and_storage_redirects_rejected(deployment):
    manager, _ = deployment
    traversal_package = pack({"../skill.json": b"{}"})
    with pytest.raises(DeploymentError, match="unsafe"):
        unpack_package(traversal_package)
    for url in [
        "http://bucket.s3.amazonaws.com/file",
        "https://localhost/file",
        "https://bucket.s3.amazonaws.com.evil/file",
    ]:
        with pytest.raises(DeploymentError, match="unexpected"):
            manager.transfer("GET", url)


def test_background_errors_are_sanitized(deployment):
    manager, _ = deployment

    def bad():
        raise ValueError("private-client-secret")

    manager.start_job("preparing", bad)
    manager.thread.join(2)
    assert manager.state["phase"] == "failed"
    assert "private-" not in manager.state["message"]


def test_oauth_callback_codes_removed_from_werkzeug_logs(client):
    import logging

    from app import _CallbackLogFilter

    record = logging.LogRecord(
        "werkzeug",
        logging.INFO,
        "",
        1,
        "%s",
        ("GET /setup/oauth/callback?code=private-code&state=private-state HTTP/1.1",),
        None,
    )
    _CallbackLogFilter().filter(record)
    assert "private-" not in record.getMessage()
    assert "/setup/oauth/callback HTTP/1.1" in record.getMessage()


def test_rejected_access_token_refreshes_once(deployment):
    manager, amazon = deployment
    original = amazon.request
    rejected = False

    def request(method, url, **kwargs):
        nonlocal rejected
        if not rejected:
            rejected = True
            return Response(status=401)
        return original(method, url, **kwargs)

    amazon.request = request
    assert manager.accounts()[0]["id"] == "vendor"
    assert sum(method == "TOKEN" for method, _, _ in amazon.calls) == 1


def test_package_at_root_and_bundled_invocation(deployment):
    files = {"skill.json": (APP_DIR / "skill.json").read_bytes()}
    prepared, _, invocation = configure_package(files, "skill.json", settings(), False)
    assert "interactionModels/custom/en-GB.json" in prepared
    assert invocation == "music assistant"


def test_new_skill_keeps_localized_example_phrases(deployment, monkeypatch):
    monkeypatch.setenv("LOCALE", "de-DE")
    files = {
        "skill.json": (APP_DIR / "skill.json").read_bytes(),
        "interactionModels/custom/de-DE.json": b"{}",
    }
    prepared, manifest, _ = configure_package(files, "skill.json", settings(), False)
    entry = manifest["publishingInformation"]["locales"]["de-DE"]
    phrases = entry["examplePhrases"]
    assert all("music assistant" in phrase for phrase in phrases)
    assert "Alexa, öffne music assistant" in phrases
    assert "Alexa, sag music assistant spiele audio" in phrases
    model = json.loads(prepared["interactionModels/custom/de-DE.json"])
    samples = next(
        intent["samples"]
        for intent in model["interactionModel"]["languageModel"]["intents"]
        if intent["name"] == "PlayAudio"
    )
    assert "spiele audio" in samples


def test_corrupt_uploaded_model_cannot_report_success(deployment):
    manager, amazon = deployment
    original = amazon.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/imports"):
            model = json.loads(
                amazon.files["skill-package/interactionModels/custom/en-GB.json"]
            )
            model["interactionModel"]["languageModel"]["invocationName"] = (
                "unexpected name"
            )
            amazon.files["skill-package/interactionModels/custom/en-GB.json"] = (
                json.dumps(model).encode()
            )
        return response

    amazon.request = request
    with pytest.raises(DeploymentError, match="differs from the approved"):
        deploy(manager)
    assert manager.state.get("verified_at") is None
    assert not any(url.endswith("/enablement") for _, url, _ in amazon.calls)


def test_package_mismatch_reports_files_and_json_paths():
    approved = {
        "skill-package/skill.json": json.dumps(
            {
                "manifest": {
                    "apis": {
                        "custom": {
                            "endpoint": {
                                "uri": "https://alexa.example.com",
                                "sslCertificateType": "Trusted",
                            }
                        }
                    }
                }
            }
        ).encode(),
        "skill-package/assets/icon.png": b"\x89PNG-old",
        "skill-package/only-approved.txt": b"goodbye",
    }
    actual = {
        "skill-package/skill.json": json.dumps(
            {
                "manifest": {
                    "apis": {
                        "custom": {
                            "endpoint": {
                                "uri": "https://other.example.com",
                                "sslCertificateType": "Trusted",
                            },
                            "regions": {"EU": {}},
                        }
                    }
                }
            }
        ).encode(),
        "skill-package/assets/icon.png": b"\x89PNG-new",
        "skill-package/only-amazon.txt": b"hello",
    }
    report = package_mismatch(approved, actual)
    assert report["skill-package/only-approved.txt"] == [
        "file missing from Amazon's export"
    ]
    assert report["skill-package/only-amazon.txt"] == [
        "file exists only in Amazon's export"
    ]
    assert report["skill-package/assets/icon.png"] == ["file bytes differ"]
    assert (
        "manifest.apis.custom.endpoint.uri: value differs"
        in report["skill-package/skill.json"]
    )
    assert (
        "manifest.apis.custom.regions (added by Amazon)"
        in report["skill-package/skill.json"]
    )
    # Only paths are reported; package values must never leak into the report.
    assert "example.com" not in json.dumps(report)


def test_package_mismatch_is_empty_for_identical_packages():
    files = {"skill-package/skill.json": b'{"manifest": {}}', "keep.bin": b"\x00"}
    assert package_mismatch(files, copy.deepcopy(files)) == {}


def test_package_mismatch_skips_json_that_only_differs_in_formatting():
    # Amazon may re-serialize JSON without changing it semantically; the
    # fingerprint ignores that, so the report must too — otherwise a merely
    # reformatted file that sorts first crowds the real difference out of
    # the truncated error summary.
    approved = {
        "skill-package/interactionModels/custom/de-DE.json": json.dumps(
            {
                "interactionModel": {
                    "languageModel": {"invocationName": "mein radio", "types": []}
                }
            },
            sort_keys=True,
        ).encode(),
        "skill-package/skill.json": b'{"manifest": {"version": 1}}',
    }
    actual = {
        "skill-package/interactionModels/custom/de-DE.json": (
            b'{\n  "interactionModel": {\n    "languageModel": {\n'
            b'      "types": [],\n      "invocationName": "mein radio"\n'
            b"    }\n  }\n}"
        ),
        "skill-package/skill.json": b'{"manifest": {"version": 2}}',
    }
    report = package_mismatch(approved, actual)
    assert list(report) == ["skill-package/skill.json"]
    assert report["skill-package/skill.json"] == ["manifest.version: value differs"]


def test_package_comparison_normalizes_materialized_icon_uris():
    def manifest(small, large, name="Music Assistant"):
        return json.dumps(
            {
                "manifest": {
                    "publishingInformation": {
                        "locales": {
                            "en-GB": {
                                "name": name,
                                "smallIconUri": small,
                                "largeIconUri": large,
                            }
                        }
                    }
                }
            }
        ).encode()

    ours = manifest(
        "https://raw.githubusercontent.com/timlaing/music-assistant-alexa-skill"
        "/main/assets/icons/ma_108x108.png",
        "https://raw.githubusercontent.com/timlaing/music-assistant-alexa-skill"
        "/main/assets/icons/ma_512x512.png",
    )
    materialized = manifest(
        "file://assets/images/en-GB_smallIconUri.png",
        "file://assets/images/en-GB_largeIconUri.png",
    )
    approved = {"skill-package/skill.json": ours}
    exported = {"skill-package/skill.json": materialized}
    # Amazon's materialization of the same artwork is never a difference.
    assert package_fingerprint(approved) == package_fingerprint(exported)
    assert package_mismatch(approved, exported) == {}
    # Any other difference in the same file still counts.
    changed = {
        "skill-package/skill.json": manifest(
            "file://assets/images/en-GB_smallIconUri.png",
            "file://assets/images/en-GB_largeIconUri.png",
            name="Something Else",
        )
    }
    assert package_fingerprint(approved) != package_fingerprint(changed)
    assert package_mismatch(approved, changed) == {
        "skill-package/skill.json": [
            "manifest.publishingInformation.locales.en-GB.name: value differs"
        ]
    }
    # Icon values outside the recognized forms keep failing validation: a
    # foreign URL is never equal to the configured artwork.
    foreign = {
        "skill-package/skill.json": manifest(
            "https://evil.example/icon.png",
            "file://assets/images/en-GB_largeIconUri.png",
        )
    }
    assert package_fingerprint(approved) != package_fingerprint(foreign)
    assert package_mismatch(approved, foreign) == {
        "skill-package/skill.json": [
            "manifest.publishingInformation.locales.en-GB.smallIconUri: value differs"
        ]
    }
    # Nor is another locale's materialized artwork accepted in its place.
    cross_locale = {
        "skill-package/skill.json": manifest(
            "https://raw.githubusercontent.com/timlaing/music-assistant-alexa-skill"
            "/main/assets/icons/ma_108x108.png",
            "file://assets/images/es-ES_largeIconUri.png",
        )
    }
    assert package_mismatch(approved, cross_locale) == {
        "skill-package/skill.json": [
            "manifest.publishingInformation.locales.en-GB.largeIconUri: value differs"
        ]
    }


def test_store_icon_assets_adopts_only_icon_artwork():
    approved = {
        "skill.json": b"{}",
        "assets/images/en-GB_smallIconUri.png": b"stale artwork",
        "assets/images/en-GB_largeIconUri.png": b"about to vanish",
        "lambda/py/lambda_function.py": b"def handler(): pass",
    }
    actual = {
        "skill.json": b"{}",
        "assets/images/en-GB_smallIconUri.png": b"re-encoded artwork",
        "assets/images/en-GB_largeIconUri.png": b"materialized artwork",
        "assets/images/en-US_smallIconUri.png": b"newly materialized",
        "lambda/py/lambda_function.py": b"def handler(): pass",
    }
    stored = store_icon_assets(approved, actual)
    assert stored == [
        "assets/images/en-GB_largeIconUri.png",
        "assets/images/en-GB_smallIconUri.png",
        "assets/images/en-US_smallIconUri.png",
    ]
    assert approved["assets/images/en-GB_smallIconUri.png"] == b"re-encoded artwork"
    assert approved["assets/images/en-GB_largeIconUri.png"] == b"materialized artwork"
    assert approved["assets/images/en-US_smallIconUri.png"] == b"newly materialized"
    # Non-artwork members are never touched, and equal bytes store nothing.
    assert approved["skill.json"] == b"{}"
    assert approved["lambda/py/lambda_function.py"] == b"def handler(): pass"
    assert store_icon_assets(approved, actual) == []
    # Artwork Amazon no longer exports is adopted as a removal.
    del actual["assets/images/en-GB_largeIconUri.png"]
    assert store_icon_assets(approved, actual) == [
        "assets/images/en-GB_largeIconUri.png"
    ]
    assert "assets/images/en-GB_largeIconUri.png" not in approved


def test_mismatch_names_the_differing_file_and_path_and_clears_on_resume(deployment):
    manager, amazon = deployment
    original = amazon.request
    stolen = {}

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/imports"):
            stolen.setdefault("manifest", amazon.files["skill-package/skill.json"])
            manifest = json.loads(amazon.files["skill-package/skill.json"])
            locale = manifest["manifest"]["publishingInformation"]["locales"]["en-GB"]
            locale["summary"] = "changed by Amazon"
            amazon.files["skill-package/skill.json"] = json.dumps(manifest).encode()
        return response

    amazon.request = request
    with pytest.raises(DeploymentError, match="differs from the approved") as failure:
        deploy(manager)
    message = str(failure.value)
    assert "skill-package/skill.json" in message
    assert "publishingInformation.locales.en-GB.summary" in message
    report = manager.state["package_mismatch"]
    assert list(report) == ["skill-package/skill.json"]
    assert report["skill-package/skill.json"] == [
        "manifest.publishingInformation.locales.en-GB.summary: value differs"
    ]
    assert manager.public_status()["package_mismatch"] == report
    assert not any(url.endswith("/enablement") for _, url, _ in amazon.calls)
    # Removing the cause and resuming verifies the package and clears the report.
    amazon.request = original
    amazon.files["skill-package/skill.json"] = stolen["manifest"]
    manager.finish()
    assert manager.state["phase"] == "complete"
    assert manager.state["package_mismatch"] is None
    assert manager.public_status()["package_mismatch"] is None


def test_real_deployment_round_trips_every_bundled_locale_then_reverts(
    deployment, monkeypatch
):
    manager, amazon = deployment
    locales = sorted(path.stem for path in (APP_DIR / "models").glob("*.json"))
    template_locales = json.loads((APP_DIR / "skill.json").read_text())["manifest"][
        "publishingInformation"
    ]["locales"]
    # Every bundled model needs a publishing entry and vice versa.
    assert set(locales) == set(template_locales)
    original = amazon.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/imports"):
            # Amazon's import build canonicalizes every locale's model to
            # include the slot type list, materializes each locale's icons
            # into assets/images/ and rewrites the manifest icon URIs to the
            # file:// form — exactly as observed against production.
            for name, content in list(amazon.files.items()):
                if "interactionModels" in name:
                    normalized = json.loads(content)
                    normalized["interactionModel"]["languageModel"].setdefault(
                        "types", []
                    )
                    amazon.files[name] = json.dumps(normalized).encode()
                elif name.endswith("skill.json"):
                    manifest = json.loads(content)
                    locales = manifest["manifest"]["publishingInformation"]["locales"]
                    for locale, entry in locales.items():
                        for key, size in (
                            ("smallIconUri", "small"),
                            ("largeIconUri", "large"),
                        ):
                            asset = f"assets/images/{locale}_{size}IconUri.png"
                            entry[key] = f"file://{asset}"
                            amazon.files[asset] = (
                                b"\x89PNG" + size.encode() + locale.encode()
                            )
                    amazon.files[name] = json.dumps(manifest).encode()
        return response

    amazon.request = request
    for locale in locales:
        monkeypatch.setenv("LOCALE", locale)
        manager.update(client_key=config_key())
        deploy(manager)
        assert manager.state["phase"] == "complete", locale
        assert manager.state.get("package_mismatch") is None, locale
        model = json.loads(
            amazon.files[f"skill-package/interactionModels/custom/{locale}.json"]
        )["interactionModel"]["languageModel"]
        assert model["invocationName"] == "music assistant", (
            f"{locale} must deploy the bundled invocation name"
        )
        assert "types" in model, f"{locale} must include the slot type list"
    # Revert to the default locale; the existing skill round-trips back cleanly.
    monkeypatch.setenv("LOCALE", "en-GB")
    manager.update(client_key=config_key())
    deploy(manager)
    assert manager.state["phase"] == "complete"
    assert manager.state.get("package_mismatch") is None
    model = json.loads(
        amazon.files["skill-package/interactionModels/custom/en-GB.json"]
    )["interactionModel"]["languageModel"]
    assert model["invocationName"] == "music assistant"


def test_deployment_clears_live_invocation_until_amazon_reconfirms(
    deployment, monkeypatch
):
    """The stale name must not survive the window before re-verification."""
    manager, _amazon = deployment
    deploy(manager)
    assert manager.state["live_invocation"] == "music assistant"
    verified_finish = manager.finish

    def interrupted():
        raise DeploymentError("interrupted before package verification")

    # Amazon accepts the new import, then the worker stops before
    # _verify_deployed_package() records the exported invocation: V12 must
    # report the live value as unknown rather than the previous name.
    monkeypatch.setattr(manager, "finish", interrupted)
    manager.prepare("vendor", SKILL, False)
    with pytest.raises(DeploymentError, match="interrupted"):
        manager.deploy(manager.state["review"]["id"])
    assert manager.state["deployed_settings"]["locale"] == "en-GB"
    assert manager.state["live_invocation"] is None

    # Resuming the deployment records what Amazon actually serves again.
    monkeypatch.setattr(manager, "finish", verified_finish)
    manager.finish()
    assert manager.state["live_invocation"] == "music assistant"


def test_deploy_stores_materialized_icons_on_first_import(deployment):
    manager, amazon = deployment
    original = amazon.request

    def request(method, url, **kwargs):
        response = original(method, url, **kwargs)
        if url.endswith("/imports"):
            # Production behavior, verified against the live service: Amazon
            # downloads the manifest's icon URLs, stores the artwork under
            # assets/images/<locale>_*IconUri.png and rewrites each locale's
            # icon URIs to the file:// form.
            manifest = json.loads(amazon.files["skill-package/skill.json"])
            locales = manifest["manifest"]["publishingInformation"]["locales"]
            for locale, entry in locales.items():
                for key, size in (("smallIconUri", "small"), ("largeIconUri", "large")):
                    asset = f"assets/images/{locale}_{size}IconUri.png"
                    entry[key] = f"file://{asset}"
                    amazon.files[asset] = b"\x89PNG-re-encoded-" + size.encode()
            amazon.files["skill-package/skill.json"] = json.dumps(manifest).encode()
        return response

    amazon.request = request
    manifest = json.loads(amazon.files["skill-package/skill.json"])
    locales = manifest["manifest"]["publishingInformation"]["locales"]
    deploy(manager)
    # The first import passes: Amazon's re-encoded artwork is stored into the
    # approved package instead of failing the byte comparison.
    assert manager.state["phase"] == "complete"
    assert manager.state.get("package_mismatch") is None
    assert manager.public_status()["package_mismatch"] is None
    stored = manager.state["assets_stored"]
    assert "assets/images/en-GB_smallIconUri.png" in stored
    assert "assets/images/en-GB_largeIconUri.png" in stored
    assert len(stored) == 2 * len(locales)
    approved = unpack_package(manager.package_path.read_bytes())[0]
    assert approved["assets/images/en-GB_smallIconUri.png"].startswith(b"\x89PNG")
    # A following cycle needs no adoption: the stored bytes already match.
    first_stored = list(manager.state["assets_stored"])
    deploy(manager)
    assert manager.state["phase"] == "complete"
    assert manager.state.get("package_mismatch") is None
    assert manager.state["assets_stored"] == first_stored


def test_routes_review_deploy_and_replay(deployment, client):
    from app import app

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager
    status = client.get("/setup/status", headers=AUTH).json
    headers = {**AUTH, "X-CSRF-Token": status["csrf"]}
    response = client.post(
        "/setup/preview",
        headers=headers,
        json={"vendor": "vendor", "skill": SKILL, "create": False},
    )
    assert response.status_code == 202
    manager.thread.join(2)
    status = client.get("/setup/status", headers=AUTH).json
    assert status["phase"] == "ready"
    review_id = status["review"]["id"]
    assert (
        client.post(
            "/setup/deploy", headers=headers, json={"review_id": review_id}
        ).status_code
        == 202
    )
    manager.thread.join(2)
    assert client.get("/setup/status", headers=AUTH).json["phase"] == "complete"
    assert (
        client.post(
            "/setup/deploy", headers=headers, json={"review_id": review_id}
        ).status_code
        == 202
    )
    manager.thread.join(2)
    assert manager.state["phase"] == "failed"
    assert amazon.created == 0


def test_active_import_prevents_another_preview(deployment):
    manager, amazon = deployment
    manager.update(import_path="/v1/skills/imports/import-1")
    amazon.import_status = "IN_PROGRESS"
    with pytest.raises(DeploymentError, match="still running"):
        manager.prepare("vendor", SKILL, False)


def test_shutdown_interrupts_api_calls_and_persists(deployment):
    manager, _ = deployment
    manager.update(phase="running")
    manager.stop()
    assert manager.state["phase"] == "interrupted"
    with pytest.raises(DeploymentError, match="shutdown"):
        manager.accounts()
    recovered = DeploymentManager(manager.path)
    assert recovered.state["phase"] == "interrupted"


@pytest.mark.parametrize(
    "field,value",
    [("LOCALE", "invalid"), ("SKILL_HOSTNAME", BASE_URL + "/?invalid=true")],
)
def test_status_preserves_connected_deployment_with_invalid_current_settings(
    deployment, client, monkeypatch, field, value
):
    from app import app

    manager, _ = deployment
    manager.update(
        phase="complete",
        deployed_settings=settings(),
        message="Previously verified deployment",
    )
    app.extensions["skill_deployment"] = manager
    monkeypatch.setenv(field, value)
    response = client.get("/status/ask", headers=AUTH)
    assert response.status_code == 200
    html = response.json["skill_ask_html"]
    # Invalid current settings must not break the fragment; the deployment
    # summary line is no longer part of the status page.
    assert "Amazon account" in html
    assert "Previously verified deployment" not in html
    assert "ASK check error" not in html


@pytest.mark.parametrize(
    "changes,invalidated",
    [
        # locale is now part of config_key -> fingerprint changes -> invalidated
        ({"locale": "es-ES"}, True),
        # ma_hostname not in config_key -> fingerprint unchanged -> not invalidated
        ({"ma_hostname": "https://other-streams.example.com"}, False),
        # skill_hostname with different prefix fails callback_url validation
        # but if it passed, callback path is same -> fingerprint unchanged
        ({"skill_hostname": BASE_URL + "/different-prefix/"}, False),
        # client_id in config_key -> fingerprint changes -> invalidated
        ({"lwa_client_id": "different-client"}, True),
        # client_secret NOT in config_key -> fingerprint unchanged -> not invalidated
        ({"lwa_client_secret": "different-secret"}, False),
        # skill_hostname with different domain changes callback URL -> fingerprint changes
        ({"skill_hostname": "https://different.example.com/ma-alexa-skill/"}, True),
    ],
)
def test_settings_save_only_invalidates_sign_in_when_oauth_config_changes(
    deployment, client, monkeypatch, changes, invalidated
):
    from app import app
    from test_ingress import gateway

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    csrf = gateway(client, "/setup/status").json["csrf"]
    response = gateway(
        client, "/setup/oauth/start", "post", headers={"X-CSRF-Token": csrf}, json={}
    )
    state = parse_qs(urlparse(response.json["url"]).query)["state"][0]
    manager.update(review={"id": "old-review"})
    current = gateway(client, "/setup/settings").json
    saved = gateway(
        client,
        "/setup/settings",
        "post",
        headers={"X-CSRF-Token": csrf},
        json={"revision": current["revision"], "values": changes},
    )
    assert saved.status_code == 200
    assert manager.state["review"] == (
        {"id": "old-review"} if "ma_hostname" in changes else None
    )
    if invalidated:
        with pytest.raises(DeploymentError, match="expired"):
            manager.accept_callback(state, "code")
    else:
        manager.accept_callback(state, "code")
        assert gateway(client, "/setup/status").json["oauth_ready"]
        assert (
            gateway(
                client,
                "/setup/oauth/finish",
                "post",
                headers={"X-CSRF-Token": csrf},
                json={},
            ).status_code
            == 200
        )


@pytest.mark.parametrize("failure", ["timeout", "invalid-id", "interruption"])
def test_ambiguous_import_is_durable_and_blocks_another_deployment(deployment, failure):
    manager, amazon = deployment
    manager.prepare("vendor", SKILL, False)
    review_id = manager.state["review"]["id"]
    original = amazon.request

    def lost_result(method, url, **kwargs):
        if method == "POST" and url.endswith("/imports"):
            # Durable uncertainty must precede the remote acceptance window.
            assert json.loads(manager.path.read_text())["import_unknown"] is True
            response = original(method, url, **kwargs)
            if failure == "timeout":
                raise requests.Timeout()
            if failure == "interruption":
                raise SystemExit()
            response.headers["Location"] = "https://unexpected.example.com/import"
            return response
        return original(method, url, **kwargs)

    amazon.request = lost_result
    with pytest.raises(SystemExit if failure == "interruption" else DeploymentError):
        manager.deploy(review_id)
    assert amazon.imported
    restored = DeploymentManager(manager.path, amazon)
    assert restored.state["import_unknown"]
    assert not restored.public_status()["can_resume"]
    assert "reconcile" in restored.public_status()["message"]
    before = len(amazon.calls)
    with pytest.raises(DeploymentError, match="Reconcile"):
        restored.prepare("vendor", SKILL, False)
    with pytest.raises(DeploymentError, match="Reconcile"):
        restored.deploy(review_id)
    assert len(amazon.calls) == before


def test_definitively_rejected_import_allows_new_review(deployment):
    manager, amazon = deployment
    original = amazon.request

    def rejected(method, url, **kwargs):
        if method == "POST" and url.endswith("/imports"):
            return Response(status=400)
        return original(method, url, **kwargs)

    amazon.request = rejected
    with pytest.raises(DeploymentError):
        deploy(manager)
    assert manager.state["import_unknown"] is False
    manager.prepare("vendor", SKILL, False)
    assert manager.state["phase"] == "ready"


@pytest.mark.parametrize("other_account", [True, False])
def test_resume_checks_original_vendor_and_skill_ownership(deployment, other_account):
    manager, amazon = deployment
    deploy(manager)
    manager.update(import_path="/v1/skills/imports/import-1", phase="interrupted")
    original = amazon.request

    def changed_connection(method, url, **kwargs):
        if url == API + "/v1/vendors" and other_account:
            return Response({"vendors": [{"id": "different-vendor", "name": "Other"}]})
        if url == API + "/v1/skills" and method == "GET" and not other_account:
            return Response({"skills": []})
        return original(method, url, **kwargs)

    amazon.request = changed_connection
    amazon.calls.clear()
    with pytest.raises(DeploymentError):
        manager.finish()
    assert manager.state["phase"] != "complete"
    assert not any(method == "PUT" for method, _, _ in amazon.calls)
    assert not any("/imports/" in url for _, url, _ in amazon.calls)


def uncertain_import(manager):
    manager.update(
        import_unknown=True,
        import_path=None,
        import_attempt_id="pending-attempt",
        vendor_id="vendor",
        skill_id=SKILL,
        phase="interrupted",
    )
    return {
        "attempt_id": "pending-attempt",
        "skill_id": SKILL,
        "result": "FAILED",
        "reference": "Amazon support confirmed this attempt finished",
        "confirmed": True,
    }


@pytest.mark.parametrize("result", ["SUCCEEDED", "FAILED", "NOT_ACCEPTED"])
def test_owner_reconciliation_records_terminal_result_before_clearing(
    deployment, client, monkeypatch, result
):
    from app import app
    from test_ingress import gateway

    manager, amazon = deployment
    app.extensions["skill_deployment"] = manager
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    payload = uncertain_import(manager)
    payload["result"] = result
    csrf = gateway(client, "/setup/status").json["csrf"]
    assert (
        client.post("/setup/reconcile-import", json=payload, headers=AUTH).status_code
        == 403
    )
    assert (
        gateway(client, "/setup/reconcile-import", "post", json=payload).status_code
        == 403
    )
    response = gateway(
        client,
        "/setup/reconcile-import",
        "post",
        json=payload,
        headers={"X-CSRF-Token": csrf},
    )
    assert response.status_code == 200
    saved = json.loads(manager.path.read_text())
    assert saved["import_unknown"] is False
    record = saved["import_reconciliations"][-1]
    assert record["result"] == result
    assert record["source"] == "owner_confirmed_with_amazon"
    assert record["attempt_id"] == "pending-attempt"
    assert record["skill_id"] == SKILL
    assert record["vendor_id"] == "vendor"
    assert record["recorded_at"] > 0
    assert record["reference"] == payload["reference"]
    assert saved["phase"] == "reconciled"
    assert saved["verified_at"] is None
    assert saved["review"] is None
    assert amazon.created == 0
    assert not amazon.imported
    manager.prepare("vendor", SKILL, False)
    assert manager.state["phase"] == "ready"


@pytest.mark.parametrize(
    "changes",
    [
        {"confirmed": False},
        {"confirmed": "true"},
        {"result": "IN_PROGRESS"},
        {"result": "UNKNOWN"},
        {"result": ""},
        {"reference": ""},
        {"reference": "bad\nreference"},
        {"skill_id": OTHER},
        {"attempt_id": "stale-attempt"},
    ],
)
def test_reconciliation_requires_explicit_current_amazon_confirmation(
    deployment, changes
):
    manager, _ = deployment
    payload = uncertain_import(manager)
    payload.update(changes)
    with pytest.raises(DeploymentError):
        manager.reconcile_import(payload)
    assert manager.state["import_unknown"] is True
    assert "import_reconciliations" not in manager.state


def test_reconciliation_blocks_busy_jobs_and_other_account(deployment):
    manager, amazon = deployment
    payload = uncertain_import(manager)
    manager.update(phase="running")
    with pytest.raises(DeploymentError, match="current operation"):
        manager.reconcile_import(payload)
    manager.update(phase="interrupted")
    original = amazon.request

    def other_vendor(method, url, **kwargs):
        if url == API + "/v1/vendors":
            return Response({"vendors": [{"id": "other-vendor"}]})
        return original(method, url, **kwargs)

    amazon.request = other_vendor
    with pytest.raises(DeploymentError):
        manager.reconcile_import(payload)
    assert manager.state["import_unknown"] is True


def test_failed_reconciliation_save_keeps_both_blocks(deployment, monkeypatch):
    import skill_deployment

    manager, _ = deployment
    payload = uncertain_import(manager)

    def failed_write(*_args):
        raise OSError("simulated persistence failure")

    monkeypatch.setattr(skill_deployment, "atomic_write", failed_write)
    with pytest.raises(DeploymentError, match="Could not record"):
        manager.reconcile_import(payload)
    assert manager.state["import_unknown"] is True
    assert json.loads(manager.path.read_text())["import_unknown"] is True
    assert "import_reconciliations" not in manager.state


def test_restart_gives_legacy_uncertain_import_a_stable_attempt_id(deployment):
    manager, amazon = deployment
    uncertain_import(manager)
    manager.state.pop("import_attempt_id")
    manager.save()
    restored = DeploymentManager(manager.path, amazon)
    attempt = restored.public_status()["import_attempt_id"]
    assert attempt
    assert (
        DeploymentManager(manager.path, amazon).public_status()["import_attempt_id"]
        == attempt
    )


def test_slow_reconciliation_leaves_status_and_settings_responsive(
    deployment, client, monkeypatch
):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    from app import app
    from test_ingress import gateway

    manager, _ = deployment
    app.extensions["skill_deployment"] = manager
    monkeypatch.setenv("HA_INGRESS_ENABLED", "true")
    payload = uncertain_import(manager)
    entered, release = threading.Event(), threading.Event()
    original = manager.skills

    def slow_listing(vendor):
        entered.set()
        assert release.wait(5)
        return original(vendor)

    monkeypatch.setattr(manager, "skills", slow_listing)

    def local_requests():
        csrf = gateway(client, "/setup/status").json["csrf"]
        current = gateway(client, "/setup/settings").json
        response = gateway(
            client,
            "/setup/settings",
            "post",
            headers={"X-CSRF-Token": csrf},
            json={
                "revision": current["revision"],
                "values": {"ma_hostname": "https://other-streams.example.com"},
            },
        )
        assert response.status_code == 200
        manager.public_status()

    with ThreadPoolExecutor(max_workers=2) as pool:
        worker = pool.submit(manager.reconcile_import, payload)
        try:
            assert entered.wait(2)
            # This must finish BEFORE releasing the simulated slow network call.
            pool.submit(local_requests).result(timeout=2)
        finally:
            release.set()
        worker.result(timeout=5)
    assert manager.state["import_unknown"] is False


@pytest.mark.parametrize(
    "change",
    [
        {"import_attempt_id": "different"},
        {"skill_id": OTHER},
        {"vendor_id": "other"},
        {"import_unknown": False},
        {"import_path": "/v1/skills/imports/import-2"},
        {"phase": "running"},
        {"client_key": "different"},
        {"tokens": {"refresh_token": "different"}},
    ],
)
def test_reconciliation_rechecks_snapshot_after_unlocked_ownership(
    deployment, monkeypatch, change
):
    manager, _ = deployment
    payload = uncertain_import(manager)
    original = manager.skills

    def changed_listing(vendor):
        result = original(vendor)
        manager.update(**change)
        return result

    monkeypatch.setattr(manager, "skills", changed_listing)
    with pytest.raises(DeploymentError, match="changed"):
        manager.reconcile_import(payload)
    assert "import_reconciliations" not in manager.state
    assert "import_reconciliations" not in json.loads(manager.path.read_text())


def test_reconciliation_rejects_changed_oauth_configuration_during_listing(
    deployment, monkeypatch
):
    manager, _ = deployment
    payload = uncertain_import(manager)
    original = manager.skills

    def changed_listing(vendor):
        result = original(vendor)
        monkeypatch.setenv("LWA_CLIENT_ID", "different-client")
        return result

    monkeypatch.setattr(manager, "skills", changed_listing)
    with pytest.raises(DeploymentError, match="connection changed"):
        manager.reconcile_import(payload)
    assert manager.state["import_unknown"] is True
    assert "import_reconciliations" not in manager.state


def test_file_certificate_uploaded_and_verified_before_enablement(
    deployment, monkeypatch
):
    from cryptography.hazmat.primitives import serialization
    from test_verification import certificate

    manager, amazon = deployment
    _, cert = certificate()
    pem = cert.public_bytes(serialization.Encoding.PEM).decode().strip()
    monkeypatch.setenv("SKILL_CERTIFICATE_TYPE", "SelfSigned")
    monkeypatch.setenv("SKILL_CERTIFICATE_PEM", pem)
    manager.update(client_key=config_key())
    deploy(manager)
    assert amazon.certificates == {
        "sslCertificate": pem,
        "regions": {"EU": {"sslCertificate": pem}},
    }
    calls = [(method, url) for method, url, _ in amazon.calls]
    assert calls.index(
        ("GET", API + f"/v1/skills/{SKILL}/sslCertificateSets/~latest")
    ) < calls.index(("PUT", API + f"/v1/skills/{SKILL}/stages/development/enablement"))


def test_unconfirmed_file_certificate_blocks_enablement(deployment, monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from test_verification import certificate

    manager, amazon = deployment
    _, cert = certificate()
    monkeypatch.setenv("SKILL_CERTIFICATE_TYPE", "SelfSigned")
    monkeypatch.setenv(
        "SKILL_CERTIFICATE_PEM", cert.public_bytes(serialization.Encoding.PEM).decode()
    )
    manager.update(client_key=config_key())
    original = amazon.request

    def wrong_certificate(method, url, **kwargs):
        if method == "GET" and url.endswith("/sslCertificateSets/~latest"):
            return Response({"sslCertificate": "wrong"})
        return original(method, url, **kwargs)

    monkeypatch.setattr(amazon, "request", wrong_certificate)
    with pytest.raises(
        DeploymentError, match="did not confirm the uploaded certificate"
    ):
        deploy(manager)
    assert not any(url.endswith("/enablement") for _, url, _ in amazon.calls)


def test_deployed_skill_uses_maintained_addon_icons(deployment):
    manager, amazon = deployment
    deploy(manager)
    manifest = json.loads(amazon.files["skill-package/skill.json"])["manifest"]
    for locale in manifest["publishingInformation"]["locales"].values():
        assert (
            locale["smallIconUri"]
            == "https://raw.githubusercontent.com/timlaing/music-assistant-alexa-skill/main/assets/icons/ma_108x108.png"
        )
        assert (
            locale["largeIconUri"]
            == "https://raw.githubusercontent.com/timlaing/music-assistant-alexa-skill/main/assets/icons/ma_512x512.png"
        )


def test_build_can_finish_after_package_import(deployment, monkeypatch):
    manager, amazon = deployment
    amazon.model_status = "IN_PROGRESS"
    monkeypatch.setattr(
        manager, "pause", lambda seconds: setattr(amazon, "model_status", "SUCCEEDED")
    )
    deploy(manager)
    assert manager.state["phase"] == "complete"


def test_missing_legacy_build_status_uses_verified_import_and_export(deployment):
    manager, amazon = deployment
    amazon.model_status = None
    deploy(manager)
    assert manager.state["phase"] == "complete"
    assert any("/exports" in url for _, url, _ in amazon.calls)


def test_verified_deployment_saves_skill_restriction(deployment):
    import private_access

    manager, _amazon = deployment
    deploy(manager)
    path = private_access.access_path(manager.path)
    assert json.loads(path.read_text()) == {"skill_id": SKILL}


def test_oauth_tokens_stored_with_slow_kdf(deployment):
    import hashlib

    from skill_deployment import token_digest

    manager, _ = deployment
    url = manager.authorize("browser-nonce")
    state = parse_qs(urlparse(url).query)["state"][0]
    pending = manager.state["oauth"]
    assert pending["state"] != state
    assert pending["state"] != hashlib.sha256(state.encode()).hexdigest()
    assert pending["state"] == token_digest(state)
    assert pending["browser"] == token_digest("browser-nonce")
    assert pending["browser"] != hashlib.sha256(b"browser-nonce").hexdigest()


def test_public_client_id_read_without_secret_classification(monkeypatch, tmp_path):
    from env_secrets import get_env_value

    monkeypatch.setattr(
        "env_secrets.get_setting", lambda name: os.environ.get(name, "")
    )
    monkeypatch.delenv("LWA_CLIENT_ID", raising=False)
    assert get_env_value("LWA_CLIENT_ID") is None
    monkeypatch.setenv("LWA_CLIENT_ID", "env-client-id")
    assert get_env_value("LWA_CLIENT_ID") == "env-client-id"
    secret_file = tmp_path / "client-id"
    secret_file.write_text("file-client-id\n")
    monkeypatch.setenv("LWA_CLIENT_ID", str(secret_file))
    assert get_env_value("LWA_CLIENT_ID") == "file-client-id"
    assert config_key()  # SHA-256 fingerprint of public config still works
