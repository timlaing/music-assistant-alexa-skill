"""Public HTTPS URL normalization shared by stream and artwork handling."""

import re
from urllib.parse import quote, urlsplit, urlunsplit

_STRAY_PERCENT = re.compile(r"%(?![0-9A-Fa-f]{2})")


def _encode(value, safe):
    """Quote value, preserving valid %HH escapes and encoding stray percent signs."""
    return quote(_STRAY_PERCENT.sub("%25", value), safe=safe + "%")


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
    # Compare encoded forms: a stored URL has already been through _encode, so
    # a raw '/music+room' must still match the stored '/music%2Broom/...' and
    # the prefix must not be added a second time.
    prefix = _encode(target.path.rstrip("/"), "/:@") if base else ""
    path = _encode(source.path, "/:@")
    if prefix and not (
        source.netloc == target.netloc
        and (path == prefix or path.startswith(prefix + "/"))
    ):
        path = prefix + "/" + path.lstrip("/")
    # Encode only after the host rewrite: Alexa rejects Play URLs containing
    # e.g. a raw apostrophe, and Music Assistant puts the player name in the
    # stream path. Valid escapes survive so encoding stays idempotent.
    return urlunsplit(
        (
            target.scheme,
            target.netloc,
            path,
            _encode(source.query, "=&"),
            source.fragment,
        )
    )
