"""Tests for skill/apl.py document rendering."""

import json

import pytest
import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl, data, util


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
    video = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][3][
        "items"
    ][2]["items"][0]
    assert video["autoplay"] is True


def test_add_apl_uses_skill_proxy_artwork(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "https://alexa.example.com/ma-alexa-skill/")
    shared_store.set_ma(
        {
            "streamUrl": "https://streams.example.com/music/song.mp3",
            "title": "Song",
            "imageUrl": "http://192.168.1.10:8095/imageproxy/0123456789abcdef?size=256&fmt=webp",
        }
    )
    builder = ResponseFactory()
    apl.add_apl(builder)
    item = _directive(builder).document["mainTemplate"]["items"][0]
    expected = "https://alexa.example.com/ma-alexa-skill/imageproxy/0123456789abcdef?size=256&fmt=webp"
    assert item["coverImageSource"] == expected
    assert item["backgroundImageSource"] == expected


def test_add_apl_start_paused_disables_autoplay():
    shared_store.set_ma(
        {"streamUrl": "https://streams.example.com/music/song.mp3", "title": "Song"}
    )
    builder = ResponseFactory()
    apl.add_apl(builder, start_paused=True)
    directive = _directive(builder)
    video = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][3][
        "items"
    ][2]["items"][0]
    assert video["autoplay"] is False
    transport = directive.document["layouts"]["AudioPlayer"]["item"][0]["items"][3][
        "items"
    ][2]["items"][1]["items"][0]["item"][1]["items"][1]["item"]
    assert transport["autoplay"] is False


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
    data.begin_request()
    assert apl._get_metadata()["primaryText"] == "Snap"


def test_add_apl_uses_requesting_echoes_player(monkeypatch, client):
    """A request pinned to player A must never render player B's latest push."""
    monkeypatch.setenv("ENABLE_APL", "true")
    from skill import device_mapping
    from test_playback import AUTH, event, invoke

    device_mapping.set_player_for_device("echo-mars", "Mars")
    device_mapping.set_player_for_device("echo-venus", "Venus")
    for player, title in (("Mars", "Song on Mars"), ("Venus", "Song on Venus")):
        client.post(
            "/ma/push-url",
            json={
                "streamUrl": f"http://ma.local:8097/flow/s/{player}/i/{player}.mp3",
                "title": title,
                "playerId": player,
            },
            headers=AUTH,
        )

    # APL rendering on the initial PlayAudio request reads data.get_info(),
    # pinned by APLSupportRequestInterceptor to echo-mars's own player.
    response = invoke(
        event("IntentRequest", device="echo-mars", intent="PlayAudio", apl=True)
    )
    rendered = json.dumps(response.get("directives", []))
    assert "Song on Mars" in rendered
    assert "Song on Venus" not in rendered
    assert "/Mars.mp3" in rendered
    assert "/Venus.mp3" not in rendered


def test_audio_source_rewrites_flac_and_hostname(monkeypatch):
    monkeypatch.setattr(
        util,
        "get_ma_hostname",
        lambda raise_on_http_scheme=True: "https://public.example.com",
    )
    monkeypatch.setattr(
        util,
        "replace_ip_in_url",
        lambda url, hostname: url.replace("http://ma.local:8097", hostname),
    )
    assert (
        apl._audio_source(
            {"audioSources": "http://ma.local:8097/music/song.flac?token=1"}
        )
        == "https://public.example.com/music/song.mp3?token=1"
    )


def test_audio_source_quotes_when_hostname_is_unavailable(monkeypatch):
    monkeypatch.setattr(util, "get_ma_hostname", lambda raise_on_http_scheme=True: "")
    assert (
        apl._audio_source({"audioSources": "https://x/song name.mp3"})
        == "https://x/song%20name.mp3"
    )
    assert apl._audio_source({}) == ""


def test_audio_source_handles_hostname_lookup_error(monkeypatch):
    def broken(raise_on_http_scheme=True):
        raise ValueError("bad scheme")

    monkeypatch.setattr(util, "get_ma_hostname", broken)
    assert (
        apl._audio_source({"audioSources": "https://x/song name.flac"})
        == "https://x/song%20name.mp3"
    )


@pytest.mark.parametrize(
    ("hostname", "expected"),
    [
        ("skill.example.com", "https://skill.example.com/ma-voice-next.mp3"),
        ("https://skill.example.com/", "https://skill.example.com/ma-voice-next.mp3"),
        ("http://skill.example.com", "http://skill.example.com/ma-voice-next.mp3"),
    ],
)
def test_voice_next_url_uses_skill_host(monkeypatch, hostname, expected):
    monkeypatch.setenv("SKILL_HOSTNAME", hostname)
    assert apl._voice_next_url("https://x/song.mp3") == expected


def test_voice_next_url_falls_back_to_audio_source(monkeypatch):
    monkeypatch.delenv("SKILL_HOSTNAME", raising=False)
    assert (
        apl._voice_next_url("https://x/song.mp3")
        == "https://x/song.mp3?ma_voice_next=1"
    )
    assert apl._voice_next_url("") == "?ma_voice_next=1"


@pytest.mark.parametrize(
    "info",
    [None, {}, {"primaryText": "No audio"}],
)
def test_get_metadata_without_audio_sources(monkeypatch, info):
    monkeypatch.setattr(data, "get_info", lambda: info)
    assert apl._get_metadata() is None


def test_get_metadata_survives_accessor_failure(monkeypatch):
    def broken():
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(data, "get_info", broken)
    assert apl._get_metadata() is None


def test_set_autoplay_without_matching_components():
    document = {"layouts": {"AudioPlayer": {"item": [{"type": "Container"}]}}}
    apl._set_autoplay(document, False)
    assert document == {"layouts": {"AudioPlayer": {"item": [{"type": "Container"}]}}}
