"""In-process MCP server that lets a remote MCP client (through the Sigmund
MCP relay) work with Sigmund Analyst's editor and execute Python and shell
code.

The execution tools copy the semantics of
``components/sigmund/sigmund_analyst_widget.py`` (Python via the Jupyter
console, shell via ``subprocess``, working directory = the current project
folder, optional user confirmation), but expose them as MCP tools instead of
Sigmund chat commands.

The editor tools (``get_editor_state``, ``open_file``, ``reveal_range``) give
the agent access to the live editor state: which file is active, what the user
has selected, and where the cursor is. This is state that a filesystem server
cannot see. The editor tools deliberately do not write file contents; the
filesystem server is responsible for that, and the editor reload policy (see
``mixins/file_link.py``) picks up external changes.

Threading: the in-process MCP server runs on the relay agent's QThread, while
the editor panel and the Jupyter console live on the GUI thread. All GUI
interaction is therefore marshalled through ``_GuiBridge``, a QObject that
lives on the GUI thread. A tool that needs the GUI posts a request to the GUI
thread's event queue (through a signal connected with ``Qt.QueuedConnection``,
the explicitly thread-safe way to hand work to another thread in Qt) and
blocks on a ``threading.Event`` until the GUI thread has produced a result.

The editor tools are plain blocking calls: they are instantaneous, so there is
no need to hop through ``asyncio.to_thread`` as well. (The MCP SDK requires
tool functions to be coroutines, but a coroutine may block; the SDK runs each
tool call in a worker thread.) Only ``execute_python`` and ``execute_shell``
offload their blocking work, because they can take minutes.
"""

import asyncio
import hashlib
import logging
import os
import subprocess
import threading
import time

from mcp.server import MCPServer
from mcp.types import ToolAnnotations
from qtpy.QtCore import QEventLoop, QObject, Qt, QThread, QTimer, Signal
from qtpy.QtGui import QTextCursor
from qtpy.QtWidgets import QDialog

from .... import settings
from ...sigmund.confirm_run_code_dialog import ConfirmRunCodeDialog

logger = logging.getLogger(__name__)

ACTION_CANCELLED = 'I do not approve this action.'
EXECUTION_TIMEOUT = 5 * 60  # seconds; same as the Sigmund chat widget
MAX_SELECTED_TEXT = 20_000  # characters; guards against a full-file selection
MAX_UNSAVED_BUFFER = 50_000  # characters; guards against huge unsaved buffers


def _working_directory():
    """The current working directory, based on the current project folder.
    Falls back to os.getcwd() if no folder is set.
    """
    folder = settings.current_folder
    return folder if folder is not None else os.getcwd()


def _truncate(text, limit):
    """Return (text, truncated) where text is cut to ``limit`` characters."""
    if len(text) <= limit:
        return text, False
    return text[:limit], True


def _content_hash(text):
    """A short hash of the editor buffer, used to detect stale reads."""
    return hashlib.sha1(text.encode('utf-8', errors='replace')).hexdigest()[:12]


