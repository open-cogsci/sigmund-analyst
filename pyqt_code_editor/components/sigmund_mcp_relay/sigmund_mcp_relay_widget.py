import logging
from pathlib import Path

from qtpy.QtCore import QSettings
from qtpy.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog,
                            QHBoxLayout, QLabel, QMessageBox, QRadioButton,
                            QVBoxLayout)

from mcp_relay.agent import (InProcessServerProvider, RelayWidget,
                             call_on_gui_thread)

from ... import settings
from .servers.mcp_jasp import make_mcp as make_mcp_jasp
from .servers.mcp_filesystem import make_mcp as make_mcp_filesystem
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


def pick_fs_root() -> str | None:
    """Ask the user which folder the 'files' server may access.

    This is the 'files' server's args_provider, and it only runs when the
    user presses the row's Configure button (in the Sigmund dock) -- never
    because the chat merely connected to the server to list its tools, which
    LibreChat does for every server on startup. Cancelling the dialog returns
    None, which leaves the server unconfigured ("No folder specified yet")
    until the user tries again. A chosen folder is persisted by the relay
    package (see MCP_ARGS_SETTINGS), so this is normally a one-time step.
    """
    path = QFileDialog.getExistingDirectory(
        None, "Choose a folder that Sigmund is allowed to use",
        settings.current_folder)
    if not path:
        return None
    settings.current_folder = path  # the next dialog starts here
    return path


def describe_fs_root(args) -> str:
    """The 'files' server's configuration as shown in the widget: the full
    folder path (the widget middle-elides it when it does not fit)."""
    return str(args)


class ExecutionPolicyDialog(QDialog):
    """Asks whether, and how, Sigmund may run code through the Sigmund
    Analyst server.

    Three mutually exclusive radio buttons, each with its explanation. The
    safest option (confirm every command) is the default. The unconfirmed
    option grants an AI agent unrestricted access to the system, so it is
    only accepted after the user has ticked a separate acknowledgement.
    """

    ACKNOWLEDGEMENT = 'I understand that this gives an AI uncontrolled access to my computer'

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
        self.switch_to_sigmund_2.connect(self._switch_to_sigmund_2)

    def _switch_to_sigmund_2(self):
        settings.sigmund_mcp_relay_enabled = False
        QMessageBox.information(
            self,
            "Restart required",
            "Please restart the app to switch to Sigmund 2."
        )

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
                make_mcp_filesystem,
                args_provider=lambda: call_on_gui_thread(pick_fs_root),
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
        return providers
