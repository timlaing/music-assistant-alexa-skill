"""Guard the upstream orjson exclusion across every install path."""

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_lock_replaces_upstream_orjson_with_meteorjson():
    lock = (ROOT / "app/requirements.lock.txt").read_text()
    distributions = set(re.findall(r"^([A-Za-z0-9_.-]+)==", lock, re.M))
    assert "orjson" not in distributions
    assert {"meteorjson", "meteorjson-orjson"} <= distributions


@pytest.mark.parametrize(
    "path", ["Dockerfile", "scripts/setup_venv.sh", ".github/workflows/test.yml"]
)
def test_app_dependencies_install_from_hash_locked_file_without_deps(path):
    text = (ROOT / path).read_text()
    assert "requirements.lock.txt" in text or '"$LOCK_FILE"' in text
    locked_installs = [
        line
        for line in text.splitlines()
        if re.search(r'pip"? install', line)
        and ("requirements.lock.txt" in line or '"$LOCK_FILE"' in line)
        and "--require-hashes" in line
        and "--no-deps" in line
    ]
    assert locked_installs


@pytest.mark.parametrize(
    "path",
    ["requirements-test.txt", "scripts/setup_venv.sh", ".github/workflows/test.yml"],
)
def test_unlocked_app_requirements_are_never_installed(path):
    lines = (ROOT / path).read_text().splitlines()
    assert not any(
        re.search(r'pip"? install', line) and "app/requirements.txt" in line
        for line in lines
    )
    assert "-r app/requirements.txt" not in lines


def test_setup_venv_removes_stale_upstream_orjson():
    lines = (ROOT / "scripts/setup_venv.sh").read_text().splitlines()
    assert any(re.search(r'pip"? uninstall -y\s+orjson\b', line) for line in lines)
