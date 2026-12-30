"""Public HTTPS URL normalization shared by stream and artwork handling."""

import re
from urllib.parse import quote, urlsplit, urlunsplit

# Percent-encoding safe set shared by published paths; keeping "%" safe makes
# encoding idempotent for paths that are already percent-encoded.
_PATH_SAFE = "/:%@!$&'()*+,;=-._~"
# Safe set for stream/artwork URLs passed to Alexa (upstream PR #98): keeps
# "%" safe so already-encoded URLs are not double-encoded, while encoding
# spaces and apostrophes in player/item names.
_URL_SAFE = ":/%?=&"

# Paths Music Assistant uses for its own audio streams and image proxy.
MA_STREAM_PREFIXES = (
    "/flow/",
    "/single/",
    "/pluginsource/",
    "/source/",
    "/announcement/",
)
MA_IMAGEPROXY_PREFIX = "/imageproxy/"
# Documented Music Assistant stream/image-proxy port (README, NPM setup).
MA_IMAGEPROXY_PORT = 8097
# Structured MA stream paths end in a playable audio file.
MA_AUDIO_EXTENSIONS = ("mp3", "flac", "wav", "aac", "pcm", "ogg")


def public_base(value):
    value = (value or "").strip().strip("\"'").rstrip("/")
    if not value:
        return ""
    if "://" not in value:
        value = "https://" + value
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Expected a public HTTPS base URL")
    _ = parsed.port  # Validate the optional port.
    return urlunsplit(("https", parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _encoded_path(path):
    """Return a path in the same percent-encoded form as a published URL."""
    return quote(path, safe=_PATH_SAFE)


def quote_url(url):
    """Percent-encode a stream/artwork URL without double-encoding escapes.

    Parse and reassemble the URL so the authority (including IPv6 literals),
    the fragment separator and any existing percent-escapes are preserved
    instead of being encoded as ordinary path characters.
    """
    if not isinstance(url, str) or not url:
        return url
    try:
        parsed = urlsplit(url)
    except ValueError:
        return quote(url, safe=_URL_SAFE)
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            quote(parsed.path, safe=_URL_SAFE),
            quote(parsed.query, safe=_URL_SAFE),
            quote(parsed.fragment, safe=_URL_SAFE),
        )
    )


def rewrite_stream_url(url):
    """Rewrite MA's ``.flac`` stream URLs to Alexa-playable ``.mp3`` and quote."""
    if not isinstance(url, str) or not url:
        return url
    return quote_url(re.sub(r"(?i)\.flac(?=$|\?)", ".mp3", url))


def rewrite_url(url, base):
    if not url:
        return url
    if not isinstance(url, str):
        raise TypeError("URL must be a string")
    source = urlsplit(url)
    if source.scheme not in ("http", "https") or not source.hostname:
        raise ValueError("Expected an HTTP or HTTPS source URL")
    target = urlsplit(public_base(base)) if base else source
    prefix = _encoded_path(target.path.rstrip("/")) if base else ""
    path = _encoded_path(source.path)
    if prefix and not (source.netloc == target.netloc and _under_prefix(path, prefix)):
        path = prefix + "/" + path.lstrip("/")
    return urlunsplit(
        (
            target.scheme,
            target.netloc,
            path,
            source.query,
            source.fragment,
        )
    )


def _origin(parsed):
    """(scheme, hostname, effective port) for an HTTP(S) URL, or None."""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    return (
        parsed.scheme,
        parsed.hostname.lower(),
        parsed.port or (443 if parsed.scheme == "https" else 80),
    )


def _is_ma_stream_path(path):
    """True for MA's structured stream routes, not any ``/flow/`` path."""
    if not path.startswith(MA_STREAM_PREFIXES):
        return False
    parts = [part for part in path.split("/") if part]
    if not parts:
        return False
    route = parts[0]
    if route in ("pluginsource", "announcement"):
        return True
    minimum = {"flow": 5, "single": 5, "source": 4}.get(route, 0)
    return (
        minimum > 0
        and len(parts) >= minimum
        and parts[-1].rpartition(".")[2].lower() in MA_AUDIO_EXTENSIONS
    )


