"""Exercise parent-only shutdown with a real Werkzeug serving subprocess."""

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from dev_reloader import GracefulReloader


def test_reloader_parent_sigterm_runs_child_cleanup(tmp_path):
    script = tmp_path / "reloader.py"
    script.write_text(
        "import os, threading\n"
        "from pathlib import Path\n"
        "from dev_reloader import install_graceful_reloader\n"
        "from werkzeug._reloader import run_with_reloader\n"
        "install_graceful_reloader()\n"
        "def serve():\n"
        "    Path('ready').write_text(str(os.getpid()))\n"
        "    threading.Event().wait()\n"
        "try:\n"
        "    run_with_reloader(serve, reloader_type='graceful')\n"
        "finally:\n"
        "    if os.environ.get('WERKZEUG_RUN_MAIN') == 'true':\n"
        "        Path('cleaned').write_text(str(os.getpid()))\n"
    )
    child_env = os.environ.copy()
    child_env.pop("WERKZEUG_RUN_MAIN", None)
    child_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "app")
    with subprocess.Popen(
        [sys.executable, str(script)],
        cwd=tmp_path,
        env=child_env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    ) as parent:
        try:
            deadline = time.monotonic() + 10
            while not (tmp_path / "ready").exists():
                assert parent.poll() is None, "Reloader exited before serving"
                assert time.monotonic() < deadline, "Serving child did not start"
                time.sleep(0.05)
            serving_pid = (tmp_path / "ready").read_text()
            # Deliberately target only the parent, never its process group.
            parent.send_signal(signal.SIGTERM)
            assert parent.wait(timeout=10) == 0
            assert (tmp_path / "cleaned").read_text() == serving_pid
        finally:
            if parent.poll() is None:
                parent.terminate()
                parent.wait(timeout=10)


def test_reloader_kills_child_only_after_grace_period(monkeypatch):
    events = []

    class Child:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def wait(self, timeout=None):
            events.append(("wait", timeout))
            if len(events) == 1:
                raise SystemExit(0)
            if timeout is not None:
                raise subprocess.TimeoutExpired("child", timeout)
            return -signal.SIGKILL

        def send_signal(self, signum):
            events.append(("signal", signum))

        def kill(self):
            events.append("kill")

    monkeypatch.setattr("dev_reloader.subprocess.Popen", lambda *a, **k: Child())
    with pytest.raises(SystemExit):
        GracefulReloader().restart_with_reloader()
    assert events == [
        ("wait", None),
        ("signal", signal.SIGTERM),
        ("wait", 5),
        "kill",
        ("wait", None),
    ]
