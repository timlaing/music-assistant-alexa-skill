from datetime import datetime
from urllib.parse import unquote, urlparse

from flask import (
    Blueprint,
    Response,
    current_app,
    redirect,
    render_template,
    request,
    url_for,
)
from markupsafe import escape
from page_nav import nav_html
from shared_store import get_ma
from skill import device_mapping, ma_control

devices_bp = Blueprint("devices_bp", __name__)
_DEVICES_PAGE = "devices_bp.devices_page"

# Query-param codes the POST handler can redirect with, rendered as a note.
# Only known codes are ever displayed (the query value itself is not echoed).
_SAVE_ERRORS = {
    "unknown-player": "That is not one of Music Assistant's players, so the mapping was left unchanged.",
    "unknown-user": "That is not one of Music Assistant's users, so the mapping was left unchanged.",
}


def _extract_device_id(payload):
    try:
        return (
            payload.get("context", {})
            .get("System", {})
            .get("device", {})
            .get("deviceId")
        )
    except Exception:
        return None


def _extract_intent_name(payload):
    try:
        req = payload.get("request", {})
        intent = req.get("intent")
        if isinstance(intent, dict):
            return intent.get("name")
        return req.get("type")
    except Exception:
        return None


def _seen_devices():
    """Return {device_id: {'last_seen': ts, 'last_request': name}} from intent logs."""
    intent_logs = current_app.config.get("INTENT_LOGS", [])
    seen = {}
    for entry in intent_logs:
        payload = entry.get("incoming")
        if not isinstance(payload, dict):
            continue
        device_id = _extract_device_id(payload)
        if not device_id:
            continue
        ts = entry.get("ts")
        name = _extract_intent_name(payload)
        prev = seen.get(device_id)
        if prev is None or (ts and (prev.get("last_seen") or 0) <= ts):
            seen[device_id] = {"last_seen": ts, "last_request": name}
    return seen


def _format_ts(ts):
    if not ts:
        return "(unknown)"
    try:
        return datetime.fromtimestamp(float(ts)).strftime("%H:%M:%S %Y-%m-%d")
    except Exception:
        return str(ts)


def _ma_stream_player_name():
    """Player name parsed from the current Music Assistant stream URL path.

    MA stream URLs look like ``/source/{hash}/{Player Name}/{file}``; the parent
    directory segment (URL-decoded) is the player's display name. Returns an
    empty string when no stream is available.
    """
    try:
        ma = get_ma() or {}
        url = ma.get("streamUrl") or ma.get("url") or ""
        if not url:
            return ""
        parts = [p for p in urlparse(url).path.split("/") if p]
        if len(parts) >= 2:
            return unquote(parts[-2])
        return unquote(parts[-1]) if parts else ""
    except Exception:
        return ""


def _player_options(saved_player, players):
    """Build the <option> rows for a device's player select.

    Returns None when Music Assistant's player list isn't available, which
    tells the template to fall back to a free-text id field. A saved id that
    MA no longer reports keeps its own selected option, so a mapping is never
    silently dropped just because the player is currently missing.
    """
    if players is None:
        return None
    options = [
        {
            "value": player["player_id"],
            "label": player["name"] or player["player_id"],
            "selected": player["player_id"] == saved_player,
        }
        for player in players
    ]
    if saved_player and not any(
        player["player_id"] == saved_player for player in players
    ):
        options.append(
            {
                "value": saved_player,
                "label": f"{saved_player} (not in Music Assistant right now)",
                "selected": True,
            }
        )
    return options


def _user_options(saved_user, users):
    """Build the <option> rows for a device's MA user select, or None for text input."""
    if users is None:
        return None
    options = [
        {
            "value": user["user_id"],
            "label": user["label"] or user["user_id"],
            "selected": user["user_id"] == saved_user,
        }
        for user in users
    ]
    if saved_user and not any(user["user_id"] == saved_user for user in users):
        options.append(
            {
                "value": saved_user,
                "label": f"{saved_user} (not in Music Assistant right now)",
                "selected": True,
            }
        )
    return options


