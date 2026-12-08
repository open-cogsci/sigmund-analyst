"""Tests for the editor tools of the Sigmund Analyst MCP server, and for the
auto-reload policy of the file-link mixin.

The editor tools are exercised through the real MCP client/server protocol
(``mcp.client.session`` over in-memory anyio streams, as the relay does), so
that the tool coroutines run on a non-GUI thread, just like they do when the
server is served by the relay agent. The GUI side runs on the pytest main
thread, which pumps Qt events while a tool call is in flight.

The ``EditorPanel`` is module-scoped and *reset* between tests rather than
destroyed: the IDE assumes the panel lives for the lifetime of the
application, and tearing it down between tests leaves Qt in a fragile state.
"""
import asyncio
import json
import os
import threading

import pytest
from qtpy.QtCore import QEvent
from qtpy.QtGui import QTextCursor

from pyqt_code_editor import settings
from pyqt_code_editor.components.editor_panel import EditorPanel
from pyqt_code_editor.components.sigmund_mcp_relay.servers import (
    mcp_sigmund_analyst,
)
from pyqt_code_editor.mixins import file_link


@pytest.fixture(scope='module')
def editor_panel(qapp):
    """A single EditorPanel for the whole module, reset before each use."""
    panel = EditorPanel()
    panel.show()
    qapp.processEvents()
    yield panel
    # Final teardown: discard unsaved changes (a modified tab would otherwise
    # open a modal "save changes?" dialog), then let Qt delete the widgets.
    for tab_widget in panel.central_splitter.tab_widgets():
        for editor in tab_widget.editors():
            editor.set_modified(False)
        tab_widget.close_all_tabs()
    panel.close()
    panel.deleteLater()
    qapp.processEvents()
    qapp.sendPostedEvents(None, QEvent.DeferredDelete)
    qapp.processEvents()


@pytest.fixture
def clean_panel(editor_panel, qapp):
    """The module-scoped panel, brought back to its initial state: a single
    empty, unmodified "Untitled" tab.
    """
    for tab_widget in editor_panel.central_splitter.tab_widgets():
        for editor in tab_widget.editors():
            editor.set_modified(False)
        tab_widget.close_all_tabs()
    qapp.processEvents()
    # Closing the last tab makes the panel open a fresh empty tab itself.
    qapp.processEvents()
    editor_panel._active_editor = None
    yield editor_panel


class _PumpedSession:
    """Wraps a ClientSession whose event loop runs on another thread, and
    pumps Qt events on the GUI thread while waiting for a result.
    """

    def __init__(self, session, loop, qapp):
        self._session = session
        self._loop = loop
        self._qapp = qapp

    def _run(self, coro):
        fut = asyncio.run_coroutine_threadsafe(coro, self._loop)
        while not fut.done():
            self._qapp.processEvents()
            threading.Event().wait(0.002)
        return fut.result()

    def call_tool(self, name, arguments=None):
        return self._run(self._session.call_tool(name, arguments or {}))

    def list_tools(self):
        return self._run(self._session.list_tools())


@pytest.fixture
def mcp_session(clean_panel, qapp):
    """An MCP client session connected to the server built by ``make_mcp``.
    The server and the client's event loop run on a background thread, like
    the relay agent does; the pytest thread remains the GUI thread.
    """
    import anyio
    from mcp.client.session import ClientSession

    server = mcp_sigmund_analyst.make_mcp(clean_panel)()
    lowlevel = server._lowlevel_server
    holder = {}

    def run():
        async def main():
            holder['loop'] = asyncio.get_running_loop()
            done = asyncio.Event()
            holder['done'] = done
            to_server_send, to_server_recv = anyio.create_memory_object_stream(100)
            from_server_send, from_server_recv = anyio.create_memory_object_stream(100)
            server_task = asyncio.create_task(lowlevel.run(
                to_server_recv, from_server_send,
                lowlevel.create_initialization_options()))
            try:
                async with ClientSession(
                        from_server_recv, to_server_send,
                        read_timeout_seconds=10) as client:
                    await client.initialize()
                    holder['session'] = client
                    await done.wait()
            finally:
                server_task.cancel()
        asyncio.run(main())

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    for _ in range(500):
        qapp.processEvents()
        if 'session' in holder:
            break
        threading.Event().wait(0.01)
    assert 'session' in holder, 'MCP session did not start'

    yield _PumpedSession(holder['session'], holder['loop'], qapp)

    # Shut the session down *before* the panel is touched again, so that
    # nothing on the background thread can reach a Qt object afterwards.
    holder['loop'].call_soon_threadsafe(holder['done'].set)
    thread.join(timeout=5)
    assert not thread.is_alive(), 'MCP background thread did not shut down'
    qapp.processEvents()


def _write(tmp_path, name, text):
    path = tmp_path / name
    path.write_text(text, encoding='utf-8')
    return str(path)


