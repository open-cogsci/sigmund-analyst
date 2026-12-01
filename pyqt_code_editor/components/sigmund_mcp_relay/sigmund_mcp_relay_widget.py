import os
from pathlib import Path
from qtpy.QtWidgets import QFileDialog, QMessageBox
from mcp_relay.agent import InProcessServerProvider, RelayWidget, call_on_gui_thread
import logging
from .servers.mcp_sigmund_analyst import make_mcp as make_mcp_sigmund_analyst
from .servers.mcp_filesystem import make_mcp as make_mcp_filesystem
from .servers.mcp_jasp import make_mcp as make_mcp_jasp
from ... import settings
logger = logging.getLogger(__name__)

# Chromium locks the browser profile while the application runs, so every
# embedding application gets its own profile directory.
BROWSER_PROFILE_DIR = Path.home() / ".config" / "sigmund-analyst" / "browser-profile"


def pick_fs_root() -> str:
    """Ask the user which folder the 'files' server may access.

    Runs on the GUI thread: the args_provider below is invoked on the
    agent's asyncio thread when a session opens, and call_on_gui_thread
    marshals the dialog there. Raising here fails just that one session
    with a 'closed' frame.
    """
    path = QFileDialog.getExistingDirectory(
        None, "Choose a folder that Sigmund is allowed to use",
        settings.current_folder)
    if not path:
        raise RuntimeError("no folder selected; cancelling this session")
    return path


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
                display_name="Execute code",
            ),
            "files": InProcessServerProvider(
                "files",
                make_mcp_filesystem,
                args_provider=lambda: call_on_gui_thread(pick_fs_root),
                args_description=lambda root: f"Access to {root}",
                display_name="Access files and folders",
            ),
            "jasp": InProcessServerProvider(
                "jasp",
                make_mcp_jasp,
                display_name="Perform statistics with JASP",
            )
        }
        return providers
