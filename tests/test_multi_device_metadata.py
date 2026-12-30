"""Issue #189: per-device metadata signatures and track-changes in APL refresh."""

import json

import shared_store
from skill import data, device_mapping, util
from test_playback import event, invoke, push

KITCHEN = "http://ma.local:8097/flow/s1/Kitchen%20show/t1/Kitchen%20show.flac"
LIVING = "http://ma.local:8097/flow/s2/Living%20Echo/t2/Living%20Echo.flac"


def _metadata_refresh(device="echo-show"):
    payload = event("Alexa.Presentation.APL.UserEvent", device=device, apl=True)
    payload["request"]["arguments"] = ["MetadataRefresh", "tick"]
    return invoke(payload)


def _set_value_commands(response):
    return [
        command
        for directive in response.get("directives") or []
        for command in directive.get("commands", [])
        if command.get("type") == "SetValue"
    ]


def test_extract_player_key():
    assert shared_store.extract_player_key(KITCHEN) == "Kitchen show"
    assert (
        shared_store.extract_player_key(
            "https://ma.example.com/single/s1/q1/i1/Living%20Room%20Echo.MP3?token=1"
        )
        == "Living Room Echo"
    )
    assert (
        shared_store.extract_player_key(
            "http://ma.local:8097/flow/s/q/i/Kitchen%20Echo.PCM"
        )
        == "Kitchen Echo"
    )
    assert (
        shared_store.extract_player_key("http://ma.local:8097/flow/s/q/i/Echo.m4a")
        is None
    )
    assert (
        shared_store.extract_player_key("http://ma.local:8097/stream/new-shape") is None
    )
    assert shared_store.extract_player_key("") is None
    assert shared_store.extract_player_key(None) is None


def test_bind_device_player():
    shared_store.bind_device_player("echo-show", "Kitchen show")
    assert shared_store.get_device_player("echo-show") == "Kitchen show"
    assert shared_store.get_device_player("echo-other") is None
    shared_store.bind_device_player("echo-show", None)
    assert shared_store.get_device_player("echo-show") == "Kitchen show"


def test_per_player_isolation_and_change_tracking(client):
    push(
        client,
        streamUrl=KITCHEN,
        title="Track One",
        artist="Artist A",
        album="Album A",
        imageUrl="http://ma.local:8097/imageproxy/abcdef0123456789?size=512&fmt=jpg",
    )
    first = data.get_latest(device_id="dev-show", prefer_latest=True)
    assert first["changed"] is True
    assert first["playerKey"] == "Kitchen show"
    assert first["info"]["audioSources"].endswith("/Kitchen%20show.mp3")
    assert first["info"]["primaryText"] == "Track One"
    shared_store.bind_device_player("dev-show", "Kitchen show")

    # Initial APL refresh sees no change since PlayAudio already loaded Track One.
    assert data.get_latest(device_id="dev-show", track_changes=True)["changed"] is False

    # A push for another player must not change this Echo's metadata.
    push(client, streamUrl=LIVING, title="Doorbell")
    other = data.get_latest(device_id="dev-show", track_changes=True)
    assert other["changed"] is False
    assert other["info"]["primaryText"] == "Track One"

    # Advancing this Echo's player triggers changed=True for this device only.
    push(client, streamUrl=KITCHEN, title="Track Two", artist="Artist B")
    advanced = data.get_latest(device_id="dev-show", track_changes=True)
    assert advanced["changed"] is True
    assert advanced["info"]["primaryText"] == "Track Two"
    assert advanced["info"]["secondaryText"].startswith("Artist B")

    # Fresh PlayAudio on an unmapped device selects the latest stream.
    push(client, streamUrl=LIVING, title="Doorbell")
    fresh = data.get_latest(device_id="dev-dot", prefer_latest=True)
    assert fresh["info"]["primaryText"] == "Doorbell"
    assert fresh["info"]["audioSources"].endswith("/Living%20Echo.mp3")


def test_util_audio_data_forwards_device_and_prefer_latest(monkeypatch):
    calls = []

    def fake_get_latest(**kwargs):
        calls.append(kwargs)
        return {"changed": True, "info": {"primaryText": "Song"}, "playerKey": "Mars"}

    monkeypatch.setattr(data, "get_latest", fake_get_latest)
    assert (
        util.audio_data(device_id="echo-1", prefer_latest=True)["primaryText"] == "Song"
    )
    assert calls == [
        {"device_id": "echo-1", "prefer_latest": True, "enrich_timing": False}
    ]


