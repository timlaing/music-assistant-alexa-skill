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
    assert directive.token == "playbackToken"
    assert directive.datasources == {}
    item = directive.document["mainTemplate"]["items"][0]
    assert item["audioSources"] == "https://streams.example.com/music/song.mp3"
    assert item["primaryText"] == "Song"
    assert item["secondaryText"] == "Artist - Album"
    assert item["coverImageSource"] == "https://cdn.example.com/cover.jpg"
    assert item["backgroundImageSource"] == "https://cdn.example.com/cover.jpg"
    # Autoplay defaults to true.
    video = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][2][
        "items"
    ][1]["items"][0]
    assert video["autoplay"] is True


def test_add_apl_start_paused_disables_autoplay():
    shared_store.set_ma(
        {"streamUrl": "https://streams.example.com/music/song.mp3", "title": "Song"}
    )
    builder = ResponseFactory()
    apl.add_apl(builder, start_paused=True)
    directive = _directive(builder)
    video = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][2][
        "items"
    ][1]["items"][0]
    assert video["autoplay"] is False
    containers = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][2][
        "items"
    ][1]["items"]
    assert containers[1]["items"][0]["item"][1]["autoplay"] is False
    assert containers[1]["items"][0]["item"][2]["autoplay"] is False
    assert containers[3]["items"][1]["autoplay"] is False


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
        if command.get("componentId") == "AlexaBackground"
    ]
    assert background_commands == [
        {
            "type": "SetValue",
            "componentId": "AlexaBackground",
            "property": "backgroundImageSource",
            "value": "https://cdn.example.com/new-bg.jpg",
        }
    ]
    # Refresh only sets the image source; blur and scrims stay on the layout.
    assert not any(
        command.get("property") in ("backgroundBlur", "colorOverlay", "overlayGradient")
        for command in commands
    )
