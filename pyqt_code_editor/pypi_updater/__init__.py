"""Checks whether Python packages can be updated through pip (PyPI), and
builds the pip command that installs the updates.

This module consists of two parts:

- `core` implements the update-checking and script-building logic in pure
  Python, without any Qt dependencies.
- `qt` implements `UpdateController`, a thin Qt wrapper that runs the check
  in a background thread and delivers the result through Qt signals on the
  GUI thread.

This module is used by Sigmund Analyst itself (through the
`pyqt_code_editor.components.updater` component) and by the OpenSesame
updater extension.
"""

from .core import (
                   UpdateChecker,
                   UpdateInfo,
                   build_update_script,
                   latest_pypi_version,
                   requires_break_system_packages,
)
from .qt import UpdateController

__all__ = [
    'UpdateChecker',
    'UpdateController',
    'UpdateInfo',
    'build_update_script',
    'latest_pypi_version',
    'requires_break_system_packages',
]
