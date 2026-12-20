from qtpy.QtWidgets import (QTabWidget, QWidget, QToolButton, QMenu,
                            QAction, QHBoxLayout, QFileDialog, QInputDialog,
                            QMessageBox, QProgressDialog, QApplication)
from qtpy.QtCore import Signal, QObject, Qt
import qtawesome as qta
import logging
import threading
from ...environment_manager import environment_manager
from ... import settings
from ...themes import HORIZONTAL_SPACING
from ...widgets import Dock
from .jupyter_console_tab import JupyterConsoleTab
from .kernel_spec_manager import HomeAwareKernelSpecManager
from . import kernel_installer
logger = logging.getLogger(__name__)


class _EnvironmentStarter(QObject):
    """Prepares an environment for use as a kernel on a worker thread.

    Checking for (and installing) ipykernel can take minutes, so it must not
    run on the GUI thread. The work itself is done by ``kernel_installer``
    (pure Python); this class runs it in a thread and reports the outcome
    through a Qt signal, so that the console tab is created on the GUI
    thread.

    Signal:
    finished(dict): ``{'ok': True, ...}`` with the information needed to add
        the console tab, or ``{'ok': False, 'error': message}``.
    """

    finished = Signal(dict)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._thread = None

    def start(self, python_executable, name):
        """Prepare ``python_executable`` on a worker thread. ``name`` is the
        name of the environment to register (remembered), or None to start
        the environment once without remembering it.
        """
        self._thread = threading.Thread(
            target=self._run, args=(python_executable, name), daemon=True)
        self._thread.start()

    def _run(self, python_executable, name):
        try:
            result = kernel_installer.prepare_environment(python_executable, name)
        except kernel_installer.KernelSetupError as e:
            result = {'ok': False, 'error': str(e)}
        except Exception as e:  # noqa: BLE001  (reported to the user)
            logger.exception('Could not start %s', python_executable)
            result = {'ok': False, 'error': str(e) or type(e).__name__}
        self.finished.emit(result)