def _device_entry(device_id, info, mapping, user_mapping, players, users):
    """Build one device card's template context."""
    saved_player = mapping.get(device_id, "")
    saved_user = user_mapping.get(device_id, "")
    player_names = {
        player["player_id"]: player["name"] or player["player_id"]
        for player in players or []
    }
    user_names = {
        user["user_id"]: user["label"] or user["user_id"] for user in users or []
    }
    return {
        "device_id": device_id,
        "short_id": device_id[-12:],
        "last_seen": _format_ts(info.get("last_seen")),
        "last_request": info.get("last_request") or "(not seen this session)",
        "player_id": saved_player,
        "player_name": player_names.get(saved_player)
        or (saved_player if saved_player and players is not None else ""),
        "options": _player_options(saved_player, players),
        "user_id": saved_user,
        "user_name": user_names.get(saved_user)
        or (saved_user if saved_user and users is not None else ""),
        "user_options": _user_options(saved_user, users),
        "mapped": bool(saved_player),
    }


@devices_bp.route("/devices", methods=["GET"])
def devices_page():
    mapping = device_mapping.load_mapping()
    user_mapping = device_mapping.load_user_mapping()
    seen = _seen_devices()
    players = ma_control.list_ma_players()
    users = ma_control.list_ma_users()

    all_device_ids = sorted(
        set(mapping.keys()) | set(seen.keys()) | set(user_mapping.keys()),
        key=lambda d: -(seen.get(d, {}).get("last_seen") or 0),
    )

    # The stream URL's player segment is a display NAME, not a player ID, and
    # a single stream snapshot cannot be associated with a specific Echo —
    # show it as a page-level hint only and never prefill player_id with it.
    stream_hint = _ma_stream_player_name()
    devices = [
        _device_entry(
            device_id, seen.get(device_id, {}), mapping, user_mapping, players, users
        )
        for device_id in all_device_ids
    ]

    try:
        page = render_template(
            "devices.html",
            devices=devices,
            stream_hint=stream_hint,
            error=_SAVE_ERRORS.get(request.args.get("error"), ""),
        )
        page = page.replace("__NAV__", nav_html("devices"))
        return Response(page, status=200, mimetype="text/html")
    except Exception:
        if devices:
            items = "".join(
                f"<li><code>{escape(device['short_id'])}</code> — "
                f"{escape(device['last_seen'])} — {escape(device['last_request'])} — "
                f"<form method='POST' action='/devices' style='display:inline'>"
                f"<input type='hidden' name='device_id' "
                f"value='{escape(device['device_id'])}'>"
                f"<input type='text' name='player_id' "
                f"value='{escape(device['player_id'])}' placeholder='MA player_id'>"
                f"<input type='text' name='user_id' "
                f"value='{escape(device['user_id'])}' placeholder='MA user_id'>"
                "<button type='submit'>Save</button></form></li>"
                for device in devices
            )
        else:
            items = "<li>No devices seen yet.</li>"
        html = f"<!doctype html><html><head><meta charset='utf-8'><title>Device mappings</title></head><body><h1>Device mappings</h1><ul>{items}</ul></body></html>"
        return Response(html, status=200, mimetype="text/html")


@devices_bp.route("/devices", methods=["POST"])
def devices_save():
    device_id = (request.form.get("device_id") or "").strip()
    player_id = (request.form.get("player_id") or "").strip()
    user_id = (request.form.get("user_id") or "").strip()
    if device_id:
        # When MA's lists are available, only real ids may enter the mappings -
        # a display name (or an id for a removed player/user) is rejected
        # rather than written out. Without a list, accept as given. Validate
        # both before writing either, so a rejected value changes nothing.
        players = ma_control.list_ma_players()
        known_players = {player["player_id"] for player in players or []}
        if player_id and known_players and player_id not in known_players:
            return redirect(url_for(_DEVICES_PAGE, error="unknown-player"))
        users = ma_control.list_ma_users()
        known_users = {user["user_id"] for user in users or []}
        if user_id and known_users and user_id not in known_users:
            return redirect(url_for(_DEVICES_PAGE, error="unknown-user"))
        device_mapping.set_player_for_device(device_id, player_id or None)
        device_mapping.set_user_for_device(device_id, user_id or None)
    return redirect(url_for(_DEVICES_PAGE))
