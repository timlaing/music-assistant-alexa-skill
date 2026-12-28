"""Public HTTPS URL normalization shared by stream and artwork handling."""

import ipaddress
import socket
from urllib.parse import quote, urlsplit, urlunsplit

# Suffixes (plus single-label names and non-global IP literals) that the public
# internet cannot resolve to a routable address. Mirrored by reachability's
# DoH guard, which must not leak internal hostnames to a public resolver.
_LAN_ONLY_SUFFIXES = (
    ".local",  # mDNS, e.g. homeassistant.local
    ".localdomain",
    ".lan",
    ".home",
    ".home.arpa",
    ".internal",
    ".intranet",
    ".private",
    ".corp",
    ".localhost",
    ".homenetwork",
    ".test",  # IANA-reserved (RFC 6761): never publicly routable
    ".invalid",
    ".onion",  # Tor
    # ".example" is RFC-reserved too, but the test suite uses it as the mock
    # public namespace (e.g. streams.example), so it is deliberately not
    # blocked here.
)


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


def _is_internal_host(hostname):
    """True for IP literals, single-label names and LAN-only suffixes."""
    if not hostname:
        return True
    host = hostname.partition("%")[0]
    try:
        return not ipaddress.ip_address(host).is_global
    except ValueError:
        pass
    try:
        socket.inet_aton(host)
        return True  # legacy IPv4 spelling (e.g. "127.1")
    except OSError:
        pass
    name = host.lower().rstrip(".")
    return "." not in name or name.endswith(_LAN_ONLY_SUFFIXES)


def normalize_artwork_url(url, base):
    """Return a publicly loadable HTTPS artwork URL (issue #167).

    Internal/LAN and plain HTTP URLs are rewritten onto ``base``; relative
    proxy paths are resolved against it. Already-public HTTPS URLs on external
    hosts are kept as-is — rewriting their host to ``MA_HOSTNAME`` would break
    provider artwork such as radio station images on an external host.
    """
    if not url:
        return url
    if not isinstance(url, str):
        raise TypeError("URL must be a string")
    source = urlsplit(url)
    if not source.scheme and source.netloc:
        url = "https:" + url  # protocol-relative URL
        source = urlsplit(url)
    if not source.scheme and not source.netloc:
        if not base:
            return url
        target = urlsplit(public_base(base))
        path = target.path.rstrip("/") + "/" + source.path.lstrip("/")
        return urlunsplit(
            (
                "https",
                target.netloc,
                quote(path, safe="/:%@!$&'()*+,;=-._~"),
                source.query,
                source.fragment,
            )
        )
    if source.scheme not in ("http", "https") or not source.hostname:
        raise ValueError("Expected an HTTP or HTTPS source URL")
    if source.scheme == "https" and not _is_internal_host(source.hostname):
        return url
    return rewrite_url(url, base) if base else url
