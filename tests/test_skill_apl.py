"""Tests for skill/apl.py document rendering."""

import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl


def _directive(response_builder):
    directives = response_builder.response.directives
    return directives[0] if directives else None


def test_add_apl_without_metadata_is_noop(monkeypatch):
    # get_info() always returns a dict, so the no-metadata guard is reached
    # only via a falsy snapshot (e.g. an empty dict from a fresh store).
    monkeypatch.setattr(apl, "_get_metadata", dict)
    builder = ResponseFactory()
    apl.add_apl(builder)
    assert not builder.response.directives


def test_add_apl_injects_metadata_into_document():
    shared_store.set_ma(
        {
            "streamUrl": "https://streams.example.com/music/song.mp3",
            "title": "Song",
            "artist": "Artist",
            "album": "Album",
            "imageUrl": "https://cdn.example.com/cover.jpg",
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    directive = _directive(builder)
    assert directive.token.startswith("playbackToken-")
    assert directive.datasources == {}
    item = directive.document["mainTemplate"]["items"][0]
    assert item["audioSources"] == "https://streams.example.com/music/song.mp3"
    assert item["primaryText"] == "Song"
    assert item["secondaryText"] == "Artist - Album"
    assert item["coverImageSource"] == "https://cdn.example.com/cover.jpg"
    assert item["backgroundImageSource"] == "https://cdn.example.com/cover.jpg"
    assert item["paused"] is False
    # Audio plays through AudioPlayer.Play; no hidden Video component remains.
    containers = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][2][
        "items"
    ][1]["items"]
    assert not [c for c in containers if c.get("type") == "Video"]
    assert containers[0]["items"][0]["item"][1]["autoplay"] is True
    assert containers[0]["items"][0]["item"][2]["autoplay"] is True
    assert containers[2]["items"][1]["autoplay"] is True


def test_add_apl_start_paused_disables_autoplay():
    shared_store.set_ma(
        {"streamUrl": "https://streams.example.com/music/song.mp3", "title": "Song"}
    )
    builder = ResponseFactory()
    apl.add_apl(builder, start_paused=True)
    directive = _directive(builder)
    assert directive.document["mainTemplate"]["items"][0]["paused"] is True
    containers = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][2][
        "items"
    ][1]["items"]
    assert containers[0]["items"][0]["item"][1]["autoplay"] is False
    assert containers[0]["items"][0]["item"][2]["autoplay"] is False
    assert containers[2]["items"][1]["autoplay"] is False


def test_add_apl_survives_unexpected_template_shape(monkeypatch):
    shared_store.set_ma(
        {"streamUrl": "https://streams.example.com/music/song.mp3", "title": "Song"}
    )
    # A template missing the expected layout/mainTemplate keys exercises the
    # KeyError fallbacks; the directive is still emitted with the empty doc.
    monkeypatch.setattr(apl, "_load_apl_template", dict)
    builder = ResponseFactory()
    apl.add_apl(builder)
    directive = _directive(builder)
    assert directive.document == {}


def test_get_metadata_uses_request_snapshot():
    shared_store.set_ma({"streamUrl": "https://x/song.mp3", "title": "Snap"})
    assert apl._get_metadata()["primaryText"] == "Snap"


def test_get_metadata_rewrites_flac_and_quotes_urls():
    from skill import data

    data._request_info.set(
        {
            "audioSources": "https://streams.example.com/flow/Bob's Room/song.FLAC?token=1",
            "coverImageSource": "https://cdn.example.com/Bob's cover.jpg",
            "backgroundImageSource": "https://cdn.example.com/my cover.jpg",
            "primaryText": "Song",
        }
    )
    metadata = apl._get_metadata()
    assert metadata["audioSources"] == (
        "https://streams.example.com/flow/Bob%27s%20Room/song.mp3?token=1"
    )
    assert metadata["coverImageSource"] == (
        "https://cdn.example.com/Bob%27s%20cover.jpg"
    )
    assert metadata["backgroundImageSource"] == (
        "https://cdn.example.com/my%20cover.jpg"
    )
    # Already-encoded URLs are not double-encoded.
    data._request_info.set(
        {
            "audioSources": "https://streams.example.com/flow/Bob%27s%20Room/song.mp3",
            "coverImageSource": "https://cdn.example.com/cover%20art.jpg",
        }
    )
    metadata = apl._get_metadata()
    assert metadata["audioSources"] == (
        "https://streams.example.com/flow/Bob%27s%20Room/song.mp3"
    )
    assert metadata["coverImageSource"] == "https://cdn.example.com/cover%20art.jpg"


