"""Tests for skill/util.py response-building helpers."""

import json
import os
from pathlib import Path

import pytest
import requests
from ask_sdk_core.response_helper import ResponseFactory
from skill import data, util


def _write_settings(monkeypatch, **overrides):
    """Persist a complete settings file as the Home Assistant setup wizard does."""
    import app_settings

    values = {**app_settings.DEFAULTS, **overrides}
    Path(os.environ["APP_SETTINGS_PATH"]).write_text(json.dumps(values))
    monkeypatch.setattr(app_settings, "_STORES", {})


def _builder():
    return ResponseFactory()


def _as_dict(response):
    return response.to_dict()


def _directive_types(response):
    return [d["object_type"] for d in _as_dict(response)["directives"]]


def test_apl_enabled_reads_setting(monkeypatch):
    for value, expected in [
        ("true", True),
        ("1", True),
        ("yes", True),
        ("false", False),
        ("", False),
    ]:
        monkeypatch.setenv("ENABLE_APL", value)
        assert util.apl_enabled() is expected


def test_stopped_position_roundtrip_and_stale_entries():
    util.record_stopped_position("dev-1", "https://x/song.mp3", 4200)
    assert util.get_resume_offset("dev-1", "https://x/song.mp3") == 4200
    # Stale: same device, different URL -> 0.
    assert util.get_resume_offset("dev-1", "https://x/other.mp3") == 0
    # Unknown device -> 0.
    assert util.get_resume_offset("dev-9", "https://x/song.mp3") == 0
    # Offset of None is normalized to 0.
    util.record_stopped_position("dev-2", "https://x/song.mp3", None)
    assert util.get_resume_offset("dev-2", "https://x/song.mp3") == 0


def test_record_stopped_position_ignores_missing_identity():
    util.record_stopped_position("", "https://x/song.mp3", 100)
    util.record_stopped_position("dev", "", 100)
    assert util.get_resume_offset("", "https://x/song.mp3") == 0
    assert util.get_resume_offset("dev", "https://x/song.mp3") == 0


def test_get_ma_hostname_passthrough_and_error_handling(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    assert util.get_ma_hostname() == "https://streams.example.com/music"
    # http:// raises by default, returns '' when raise_on_http_scheme=False.
    monkeypatch.setenv("MA_HOSTNAME", "http://insecure.example.com")
    with pytest.raises(ValueError):
        util.get_ma_hostname()
    assert util.get_ma_hostname(raise_on_http_scheme=False) == ""


def test_replace_ip_in_url_delegates_to_rewrite():
    assert (
        util.replace_ip_in_url(
            "http://192.168.1.5:8095/flow/a.mp3", "streams.example.com"
        )
        == "https://streams.example.com/flow/a.mp3"
    )


@pytest.mark.parametrize("value", [None, "", 123, []])
def test_rewrite_apl_image_url_passes_through_non_strings(value):
    assert util.rewrite_apl_image_url(value) is value


@pytest.mark.parametrize(
    "skill_host",
    [
        "https://streams.example.com/music",
        "https://streams.example.com/music/",
        "http://streams.example.com/music",
        "streams.example.com/music",
        "\"'streams.example.com/music \"'",
    ],
)
def test_rewrite_apl_image_url_prefers_skill_proxy(monkeypatch, skill_host):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", skill_host)
    url = "http://192.168.1.10:8095/imageproxy/0123456789abcdef?size=256&fmt=webp"
    assert (
        util.rewrite_apl_image_url(url)
        == "https://streams.example.com/music/imageproxy/0123456789abcdef?size=256&fmt=webp"
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://192.168.1.10:8095/imageproxy/short",
        "http://192.168.1.10:8095/imageproxy/0123456789abcdef/extra",
        "http://192.168.1.10:8095/flow/song.mp3",
    ],
)
def test_rewrite_apl_image_url_falls_back_for_non_proxy_urls(monkeypatch, url):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "https://streams.example.com/music")
    assert util.rewrite_apl_image_url(url) == util.replace_ip_in_url(
        url, "https://streams.example.com/music"
    )


def test_rewrite_apl_image_url_derives_skill_endpoint_from_settings(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "")
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    url = "http://192.168.1.10:8095/imageproxy/0123456789abcdef"
    assert util.rewrite_apl_image_url(url) == (
        "https://streams.example.com/ma-alexa-skill/imageproxy/0123456789abcdef"
    )


