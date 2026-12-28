"""Public HTTPS URL normalization shared by stream and artwork handling."""

from urllib.parse import quote, urlsplit, urlunsplit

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


def rewrite_url(url, base):
    if not url:
        return url
    if not isinstance(url, str):
        raise TypeError("URL must be a string")
    source = urlsplit(url)
    if source.scheme not in ("http", "https") or not source.hostname:
        raise ValueError("Expected an HTTP or HTTPS source URL")
    target = urlsplit(public_base(base)) if base else source
    prefix = target.path.rstrip("/") if base else ""
    path = source.path
    if prefix and not (
        source.netloc == target.netloc
        and (path == prefix or path.startswith(prefix + "/"))
    ):
        path = prefix + "/" + path.lstrip("/")
    return urlunsplit(
        (
            target.scheme,
            target.netloc,
            quote(path, safe="/:%@!$&'()*+,;=-._~"),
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


def _is_ma_stream_url(url, base=""):
    """True only when a pushed or published stream URL follows an MA route.

    Both raw MA stream URLs (``/flow/...``) and URLs already published under
    ``MA_HOSTNAME``'s mount prefix (``/music/flow/...``) are recognized, so
    metadata refreshes still identify an MA origin from the stored stream URL.
    """
    try:
        source = urlsplit(url)
        path = source.path
        if base:
            target = urlsplit(public_base(base))
            prefix = target.path.rstrip("/")
            if (
                prefix
                and _origin(source) == _origin(target)
                and path.startswith(prefix + "/")
            ):
                path = path[len(prefix) :]
    except ValueError:
        return False
    return path.startswith(MA_STREAM_PREFIXES)


def _under_prefix(path, prefix):
    return path == prefix or path.startswith(prefix + "/")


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
    candidates = (ma_api_url,)
    if _is_ma_stream_url(stream_url, base):
        candidates += (stream_url,)
    for candidate in candidates:
        if not candidate:
            continue
        try:
            origin = _origin(urlsplit(candidate))
        except ValueError:
            continue
        if origin is None:
            continue
        host_ports.setdefault(origin[1], set()).update((origin[2], MA_IMAGEPROXY_PORT))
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
    prefix = target.path.rstrip("/")
    path = source.path
    if not (prefix and _under_prefix(path, prefix)):
        path = prefix + "/" + path.lstrip("/")
    return urlunsplit(
        (
            "https",
            target.netloc,
            quote(path, safe="/:%@!$&'()*+,;=-._~"),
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