class _GuiBridge(QObject):
    """Marshals editor and execution requests from the relay-agent thread to
    the GUI thread.

    Created on the GUI thread (``make_mcp`` is called from the widget
    constructor), so its slots always run on the GUI thread, where the editor
    panel, the Jupyter console and the confirmation dialog may safely be used.

    Requests are posted by emitting ``_run_requested`` from the calling thread.
The connection is made with ``Qt.QueuedConnection`` (see ``__init__``), so the
slot always runs on the GUI thread regardless of which thread emits; this is
Qt's documented thread-safe way to hand work to another thread.
    """

    _run_requested = Signal(object)

    def __init__(self, editor_panel):
        super().__init__()
        self._editor_panel = editor_panel
        # An explicit queued connection: the slot runs on this object's thread
        # (the GUI thread), no matter which thread emits the signal.
        self._run_requested.connect(self._run_call, Qt.QueuedConnection)

    # ------------------------------------------------------------------
    # Called from the MCP tool (agent) thread; block until the GUI thread
    # has produced a result.
    # ------------------------------------------------------------------
    def call(self, func):
        """Run ``func()`` on the GUI thread and return its result. Blocks
        until the result is ready. Exceptions propagate to the caller.
        """
        if QThread.currentThread() == self.thread():
            return func()
        box = {'event': threading.Event(), 'func': func}
        # Post the call to the GUI thread's event queue. The box carries the
        # callable and (later) the result across threads.
        self._run_requested.emit(box)
        box['event'].wait()
        if box.get('error') is not None:
            raise box['error']
        return box['result']

    def execute_python(self, code):
        """Run Python code in the Jupyter console; blocks until done."""
        return self.call(lambda: self._run_python(code))

    def confirm(self, code, language):
        """Ask the user for confirmation on the GUI thread; blocks until answered.
        Returns True without asking if action review is disabled.
        """
        if not settings.sigmund_mcp_relay_review_actions:
            return True
        return self.call(lambda: self._run_confirm(code, language))

    # ------------------------------------------------------------------
    # Slots: always run on the GUI thread
    # ------------------------------------------------------------------
    @property
    def _app(self):
        """The main window (owns the Jupyter console)."""
        return self._editor_panel.window()

    @property
    def _jupyter_console(self):
        return getattr(self._app, '_jupyter_console', None)

    def _run_call(self, box):
        try:
            box['result'] = box['func']()
        except Exception as e:  # noqa: BLE001  (relayed to the agent thread)
            box['error'] = e
        finally:
            box['event'].set()

    def _run_confirm(self, code, language):
        dialog = ConfirmRunCodeDialog(self._app, code, language)
        return dialog.exec() == QDialog.Accepted

    def _run_python(self, code):
        console = self._jupyter_console
        if console is None:
            return 'Code execution not supported: no Jupyter console found.'
        if not self.confirm(code, 'python'):
            return ACTION_CANCELLED
        app = self._app
        if hasattr(app, '_toggle_dock_widget'):
            app._toggle_dock_widget(console, show=True)
        console.change_directory(_working_directory())
        time.sleep(.5)
        loop = QEventLoop()
        holder = {}

        def on_execution_complete(output, result):
            holder['output'] = output
            if loop.isRunning():
                loop.quit()

        console.execution_complete.connect(on_execution_complete)
        QTimer.singleShot(EXECUTION_TIMEOUT * 1000, loop.quit)  # 5min timeout
        try:
            console.execute_code(code)
            loop.exec()
        finally:
            console.execution_complete.disconnect(on_execution_complete)
        if 'output' not in holder:
            return 'Code execution timed out or failed to return a result.'
        return f'''The following code was executed and generated the output shown below:
<executed_code>
{code}
</executed_code>

<output>
{holder["output"]}
</output>
'''


# ----------------------------------------------------------------------
# Editor helpers. These run on the GUI thread (through ``_GuiBridge.call``).
# ----------------------------------------------------------------------
def _active_editor(editor_panel):
    editor = editor_panel.active_editor()
    if editor is None:
        raise RuntimeError('No editor is currently open or active.')
    return editor


def _line_col(editor, position):
    """Convert a character position in the document to a 1-based
    (line, column) tuple.
    """
    block = editor.document().findBlock(position)
    line = block.blockNumber() + 1
    column = position - block.position() + 1
    return line, column


def _editor_state(editor_panel):
    """A dict describing the active editor, or a minimal dict if no editor is
    open. Runs on the GUI thread.
    """
    editor = editor_panel.active_editor()
    if editor is None:
        return {
            'active_file': None,
            'language': None,
            'modified': None,
            'cursor': None,
            'selection': None,
            'selected_text': None,
            'unsaved_buffer': None,
            'content_hash': None,
            'open_files': _open_files(editor_panel),
        }

    cursor = editor.textCursor()
    text = editor.toPlainText()
    has_selection = cursor.hasSelection()
    selected_text = None
    selection = None
    if has_selection:
        start, end = cursor.selectionStart(), cursor.selectionEnd()
        start_line, start_col = _line_col(editor, start)
        end_line, end_col = _line_col(editor, end)
        selection = {
            'start_line': start_line,
            'start_column': start_col,
            'end_line': end_line,
            'end_column': end_col,
        }
        selected_text, _ = _truncate(
            cursor.selectedText().replace('\u2029', '\n'), MAX_SELECTED_TEXT)

    # The cursor position is the active end of the selection (or the plain
    # cursor position if there is no selection).
    cursor_line, cursor_col = _line_col(editor, cursor.position())

    modified = bool(editor.modified)
    unsaved_buffer = None
    if modified:
        unsaved_buffer, _ = _truncate(text, MAX_UNSAVED_BUFFER)

    return {
        'active_file': editor.code_editor_file_path,
        'language': editor.code_editor_language,
        'modified': modified,
        'cursor': {'line': cursor_line, 'column': cursor_col},
        'selection': selection,
        'selected_text': selected_text,
        'unsaved_buffer': unsaved_buffer,
        'content_hash': _content_hash(text),
        'open_files': _open_files(editor_panel),
    }