def test_rewrite_apl_image_url_uses_persisted_settings_endpoint(monkeypatch):
    _write_settings(
        monkeypatch,
        ma_hostname="https://streams.example.com/music",
        skill_hostname="https://alexa.example.com/ma-alexa-skill/",
    )
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "https://env-only.example.com")
    url = "http://192.168.1.10:8095/imageproxy/0123456789abcdef?size=256&fmt=webp"
    assert util.rewrite_apl_image_url(url) == (
        "https://alexa.example.com/ma-alexa-skill/imageproxy/0123456789abcdef?size=256&fmt=webp"
    )


def test_rewrite_apl_image_url_without_any_endpoint(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "")
    monkeypatch.setenv("MA_HOSTNAME", "")
    url = "http://192.168.1.10:8095/imageproxy/0123456789abcdef"
    assert util.rewrite_apl_image_url(url) == url


@pytest.mark.parametrize("skill_host", ["ftp://evil.example", "https://h/?q=1"])
def test_rewrite_apl_image_url_ignores_invalid_skill_endpoint(monkeypatch, skill_host):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", skill_host)
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    url = "http://192.168.1.10:8095/imageproxy/0123456789abcdef"
    assert util.rewrite_apl_image_url(url) == (
        "https://streams.example.com/music/imageproxy/0123456789abcdef"
    )


def test_proxy_apl_metadata_rewrites_artwork_only_when_enabled(monkeypatch):
    metadata = {
        "coverImageSource": "http://192.168.1.10:8095/imageproxy/0123456789abcdef",
        "backgroundImageSource": "http://192.168.1.10:8095/imageproxy/0123456789abcdef",
        "primaryText": "Song",
    }
    original = dict(metadata)
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "false")
    assert util.proxy_apl_metadata(metadata) == original

    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "https://alexa.example.com/ma-alexa-skill/")
    proxied = util.proxy_apl_metadata(metadata)
    expected = "https://alexa.example.com/ma-alexa-skill/imageproxy/0123456789abcdef"
    assert proxied["coverImageSource"] == expected
    assert proxied["backgroundImageSource"] == expected
    assert proxied["primaryText"] == "Song"
    assert metadata == original


def test_proxy_apl_metadata_preserves_provider_artwork(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    monkeypatch.setenv("SKILL_HOSTNAME", "https://alexa.example.com/ma-alexa-skill/")
    url = "https://art.provider.example/cover%20one.jpg"
    assert util.proxy_apl_metadata({"coverImageSource": url})["coverImageSource"] == url
    assert util.proxy_apl_metadata(None) == {}
    assert util.proxy_apl_metadata({"coverImageSource": 123}) == {
        "coverImageSource": 123
    }


def test_rewrite_apl_image_url_disabled_uses_ma_hostname(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "false")
    monkeypatch.setenv("SKILL_HOSTNAME", "https://streams.example.com/music")
    url = "http://192.168.1.10:8095/imageproxy/0123456789abcdef"
    assert util.rewrite_apl_image_url(url) == (
        "https://streams.example.com/music/imageproxy/0123456789abcdef"
    )


def test_rewrite_apl_image_url_quotes_when_no_hostname_available(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "false")
    monkeypatch.setenv("SKILL_HOSTNAME", "")
    monkeypatch.setenv("MA_HOSTNAME", "http://insecure.example.com")
    assert util.rewrite_apl_image_url("https://x/cover art.jpg") == (
        "https://x/cover%20art.jpg"
    )


def test_rewrite_apl_image_url_falls_back_when_hostname_raises(monkeypatch):
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "false")

    def boom(raise_on_http_scheme=True):
        raise ValueError("bad host")

    monkeypatch.setattr(util, "get_ma_hostname", boom)
    assert util.rewrite_apl_image_url("https://x/cover art.jpg") == (
        "https://x/cover%20art.jpg"
    )


def test_audio_data_returns_snapshot_and_swallows_errors(monkeypatch):
    import shared_store

    shared_store.set_ma({"streamUrl": "https://x/song.mp3", "title": "Song"})
    assert util.audio_data()["primaryText"] == "Song"

    def boom():
        raise RuntimeError("no data")

    monkeypatch.setattr(data, "get_info", boom)
    assert util.audio_data() is None


