import logging
from pathlib import Path

from qtpy.QtCore import QSettings
from qtpy.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                            QHBoxLayout, QLabel, QRadioButton,
                            QVBoxLayout)

from mcp_relay.agent import (InProcessServerProvider, RelayWidget,
                             call_on_gui_thread)

from ... import settings
from .servers.mcp_jasp import make_mcp as make_mcp_jasp
from .servers.mcp_filesystem import (
    READ_ONLY, READ_WRITE, make_mcp as make_mcp_filesystem,
)
from .servers.mcp_sigmund_analyst import (EXECUTION_ALLOW, EXECUTION_CONFIRM,
                                          EXECUTION_DISABLED, EXECUTION_POLICIES,
                                          make_mcp as make_mcp_sigmund_analyst)

logger = logging.getLogger(__name__)

# Chromium locks the browser profile while the application runs, so every
# embedding application gets its own profile directory.
BROWSER_PROFILE_DIR = Path.home() / ".config" / "sigmund-analyst" / "browser-profile"

# Start arguments of MCP servers (e.g. the folder the 'files' server may
# access) are persisted here, so a choice survives application restarts. The
# Settings class lists its known settings up front, which does not suit
# arguments that exist only for servers that happen to be configured; so a
# plain QSettings instance is used, pointing at the application's existing
# settings file (same organization and application). The keys are not shown
# in the settings panel.
MCP_ARGS_SETTINGS = QSettings("cogscinl", "Sigmund Analyst")


class FilesystemConfigDialog(QDialog):
    """Choose the filesystem root and whether mutations are permitted."""

    def __init__(self, parent=None, current: dict | str | None = None):
        super().__init__(parent)
        self.setWindowTitle('Configure file and folder access')
        if isinstance(current, dict):
            current_root = current.get('root')
            current_policy = current.get('policy', READ_ONLY)
        else:
            current_root = current
            current_policy = READ_ONLY
        if isinstance(current_root, (list, tuple)):
            current_root = current_root[0] if current_root else None

        layout = QVBoxLayout(self)
        intro = QLabel('Specify which folder Sigmund is allowed to access.', self)
        intro.setWordWrap(True)
        layout.addWidget(intro)

        folder_row = QHBoxLayout()
        self._folder_label = QLabel(current_root or 'No folder selected', self)
        self._folder_label.setWordWrap(True)
        folder_row.addWidget(self._folder_label, 1)
        self._browse_button = QDialogButtonBox(self)
        browse = self._browse_button.addButton(
            'Choose folder…', QDialogButtonBox.ActionRole)
        browse.clicked.connect(self._choose_folder)
        folder_row.addWidget(self._browse_button)
        layout.addLayout(folder_row)

        self._write_access = QCheckBox(
            'Allow Sigmund to create, edit, move, and delete files and folders.', self)
        self._write_access.setChecked(current_policy == READ_WRITE)
        layout.addWidget(self._write_access)
        self._buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addStretch()
        layout.addWidget(self._buttons)
        self._write_access.toggled.connect(self._update_ui)
        self._root = current_root
        self._update_ui()

    def _choose_folder(self) -> None:
        path = QFileDialog.getExistingDirectory(
            self, 'Choose a folder that Sigmund is allowed to use',
            self._root or settings.current_folder)
        if path:
            self._root = path
            self._update_ui()

    def _update_ui(self) -> None:
        self._folder_label.setText(self._root or 'No folder selected')
        allowed = self._write_access.isChecked()
        self._buttons.button(QDialogButtonBox.Ok).setEnabled(
            bool(self._root))

    def config(self) -> dict | None:
        """Return one serializable argument for the in-process provider."""
        if not self._root:
            return None
        return {
            'root': self._root,
            'policy': READ_WRITE if self._write_access.isChecked() else READ_ONLY,
        }


def pick_fs_root(current=None) -> dict | None:
    """Ask for the filesystem root and access policy on the GUI thread.

    This is called only when the user presses Configure, never merely because
    a chat lists tools. Cancelling leaves the server unconfigured. The returned
    dictionary is persisted by the relay and passed as one factory argument.
    """
    dialog = FilesystemConfigDialog(current=current)
    if dialog.exec() != QDialog.Accepted:
        return None
    config = dialog.config()
    if config is not None:
        settings.current_folder = config['root']
    return config


def describe_fs_root(args) -> str:
    """Show the configured root and policy in the relay widget."""
    if isinstance(args, dict):
        root = args.get('root', args)
        policy = args.get('policy', READ_ONLY)
        if isinstance(root, (list, tuple)):
            root = ', '.join(map(str, root))
        label = 'read/write' if policy == READ_WRITE else 'read-only'
        return f'{root} ({label})'
    # Legacy persisted folder-only configurations are READ_ONLY.
    return f'{args} (read-only)'


