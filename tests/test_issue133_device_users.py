"""Tests for issue #133: optional per-device Music Assistant user impersonation."""

import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from endpoints import devices
from skill import device_mapping, ma_control, voice_music as v
from skill.voice_music import VoiceMusicHandler

from app import app

AUTH = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
MA_PLAYERS = [{"player_id": "ma-kitchen", "name": "Kitchen"}]
MA_USERS = [
    {"user_id": "user-b", "label": "Child 2"},
    {"user_id": "user-a", "label": "Child 1"},
]


@pytest.fixture
def logs():
    previous = app.config.get("INTENT_LOGS", [])
    app.config["INTENT_LOGS"] = []
    yield app.config["INTENT_LOGS"]
    app.config["INTENT_LOGS"] = previous


@pytest.fixture
def ma_lists(monkeypatch):
    monkeypatch.setattr(devices.ma_control, "list_ma_players", lambda: MA_PLAYERS)
    monkeypatch.setattr(devices.ma_control, "list_ma_users", lambda: MA_USERS)
    return MA_USERS


def _payload(device_id="device-1", intent="PlaySongIntent", query="Teardrop"):
    return {
        "context": {"System": {"device": {"deviceId": device_id}}},
        "request": {
            "type": "IntentRequest",
            "intent": {
                "name": intent,
                "slots": {"query": {"name": "query", "value": query}},
            },
        },
    }


def _handler_input(payload=None):
    raw = payload or _payload()
    request = raw["request"]
    intent = NS(
        name=request["intent"]["name"],
        slots={
            key: NS(value=slot["value"])
            for key, slot in request["intent"].get("slots", {}).items()
        },
    )
    response_builder = MagicMock()
    response_builder.speak.return_value.set_should_end_session.return_value.response = (
        "spoken"
    )
    return NS(
        request_envelope=NS(
            request=NS(intent=intent, request_id="EdwRequestId.test"),
            context=NS(
                system=NS(
                    device=NS(device_id=raw["context"]["System"]["device"]["deviceId"])
                )
            ),
        ),
        response_builder=response_builder,
    )


def test_user_mapping_roundtrip_and_isolation():
    device_mapping.set_player_for_device("echo-1", "ma-kitchen")
    device_mapping.set_user_for_device("echo-1", "user-a")
    assert device_mapping.get_user_for_device("echo-1") == "user-a"
    assert device_mapping.get_player_for_device("echo-1") == "ma-kitchen"
    assert device_mapping.get_user_for_device("echo-unknown") is None
    assert device_mapping.get_user_for_device(None) is None
    assert device_mapping.set_user_for_device("echo-1", None)
    assert device_mapping.get_user_for_device("echo-1") is None
    assert device_mapping.get_player_for_device("echo-1") == "ma-kitchen"


def test_user_mapping_shares_player_mapping_directory(monkeypatch, tmp_path):
    path = tmp_path / "persisted" / "device_players.json"
    monkeypatch.setenv("DEVICE_MAPPING_PATH", str(path))
    device_mapping.set_user_for_device("echo-1", "user-a")
    users_path = path.parent / "device_users.json"
    assert json.loads(users_path.read_text()) == {"echo-1": "user-a"}


def test_user_mapping_atomic_concurrent_updates():
    with ThreadPoolExecutor(8) as pool:
        assert all(
            pool.map(
                lambda n: device_mapping.set_user_for_device(str(n), f"user-{n}"),
                range(32),
            )
        )
    assert len(device_mapping.load_user_mapping()) == 32
    assert device_mapping.get_user_for_device("3") == "user-3"


def test_devices_page_renders_user_dropdown(client, ma_lists, logs):
    device_mapping.set_player_for_device("device-1", "ma-kitchen")
    device_mapping.set_user_for_device("device-1", "user-a")
    logs.append({"incoming": _payload(), "ts": time.time()})
    body = client.get("/devices", headers=AUTH).get_data(as_text=True)
    assert '<select name="user_id">' in body
    assert '<option value="user-a" selected>Child 1</option>' in body
    assert '<option value="user-b">Child 2</option>' in body
    assert "Requests as" in body
    assert "Child 1" in body
    assert 'placeholder="MA user_id"' not in body


def test_devices_page_keeps_unlisted_user_selected(client, ma_lists, logs):
    device_mapping.set_player_for_device("device-2", "ma-kitchen")
    device_mapping.set_user_for_device("device-2", "user-gone")
    logs.append({"incoming": _payload("device-2"), "ts": time.time()})
    body = client.get("/devices", headers=AUTH).get_data(as_text=True)
    assert (
        '<option value="user-gone" selected>user-gone (not in Music Assistant right now)</option>'
        in body
    )


