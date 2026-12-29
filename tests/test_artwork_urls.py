"""MA-served artwork normalization for public Alexa delivery (issue #167)."""

import pytest
from ask_sdk_core.response_helper import ResponseFactory
from app import app
from endpoints import status
from public_urls import normalize_artwork_url
from shared_store import get_ma
from skill import data, util

BASE = "https://streams.example.com/music"
PROVIDER_HTTPS = "https://art.provider.example/fanart/cover.jpg"
PROVIDER_HTTP = "http://art.provider.example/cover.jpg"
MA_STREAM = "http://ma.local:8097/flow/session/queue/item/Echo.mp3"
RADIO_STREAM = "http://radio.example.net:8000/stream"
PROVIDER_FLOW_STREAM = "https://radio.example.net:8000/flow/live.mp3"
API_URL = "http://ma.local:8095"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Relative MA paths resolve under the configured public mount prefix,
        # without duplicating a prefix that is already present.
        (
            "/imageproxy/cover.jpg",
            "https://streams.example.com/music/imageproxy/cover.jpg",
        ),
        (
            "/music/imageproxy/cover.jpg",
            "https://streams.example.com/music/imageproxy/cover.jpg",
        ),
        (
            "imageproxy/cover.jpg?token=1",
            "https://streams.example.com/music/imageproxy/cover.jpg?token=1",
        ),
        (
            "/music/imageproxy/cover.jpg?token=1",
            "https://streams.example.com/music/imageproxy/cover.jpg?token=1",
        ),
        # Absolute artwork already on the public base is unchanged.
        (
            "https://streams.example.com/music/imageproxy/cover.jpg",
            "https://streams.example.com/music/imageproxy/cover.jpg",
        ),
        # External provider origins are preserved regardless of scheme.
        (PROVIDER_HTTPS, PROVIDER_HTTPS),
        (PROVIDER_HTTP, PROVIDER_HTTP),
        (
            "https://cdn.example.com/cover%20one.jpg?w=600",
            "https://cdn.example.com/cover%20one.jpg?w=600",
        ),
        # Private-looking names, unknown ports, and /imageproxy/ on an
        # unrelated host are not enough to identify MA artwork.
        (
            "http://192.168.1.20:8095/imageproxy/cover.jpg",
            "http://192.168.1.20:8095/imageproxy/cover.jpg",
        ),
        (
            "http://ma.local:9999/imageproxy/cover.jpg",
            "http://ma.local:9999/imageproxy/cover.jpg",
        ),
        (
            "https://art.provider.example/imageproxy/cover.jpg",
            "https://art.provider.example/imageproxy/cover.jpg",
        ),
        ("", ""),
    ],
)
def test_normalize_artwork_url_preserves_unknown_and_external_hosts(source, expected):
    assert (
        normalize_artwork_url(source, BASE, ma_api_url=API_URL, stream_url=MA_STREAM)
        == expected
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        # Exact origin match on the MA stream/server port.
        (
            "http://ma.local:8097/imageproxy/cover.jpg",
            "https://streams.example.com/music/imageproxy/cover.jpg",
        ),
        # Shared MA hostname on the API port with the /imageproxy/ path:
        # the API port need not match the image proxy port.
        (
            "http://ma.local:8095/imageproxy/cover.jpg",
            "https://streams.example.com/music/imageproxy/cover.jpg",
        ),
        # A different port on the MA host is not assumed to be the proxy.
        (
            "http://ma.local:9999/imageproxy/cover.jpg",
            "http://ma.local:9999/imageproxy/cover.jpg",
        ),
        # A non-imageproxy path on the API origin is not MA artwork.
        ("http://ma.local:8095/cover.jpg", "http://ma.local:8095/cover.jpg"),
    ],
)
def test_normalize_artwork_url_with_api_and_stream_origins(source, expected):
    assert (
        normalize_artwork_url(source, BASE, ma_api_url=API_URL, stream_url=MA_STREAM)
        == expected
    )


def test_normalize_artwork_url_without_api_url_uses_ma_served_stream():
    # MA_API_URL is optional: an MA-served stream can supply the MA origin.
    assert (
        normalize_artwork_url(
            "http://ma.local:8097/imageproxy/cover.jpg", BASE, stream_url=MA_STREAM
        )
        == "https://streams.example.com/music/imageproxy/cover.jpg"
    )
    # A radio stream pointing at a provider supplies no MA origin.
    assert (
        normalize_artwork_url(
            "http://192.168.1.20:8095/imageproxy/cover.jpg",
            BASE,
            stream_url=RADIO_STREAM,
        )
        == "http://192.168.1.20:8095/imageproxy/cover.jpg"
    )