def _open_files(editor_panel):
    """A list of dicts, one per open editor tab. Runs on the GUI thread."""
    files = []
    for editor in editor_panel.central_splitter.editors():
        files.append({
            'path': editor.code_editor_file_path,
            'modified': bool(editor.modified),
            'language': editor.code_editor_language,
        })
    return files


def _resolve_path(path):
    """Resolve ``path`` relative to the current working directory."""
    if not path:
        raise ValueError('No path given.')
    if os.path.isabs(path):
        return os.path.normpath(path)
    return os.path.normpath(os.path.join(_working_directory(), path))


def _open_file(editor_panel, path, line=None):
    """Open ``path`` (or switch to it if already open) and optionally move the
    cursor to 1-based ``line``. Runs on the GUI thread.
    """
    path = _resolve_path(path)
    if not os.path.isfile(path):
        raise FileNotFoundError(f'No such file: {path}')
    # EditorPanel.open_file switches to an existing tab if the file is
    # already open, and otherwise opens it in the active tab widget. It
    # takes a 0-based line number.
    editor_panel.open_file(path, line_number=None if line is None else line - 1)
    editor = editor_panel.active_editor()
    if editor is None or editor.code_editor_file_path != path:
        raise RuntimeError(f'Failed to open file: {path}')
    return editor


def _reveal_range(editor_panel, path, start_line, end_line):
    """Open ``path`` and select lines ``start_line`` .. ``end_line`` (1-based,
    inclusive). Runs on the GUI thread.
    """
    editor = _open_file(editor_panel, path, line=start_line)
    document = editor.document()
    # A document whose text ends in a newline has a trailing empty block that
    # is not a real line; don't let the range extend into it.
    block_count = document.blockCount()
    last_block = document.findBlockByNumber(block_count - 1)
    if last_block.text() == '' and block_count > 1:
        block_count -= 1
    start_line = max(1, min(start_line, block_count))
    end_line = max(start_line, min(end_line, block_count))
    first_block = document.findBlockByNumber(start_line - 1)
    last_block = document.findBlockByNumber(end_line - 1)
    cursor = QTextCursor(document)
    # Anchor at the start of the first line, then extend the selection to the
    # end of the last line.
    cursor.setPosition(first_block.position())
    cursor.setPosition(last_block.position() + last_block.length() - 1,
                       QTextCursor.KeepAnchor)
    editor.setTextCursor(cursor)
    editor.centerCursor()
    editor.setFocus()
    return editor


