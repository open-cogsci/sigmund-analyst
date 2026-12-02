"""This component checks whether the packages that Sigmund Analyst depends
on can be updated through pip. If updates are found, a button appears in the
toolbar, which opens the updater dock. From there, the user can run an
update script in the Jupyter console.

The actual update-checking logic is implemented by the
`pyqt_code_editor.pypi_updater` module, which is shared with the OpenSesame
updater extension.
"""

import logging

import qtawesome as qta
from qtpy.QtCore import Qt, Signal
from qtpy.QtWidgets import (
    QAction,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ... import settings
from ...code_editors import create_editor
from ...pypi_updater import UpdateController
from ...themes import HORIZONTAL_SPACING, OUTER_CONTENT_MARGINS
from ...widgets import Dock

logger = logging.getLogger(__name__)


def packages_from_settings():
    """Returns the list of packages that should be checked for updates, as
    specified by the updater_packages setting, which is a comma-separated
    string of package names.
    """
    value = settings.updater_packages
    if isinstance(value, str):
        return [pkg.strip() for pkg in value.split(',') if pkg.strip()]
    return list(value)


class Updater(Dock):
    """A dockable widget that shows the packages that can be updated through
    pip, and that allows the user to run an update script in the Jupyter
    console.
    """

    # Emitted when the user wants to run the update script in the console.
    # The app connects this to the Jupyter console.
    run_requested = Signal(str)
    # The delay (ms) after startup before an update check is performed
    CHECK_DELAY = 5000

    def __init__(self, parent):
        super().__init__('Updater', parent)
        self.setObjectName('updater')
        self._controller = None
        self._setup_ui()

    def _setup_ui(self):
        central = QWidget()
        vlayout = QVBoxLayout(central)
        vlayout.setContentsMargins(*OUTER_CONTENT_MARGINS)
        # A header with buttons to check again and to run the update script
        header = QWidget()
        hlayout = QHBoxLayout(header)
        hlayout.setContentsMargins(0, 0, 0, 0)
        hlayout.setSpacing(HORIZONTAL_SPACING)
        hlayout.addWidget(QLabel('Some packages can be updated:'))
        hlayout.addStretch()
        self._check_button = QPushButton('Check again')
        self._check_button.clicked.connect(self.check_for_updates)
        hlayout.addWidget(self._check_button)
        self._run_button = QPushButton(qta.icon('mdi6.update'),
                                       'Run update script')
        self._run_button.clicked.connect(self._run_script)
        hlayout.addWidget(self._run_button)
        vlayout.addWidget(header)
        # An editor that shows the update script, which the user can edit
        # before running it
        self._editor = create_editor(language='markdown', parent=central)
        vlayout.addWidget(self._editor)
        self.setWidget(central)

    def register_toolbar(self, toolbar):
        """Adds a button to the toolbar that opens the updater dock. The
        button is hidden until updates have been found.
        """
        self._update_action = QAction(qta.icon('mdi6.update', color='orange'),
                                      'Install updates …', self)
        self._update_action.setToolTip('Click to see available updates')
        self._update_action.triggered.connect(self._show_updater)
        self._update_action.setVisible(False)
        toolbar.addAction(self._update_action)

    def check_for_updates(self):
        """Checks, in a background thread, whether any packages can be
        updated. Does nothing if the updater is disabled in the settings, or
        if no packages have been configured.
        """
        if not settings.updater_enabled:
            logger.info('the updater is disabled')
            return
        packages = packages_from_settings()
        if not packages:
            logger.info('no packages to check')
            return
        if self._controller is not None and self._controller.is_running:
            logger.info('an update check is already in progress')
            return
        self._controller = UpdateController(
            packages, prereleases=settings.updater_prereleases)
        self._controller.updates_found.connect(self._on_updates_found)
        self._controller.check_failed.connect(self._on_check_failed)
        self._controller.start()

    def _on_updates_found(self, updates):
        logger.info(f'{len(updates)} updates found')
        self._update_action.setVisible(bool(updates))
        if not updates:
            self._editor.setPlainText('# No packages can be updated.')
            return
        self._editor.setPlainText(self._controller.update_script())

    def _on_check_failed(self, msg):
        logger.warning(f'update check failed: {msg}')
        self._check_button.setEnabled(True)

    def _show_updater(self, *args):
        self.show()
        self.raise_()

    def _run_script(self):
        self._update_action.setVisible(False)
        script = self._editor.toPlainText()
        if not script.strip():
            return
        self.run_requested.emit(script)