def test_push_alexa_metadata_captures_stream_info():
    import shared_store

    data._request_info.set(
        {
            "audioSources": "https://x/song.mp3",
            "primaryText": "Song",
            "secondaryText": "Artist - Album",
            "coverImageSource": "https://x/cover.jpg",
        }
    )
    util.push_alexa_metadata("https://x/song.mp3")
    payload = shared_store.get_alexa()
    assert payload["streamUrl"] == "https://x/song.mp3"
    assert payload["title"] == "Song"
    assert payload["secondary"] == "Artist - Album"
    assert payload["imageUrl"] == "https://x/cover.jpg"


def test_play_rejects_http_scheme_hostname(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "http://insecure.example.com")
    response = util.play("https://x/song.mp3", 0, "hello", _builder())
    assert "unsupported scheme" in response.output_speech.ssml
    assert response.should_end_session is True


def test_play_requires_hostname(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "")
    response = util.play("https://x/song.mp3", 0, None, _builder())
    assert "did not specify a valid hostname" in response.output_speech.ssml


def test_play_skips_validation_and_emits_play_directive(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "true")

    def unexpected_head(*a, **kw):
        raise AssertionError("validation should be skipped")

    monkeypatch.setattr(util.requests, "head", unexpected_head)
    response = util.play(
        "http://192.168.1.5:8095/flow/song.mp3", 1500, None, _builder()
    )
    stream = _as_dict(response)["directives"][0]["audio_item"]["stream"]
    assert stream["url"] == "https://streams.example.com/music/flow/song.mp3"
    assert stream["offset_in_milliseconds"] == 1500
    assert response.should_end_session is True


class _FakeResp:
    def __init__(self, status_code):
        self.status_code = status_code
        self.closed = False

    def close(self):
        self.closed = True


