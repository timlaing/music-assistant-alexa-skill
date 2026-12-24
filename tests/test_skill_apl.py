"""Tests for skill/apl.py document rendering."""

from types import SimpleNamespace

import pytest
import shared_store
from ask_sdk_core.response_helper import ResponseFactory
from skill import apl, util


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
    assert apl._get_metadata()["primaryText"] == "Snap"


@pytest.mark.parametrize(
    ("artist", "album", "expected"),
    [
        ("Artist", "Album", "Artist - Album"),
        ("Artist", "", "Artist"),
        ("", "Album", "Album"),
        ("", "", ""),
    ],
)
def test_build_secondary_text(artist, album, expected):
    assert apl._build_secondary_text({"artist": artist, "album": album}) == expected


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


def test_get_metadata_falls_back_to_data_info(monkeypatch):
    fallback = {"audioSources": "https://x/song.mp3", "primaryText": "Fallback"}
    monkeypatch.setattr(apl, "data", SimpleNamespace(info=fallback))
    assert apl._get_metadata() is fallback


def test_get_metadata_without_shared_store_or_fallback(monkeypatch):
    monkeypatch.setattr(apl, "data", SimpleNamespace(info=None))
    assert apl._get_metadata() is None
    monkeypatch.setattr(apl, "data", SimpleNamespace(info={"primaryText": "No audio"}))
    assert apl._get_metadata() is None


def test_get_metadata_survives_shared_store_failure(monkeypatch):
    fallback = {"audioSources": "https://x/song.mp3", "primaryText": "Fallback"}
    monkeypatch.setattr(apl, "data", SimpleNamespace(info=fallback))

    class BrokenStore:
        @property
        def _store(self):
            raise RuntimeError("store unavailable")

    import sys

    monkeypatch.setitem(sys.modules, "shared_store", BrokenStore())
    assert apl._get_metadata() is fallback


def test_set_autoplay_without_matching_components():
    document = {"layouts": {"AudioPlayer": {"item": [{"type": "Container"}]}}}
    apl._set_autoplay(document, False)
    assert document == {"layouts": {"AudioPlayer": {"item": [{"type": "Container"}]}}}
