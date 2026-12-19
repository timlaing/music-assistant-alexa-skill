"""Give the development reloader's serving child time to clean up on stop."""

import os
import signal
import subprocess

from werkzeug._reloader import _get_args_for_reloading, reloader_loops


class GracefulReloader(reloader_loops["auto"]):
    def restart_with_reloader(self):
        # Werkzeug's subprocess.call kills the child immediately on SystemExit.
        # Wait explicitly instead so the child's app.run finally block can run.
        while True:
            child_env = os.environ.copy()
            child_env["WERKZEUG_RUN_MAIN"] = "true"
            with subprocess.Popen(
                _get_args_for_reloading(), env=child_env, close_fds=False
            ) as child:
                try:
                    exit_code = child.wait()
                except BaseException:
                    child.send_signal(signal.SIGTERM)
                    try:
                        child.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()
                    raise
            if exit_code != 3:
                return exit_code


def install_graceful_reloader():
    reloader_loops["graceful"] = GracefulReloader