def test_play_validation_head_ok(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    heads = []
    monkeypatch.setattr(
        util.requests, "head", lambda url, **kw: heads.append(url) or _FakeResp(200)
    )
    response = util.play(
        "https://streams.example.com/music/song.mp3", 0, None, _builder()
    )
    assert heads  # head was attempted
    assert _directive_types(response) == ["AudioPlayer.Play"]


def test_play_validation_head_fails_get_recovers(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    gets = []
    monkeypatch.setattr(util.requests, "head", lambda url, **kw: _FakeResp(404))
    monkeypatch.setattr(
        util.requests, "get", lambda url, **kw: gets.append(url) or _FakeResp(200)
    )
    response = util.play(
        "https://streams.example.com/music/song.mp3", 0, None, _builder()
    )
    assert gets
    assert _directive_types(response) == ["AudioPlayer.Play"]


def test_play_validation_unreachable_get_fails(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")
    monkeypatch.setattr(util.requests, "head", lambda url, **kw: _FakeResp(500))
    monkeypatch.setattr(util.requests, "get", lambda url, **kw: _FakeResp(500))
    response = util.play(
        "https://streams.example.com/music/song.mp3", 0, None, _builder()
    )
    assert "can't reach the audio file" in response.output_speech.ssml
    assert response.should_end_session is True
    assert not response.directives


def test_play_validation_request_exception(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "false")

    def boom(url, **kw):
        raise requests.RequestException("dns down")

    monkeypatch.setattr(util.requests, "head", boom)
    response = util.play(
        "https://streams.example.com/music/song.mp3", 0, None, _builder()
    )
    assert "can't reach the audio file" in response.output_speech.ssml


def test_validate_stream_url_skips_probe_without_configured_host(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "")

    def unexpected_head(*args, **kwargs):
        raise AssertionError("probe must be skipped without a configured host")

    monkeypatch.setattr(util.requests, "head", unexpected_head)
    assert util.validate_stream_url("https://streams.example.com/song.mp3") is None


def test_validate_stream_url_rejects_other_hosts_and_schemes(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")

    def unexpected_head(*args, **kwargs):
        raise AssertionError("probe must not run for another host or scheme")

    monkeypatch.setattr(util.requests, "head", unexpected_head)
    assert util.validate_stream_url("https://evil.example.net/song.mp3") is False
    assert util.validate_stream_url("ftp://streams.example.com/song.mp3") is False


@pytest.mark.parametrize("head_status", [302, 405])
def test_validate_stream_url_does_not_follow_redirects(monkeypatch, head_status):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com")
    calls = []

    def request(method, status):
        def response(url, *, allow_redirects, **kwargs):
            assert allow_redirects is False
            calls.append(method)
            return _FakeResp(status)

        return response

    monkeypatch.setattr(util.requests, "head", request("HEAD", head_status))
    monkeypatch.setattr(util.requests, "get", request("GET", 302))
    assert util.validate_stream_url("https://streams.example.com/song.mp3") is None
    assert calls == (["HEAD"] if head_status == 302 else ["HEAD", "GET"])


def test_validate_stream_url_probes_configured_host(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    heads = []
    monkeypatch.setattr(
        util.requests,
        "head",
        lambda url, **kw: heads.append(url) or _FakeResp(200),
    )
    assert (
        util.validate_stream_url("https://streams.example.com/music/song.mp3?x=1")
        is True
    )
    # The request is rebuilt on the configured host, path and query preserved.
    assert heads == ["https://streams.example.com/music/song.mp3?x=1"]


def test_play_with_apl_adds_document_and_speaks(monkeypatch):
    import shared_store

    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {
            "streamUrl": "https://streams.example.com/music/song.mp3",
            "title": "Song",
        }
    )
    response = util.play(
        "https://streams.example.com/music/song.mp3",
        0,
        "Playing Song",
        _builder(),
        supports_apl=True,
    )
    assert _directive_types(response) == ["Alexa.Presentation.APL.RenderDocument"]
    assert "Playing Song" in response.output_speech.ssml


def test_play_metadata_push_failure_is_non_fatal(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    monkeypatch.setenv("SKIP_URL_VALIDATION", "true")

    def boom(url):
        raise RuntimeError("store down")

    monkeypatch.setattr(util, "push_alexa_metadata", boom)
    response = util.play(
        "https://streams.example.com/music/song.mp3", 0, None, _builder()
    )
    assert _directive_types(response) == ["AudioPlayer.Play"]


def test_stop_sends_stop_directive_and_ends_session():
    response = util.stop("Goodbye", _builder())
    assert _directive_types(response) == ["AudioPlayer.Stop"]
    assert response.should_end_session is True
    assert "Goodbye" in response.output_speech.ssml
    # Without text there is no speech.
    response = util.stop(None, _builder())
    assert response.output_speech is None


def test_pause_without_apl_falls_back_to_stop(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "false")
    response = util.pause("Pausing", _builder(), supports_apl=True)
    assert _directive_types(response) == ["AudioPlayer.Stop"]
    assert response.should_end_session is True
    assert "Pausing" in response.output_speech.ssml


def test_pause_with_apl_sends_media_command(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    response = util.pause(None, _builder(), supports_apl=True, session_new=False)
    directive = _as_dict(response)["directives"][0]
    assert directive["object_type"] == "Alexa.Presentation.APL.ExecuteCommands"
    assert directive["commands"][0]["command"] == "pause"
    assert directive["token"] == "playbackToken"
    assert response.should_end_session is False


def test_pause_with_apl_session_new_renders_document(monkeypatch):
    import shared_store

    monkeypatch.setenv("ENABLE_APL", "true")
    shared_store.set_ma(
        {
            "streamUrl": "https://streams.example.com/music/song.mp3",
            "title": "Song",
        }
    )
    response = util.pause(None, _builder(), supports_apl=True, session_new=True)
    assert _directive_types(response) == ["Alexa.Presentation.APL.RenderDocument"]
    assert response.should_end_session is False


def test_pause_session_new_render_failure_keeps_session_open(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")

    def boom(response_builder, start_paused=False):
        raise RuntimeError("render down")

    monkeypatch.setattr(util, "add_apl", boom)
    response = util.pause(None, _builder(), supports_apl=True, session_new=True)
    assert response.should_end_session is False
    assert not response.directives


def test_pause_apl_command_failure_falls_back_to_stop(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")

    def boom(*a, **kw):
        raise RuntimeError("directive down")

    # ControlMediaCommand construction blows up -> StopDirective fallback.
    monkeypatch.setattr(util, "ControlMediaCommand", boom)
    response = util.pause(None, _builder(), supports_apl=True, session_new=False)
    assert _directive_types(response) == ["AudioPlayer.Stop"]
    assert response.should_end_session is True


def test_clear_sends_clear_queue_directive():
    response = util.clear(_builder())
    directive = _as_dict(response)["directives"][0]
    assert directive["object_type"] == "AudioPlayer.ClearQueue"
    assert directive["clear_behavior"] == "CLEAR_ENQUEUED"


def test_update_apl_metadata_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "false")
    builder = _builder()
    util.update_apl_metadata(builder)
    assert not builder.response.directives


def test_update_apl_metadata_builds_setvalue_commands(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set(
        {
            "primaryText": "Song",
            "secondaryText": "Artist",
            "coverImageSource": "https://x/cover.jpg",
            "backgroundImageSource": "https://x/bg.jpg",
        }
    )
    builder = _builder()
    util.update_apl_metadata(builder)
    commands = builder.response.directives[0].commands
    component_ids = {command["componentId"] for command in commands}
    assert component_ids == {
        "Audio_PrimaryText",
        "Audio_SecondaryText",
        "AudioPlayerRoot",
        "Audio_CoverArt",
        "AlexaBackground",
    }
    assert all(command["type"] == "SetValue" for command in commands)


def test_update_apl_metadata_rewrites_proxy_artwork(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    _write_settings(
        monkeypatch,
        ma_hostname="https://streams.example.com/music",
        skill_hostname="https://alexa.example.com/ma-alexa-skill/",
        enable_apl=True,
    )
    data._request_info.set(
        {
            "primaryText": "Song",
            "coverImageSource": "http://192.168.1.10:8095/imageproxy/0123456789abcdef?size=256&fmt=webp",
            "backgroundImageSource": "http://192.168.1.10:8095/imageproxy/fedcba9876543210",
        }
    )
    builder = _builder()
    util.update_apl_metadata(builder)
    commands = builder.response.directives[0].commands
    cover_values = [
        command["value"]
        for command in commands
        if command.get("property") in ("coverImageSource", "imageSource")
    ]
    background_values = [
        command["value"]
        for command in commands
        if command.get("property") == "backgroundImageSource"
    ]
    assert (
        cover_values
        == [
            "https://alexa.example.com/ma-alexa-skill/imageproxy/0123456789abcdef?size=256&fmt=webp"
        ]
        * 2
    )
    assert (
        background_values
        == ["https://alexa.example.com/ma-alexa-skill/imageproxy/fedcba9876543210"] * 2
    )


def test_update_apl_metadata_preserves_provider_artwork(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    monkeypatch.setenv("IMAGE_PROXY_VIA_SKILL", "true")
    artwork = "https://art.provider.example/cover%20one.jpg"
    data._request_info.set(
        {"coverImageSource": artwork, "backgroundImageSource": artwork}
    )
    builder = _builder()
    util.update_apl_metadata(builder)
    values = [
        command["value"]
        for command in builder.response.directives[0].commands
        if "value" in command and "://" in str(command["value"])
    ]
    assert values == [artwork] * 4


def test_update_apl_metadata_without_fields_adds_no_directive(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    data._request_info.set({})
    builder = _builder()
    util.update_apl_metadata(builder)
    assert not builder.response.directives


def test_update_apl_metadata_swallows_errors(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")

    def boom():
        raise RuntimeError("store gone")

    monkeypatch.setattr(data, "get_info", boom)
    builder = _builder()
    util.update_apl_metadata(builder)  # must not raise
    assert not builder.response.directives


def test_schedule_apl_refresh_noop_when_disabled(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "false")
    builder = _builder()
    util.schedule_apl_refresh(builder)
    assert not builder.response.directives


def test_schedule_apl_refresh_schedules_idle_then_send_event(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")
    builder = _builder()
    util.schedule_apl_refresh(builder, delay_ms=2500)
    commands = builder.response.directives[0].commands
    assert commands[0] == {"type": "Idle", "delay": 2500}
    assert commands[1]["type"] == "SendEvent"
    assert commands[1]["arguments"][0] == "MetadataRefresh"


def test_schedule_apl_refresh_swallows_errors(monkeypatch):
    monkeypatch.setenv("ENABLE_APL", "true")

    def boom(*a, **kw):
        raise RuntimeError("directive down")

    monkeypatch.setattr(util, "ExecuteCommandsDirective", boom)
    builder = _builder()
    util.schedule_apl_refresh(builder)  # must not raise


def _set_push(title="Song", subtitle="Artist - Album", cover="https://x/cover.jpg"):
    data._request_info.set(
        {
            "primaryText": title,
            "secondaryText": subtitle,
            "coverImageSource": cover,
        }
    )


def test_build_audio_metadata_preserves_external_artwork_host():
    import shared_store

    shared_store.set_ma(
        {
            "streamUrl": "https://music.example/flow/song.mp3",
            "title": "Song",
            "artist": "Artist",
            "album": "Album",
            "imageUrl": "https://art.example/record.jpg",
        }
    )
    metadata = util._build_audio_metadata()
    assert metadata.title == "Song"
    assert metadata.subtitle == "Artist - Album"
    assert metadata.art.sources[0].url == "https://art.example/record.jpg"


def test_build_audio_metadata_uses_already_normalized_ma_artwork(monkeypatch):
    import shared_store
    from music_assistant_api import ma_routes

    monkeypatch.setenv("MA_HOSTNAME", "https://music.example/music")
    raw_stream = "http://192.168.1.5:8097/flow/song.mp3"
    image = ma_routes.pushed_image(
        {"imageUrl": "http://192.168.1.5:8095/imageproxy/art.jpg"},
        raw_stream,
        "https://music.example/music",
    )
    shared_store.set_ma({"title": "Song", "imageUrl": image})
    metadata = util._build_audio_metadata()
    assert metadata.art.sources[0].url == (
        "https://music.example/music/imageproxy/art.jpg"
    )


def test_build_audio_metadata_without_cover():
    _set_push(title="Song", subtitle="Artist", cover="")
    metadata = util._build_audio_metadata()
    assert metadata.title == "Song"
    assert metadata.subtitle == "Artist"
    assert metadata.art is None


def test_build_audio_metadata_ignores_non_https_cover():
    _set_push(title="Song", subtitle=None, cover="http://x/cover.jpg")
    metadata = util._build_audio_metadata()
    assert metadata.title == "Song"
    assert metadata.subtitle is None
    assert metadata.art is None


def test_build_audio_metadata_returns_none_for_empty_info():
    data._request_info.set(
        {"primaryText": "", "secondaryText": None, "coverImageSource": ""}
    )
    assert util._build_audio_metadata() is None


def test_build_audio_metadata_returns_none_without_any_info(monkeypatch):
    monkeypatch.setattr(data, "get_info", lambda: {})
    monkeypatch.setattr(util, "audio_data", lambda: None)
    assert util._build_audio_metadata() is None


def test_get_metadata_info_swallows_getter_errors(monkeypatch):
    def boom():
        raise RuntimeError("store down")

    monkeypatch.setattr(data, "get_info", boom)
    monkeypatch.setattr(util, "audio_data", boom)
    assert util._get_metadata_info() is None


def test_build_audio_metadata_falls_back_to_audio_data(monkeypatch):
    def boom():
        raise RuntimeError("info unavailable")

    monkeypatch.setattr(data, "get_info", boom)
    monkeypatch.setattr(
        util,
        "audio_data",
        lambda: {
            "primaryText": "Fallback Song",
            "secondaryText": "Fallback Artist",
            "coverImageSource": "",
        },
    )
    metadata = util._build_audio_metadata()
    assert metadata.title == "Fallback Song"
    assert metadata.subtitle == "Fallback Artist"
    assert metadata.art is None


def test_build_audio_metadata_handles_non_string_cover():
    _set_push(title="Song", subtitle=None, cover=12345)
    assert util._build_audio_metadata().art is None


def test_build_audio_metadata_handles_construction_errors(monkeypatch):
    _set_push(title="Song")

    def boom(*args, **kwargs):
        raise RuntimeError("model down")

    monkeypatch.setattr(util, "AudioItemMetadata", boom)
    assert util._build_audio_metadata() is None


def test_play_attaches_audio_item_metadata_with_external_artwork(monkeypatch):
    import shared_store

    monkeypatch.setenv("MA_HOSTNAME", "https://music.example/music")
    shared_store.set_ma(
        {
            "streamUrl": "https://music.example/music/flow/song.mp3",
            "title": "Song",
            "artist": "Artist",
            "album": "Album",
            "imageUrl": "https://art.example/record.jpg",
        }
    )
    response = util.play(
        "https://music.example/music/flow/song.mp3", 0, None, _builder()
    )
    metadata = _as_dict(response)["directives"][0]["audio_item"]["metadata"]
    assert metadata["title"] == "Song"
    assert metadata["subtitle"] == "Artist - Album"
    assert metadata["art"]["sources"][0]["url"] == "https://art.example/record.jpg"


def test_play_without_push_info_has_no_metadata(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", "https://streams.example.com/music")
    response = util.play(
        "https://streams.example.com/music/song.mp3", 0, None, _builder()
    )
    assert _as_dict(response)["directives"][0]["audio_item"]["metadata"] is None
