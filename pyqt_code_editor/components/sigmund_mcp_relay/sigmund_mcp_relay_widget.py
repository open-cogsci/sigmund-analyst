import logging
import os
from pathlib import Path

from qtpy.QtCore import QSettings
from qtpy.QtWidgets import QFileDialog, QMessageBox

from mcp_relay.agent import (InProcessServerProvider, RelayWidget,
                             call_on_gui_thread)

from ... import settings
from .servers.mcp_jasp import make_mcp as make_mcp_jasp
from .servers.mcp_filesystem import make_mcp as make_mcp_filesystem
from .servers.mcp_sigmund_analyst import make_mcp as make_mcp_sigmund_analyst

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