def _text(result):
    for block in result.content:
        if getattr(block, 'type', None) == 'text':
            return block.text
    raise AssertionError(f'no text block in {result}')


def _state(session):
    result = session.call_tool('get_editor_state')
    if getattr(result, 'structuredContent', None) is not None:
        return result.structuredContent
    return json.loads(_text(result))


# ----------------------------------------------------------------------
# get_editor_state
# ----------------------------------------------------------------------
def test_editor_state_empty_panel(mcp_session):
    state = _state(mcp_session)
    # The panel starts with a single unsaved, unmodified "Untitled" tab,
    # which is a real editor (just not linked to a file).
    assert state['active_file'] is None
    assert state['modified'] is False
    assert state['cursor'] == {'line': 1, 'column': 1}
    assert state['selection'] is None
    assert state['selected_text'] is None
    assert state['unsaved_buffer'] is None
    assert len(state['open_files']) == 1
    assert state['open_files'][0]['path'] is None


def test_editor_state_after_open(mcp_session, tmp_path):
    path = _write(tmp_path, 'foo.py', 'a = 1\nb = 2\nc = 3\n')
    mcp_session.call_tool('open_file', {'path': path})
    state = _state(mcp_session)
    assert state['active_file'] == path
    assert state['language'] == 'python'
    assert state['modified'] is False
    assert state['selection'] is None
    assert state['selected_text'] is None
    assert state['unsaved_buffer'] is None  # no unsaved changes
    assert state['content_hash']
    assert [f['path'] for f in state['open_files']] == [path]


def test_editor_state_selection_and_cursor(mcp_session, tmp_path):
    path = _write(tmp_path, 'foo.py', 'alpha\nbeta\ngamma\n')
    mcp_session.call_tool(
        'reveal_range', {'path': path, 'start_line': 2, 'end_line': 3})
    state = _state(mcp_session)
    # reveal_range selects the text of the lines, without the final line's
    # trailing newline, so the selection ends one past "gamma".
    assert state['selection'] == {
        'start_line': 2, 'start_column': 1, 'end_line': 3, 'end_column': 6}
    assert state['selected_text'] == 'beta\ngamma'
    # The cursor sits at the active end of the selection
    assert state['cursor'] == {'line': 3, 'column': 6}


def test_editor_state_unsaved_buffer(mcp_session, clean_panel, tmp_path):
    path = _write(tmp_path, 'foo.py', 'original\n')
    mcp_session.call_tool('open_file', {'path': path})
    editor = clean_panel.active_editor()
    editor.setPlainText('original\nplus unsaved\n')
    editor.set_modified(True)
    state = _state(mcp_session)
    assert state['modified'] is True
    assert state['unsaved_buffer'] == 'original\nplus unsaved\n'
    assert state['content_hash'] != mcp_sigmund_analyst._content_hash('original\n')


def test_editor_state_selection_truncated(mcp_session, clean_panel, tmp_path):
    mcp_session.call_tool(
        'open_file', {'path': _write(tmp_path, 'big.txt', 'x' * 50000)})
    editor = clean_panel.active_editor()
    cursor = editor.textCursor()
    cursor.select(QTextCursor.Document)
    editor.setTextCursor(cursor)
    assert len(_state(mcp_session)['selected_text']) == \
        mcp_sigmund_analyst.MAX_SELECTED_TEXT


# ----------------------------------------------------------------------
# open_file
# ----------------------------------------------------------------------
def test_open_file_relative_and_line(mcp_session, tmp_path):
    path = _write(tmp_path, 'foo.py', 'l1\nl2\nl3\n')
    old_folder = settings.current_folder
    settings.current_folder = str(tmp_path)
    try:
        text = _text(mcp_session.call_tool('open_file', {'path': 'foo.py', 'line': 3}))
    finally:
        settings.current_folder = old_folder
    assert text == f'Opened {path} at line 3'
    assert _state(mcp_session)['active_file'] == path
    # open_file with a line jumps to it, which selects the whole line
    assert _state(mcp_session)['selection']['start_line'] == 3


def test_open_file_switches_to_existing_tab(mcp_session, tmp_path):
    a = _write(tmp_path, 'a.py', 'a\n')
    b = _write(tmp_path, 'b.py', 'b\n')
    mcp_session.call_tool('open_file', {'path': a})
    mcp_session.call_tool('open_file', {'path': b})
    assert _state(mcp_session)['active_file'] == b
    mcp_session.call_tool('open_file', {'path': a})
    state = _state(mcp_session)
    assert state['active_file'] == a
    assert len(state['open_files']) == 2


def test_open_file_missing(mcp_session, tmp_path):
    text = _text(mcp_session.call_tool(
        'open_file', {'path': str(tmp_path / 'nope.py')}))
    assert text.startswith('File not found:')