def test_add_apl_uses_normalized_stream_and_artwork_urls():
    from skill import data

    data._request_info.set(
        {
            "audioSources": "https://streams.example.com/flow/Bob's Room/song.flac",
            "coverImageSource": "https://cdn.example.com/Bob's cover.jpg",
            "backgroundImageSource": "https://cdn.example.com/Bob's cover.jpg",
            "primaryText": "Song",
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    assert item["audioSources"] == (
        "https://streams.example.com/flow/Bob%27s%20Room/song.mp3"
    )
    assert item["coverImageSource"] == "https://cdn.example.com/Bob%27s%20cover.jpg"
    assert (
        item["backgroundImageSource"] == "https://cdn.example.com/Bob%27s%20cover.jpg"
    )


def test_data_metadata_rewrites_and_quotes_urls():
    from skill import data

    metadata = data._metadata(
        {
            "streamUrl": "https://streams.example.com/flow/Bob's Room/song.flac?token=1",
            "imageUrl": "https://cdn.example.com/Bob's cover.jpg",
            "title": "Song",
        }
    )
    assert metadata["audioSources"] == (
        "https://streams.example.com/flow/Bob%27s%20Room/song.mp3?token=1"
    )
    assert metadata["coverImageSource"] == "https://cdn.example.com/Bob%27s%20cover.jpg"
    assert metadata["backgroundImageSource"] == (
        "https://cdn.example.com/Bob%27s%20cover.jpg"
    )


def test_apl_background_softens_artwork_for_text_contrast():
    shared_store.set_ma(
        {
            "streamUrl": "https://streams.example.com/music/song.mp3",
            "title": "Song",
            "imageUrl": "https://cdn.example.com/bright-cover.jpg",
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    backgrounds = [
        component
        for component in _directive(builder).document["layouts"]["AudioPlayer"]["item"][
            0
        ]["items"]
        if component.get("id") == "AlexaBackground"
    ]
    assert len(backgrounds) == 1
    assert backgrounds[0]["backgroundImageSource"] == "${backgroundImageSource}"
    assert backgrounds[0]["backgroundBlur"] is True
    assert backgrounds[0]["colorOverlay"] is True
    assert backgrounds[0]["overlayGradient"] is True


def test_background_refresh_keeps_blur_and_scrim(monkeypatch):
    from skill import util

    monkeypatch.setenv("ENABLE_APL", "true")
    from skill import data

    data._request_info.set(
        {
            "primaryText": "Song",
            "backgroundImageSource": "https://cdn.example.com/new-bg.jpg",
        }
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = builder.response.directives[0].commands
    background_commands = [
        command
        for command in commands
        if command.get("property") == "backgroundImageSource"
    ]
    assert background_commands == [
        {
            "type": "SetValue",
            "componentId": "AudioPlayerRoot",
            "property": "backgroundImageSource",
            "value": "https://cdn.example.com/new-bg.jpg",
        }
    ]
    # Refresh only sets the image source; blur and scrims stay on the layout.
    assert not any(
        command.get("property") in ("backgroundBlur", "colorOverlay", "overlayGradient")
        for command in commands
    )


# --- APL refreshes must never reopen an active /flow/ stream (issue #190) ----

_REFRESH_PROPERTIES = frozenset(
    (
        "text",
        "imageSource",
        "coverImageSource",
        "backgroundImageSource",
        "durationMs",
        "incomingElapsedMs",
        "timingAgeMs",
        "incomingTimingStamp",
        "incomingQueueItemId",
        "elapsedMs",
        "timingStamp",
        "progressAnchor",
        "anchorTime",
        "pausedAt",
        "lastTimingStamp",
        "acceptedQueueItemId",
        "paused",
        "checked",
        "liveStream",
        "audioControlType",
        "sliderType",
    )
)


def _assert_no_stream_commands(directives):
    """Refresh directives only touch metadata — never the Video/media source."""
    from ask_sdk_model.interfaces.alexa.presentation.apl import RenderDocumentDirective

    assert directives
    assert not any(
        isinstance(d, RenderDocumentDirective)
        or (isinstance(d, dict) and "document" in d)
        for d in directives
    )
    commands = [
        command
        for directive in directives
        for command in (
            directive.get("commands", [])
            if isinstance(directive, dict)
            else getattr(directive, "commands", [])
        )
    ]
    assert commands
    assert not any(
        command.get("type") in ("ControlMedia", "Play", "Stop")
        or command.get("componentId") == "videoPlayer"
        or command.get("property") in ("audioSources", "source")
        for command in commands
    )
    for command in commands:
        if command["type"] == "SetValue":
            assert command["property"] in _REFRESH_PROPERTIES
    return commands


def test_update_apl_metadata_never_touches_the_audio_source(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    from skill import data, util

    shared_store.set_ma(
        {
            "streamUrl": "https://streams.example.com/flow/session/queue/item/Echo.mp3",
            "title": "Song",
            "artist": "Artist",
            "imageUrl": "https://cdn.example.com/cover.jpg",
            "queueItemId": "item-1",
            "durationMs": 210000,
            "elapsedMs": 3000,
        }
    )
    data.select_stream(shared_store.get_ma())
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    commands = _assert_no_stream_commands(builder.response.directives)
    assert all(command["type"] == "SetValue" for command in commands)
    assert _directive(builder).token == "playbackToken"


def test_periodic_metadata_refresh_never_reopens_a_flow_stream(client, monkeypatch):
    from test_live_page_contract import STREAM, _apl_event
    from test_playback import AUTH, invoke

    monkeypatch.setenv("ENABLE_APL", "true")
    client.post(
        "/ma/push-url", json={"streamUrl": STREAM, "title": "First"}, headers=AUTH
    )
    client.post(
        "/ma/push-url", json={"streamUrl": STREAM, "title": "Second"}, headers=AUTH
    )

    response = invoke(_apl_event())
    directives = response.get("directives", [])
    commands = _assert_no_stream_commands(directives)
    assert all(
        command["type"] in ("SetValue", "Idle", "SendEvent") for command in commands
    )
    assert any(command["type"] == "Idle" for command in commands)
    assert any(command["type"] == "SendEvent" for command in commands)
    metadata = [
        command
        for command in commands
        if command["type"] == "SetValue"
        and command.get("componentId") == "Audio_PrimaryText"
    ]
    assert metadata == [
        {
            "type": "SetValue",
            "componentId": "Audio_PrimaryText",
            "property": "text",
            "value": "Second",
        }
    ]