class JupyterConsole(Dock):
    """Dockable widget containing tabbed Jupyter consoles"""

    execution_complete = Signal(str, object)
    workspace_updated = Signal(dict)

    def __init__(self, parent=None, default_kernel='python3',
                 start_default_kernel=True):
        super().__init__("Jupyter Console", parent)
        self.setObjectName('jupyter_console')
        self.default_kernel = default_kernel

        # ---------------------------------------------------------------------
        # Kernel cache
        # ---------------------------------------------------------------------
        self.available_kernels = {}  # will be filled by refresh_kernel_menu()
        # The kernel names shown in the menu, in menu order
        self.kernel_names = []

        # ---------------------------------------------------------------------
        # UI setup
        # ---------------------------------------------------------------------
        self.tab_widget = QTabWidget()
        self.tab_widget.setTabsClosable(True)
        self.tab_widget.tabCloseRequested.connect(self.close_tab)
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        self.setWidget(self.tab_widget)

        # Corner widget with buttons
        corner_widget = QWidget()
        corner_layout = QHBoxLayout(corner_widget)
        corner_layout.setContentsMargins(0, 0, 0, 0)
        corner_layout.setSpacing(HORIZONTAL_SPACING)

        self.kernel_button = QToolButton()
        self.kernel_button.setIcon(qta.icon('mdi6.plus'))
        self.kernel_button.setToolTip("Add new kernel")
        self.kernel_button.setPopupMode(QToolButton.InstantPopup)
        self.kernel_button.setAutoRaise(True)
        corner_layout.addWidget(self.kernel_button)

        self.restart_button = QToolButton()
        self.restart_button.setIcon(qta.icon('mdi6.restart'))
        self.restart_button.setToolTip("Restart current kernel")
        self.restart_button.clicked.connect(self.restart_current_kernel)
        self.restart_button.setAutoRaise(True)
        corner_layout.addWidget(self.restart_button)

        self.interrupt_button = QToolButton()
        self.interrupt_button.setIcon(qta.icon('mdi6.stop'))
        self.interrupt_button.setToolTip("Interrupt current kernel (Ctrl+C)")
        self.interrupt_button.clicked.connect(self.interrupt_current_kernel)
        self.interrupt_button.setAutoRaise(True)
        corner_layout.addWidget(self.interrupt_button)

        self.tab_widget.setCornerWidget(corner_widget)

        # ---------------------------------------------------------------------
        # Kernel menu
        # ---------------------------------------------------------------------
        self.kernel_menu = QMenu(self.kernel_button)
        self.kernel_button.setMenu(self.kernel_menu)
        self._starter = _EnvironmentStarter(self)
        self._starter.finished.connect(self._on_environment_prepared)
        self._progress_dialog = None
        self.refresh_kernel_menu()

        # ---------------------------------------------------------------------
        # Start with a default kernel
        # ---------------------------------------------------------------------
        if start_default_kernel:
            self.add_console_tab(self.default_kernel)

    # -------------------------------------------------------------------------
    # Helper methods
    # -------------------------------------------------------------------------
    def _on_tab_changed(self, index):
        console_tab = self.tab_widget.widget(index)
        if console_tab:
            console_tab.update_workspace()
            if console_tab.python_executable:
                # None when the kernelspec's interpreter could not be
                # determined; the environment manager would reject it.
                environment_manager.set_environment(console_tab.kernel_name,
                                                    console_tab.python_executable,
                                                    'python')

    # -------------------------------------------------------------------------
    # Kernel menu
    # -------------------------------------------------------------------------
    def refresh_kernel_menu(self):
        """Refresh the list of available kernels and rebuild the kernel menu.

        Returns the names of the Python kernels that are in the menu.
        """
        self.kernel_menu.clear()

        # Get available kernelspecs, minus those whose environment was removed:
        # a dangling spec cannot be started, so it is not offered either.
        kernel_spec_manager = HomeAwareKernelSpecManager()
        self.available_kernels = kernel_installer.drop_dangling_kernel_specs(
            kernel_spec_manager.get_all_specs())
        python_kernels = self._python_kernels(self.available_kernels)
        self.fallback_kernel = next(iter(python_kernels), None)
        for spec_name, spec in python_kernels.items():
            display_name = spec['spec']['display_name']
            action = QAction(display_name, self)
            action.setData(spec_name)
            action.triggered.connect(self.kernel_menu_triggered)
            self.kernel_menu.addAction(action)
        self.kernel_names = list(python_kernels)

        # Start a kernel from a Python executable picked from disk
        self.kernel_menu.addSeparator()
        select_action = QAction(qta.icon('mdi6.folder-open'),
                                'Select Python executable', self)
        select_action.setToolTip(
            'Start a kernel with a Python executable that is not (yet) in this list')
        select_action.triggered.connect(self.select_python_executable)
        self.kernel_menu.addAction(select_action)
        return self.kernel_names

    @staticmethod
    def _python_kernels(available_kernels):
        """``{name: spec}`` for the Python kernels among ``available_kernels``
        (the mapping returned by ``KernelSpecManager.get_all_specs``), in the
        same order.
        """
        return {
            name: spec for name, spec in available_kernels.items()
            if spec['spec'].get('language') == 'python'
        }

    def kernel_menu_triggered(self):
        action = self.sender()
        if action:
            self.add_console_tab(action.data())

    def list_python_kernels(self):
        """The names of the installed Python kernels, as shown in the kernel
        menu (refreshing the menu first). These are the names that
        ``add_console_tab`` accepts.
        """
        return self.refresh_kernel_menu()

    # -------------------------------------------------------------------------
    # Starting a kernel from a Python executable
    # -------------------------------------------------------------------------
    def select_python_executable(self):
        """The "Select Python executable" menu entry: pick an interpreter,
        ask for a name (cancelling the name dialog starts the environment
        once, without remembering it), and start it.
        """
        path, _ = QFileDialog.getOpenFileName(
            self, 'Select Python executable', settings.current_folder or '',
            kernel_installer.python_executable_filter())
        if path:
            self._ask_kernel_name(path)

    def _ask_kernel_name(self, path):
        """Ask for a name for the environment at ``path``, and start the
        environment: under that name when one is given, or without
        remembering it when the dialog is cancelled. Re-asks until the name
        is acceptable, or the dialog is cancelled.
        """
        name = None
        while True:
            name, ok = QInputDialog.getText(
                self, 'Environment name',
                'A name under which to remember this environment.\n'
                'Leave empty or cancel to start the environment only once.',
                text=name)
            if not ok:
                # Cancelled: start once, but do not remember
                self.start_python_executable(path, name=None)
                return
            name = name.strip()
            error = kernel_installer.validate_kernel_name(
                name, self.kernel_names)
            if error is None:
                self.start_python_executable(path, name=name)
                return
            QMessageBox.warning(self, 'Invalid name', error)
            # Keep the invalid name as the starting point of the re-ask

    def start_python_executable(self, path, name=None):
        """Start a kernel for the Python executable at ``path``.

        ``name`` is the name under which to remember the environment (its
        kernelspec is installed in the user's kernel directory); when None,
        the environment is started once and not remembered.

        ipykernel is installed into the environment if it is missing, which
        can take a while: this happens on a worker thread, behind a modal
        progress dialog. Returns True if the environment is being prepared,
        False if a preparation is already in progress.
        """
        if not kernel_installer.is_python_executable(path):
            QMessageBox.warning(
                self, 'Not a Python executable',
                f'{path} is not an existing file.')
            return False
        if self._is_preparing_environment():
            QMessageBox.information(
                self, 'Please wait',
                'Another environment is still being prepared. '
                'Please wait until it has finished.')
            return False
        QApplication.setOverrideCursor(Qt.WaitCursor)
        self._progress_dialog = QProgressDialog(
            f'Preparing environment {name or path} ...',
            None, 0, 0, self)
        self._progress_dialog.setWindowTitle('Starting kernel')
        self._progress_dialog.setWindowModality(Qt.WindowModal)
        self._progress_dialog.setMinimumDuration(0)
        self._progress_dialog.show()
        self._starter.start(path, name)
        return True

    def _is_preparing_environment(self):
        thread = self._starter._thread
        return thread is not None and thread.is_alive()

    def prepare_kernel_off_thread(self, path, name=None):
        """Prepare the environment of the Python executable at ``path`` for
        use as a kernel, without any dialogs, and return the result of
        ``kernel_installer.prepare_environment`` (a dict; pass it to
        ``add_prepared_kernel`` on the GUI thread to open the console tab).

        For callers that are off the GUI thread (the MCP server's
        ``start_python_kernel`` tool), because checking for and installing
        ipykernel can take minutes. Touches no widgets, except for reading
        whether another environment is being prepared.

        Raises KernelSetupError when the environment cannot be prepared, and
        RuntimeError when another environment is being prepared.
        """
        if self._is_preparing_environment():
            raise RuntimeError(
                'Another environment is still being prepared. '
                'Please wait until it has finished.')
        return kernel_installer.prepare_environment(path, name)

    def add_prepared_kernel(self, result):
        """Add a console tab for an environment that ``kernel_installer
        .prepare_environment`` has prepared. Runs on the GUI thread, and is
        quick: the tab's kernel is started asynchronously by qtconsole.
        """
        if result['name'] is not None:
            # A remembered environment: show it in the menu from now on
            self.refresh_kernel_menu()
            if result['kernel_name'] not in self.available_kernels:
                # Should not happen: the kernelspec was just installed. Do not
                # silently fall back to another kernel, which would start
                # the wrong environment without anyone noticing.
                raise kernel_installer.KernelSetupError(
                    f"The kernel {result['kernel_name']!r} was registered, "
                    'but it is not among the available kernels.')
        return self.add_console_tab(
            result['kernel_name'],
            kernel_spec_manager=result.get('kernel_spec_manager'),
            python_executable=result['python_executable'],
            display_name=result['display_name'],
            temporary_spec_dir=result.get('temporary_spec_dir'))

    def _close_progress_dialog(self):
        if self._progress_dialog is not None:
            self._progress_dialog.close()
            self._progress_dialog.deleteLater()
            self._progress_dialog = None
            QApplication.restoreOverrideCursor()

    def _on_environment_prepared(self, result):
        """The worker thread has finished preparing an environment: close the
        progress dialog and add the console tab (or show the error).
        """
        self._close_progress_dialog()
        if not result['ok']:
            QMessageBox.warning(
                self, 'Could not start kernel',
                f'The environment could not be started:\n\n{result["error"]}')
            return
        self.add_prepared_kernel(result)

    def add_console_tab(self, kernel_name, *, kernel_spec_manager=None,
                        python_executable=None, display_name=None,
                        temporary_spec_dir=None):
        """Add a new console tab with the specified kernel.

        Args:
            kernel_name: the name of the kernelspec to start.
            kernel_spec_manager: see JupyterConsoleTab.
            python_executable: see JupyterConsoleTab.
            display_name: the tab title; defaults to the kernelspec's
                display name, or ``kernel_name``.
            temporary_spec_dir: see JupyterConsoleTab.

        Falls back to the first available kernel if the requested one is
        invalid (i.e. not an installed kernelspec and no kernelspec manager
        of its own was given).
        """
        own_spec = kernel_spec_manager is not None
        if not own_spec and kernel_name not in self.available_kernels:
            if self.available_kernels:
                logger.warning(
                    "Requested kernel '%s' not found. "
                    "Falling back to '%s'.", kernel_name, self.fallback_kernel
                )
                kernel_name = self.fallback_kernel
            else:
                logger.error("No available kernels found. Cannot create console tab.")
                return None
        if display_name is None:
            spec = self.available_kernels.get(kernel_name, None)
            if spec is not None:
                display_name = spec['spec']['display_name']

        console_tab = JupyterConsoleTab(
            kernel_name=kernel_name, parent=self,
            kernel_spec_manager=kernel_spec_manager,
            python_executable=python_executable,
            display_name=display_name,
            temporary_spec_dir=temporary_spec_dir)
        console_tab.execution_complete.connect(self.handle_execution_complete)
        console_tab.cell_finished.connect(self.handle_cell_finished)
        console_tab.workspace_updated.connect(self.handle_workspace_updated)
        index = self.tab_widget.addTab(console_tab, console_tab.display_name)
        self.tab_widget.setCurrentIndex(index)
        return console_tab

    # -------------------------------------------------------------------------
    # Tab / kernel management
    # -------------------------------------------------------------------------
    def close_tab(self, index):
        widget = self.tab_widget.widget(index)
        if widget:
            widget.shutdown_kernel()
            self.tab_widget.removeTab(index)
            if self.tab_widget.count() == 0:
                self.add_console_tab(self.default_kernel)

    def get_current_console(self):
        return self.tab_widget.currentWidget()

    def active_kernel_info(self):
        """Information about the kernel of the current console tab, as a
        dict (or None if there is no console tab). See ``_kernel_info``.
        """
        return self._kernel_info(self.get_current_console())

    def _kernel_info(self, console_tab):
        if console_tab is None:
            return None
        try:
            kernel_pid = self._kernel_pid(console_tab)
        except Exception:  # noqa: BLE001  (informational only)
            kernel_pid = None
        return {
            'name': console_tab.kernel_name,
            'display_name': console_tab.display_name,
            'python_executable': console_tab.python_executable,
            'language': 'python',
            'kernel_pid': kernel_pid,
            'tab_title': self.tab_widget.tabText(
                self.tab_widget.indexOf(console_tab)),
            'tab_index': self.tab_widget.indexOf(console_tab),
            'tab_count': self.tab_widget.count(),
            'other_kernels': [
                self.tab_widget.tabText(i) for i in range(self.tab_widget.count())
                if self.tab_widget.widget(i) is not console_tab
            ],
        }

    @staticmethod
    def _kernel_pid(console_tab):
        """The process id of the kernel process, if it is running."""
        process = getattr(console_tab.kernel_manager, 'provisioner', None)
        process = getattr(process, 'process', None)
        if process is None:
            return None
        return process.pid

    def restart_current_kernel(self):
        console = self.get_current_console()
        if console:
            logger.info("Restarting current kernel")
            if console.restart_kernel():
                logger.info("Kernel restart initiated")
            else:
                logger.warning("Failed to restart kernel")

    def interrupt_current_kernel(self):
        console = self.get_current_console()
        if console:
            logger.info("Interrupting current kernel")
            if console.interrupt_kernel():
                logger.info("Interrupt signal sent to kernel")
            else:
                logger.warning("Failed to interrupt kernel")

    # -------------------------------------------------------------------------
    # Execution helpers
    # -------------------------------------------------------------------------
    def execute_code(self, code, silent=False):
        console = self.get_current_console()
        if console:
            (console.execute_silently if silent else console.execute_code)(code)

    def execute_file(self, filepath):
        console = self.get_current_console()
        if console:
            console.execute_file(filepath)

    def change_directory(self, directory):
        console = self.get_current_console()
        return console.change_directory(directory) if console else False

    # -------------------------------------------------------------------------
    # Signals
    # -------------------------------------------------------------------------
    cell_finished = Signal(str, object)

    def handle_cell_finished(self, msg_id, content):
        self.cell_finished.emit(msg_id, content)

    def handle_execution_complete(self, output, result):
        self.execution_complete.emit(output, result)

    def handle_workspace_updated(self, data):
        self.workspace_updated.emit(data)
