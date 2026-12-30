"""Shared pytest fixtures for the Qt-based tests.

Sigmund Analyst assumes a single ``QApplication`` and several process-wide
singletons (the worker-process pool, the watchdog process, the settings). The
application tears these down in ``closeEvent``; tests never go through that
path, so this module replicates the teardown at the end of the session.
Without it, the worker pool's multiprocessing queues and the watchdog keep
the interpreter alive after the last test, and pytest hangs at exit.
"""
import atexit
import logging
import os

import pytest
from qtpy.QtWidgets import QApplication

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

# Quiet the IDE's very chatty INFO logging during tests
logging.getLogger('pyqt_code_editor').setLevel(logging.WARNING)


@pytest.fixture(autouse=True)
def safe_execution_by_default(monkeypatch):
    """Keep the user's persisted unsafe setting out of behavior tests.

    Tests for unsafe mode opt in explicitly with monkeypatch. Restoring the
    value after each test also prevents one test's choice leaking into another.
    No setting is written to QSettings or to the user's configuration file.
    """
    from pyqt_code_editor import settings

    monkeypatch.setattr(settings, 'sigmund_mcp_relay_unsafe', False)


@pytest.fixture(scope='session')
def qapp():
    """The one and only QApplication, shared by every test in the session."""
    app = QApplication.instance() or QApplication([])
    yield app
    # Replicate the application's shutdown sequence (see app.closeEvent).
    # The worker pool is only started lazily, so it may not exist at all.
    from pyqt_code_editor.worker import manager
    from pyqt_code_editor import watchdog
    manager.stop_all_workers()
    watchdog.shutdown()
    app.quit()
    # Allow Qt to process deferred deletes and pending events one last time.
    app.processEvents()


def _force_exit_at_interpreter_shutdown():
    """Last-resort guard: if anything (a multiprocessing resource tracker, a
    lingering QThread, ...) still holds the interpreter open, exit anyway
    once pytest has finished. Registered through atexit so it runs after
    pytest's own session teardown has had a chance to clean up.
    """
    import sys

    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(0)


atexit.register(_force_exit_at_interpreter_shutdown)
