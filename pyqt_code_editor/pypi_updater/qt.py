"""A thin Qt wrapper around `UpdateChecker` that runs the check in a
background thread and delivers the result through Qt signals on the GUI
thread.
"""

import logging
import sys

from qtpy.QtCore import QObject, Signal

from .core import DEFAULT_TIMEOUT, UpdateChecker, build_update_script

logger = logging.getLogger(__name__)


class UpdateController(QObject):
    """Checks for package updates in a background thread.

    The result is delivered through Qt signals, which are emitted from the
    worker thread, but delivered (queued) on the thread that owns this
    object, i.e. typically the GUI thread.
    """

    #: Emitted with a list of UpdateInfo objects when a check has completed
    updates_found = Signal(list)
    #: Emitted with an error message when a check failed
    check_failed = Signal(str)

    def __init__(self, packages, prereleases=False, timeout=DEFAULT_TIMEOUT,
                 python_executable=None, parent=None):
        """Constructor.

        Parameters
        ----------
        packages : list, str
            The names of the packages that should be checked.
        prereleases : bool
            Indicates whether prereleases should be taken into account.
        timeout : float, NoneType
            The timeout of the PyPI requests, in seconds.
        python_executable : str, NoneType
            The path to the Python interpreter of the environment that should
            be updated. Defaults to the interpreter of the running
            application.
        parent : QObject, optional
            The parent QObject.
        """
        super().__init__(parent)
        self._packages = packages
        self._prereleases = prereleases
        self._timeout = timeout
        self._python_executable = python_executable or sys.executable
        self._busy = False
        self._checker = None

    @property
    def checker(self):
        """The UpdateChecker of the last (or current) check."""
        return self._checker

    @property
    def is_running(self):
        """Indicates whether an update check is currently in progress."""
        return self._busy

    def start(self):
        """Starts an update check in a background thread. Does nothing if a
        check is already in progress.
        """
        if self._busy:
            logger.info('an update check is already in progress')
            return
        self._busy = True
        self._checker = UpdateChecker(
            self._packages, prereleases=self._prereleases,
            timeout=self._timeout)

        def on_done(updates):
            self._busy = False
            self.updates_found.emit(updates)

        def on_error(exc):
            self._busy = False
            self.check_failed.emit(str(exc))

        self._checker.check_async(on_done, on_error)

    def update_script(self, prefix='!', pin_versions=True):
        """Builds a pip update script for the updates that were found by the
        last check, or None if no updates were found (or no check was done).
        """
        if self._checker is None:
            return None
        return build_update_script(
            self._checker.updates,
            prefix=prefix,
            python_executable=self._python_executable,
            pin_versions=pin_versions,
            break_system_packages=self._checker.break_system_packages)