def test_normalize_artwork_url_explicit_origin_for_separate_host():
    # Separate artwork hostname or non-default port uses the explicit origin.
    origin = "http://ma-art.local:8123"
    assert (
        normalize_artwork_url(
            f"{origin}/imageproxy/cover.jpg",
            BASE,
            ma_api_url=API_URL,
            ma_artwork_origin=origin,
            stream_url=RADIO_STREAM,
        )
        == "https://streams.example.com/music/imageproxy/cover.jpg"
    )
    assert (
        normalize_artwork_url(
            f"{origin}/cover.jpg",
            BASE,
            ma_api_url=API_URL,
            ma_artwork_origin=origin,
            stream_url=RADIO_STREAM,
        )
        == "https://streams.example.com/music/cover.jpg"
    )
    # The explicit origin must not contribute its port to another MA host.
    assert (
        normalize_artwork_url(
            "http://ma.local:8123/imageproxy/cover.jpg",
            BASE,
            ma_api_url=API_URL,
            ma_artwork_origin=origin,
            stream_url=RADIO_STREAM,
        )
        == "http://ma.local:8123/imageproxy/cover.jpg"
    )


def test_normalize_artwork_url_documented_proxy_port_with_radio_stream():
    # MA_API_URL on 8095 paired with a direct radio stream: the documented
    # image-proxy port 8097 on the known MA host is still recognized.
    assert (
        normalize_artwork_url(
            "http://ma.local:8097/imageproxy/cover.jpg",
            BASE,
            ma_api_url=API_URL,
            stream_url=RADIO_STREAM,
        )
        == "https://streams.example.com/music/imageproxy/cover.jpg"
    )
    assert (
        normalize_artwork_url(
            "http://ma.local:8123/imageproxy/cover.jpg",
            BASE,
            ma_api_url=API_URL,
            stream_url=RADIO_STREAM,
        )
        == "http://ma.local:8123/imageproxy/cover.jpg"
    )


def test_normalize_artwork_url_recognizes_published_stream_route():
    # APL refreshes see the already-published stream URL with the public mount
    # prefix; its MA route still identifies the host on a shared-hostname setup.
    published = "https://streams.example.com/music/flow/session/queue/item/Echo.mp3"
    assert (
        normalize_artwork_url(
            "http://streams.example.com:8097/imageproxy/cover.jpg",
            BASE,
            stream_url=published,
        )
        == "https://streams.example.com/music/imageproxy/cover.jpg"
    )
    # An unrelated provider's /flow/ URL never contributes an MA origin, even
    # when the artwork shares that provider's exact origin.
    provider_art = "https://radio.example.net:8000/imageproxy/cover.jpg"
    assert (
        normalize_artwork_url(provider_art, BASE, stream_url=PROVIDER_FLOW_STREAM)
        == provider_art
    )
    assert (
        normalize_artwork_url(
            "http://streams.example.com:8097/imageproxy/cover.jpg",
            BASE,
            stream_url=PROVIDER_FLOW_STREAM,
        )
        == "http://streams.example.com:8097/imageproxy/cover.jpg"
    )
    # A provider stream mimicking MA's structured /flow/ path is still rejected
    # when a known MA host is configured.
    assert (
        normalize_artwork_url(
            provider_art,
            BASE,
            ma_api_url=API_URL,
            stream_url="https://radio.example.net:8000/flow/session/queue/item/live.mp3",
        )
        == provider_art
    )