def test_devices_page_user_text_fallback_without_users(client, monkeypatch, logs):
    monkeypatch.setattr(devices.ma_control, "list_ma_players", lambda: None)
    monkeypatch.setattr(devices.ma_control, "list_ma_users", lambda: None)
    device_mapping.set_user_for_device("device-3", "user-a")
    logs.append({"incoming": _payload("device-3"), "ts": time.time()})
    body = client.get("/devices", headers=AUTH).get_data(as_text=True)
    assert '<input type="text" name="user_id" value="user-a"' in body
    assert '<select name="user_id">' not in body


def test_devices_fallback_html_keeps_user_input(client, logs, monkeypatch):
    logs.append({"incoming": _payload(), "ts": time.time()})

    def broken_template(*args, **kwargs):
        raise RuntimeError("template unavailable")

    monkeypatch.setattr(devices, "render_template", broken_template)
    body = client.get("/devices", headers=AUTH).get_data(as_text=True)
    assert "name='user_id'" in body


def test_devices_save_sets_and_clears_user(client, ma_lists):
    response = client.post(
        "/devices",
        headers=AUTH,
        data={"device_id": "device-1", "player_id": "ma-kitchen", "user_id": "user-a"},
    )
    assert response.status_code == 302
    assert device_mapping.get_player_for_device("device-1") == "ma-kitchen"
    assert device_mapping.get_user_for_device("device-1") == "user-a"
    client.post(
        "/devices",
        headers=AUTH,
        data={"device_id": "device-1", "player_id": "ma-kitchen", "user_id": ""},
    )
    assert device_mapping.get_user_for_device("device-1") is None
    assert device_mapping.get_player_for_device("device-1") == "ma-kitchen"


def test_devices_save_rejects_unknown_user(client, ma_lists):
    device_mapping.set_player_for_device("device-1", "ma-kitchen")
    device_mapping.set_user_for_device("device-1", "user-a")
    response = client.post(
        "/devices",
        headers=AUTH,
        data={"device_id": "device-1", "player_id": "ma-kitchen", "user_id": "Child 1"},
    )
    assert "error=unknown-user" in response.headers["Location"]
    assert device_mapping.get_player_for_device("device-1") == "ma-kitchen"
    assert device_mapping.get_user_for_device("device-1") == "user-a"
    body = client.get("/devices?error=unknown-user", headers=AUTH).get_data(
        as_text=True
    )
    assert "was left unchanged" in body


def test_devices_save_without_lists_still_saves_user(client, monkeypatch):
    monkeypatch.setattr(devices.ma_control, "list_ma_players", lambda: None)
    monkeypatch.setattr(devices.ma_control, "list_ma_users", lambda: None)
    client.post(
        "/devices",
        headers=AUTH,
        data={"device_id": "device-9", "player_id": "Studio", "user_id": "user-a"},
    )
    assert device_mapping.get_user_for_device("device-9") == "user-a"


def test_list_ma_users_success_cache_and_failure(monkeypatch):
    monkeypatch.setenv("MA_API_URL", "http://ma.example.com")
    monkeypatch.setenv("MA_API_TOKEN", "token")
    monkeypatch.setattr(ma_control, "_users_cache", {"at": 0.0, "users": None})
    fetched = AsyncMock(
        return_value=[
            NS(user_id="user-b", username="child2", display_name="Child 2"),
            NS(user_id="user-a", username="child1", display_name=None),
        ]
    )
    monkeypatch.setattr(ma_control, "_fetch_users", fetched)
    assert ma_control.list_ma_users() == [
        {"user_id": "user-b", "label": "Child 2"},
        {"user_id": "user-a", "label": "child1"},
    ]
    assert ma_control.list_ma_users() == ma_control.list_ma_users()
    assert fetched.await_count == 1
    fetched.side_effect = RuntimeError("MA unavailable")
    monkeypatch.setattr(ma_control, "_users_cache", {"at": 0.0, "users": None})
    assert ma_control.list_ma_users() is None


@pytest.mark.parametrize(
    "command,expect_user",
    [
        ("music/search", True),
        ("music/audiobooks/library_items", True),
        ("music/artists/artist_tracks", True),
        ("music/recommendations/items", True),
        ("player_queues/play_media", True),
        ("player_queues/get_active_queue", True),
        ("music/favorites/add_item", False),
        ("music/favorites/remove_item", False),
        ("music/library/add_item", False),
        ("music/library/remove_item", False),
        ("players/cmd/next", False),
    ],
)
def test_impersonation_only_on_supported_commands(monkeypatch, command, expect_user):
    send = AsyncMock()
    client = NS(send_command=send, server_info=NS(schema_version=46))
    monkeypatch.setattr(v, "_ma_user", ContextVarForTest("user-a"))
    v._attach_impersonation(client)
    import asyncio

    asyncio.run(client.send_command(command, value=1))
    args, kwargs = send.await_args
    assert args == (command,)
    assert (kwargs.get("user") == "user-a") is expect_user
    if not expect_user:
        assert "user" not in kwargs and "username" not in kwargs


