"""Ensure the Docker hash lock stays in sync with app/requirements.txt."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REQUIREMENTS = ROOT / "app" / "requirements.txt"
LOCK = ROOT / "app" / "requirements.lock.txt"


def _pins(path):
    pins = {}
    for line in path.read_text().splitlines():
        match = re.match(r"^([A-Za-z0-9_.-]+)==([^\s\\]+)", line.strip())
        if match:
            pins[match.group(1).lower()] = match.group(2)
    return pins


def test_requirements_lock_includes_all_direct_pins():
    required = _pins(REQUIREMENTS)
    locked = _pins(LOCK)
    assert required
    for name, version in required.items():
        assert locked.get(name) == version, f"{name}=={version} missing from {LOCK}"
