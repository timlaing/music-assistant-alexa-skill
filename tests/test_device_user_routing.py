"""Per-Echo user mapping, isolation, and fail-closed behavior."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from threading import Event
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from skill import device_mapping, ma_control
from skill import voice_music as v
from test_radio import handler_input


def test_mapping_migrates_without_losing_legacy_entries():
    device_mapping.set_player_for_device("echo-a", "player-a")
    device_mapping.set_player_for_device("echo-b", "player-b", "user-b")
    assert device_mapping.get_route("echo-a") == ("player-a", None)
    assert device_mapping.get_route("echo-b") == ("player-b", "user-b")
    device_mapping.set_player_for_device("echo-b", "player-new")
    assert device_mapping.get_route("echo-b") == ("player-new", "user-b")
    device_mapping.set_player_for_device("echo-b", "player-new", None)
    assert device_mapping.load_mapping()["echo-b"] == "player-new"


def test_device_page_user_mapping(client, monkeypatch):
    auth = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
    device_mapping.set_player_for_device("echo-a", "player-a")
    monkeypatch.setattr(
        ma_control,
        "list_ma_players",
        lambda: [{"player_id": "player-a", "name": "Player A"}],
    )
    monkeypatch.setattr(
        ma_control,
        "list_ma_users",
        lambda: [{"user_id": "user-a", "name": "User A"}],
    )
    page = client.get("/devices", headers=auth).get_data(as_text=True)
    assert 'name="user_id"' in page
    assert "User A" in page
    form = {"device_id": "echo-a", "player_id": "player-a"}
    client.post("/devices", headers=auth, data={**form, "user_id": "user-a"})
    assert device_mapping.get_route("echo-a") == ("player-a", "user-a")
    result = client.post("/devices", headers=auth, data={**form, "user_id": "missing"})
    assert "unknown-user" in result.headers["Location"]
    monkeypatch.setattr(ma_control, "list_ma_users", lambda: None)
    client.post("/devices", headers=auth, data=form)
    assert device_mapping.get_route("echo-a") == ("player-a", "user-a")


def test_two_voice_requests_keep_user_through_deferred_playback(monkeypatch):
    devices = ("echo-a", "echo-b")
    for suffix in ("a", "b"):
        device_mapping.set_player_for_device(
            "echo-" + suffix, "player-" + suffix, "user-" + suffix
        )
    searches = []
    writes = []
    done = {suffix: Event() for suffix in ("a", "b")}

    async def library(**kwargs):
        searches.append(("library", kwargs["user"]))
        return []

    async def search(query, **kwargs):
        searches.append(("search", kwargs["user"]))
        await asyncio.sleep(0.01)
        return NS(
            audiobooks=[NS(name=query, uri=f"provider://audiobook/{query}", artists=[])]
        )

    async def queue(player):
        return NS(queue_id=player)

    async def play(command, **kwargs):
        writes.append((command, kwargs["queue_id"], kwargs["user"], kwargs["media"]))
        done[kwargs["queue_id"][-1]].set()

    client = NS(
        music=NS(get_library_audiobooks=library, search=search),
        player_queues=NS(get_active_queue=queue),
        send_command=play,
    )

    @asynccontextmanager
    async def connection():
        yield client

    monkeypatch.setattr(v, "connection", connection)
    monkeypatch.setattr(v, "speaking_time", lambda message: 0)

    def invoke(device):
        query = "Story " + device[-1]
        hi = handler_input("PlayAudiobookIntent", query)
        hi.request_envelope.context.system.device.device_id = device
        v.VoiceMusicHandler().handle(hi)
        assert v.user_args() == {}

    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(invoke, devices))
    assert all(event.wait(5) for event in done.values())
    assert sorted(searches) == [
        ("library", "user-a"),
        ("library", "user-b"),
        ("search", "user-a"),
        ("search", "user-b"),
    ]
    assert sorted(writes) == [
        (
            "player_queues/play_media",
            "player-a",
            "user-a",
            "provider://audiobook/Story a",
        ),
        (
            "player_queues/play_media",
            "player-b",
            "user-b",
            "provider://audiobook/Story b",
        ),
    ]


def test_disabled_user_never_reaches_search(monkeypatch):
    monkeypatch.setattr(v, "get_env_secret", lambda _name: "configured")
    fake = NS(
        server_info=NS(schema_version=35),
        auth=NS(get_user=AsyncMock(return_value=NS(enabled=False))),
    )

    class Manager:
        async def __aenter__(self):
            return fake

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(v.aiohttp, "ClientSession", Manager)
    monkeypatch.setattr(v, "MusicAssistantClient", lambda *args, **kwargs: Manager())

    reached = False

    async def attempt():
        nonlocal reached
        with v.user_route("player-a", "user-a"):
            with pytest.raises(ValueError, match="unavailable"):
                async with v.connection():
                    reached = True

    asyncio.run(attempt())
    assert not reached
    assert v.user_args() == {}


def test_user_without_player_is_rejected(client, monkeypatch):
    auth = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
    device_mapping.set_player_for_device("echo-a", "player-a", "user-a")
    monkeypatch.setattr(ma_control, "list_ma_players", lambda: [])
    result = client.post(
        "/devices",
        headers=auth,
        data={"device_id": "echo-a", "player_id": "", "user_id": "user-b"},
    )
    assert "user-without-player" in result.headers["Location"]
    assert device_mapping.get_route("echo-a") == ("player-a", "user-a")


def test_offline_manual_user_id_and_stale_dropdown(client, monkeypatch):
    auth = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
    device_mapping.set_player_for_device("echo-a", "player-a", "user-a")
    monkeypatch.setattr(ma_control, "list_ma_players", lambda: [])
    monkeypatch.setattr(ma_control, "list_ma_users", lambda: None)
    page = client.get("/devices", headers=auth).get_data(as_text=True)
    assert 'name="raw_user_id"' in page
    assert 'value="user-a"' in page
    form = {"device_id": "echo-a", "player_id": "player-a"}
    rejected = client.post("/devices", headers=auth, data={**form, "user_id": "user-b"})
    assert "users-unavailable" in rejected.headers["Location"]
    assert device_mapping.get_route("echo-a") == ("player-a", "user-a")
    saved = client.post(
        "/devices", headers=auth, data={**form, "raw_user_id": "user-b"}
    )
    assert saved.headers["Location"].endswith("/devices")
    assert device_mapping.get_route("echo-a") == ("player-a", "user-b")

    # A raw field cannot bypass the list when it becomes available again.
    monkeypatch.setattr(
        ma_control,
        "list_ma_users",
        lambda: [{"user_id": "user-b", "name": "User B"}],
    )
    rejected = client.post(
        "/devices", headers=auth, data={**form, "raw_user_id": "unknown"}
    )
    assert "unknown-user" in rejected.headers["Location"]
    assert device_mapping.get_route("echo-a") == ("player-a", "user-b")


def test_failed_device_save_reports_error(client, monkeypatch):
    auth = {"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="}
    device_mapping.set_player_for_device("echo-a", "player-a", "user-a")
    monkeypatch.setattr(ma_control, "list_ma_players", lambda: [])
    monkeypatch.setattr(device_mapping, "save_mapping", lambda _mapping: False)
    result = client.post(
        "/devices", headers=auth, data={"device_id": "echo-a", "player_id": "new"}
    )
    assert "save-failed" in result.headers["Location"]
    assert device_mapping.get_route("echo-a") == ("player-a", "user-a")


def test_concurrent_mapping_updates_keep_both_fields_and_other_devices():
    def write(index):
        for repeat in range(3):
            assert device_mapping.set_player_for_device(
                f"echo-{index}", f"player-{index}-{repeat}", f"user-{index}-{repeat}"
            )
            assert device_mapping.get_route(f"echo-{index}") == (
                f"player-{index}-{repeat}",
                f"user-{index}-{repeat}",
            )

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(16)))
    assert len(device_mapping.load_mapping()) == 16
    for index in range(16):
        assert device_mapping.get_route(f"echo-{index}") == (
            f"player-{index}-2",
            f"user-{index}-2",
        )


@pytest.mark.parametrize("collection", ["favorites", "library"])
@pytest.mark.parametrize("add", [True, False])
def test_mapped_user_cannot_mutate_shared_collection(monkeypatch, collection, add):
    def forbidden():
        pytest.fail("A shared-account mutation must not open a client")

    monkeypatch.setattr(v, "connection", forbidden)
    with v.user_route("echo", "child"):
        with pytest.raises(ValueError, match="Please manage favorites"):
            asyncio.run(v.plan_song_change("echo", collection, add))


def test_mapped_user_cannot_access_another_player(monkeypatch):
    monkeypatch.setattr(v, "get_env_secret", lambda _name: "configured")
    fake = NS(
        server_info=NS(schema_version=35),
        auth=NS(
            get_user=AsyncMock(
                return_value=NS(
                    user_id="child", enabled=True, player_filter=["child-player"]
                )
            )
        ),
    )

    class Manager:
        async def __aenter__(self):
            return fake

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(v.aiohttp, "ClientSession", Manager)
    monkeypatch.setattr(v, "MusicAssistantClient", lambda *args, **kwargs: Manager())

    reached = False

    async def attempt():
        nonlocal reached
        with v.user_route("other-player", "child"):
            with pytest.raises(ValueError, match="cannot access this player"):
                async with v.connection():
                    reached = True

    asyncio.run(attempt())
    assert not reached