def _is_ma_stream_url(url, base="", known_hosts=()):
    """True only when the stream URL has MA-served path and origin evidence.

    Both raw MA stream URLs and URLs already published under ``MA_HOSTNAME``'s
    mount prefix are recognized, so metadata refreshes still identify an MA
    origin from the stored stream URL. An unrecognized origin cannot contribute
    one just because its path happens to contain ``/flow/``.
    """
    try:
        source = urlsplit(url)
        path = _encoded_path(source.path)
        target = urlsplit(public_base(base)) if base else None
        if target is not None and _origin(source) == _origin(target):
            prefix = _encoded_path(target.path.rstrip("/"))
            if prefix and path.startswith(prefix + "/"):
                path = path[len(prefix) :]
        elif not source.hostname or (
            known_hosts and source.hostname.lower() not in known_hosts
        ):
            return False
    except ValueError:
        return False
    return _is_ma_stream_path(path)


def _under_prefix(path, prefix):
    encoded_path = _encoded_path(path)
    encoded_prefix = _encoded_path(prefix)
    return encoded_path == encoded_prefix or encoded_path.startswith(
        encoded_prefix + "/"
    )


def ma_artwork_origins(ma_api_url="", ma_artwork_origin="", stream_url="", base=""):
    """Identify MA-served artwork origins without guessing from hostname shapes.

    Returns ``(exact_origins, host_ports)``. An explicit MA artwork origin is
    an exact origin match only. The optional control API URL and an MA-served
    stream URL each pair their known hostname with the ports MA uses on that
    host: the observed port and the documented ``/imageproxy/`` port (8097).
    Keeping ports paired with their host avoids invented host/port combinations;
    a radio stream pointing at a provider supplies nothing.
    """
    exact_origins = set()
    if ma_artwork_origin:
        try:
            origin = _origin(urlsplit(ma_artwork_origin))
        except ValueError:
            origin = None
        if origin is not None:
            exact_origins.add(origin)
    host_ports = {}
    if ma_api_url:
        try:
            origin = _origin(urlsplit(ma_api_url))
        except ValueError:
            origin = None
        if origin is not None:
            host_ports.setdefault(origin[1], set()).update(
                (origin[2], MA_IMAGEPROXY_PORT)
            )
    known_hosts = set(host_ports) | {origin[1] for origin in exact_origins}
    if _is_ma_stream_url(stream_url, base, known_hosts):
        try:
            origin = _origin(urlsplit(stream_url))
        except ValueError:
            origin = None
        if origin is not None:
            host_ports.setdefault(origin[1], set()).update(
                (origin[2], MA_IMAGEPROXY_PORT)
            )
    return exact_origins, host_ports


def _is_ma_artwork(source, exact_origins, host_ports):
    """True when ``source`` is an absolute URL served by Music Assistant."""
    origin = _origin(source)
    if origin is None:
        return False
    if exact_origins and origin in exact_origins:
        return True
    return source.path.startswith(MA_IMAGEPROXY_PREFIX) and origin[2] in host_ports.get(
        source.hostname.lower(), ()
    )


def _publish_relative_artwork(source, target):
    """Resolve an MA-relative artwork path against the public base prefix."""
    prefix = _encoded_path(target.path.rstrip("/"))
    path = _encoded_path(source.path)
    if not (prefix and _under_prefix(path, prefix)):
        path = prefix + "/" + path.lstrip("/")
    return urlunsplit(
        (
            "https",
            target.netloc,
            path,
            source.query,
            source.fragment,
        )
    )


def normalize_artwork_url(
    url, base, *, ma_api_url="", ma_artwork_origin="", stream_url=""
):
    """Publish MA-served artwork on ``base``, preserving external provider URLs.

    Relative MA paths (including ``/imageproxy/`` and paths already carrying the
    public mount prefix) are resolved against ``base``. Absolute URLs are
    rewritten only when the known MA origins identify them as MA-served;
    external provider artwork keeps its own origin regardless of scheme
    (issue #167).
    """
    if not url:
        return url
    if not isinstance(url, str):
        raise TypeError("URL must be a string")
    source = urlsplit(url)
    if not source.scheme and not source.netloc:
        if not base:
            return url
        return _publish_relative_artwork(source, urlsplit(public_base(base)))
    if _origin(source) is None:
        raise ValueError("Expected an HTTP or HTTPS source URL")
    if not base:
        return url
    target = urlsplit(public_base(base))
    # Artwork already published on the configured public base needs no rewrite.
    if _origin(source) == _origin(target) and _under_prefix(
        source.path, target.path.rstrip("/")
    ):
        return url
    exact_origins, host_ports = ma_artwork_origins(
        ma_api_url, ma_artwork_origin, stream_url, base
    )
    if not _is_ma_artwork(source, exact_origins, host_ports):
        return url
    return rewrite_url(url, base)
