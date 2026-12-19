import os
import signal


def _forward_signal_to_proc(proc, sig):
    try:
        pid = getattr(proc, "pid", None)
        if not pid:
            return
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, sig)
        except Exception:
            os.kill(pid, sig)
    except Exception:
        pass


def _terminate_proc(proc):
    """Best-effort terminate, then kill, a still-running child."""
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass


def _shutdown_one(proc, signum):
    """Signal one child and wait briefly for a graceful exit."""
    if not proc or getattr(proc, "poll", lambda: 1)() is not None:
        return
    try:
        _forward_signal_to_proc(proc, signum)
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        _terminate_proc(proc)


def _close_master_fd(procs_info):
    master_fd = procs_info.get("master_fd")
    if not master_fd:
        return
    try:
        os.close(master_fd)
    except Exception:
        pass


def _shutdown_children(get_procs, signum, _frame):
    try:
        procs_info = get_procs() or {}
    except Exception:
        # Best-effort: a failing procs provider must not break shutdown.
        return
    for name in ("_setup_auth_proc", "_setup_proc"):
        try:
            _shutdown_one(procs_info.get(name), signum)
        except Exception:
            # ignore errors per best-effort shutdown
            pass
    # Close pty master fd if provided
    _close_master_fd(procs_info)


def _shutdown(get_procs, signum, frame, on_shutdown=None):
    """Stop the children, then die of the signal as if no handler were set.

    Returning from the handler would leave the server running: SIGTERM
    (systemd's stop, docker stop) was ignored until the stop timeout killed it.
    Re-raising with the default action also skips waiting for non-daemon
    timer threads.
    """
    _shutdown_children(get_procs, signum, frame)
    if on_shutdown is not None:
        try:
            on_shutdown()
        except Exception:
            # A failing cleanup must not stop the process from exiting.
            pass
    if os.getpid() == 1:
        # PID 1 ignores default signal dispositions, so re-raising would not exit.
        os._exit(128 + signum)
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def register_signal_handlers(get_procs_callable, on_shutdown=None):
    try:
        signal.signal(
            signal.SIGINT,
            lambda s, f: _shutdown(get_procs_callable, s, f, on_shutdown),
        )
        signal.signal(
            signal.SIGTERM,
            lambda s, f: _shutdown(get_procs_callable, s, f, on_shutdown),
        )
    except Exception:
        # Best-effort: some environments may not allow signal registration
        pass
