"""Regression tests for APL + AudioPlayer screen regression (issue #209)."""

import json
from types import SimpleNamespace

import pytest
import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl, device_mapping, util
from test_live_page_contract import STREAM, _apl_event
from test_playback import AUTH, event, invoke


def _types(response):
    return [d.get("type") for d in response.get("directives", [])]


def _commands(response):
    return [
        command
        for directive in response.get("directives", [])
        for command in directive.get("commands", [])
    ]


def _root_bind_names(document):
    root = document["layouts"]["AudioPlayer"]["item"][0]
    return {entry["name"] for entry in root["bind"]}


def _walk(node):
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk(item)


def _handler_input_with_apl_token(token):
    return SimpleNamespace(
        request_envelope=SimpleNamespace(
            context=SimpleNamespace(
                alexa_presentation_apl=(
                    SimpleNamespace(token=token) if token is not None else None
                )
            )
        )
    )


@pytest.fixture
def enable_apl(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")


def _push_track(client, **extra):
    payload = {
        "streamUrl": STREAM,
        "playerId": "Echo Dot 1",
        "title": "Sugar Mice",
        "artist": "Marillion",
        "imageUrl": "https://cdn.example.com/cover.jpg",
        "durationMs": 346800,
        "elapsedMs": 0,
    }
    payload.update(extra)
    assert client.post("/ma/push-url", json=payload, headers=AUTH).status_code == 200


def _refresh_event(token=None):
    payload = _apl_event(arguments=["MetadataRefresh", "1"])
    if token is not None:
        payload["context"]["Alexa.Presentation.APL"] = {"token": token}
    return payload


def test_render_document_tokens_unique_per_render_and_tracked(enable_apl):
    shared_store.set_ma({"streamUrl": STREAM, "title": "Track"})
    first = ResponseFactory()
    second = ResponseFactory()
    token1 = apl.add_apl(first, device_id="echo-1")
    token2 = apl.add_apl(second, device_id="echo-1")
    assert token1
    assert token2
    assert token1 != token2
    assert token1.startswith("playbackToken-")
    assert first.response.directives[0].token == token1
    assert apl.last_rendered_token("echo-1") == token2


def test_execute_commands_target_matching_render_or_screen_token(enable_apl):
    shared_store.set_ma({"streamUrl": STREAM, "title": "Track"})
    builder = ResponseFactory()
    token = apl.add_apl(builder, device_id="echo-1")
    util.update_apl_metadata(builder)
    util.schedule_apl_refresh(builder)
    exec_tokens = [
        d.token
        for d in builder.response.directives
        if d.object_type == "Alexa.Presentation.APL.ExecuteCommands"
    ]
    assert exec_tokens == [token]

    # A separate response targets the token of the document on screen.
    screen_input = _handler_input_with_apl_token("playbackToken-screen")
    assert (
        util.resolve_apl_token(ResponseFactory(), handler_input=screen_input)
        == "playbackToken-screen"
    )
    # Without a context token, fall back to the last render for the device.
    no_context_input = _handler_input_with_apl_token(None)
    assert (
        util.resolve_apl_token(
            ResponseFactory(), handler_input=no_context_input, device_id="echo-1"
        )
        == token
    )


def test_playback_started_never_emits_apl_directives(enable_apl, client):
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    _push_track(client)
    launch = invoke(event("LaunchRequest", device="echo-1", apl=True))
    assert "Alexa.Presentation.APL.RenderDocument" in _types(launch)

    started = invoke(
        event("AudioPlayer.PlaybackStarted", device="echo-1", token=STREAM)
    )
    assert started == {}


def test_metadata_refresh_matching_token_does_not_rerender_or_restart_audio(
    enable_apl, client
):
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    _push_track(client)
    launch = invoke(event("LaunchRequest", device="echo-1", apl=True))
    render_token = launch["directives"][0]["token"]
    assert render_token != "playbackToken"

    refresh = invoke(_refresh_event(token=render_token))
    assert "Alexa.Presentation.APL.RenderDocument" not in _types(refresh)
    assert "AudioPlayer.Play" not in _types(refresh)
    assert "shouldEndSession" not in refresh
    assert _types(refresh) == ["Alexa.Presentation.APL.ExecuteCommands"]


@pytest.mark.parametrize("screen_token", [None, "playbackToken-older-render"])
def test_metadata_refresh_reasserts_stale_or_missing_apl_without_playing(
    enable_apl, client, monkeypatch, screen_token
):
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    _push_track(client)
    launch = invoke(event("LaunchRequest", device="echo-1", apl=True))
    old_token = launch["directives"][0]["token"]

    # Bypass the post-render throttle window to test the re-assertion itself.
    monkeypatch.setattr(apl, "_reassert_times", {})
    refresh = invoke(_refresh_event(token=screen_token))
    assert _types(refresh) == ["Alexa.Presentation.APL.RenderDocument"]
    new_token = refresh["directives"][0]["token"]
    assert new_token not in (old_token, screen_token)
    assert "AudioPlayer.Play" not in _types(refresh)
    assert "shouldEndSession" not in refresh
    item = refresh["directives"][0]["document"]["mainTemplate"]["items"][0]
    assert item["sliderType"] == "determinate"
    assert item["durationMs"] == 346800

    # Throttled: an immediate further refresh must not loop RenderDocument.
    second = invoke(_refresh_event(token=screen_token))
    assert "Alexa.Presentation.APL.RenderDocument" not in _types(second)
    assert "shouldEndSession" not in second


def test_skip_controls_and_setvalue_targets_are_valid_bindings(enable_apl):
    document = apl._load_apl_template()
    root = document["layouts"]["AudioPlayer"]["item"][0]
    binds = _root_bind_names(document)
    assert {
        "coverImageSource",
        "backgroundImageSource",
        "timingAgeMs",
        "sliderType",
        "audioControlType",
    } <= binds

    containers = root["items"][2]["items"][1]["items"]
    bounded = containers[0]["items"][0]["item"][1]
    assert bounded["secondaryControls"] == (
        "${audioControlType == 'skip' ? 'skip' : 'none'}"
    )
    assert "secondaryControlsLeftAction" in bounded
    assert "secondaryControlsRightAction" in bounded

    image = next(node for node in _walk(document) if node.get("id") == "Audio_CoverArt")
    assert image["imageSource"] == "${coverImageSource}"

    # Every SetValue aimed at AudioPlayerRoot must target a root bind variable
    # (or a dynamic property); layout-only parameters are silently ignored.
    builder = ResponseFactory()
    util.update_apl_metadata(
        builder,
        metadata_info={
            "primaryText": "Track",
            "durationMs": 346800,
            "elapsedMs": 1000,
            "coverImageSource": "https://cdn.example.com/cover.jpg",
        },
    )
    commands = [c for d in builder.response.directives for c in d.commands]
    root_props = {
        c["property"] for c in commands if c.get("componentId") == "AudioPlayerRoot"
    }
    assert root_props <= binds
    assert not [c for c in commands if c.get("property") == "imageSource"]


def test_bounded_track_updates_metadata_on_same_document_token(enable_apl, client):
    device_mapping.set_player_for_device("echo-1", "Echo Dot 1")
    _push_track(client)
    launch = invoke(event("LaunchRequest", device="echo-1", apl=True))
    item = launch["directives"][0]["document"]["mainTemplate"]["items"][0]
    assert item["sliderType"] == "determinate"
    assert item["audioControlType"] == "skip"
    render_token = launch["directives"][0]["token"]

    # Metadata change updates via SetValue on the same displayed document token.
    _push_track(client, title="Next Track")
    refresh = invoke(_refresh_event(token=render_token))
    assert "Alexa.Presentation.APL.RenderDocument" not in _types(refresh)
    commands = _commands(refresh)
    assert any(
        c.get("componentId") == "Audio_PrimaryText" and c.get("value") == "Next Track"
        for c in commands
    )
    exec_directives = [
        d
        for d in refresh["directives"]
        if d.get("type") == "Alexa.Presentation.APL.ExecuteCommands"
    ]
    assert len(exec_directives) == 1
    assert exec_directives[0]["token"] == render_token
    assert json.dumps(commands).count("AudioPlayer.Play") == 0
