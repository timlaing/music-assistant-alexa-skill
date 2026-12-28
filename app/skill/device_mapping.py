# -*- coding: utf-8 -*-
"""Persistent mapping of Alexa device_id -> Music Assistant player_id / user_id.

Alexa's Custom Skill API only exposes an opaque, per-skill device_id in
the request context - there is no way to resolve it to a friendly device
name or to the corresponding MA player. The id is stable per device
though, so a one-time manual mapping (configured via the /devices page)
is a durable workaround.

An optional MA user id can be assigned per device (issue #133) so voice
requests impersonate that user's streaming provider and library context.
Only the user id is stored — never credentials or API tokens.
"""

import json
import logging
import os
import threading

logger = logging.getLogger(__name__)

_DEFAULT_PATH = "/app/instance_data/device_players.json"
_lock = threading.RLock()


def _path():
    return os.environ.get("DEVICE_MAPPING_PATH", _DEFAULT_PATH)


def _user_path():
    """Keep the user mapping beside the player mapping in the same persisted dir."""
    return os.path.join(os.path.dirname(_path()), "device_users.json")


def _load_json(path, description):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                return data
    except FileNotFoundError:
        return {}
    except Exception:
        logger.exception("Failed to read %s from %s", description, path)
    return {}


def _save_json(path, data, description):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with _lock:
            tmp_path = path + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=2, sort_keys=True)
            os.replace(tmp_path, path)
        return True
    except Exception:
        logger.exception("Failed to write %s to %s", description, path)
        return False


def load_mapping():
    """Return the device_id -> player_id mapping dict (empty if none saved yet)."""
    return _load_json(_path(), "device mapping")


def save_mapping(mapping):
    return _save_json(_path(), mapping, "device mapping")


def get_player_for_device(device_id):
    if not device_id:
        return None
    return load_mapping().get(device_id)


def set_player_for_device(device_id, player_id):
    with _lock:
        mapping = load_mapping()
        if player_id:
            mapping[device_id] = player_id
        else:
            mapping.pop(device_id, None)
        return save_mapping(mapping)


def load_user_mapping():
    """Return the device_id -> MA user_id mapping dict."""
    return _load_json(_user_path(), "device user mapping")


def get_user_for_device(device_id):
    if not device_id:
        return None
    return load_user_mapping().get(device_id)


def set_user_for_device(device_id, user_id):
    with _lock:
        mapping = load_user_mapping()
        if user_id:
            mapping[device_id] = user_id
        else:
            mapping.pop(device_id, None)
        return _save_json(_user_path(), mapping, "device user mapping")