class ExecutionPolicyDialog(QDialog):
    """Asks whether, and how, Sigmund may run code through the Sigmund
    Analyst server.

    Three mutually exclusive radio buttons, each with its explanation. The
    safest option (confirm every command) is the default. The unconfirmed
    option grants an AI agent unrestricted access to the system, so it is
    only accepted after the user has ticked a separate acknowledgement.
    """

    ACKNOWLEDGEMENT = '''I understand that this gives an AI unrestricted access to my computer.
This includes reading, modifying, and deleting any and all files.'''

    def __init__(self, parent=None, current: str | None = None):
        super().__init__(parent)
        self.setWindowTitle('Allow code execution')
        layout = QVBoxLayout(self)
        intro = QLabel('Allow Sigmund to execute Python and shell commands on your computer?')
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._radios = {
            EXECUTION_DISABLED: QRadioButton('Do not allow'),
            EXECUTION_CONFIRM: QRadioButton('Allow but confirm each time'),
            EXECUTION_ALLOW: QRadioButton('Allow without confirmation'),
        }
        self._hints = {}
        for policy in EXECUTION_POLICIES:
            radio = self._radios[policy]
            layout.addWidget(radio)

        self._ack = QCheckBox(self.ACKNOWLEDGEMENT)
        # Aligned with the hints above it (a QCheckBox has no indent of its own)
        ack_row = QHBoxLayout()
        ack_row.setContentsMargins(24, 0, 0, 0)
        ack_row.addWidget(self._ack)
        layout.addLayout(ack_row)
        layout.addStretch()

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self._buttons.accepted.connect(self.accept)
        self._buttons.rejected.connect(self.reject)
        layout.addWidget(self._buttons)

        checked = current if current in EXECUTION_POLICIES else EXECUTION_CONFIRM
        self._radios[checked].setChecked(True)
        self._ack.toggled.connect(self._update_ui)
        for radio in self._radios.values():
            radio.toggled.connect(self._update_ui)
        self._update_ui()

    def policy(self) -> str:
        """The selected policy. Only meaningful once the dialog was accepted."""
        for policy, radio in self._radios.items():
            if radio.isChecked():
                return policy
        return EXECUTION_CONFIRM

    def _update_ui(self):
        """The acknowledgement only applies to (and is only required for) the
        unconfirmed option; OK stays disabled until it is ticked."""
        unconfirmed = self._radios[EXECUTION_ALLOW].isChecked()
        self._ack.setVisible(unconfirmed)
        self._ack.setEnabled(unconfirmed)
        self._buttons.button(QDialogButtonBox.Ok).setEnabled(
            not unconfirmed or self._ack.isChecked())


def pick_execution_policy(current=None) -> str | None:
    """Ask the user whether, and how, Sigmund may run code.

    This is the Sigmund Analyst server's args_provider. It only runs when the
    user presses the row's Configure button -- never because the chat merely
    connected to the server (see pick_fs_root). Cancelling returns None, which
    leaves the server unconfigured. ``current`` is the policy to pre-select
    (the previously chosen one, when reconfiguring).
    """
    dialog = ExecutionPolicyDialog(current=current)
    if dialog.exec() != QDialog.Accepted:
        return None
    return dialog.policy()


def describe_execution_policy(policy) -> str:
    """The Sigmund Analyst server's configuration as shown in the widget."""
    return {
        EXECUTION_DISABLED: 'Not allowed',
        EXECUTION_CONFIRM: 'Allowed with confirmation',
        EXECUTION_ALLOW: '⚠ Allowed without confirmation',
    }.get(policy, f'Unknown execution policy: {policy}')


class SigmundMCPRelayWidget(RelayWidget):

    def __init__(self, parent, editor_panel):
        self._editor_panel = editor_panel
        super().__init__(parent,
              relay_url=settings.sigmund_mcp_relay_url,
              providers=self.providers(),
              browser_profile_dir=BROWSER_PROFILE_DIR)
        self._switch_version_button.hide()

    def _make_filesystem_server(self, *args):
        """Accept new single-dict and legacy positional root configurations."""
        config = args[0] if len(args) == 1 else list(args)
        return make_mcp_filesystem(config)

    def providers(self):
        providers = {
            "sigmund-analyst": InProcessServerProvider(
                "sigmund-analyst",
                make_mcp_sigmund_analyst(self._editor_panel),
                args_provider=lambda: call_on_gui_thread(pick_execution_policy),
                args_description=describe_execution_policy,
                args_unresolved_description="Code execution is not configured yet",
                args_settings=MCP_ARGS_SETTINGS,
                display_name="Execute Code",
            ),
            "files": InProcessServerProvider(
                "files",
                self._make_filesystem_server,
                args_provider=lambda: call_on_gui_thread(
                    lambda: pick_fs_root(
                        self._file_provider.resolved_args
                        if hasattr(self, '_file_provider') else None)),
                args_description=describe_fs_root,
                args_unresolved_description="No folder specified yet",
                args_settings=MCP_ARGS_SETTINGS,
                display_name="Access Files and Folders",
            ),
            "jasp": InProcessServerProvider(
                "jasp",
                make_mcp_jasp,
                display_name="Perform Statistics with JASP",
            )
        }
        self._file_provider = providers['files']
        return providers
