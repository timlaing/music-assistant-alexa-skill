"""The ID of the Alexa skill this service answers for.

The ``SKILL_ID`` environment variable wins. Without it, the ID the setup page
saved when it created (or reused) the skill is read from the ASK credentials
directory, which is the persistent ``/root/.ask`` volume in Docker, so it
survives container restarts.
"""

import os
import re
import tempfile
from pathlib import Path

from setup_helpers import get_ask_credentials_dir

SKILL_ID_FILE_NAME = "music_assistant_skill_id"
_SKILL_ID_RE = re.compile(r"^amzn1\.(?:ask|alexa)\.skill\.[A-Za-z0-9._-]+$")


def skill_id_file() -> Path:
    """Return the file the setup page saves the skill ID to."""
    return get_ask_credentials_dir() / SKILL_ID_FILE_NAME


def get_skill_id() -> str:
    """Return the skill ID from ``SKILL_ID`` or the saved file, or ``''``."""
    configured = (os.environ.get("SKILL_ID") or "").strip()
    if configured:
        return configured
    try:
        saved = skill_id_file().read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return saved if _SKILL_ID_RE.match(saved) else ""


def save_skill_id(skill_id, path=None):
    """Persist ``skill_id`` in the ASK credentials directory.

    ``path``, when given, is treated as the credentials directory to write to;
    otherwise the resolved ASK credentials directory is used.
    """
    if not isinstance(skill_id, str) or not skill_id.strip():
        raise ValueError("A skill ID is required.")
    skill_id = skill_id.strip()
    credentials_dir = (
        Path(path).expanduser() if path is not None else get_ask_credentials_dir()
    )
    credentials_dir.mkdir(parents=True, exist_ok=True)
    target = credentials_dir / SKILL_ID_FILE_NAME
    fd, temporary = tempfile.mkstemp(
        prefix=".music-assistant-skill-id-", dir=credentials_dir
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(skill_id + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target