def make_mcp(editor_panel):
    """An MCP server that provides editor access and code execution for
    Sigmund Analyst.

    Returns a factory (called once per relay session by
    ``InProcessServerProvider``) that builds a fresh ``MCPServer``.
    """
    # Created on the GUI thread: all GUI interaction goes through this bridge.
    bridge = _GuiBridge(editor_panel)

    def inner():
        server = MCPServer("sigmund_analyst")

        # --------------------------------------------------------------
        # Editor tools (read-only or navigation only; they never change
        # file contents).
        # --------------------------------------------------------------
        @server.tool(annotations=ToolAnnotations(
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ))
        async def get_editor_state() -> dict:
            """Return the state of the active editor in Sigmund Analyst.

            Call this first when the user refers to "this file", "this
            function" or "the selected code": the returned selection and
            cursor position tell you what the user is looking at.

            Returns a dict with:
            - active_file: path of the active file, or None for an unsaved tab
            - language: the editor language of the active file
            - modified: True if the buffer has unsaved changes
            - cursor: {"line", "column"} of the cursor (1-based)
            - selection: {"start_line", "start_column", "end_line",
              "end_column"} (1-based) or None if no text is selected. Line
              and column are those of the position's line, so a selection that
              runs to the end of a line ends at "end_column" = line length +
              1; the cursor is at the active end of the selection.
            - selected_text: the selected text, or None if no text is selected
            - unsaved_buffer: the full buffer text, but only when modified is
              True (the disk file differs from what the user sees)
            - content_hash: short hash of the buffer; changes whenever the
              buffer changes, so it can be used to detect stale reads
            - open_files: list of {"path", "modified", "language"} for every
              open tab

            The full file contents are deliberately not returned; read them
            from the filesystem server instead. Only text that the filesystem
            cannot see (the selection and unsaved changes) is included.
            """
            return bridge.call(lambda: _editor_state(editor_panel))

        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ))
        async def open_file(path: str, line: int | None = None) -> str:
            """Open a file in Sigmund Analyst, or switch to it if it is
            already open, and give the editor focus.

            Use this to show a file to the user, for example the file that
            contains an error. Relative paths are resolved against the current
            project folder. The file is not modified in any way.

            Args:
                path: path of the file to open
                line: optional 1-based line number to place the cursor on
            """
            def _open():
                editor = _open_file(editor_panel, path, line)
                editor.setFocus()
                return editor.code_editor_file_path
            try:
                opened = bridge.call(_open)
            except FileNotFoundError:
                return f'File not found: {_resolve_path(path)}'
            return f'Opened {opened}' + (
                f' at line {line}' if line is not None else '')

        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ))
        async def reveal_range(path: str, start_line: int,
                               end_line: int) -> str:
            """Open a file in Sigmund Analyst (if not already open), select a
            range of lines so the user sees exactly which code you mean, and
            give the editor focus.

            Use this to point the user at code while you explain or discuss
            it. Relative paths are resolved against the current project
            folder. The file is not modified in any way; only the view
            changes. Lines are 1-based and inclusive, and the range is clamped
            to the length of the file (a trailing newline does not count as an
            extra empty line).

            Args:
                path: path of the file to reveal
                start_line: first line to select (1-based)
                end_line: last line to select (1-based, inclusive)
            """
            def _reveal():
                # Everything that touches the editor (including reading back
                # the selection) must happen on the GUI thread.
                editor = _reveal_range(editor_panel, path, start_line, end_line)
                cursor = editor.textCursor()
                document = editor.document()
                return (document.findBlock(cursor.selectionStart()).blockNumber() + 1,
                        document.findBlock(cursor.selectionEnd()).blockNumber() + 1,
                        editor.code_editor_file_path)
            try:
                first, last, opened = bridge.call(_reveal)
            except FileNotFoundError:
                return f'File not found: {_resolve_path(path)}'
            return f'Revealed lines {first}-{last} of {opened}'

        # --------------------------------------------------------------
        # Execution tools
        # --------------------------------------------------------------
        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ))
        async def execute_python(code: str) -> str:
            """Execute Python code in Sigmund Analyst's Jupyter console.

            The code runs in the Jupyter kernel, in the current working
            directory (the current project folder), and the console output
            is returned. If action review is enabled in the settings, the
            code is first shown in a confirmation dialog.
            """
            # The bridge blocks until the GUI thread has finished executing
            # the code, which can take minutes; keep the event loop free.
            return await asyncio.to_thread(bridge.execute_python, code)

        @server.tool(annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ))
        async def execute_shell(code: str, timeout: int = 30,
                                working_directory: str | None = None) -> str:
            """Execute a shell command and return its output.

            The command runs with shell=True in the given working directory,
            or in the current working directory (the current project folder)
            if none is given. stdout and stderr are returned. If action
            review is enabled in the settings, the command is first shown in
            a confirmation dialog.
            """
            if not bridge.confirm(code, 'shell'):
                return ACTION_CANCELLED
            cwd = working_directory if working_directory else _working_directory()

            def run():
                return subprocess.run(
                    code,
                    shell=True,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    cwd=cwd,
                )

            try:
                result = await asyncio.to_thread(run)
            except subprocess.TimeoutExpired:
                return f'Shell command timed out after {timeout} seconds.'
            except Exception as e:
                return f'Failed to execute shell command: {e}'
            output = result.stdout
            if result.stderr:
                output += f'\nSTDERR:\n{result.stderr}'
            if not output.strip():
                output = '(no output)'
            return f'''The following shell command was executed:
<executed_command>
{code}
</executed_command>

<output>
{output}
</output>
'''

        return server

    return inner