# ----------------------------------------------------------------------
# reveal_range
# ----------------------------------------------------------------------
def test_reveal_range(mcp_session, clean_panel, tmp_path):
    path = _write(tmp_path, 'foo.py', 'one\ntwo\nthree\nfour\n')
    text = _text(mcp_session.call_tool(
        'reveal_range', {'path': path, 'start_line': 2, 'end_line': 3}))
    assert text == f'Revealed lines 2-3 of {path}'
    selected = clean_panel.active_editor().textCursor().selectedText()
    assert selected.replace('\u2029', '\n') == 'two\nthree'


def test_reveal_range_clamped(mcp_session, tmp_path):
    path = _write(tmp_path, 'foo.py', 'one\ntwo\n')
    text = _text(mcp_session.call_tool(
        'reveal_range', {'path': path, 'start_line': 5, 'end_line': 10}))
    assert text == f'Revealed lines 2-2 of {path}'


def test_reveal_range_opens_file_if_needed(mcp_session, tmp_path):
    path = _write(tmp_path, 'foo.py', 'one\ntwo\n')
    text = _text(mcp_session.call_tool(
        'reveal_range', {'path': path, 'start_line': 1, 'end_line': 1}))
    assert text == f'Revealed lines 1-1 of {path}'
    assert _state(mcp_session)['active_file'] == path


def test_reveal_range_missing(mcp_session, tmp_path):
    text = _text(mcp_session.call_tool(
        'reveal_range', {'path': str(tmp_path / 'nope.py'),
                         'start_line': 1, 'end_line': 1}))
    assert text.startswith('File not found:')


def test_tools_are_advertised(mcp_session):
    tools = {t.name: t for t in mcp_session.list_tools().tools}
    assert {'get_editor_state', 'open_file', 'reveal_range',
            'execute_python', 'execute_shell'} <= set(tools)
    assert tools['get_editor_state'].annotations.read_only_hint is True
    assert tools['reveal_range'].annotations.read_only_hint is False


def test_many_rapid_calls(mcp_session, tmp_path):
    """The GUI bridge is exercised repeatedly: a race in the thread hand-off
    shows up as a hang or a crash here, not as an assertion failure."""
    path = _write(tmp_path, 'foo.py', ''.join(f'line {i}\n' for i in range(1, 51)))
    for start in range(1, 46, 5):
        mcp_session.call_tool(
            'reveal_range', {'path': path, 'start_line': start, 'end_line': start + 4})
        state = _state(mcp_session)
        assert state['selection']['start_line'] == start
        assert state['selection']['end_line'] == start + 4


# ----------------------------------------------------------------------
# Reload policy (mixins/file_link.py); no MCP involved.
# ----------------------------------------------------------------------
def test_auto_reload_unmodified(qapp, clean_panel, tmp_path, monkeypatch):
    path = _write(tmp_path, 'foo.txt', 'before\n')
    clean_panel.open_file(path)
    editor = clean_panel.active_editor()
    prompted = []
    monkeypatch.setattr(
        file_link.QMessageBox, 'warning',
        staticmethod(lambda *a, **k: prompted.append(a) or file_link.QMessageBox.No))
    _write(tmp_path, 'foo.txt', 'after\n')
    # Simulate the watcher signal
    editor._on_file_changed(path)
    assert prompted == [], 'unmodified buffer must reload without a prompt'
    assert editor.toPlainText() == 'after\n'
    assert editor.modified is False
    assert editor._watch_file_changes is True


def test_prompt_when_modified(qapp, clean_panel, tmp_path, monkeypatch):
    path = _write(tmp_path, 'foo.txt', 'before\n')
    clean_panel.open_file(path)
    editor = clean_panel.active_editor()
    editor.setPlainText('my edits\n')
    editor.set_modified(True)
    answers = iter([file_link.QMessageBox.No, file_link.QMessageBox.Yes])
    prompts = []

    def fake_warning(*args, **kwargs):
        prompts.append(args)
        return next(answers)

    monkeypatch.setattr(file_link.QMessageBox, 'warning', staticmethod(fake_warning))
    _write(tmp_path, 'foo.txt', 'after\n')
    editor._on_file_changed(path)
    assert len(prompts) == 1
    assert editor.toPlainText() == 'my edits\n'  # "No" keeps the buffer
    assert editor.modified is True
    assert editor._watch_file_changes is True
    assert editor._file_watcher.files() == [path]
    _write(tmp_path, 'foo.txt', 'later\n')
    editor._on_file_changed(path)
    assert len(prompts) == 2
    assert editor.toPlainText() == 'later\n'  # "Yes" reloads
    assert editor.modified is False


def test_reload_of_deleted_file_keeps_buffer(qapp, clean_panel, tmp_path):
    path = _write(tmp_path, 'foo.txt', 'before\n')
    clean_panel.open_file(path)
    editor = clean_panel.active_editor()
    os.remove(path)
    editor._on_file_changed(path)
    # Pre-existing behaviour for deleted files is preserved
    assert editor.toPlainText() == 'before\n'
    assert editor.code_editor_file_path is None
    assert editor.modified is True
    assert editor._watch_file_changes is True
