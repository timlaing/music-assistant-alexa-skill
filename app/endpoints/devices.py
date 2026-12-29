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
    "unknown-user": "The selected Music Assistant user is unavailable. The mapping was left unchanged.",
    "users-unavailable": "Could not verify the selected Music Assistant user. The mapping was left unchanged.",
    "save-failed": "The mapping could not be saved.",
    "user-without-player": "Choose a Music Assistant player before assigning a user.",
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


def _device_entry(device_id, info, mapping, players, users, player_names):
    """Build one device card's template context."""
    saved_player, saved_user = device_mapping.route_from_mapping(mapping, device_id)
    saved_player = saved_player or ""
    user_players = (
        [{"player_id": user["user_id"], "name": user["name"]} for user in users]
        if users is not None
        else None
    )
    return {
        "device_id": device_id,
        "short_id": device_id[-12:],
        "last_seen": _format_ts(info.get("last_seen")),
        "last_request": info.get("last_request") or "(not seen this session)",
        "player_id": saved_player,
        "player_name": player_names.get(saved_player)
        or (saved_player if saved_player and players is not None else ""),
        "options": _player_options(saved_player, players),
        "mapped": bool(saved_player),
        "user_id": saved_user or "",
        "user_options": _player_options(saved_user, user_players),
    }


def _fallback_html(devices):
    if devices:
        items = "".join(
            f"<li><code>{escape(device['short_id'])}</code> — "
            f"{escape(device['last_seen'])} — {escape(device['last_request'])} — "
            f"<form method='POST' action='/devices' style='display:inline'>"
            f"<input type='hidden' name='device_id' "
            f"value='{escape(device['device_id'])}'>"
            f"<input type='text' name='player_id' "
            f"value='{escape(device['player_id'])}' placeholder='MA player_id'>"
            "<button type='submit'>Save</button></form></li>"
            for device in devices
        )
    else:
        items = "<li>No devices seen yet.</li>"
    return f"<!doctype html><html><head><meta charset='utf-8'><title>Device mappings</title></head><body><h1>Device mappings</h1><ul>{items}</ul></body></html>"


@devices_bp.route("/devices", methods=["GET"])
def devices_page():
    mapping = device_mapping.load_mapping()
    seen = _seen_devices()
    players = ma_control.list_ma_players()
    users = ma_control.list_ma_users()
    player_names = {
        player["player_id"]: player["name"] or player["player_id"]
        for player in players or []
    }
    all_device_ids = sorted(
        set(mapping.keys()) | set(seen.keys()),
        key=lambda d: -(seen.get(d, {}).get("last_seen") or 0),
    )
    # The stream URL's player segment is a display NAME, not a player ID, and
    # a single stream snapshot cannot be associated with a specific Echo.
    stream_hint = _ma_stream_player_name()
    devices = [
        _device_entry(
            device_id, seen.get(device_id, {}), mapping, players, users, player_names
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
        return Response(
            page.replace("__NAV__", nav_html("devices")),
            status=200,
            mimetype="text/html",
        )
    except Exception:
        return Response(_fallback_html(devices), status=200, mimetype="text/html")


def _save_error(player_id, user_id, manual, players):
    """Validate submitted IDs before writing either field."""
    known = {player["player_id"] for player in players or []}
    if player_id and known and player_id not in known:
        return "unknown-player"
    if user_id and not player_id:
        return "user-without-player"
    if user_id:
        users = ma_control.list_ma_users()
        if users is None and not manual:
            return "users-unavailable"
        # Manual IDs submitted offline are validated before any voice command.
        if users is not None and user_id not in {user["user_id"] for user in users}:
            return "unknown-user"
    return None


def _submitted_user(form):
    """Return (user_id, manual) for the user field submitted with the form."""
    # A manual ID is explicit: a stale dropdown submission is not silently
    # accepted if the user list has gone offline since the page was loaded.
    if "user_id" not in form and "raw_user_id" in form:
        return (form.get("raw_user_id") or "").strip(), True
    if "user_id" in form:
        return (form.get("user_id") or "").strip(), False
    return None, False


@devices_bp.route("/devices", methods=["POST"])
def devices_save():
    form = request.form
    device_id = (form.get("device_id") or "").strip()
    player_id = (form.get("player_id") or "").strip()
    if device_id:
        user_id, manual = _submitted_user(form)
        error = _save_error(player_id, user_id, manual, ma_control.list_ma_players())
        if error:
            return redirect(url_for(_DEVICES_PAGE, error=error))
        player = player_id or None
        user = user_id or None
        success = (
            device_mapping.set_player_for_device(device_id, player, user)
            if user_id is not None
            else device_mapping.set_player_for_device(device_id, player)
        )
        if not success:
            return redirect(url_for(_DEVICES_PAGE, error="save-failed"))
    return redirect(url_for(_DEVICES_PAGE))
