"""Artwork URL normalization for public Alexa delivery (issue #167)."""

import pytest
from ask_sdk_core.response_helper import ResponseFactory
from app import app
from endpoints import status
from public_urls import normalize_artwork_url
from shared_store import get_ma
from skill import data, util

BASE = "https://streams.example.com/music"
PROVIDER_ART = "https://art.provider.example/fanart/saints--sinners-5531788814420.jpg"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Public external HTTPS provider artwork stays on its own host.
        (PROVIDER_ART, PROVIDER_ART),
        (
            "https://cdn.example.com/cover%20one.jpg?w=600",
            "https://cdn.example.com/cover%20one.jpg?w=600",
        ),
        # Plain HTTP is never public HTTPS, whatever the host.
        (
            "http://art.provider.example/fanart/saints--sinners.jpg",
            "https://streams.example.com/music/fanart/saints--sinners.jpg",
        ),
        # Internal/LAN hosts are published on MA_HOSTNAME over HTTPS.
        (
            "http://192.168.1.10:8095/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "https://192.168.1.10:8095/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "https://[::1]:8095/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "http://ma.local:8095/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "https://ma:8095/art.jpg",
            "https://streams.example.com/music/art.jpg",
        ),
        # Proxy-relative paths resolve under the configured base path.
        (
            "/imageproxy/art.jpg?token=1",
            "https://streams.example.com/music/imageproxy/art.jpg?token=1",
        ),
        (
            "imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        # Protocol-relative URLs keep a public host, rewrite an internal one.
        (
            "//art.provider.example/fanart/a.jpg",
            "https://art.provider.example/fanart/a.jpg",
        ),
        (
            "//ma.local:8095/imageproxy/a.jpg",
            "https://streams.example.com/music/imageproxy/a.jpg",
        ),
        # Already-published URLs are unchanged.
        (
            "https://streams.example.com/music/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        ("", ""),
    ],
)
def test_normalize_artwork_url(source, expected):
    assert normalize_artwork_url(source, BASE) == expected


def test_normalize_artwork_url_invalid_and_missing_base():
    with pytest.raises(ValueError):
        normalize_artwork_url("data:image/jpeg;base64,AAAA", BASE)
    with pytest.raises(TypeError):
        normalize_artwork_url(123, BASE)
    assert normalize_artwork_url("/imageproxy/art.jpg", "") == "/imageproxy/art.jpg"
    assert (
        normalize_artwork_url("http://192.168.1.10:8095/art.jpg", "")
        == "http://192.168.1.10:8095/art.jpg"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PROVIDER_ART, PROVIDER_ART),
        (
            "http://192.168.1.10:8095/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
    ],
)
def test_audio_item_metadata_normalizes_artwork(monkeypatch, source, expected):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    data._request_info.set(
        {
            "primaryText": "Saints & Sinners",
            "coverImageSource": source,
        }
    )
    metadata = util._now_playing_metadata()
    assert metadata.art.sources[0].url == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PROVIDER_ART, PROVIDER_ART),
        (
            "http://192.168.1.10:8095/imageproxy/bg.jpg",
            "https://streams.example.com/music/imageproxy/bg.jpg",
        ),
    ],
)
def test_update_apl_metadata_normalizes_artwork(monkeypatch, source, expected):
    monkeypatch.setenv("ENABLE_APL", "true")
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    data._request_info.set(
        {"coverImageSource": source, "backgroundImageSource": source}
    )
    builder = ResponseFactory()
    util.update_apl_metadata(builder)
    values = [
        command["value"]
        for command in builder.response.directives[0].commands
        if command["property"]
        in ("coverImageSource", "imageSource", "backgroundImageSource")
    ]
    assert values
    assert all(value == expected for value in values)


def test_compute_metadata_html_preserves_external_artwork(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    monkeypatch.setattr(
        data,
        "get_info",
        lambda: {
            "primaryText": "Saints & Sinners",
            "coverImageSource": PROVIDER_ART,
            "backgroundImageSource": PROVIDER_ART,
        },
    )
    with app.test_request_context("/status"):
        html = status._compute_metadata_html()
    assert PROVIDER_ART in html
    assert "streams.example.com/music/fanart" not in html


@pytest.mark.parametrize(
    ("image_url", "expected"),
    [
        (PROVIDER_ART, PROVIDER_ART),
        (
            "http://192.168.1.20:8095/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
    ],
)
def test_push_url_normalizes_artwork_independent_of_stream_host(
    client, monkeypatch, image_url, expected
):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": "http://radio.example.net:8000/stream",
            "imageUrl": image_url,
            "title": "Saints & Sinners",
        },
        headers={"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="},
    )
    assert response.status_code == 200
    assert get_ma()["imageUrl"] == expected