def test_apl_refresh_emits_commands_only_on_changes(client, monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    device_mapping.set_player_for_device("echo-show", "Kitchen show")
    push(client, streamUrl=KITCHEN, title="Track One")

    # PlayAudio loads the metadata, so the first APL poll has nothing to update.
    assert invoke(event("IntentRequest", device="echo-show", intent="PlayAudio"))
    assert not _set_value_commands(_metadata_refresh("echo-show"))

    # Another player's push leaves the Show's metadata untouched.
    push(client, streamUrl=LIVING, title="Doorbell")
    assert not _set_value_commands(_metadata_refresh("echo-show"))

    # A new track on the Show's own player emits the SetValue directives.
    push(client, streamUrl=KITCHEN, title="Track Two")
    commands = _set_value_commands(_metadata_refresh("echo-show"))
    assert any(
        c.get("componentId") == "Audio_PrimaryText" and c.get("value") == "Track Two"
        for c in commands
    )
    assert not _set_value_commands(_metadata_refresh("echo-show"))


def test_play_audio_binds_device_player_and_holds_its_stream(client):
    push(client, streamUrl=KITCHEN, title="Track One")
    response = invoke(event("IntentRequest", device="echo-dot", intent="PlayAudio"))
    assert response["directives"][0]["audioItem"]["stream"]["url"].endswith(
        "/Kitchen%20show.mp3"
    )
    assert shared_store.get_device_player("echo-dot") == "Kitchen show"

    # A later push for another player must not hijack the bound Echo's metadata.
    push(client, streamUrl=LIVING, title="Doorbell")
    result = data.get_latest(device_id="echo-dot", track_changes=True)
    assert result["changed"] is False
    assert result["info"]["primaryText"] == "Track One"


def test_play_command_binds_device_player(client):
    push(client, streamUrl=KITCHEN, title="Track One")
    invoke(event("PlaybackController.PlayCommandIssued", device="echo-dot"))
    assert shared_store.get_device_player("echo-dot") == "Kitchen show"
    assert "Track One" in json.dumps(data.get_info())


def test_failed_play_does_not_bind_device_player(client, monkeypatch):
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    from skill import util

    monkeypatch.setattr(util, "validate_stream_url", lambda url: False)
    push(client, streamUrl=KITCHEN, title="Track One")
    response = invoke(event("IntentRequest", device="echo-dot", intent="PlayAudio"))
    assert "directives" not in response
    assert shared_store.get_device_player("echo-dot") is None

    command = invoke(event("PlaybackController.PlayCommandIssued", device="echo-dot"))
    assert "directives" not in command
    assert shared_store.get_device_player("echo-dot") is None


def test_empty_snapshot_does_not_record_signature():
    empty = data.get_latest(device_id="echo-empty", track_changes=True)
    assert empty["changed"] is True
    assert empty["info"]["audioSources"] == ""
    assert "echo-empty" not in data._device_meta_sig


def test_explicit_player_id_binds_to_snapshot_key(client):
    """Bind to the snapshot's playerId, not the URL filename (issue #189 review)."""
    push(
        client,
        streamUrl="http://ma.local:8097/flow/s/q/i/kitchen-uuid.mp3",
        title="Kitchen Track",
        playerId="Kitchen",
    )
    response = invoke(event("IntentRequest", device="echo-dot", intent="PlayAudio"))
    assert response["directives"][0]["audioItem"]["stream"]["url"].endswith(
        "/kitchen-uuid.mp3"
    )
    assert shared_store.get_device_player("echo-dot") == "Kitchen"

    push(client, streamUrl=LIVING, title="Other Track")
    result = data.get_latest(device_id="echo-dot", track_changes=True)
    assert result["changed"] is False
    assert result["info"]["primaryText"] == "Kitchen Track"


def test_has_pinned_stream_tracks_request_snapshot():
    assert data.has_pinned_stream() is False
    shared_store.set_ma({"streamUrl": KITCHEN, "title": "Track One"})
    data.begin_request()
    assert data.has_pinned_stream() is True


def test_audio_data_without_device_keeps_request_pin(client):
    """No-arg audio_data must not replace the per-device snapshot with latest."""
    mars = "http://ma.local:8097/flow/s/Mars/1/Mars.mp3"
    venus = "http://ma.local:8097/flow/s/Venus/1/Venus.mp3"
    device_mapping.set_player_for_device("echo-mars", "Mars")
    push(client, streamUrl=mars, title="Song on Mars")
    push(client, streamUrl=venus, title="Song on Venus")

    assert invoke(
        event("IntentRequest", device="echo-mars", intent="AMAZON.HelpIntent")
    )
    assert util.audio_data()["primaryText"] == "Song on Mars"
    assert data.get_info()["primaryText"] == "Song on Mars"
