"""Shutdown cleanup must stay bounded when the deployment manager is busy."""

from skill_deployment import DeploymentManager


def test_stop_marks_busy_deployment_interrupted(tmp_path):
    manager = DeploymentManager(tmp_path / "state.json")
    manager.state["phase"] = "running"
    manager.save()

    manager.stop()

    assert manager.cancel.is_set()
    assert manager.state["phase"] == "interrupted"
    assert "shutdown" in manager.state["message"]


def test_stop_does_not_block_on_lock_held_by_token_refresh(tmp_path, monkeypatch):
    manager = DeploymentManager(tmp_path / "state.json")
    manager.state["phase"] = "running"
    manager.save()
    calls = {}

    class HeldLock:
        def acquire(self, timeout=None):
            calls["acquire"] = timeout
            return False

        def release(self):
            calls["release"] = True

    monkeypatch.setattr(manager, "lock", HeldLock())

    manager.stop()

    # The signal path gives up on the lock quickly and exits; the next startup
    # repairs the still-busy phase (see DeploymentManager.__init__).
    assert manager.cancel.is_set()
    assert 0 < calls["acquire"] <= 5
    assert "release" not in calls
    assert manager.state["phase"] == "running"