@pytest.mark.parametrize(
    "schema_version,key",
    [(46, "user"), (33, "username")],
)
def test_impersonation_uses_schema_appropriate_arg(monkeypatch, schema_version, key):
    send = AsyncMock()
    client = NS(send_command=send, server_info=NS(schema_version=schema_version))
    monkeypatch.setattr(v, "_ma_user", ContextVarForTest("user-a"))
    import asyncio

    asyncio.run(v._attach_impersonation(client).send_command("music/search"))
    assert send.await_args.kwargs == {key: "user-a"}


def test_no_assigned_user_leaves_client_untouched(monkeypatch):
    send = AsyncMock()
    client = NS(send_command=send, server_info=NS(schema_version=46))
    monkeypatch.setattr(v, "_ma_user", ContextVarForTest(None))
    assert v._attach_impersonation(client) is client
    import asyncio

    asyncio.run(client.send_command("music/search", user=None))
    assert send.await_args.kwargs == {"user": None}


def test_handler_sets_assigned_user_context(monkeypatch):
    seen = []
    selection = {
        "queue_id": "echo",
        "media": "provider://track/1",
        "name": "Teardrop",
        "announcement": "Playing Teardrop.",
        "radio": False,
        "recommended": False,
    }

    def fake_run_now(work, seconds):
        seen.append(v._ma_user.get())
        return selection

    monkeypatch.setattr(v.device_mapping, "get_player_for_device", lambda _: "echo")
    monkeypatch.setattr(v.device_mapping, "get_user_for_device", lambda _: "user-a")
    monkeypatch.setattr(v, "run_now", fake_run_now)
    monkeypatch.setattr(v, "start_after_answer", lambda *a, **kw: "spoken")
    assert VoiceMusicHandler().handle(_handler_input()) == "spoken"
    assert seen == ["user-a"]


def test_background_worker_keeps_assigned_user(monkeypatch):
    seen = []
    monkeypatch.setattr(v, "_ma_user", ContextVarForTest("user-a"))
    monkeypatch.setattr(v, "speaking_time", lambda _: 0)
    response = MagicMock()

    def work():
        seen.append(v._ma_user.get())

    v.start_after_answer("echo", response, "Playing Teardrop.", work)
    response.speak.assert_called_once()
    import threading

    for thread in threading.enumerate():
        if thread.name == "voice-playback":
            thread.join(timeout=2)
    assert seen == ["user-a"]


@pytest.mark.parametrize(
    "intent",
    [
        "AddFavoriteIntent",
        "RemoveFavoriteIntent",
        "AddToLibraryIntent",
        "RemoveFromLibraryIntent",
    ],
)
def test_song_mutations_refused_for_assigned_user(monkeypatch, intent):
    hi = _handler_input(_payload(intent=intent))
    monkeypatch.setattr(v.device_mapping, "get_player_for_device", lambda _: "echo")
    monkeypatch.setattr(v.device_mapping, "get_user_for_device", lambda _: "user-a")
    with patch.object(v, "plan_song_change", AsyncMock()) as plan:
        VoiceMusicHandler().handle(hi)
    plan.assert_not_awaited()
    hi.response_builder.speak.assert_called_once()
    assert "not supported yet" in hi.response_builder.speak.call_args.args[0]


def test_song_change_keys_are_user_scoped(monkeypatch):
    queue = NS(
        queue_id="echo",
        current_item=NS(
            media_item=NS(
                media_type="track",
                uri="deezer://track/1",
                item_id="1",
                provider="deezer",
                name="Teardrop",
            )
        ),
    )
    client = NS(
        player_queues=NS(get_active_queue=AsyncMock(return_value=queue)),
        music=NS(get_library_item_by_prov_id=AsyncMock(return_value=None)),
    )

    @asynccontextmanager
    async def connection():
        yield client

    monkeypatch.setattr(v, "connection", connection)
    monkeypatch.setattr(v, "_latest_song_changes", {})
    import asyncio

    v._ma_user.set("user-a")
    asyncio.run(v.plan_song_change("echo", "favorites", True))
    v._ma_user.set("user-b")
    asyncio.run(v.plan_song_change("echo", "favorites", True))
    assert len(v._latest_song_changes) == 2
    assert {key[0] for key in v._latest_song_changes} == {"user-a", "user-b"}


class ContextVarForTest:
    """Replace the module's ContextVar in isolated tests."""

    def __init__(self, value):
        from contextvars import ContextVar

        self._var = ContextVar("ma_user_test", default=None)
        self._var.set(value)

    def get(self):
        return self._var.get()

    def set(self, value):
        return self._var.set(value)