def test_audio_item_metadata_recognizes_published_stream_route(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    monkeypatch.delenv("MA_API_URL", raising=False)
    data._request_info.set(
        {
            "primaryText": "Song",
            "audioSources": "https://streams.example.com/music/flow/session/queue/item/Echo.mp3",
            "coverImageSource": "http://streams.example.com:8097/imageproxy/art.jpg",
        }
    )
    metadata = util._now_playing_metadata()
    assert (
        metadata.art.sources[0].url
        == "https://streams.example.com/music/imageproxy/art.jpg"
    )


def test_normalize_artwork_url_invalid_and_missing_base():
    with pytest.raises(ValueError):
        normalize_artwork_url("data:image/jpeg;base64,AAAA", BASE)
    with pytest.raises(TypeError):
        normalize_artwork_url(123, BASE)
    assert normalize_artwork_url("/imageproxy/cover.jpg", "") == "/imageproxy/cover.jpg"
    assert (
        normalize_artwork_url("http://ma.local:8097/imageproxy/cover.jpg", "")
        == "http://ma.local:8097/imageproxy/cover.jpg"
    )


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PROVIDER_HTTPS, PROVIDER_HTTPS),
        (PROVIDER_HTTP, PROVIDER_HTTP),
        (
            "http://ma.local:8097/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "/music/imageproxy/art.jpg",
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
    ],
)
def test_audio_item_metadata_normalizes_artwork(monkeypatch, source, expected):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    data._request_info.set(
        {
            "primaryText": "Song",
            "audioSources": MA_STREAM,
            "coverImageSource": source,
        }
    )
    metadata = util._now_playing_metadata()
    assert metadata.art.sources[0].url == expected


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (PROVIDER_HTTPS, PROVIDER_HTTPS),
        (PROVIDER_HTTP, PROVIDER_HTTP),
        (
            "http://ma.local:8097/imageproxy/bg.jpg",
            "https://streams.example.com/music/imageproxy/bg.jpg",
        ),
    ],
)
def test_update_apl_metadata_normalizes_artwork(monkeypatch, source, expected):
    monkeypatch.setenv("ENABLE_APL", "true")
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    data._request_info.set(
        {
            "audioSources": MA_STREAM,
            "coverImageSource": source,
            "backgroundImageSource": source,
        }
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


def test_compute_metadata_html_preserves_provider_artwork(monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    monkeypatch.setattr(
        data,
        "get_info",
        lambda: {
            "audioSources": MA_STREAM,
            "primaryText": "Song",
            "coverImageSource": PROVIDER_HTTPS,
            "backgroundImageSource": PROVIDER_HTTPS,
        },
    )
    with app.test_request_context("/status"):
        html = status._compute_metadata_html()
    assert PROVIDER_HTTPS in html
    assert "streams.example.com/music/fanart" not in html


@pytest.mark.parametrize(
    ("image_url", "stream_url", "expected"),
    [
        (PROVIDER_HTTPS, MA_STREAM, PROVIDER_HTTPS),
        (PROVIDER_HTTP, MA_STREAM, PROVIDER_HTTP),
        (PROVIDER_HTTP, RADIO_STREAM, PROVIDER_HTTP),
        (
            "https://radio.example.net:8000/imageproxy/art.jpg",
            PROVIDER_FLOW_STREAM,
            "https://radio.example.net:8000/imageproxy/art.jpg",
        ),
        (
            "http://192.168.1.20:8095/imageproxy/art.jpg",
            MA_STREAM,
            "http://192.168.1.20:8095/imageproxy/art.jpg",
        ),
        (
            "http://ma.local:8097/imageproxy/art.jpg",
            MA_STREAM,
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
        (
            "/music/imageproxy/art.jpg",
            RADIO_STREAM,
            "https://streams.example.com/music/imageproxy/art.jpg",
        ),
    ],
)
def test_push_url_normalizes_only_ma_artwork(
    client, monkeypatch, image_url, stream_url, expected
):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    monkeypatch.delenv("MA_API_URL", raising=False)
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": stream_url,
            "imageUrl": image_url,
            "title": "Song",
        },
        headers={"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="},
    )
    assert response.status_code == 200
    assert get_ma()["imageUrl"] == expected


def test_push_url_rewrites_documented_proxy_port_with_radio_stream(client, monkeypatch):
    monkeypatch.setenv("MA_HOSTNAME", BASE)
    monkeypatch.setenv("MA_API_URL", API_URL)
    response = client.post(
        "/ma/push-url",
        json={
            "streamUrl": RADIO_STREAM,
            "imageUrl": "http://ma.local:8097/imageproxy/art.jpg",
            "title": "Song",
        },
        headers={"Authorization": "Basic dGVzdC11c2VyOnRlc3QtcGFzc3dvcmQ="},
    )
    assert response.status_code == 200
    assert (
        get_ma()["imageUrl"] == "https://streams.example.com/music/imageproxy/art.jpg"
    )


def test_normalize_artwork_url_encoded_mount_prefix():
    base = "https://streams.example.com/my music"
    published = (
        "https://streams.example.com/my%20music/flow/session/queue/item/Echo.mp3"
    )
    artwork = "http://streams.example.com:8097/imageproxy/art.jpg"
    expected = "https://streams.example.com/my%20music/imageproxy/art.jpg"
    # Published stream paths are percent-encoded while the mount prefix is raw.
    assert normalize_artwork_url(artwork, base, stream_url=published) == expected
    # Already-prefixed relative paths are not prefixed a second time.
    assert normalize_artwork_url("/my%20music/imageproxy/art.jpg", base) == expected
    assert normalize_artwork_url("/my music/imageproxy/art.jpg", base) == expected
    # Already-published absolute artwork on the encoded prefix stays unchanged.
    assert normalize_artwork_url(expected, base) == expected


def test_normalize_artwork_url_without_stream_hostname():
    # An absent stream URL must not break MA artwork rewriting when known
    # hosts are configured via MA_API_URL or MA_ARTWORK_ORIGIN.
    artwork = "http://ma.local:8097/imageproxy/art.jpg"
    expected = "https://streams.example.com/music/imageproxy/art.jpg"
    for stream_url in ("", "/relative/stream", "data:audio/mp3;base64,AAAA"):
        assert (
            normalize_artwork_url(
                artwork, BASE, ma_api_url=API_URL, stream_url=stream_url
            )
            == expected
        )
