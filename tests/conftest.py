import os
import sys
from pathlib import Path

import pytest

sys.path.insert(
    0,
    os.environ.get("SKILL_APP_PATH", str(Path(__file__).resolve().parents[1] / "app")),
)
os.environ["AWS_EC2_METADATA_DISABLED"] = "true"
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")


@pytest.fixture(autouse=True)
def isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_SETTINGS_PATH", str(tmp_path / "app-settings.json"))
    import shared_store
    from skill import data, ma_control, playback_requests

    monkeypatch.setattr(shared_store, "_player_snapshots", {})
    monkeypatch.setattr(shared_store, "_live_pages", {})
    monkeypatch.setattr(shared_store, "_pending", {})
    monkeypatch.setattr(shared_store, "_rendered_stream", {})
    monkeypatch.setattr(shared_store, "_reports", {})
    monkeypatch.setattr(playback_requests, "_generations", {})
    monkeypatch.setattr(playback_requests, "_write_locks", {})
    monkeypatch.setattr(ma_control, "_recent_ma_triggered", {})
    playback_requests._ticket.set(None)
    monkeypatch.setattr(shared_store, "_ma", None)
    monkeypatch.setattr(shared_store, "_alexa", None)
    monkeypatch.setattr(shared_store, "_version", 0)
    shared_store.set_request_player(None)
    monkeypatch.setenv("APP_USERNAME", "test-user")
    monkeypatch.setenv("APP_PASSWORD", "test-password")
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "true")
    monkeypatch.setenv("DEVICE_MAPPING_PATH", str(tmp_path / "device_players.json"))
    monkeypatch.setenv("ENABLE_APL", "false")
    monkeypatch.delenv("MA_API_URL", raising=False)
    monkeypatch.delenv("MA_API_TOKEN", raising=False)
    monkeypatch.delenv("SKILL_HOSTNAME", raising=False)
    # SKILL_HOSTNAME falls back to MA_HOSTNAME via effective_skill_endpoint, so
    # delenv alone still leaves a fetchable URL — stub the verification
    # self-fetch so no test ever hits the network (test-level patches of
    # _self_fetch override this stub).
    import verification

    monkeypatch.setattr(
        verification,
        "_self_fetch",
        lambda base: {
            "url": f"{base.rstrip('/')}/ma/latest-url",
            "status": None,
            "error": "stubbed in tests",
            "auth": False,
        },
    )
    monkeypatch.setenv("SKILL_DEPLOYMENT_PATH", str(tmp_path / "skill-deployment.json"))
    monkeypatch.setenv("ASK_CREDENTIALS_DIR", str(tmp_path / ".ask"))
    monkeypatch.delenv("SKILL_ID", raising=False)
    from app import app

    app.extensions.pop("skill_deployment", None)
    data._request_info.set(None)
    yield
    data._request_info.set(None)


@pytest.fixture
def client():
    from app import app

    app.config["TESTING"] = True
    return app.test_client()
